"""Host-owned one-click migration knowledge distillation session with strict local privacy scrubbing."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import threading
from typing import Any
import uuid

from .knowledge_library import (
    CONTROLLED_PREDICATES,
    infer_applies_to_from_observations,
    project_codemod_rules,
    project_entries_v2,
)
from .model_policy import resolve_model
from .opencode_provider import ACTIVE_CHAT_USE_LIVE_SETTINGS, ModPortModelClient, resolve_model_id
from .wiki_contributions import ContributionStore, _portable, _redact
from .wiki_knowledge import version_identity

PUBLIC_PLATFORM_PREFIXES = (
    "net.minecraft.",
    "com.mojang.",
    "net.minecraftforge.",
    "net.neoforged.",
    "cpw.mods.",
    "net.fabricmc.",
    "org.quiltmc.",
    "org.spongepowered.asm.",
    "java.",
    "javax.",
    "jdk.",
    "com.google.gson.",
    "com.google.common.",
    "io.netty.",
    "org.joml.",
    "org.slf4j.",
)

PRIVACY_CONTRACT_ITEMS = (
    "仅提取公共平台/加载器/JDK API 变迁（机械包路径替换 + 主谓宾 S-P-O 踩坑三元组）与通用报错特征。",
    "在提取前后执行双重确定性脱敏：自动剥离并拦截所有本地文件路径、项目私有包名、Mod ID、业务类名与密钥。",
    "提交时仅上传右侧预览框中的纯 JSON 文档，不附带 GitHub 账号、项目仓库地址或运行标识。",
)

DISTILL_SYSTEM_PROMPT = (
    "You are ModPort's Migration Knowledge Distillation Agent. Given a pre-sanitized summary of public "
    "Minecraft/Forge/NeoForge/Fabric/Java API transitions and compiler/probe diagnostics from a completed migration, "
    "distill reusable, 100% generic community Wiki entries.\n\n"
    "STRICT PRIVACY & QUALITY RULES:\n"
    "1. NEVER include any mod-specific class names, mod IDs, custom item/block names, file paths, or business logic.\n"
    "2. Split findings into TWO tracks inside one JSON object:\n"
    "   - Track 1 `codemod_rules`: ONLY unambiguous 1:1 mechanical renames (`kind`: 'java_import', 'json_field', or 'path_rename') "
    "where `source_value` and `target_value` are public platform/loader classes or standard datapack paths/fields that require NO method/constructor code rewrite.\n"
    "   - Track 2 `entries`: Non-trivial semantic API migrations, multi-class paradigm shifts, signature changes, event-bus changes, "
    "or silent runtime/probe traps. Each entry MUST have:\n"
    "     * `id`: kebab-case generic slug (e.g. 'simplechannel-to-custom-packet-payload')\n"
    "     * `category`: short domain ('networking', 'capability', 'item_data', 'event_bus', 'registry', 'rendering', 'mixin', 'datapack', 'lifecycle', 'java_api')\n"
    "     * `triples`: 1..4 Subject-Predicate-Object objects `{subject, predicate, object}` where `predicate` MUST be one of: "
    + ", ".join(sorted(CONTROLLED_PREDICATES))
    + "\n"
    "     * `summary`: concise 1-sentence generic takeaway\n"
    "     * `migration`: actionable generic before->after migration guidance\n"
    "     * `error_signatures`: optional list of generic javac/runtime error substrings (no file paths or line numbers)\n"
    "     * `before_pattern` / `after_pattern`: optional minimal generic code snippets using placeholder names like `MyPayload`\n"
    "3. Output two sections:\n"
    "   First, write 2-5 short bullet lines starting with `- ` summarizing the generic patterns you identified (for the live session log).\n"
    "   Second, output a single ```json ... ``` fenced block containing `{ \"codemod_rules\": [...], \"entries\": [...] }`."
)

_PACKAGE_DECL_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;?", re.MULTILINE)
_IMPORT_DIFF_RE = re.compile(r"^([+-])\s*import\s+(?:static\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*;?", re.MULTILINE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_load_json(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return dict(raw) if isinstance(raw, Mapping) else {}
    except (OSError, ValueError, TypeError):
        return {}


def is_public_platform_symbol(symbol: str) -> bool:
    cleaned = symbol.strip().lstrip("@")
    return any(cleaned.startswith(prefix) for prefix in PUBLIC_PLATFORM_PREFIXES)


def _discover_run_identities(root: Path) -> tuple[dict[str, dict[str, dict[str, str]]], dict[str, Any]]:
    header = _safe_load_json(root / "run.json")
    req = dict(header.get("request") or {}) if isinstance(header.get("request"), Mapping) else {}
    req_file = _safe_load_json(root / "request.json")
    req = {**req_file, **req}
    prep = _safe_load_json(root / "artifacts" / "preparation.json")
    src_art = _safe_load_json(root / "artifacts" / "source.json")
    manifest = _safe_load_json(root / "artifacts" / "locked-manifest.json")

    src_mc = str(req.get("source_minecraft") or prep.get("source_minecraft") or src_art.get("source_minecraft") or "").strip()
    src_loader = str(req.get("source_loader") or prep.get("source_loader") or src_art.get("source_loader") or "forge").strip().lower()
    src_lv = str(req.get("source_loader_version") or prep.get("source_loader_version") or src_art.get("source_loader_version") or "").strip()

    tgt_loader = str(req.get("target_loader") or manifest.get("target_loader") or "neoforge").strip().lower()
    tgt_mc = str(req.get("target_minecraft") or manifest.get("minecraft_version") or "").strip()
    tgt_lv = str(
        req.get("target_loader_version")
        or manifest.get("neoforge_version" if tgt_loader == "neoforge" else "loader_version")
        or manifest.get("loader_version")
        or ""
    ).strip()

    identities: dict[str, dict[str, dict[str, str]]] = {}
    if src_mc and src_lv and tgt_mc and tgt_lv:
        identities["platform"] = version_identity(
            "platform",
            {"minecraft": src_mc, "loader": src_loader, "loader_version": src_lv},
            {"minecraft": tgt_mc, "loader": tgt_loader, "loader_version": tgt_lv},
        )
    src_java = str(req.get("source_java") or prep.get("source_java") or "").strip()
    tgt_java = str(req.get("target_java") or manifest.get("java_version") or "").strip()
    if src_java and tgt_java:
        identities["java"] = version_identity("java", {"java": src_java}, {"java": tgt_java})
    return identities, header


def _find_candidate_workspace(root: Path, header: Mapping[str, Any]) -> Path | None:
    candidates: list[Path] = []
    ws_raw = header.get("workspace_path")
    if isinstance(ws_raw, str) and ws_raw.strip():
        candidates.append(Path(ws_raw))
    req = header.get("request") if isinstance(header.get("request"), Mapping) else {}
    out_ws = req.get("local_workspace")
    if isinstance(out_ws, Mapping) and isinstance(out_ws.get("path"), str):
        candidates.append(Path(out_ws["path"]))
    candidates.extend([
        root / "target",
        root / "workspace",
        root / "candidate",
    ])
    sdk_ws_root = root / ".modport" / "sdk" / "workspaces"
    if sdk_ws_root.is_dir() and not sdk_ws_root.is_symlink():
        for sub in sorted(sdk_ws_root.glob("*/workspace"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
            candidates.append(sub)
    ws_dir = root / "workspaces"
    if ws_dir.is_dir() and not ws_dir.is_symlink():
        for sub in sorted(ws_dir.iterdir(), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
            if sub.is_dir():
                candidates.append(sub)
    for cand in candidates:
        try:
            if cand.is_dir() and not cand.is_symlink():
                return cand
        except OSError:
            continue
    return None


def _discover_private_identifiers(root: Path, header: Mapping[str, Any], workspace: Path | None) -> tuple[set[str], set[str]]:
    """Collect private mod IDs and non-platform Java root packages so they are strictly scrubbed."""
    private_tokens: set[str] = set()
    private_packages: set[str] = set()

    for key in ("mod_id", "project_name"):
        val = header.get(key)
        if isinstance(val, str) and len(val.strip()) >= 3:
            tok = val.strip().lower()
            if tok not in {"minecraft", "neoforge", "forge", "fabric", "modport", "java"}:
                private_tokens.add(tok)

    src_man = _safe_load_json(root / "artifacts" / "source-manifest.json")
    for mid in src_man.get("declared_mod_ids") or ():
        if isinstance(mid, str) and len(mid.strip()) >= 3:
            tok = mid.strip().lower()
            if tok not in {"minecraft", "neoforge", "forge", "fabric"}:
                private_tokens.add(tok)

    if workspace is not None and workspace.is_dir():
        excluded = {".git", ".gradle", ".modport", "build", "out", "target", "run", "runs"}
        scanned = 0
        for fpath in sorted(workspace.rglob("*")):
            if scanned >= 120:
                break
            if fpath.is_symlink() or not fpath.is_file() or fpath.suffix not in {".java", ".kt"}:
                continue
            if any(part in excluded for part in fpath.relative_to(workspace).parts):
                continue
            try:
                head = fpath.read_text(encoding="utf-8", errors="replace")[:4096]
            except OSError:
                continue
            scanned += 1
            m = _PACKAGE_DECL_RE.search(head)
            if m:
                pkg = m.group(1).strip()
                if not is_public_platform_symbol(pkg + "."):
                    private_packages.add(pkg.lower())
                    segs = pkg.split(".")
                    if len(segs) >= 2:
                        private_packages.add(".".join(segs[:2]).lower())
                    if len(segs) >= 3:
                        private_packages.add(".".join(segs[:3]).lower())
                        if len(segs[2]) >= 4 and segs[2].lower() not in {"common", "client", "server", "core", "api", "util", "mixin"}:
                            private_tokens.add(segs[2].lower())
    return private_tokens, private_packages


def _contains_private_leak(text: str, private_tokens: set[str], private_packages: set[str]) -> bool:
    low = text.lower()
    for pkg in private_packages:
        if pkg and pkg in low:
            return True
    for tok in private_tokens:
        if len(tok) >= 4 and re.search(rf"\b{re.escape(tok)}\b", low):
            return True
    return False


def _scrub_diagnostic_line(line: str, private_tokens: set[str], private_packages: set[str]) -> str | None:
    """Strip file paths, line numbers, and private packages from a compiler/probe error line."""
    cleaned = re.sub(r"(?:[A-Za-z]:[\\/]|/)[^\s:]+?\.(?:java|kt|json|toml)(?::\d+)*", "<source>", line)
    cleaned = re.sub(r"\b[A-Za-z0-9_./-]+\.(?:java|kt):(\d+):?", "<source>:", cleaned)
    for pkg in sorted(private_packages, key=len, reverse=True):
        if pkg:
            cleaned = re.sub(re.escape(pkg) + r"(?:\.[A-Za-z0-9_]+)*", "<mod_pkg>", cleaned, flags=re.IGNORECASE)
    for tok in sorted(private_tokens, key=len, reverse=True):
        if len(tok) >= 4:
            cleaned = re.sub(rf"\b{re.escape(tok)}\b", "<mod_id>", cleaned, flags=re.IGNORECASE)
    cleaned = _redact(cleaned).strip()
    if not cleaned or "<mod_pkg>" in cleaned and not any(p.rstrip(".") in cleaned for p in PUBLIC_PLATFORM_PREFIXES):
        pass
    # Keep lines carrying useful generic javac/API signal
    if any(
        kw in cleaned
        for kw in (
            "cannot find symbol",
            "does not exist",
            "incompatible types",
            "cannot be applied",
            "is not abstract and does not override",
            "has private access",
            "deprecated",
            "EventBus",
            "Attachment",
            "DataComponent",
            "Payload",
            "Codec",
            "Mixin",
            "net.minecraft",
            "net.minecraftforge",
            "net.neoforged",
        )
    ):
        # Remove leading `<source>:` prefix for portable error signature use
        cleaned = re.sub(r"^<source>:\s*(?:error:\s*)?", "", cleaned).strip()
        return cleaned[:220] if cleaned else None
    return None


def collect_sanitized_migration_digest(
    root: Path,
    header: Mapping[str, Any],
    *,
    workspace: Path | None,
    private_tokens: set[str],
    private_packages: set[str],
) -> dict[str, Any]:
    """Extract ONLY public platform import diffs, datapack transitions, and scrubbed error signatures."""
    removed_public_imports: dict[str, int] = {}
    added_public_imports: dict[str, int] = {}
    same_leaf_pairs: dict[tuple[str, str], int] = {}
    co_occurring_shifts: list[dict[str, list[str]]] = []

    if workspace is not None and (workspace / ".git").exists():
        src_art = _safe_load_json(root / "artifacts" / "source.json")
        base_sha = str(src_art.get("source_commit") or (header.get("request") or {}).get("commit") or "").strip()
        diff_cmd = ["git", "-C", str(workspace), "diff", "--unified=0"]
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", base_sha):
            diff_cmd.append(f"{base_sha}..HEAD")
        else:
            diff_cmd.append("HEAD~1..HEAD")
        try:
            run_extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
            proc = subprocess.run(diff_cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, check=False, **run_extra)
            diff_text = proc.stdout if proc.returncode == 0 and proc.stdout else ""
            if not diff_text:
                proc2 = subprocess.run(
                    ["git", "-C", str(workspace), "diff", "--unified=0", "HEAD"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                    **run_extra,
                )
                diff_text = proc2.stdout or ""
        except (OSError, subprocess.TimeoutExpired):
            diff_text = ""

        if diff_text:
            for file_chunk in re.split(r"^diff --git ", diff_text, flags=re.MULTILINE)[1:250]:
                file_rem: list[str] = []
                file_add: list[str] = []
                for sign, imp in _IMPORT_DIFF_RE.findall(file_chunk):
                    if not is_public_platform_symbol(imp):
                        continue
                    if _contains_private_leak(imp, private_tokens, private_packages):
                        continue
                    if sign == "-":
                        file_rem.append(imp)
                        removed_public_imports[imp] = removed_public_imports.get(imp, 0) + 1
                    else:
                        file_add.append(imp)
                        added_public_imports[imp] = added_public_imports.get(imp, 0) + 1
                add_by_leaf = {a.rsplit(".", 1)[-1]: a for a in file_add}
                unmatched_rem: list[str] = []
                for r_imp in file_rem:
                    leaf = r_imp.rsplit(".", 1)[-1]
                    matched_add = add_by_leaf.get(leaf)
                    if matched_add and matched_add != r_imp:
                        pair = (r_imp, matched_add)
                        same_leaf_pairs[pair] = same_leaf_pairs.get(pair, 0) + 1
                    else:
                        unmatched_rem.append(r_imp)
                non_same_add = [a for a in file_add if a.rsplit(".", 1)[-1] not in {r.rsplit(".", 1)[-1] for r in file_rem}]
                if unmatched_rem and non_same_add and len(co_occurring_shifts) < 40:
                    co_occurring_shifts.append({
                        "removed": sorted(set(unmatched_rem))[:8],
                        "added": sorted(set(non_same_add))[:10],
                    })

    # Also inspect codemod-plan.json if recorded
    for cm_rel in ("artifacts/codemod-plan.json",):
        cm_doc = _safe_load_json(root / cm_rel)
        for ch in cm_doc.get("changes") or ():
            if isinstance(ch, Mapping) and ch.get("kind") == "java_import":
                sv = str(ch.get("source_value") or "")
                tv = str(ch.get("target_value") or "")
                if is_public_platform_symbol(sv) and is_public_platform_symbol(tv) and sv != tv:
                    same_leaf_pairs[(sv, tv)] = same_leaf_pairs.get((sv, tv), 0) + 1

    # Collect scrubbed compiler and runtime probe diagnostics
    scrubbed_errors: list[str] = []
    seen_err: set[str] = set()
    log_candidates = [
        root / "logs" / "early-compile.log",
        root / "artifacts" / "diagnostics" / "target-build.log",
    ]
    if workspace is not None:
        log_candidates.extend([
            workspace / ".modport" / "out" / "early-compile.log",
            workspace / ".modport" / "in" / "early-compile.log",
        ])
    for lp in log_candidates:
        if not lp.is_file() or lp.is_symlink():
            continue
        try:
            raw_log = lp.read_text(encoding="utf-8", errors="replace")[:160_000]
        except OSError:
            continue
        for raw_line in raw_log.splitlines():
            sc = _scrub_diagnostic_line(raw_line, private_tokens, private_packages)
            if sc and sc not in seen_err:
                seen_err.add(sc)
                scrubbed_errors.append(sc)
                if len(scrubbed_errors) >= 40:
                    break

    for probe_name in ("neoforge-server-probe-report.json", "neoforge-client-probe-report.json"):
        pdoc = _safe_load_json(root / "artifacts" / "diagnostics" / probe_name)
        for perr in pdoc.get("errors") or ():
            if isinstance(perr, str):
                sc = _scrub_diagnostic_line(perr, private_tokens, private_packages)
                if sc and sc not in seen_err and len(scrubbed_errors) < 50:
                    seen_err.add(sc)
                    scrubbed_errors.append(sc)

    deterministic_codemod_seeds: list[dict[str, Any]] = []
    # Disqualify any source_value mapped to multiple targets within this run
    targets_per_src: dict[str, set[str]] = {}
    for s_imp, t_imp in same_leaf_pairs:
        targets_per_src.setdefault(s_imp, set()).add(t_imp)
    for (s_imp, t_imp), freq in sorted(same_leaf_pairs.items(), key=lambda kv: (-kv[1], kv[0])):
        if len(targets_per_src.get(s_imp, ())) != 1:
            continue
        slug = re.sub(r"[^a-z0-9._-]+", "-", f"import-{s_imp.rsplit('.', 1)[-1].lower()}").strip("-")
        deterministic_codemod_seeds.append({
            "id": slug[:96],
            "kind": "java_import",
            "source_value": s_imp,
            "target_value": t_imp,
            "occurrences": freq,
        })

    return {
        "deterministic_codemod_seeds": deterministic_codemod_seeds[:64],
        "co_occurring_import_shifts": co_occurring_shifts[:30],
        "removed_public_imports": sorted(removed_public_imports.keys())[:60],
        "added_public_imports": sorted(added_public_imports.keys())[:60],
        "scrubbed_error_signatures": scrubbed_errors[:40],
    }


def sanitize_and_validate_distilled_payload(
    raw_payload: Mapping[str, Any],
    *,
    kind: str,
    source_identity: Mapping[str, str],
    target_identity: Mapping[str, str],
    private_tokens: set[str],
    private_packages: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Filter out any private project leakage and validate Track-1 codemod_rules + Track-2 SPO entries."""
    dropped_reasons: list[str] = []

    raw_rules = raw_payload.get("codemod_rules") if isinstance(raw_payload.get("codemod_rules"), list) else []
    kept_raw_rules: list[dict[str, Any]] = []
    seen_rule_ids: set[str] = set()
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, Mapping):
            continue
        rkind = str(item.get("kind") or "").strip()
        sv = str(item.get("source_value") or "").strip()
        tv = str(item.get("target_value") or "").strip()
        if not (rkind and sv and tv) or sv == tv:
            continue
        blob = json.dumps(dict(item), ensure_ascii=False)
        if _contains_private_leak(blob, private_tokens, private_packages):
            dropped_reasons.append(f"已拦截含项目私有标识的候选规则 (#{idx + 1})")
            continue
        if rkind == "java_import" and (not is_public_platform_symbol(sv) or not is_public_platform_symbol(tv)):
            dropped_reasons.append(f"已过滤非公共平台包名的 import 规则 (#{idx + 1})")
            continue
        base_id = re.sub(r"[^a-z0-9._-]+", "-", str(item.get("id") or f"{rkind}-{idx + 1}").lower()).strip("-") or f"cm-{idx + 1}"
        uid = base_id[:96]
        seq = 2
        while uid in seen_rule_ids:
            uid = f"{base_id[:88]}-{seq}"
            seq += 1
        seen_rule_ids.add(uid)
        clean_rule: dict[str, Any] = {
            "id": uid,
            "kind": rkind,
            "source_value": sv,
            "target_value": tv,
        }
        if isinstance(item.get("object_path"), list) and item["object_path"]:
            clean_rule["object_path"] = item["object_path"][:16]
        if isinstance(item.get("files"), list) and item["files"]:
            clean_rule["files"] = item["files"][:16]
        if isinstance(item.get("notes"), str) and item["notes"].strip():
            clean_rule["notes"] = item["notes"].strip()[:300]
        try:
            _portable(clean_rule)
            validated = project_codemod_rules([clean_rule], kind_domain=kind)
            kept_raw_rules.extend(validated)
        except ValueError as exc:
            dropped_reasons.append(f"已丢弃不合规机械规则 ({exc})")

    raw_entries = raw_payload.get("entries") if isinstance(raw_payload.get("entries"), list) else []
    kept_entries: list[dict[str, Any]] = []
    seen_entry_ids: set[str] = set()
    for idx, item in enumerate(raw_entries):
        if not isinstance(item, Mapping):
            continue
        blob = json.dumps(dict(item), ensure_ascii=False)
        if _contains_private_leak(blob, private_tokens, private_packages):
            dropped_reasons.append(f"已拦截含项目私有标识的图谱条目 (#{idx + 1})")
            continue
        base_id = re.sub(r"[^a-z0-9._-]+", "-", str(item.get("id") or f"entry-{idx + 1}").lower()).strip("-") or f"entry-{idx + 1}"
        if not base_id[0].isalnum():
            base_id = f"entry-{base_id}"
        uid = base_id[:96]
        seq = 2
        while uid in seen_entry_ids:
            uid = f"{base_id[:88]}-{seq}"
            seq += 1
        seen_entry_ids.add(uid)
        candidate_entry = dict(item)
        candidate_entry["id"] = uid
        candidate_entry.pop("observed_in", None)
        try:
            _portable(candidate_entry)
            validated_e = project_entries_v2([candidate_entry], kind_domain=kind, allow_empty=False)
            kept_entries.extend(validated_e)
        except ValueError as exc:
            dropped_reasons.append(f"已过滤不合规图谱条目 ({exc})")

    return kept_raw_rules, kept_entries, dropped_reasons


