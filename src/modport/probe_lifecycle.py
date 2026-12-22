"""Host-owned probe preparation, compilation, baseline + negative-control validation, and locking."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

from dispatcher_sdk.workflows import StepContext

from .models import LockedManifest
from .neoforge_probe import (
    _safe_execution_token,
    _select_probe_templates,
    build_probe_init_script,
    run_client_probe,
    run_server_probe,
    stage_probe_support,
)
from .platform_files import atomic_write
from .platform_matrix import normalize_loader
from .probe_cache import publish_cached_probe, read_cached_probe
from .probe_contract import (
    HOST_BLOCKER_PROBE_PHASES,
    PROBE_CONTRACT_VERSION,
    expected_probe_files,
    is_mc_26_neoforge_target,
    probe_contract_document,
    validate_probe_report_against_contract,
    validate_probe_source_tree,
)
from .probe_fixtures import (
    MISSING_MOD_CONTROL_ID,
    NEGCTRL_MOD_ID,
    build_negctrl_init_fragment,
    expected_negative_control_assertions,
    stage_negative_control_fixture,
)
from .triad_contracts import run_dir_from_ctx, triad_step


LOCKED_PROBE_REL = "artifacts/harness-wiring/locked-probe"
_LOG_TAIL_CHARS = 6000


def _read_in_json(ws: Path, rel: str) -> dict[str, Any]:
    path = ws / rel
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return dict(loaded) if isinstance(loaded, Mapping) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_out_json(ws: Path, rel: str, payload: Mapping[str, Any]) -> None:
    path = ws / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))


def _unwrap_map(value: Any) -> Mapping[str, Any]:
    data = getattr(value, "data", value)
    return data if isinstance(data, Mapping) else {}


def _make_tree_writable(path: Path) -> None:
    if not path.exists():
        return
    for item in [path, *path.rglob("*")]:
        if item.is_symlink():
            continue
        try:
            mode = item.stat().st_mode
            item.chmod(mode | stat.S_IWUSR | (stat.S_IXUSR if item.is_dir() else 0))
        except OSError:
            pass


def _make_files_readonly(path: Path) -> None:
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            try:
                item.chmod(0o444)
            except OSError:
                pass


def locked_probe_dir(root: Path) -> Path:
    """Return the host-owned read-only locked probe directory for a Run."""
    return root / LOCKED_PROBE_REL


def lock_probe_files(
    root: Path,
    files: Mapping[str, str],
    *,
    target_loader: str,
    target_minecraft: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> Path:
    """Validate and atomically publish probe files into the host-owned locked-probe directory."""
    eff_mc = str(target_minecraft or (metadata or {}).get("target_minecraft") or "").strip() or None
    wiring_root = root / "artifacts" / "harness-wiring"
    wiring_root.mkdir(parents=True, exist_ok=True)
    target = locked_probe_dir(root)
    staging = Path(tempfile.mkdtemp(prefix=".locked-probe.tmp-", dir=wiring_root))
    try:
        for rel in expected_probe_files(target_loader, eff_mc):
            if rel not in files:
                raise ValueError(f"cannot lock probe missing required file {rel}")
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(dest, str(files[rel]).encode("utf-8"))
        errs = validate_probe_source_tree(staging, target_loader=target_loader, target_minecraft=eff_mc)
        if errs:
            raise ValueError(f"refusing to lock invalid probe: {'; '.join(errs)}")
        manifest_payload = {
            "schema_version": 1,
            "contract_version": PROBE_CONTRACT_VERSION,
            "target_loader": normalize_loader(target_loader),
            "locked_at": time.time(),
            **dict(metadata or {}),
        }
        atomic_write(
            staging / "locked-probe-manifest.json",
            (json.dumps(manifest_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"),
        )
        _make_files_readonly(staging)
        backup: Path | None = None
        if target.exists():
            backup = Path(tempfile.mkdtemp(prefix=".locked-probe.old-", dir=wiring_root))
            backup.rmdir()
            os.replace(target, backup)
        try:
            os.replace(staging, target)
        except BaseException:
            if backup is not None and backup.exists() and not target.exists():
                os.replace(backup, target)
            raise
        finally:
            if backup is not None and backup.exists():
                _make_tree_writable(backup)
                shutil.rmtree(backup, ignore_errors=True)
    finally:
        if staging.exists():
            _make_tree_writable(staging)
            shutil.rmtree(staging, ignore_errors=True)
    return target


def _write_probe_files_to_dir(dest: Path, files: Mapping[str, str]) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    resolved = dest.resolve()
    for rel, content in files.items():
        target = (dest / rel).resolve()
        if not target.is_relative_to(resolved):
            raise ValueError(f"probe file path escapes target dir: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, str(content).encode("utf-8"))
    return dest


def _extract_mdk_mod_id(mdk_dir: Path) -> str:
    props = mdk_dir / "gradle.properties"
    if props.is_file():
        for line in props.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped.startswith("mod_id="):
                val = stripped.split("=", 1)[1].strip()
                if val:
                    return val
    return "examplemod"


def _patch_mdk_gradle_properties(mdk_dir: Path, manifest: LockedManifest | Mapping[str, Any]) -> None:
    props = mdk_dir / "gradle.properties"
    if not props.is_file():
        return
    mc_ver = (
        getattr(manifest, "minecraft_version", None)
        or (manifest.get("minecraft_version") if isinstance(manifest, Mapping) else None)
    )
    neo_ver = (
        getattr(manifest, "neoforge_version", None)
        or (manifest.get("neoforge_version") if isinstance(manifest, Mapping) else None)
    )
    lines = props.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[str] = []
    for line in lines:
        if mc_ver and re.match(r"^\s*minecraft_version\s*=", line):
            out.append(f"minecraft_version={mc_ver}")
        elif neo_ver and re.match(r"^\s*neo_version\s*=", line):
            out.append(f"neo_version={neo_ver}")
        else:
            out.append(line)
    props.write_text("\n".join(out) + "\n", encoding="utf-8")


def prepare_mdk_probe_workspace(
    root: Path,
    dest: Path,
    manifest: LockedManifest | Mapping[str, Any],
    *,
    cancel_check: Any = None,
) -> tuple[Path, str]:
    """Copy the locked MDK skeleton into a clean disposable directory for probe validation."""
    mdk_src = root / "toolchains" / "mdk"
    if not mdk_src.is_dir() or mdk_src.is_symlink():
        from .build_environment import ensure_locked_mdk_materialized

        mdk_src = ensure_locked_mdk_materialized(root, manifest, cancel_check=cancel_check)
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    ignored = shutil.ignore_patterns(".git", "build", ".gradle", "run", "runs", ".modport")
    shutil.copytree(mdk_src, dest, symlinks=False, ignore=ignored)
    _patch_mdk_gradle_properties(dest, manifest)
    gradlew = dest / "gradlew"
    if gradlew.is_file():
        gradlew.chmod(gradlew.stat().st_mode | 0o111)
    return dest, _extract_mdk_mod_id(dest)


def _is_host_sandbox_or_cache_failure(log_text: str) -> bool:
    if not log_text:
        return False
    if any(
        marker in log_text
        for marker in (
            "native sandbox unavailable:",
            "AppContainer temporary directory missing:",
            "Could not create cache directory:",
        )
    ):
        return True
    return "gradle-launch.py" in log_text and any(
        err in log_text for err in ("PermissionError:", "[WinError 5]", "OSError:")
    )


def _run_mdk_compile_tasks(
    root: Path,
    mdk_ws: Path,
    *,
    init_text: str,
    init_name: str,
    tasks: Sequence[str],
    log_path: Path,
    execution_id: str,
    manifest: Any,
    cache_name: str = "probe-validate-gradle-cache",
    timeout_seconds: float = 600.0,
    cancel_check: Any = None,
) -> dict[str, Any]:
    from .build_environment import _exec, _locked_java_executable, _locked_java_home, _sandboxed_build_command

    init_path = root / "artifacts" / "harness-wiring" / init_name
    init_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(init_path, init_text.encode("utf-8"))
    init_arg = str(init_path.resolve()) if (os.name == "nt" or sys.platform == "darwin") else f"/modport-wiring/{init_name}"
    workload = [
        "bash", "/workspace/gradlew", "--no-daemon", "--no-configuration-cache",
        "--init-script", init_arg, *tasks,
    ]
    try:
        java_home = (
            _locked_java_executable(root, manifest).parent.parent
            if getattr(manifest, "java_toolchain", None)
            else _locked_java_home(root)
        )
        args = _sandboxed_build_command(
            root,
            mdk_ws,
            workload,
            cache_name=cache_name,
            java_home=java_home,
            timeout_seconds=float(timeout_seconds),
            environment={"MODPORT_EXECUTION_ID": execution_id},
        )
        completed = _exec(args, cwd=root, log=log_path, timeout=float(timeout_seconds), cancel_check=cancel_check)
    except TimeoutError:
        return {"status": "failed", "exit_code": 124, "error_code": "budget_exhausted", "log_tail": "budget exhausted"}
    except RuntimeError as exc:
        return {"status": "failed", "exit_code": 1, "error_code": "build_sandbox_unavailable", "log_tail": str(exc)}
    except subprocess.TimeoutExpired as exc:
        raw = "".join(
            v.decode("utf-8", errors="replace") if isinstance(v, bytes) else (v or "")
            for v in (exc.stdout, exc.stderr)
        )
        return {"status": "failed", "exit_code": 124, "error_code": "compile_timeout", "log_tail": raw[-_LOG_TAIL_CHARS:]}

    log_text = completed.stdout or ""
    return {
        "status": "passed" if completed.returncode == 0 else "failed",
        "exit_code": int(completed.returncode),
        "error_code": (
            None
            if completed.returncode == 0
            else ("build_sandbox_unavailable" if _is_host_sandbox_or_cache_failure(log_text) else "compile_failed")
        ),
        "log_tail": log_text[-_LOG_TAIL_CHARS:],
        "log_path": str(log_path),
    }


def compile_probe_against_mdk(
    root: Path,
    mdk_ws: Path,
    probe_files: Mapping[str, str],
    *,
    execution_id: str,
    manifest: Any,
    target_loader: str,
    target_minecraft: str | None,
    cancel_check: Any = None,
) -> dict[str, Any]:
    """Compile both server and client probe classes against the clean MDK project."""
    staged = stage_probe_support(
        root,
        f"{execution_id}-compile",
        target_loader=target_loader,
        target_minecraft=target_minecraft,
        probe_files=probe_files,
        use_locked_probe=False,
    )
    init_text = build_probe_init_script(
        side="client",
        execution_id=f"{execution_id}-compile",
        nonce=secrets.token_hex(12),
        expected_mods=[],
        sandbox_src_dir=staged["sandbox_src_dir"],
        sandbox_resources_dir=staged["sandbox_resources_dir"],
        target_loader=target_loader,
        target_minecraft=target_minecraft,
    )
    safe_id = _safe_execution_token(execution_id)
    log_path = root / "logs" / f"probe-compile-{safe_id}.log"
    return _run_mdk_compile_tasks(
        root,
        mdk_ws,
        init_text=init_text,
        init_name=f"{safe_id}-probe-compile.init.gradle",
        tasks=[":compileModportProbeJava", ":modportProbeJar"],
        log_path=log_path,
        execution_id=f"{execution_id}-compile",
        manifest=manifest,
        cancel_check=cancel_check,
    )


def compile_negctrl_against_mdk(
    root: Path,
    mdk_ws: Path,
    *,
    execution_id: str,
    manifest: Any,
    target_loader: str,
    target_minecraft: str | None,
    cancel_check: Any = None,
) -> tuple[dict[str, str] | None, dict[str, Any]]:
    """Stage and compile the host negative-control fixture mod; returns (staged, compile_result)."""
    staged = stage_negative_control_fixture(
        root,
        f"{execution_id}-negctrl",
        target_loader=target_loader,
        target_minecraft=target_minecraft,
    )
    if staged is None:
        return None, {"status": "unverified", "reason": "no_host_fixture_for_target"}
    init_text = build_negctrl_init_fragment(
        side="client",
        sandbox_src_dir=staged["sandbox_src_dir"],
        sandbox_resources_dir=staged["sandbox_resources_dir"],
        target_loader=target_loader,
    )
    safe_id = _safe_execution_token(execution_id)
    log_path = root / "logs" / f"probe-negctrl-compile-{safe_id}.log"
    res = _run_mdk_compile_tasks(
        root,
        mdk_ws,
        init_text=init_text,
        init_name=f"{safe_id}-negctrl-compile.init.gradle",
        tasks=[":compileModportNegctrlJava", ":modportNegctrlJar"],
        log_path=log_path,
        execution_id=f"{execution_id}-negctrl-compile",
        manifest=manifest,
        cancel_check=cancel_check,
    )
    if res.get("status") != "passed":
        err_code = str(res.get("error_code") or "compile_failed")
        if err_code != "compile_failed":
            return staged, {
                "status": "failed",
                "error_code": err_code,
                "log_tail": res.get("log_tail", ""),
            }
        return staged, {
            "status": "unverified",
            "reason": "host_fixture_compile_incompatible",
            "log_tail": res.get("log_tail", ""),
        }
    return staged, {"status": "passed"}


def _read_log_tail(root: Path, summary: Mapping[str, Any]) -> str:
    lp = summary.get("log_path")
    if not isinstance(lp, str) or not lp:
        return ""
    path = Path(lp) if Path(lp).is_absolute() else (root / lp)
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-_LOG_TAIL_CHARS:]
    except OSError:
        return ""


def validate_probe_candidate(
    root: Path,
    probe_files: Mapping[str, str],
    *,
    manifest: LockedManifest | Mapping[str, Any],
    execution_id: str,
    runtime_selection: Mapping[str, Any] | None = None,
    cancel_check: Any = None,
) -> dict[str, Any]:
    """Run full host validation on a candidate probe: static + compile + baseline + negative controls."""
    target_loader = normalize_loader(
        str(
            getattr(manifest, "effective_target_loader", None)
            or (manifest.get("target_loader") if isinstance(manifest, Mapping) else None)
            or "neoforge"
        )
    )
    target_mc = (
        getattr(manifest, "minecraft_version", None)
        or (manifest.get("minecraft_version") if isinstance(manifest, Mapping) else None)
    )
    safe_id = _safe_execution_token(execution_id)
    val_root = root / "artifacts" / "probe-validation" / safe_id
    checks: dict[str, Any] = {}
    unverified_checks: list[str] = []

    try:
        src_dir = _write_probe_files_to_dir(val_root / "candidate", probe_files)
        static_errs = validate_probe_source_tree(
            src_dir, target_loader=target_loader, target_minecraft=str(target_mc) if target_mc else None
        )
        checks["static_contract"] = {"status": "failed" if static_errs else "passed", "errors": static_errs}
        if static_errs:
            return {
                "status": "failed",
                "phase": "static_contract",
                "errors": static_errs,
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": "",
            }

        try:
            mdk_ws, baseline_mod_id = prepare_mdk_probe_workspace(
                root, val_root / "mdk", manifest, cancel_check=cancel_check
            )
        except FileNotFoundError as exc:
            return {
                "status": "failed",
                "phase": "mdk_missing",
                "errors": [str(exc)],
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": "",
            }

        # 1. Early compile check (both server & client sources)
        comp = compile_probe_against_mdk(
            root,
            mdk_ws,
            probe_files,
            execution_id=execution_id,
            manifest=manifest,
            target_loader=target_loader,
            target_minecraft=target_mc,
            cancel_check=cancel_check,
        )
        checks["compile"] = {"status": comp["status"], "exit_code": comp.get("exit_code")}
        if comp["status"] != "passed":
            comp_code = str(comp.get("error_code") or "")
            comp_phase = comp_code if comp_code in HOST_BLOCKER_PROBE_PHASES else "compile"
            return {
                "status": "failed",
                "phase": comp_phase,
                "errors": [f"probe compilation failed (exit={comp.get('exit_code')}, code={comp.get('error_code')})"],
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": str(comp.get("log_tail") or ""),
            }

        def _host_blocker_phase(summary: Mapping[str, Any]) -> str | None:
            err_code = str(summary.get("error_code") or "")
            if err_code in HOST_BLOCKER_PROBE_PHASES and summary.get("process_executed") is False:
                return err_code
            if summary.get("status") != "passed" and not summary.get("loaded_mods"):
                if _is_host_sandbox_or_cache_failure(_read_log_tail(root, summary)):
                    return "build_sandbox_unavailable"
            return None

        # 2. Baseline server probe
        srv = run_server_probe(
            root,
            mdk_ws,
            execution_id=f"{execution_id}-base-srv",
            manifest=manifest,
            mod_ids=[baseline_mod_id],
            cache_name="probe-validate-gradle-cache",
            runtime_selection=runtime_selection,
            cancel_check=cancel_check,
            probe_files=probe_files,
            use_locked_probe=False,
            log_path_override=root / "logs" / f"probe-validate-base-srv-{safe_id}.log",
            write_workspace_summary=False,
            fatal_only_log_scan=True,
            discard_runtime_tx=True,
        )
        if (blk := _host_blocker_phase(srv)) is not None:
            checks["baseline_server"] = {"status": "failed", "errors": [str(srv.get("detail") or blk)]}
            return {
                "status": "failed",
                "phase": blk,
                "errors": [str(srv.get("detail") or blk)],
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": _read_log_tail(root, srv),
            }
        srv_errs = validate_probe_report_against_contract(
            srv,
            side="server",
            expected_mods=[baseline_mod_id],
            target_loader=target_loader,
            target_minecraft=target_mc,
            expect_pass=True,
        )
        checks["baseline_server"] = {"status": "failed" if srv_errs else "passed", "errors": srv_errs}
        if srv_errs:
            return {
                "status": "failed",
                "phase": "baseline_server",
                "errors": srv_errs,
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": _read_log_tail(root, srv),
            }

        # 3. Baseline client probe
        cli = run_client_probe(
            root,
            mdk_ws,
            execution_id=f"{execution_id}-base-cli",
            manifest=manifest,
            mod_ids=[baseline_mod_id],
            cache_name="probe-validate-gradle-cache",
            runtime_selection=runtime_selection,
            cancel_check=cancel_check,
            probe_files=probe_files,
            use_locked_probe=False,
            log_path_override=root / "logs" / f"probe-validate-base-cli-{safe_id}.log",
            write_workspace_summary=False,
            fatal_only_log_scan=True,
            discard_runtime_tx=True,
        )
        if (blk := _host_blocker_phase(cli)) is not None:
            checks["baseline_client"] = {"status": "failed", "errors": [str(cli.get("detail") or blk)]}
            return {
                "status": "failed",
                "phase": blk,
                "errors": [str(cli.get("detail") or blk)],
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": _read_log_tail(root, cli),
            }
        cli_errs = validate_probe_report_against_contract(
            cli,
            side="client",
            expected_mods=[baseline_mod_id],
            target_loader=target_loader,
            target_minecraft=target_mc,
            expect_pass=True,
        )
        checks["baseline_client"] = {"status": "failed" if cli_errs else "passed", "errors": cli_errs}
        if cli_errs:
            return {
                "status": "failed",
                "phase": "baseline_client",
                "errors": cli_errs,
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": _read_log_tail(root, cli),
            }

        # 4. Negative Control 1: missing-mod detection (universal across all versions/loaders)
        missing_srv = run_server_probe(
            root,
            mdk_ws,
            execution_id=f"{execution_id}-negctrl-missing",
            manifest=manifest,
            mod_ids=[baseline_mod_id, MISSING_MOD_CONTROL_ID],
            cache_name="probe-validate-gradle-cache",
            runtime_selection=runtime_selection,
            cancel_check=cancel_check,
            probe_files=probe_files,
            use_locked_probe=False,
            log_path_override=root / "logs" / f"probe-validate-negctrl-missing-{safe_id}.log",
            write_workspace_summary=False,
            fatal_only_log_scan=True,
            discard_runtime_tx=True,
        )
        if (blk := _host_blocker_phase(missing_srv)) is not None:
            checks["negative_control_missing_mod"] = {"status": "failed", "errors": [str(missing_srv.get("detail") or blk)]}
            return {
                "status": "failed",
                "phase": blk,
                "errors": [str(missing_srv.get("detail") or blk)],
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": _read_log_tail(root, missing_srv),
            }
        missing_errs = validate_probe_report_against_contract(
            missing_srv,
            side="server",
            expected_mods=[baseline_mod_id, MISSING_MOD_CONTROL_ID],
            target_loader=target_loader,
            target_minecraft=target_mc,
            expect_pass=False,
            expected_missing_mods=[MISSING_MOD_CONTROL_ID],
        )
        checks["negative_control_missing_mod"] = {
            "status": "failed" if missing_errs else "passed",
            "errors": missing_errs,
        }
        if missing_errs:
            return {
                "status": "failed",
                "phase": "negative_control_missing_mod",
                "errors": missing_errs,
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": _read_log_tail(root, missing_srv),
            }

        # 5. Negative Control 2: compiled host faulty fixture mod (server + client planted defects)
        staged_negctrl, neg_comp = compile_negctrl_against_mdk(
            root,
            mdk_ws,
            execution_id=execution_id,
            manifest=manifest,
            target_loader=target_loader,
            target_minecraft=target_mc,
            cancel_check=cancel_check,
        )
        if neg_comp.get("status") == "failed":
            neg_code = str(neg_comp.get("error_code") or "negative_control_compile")
            neg_phase = neg_code if neg_code in HOST_BLOCKER_PROBE_PHASES else "negative_control_compile"
            checks["negative_control_faulty_fixture"] = dict(neg_comp)
            return {
                "status": "failed",
                "phase": neg_phase,
                "errors": [f"negative-control fixture compilation failed (code={neg_code})"],
                "checks": checks,
                "unverified_checks": unverified_checks,
                "log_tail": str(neg_comp.get("log_tail") or ""),
            }
        if staged_negctrl is None or neg_comp.get("status") != "passed":
            unverified_checks.append("negative_control_faulty_fixture")
            checks["negative_control_faulty_fixture"] = dict(neg_comp)
        else:
            neg_srv_frag = build_negctrl_init_fragment(
                side="server",
                sandbox_src_dir=staged_negctrl["sandbox_src_dir"],
                sandbox_resources_dir=staged_negctrl["sandbox_resources_dir"],
                target_loader=target_loader,
            )
            neg_srv = run_server_probe(
                root,
                mdk_ws,
                execution_id=f"{execution_id}-negctrl-srv",
                manifest=manifest,
                mod_ids=[baseline_mod_id, NEGCTRL_MOD_ID],
                cache_name="probe-validate-gradle-cache",
                runtime_selection=runtime_selection,
                cancel_check=cancel_check,
                probe_files=probe_files,
                use_locked_probe=False,
                extra_init_gradle=neg_srv_frag,
                log_path_override=root / "logs" / f"probe-validate-negctrl-srv-{safe_id}.log",
                write_workspace_summary=False,
                fatal_only_log_scan=True,
                discard_runtime_tx=True,
            )
            if (blk := _host_blocker_phase(neg_srv)) is not None:
                checks["negative_control_server_fixture"] = {"status": "failed", "errors": [str(neg_srv.get("detail") or blk)]}
                return {
                    "status": "failed",
                    "phase": blk,
                    "errors": [str(neg_srv.get("detail") or blk)],
                    "checks": checks,
                    "unverified_checks": unverified_checks,
                    "log_tail": _read_log_tail(root, neg_srv),
                }
            srv_expect = expected_negative_control_assertions(side="server")
            neg_srv_errs = validate_probe_report_against_contract(
                neg_srv,
                side="server",
                expected_mods=[baseline_mod_id, NEGCTRL_MOD_ID],
                target_loader=target_loader,
                target_minecraft=target_mc,
                expect_pass=False,
                expected_error_pairs=srv_expect["expected_error_pairs"],
                min_exercised=srv_expect["min_exercised"],
            )
            checks["negative_control_server_fixture"] = {
                "status": "failed" if neg_srv_errs else "passed",
                "errors": neg_srv_errs,
            }
            if neg_srv_errs:
                return {
                    "status": "failed",
                    "phase": "negative_control_server_fixture",
                    "errors": neg_srv_errs,
                    "checks": checks,
                    "unverified_checks": unverified_checks,
                    "log_tail": _read_log_tail(root, neg_srv),
                }

            neg_cli_frag = build_negctrl_init_fragment(
                side="client",
                sandbox_src_dir=staged_negctrl["sandbox_src_dir"],
                sandbox_resources_dir=staged_negctrl["sandbox_resources_dir"],
                target_loader=target_loader,
            )
            neg_cli = run_client_probe(
                root,
                mdk_ws,
                execution_id=f"{execution_id}-negctrl-cli",
                manifest=manifest,
                mod_ids=[baseline_mod_id, NEGCTRL_MOD_ID],
                cache_name="probe-validate-gradle-cache",
                runtime_selection=runtime_selection,
                cancel_check=cancel_check,
                probe_files=probe_files,
                use_locked_probe=False,
                extra_init_gradle=neg_cli_frag,
                log_path_override=root / "logs" / f"probe-validate-negctrl-cli-{safe_id}.log",
                write_workspace_summary=False,
                fatal_only_log_scan=True,
                discard_runtime_tx=True,
            )
            if (blk := _host_blocker_phase(neg_cli)) is not None:
                checks["negative_control_client_fixture"] = {"status": "failed", "errors": [str(neg_cli.get("detail") or blk)]}
                return {
                    "status": "failed",
                    "phase": blk,
                    "errors": [str(neg_cli.get("detail") or blk)],
                    "checks": checks,
                    "unverified_checks": unverified_checks,
                    "log_tail": _read_log_tail(root, neg_cli),
                }
            cli_expect = expected_negative_control_assertions(side="client")
            neg_cli_errs = validate_probe_report_against_contract(
                neg_cli,
                side="client",
                expected_mods=[baseline_mod_id, NEGCTRL_MOD_ID],
                target_loader=target_loader,
                target_minecraft=target_mc,
                expect_pass=False,
                expected_error_pairs=cli_expect["expected_error_pairs"],
                min_exercised=cli_expect["min_exercised"],
            )
            checks["negative_control_client_fixture"] = {
                "status": "failed" if neg_cli_errs else "passed",
                "errors": neg_cli_errs,
            }
            if neg_cli_errs:
                return {
                    "status": "failed",
                    "phase": "negative_control_client_fixture",
                    "errors": neg_cli_errs,
                    "checks": checks,
                    "unverified_checks": unverified_checks,
                    "log_tail": _read_log_tail(root, neg_cli),
                }

        return {
            "status": "passed",
            "phase": "completed",
            "errors": [],
            "checks": checks,
            "unverified_checks": unverified_checks,
            "log_tail": "",
        }
    finally:
        if val_root.exists():
            shutil.rmtree(val_root, ignore_errors=True)


def _target_identity(
    env: Any,
    source: Any,
    locked_doc: Mapping[str, Any],
) -> tuple[str, str, str, LockedManifest | Mapping[str, Any]]:
    env_map = _unwrap_map(env)
    src_map = _unwrap_map(source)
    manifest_obj: LockedManifest | Mapping[str, Any] = (
        LockedManifest.from_mapping(locked_doc)
        if (locked_doc and "sdk_version" in locked_doc)
        else locked_doc
    )
    target_loader = normalize_loader(
        str(
            getattr(manifest_obj, "effective_target_loader", None)
            or env_map.get("target_loader")
            or src_map.get("target_loader")
            or "neoforge"
        )
    )
    target_mc = str(
        getattr(manifest_obj, "minecraft_version", None)
        or env_map.get("minecraft_version")
        or src_map.get("target_minecraft")
        or ""
    ).strip()
    loader_ver = str(
        getattr(manifest_obj, "effective_loader_version", None)
        or getattr(manifest_obj, "neoforge_version", None)
        or env_map.get("loader_version")
        or env_map.get("neoforge_version")
        or ""
    ).strip()
    return target_loader, target_mc, loader_ver, manifest_obj


@triad_step("probe_prepare")
def step_probe_prepare(ctx: StepContext, *, env: Any, source: Any, epoch: int = 0) -> dict[str, Any]:
    """Check probe cache; for 26.x NeoForge compile+validate host template; for other versions request probe_adapter."""
    from .lifecycle import read_run_config_readonly

    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    target_loader, target_mc, loader_ver, manifest_obj = _target_identity(env, source, locked_doc)
    contract = probe_contract_document(target_loader, target_mc, loader_version=loader_ver)
    ref_files = _select_probe_templates(target_loader=target_loader, target_minecraft=target_mc)
    _write_out_json(ws, ".modport/out/probe-contract.json", contract)
    _write_out_json(
        ws,
        ".modport/out/probe-reference.json",
        {
            "target_loader": target_loader,
            "target_minecraft": target_mc,
            "loader_version": loader_ver,
            "note": "Read-only reference template; adapt or rewrite under probe/ to satisfy probe-contract.json.",
            "files": ref_files,
        },
    )

    # 1. Cross-run cache lookup by (target_loader, minecraft_version, loader_version)
    if target_mc and loader_ver:
        cached = read_cached_probe(target_loader, target_mc, loader_ver)
        if cached is not None:
            val_report = dict(cached["metadata"].get("validation_report") or {"status": "passed", "phase": "cache"})
            _write_out_json(ws, ".modport/out/probe-bundle.json", {"source": "cache", "files": cached["files"]})
            _write_out_json(ws, ".modport/out/probe-validation.json", val_report)
            return {
                "status": "ready",
                "source": "cache",
                "needs_adapt": False,
                "target_loader": target_loader,
                "target_minecraft": target_mc,
                "loader_version": loader_ver,
                "unverified_checks": list(val_report.get("unverified_checks") or ()),
            }

    # 2. NeoForge 26.x: try compiling & validating the host template first before invoking probe_adapter
    if is_mc_26_neoforge_target(target_loader, target_mc):
        rt_sel = read_run_config_readonly(root).get("target_runtime_selection") if root.is_dir() else None
        val_report = validate_probe_candidate(
            root,
            ref_files,
            manifest=manifest_obj,
            execution_id=f"{ctx.ticket_id}-e{epoch}-seed",
            runtime_selection=rt_sel,
            cancel_check=ctx._cancel_check,
        )
        _write_out_json(ws, ".modport/out/probe-validation.json", val_report)
        _write_out_json(ws, ".modport/out/probe-bundle.json", {"source": "host_template", "files": ref_files})
        if val_report.get("status") == "passed":
            neg_reason = ((val_report.get("checks") or {}).get("negative_control_faulty_fixture") or {}).get("reason")
            if target_mc and loader_ver and neg_reason != "host_fixture_compile_incompatible":
                try:
                    publish_cached_probe(
                        target_loader,
                        target_mc,
                        loader_ver,
                        ref_files,
                        validation_report=val_report,
                        source="host_template",
                    )
                except (OSError, ValueError):
                    pass
            return {
                "status": "ready",
                "source": "host_template",
                "needs_adapt": False,
                "target_loader": target_loader,
                "target_minecraft": target_mc,
                "loader_version": loader_ver,
                "unverified_checks": list(val_report.get("unverified_checks") or ()),
            }
        phase = str(val_report.get("phase") or "validation")
        return {
            "status": "needs_adapt",
            "source": "host_template_failed",
            "needs_adapt": True,
            "host_blocker": phase in HOST_BLOCKER_PROBE_PHASES,
            "target_loader": target_loader,
            "target_minecraft": target_mc,
            "loader_version": loader_ver,
            "phase": phase,
            "errors": [str(e) for e in (val_report.get("errors") or ())[:16]],
            "unverified_checks": list(val_report.get("unverified_checks") or ()),
        }

    # 3. Non-26.x targets: author probe via probe_adapter against fixed contract (with template as read-only reference)
    initial_val = {
        "status": "failed",
        "phase": "author_required",
        "errors": [
            f"Target {target_loader} {target_mc} ({loader_ver}) is outside the 26.x NeoForge host template era; "
            "author version-specific probe sources under probe/ satisfying .modport/in/probe-contract.json."
        ],
        "checks": {},
        "unverified_checks": [],
        "log_tail": "",
    }
    _write_out_json(ws, ".modport/out/probe-validation.json", initial_val)
    _write_out_json(ws, ".modport/out/probe-bundle.json", {"source": "reference_only", "files": ref_files})
    return {
        "status": "needs_adapt",
        "source": "author_required",
        "needs_adapt": True,
        "target_loader": target_loader,
        "target_minecraft": target_mc,
        "loader_version": loader_ver,
        "phase": "author_required",
        "errors": list(initial_val["errors"]),
        "unverified_checks": [],
    }


@triad_step("probe_validate")
def step_probe_validate(
    ctx: StepContext,
    *,
    env: Any,
    source: Any,
    prep: Any,
    candidate: Any,
    attempt: int = 1,
) -> dict[str, Any]:
    """Validate probe_adapter output via host compile + baseline + negative-control checks; cache on pass."""
    from .lifecycle import read_run_config_readonly

    del prep, candidate
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    target_loader, target_mc, loader_ver, manifest_obj = _target_identity(env, source, locked_doc)

    cand_doc = _read_in_json(ws, ".modport/in/probe-candidate-bundle.json")
    raw_files = cand_doc.get("files") if isinstance(cand_doc.get("files"), Mapping) else {}
    files = {str(k): str(v) for k, v in raw_files.items() if isinstance(k, str) and isinstance(v, str)}

    rt_sel = read_run_config_readonly(root).get("target_runtime_selection") if root.is_dir() else None
    val_report = validate_probe_candidate(
        root,
        files,
        manifest=manifest_obj,
        execution_id=f"{ctx.ticket_id}-a{attempt}",
        runtime_selection=rt_sel,
        cancel_check=ctx._cancel_check,
    )
    _write_out_json(ws, ".modport/out/probe-validation.json", val_report)
    _write_out_json(ws, ".modport/out/probe-bundle.json", {"source": "probe_adapter", "files": files})

    neg_reason = ((val_report.get("checks") or {}).get("negative_control_faulty_fixture") or {}).get("reason")
    if val_report.get("status") == "passed" and target_mc and loader_ver and neg_reason != "host_fixture_compile_incompatible":
        try:
            publish_cached_probe(
                target_loader,
                target_mc,
                loader_ver,
                files,
                validation_report=val_report,
                source="probe_adapter",
            )
        except (OSError, ValueError):
            pass

    phase = str(val_report.get("phase") or "validation")
    return {
        "status": str(val_report.get("status") or "failed"),
        "phase": phase,
        "host_blocker": phase in HOST_BLOCKER_PROBE_PHASES,
        "errors": [str(e) for e in (val_report.get("errors") or ())[:16]],
        "unverified_checks": list(val_report.get("unverified_checks") or ()),
        "log_tail": str(val_report.get("log_tail") or "")[-2000:],
    }


@triad_step("probe_lock")
def step_probe_lock(
    ctx: StepContext,
    *,
    env: Any,
    source: Any,
    bundle_source: Any,
) -> dict[str, Any]:
    """Lock the validated probe into host-owned read-only artifacts/harness-wiring/locked-probe."""
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    target_loader, target_mc, loader_ver, _ = _target_identity(env, source, locked_doc)

    bundle_doc = _read_in_json(ws, ".modport/in/probe-bundle.json")
    val_doc = _read_in_json(ws, ".modport/in/probe-validation.json")
    raw_files = bundle_doc.get("files") if isinstance(bundle_doc.get("files"), Mapping) else {}
    files = {str(k): str(v) for k, v in raw_files.items() if isinstance(k, str) and isinstance(v, str)}
    src_map = _unwrap_map(bundle_source)
    probe_source = str(bundle_doc.get("source") or src_map.get("source") or "validated")

    if src_map.get("status") not in {None, "passed", "ready"}:
        raise ValueError("refusing to lock a probe whose host validation did not pass")
    if val_doc and val_doc.get("status") != "passed":
        raise ValueError("refusing to lock a probe whose validation report is not passed")

    lock_probe_files(
        root,
        files,
        target_loader=target_loader,
        target_minecraft=target_mc or None,
        metadata={
            "source": probe_source,
            "target_minecraft": target_mc,
            "loader_version": loader_ver,
            "unverified_checks": list(val_doc.get("unverified_checks") or ()),
        },
    )
    lock_doc = {
        "status": "locked",
        "locked_dir": LOCKED_PROBE_REL,
        "source": probe_source,
        "target_loader": target_loader,
        "target_minecraft": target_mc,
        "loader_version": loader_ver,
        "unverified_checks": list(val_doc.get("unverified_checks") or ()),
    }
    _write_out_json(ws, ".modport/out/probe-lock.json", lock_doc)
    return lock_doc
