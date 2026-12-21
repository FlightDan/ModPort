"""Native @step deterministic stages: source, target_build, acceptance_preflight, acceptance_build, client_smoke, and delivery."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from dispatcher_sdk.workflows import ArtifactHandle, StepContext

from .atomic_resource import atomic_publish_file
from .build_environment import (
    DEFAULT_AGENT_MODEL, DEFAULT_REASONING_EFFORT, FORGE_BASELINE_INIT, MAVEN_METADATA,
    MAVEN_METADATA_MIRROR, MAX_NEOFORGE_METADATA_BYTES, MDK_REPOSITORY_TEMPLATE,
    MIN_CLIENT_LAUNCH_SECONDS, WORKFLOW_VERSION, _PARTIAL_TARGET_TASK_GUARD, _exec,
    _forge_baseline_init, _hash_sandbox_java, _host_environment_build_cache,
    _locked_java_executable, _locked_java_home, _remaining_timeout,
    _resolve_neoforge_metadata, _sandboxed_build_command, _write_json, business_gates_disabled,
    compile_package_scope, discover_package_jars, preflight_codex_host, preflight_opencode_host,
    resolve_neoforge_versions,
)
from .contracts import target_build_requirements
from .evidence import verified_path
from .models import LockedManifest
from .platform_matrix import extract_declared_java_version, normalize_java_major
from .telemetry import redact
from .triad_contracts import run_dir_from_ctx, triad_step

PENDING_VERIFICATION_SCOPES: tuple[str, ...] = (
    "custom_gameplay_semantics",
    "gui_visual_layout_and_interaction",
    "multiplayer_and_edge_case_interactions",
)


def _unwrap_map(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


def _read_in_json(ws: Path, rel: str) -> dict[str, Any]:
    p = ws / rel
    if not p.is_file():
        return {}
    doc = json.loads(p.read_text(encoding="utf-8"))
    return dict(doc) if isinstance(doc, Mapping) else {}


def _write_out_json(ws: Path, rel: str, payload: Mapping[str, Any]) -> Path:
    return atomic_publish_file(ws / rel, json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _bounded_failure_tail(text: str, log_path: Path | None = None, *, max_chars: int = 4000) -> str:
    raw = str(text or "")
    streamed_omitted_bytes = 0
    if not raw.strip() and log_path is not None and log_path.is_file() and not log_path.is_symlink():
        try:
            byte_cap = max(4096, max_chars * 4)
            file_size = log_path.stat().st_size
            if file_size <= byte_cap * 2:
                raw = log_path.read_text(encoding="utf-8", errors="replace")
            else:
                with log_path.open("rb") as fh:
                    head_b = fh.read(byte_cap)
                    fh.seek(max(0, file_size - byte_cap))
                    tail_b = fh.read(byte_cap)
                streamed_omitted_bytes = max(0, file_size - len(head_b) - len(tail_b))
                head_s = head_b.decode("utf-8", errors="replace").rstrip("\ufffd")
                tail_s = tail_b.decode("utf-8", errors="replace").lstrip("\ufffd")
                half = max(1, max_chars // 2)
                cleaned_h = redact(head_s).strip()[:half]
                cleaned_t = redact(tail_s).strip()[-half:]
                return f"{cleaned_h}\n... [TRUNCATED ~{streamed_omitted_bytes} bytes] ...\n{cleaned_t}"
        except OSError:
            raw = ""
    cleaned = redact(raw).strip()
    if len(cleaned) > max_chars:
        half = max(1, max_chars // 2)
        omitted = len(cleaned) - (2 * half)
        cleaned = f"{cleaned[:half]}\n... [TRUNCATED {omitted} chars] ...\n{cleaned[-half:]}"
    return cleaned


_COMPILER_ERR_PATH_RE = re.compile(
    r"(?m)(?:^|\s|e:\s*)(?:file://)?([^\s:]+\.(?:java|kt|scala|groovy|gradle(?:\.kts)?|json|toml|cfg|mcmeta)):(\d+)(?::\d+)?:\s*error:"
)


def _extract_failing_source_files(log_text: str, ws: Path, *, max_files: int = 24, max_chars: int = 1600) -> str:
    ws_prefix = ws.resolve().as_posix().rstrip("/") + "/"
    counts: dict[str, int] = {}
    first_line: dict[str, str] = {}
    ordered: list[str] = []
    for match in _COMPILER_ERR_PATH_RE.finditer(log_text or ""):
        raw_p, line_no = match.group(1), match.group(2)
        norm = raw_p.replace("\\", "/")
        if norm.startswith("/workspace/"):
            norm = norm[len("/workspace/"):]
        elif norm.startswith(ws_prefix):
            norm = norm[len(ws_prefix):]
        elif "/.modport/" in norm:
            continue
        elif norm.startswith("/"):
            idx = norm.find("/src/")
            if idx != -1:
                norm = norm[idx + 1:]
            else:
                norm = norm.lstrip("/")
        norm = norm.removeprefix("./").strip("/")
        if not norm:
            continue
        if norm not in counts:
            ordered.append(norm)
            first_line[norm] = line_no
            counts[norm] = 0
        counts[norm] += 1
    if not ordered:
        return ""
    items: list[str] = []
    total_len = 0
    for path in ordered[:max_files]:
        entry = f"{path}:{first_line[path]} ({counts[path]})"
        if total_len + len(entry) + 4 > max_chars and items:
            break
        items.append(entry)
        total_len += len(entry) + 2
    more = len(ordered) - len(items)
    suffix = f", ... (+{more} more)" if more > 0 else ""
    return f"failing_files_summary ({len(ordered)} files): " + ", ".join(items) + suffix


def _publish_failure_diagnostic(root: Path, filename: str, content: str) -> None:
    atomic_publish_file(root / "artifacts" / "diagnostics" / filename, redact(content))


def _clear_failure_diagnostic(root: Path, filename: str) -> None:
    diag_p = root / "artifacts" / "diagnostics" / filename
    try:
        if diag_p.exists() or diag_p.is_symlink():
            diag_p.unlink(missing_ok=True)
    except OSError:
        pass


_PROBE_CRASH_ANCHOR_RE = re.compile(
    r"(?i)(?:\bCaused by:|\bInjectionError\b|\bMixinTransformerError\b|\bMixinApplyError\b|\bMixinPrepareError\b"
    r"|\bInvalidMixinException\b|\bModLoadingException\b|\[[^\]]*/(?:ERROR|FATAL)\]|(?:^|:\d+:\s*)error:\s+|Exception in thread\b"
    r"|\bFatalStartupException\b|\bNoClassDefFoundError\b|\bClassNotFoundException\b|\bNoSuchMethodError\b"
    r"|\bNoSuchFieldError\b|\bBootstrapMethodError\b|\bIncompatibleClassChangeError\b"
    r"|\bIllegalStateException\b|\bRuntimeException\b|\bCritical injection failure\b|\bFailed to create mod instance\b)"
)
_PROBE_ROOT_CAUSE_RE = re.compile(
    r"(?i)(?:\bCaused by:|\bCritical injection failure\b|\bInjectionError\b|\bInvalidMixinException\b"
    r"|\bFailed to create mod instance\b|\bNoSuchMethodError\b|\bNoSuchFieldError\b"
    r"|\bNoClassDefFoundError\b|\bClassNotFoundException\b|\bIllegalStateException\b)"
)


def _extract_probe_crash_excerpt(raw_text: str, *, max_chars: int = 5000) -> str:
    lines = (raw_text or "").splitlines()
    if not lines:
        return ""
    windows: list[tuple[int, int]] = []
    n = len(lines)
    for idx, line in enumerate(lines):
        if _PROBE_CRASH_ANCHOR_RE.search(line):
            start = max(0, idx - 2)
            end = min(n, idx + 12)
            if windows and start <= windows[-1][1] + 1:
                windows[-1] = (windows[-1][0], max(windows[-1][1], end))
            else:
                windows.append((start, end))
    if not windows:
        return _bounded_failure_tail(raw_text, max_chars=max_chars)
    causal_budget = max(1200, int(max_chars * 0.72))
    tail_budget = max(600, max_chars - causal_budget - 64)

    rendered: list[tuple[int, int, int, str, bool]] = []
    for w_idx, (start, end) in enumerate(windows):
        chunk = redact("\n".join(lines[start:end])).strip()
        if not chunk:
            continue
        rendered.append((w_idx, start, end, chunk, bool(_PROBE_ROOT_CAUSE_RE.search(chunk))))
    if not rendered:
        return _bounded_failure_tail(raw_text, max_chars=max_chars)

    sep_cost = 7
    total_len = sum(len(item[3]) for item in rendered) + sep_cost * max(0, len(rendered) - 1)
    selected: list[tuple[int, int, str]] = []
    if total_len <= causal_budget:
        selected = [(start, end, chunk) for _w, start, end, chunk, _rc in rendered]
    else:
        prioritized = sorted(rendered, key=lambda item: (0 if item[4] else 1, -item[0]))
        used = 0
        for _w_idx, start, end, chunk, is_rc in prioritized:
            cost = len(chunk) + (sep_cost if selected else 0)
            if used + cost <= causal_budget:
                selected.append((start, end, chunk))
                used += cost
            else:
                rem = causal_budget - used - (sep_cost if selected else 0) - 36
                if rem > 160 and (not selected or is_rc):
                    selected.append((start, end, chunk[:rem] + "\n... [CAUSAL BLOCK TRUNCATED]"))
                    break
        selected.sort(key=lambda item: item[0])

    causal_text = "\n...\n".join(item[2] for item in selected)
    last_covered = max(item[1] for item in selected)
    if last_covered < n:
        tail_raw = redact("\n".join(lines[last_covered:])).strip()
        if tail_raw:
            tail_slice = tail_raw[-tail_budget:] if len(tail_raw) > tail_budget else tail_raw
            return f"{causal_text}\n... [LOG TAIL] ...\n{tail_slice}"
    return causal_text


def _probe_failure_log_tail(root: Path, probe: Mapping[str, Any], *, max_chars: int = 5000) -> str:
    log_rel = str(probe.get("log_path") or "").strip()
    if not log_rel:
        return ""
    cand = root / log_rel
    try:
        if cand.is_file() and not cand.is_symlink() and cand.resolve().is_relative_to(root.resolve()):
            size = cand.stat().st_size
            cap = 2 * 1024 * 1024
            if size <= cap:
                raw = cand.read_text(encoding="utf-8", errors="replace")
            else:
                half = cap // 2
                with cand.open("rb") as fh:
                    head_b = fh.read(half)
                    fh.seek(max(0, size - half))
                    tail_b = fh.read(half)
                raw = (
                    head_b.decode("utf-8", errors="replace")
                    + "\n... [STREAM OMITTED] ...\n"
                    + tail_b.decode("utf-8", errors="replace")
                )
            return _extract_probe_crash_excerpt(raw, max_chars=max_chars)
    except OSError:
        return ""
    return ""


def _combined_gate(reports: list[dict[str, Any]]) -> dict[str, Any]:
    if not reports:
        return {"status": "failed", "errors": ["No deliverable JAR"]}
    if len(reports) == 1:
        return reports[0]
    failed = next((r for r in reports if r.get("status") != "passed"), None)
    return {
        **(failed or reports[0]),
        "packages": reports,
        "errors": [err for r in reports for err in r.get("errors", [])],
    }


def _primary_jar_index(
    jars: list[tuple[str, Path]],
    *,
    mod_id: str | None,
    target_loader: str = "neoforge",
) -> int:
    from .manifest_alignment import extract_jar_manifest

    if len(jars) <= 1 or not mod_id:
        return 0
    matching: list[tuple[bool, int]] = []
    for idx, (rel, jar_p) in enumerate(jars):
        jm = extract_jar_manifest(jar_p, fallback_mod_id=None, target_loader=target_loader)
        if mod_id in (jm.get("declared_mod_ids") or ()):
            norm_rel = rel.replace("\\", "/")
            matching.append((not norm_rel.startswith("build/libs/"), idx))
    if matching:
        matching.sort()
        return matching[0][1]
    return 0


def _select_primary_probe_jars(
    sealed_jars: list[tuple[str, Path]],
    *,
    mod_id: str | None,
    target_loader: str = "neoforge",
) -> list[tuple[str, Path]]:
    if len(sealed_jars) <= 1 or not mod_id:
        return sealed_jars
    return [sealed_jars[_primary_jar_index(sealed_jars, mod_id=mod_id, target_loader=target_loader)]]


def _align_packaged_jars(
    jars: list[Path],
    *,
    source_manifest: Mapping[str, Any] | None,
    target_manifest: Mapping[str, Any] | None,
    mod_id: str | None,
    target_minecraft: str | None,
    target_loader: str = "neoforge",
    runtime_registries: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    from .manifest_alignment import align_manifests, extract_jar_manifest

    fallback = mod_id if len(jars) == 1 else None
    extracted = [(jar_p, extract_jar_manifest(jar_p, fallback_mod_id=fallback, target_loader=target_loader)) for jar_p in jars]
    primary_indices = {
        idx for idx, (_p, jm) in enumerate(extracted)
        if not mod_id or mod_id in (jm.get("declared_mod_ids") or ())
    }
    if not primary_indices:
        primary_indices = set(range(len(extracted)))
    reports: list[dict[str, Any]] = []
    for idx, (_jar_p, j_man) in enumerate(extracted):
        if idx in primary_indices:
            reports.append(
                align_manifests(
                    source_manifest,
                    target_manifest,
                    j_man,
                    mod_id=mod_id,
                    runtime_registries=runtime_registries,
                    target_minecraft=target_minecraft,
                    target_loader=target_loader,
                )
            )
        else:
            companion_ids = list(j_man.get("declared_mod_ids") or ())
            companion_id = str(companion_ids[0]) if companion_ids else None
            reports.append(
                align_manifests(
                    {},
                    None,
                    j_man,
                    mod_id=companion_id,
                    target_minecraft=target_minecraft,
                    target_loader=target_loader,
                )
            )
    return reports


def _has_run_data_task(workspace: Path) -> bool:
    for fname in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"):
        cand = workspace / fname
        if cand.is_file() and not cand.is_symlink():
            if re.search(r"\b(?:runData|clientData|serverData|data\s*\()\b", cand.read_text(encoding="utf-8", errors="replace")):
                return True
    return False


def _copy_clean_checkout(checkout_dir: Path, dest_ws: Path) -> None:
    from .local_workspace_sandbox import is_sensitive_name
    from .platform_files import win_long_path

    src_root = win_long_path(checkout_dir)
    dst_root = win_long_path(dest_ws)

    def ignore_nested(directory: str, names: list[str]) -> set[str]:
        ignored = {name for name in names if name == ".git" or is_sensitive_name(name)}
        dir_lp = win_long_path(directory)
        for name in names:
            item = dir_lp / name
            if name not in ignored and item.is_symlink():
                raise ValueError(f"source checkout contains forbidden symlink: {item.relative_to(src_root)}")
        return ignored

    dst_root.mkdir(parents=True, exist_ok=True)
    for item in sorted(src_root.iterdir()):
        if item.name in {".git", ".modport", ".sdk-workspace-id", ".AgentAppinfo"} or is_sensitive_name(item.name):
            continue
        if item.is_symlink():
            raise ValueError(f"source checkout contains forbidden symlink: {item.name}")
        target = dst_root / item.name
        if item.is_dir():
            shutil.copytree(
                item,
                target,
                symlinks=False,
                ignore=ignore_nested,
            )
        elif item.is_file():
            shutil.copy2(item, target)


def _resolve_source_commit(repo: Path, revision: str, *, from_handoff: bool, root: Path, git_env: Mapping[str, str]) -> str:
    candidates = [revision]
    if not from_handoff:
        if revision.startswith("refs/heads/"):
            candidates.append("refs/remotes/origin/" + revision.removeprefix("refs/heads/"))
        elif not revision.startswith("refs/"):
            candidates.append(f"refs/remotes/origin/{revision}")
    if not revision.startswith("-"):
        for ref in candidates:
            resolved = _exec(
                ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
                cwd=root, log=root / "logs" / "source-resolve.log", timeout=60, env=git_env, combine_output=False,
            )
            if resolved.returncode == 0:
                return resolved.stdout.strip()
    raise ValueError(f"source_ref_invalid: cannot resolve source revision {revision}")


@triad_step("source")
def step_source(ctx: StepContext, request_envelope: Mapping[str, Any]) -> dict[str, Any]:
    from .artifact_handoff import validate_handoff
    from .manifest_alignment import extract_tree_manifest

    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    env_doc = dict(request_envelope or {})
    req_raw = env_doc.get("request")
    if isinstance(req_raw, Mapping):
        request = dict(req_raw)
    elif (root / "run.json").is_file():
        hdr = json.loads((root / "run.json").read_text(encoding="utf-8"))
        request = {**(dict(hdr["request"]) if isinstance(hdr.get("request"), Mapping) else {}), **env_doc}
    else:
        request = dict(env_doc)
    mode = str(env_doc.get("workflow_mode") or request.get("workflow_mode") or "migration")
    mod_id = str(request.get("mod_id") or "mod").strip() or "mod"
    src_mc = str(request.get("source_minecraft") or "1.20.1")
    tgt_mc = str(request.get("target_minecraft") or "1.21.1")
    src_loader = str(request.get("source_loader") or "forge")
    tgt_loader = str(request.get("target_loader") or "neoforge")

    handoff_dir = root / "artifacts" / "handoff"
    handoff = validate_handoff(handoff_dir) if (handoff_dir / "manifest.json").is_file() else None
    if mode == "skill_generation" and handoff is None:
        empty_sha = ctx.base_sha or ctx.git.ensure_empty_root_commit()
        src_meta = {
            "source_commit": empty_sha,
            "workflow_mode": mode,
            "request": request,
        }
        _write_out_json(ws, ".modport/out/source.json", src_meta)
        _write_out_json(ws, ".modport/out/source-manifest.json", {"declared_mod_ids": [mod_id]})
        return {
            "mod_id": mod_id,
            "source_commit": empty_sha,
            "source_minecraft": src_mc,
            "target_minecraft": tgt_mc,
            "source_loader": src_loader,
            "target_loader": tgt_loader,
            "workflow_mode": mode,
        }

    repository = str(request.get("source_repository") or "").strip()
    revision = str(request.get("source_revision") or "HEAD").strip()
    clone_source = repository if handoff is None else str(handoff_dir / handoff["repository_bundle"]["path"])
    if not clone_source:
        raise ValueError("invalid_request: source_repository is required")
    if handoff is None:
        parsed = urlsplit(repository)
        if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
            raise ValueError("unsafe_repository_url: source_repository must not embed credentials, query strings, or fragments")

    git_home = root / "toolchains" / "git-home"
    git_home.mkdir(parents=True, exist_ok=True)
    git_env = {
        "HOME": str(git_home), "XDG_CONFIG_HOME": str(git_home),
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "" if os.name == "nt" else "/bin/false",
    }
    handoff_changed_paths: list[str] = []
    with TemporaryDirectory(prefix="modport-src-import-", ignore_cleanup_errors=True) as tmp:
        from .platform_files import win_rmtree

        try:
            stage_repo = Path(tmp) / "checkout"
            clone_cmd = ["git", "-c", "core.longpaths=true", "clone", *(["--no-checkout"] if request.get("source_snapshot") is True else []), clone_source, str(stage_repo)]
            clone_res = _exec(
                clone_cmd,
                cwd=root, log=root / "logs" / "source-clone.log", timeout=900, env=git_env, cancel_check=ctx._cancel_check,
            )
            if clone_res.returncode:
                raise RuntimeError("source_clone_failed: source repository clone failed")
            if request.get("source_snapshot") is True:
                (stage_repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
                (stage_repo / ".git" / "info" / "attributes").write_text(
                    "* -text -filter -ident -working-tree-encoding\n", encoding="utf-8"
                )
            checkout_rev = str(handoff["source"]["target_commit"]) if handoff is not None else revision
            commit = _resolve_source_commit(stage_repo, checkout_rev, from_handoff=handoff is not None, root=root, git_env=git_env)
            co_res = _exec(
                ["git", "-c", "core.longpaths=true", "-C", str(stage_repo), "checkout", "--detach", commit],
                cwd=root, log=root / "logs" / "source-checkout.log", timeout=120, env=git_env,
            )
            if co_res.returncode:
                raise RuntimeError(f"source_checkout_failed: could not checkout {commit}")
            source_commit = str(handoff["source"]["source_commit"]) if handoff is not None else commit
            if handoff is not None:
                ctx.git.import_repo(stage_repo, ref=source_commit, dest_ref="refs/sdk/handoff-origin")
            imported = ctx.git.import_repo(stage_repo, ref=commit, dest_ref="refs/sdk/source")
            ctx.base_sha = imported.head_sha
            _copy_clean_checkout(stage_repo, ws)
            manifest_tree = ws
            if source_commit != commit:
                if handoff is not None:
                    diff_res = _exec(
                        ["git", "-c", "core.longpaths=true", "-C", str(stage_repo), "diff", "--no-renames", "--name-only", source_commit, commit],
                        cwd=root, log=root / "logs" / "source-handoff-diff.log", timeout=60, env=git_env, combine_output=False,
                    )
                    if diff_res.returncode == 0:
                        handoff_changed_paths = sorted({ln.strip() for ln in (diff_res.stdout or "").splitlines() if ln.strip()})
                # Linked worktrees share the clone's info/attributes for frozen source snapshots.
                origin_tree = Path(tmp) / "origin"
                checkout = _exec(
                    ["git", "-c", "core.longpaths=true", "-C", str(stage_repo), "worktree", "add", "--detach", str(origin_tree), source_commit],
                    cwd=root, log=root / "logs" / "source-origin-checkout.log", timeout=120, env=git_env,
                    cancel_check=ctx._cancel_check,
                )
                if checkout.returncode:
                    raise RuntimeError(f"source_checkout_failed: could not checkout {source_commit}")
                manifest_tree = Path(tmp) / "clean-origin"
                manifest_tree.mkdir()
                _copy_clean_checkout(origin_tree, manifest_tree)
            source_manifest = extract_tree_manifest(manifest_tree, fallback_mod_id=mod_id)
            from .analysis_stages import detect_source_preparation
            from .shared_environment import parse_wrapper_gradle_version

            try:
                source_gradle = parse_wrapper_gradle_version(manifest_tree / "gradle/wrapper/gradle-wrapper.properties")
            except (ValueError, OSError):
                source_gradle = None
            prep_doc = detect_source_preparation(manifest_tree, request)
        finally:
            if os.name == "nt":
                win_rmtree(tmp, ignore_errors=True)

    if mode == "artifact_verification":
        input_desc_p = root / "artifacts" / "artifact-input.json"
        if input_desc_p.is_file():
            desc = json.loads(input_desc_p.read_text(encoding="utf-8"))
            jar_src = verified_path(root, desc["jar_ref"])
            out_jar = ws / ".modport/out/handoff.jar"
            out_jar.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(jar_src, out_jar)
        elif request.get("handoff_jar") and Path(str(request["handoff_jar"])).is_file():
            out_jar = ws / ".modport/out/handoff.jar"
            out_jar.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(str(request["handoff_jar"])), out_jar)
    elif mode == "migration" and handoff is not None and source_commit != commit:
        carried_plan_texts: list[str] = []
        carried_dep_texts: list[str] = []
        for item in handoff.get("artifacts") or ():
            if not isinstance(item, Mapping):
                continue
            rel_pkg = str(item.get("path") or "")
            src_rel = str(item.get("source_path") or "")
            art_file = (handoff_dir / rel_pkg) if rel_pkg else None
            if art_file is None or not art_file.is_file():
                continue
            if src_rel == "migration-plan.md" or src_rel.endswith("/migration-plan.md"):
                carried_plan_texts.append(art_file.read_text(encoding="utf-8", errors="replace").strip())
            elif src_rel == "dependency-plan.md" or src_rel.endswith("/dependency-plan.md"):
                carried_dep_texts.append(art_file.read_text(encoding="utf-8", errors="replace").strip())
        int_report_doc: dict[str, Any] = {
            "schema_version": 1,
            "handoff_candidate": True,
            "owned_paths": ["**"],
            "ownership_note": (
                "Candidate handoff mode runs a single coder[__integrate__] owning '**' (all repository files directly); "
                "historical unit names in handoff_plan_excerpt are reference context only."
            ),
            "development_base": source_commit,
            "merged_head_sha": commit,
            "integrated_units": ["handoff_candidate"],
            "changed_paths": handoff_changed_paths,
            "units": [{"unit": "handoff_candidate", "head_sha": commit, "changed_paths": handoff_changed_paths}],
        }
        carried_combined = "\n\n".join([*(t for t in carried_plan_texts if t), *(t for t in carried_dep_texts if t)])
        if carried_combined:
            int_report_doc["handoff_plan_excerpt"] = carried_combined[:6000]
        _write_out_json(ws, ".modport/out/integration-report.json", int_report_doc)
        stray_logs = [p for p in handoff_changed_paths if p.startswith("logs/") or p.endswith(".log")]
        summary_lines = [
            "# Candidate Artifact Handoff Plan",
            "",
            f"- Source commit: `{source_commit}`",
            f"- Candidate commit: `{commit}`",
            f"- Changed files in candidate: {len(handoff_changed_paths)}",
        ]
        if stray_logs:
            summary_lines.append(
                f"- Cleanup note: candidate tree tracks temporary log files ({', '.join(stray_logs[:10])}); "
                "remove stray build/probe logs before packaging if unintended."
            )
        plan_sections = ["\n".join(summary_lines), *(t for t in carried_plan_texts if t), *(t for t in carried_dep_texts if t)]
        atomic_publish_file(ws / ".modport/out/migration-plan.md", "\n\n---\n\n".join(plan_sections) + "\n")

    evidence: dict[str, Any] = {
        "source_repository": repository,
        "source_gradle": source_gradle,
        "requested_revision": revision,
        "source_commit": source_commit,
        "imported_commit": commit,
        "source_loader_version": prep_doc["source_loader_version"],
        "source_java": prep_doc["source_java"],
        "workflow_mode": mode,
        "request": request,
    }
    if request.get("source_snapshot") is True:
        evidence["source_snapshot"] = True
    if handoff is not None:
        evidence["artifact_handoff"] = {
            "source_run_id": handoff["source"]["run_id"],
            "target_commit": handoff["source"]["target_commit"],
            "acceptance_status": "unverified",
            "scheduler_history_imported": False,
        }
    _write_out_json(ws, ".modport/out/source.json", evidence)
    _write_out_json(ws, ".modport/out/source-manifest.json", source_manifest)
    _write_json(root / "artifacts" / "source.json", {k: v for k, v in evidence.items() if k != "request"})
    _write_json(root / "artifacts" / "preparation.json", prep_doc)
    _write_json(root / "request.json", request)
    result: dict[str, Any] = {
        "mod_id": mod_id,
        "source_commit": source_commit,
        "imported_commit": commit,
        "source_minecraft": src_mc,
        "target_minecraft": tgt_mc,
        "source_loader": src_loader,
        "target_loader": tgt_loader,
        "source_loader_version": prep_doc["source_loader_version"],
        "source_java": prep_doc["source_java"],
        "workflow_mode": mode,
    }
    if handoff is not None and source_commit != commit:
        from .goal_planning import bound_path_list

        result["handoff_changed_paths"], _ = bound_path_list(handoff_changed_paths)
    return result


def _materialize_sealed_jars(ctx: StepContext, ws: Path) -> list[tuple[str, Path]]:
    """Materialize every sealed subproject JAR from BlobStore handles in packaged-jars.json."""
    pkg_doc = _read_in_json(ws, ".modport/in/packaged-jars.json")
    entries = pkg_doc.get("jars") if isinstance(pkg_doc.get("jars"), list) else []
    materialized: list[tuple[str, Path]] = []
    stage_dir = ws / ".modport" / "sealed-jars"
    stage_dir.mkdir(parents=True, exist_ok=True)
    for idx, row in enumerate(entries):
        if not isinstance(row, Mapping):
            continue
        rel = str(row.get("relative_path") or row.get("name") or f"mod-{idx}.jar")
        dest = stage_dir / f"{idx:02d}-{Path(rel).name}"
        raw_handle = row.get("blob_handle") or row.get("handle")
        if isinstance(raw_handle, Mapping):
            handle = ArtifactHandle.from_dict(raw_handle, blob_store=ctx.blobs)
            ctx.blobs.materialize(handle, dest, workspace_root=ws, read_only=True)
            materialized.append((rel, dest))
        elif idx == 0 and (ws / ".modport/in/primary-mod.jar").is_file():
            materialized.append((rel, ws / ".modport/in/primary-mod.jar"))
    if not materialized and (ws / ".modport/in/primary-mod.jar").is_file():
        materialized.append(("build/libs/primary-mod.jar", ws / ".modport/in/primary-mod.jar"))
    if not materialized:
        raise RuntimeError("jar_missing: no sealed packaged JAR handle available")
    return materialized


def _extract_snapshot_artifacts(val: Any) -> Mapping[str, Any]:
    arts = getattr(val, "artifacts", None)
    if isinstance(arts, Mapping):
        return arts
    if isinstance(val, Mapping):
        nested_b = val.get("build")
        nested_arts = getattr(nested_b, "artifacts", None)
        if isinstance(nested_arts, Mapping):
            return nested_arts
    return {}


def _materialize_build_inputs_from_snapshot(ws: Path, build: Any) -> None:
    arts = _extract_snapshot_artifacts(build)
    for art_key, dest_rel in (
        ("packaged_jars_manifest", ".modport/in/packaged-jars.json"),
        ("manifest_alignment_report", ".modport/in/manifest-alignment-report.json"),
        ("primary_jar", ".modport/in/primary-mod.jar"),
    ):
        dest = ws / dest_rel
        if dest.is_file():
            continue
        handle = arts.get(art_key)
        if handle is not None and callable(getattr(handle, "read_bytes", None)):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(handle.read_bytes())


def execute_target_build(
    ctx: StepContext,
    *,
    env: Any,
    source: Any,
) -> dict[str, Any]:
    from .lifecycle import read_run_config_readonly
    from .manifest_alignment import extract_tree_manifest

    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    env_map = _unwrap_map(env)
    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_mc = str(env_map.get("minecraft_version") or src_map.get("target_minecraft") or "").strip() or None

    source_manifest = _read_in_json(ws, ".modport/in/source-manifest.json") or extract_tree_manifest(ws, fallback_mod_id=mod_id)
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    manifest_obj = LockedManifest.from_mapping(locked_doc) if (locked_doc and "sdk_version" in locked_doc) else None
    target_loader = (
        manifest_obj.effective_target_loader if manifest_obj is not None
        else str(env_map.get("target_loader") or src_map.get("target_loader") or "neoforge").strip().lower()
    )
    defer_runtime = bool(manifest_obj and manifest_obj.request.validation_scope == "compile_package")

    if not (ws / "gradlew").is_file():
        raise RuntimeError("gradle_wrapper_missing: gradlew is missing in ephemeral workspace")
    run_datagen = bool(target_manifest.get("has_datagen_providers")) and not defer_runtime and _has_run_data_task(ws)
    tasks = ("clean", "runData", "build") if run_datagen else ("clean", "build")
    gradle_argv = ["bash", "/workspace/gradlew", "--no-daemon", *tasks, "-x", "check", "-x", "test", "-x", "runGameTestServer"]

    java_home = _locked_java_executable(root, manifest_obj).parent.parent if manifest_obj is not None else _locked_java_home(root)
    rt_sel = read_run_config_readonly(root).get("target_runtime_selection")
    cmd = _sandboxed_build_command(
        root,
        ws,
        gradle_argv,
        cache_name="target-gradle-cache",
        java_home=java_home,
        runtime_selection=rt_sel,
    )
    log_path = root / "logs" / "target-build.log"
    completed = _exec(cmd, cwd=root, log=log_path, timeout=7200.0, cancel_check=ctx._cancel_check)
    log_text = (completed.stdout or "") + "\n"
    atomic_publish_file(ws / ".modport/out/target-build.log", log_text)
    if completed.returncode != 0:
        _publish_failure_diagnostic(root, "target-build.log", log_text)
        file_summary = _extract_failing_source_files(log_text, ws)
        tail = _bounded_failure_tail(log_text, log_path)
        parts = [p for p in (file_summary, tail) if p]
        detail_suffix = "\n" + "\n".join(parts) if parts else ""
        raise RuntimeError(f"target_build_failed: Gradle exited with {completed.returncode}{detail_suffix}")
    _clear_failure_diagnostic(root, "target-build.log")

    jars = discover_package_jars(ws)
    if not jars:
        raise RuntimeError("jar_missing: no deliverable JAR found in build/libs")

    jar_entries: list[dict[str, Any]] = []
    jar_pairs: list[tuple[str, Path]] = []
    for idx, jar_p in enumerate(jars):
        rel = jar_p.relative_to(ws).as_posix()
        size = jar_p.stat().st_size
        blob_handle = ctx.blobs.put_file(jar_p, name=f"packaged_jar_{idx}", source_path=rel)
        jar_entries.append({
            "name": jar_p.name,
            "relative_path": rel,
            "size_bytes": size,
            "blob_handle": blob_handle.to_dict(),
        })
        jar_pairs.append((rel, jar_p))

    align_reports = _align_packaged_jars(
        jars,
        source_manifest=source_manifest,
        target_manifest=target_manifest,
        mod_id=mod_id,
        target_minecraft=target_mc,
        target_loader=target_loader,
    )
    primary_idx = _primary_jar_index(jar_pairs, mod_id=mod_id, target_loader=target_loader)
    primary_rel, primary_jar = jar_pairs[primary_idx]
    out_primary = ws / ".modport/out/primary-mod.jar"
    out_primary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(primary_jar, out_primary)

    alignment = _combined_gate(align_reports)
    _write_out_json(ws, ".modport/out/packaged-jars.json", {
        "schema_version": 1,
        "candidate_commit": ctx.base_sha,
        "primary_jar_rel": primary_rel,
        "jars": jar_entries,
    })
    _write_out_json(ws, ".modport/out/manifest-alignment-report.json", alignment)
    if alignment.get("status") != "passed":
        _publish_failure_diagnostic(
            root,
            "manifest-alignment-report.json",
            json.dumps(alignment, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
        raise RuntimeError(f"manifest_alignment_failed: {'; '.join(alignment.get('errors', ())) or 'alignment mismatch'}")
    _clear_failure_diagnostic(root, "manifest-alignment-report.json")
    try:
        from .deterministic_stages import build_deterministic_hints_doc
        from .mixin_target_check import verify_mixin_targets

        mixin_doc = verify_mixin_targets(
            ws,
            run_root=root,
            manifest=manifest_obj if manifest_obj is not None else (locked_doc or None),
        )
        _write_out_json(ws, ".modport/out/mixin-target-check.json", mixin_doc)
        if root.is_dir() and mixin_doc.get("mixin_check_complete"):
            prior_hints: dict[str, Any] = {}
            for hp in (root / "artifacts" / "deterministic-hints.json", ws / ".modport/in/deterministic-hints.json"):
                if hp.is_file() and not hp.is_symlink():
                    try:
                        loaded_h = json.loads(hp.read_text(encoding="utf-8"))
                        if isinstance(loaded_h, Mapping):
                            prior_hints = dict(loaded_h)
                            break
                    except (OSError, json.JSONDecodeError):
                        pass
            scan_doc = _read_in_json(ws, ".modport/in/mod-scan.json") or _read_in_json(ws, ".modport/out/mod-scan.json")
            cand_sha = ctx.base_sha or ("0" * 40)
            wf_mode = str(prior_hints.get("workflow_mode") or src_map.get("workflow_mode") or "migration")
            if scan_doc:
                refreshed_hints = build_deterministic_hints_doc(
                    workflow_mode=wf_mode,
                    candidate_sha=cand_sha,
                    resolved_doc=None,
                    scan_doc=scan_doc,
                    mixin_doc=mixin_doc,
                )
            else:
                refreshed_hints = {
                    "schema_version": 1,
                    "workflow_mode": wf_mode,
                    "candidate_commit": cand_sha,
                    "scan_complete": bool(prior_hints.get("scan_complete", False)),
                    "missing_skill_kinds": list(prior_hints.get("missing_skill_kinds") or ()),
                    "scan_finding_count": int(prior_hints.get("scan_finding_count") or len(prior_hints.get("scan_findings") or ())),
                    "scan_findings": list(prior_hints.get("scan_findings") or ()),
                    "scan_findings_truncated": bool(prior_hints.get("scan_findings_truncated", False)),
                    "manual_checks": list(prior_hints.get("manual_checks") or ()),
                    "known_gaps": list(prior_hints.get("known_gaps") or ()),
                    "mixin_target_check": mixin_doc,
                    "acceptance_evidence": False,
                }
            atomic_publish_file(
                root / "artifacts" / "deterministic-hints.json",
                json.dumps(refreshed_hints, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            )
    except Exception:
        pass
    return {
        "status": "passed",
        "primary_jar_rel": primary_rel,
        "jar_count": len(jars),
        "alignment_status": "passed",
    }


@triad_step("target_integrate_build")
def step_target_integrate_build(
    ctx: StepContext,
    *,
    env: Any,
    source: Any,
    impl: Any = None,
    coders: list[Any] | None = None,
    units: list[str] | None = None,
    candidate: Any = None,
    base: Any = None,
    base_commit: Any = None,
    allow_soft_build_failure: bool = False,
) -> dict[str, Any]:
    """Deterministically integrate unit commits, build deliverable JARs, and enforce manifest alignment."""
    from .development import integrate_coder_units

    del candidate
    ws = ctx.workspace
    extra_fields: dict[str, Any] = {}
    if coders is not None:
        int_res = integrate_coder_units(
            ctx,
            impl=impl,
            coders=list(coders),
            units=list(units or ()),
            base=base,
            base_commit=base_commit,
        )
        merged_sha = str(int_res["merged_head_sha"])
        for k in ("integrated_units", "changed_paths", "changed_path_count", "changed_paths_truncated"):
            if k in int_res:
                extra_fields[k] = int_res[k]
    else:
        merged_sha = ctx.base_sha or ("0" * 40)
        if not (ws / ".modport/out/integration-report.json").is_file():
            _write_out_json(ws, ".modport/out/integration-report.json", {
                "schema_version": 1,
                "development_base": merged_sha,
                "merged_head_sha": merged_sha,
                "integrated_units": list(units or ["__integrate__"]),
                "changed_paths": [],
                "units": [],
            })

    try:
        build_res = execute_target_build(ctx, env=env, source=source)
        return {
            "status": "passed",
            "needs_integration_fix": False,
            "merged_head_sha": merged_sha,
            "primary_jar_rel": str(build_res["primary_jar_rel"]),
            "jar_count": int(build_res["jar_count"]),
            "alignment_status": "passed",
            **extra_fields,
        }
    except RuntimeError as exc:
        if not allow_soft_build_failure:
            raise
        if not (ws / ".modport/out/target-build.log").is_file():
            atomic_publish_file(ws / ".modport/out/target-build.log", f"{exc}\n")
        if not (ws / ".modport/out/packaged-jars.json").is_file():
            _write_out_json(ws, ".modport/out/packaged-jars.json", {
                "schema_version": 1,
                "candidate_commit": merged_sha,
                "primary_jar_rel": "pending",
                "jars": [],
            })
        if not (ws / ".modport/out/manifest-alignment-report.json").is_file():
            _write_out_json(ws, ".modport/out/manifest-alignment-report.json", {
                "schema_version": 1,
                "status": "failed",
                "errors": [str(exc)],
            })
        rep_p = ws / ".modport/out/integration-report.json"
        rep_doc = json.loads(rep_p.read_text(encoding="utf-8")) if rep_p.is_file() else {"schema_version": 1}
        rep_doc["build_status"] = "needs_fix"
        rep_doc["build_diagnostic"] = str(exc)[:6000]
        _write_out_json(ws, ".modport/out/integration-report.json", rep_doc)
        return {
            "status": "needs_fix",
            "needs_integration_fix": True,
            "merged_head_sha": merged_sha,
            "primary_jar_rel": "pending",
            "jar_count": 0,
            "alignment_status": "failed",
            **extra_fields,
        }


def execute_acceptance_preflight(ctx: StepContext, *, env: Any) -> dict[str, Any]:
    ws = ctx.workspace
    env_map = _unwrap_map(env)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    req_doc = locked_doc.get("request") if isinstance(locked_doc.get("request"), Mapping) else {}
    target_loader = str(env_map.get("target_loader") or req_doc.get("target_loader") or "neoforge").strip().lower()
    from .platform_files import win_long_path

    ws_lp = win_long_path(ws)
    excluded = {".git", ".gradle", ".modport", "build", "run", "runs", ".sdk-workspace-id", ".AgentAppinfo"}
    candidate_files = [
        p
        for p in sorted(ws_lp.rglob("*"))
        if p.is_file() and not p.is_symlink()
        and not any(part in excluded for part in p.relative_to(ws_lp).parts)
    ]
    if target_loader != "forge":
        forbidden_forge = [
            p.relative_to(ws_lp).as_posix()
            for p in candidate_files
            if p.stat().st_size <= 4 * 1024 * 1024
            and "net.minecraftforge" in p.read_text(encoding="utf-8", errors="replace").lower()
        ]
        if forbidden_forge:
            raise RuntimeError(f"forbidden_dependency: Forge imports remain in {forbidden_forge[:5]!r}")
    if target_loader != "fabric":
        fabric_forbidden = [
            p.relative_to(ws_lp).as_posix()
            for p in candidate_files
            if p.name == "fabric.mod.json"
            or p.name.endswith(".accesswidener")
            or (
                (p.name.endswith(".mixins.json") or p.suffix.lower() in {".java", ".kt", ".gradle", ".kts", ".toml"})
                and p.stat().st_size <= 4 * 1024 * 1024
                and "net.fabricmc" in p.read_text(encoding="utf-8", errors="replace").lower()
            )
        ]
        if fabric_forbidden:
            raise RuntimeError(f"forbidden_dependency: Fabric descriptors or net.fabricmc references remain in {fabric_forbidden[:5]!r}")
    if target_loader != "neoforge":
        neoforge_forbidden = [
            p.relative_to(ws_lp).as_posix()
            for p in candidate_files
            if p.name == "neoforge.mods.toml"
            or (
                (p.name.endswith(".mixins.json") or p.suffix.lower() in {".java", ".kt", ".gradle", ".kts", ".toml"})
                and p.stat().st_size <= 4 * 1024 * 1024
                and "net.neoforged" in p.read_text(encoding="utf-8", errors="replace").lower()
            )
        ]
        if neoforge_forbidden:
            raise RuntimeError(f"forbidden_dependency: NeoForge descriptors or net.neoforged references remain in {neoforge_forbidden[:5]!r}")
    if target_loader == "fabric":
        forge_desc = [p.relative_to(ws_lp).as_posix() for p in candidate_files if p.name in {"mods.toml", "neoforge.mods.toml"}]
        if forge_desc:
            raise RuntimeError(f"forbidden_dependency: Forge/NeoForge descriptors remain in {forge_desc[:5]!r}")

    java_ver = int(normalize_java_major(env_map.get("java_version")) or 21)
    if locked_doc and "sdk_version" in locked_doc:
        manifest = LockedManifest.from_mapping(locked_doc)
        java_ver = int(normalize_java_major(manifest.java_version) or manifest.java_version)
        reqs = target_build_requirements(manifest)
        props_p = ws / reqs["properties_file"]
        build_candidates = [ws / bf for bf in reqs.get("build_files", (reqs["build_file"],)) if (ws / bf).is_file()]
        if props_p.is_file() and build_candidates:
            prop_txt = props_p.read_text(encoding="utf-8", errors="replace")
            for k, expected_v in reqs["properties"].items():
                aliases = reqs.get("property_aliases", {}).get(k, [k])
                observed = [
                    m.group(1).strip()
                    for alias in aliases
                    for m in re.finditer(rf"(?m)^\s*{re.escape(alias)}\s*=\s*([^\r\n]*)$", prop_txt)
                ]
                if not observed or any(actual != expected_v for actual in observed):
                    raise RuntimeError(f"target_toolchain_mismatch: {k} does not match locked manifest")
            expected_java = normalize_java_major(reqs["java_version"]) or str(reqs["java_version"])
            declared_java = extract_declared_java_version(ws)
            if declared_java != expected_java:
                raise RuntimeError("target_toolchain_mismatch: Java toolchain does not match locked manifest")

    try:
        align_doc = _read_in_json(ws, ".modport/in/manifest-alignment-report.json")
    except (OSError, ValueError, RecursionError) as exc:
        raise RuntimeError(
            "manifest_alignment_failed: sealed manifest alignment report is unreadable or invalid JSON"
        ) from exc
    if align_doc.get("status") != "passed":
        raise RuntimeError("manifest_alignment_failed: sealed manifest alignment report is missing or did not pass")
    preflight_doc = {"schema_version": 1, "status": "passed", "java_version": java_ver, "forbidden_imports": []}
    _write_out_json(ws, ".modport/out/acceptance-preflight.json", preflight_doc)
    return {"status": "passed", "java_version": java_ver, "forbidden_imports": []}


def _resolve_probe_metadata(root: Path, probe: Any = None) -> dict[str, Any]:
    from .probe_lifecycle import locked_probe_dir

    p_map = _unwrap_map(probe)
    meta: dict[str, Any] = {}
    if p_map:
        if p_map.get("source"):
            meta["probe_source"] = str(p_map["source"])
        if "unverified_checks" in p_map:
            meta["probe_unverified_checks"] = [str(x) for x in (p_map.get("unverified_checks") or ())]
    if "probe_source" not in meta or "probe_unverified_checks" not in meta:
        manifest_path = locked_probe_dir(root) / "locked-probe-manifest.json"
        if manifest_path.is_file():
            try:
                doc = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(doc, Mapping):
                    if "probe_source" not in meta and doc.get("source"):
                        meta["probe_source"] = str(doc["source"])
                    if "probe_unverified_checks" not in meta and "unverified_checks" in doc:
                        meta["probe_unverified_checks"] = [str(x) for x in (doc.get("unverified_checks") or ())]
            except (OSError, json.JSONDecodeError):
                pass
    return meta


def execute_server_probe(
    ctx: StepContext,
    *,
    env: Any,
    source: Any,
    sealed_jars: list[tuple[str, Path]] | None = None,
    probe_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from .artifact_verification import extract_binary
    from .lifecycle import read_run_config_readonly
    from .manifest_alignment import extract_tree_manifest
    from .neoforge_probe import run_server_probe
    from .probe_contract import validate_probe_report_against_contract

    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map, env_map = _unwrap_map(source), _unwrap_map(env)
    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_mc = str(env_map.get("minecraft_version") or src_map.get("target_minecraft") or "").strip() or None
    source_manifest = _read_in_json(ws, ".modport/in/source-manifest.json") or extract_tree_manifest(ws, fallback_mod_id=mod_id)
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    manifest_obj = LockedManifest.from_mapping(locked_doc) if (locked_doc and "sdk_version" in locked_doc) else None
    target_loader = (
        manifest_obj.effective_target_loader if manifest_obj is not None
        else str(env_map.get("target_loader") or src_map.get("target_loader") or "neoforge").strip().lower()
    )
    expected_mods = list(target_manifest.get("declared_mod_ids") or ([mod_id] if mod_id else []))
    rt_sel = read_run_config_readonly(root).get("target_runtime_selection")

    eff_jars = sealed_jars if sealed_jars is not None else _materialize_sealed_jars(ctx, ws)
    probe_jars = _select_primary_probe_jars(eff_jars, mod_id=mod_id, target_loader=target_loader)
    probes: list[dict[str, Any]] = []
    rt_parent = root / "artifacts" / "artifact-runtime"
    rt_parent.mkdir(parents=True, exist_ok=True)
    for idx, (_rel, jar_p) in enumerate(probe_jars):
        with TemporaryDirectory(dir=rt_parent) as tmp:
            classes = Path(tmp) / "classes"
            extract_binary(jar_p, classes)
            raw = dict(run_server_probe(
                root,
                ws,
                execution_id=f"{ctx.ticket_id}-srv-{idx}",
                manifest=manifest_obj,
                mod_ids=expected_mods,
                cache_name="acceptance-probe-gradle-cache",
                binary_classes_dir=classes,
                run_gametest=bool(target_manifest.get("has_native_gametests")),
                package_index=(idx if len(probe_jars) > 1 else None),
                runtime_selection=rt_sel,
                cancel_check=ctx._cancel_check,
            ))
            if raw.get("process_executed") is True:
                c_errs = validate_probe_report_against_contract(
                    raw,
                    side="server",
                    expected_mods=expected_mods,
                    target_loader=target_loader,
                    target_minecraft=target_mc,
                    expect_pass=True,
                )
                if c_errs:
                    raw["status"] = "failed"
                    raw["contract_errors"] = c_errs
                    raw["errors"] = [*list(raw.get("errors") or ()), *c_errs]
            probes.append(raw)

    probe = _combined_gate(probes)
    raw_rt_regs = probe.get("runtime_registries")
    rt_regs_arg = dict(raw_rt_regs) if isinstance(raw_rt_regs, Mapping) else {}
    alignments = _align_packaged_jars(
        [jar_p for _rel, jar_p in eff_jars],
        source_manifest=source_manifest,
        target_manifest=target_manifest,
        mod_id=mod_id,
        target_minecraft=target_mc,
        target_loader=target_loader,
        runtime_registries=rt_regs_arg,
    )
    rt_align = _combined_gate(alignments)
    exec_ok = probe.get("process_executed") is True
    ok = probe.get("status") == "passed" and exec_ok and rt_align.get("status") == "passed"
    errors = list(probe.get("errors", [])) + ([] if exec_ok else ["server_probe_not_executed"]) + list(rt_align.get("errors", []))
    pending_scopes = list(PENDING_VERIFICATION_SCOPES)
    eff_probe_meta = dict(probe_meta) if isinstance(probe_meta, Mapping) else _resolve_probe_metadata(root)
    for extra in (eff_probe_meta.get("probe_unverified_checks") or ()):
        tag = f"probe:{extra}"
        if tag not in pending_scopes:
            pending_scopes.append(tag)
    report_doc = {
        "schema_version": 1,
        "kind": "neoforge_server_probe_gate",
        "status": "passed" if ok else "failed",
        "probe": probe,
        "runtime_alignment": rt_align,
        "errors": errors,
        "acceptance_status": "unverified",
        "pending_verification": pending_scopes,
        **({"probe_source": eff_probe_meta["probe_source"]} if eff_probe_meta.get("probe_source") else {}),
        **({"probe_unverified_checks": list(eff_probe_meta["probe_unverified_checks"])} if "probe_unverified_checks" in eff_probe_meta else {}),
    }
    if not ok:
        log_tail = _probe_failure_log_tail(root, probe)
        if log_tail:
            report_doc["log_tail"] = log_tail
        _write_out_json(ws, ".modport/out/neoforge-server-probe-report.json", report_doc)
        _publish_failure_diagnostic(
            root,
            "neoforge-server-probe-report.json",
            json.dumps(report_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
        tail_suffix = f"\n{log_tail[:3000]}" if log_tail else ""
        raise RuntimeError(f"neoforge_server_probe_failed: {'; '.join(errors) or 'server probe failed'}{tail_suffix}")
    _write_out_json(ws, ".modport/out/neoforge-server-probe-report.json", report_doc)
    _clear_failure_diagnostic(root, "neoforge-server-probe-report.json")
    return {
        "status": "passed",
        "process_executed": bool(probe.get("process_executed", True)),
        "loaded_mods": [str(m) for m in (probe.get("loaded_mods") or ())],
        "errors": [],
    }


def execute_client_smoke(
    ctx: StepContext,
    *,
    source: Any,
    env: Any = None,
    sealed_jars: list[tuple[str, Path]] | None = None,
    probe_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from .artifact_verification import extract_binary
    from .lifecycle import read_run_config_readonly
    from .manifest_alignment import extract_tree_manifest
    from .neoforge_probe import run_client_probe
    from .probe_contract import validate_probe_report_against_contract

    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    env_map = _unwrap_map(env)
    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    manifest_obj = LockedManifest.from_mapping(locked_doc) if (locked_doc and "sdk_version" in locked_doc) else None
    target_mc = (
        str(
            env_map.get("minecraft_version")
            or src_map.get("target_minecraft")
            or (manifest_obj.minecraft_version if manifest_obj is not None else "")
            or ""
        ).strip()
        or None
    )
    target_loader = (
        manifest_obj.effective_target_loader if manifest_obj is not None
        else str(env_map.get("target_loader") or src_map.get("target_loader") or "neoforge").strip().lower()
    )
    expected_mods = list(target_manifest.get("declared_mod_ids") or ([mod_id] if mod_id else []))
    rt_sel = read_run_config_readonly(root).get("target_runtime_selection")

    eff_jars = sealed_jars if sealed_jars is not None else _materialize_sealed_jars(ctx, ws)
    probe_jars = _select_primary_probe_jars(eff_jars, mod_id=mod_id, target_loader=target_loader)
    probes: list[dict[str, Any]] = []
    rt_parent = root / "artifacts" / "artifact-runtime"
    rt_parent.mkdir(parents=True, exist_ok=True)
    for idx, (_rel, jar_p) in enumerate(probe_jars):
        with TemporaryDirectory(dir=rt_parent) as tmp:
            classes = Path(tmp) / "classes"
            extract_binary(jar_p, classes)
            raw = dict(run_client_probe(
                root,
                ws,
                execution_id=f"{ctx.ticket_id}-cli-{idx}",
                manifest=manifest_obj,
                mod_ids=expected_mods,
                cache_name="acceptance-client-gradle-cache",
                binary_classes_dir=classes,
                package_index=(idx if len(probe_jars) > 1 else None),
                runtime_selection=rt_sel,
                cancel_check=ctx._cancel_check,
            ))
            if raw.get("process_executed") is True:
                c_errs = validate_probe_report_against_contract(
                    raw,
                    side="client",
                    expected_mods=expected_mods,
                    target_loader=target_loader,
                    target_minecraft=target_mc,
                    expect_pass=True,
                )
                if c_errs:
                    raw["status"] = "failed"
                    raw["contract_errors"] = c_errs
                    raw["errors"] = [*list(raw.get("errors") or ()), *c_errs]
            probes.append(raw)

    probe = _combined_gate(probes)
    reached_title = bool(probe.get("reached_title"))
    exec_ok = probe.get("process_executed") is True
    ok = probe.get("status") == "passed" and exec_ok and reached_title
    errors = list(probe.get("errors", [])) + ([] if exec_ok else ["client_probe_not_executed"])
    pending_scopes = list(PENDING_VERIFICATION_SCOPES)
    eff_probe_meta = dict(probe_meta) if isinstance(probe_meta, Mapping) else _resolve_probe_metadata(root)
    for extra in (eff_probe_meta.get("probe_unverified_checks") or ()):
        tag = f"probe:{extra}"
        if tag not in pending_scopes:
            pending_scopes.append(tag)
    report_doc = {
        "schema_version": 1,
        "kind": "neoforge_client_probe_gate",
        "status": "passed" if ok else "failed",
        "probe": probe,
        "reached_title": reached_title,
        "errors": errors,
        "acceptance_status": "unverified",
        "pending_verification": pending_scopes,
        **({"probe_source": eff_probe_meta["probe_source"]} if eff_probe_meta.get("probe_source") else {}),
        **({"probe_unverified_checks": list(eff_probe_meta["probe_unverified_checks"])} if "probe_unverified_checks" in eff_probe_meta else {}),
    }
    if not ok:
        log_tail = _probe_failure_log_tail(root, probe)
        if log_tail:
            report_doc["log_tail"] = log_tail
        _write_out_json(ws, ".modport/out/neoforge-client-probe-report.json", report_doc)
        _publish_failure_diagnostic(
            root,
            "neoforge-client-probe-report.json",
            json.dumps(report_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
        tail_suffix = f"\n{log_tail[:3000]}" if log_tail else ""
        raise RuntimeError(f"neoforge_client_probe_failed: {'; '.join(errors) or 'client TitleScreen probe failed'}{tail_suffix}")
    _write_out_json(ws, ".modport/out/neoforge-client-probe-report.json", report_doc)
    _clear_failure_diagnostic(root, "neoforge-client-probe-report.json")
    return {
        "status": "passed",
        "process_executed": bool(probe.get("process_executed", True)),
        "reached_title": True,
        "loaded_mods": [str(m) for m in (probe.get("loaded_mods") or ())],
    }


@triad_step("target_verify")
def step_target_verify(
    ctx: StepContext,
    *,
    source: Any,
    env: Any,
    build: Any = None,
    scope: str | None = None,
    base_commit: Any = None,
    probe: Any = None,
) -> dict[str, Any]:
    """Unified preflight, server boot/registry probe, client TitleScreen smoke, and artifact verification."""
    from .artifact_verification import execute_artifact_verification

    del base_commit
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    probe_meta = _resolve_probe_metadata(root, probe)
    src_map = _unwrap_map(source)
    mode = str(src_map.get("workflow_mode") or "")
    has_handoff_input = (
        mode == "artifact_verification"
        or (
            build is None
            and (
                (ws / ".modport/in/handoff.jar").is_file()
                or (root / "artifacts" / "artifact-input.json").is_file()
                or "handoff_jar" in (getattr(source, "artifacts", None) or {})
            )
        )
    )
    if has_handoff_input:
        return execute_artifact_verification(ctx, source=source, env=env, probe_meta=probe_meta)

    _materialize_build_inputs_from_snapshot(ws, build)
    pref = execute_acceptance_preflight(ctx, env=env)
    try:
        align_doc = _read_in_json(ws, ".modport/in/manifest-alignment-report.json")
    except (OSError, ValueError, RecursionError) as exc:
        raise RuntimeError(
            "manifest_alignment_failed: sealed manifest alignment report is unreadable or invalid JSON"
        ) from exc
    if align_doc.get("status") != "passed":
        raise RuntimeError("manifest_alignment_failed: sealed manifest alignment report is missing or did not pass")
    _write_out_json(ws, ".modport/out/manifest-alignment-report.json", align_doc)

    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    eff_scope = str(scope or "")
    if not eff_scope:
        if locked_doc and "sdk_version" in locked_doc:
            eff_scope = LockedManifest.from_mapping(locked_doc).request.validation_scope
        else:
            eff_scope = "full"

    if eff_scope != "full":
        unverified_doc = {
            "schema_version": 1,
            "status": "unverified",
            "probe": {"status": "unverified", "process_executed": False},
            "process_executed": False,
            "acceptance_status": "unverified",
        }
        _write_out_json(ws, ".modport/out/neoforge-server-probe-report.json", unverified_doc)
        _write_out_json(ws, ".modport/out/neoforge-client-probe-report.json", unverified_doc)
        return {
            "preflight_status": "passed",
            "alignment_status": "passed",
            "server_probe_status": "unverified",
            "client_probe_status": "unverified",
            "java_version": int(pref["java_version"]),
            "forbidden_imports": [],
        }

    sealed_jars = _materialize_sealed_jars(ctx, ws)
    srv = execute_server_probe(ctx, env=env, source=source, sealed_jars=sealed_jars, probe_meta=probe_meta)
    cli = execute_client_smoke(ctx, source=source, env=env, sealed_jars=sealed_jars, probe_meta=probe_meta)
    verify_res: dict[str, Any] = {
        "preflight_status": "passed",
        "alignment_status": "passed",
        "server_probe_status": "passed",
        "client_probe_status": "passed",
        "java_version": int(pref["java_version"]),
        "forbidden_imports": [],
        "loaded_mods": list(srv["loaded_mods"]),
        "reached_title": bool(cli["reached_title"]),
    }
    if probe_meta.get("probe_source"):
        verify_res["probe_source"] = str(probe_meta["probe_source"])
    if "probe_unverified_checks" in probe_meta:
        verify_res["probe_unverified_checks"] = list(probe_meta["probe_unverified_checks"])
    return verify_res


@triad_step("delivery")
def step_delivery(
    ctx: StepContext,
    *,
    source: Any,
    env: Any,
    build: Any,
    verify: Any,
    base_commit: Any = None,
) -> dict[str, Any]:
    from .desktop_local_source import export_verified_tree_to_local_workspace
    from .manifest_alignment import extract_tree_manifest
    from .workspace import workspace_spec

    del base_commit
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    _materialize_build_inputs_from_snapshot(ws, build)
    src_map, env_map, ver_map = _unwrap_map(source), _unwrap_map(env), _unwrap_map(verify)
    if ver_map.get("preflight_status") != "passed":
        raise RuntimeError("preflight_failed: acceptance preflight did not pass")

    try:
        sealed_align = _read_in_json(ws, ".modport/in/manifest-alignment-report.json")
    except (OSError, ValueError, RecursionError) as exc:
        raise RuntimeError(
            "manifest_alignment_failed: sealed manifest-alignment-report.json is unreadable or invalid JSON"
        ) from exc
    if sealed_align.get("status") != "passed":
        raise RuntimeError("manifest_alignment_failed: sealed manifest-alignment-report.json did not pass")

    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_mc = str(env_map.get("minecraft_version") or src_map.get("target_minecraft") or "").strip() or None
    source_manifest = _read_in_json(ws, ".modport/in/source-manifest.json") or extract_tree_manifest(ws, fallback_mod_id=mod_id)
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)

    target_loader = str(env_map.get("target_loader") or src_map.get("target_loader") or "neoforge").strip().lower()
    sealed_jars = _materialize_sealed_jars(ctx, ws)
    rechecks = _align_packaged_jars(
        [jar_p for _rel, jar_p in sealed_jars],
        source_manifest=source_manifest,
        target_manifest=target_manifest,
        mod_id=mod_id,
        target_minecraft=target_mc,
        target_loader=target_loader,
    )
    recheck_gate = _combined_gate(rechecks)
    if recheck_gate.get("status") != "passed":
        raise RuntimeError(f"manifest_alignment_failed: sealed JARs disagree with terminal workspace ({recheck_gate.get('errors')})")

    srv_st = str(ver_map.get("server_probe_status") or "unverified")
    cli_st = str(ver_map.get("client_probe_status") or "unverified")
    full_scope = srv_st != "unverified" or cli_st != "unverified"
    if full_scope:
        if srv_st != "passed":
            raise RuntimeError("neoforge_server_probe_failed: server probe did not execute and pass")
        if cli_st != "passed" or ver_map.get("reached_title") is False:
            raise RuntimeError("neoforge_client_probe_failed: client smoke probe did not execute and pass")
        ver_arts = _extract_snapshot_artifacts(verify)
        for art_key, out_name in (
            ("neoforge_server_probe_report", "neoforge-server-probe-report.json"),
            ("neoforge_client_probe_report", "neoforge-client-probe-report.json"),
        ):
            handle = ver_arts.get(art_key)
            if handle is not None and callable(getattr(handle, "read_json", None)):
                pdoc = handle.read_json()
                if not isinstance(pdoc, Mapping) or pdoc.get("status") != "passed" or ((pdoc.get("probe") or {}).get("process_executed") is False):
                    raise RuntimeError(f"{art_key}_failed: sealed probe report did not execute and pass")
                atomic_publish_file(root / "artifacts" / out_name, json.dumps(dict(pdoc), indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    atomic_publish_file(root / "artifacts" / "manifest-alignment-report.json", json.dumps(sealed_align, indent=2, sort_keys=True, ensure_ascii=False) + "\n")

    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    req_doc = locked_doc.get("request") if isinstance(locked_doc.get("request"), Mapping) else {}
    user_output_dir = Path(str(req_doc["output_dir"])).resolve() if isinstance(req_doc, Mapping) and req_doc.get("output_dir") else None

    exported_jars: list[dict[str, Any]] = []
    pkg_export_root = root / "artifacts" / "packages"
    for rel, jar_p in sealed_jars:
        safe_rel = Path(rel)
        if safe_rel.is_absolute() or ".." in safe_rel.parts:
            safe_rel = Path(jar_p.name)
        dest_run_jar = pkg_export_root / safe_rel
        atomic_publish_file(dest_run_jar, jar_p.read_bytes(), mode=0o644)
        if user_output_dir is not None:
            atomic_publish_file(user_output_dir / safe_rel.name, jar_p.read_bytes(), mode=0o644)
        exported_jars.append({
            "name": jar_p.name,
            "relative_path": f"artifacts/packages/{safe_rel.as_posix()}",
            "size_bytes": dest_run_jar.stat().st_size,
        })

    local_sync = None
    if (ws_spec := workspace_spec(root)) is not None:
        local_sync = export_verified_tree_to_local_workspace(ws, ws_spec)

    terminal_status = "succeeded" if full_scope else "unverified"
    probe_meta = _resolve_probe_metadata(root)
    eff_probe_source = ver_map.get("probe_source") or probe_meta.get("probe_source")
    eff_probe_unverified = list(
        ver_map["probe_unverified_checks"]
        if "probe_unverified_checks" in ver_map
        else (probe_meta.get("probe_unverified_checks") or ())
    )
    pending_scopes = list(PENDING_VERIFICATION_SCOPES)
    for extra in eff_probe_unverified:
        tag = f"probe:{extra}"
        if tag not in pending_scopes:
            pending_scopes.append(tag)
    report: dict[str, Any] = {
        "schema_version": 1, "status": terminal_status, "hard_gates_status": "passed",
        "acceptance_status": "unverified", "pending_verification": pending_scopes,
        "candidate_commit": ctx.base_sha, "target_commit": ctx.base_sha,
        "jars": exported_jars, "local_workspace_sync": local_sync, "events": ".modport/sdk/state.sqlite3",
    }
    if eff_probe_source:
        report["probe_source"] = str(eff_probe_source)
    if eff_probe_unverified or "probe_unverified_checks" in ver_map:
        report["probe_unverified_checks"] = [str(x) for x in eff_probe_unverified]
    encoded = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_publish_file(ws / ".modport/out/delivery-report.json", encoded)
    atomic_publish_file(root / "artifacts" / "delivery-report.json", encoded)
    deliv_out: dict[str, Any] = {
        "status": terminal_status,
        "hard_gates_status": "passed",
        "acceptance_status": "unverified",
        "jars": exported_jars,
    }
    if eff_probe_source:
        deliv_out["probe_source"] = str(eff_probe_source)
    if eff_probe_unverified or "probe_unverified_checks" in ver_map:
        deliv_out["probe_unverified_checks"] = [str(x) for x in eff_probe_unverified]
    return deliv_out