def _parse_llm_distill_output(text: str) -> tuple[list[str], dict[str, Any] | None]:
    notes: list[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(("- ", "* ", "• ")):
            notes.append(stripped.lstrip("-*• ").strip()[:240])
    fenced = _JSON_FENCE_RE.search(text or "")
    candidates = [fenced.group(1)] if fenced else []
    first_brace = (text or "").find("{")
    last_brace = (text or "").rfind("}")
    if 0 <= first_brace < last_brace:
        candidates.append((text or "")[first_brace : last_brace + 1])
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict) and ("codemod_rules" in parsed or "entries" in parsed):
                return notes[:8], parsed
        except ValueError:
            continue
    return notes[:8], None


def _resolve_distill_model(data_root: Path, header: Mapping[str, Any]) -> tuple[str | None, str | None, dict[str, Any]]:
    """Select configured model from live desktop settings or frozen run model_policy."""
    settings_file = data_root / "model-settings" / "settings.json"
    if settings_file.is_file() and not settings_file.is_symlink():
        try:
            from .desktop_model_settings import ModelSettingsStore

            ms = ModelSettingsStore(data_root)
            live_cfg = ms.read().get("model_config")
            if isinstance(live_cfg, Mapping):
                for role in ("architect", "supervisor", "coder"):
                    try:
                        m_id, effort = resolve_model(live_cfg, role)
                        resolved = resolve_model_id(m_id)
                        if resolved:
                            return resolved, (str(effort) if effort else None), dict(live_cfg)
                    except Exception:
                        continue
        except Exception:
            pass
    raw_policy = header.get("model_policy")
    if isinstance(raw_policy, Mapping):
        for role in ("architect", "supervisor", "coder"):
            try:
                m_id, effort = resolve_model(raw_policy, role)
                resolved = resolve_model_id(m_id)
                if resolved:
                    return resolved, (str(effort) if effort else None), dict(raw_policy)
            except Exception:
                continue
    return None, None, {}


class WikiDistillManager:
    """Thread-safe manager for live desktop one-click Wiki distillation sessions."""

    def __init__(
        self,
        data_root: Path | str,
        store: ContributionStore,
        *,
        llm_invoker: Callable[[str, dict[str, Any]], str] | None = None,
    ) -> None:
        self.data_root = Path(data_root).expanduser().absolute()
        self.store = store
        self._llm_invoker = llm_invoker
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._active_by_instance: dict[str, str] = {}
        self._latest_session_id: str | None = None

    def _snapshot(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                raise KeyError(session_id)
            return json.loads(json.dumps(sess, ensure_ascii=False))

    def latest_session(self, instance_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            target_sid: str | None = None
            if instance_id:
                target_sid = self._active_by_instance.get(instance_id)
                if target_sid is None:
                    for sid, row in reversed(list(self._sessions.items())):
                        if row.get("instance_id") == instance_id:
                            target_sid = sid
                            break
            else:
                target_sid = self._latest_session_id
            if target_sid is None or target_sid not in self._sessions:
                return {
                    "session_id": None,
                    "instance_id": instance_id,
                    "state": "idle",
                    "events": [],
                    "privacy_contract": list(PRIVACY_CONTRACT_ITEMS),
                    "worker_configured": bool(self.store.configured_worker_url()),
                    "draft_id": None,
                    "json_content": "",
                    "codemod_count": 0,
                    "entry_count": 0,
                    "submission_status": None,
                    "receipt_id": None,
                    "error": None,
                }
            snap = json.loads(json.dumps(self._sessions[target_sid], ensure_ascii=False))
        snap["worker_configured"] = bool(self.store.configured_worker_url())
        if snap.get("draft_id"):
            try:
                draft = self.store.read(snap["draft_id"])
                snap["submission_status"] = draft.get("status")
                snap["receipt_id"] = draft.get("receipt_id")
            except Exception:
                pass
        return snap

    def get_session(self, session_id: str) -> dict[str, Any]:
        if not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9-]{8,64}", session_id):
            raise ValueError("Invalid distillation session ID")
        snap = self._snapshot(session_id)
        snap["worker_configured"] = bool(self.store.configured_worker_url())
        if snap.get("draft_id"):
            try:
                draft = self.store.read(snap["draft_id"])
                snap["submission_status"] = draft.get("status")
                snap["receipt_id"] = draft.get("receipt_id")
            except Exception:
                pass
        return snap

    def _append_event(self, session_id: str, phase: str, message: str) -> None:
        safe_msg = _redact(message).strip()[:600]
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                return
            events = sess["events"]
            events.append({
                "seq": len(events) + 1,
                "ts": _now_iso(),
                "phase": phase,
                "message": safe_msg,
            })

    def start_session(
        self,
        instance_id: str,
        run_dir: Path | str,
        *,
        force_restart: bool = False,
        background: bool = True,
    ) -> dict[str, Any]:
        root = Path(run_dir).resolve()
        with self._lock:
            existing_sid = self._active_by_instance.get(instance_id)
            if existing_sid and existing_sid in self._sessions:
                cur = self._sessions[existing_sid]
                if cur["state"] == "running" or (not force_restart and cur["state"] == "completed"):
                    return self.get_session(existing_sid)
            session_id = uuid.uuid4().hex
            self._sessions[session_id] = {
                "session_id": session_id,
                "instance_id": instance_id,
                "state": "running",
                "events": [],
                "privacy_contract": list(PRIVACY_CONTRACT_ITEMS),
                "worker_configured": bool(self.store.configured_worker_url()),
                "draft_id": None,
                "kind": "platform",
                "source": None,
                "target": None,
                "applies_to": None,
                "json_content": "",
                "codemod_count": 0,
                "entry_count": 0,
                "submission_status": None,
                "receipt_id": None,
                "error": None,
            }
            self._active_by_instance[instance_id] = session_id
            self._latest_session_id = session_id

        if background:
            worker = threading.Thread(
                target=self._run_distill_pipeline,
                args=(session_id, instance_id, root),
                daemon=True,
            )
            worker.start()
            return self.get_session(session_id)
        self._run_distill_pipeline(session_id, instance_id, root)
        return self.get_session(session_id)

    def _invoke_model_for_distill(self, root: Path, header: Mapping[str, Any], user_payload: dict[str, Any]) -> str:
        if self._llm_invoker is not None:
            return self._llm_invoker(DISTILL_SYSTEM_PROMPT, user_payload)
        model_id, effort, policy = _resolve_distill_model(self.data_root, header)
        if not model_id:
            raise RuntimeError("未检测到可用的模型配置，请先在右上角“配置模型”中设置 API 模型。")
        env = {"MODPORT_DATA_ROOT": str(self.data_root)}
        client = ModPortModelClient(model_policy=policy, default_timeout=90.0, env=env)
        messages = [
            {"role": "system", "content": DISTILL_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "Distill reusable dual-track community Wiki knowledge from this pre-sanitized migration summary:\n"
                    + json.dumps(user_payload, ensure_ascii=False, indent=2)
                ),
            },
        ]
        token = ACTIVE_CHAT_USE_LIVE_SETTINGS.set(True)
        try:
            resp = client.complete_turn(
                messages,
                [],
                model=model_id,
                reasoning=effort,
                timeout_seconds=90.0,
                max_output_tokens=8192,
            )
        finally:
            ACTIVE_CHAT_USE_LIVE_SETTINGS.reset(token)
        content = getattr(resp, "content", None)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, Mapping) and part.get("text")
            )
        return str(content or "")

    def _run_distill_pipeline(self, session_id: str, instance_id: str, root: Path) -> None:
        try:
            self._append_event(session_id, "versions", "正在读取迁移实例锁定的源版本与目标版本，建立项目私有包隔离名单…")
            identities, header = _discover_run_identities(root)
            kind = "platform" if "platform" in identities else ("java" if "java" in identities else None)
            if kind is None:
                raise ValueError("当前实例尚未锁定精确的源版本与目标版本，无法生成版本区间知识条目。")

            id_pair = identities[kind]
            src_ver = id_pair["source"]
            dst_ver = id_pair["target"]
            applies_to = infer_applies_to_from_observations(kind, [id_pair])
            with self._lock:
                self._sessions[session_id]["kind"] = kind
                self._sessions[session_id]["source"] = src_ver
                self._sessions[session_id]["target"] = dst_ver
                self._sessions[session_id]["applies_to"] = applies_to

            ws = _find_candidate_workspace(root, header)
            private_tokens, private_packages = _discover_private_identifiers(root, header, ws)
            self._append_event(
                session_id,
                "versions",
                f"已锁定版本对：{src_ver} → {dst_ver}；已隔离 {len(private_packages)} 个私有包前缀与 {len(private_tokens)} 个项目专有标识。",
            )

            self._append_event(session_id, "scan", "正在扫描代码迁移差异与编译/探针修复记录（仅采样公共平台 API 符号）…")
            digest = collect_sanitized_migration_digest(
                root,
                header,
                workspace=ws,
                private_tokens=private_tokens,
                private_packages=private_packages,
            )
            seed_count = len(digest["deterministic_codemod_seeds"])
            shift_count = len(digest["co_occurring_import_shifts"])
            err_count = len(digest["scrubbed_error_signatures"])
            self._append_event(
                session_id,
                "scan",
                f"扫描完成：发现 {seed_count} 项 1:1 公共包替换候选、{shift_count} 组跨类重构信号、{err_count} 条脱敏报错特征。",
            )

            llm_payload = {
                "kind": kind,
                "source": src_ver,
                "target": dst_ver,
                "applies_to": applies_to,
                **digest,
            }

            raw_distilled: dict[str, Any] = {
                "codemod_rules": [
                    {k: v for k, v in item.items() if k != "occurrences"}
                    for item in digest["deterministic_codemod_seeds"]
                ],
                "entries": [],
            }

            self._append_event(session_id, "agent", "正在调用提炼 Agent 归纳主谓宾（S-P-O）API 变迁与踩坑图谱…")
            try:
                llm_text = self._invoke_model_for_distill(root, header, llm_payload)
                notes, parsed_json = _parse_llm_distill_output(llm_text)
                for note in notes:
                    if not _contains_private_leak(note, private_tokens, private_packages):
                        self._append_event(session_id, "agent_note", f"Agent 归纳：{note}")
                if parsed_json is not None:
                    merged_cm = list(parsed_json.get("codemod_rules") or [])
                    seen_sv = {
                        (str(r.get("kind")), str(r.get("source_value")))
                        for r in merged_cm
                        if isinstance(r, Mapping)
                    }
                    for seed in raw_distilled["codemod_rules"]:
                        if (seed["kind"], seed["source_value"]) not in seen_sv:
                            merged_cm.append(seed)
                    raw_distilled = {
                        "codemod_rules": merged_cm,
                        "entries": list(parsed_json.get("entries") or []),
                    }
                else:
                    self._append_event(session_id, "agent", "模型未返回有效结构化块，已回退采用本地确定性提取结果。")
            except Exception as llm_exc:
                if raw_distilled["codemod_rules"]:
                    self._append_event(
                        session_id,
                        "agent",
                        f"模型归纳跳过（{_redact(llm_exc)[:180]}），保留本地确定性提取的 {len(raw_distilled['codemod_rules'])} 条机械规则。",
                    )
                else:
                    raise

            self._append_event(session_id, "sanitize", "正在执行本地确定性脱敏与 Schema v2 纯度校验（拒绝任何本地路径、密钥与项目符号）…")
            clean_rules, clean_entries, dropped = sanitize_and_validate_distilled_payload(
                raw_distilled,
                kind=kind,
                source_identity=src_ver,
                target_identity=dst_ver,
                private_tokens=private_tokens,
                private_packages=private_packages,
            )
            for reason in dropped[:8]:
                self._append_event(session_id, "sanitize", reason)

            if not clean_rules and not clean_entries:
                raise ValueError("本次迁移未检测到可复用的新增通用平台规则或主谓宾踩坑条目（项目私有改动已全部过滤）。")

            draft = self.store.create(
                kind,
                src_ver,
                dst_ver,
                clean_entries,
                origin={"instance_id": instance_id, "kind": kind},
                schema_version=2,
                codemod_rules=clean_rules,
                applies_to=applies_to,
                replace_origin=True,
            )
            self._append_event(
                session_id,
                "completed",
                f"提炼完成：已生成 {len(clean_rules)} 条前置机械替换规则与 {len(clean_entries)} 条主谓宾踩坑图谱，右侧纯 JSON 已通过脱敏校验。",
            )
            with self._lock:
                sess = self._sessions[session_id]
                sess["state"] = "completed"
                sess["draft_id"] = draft["id"]
                sess["json_content"] = draft["content"]
                sess["codemod_count"] = len(clean_rules)
                sess["entry_count"] = len(clean_entries)
                sess["submission_status"] = draft.get("status", "draft")
        except Exception as exc:
            err_msg = _redact(str(exc))[:500]
            self._append_event(session_id, "failed", f"提炼中止：{err_msg}")
            with self._lock:
                sess = self._sessions.get(session_id)
                if sess is not None:
                    sess["state"] = "failed"
                    sess["error"] = err_msg
