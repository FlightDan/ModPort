"""Fixed host-owned probe check contract, schema validation, and source invariants.

Only host code owns the check checklist, report protocol, marker/nonce rules,
and report grading. Version-adaptive probe Java sources (either host 26.x
templates or probe_adapter-authored code) must satisfy this contract.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import re
from typing import Any

from .platform_matrix import neoforge_uses_neoforge_mods_toml, normalize_loader, parse_mc_version_tuple


PROBE_CONTRACT_VERSION = 1
PROBE_MOD_ID = "modport_probe"
PROBE_MARKER_PREFIX = "MODPORT_NEOFORGE_PROBE "
PROBE_REPORT_SCHEMA_VERSION = 1
PROBE_REPORT_KIND = "neoforge_probe_report"
MAX_PROBE_ADAPT_ATTEMPTS = 10
HOST_BLOCKER_PROBE_PHASES: frozenset[str] = frozenset({
    "mdk_missing",
    "build_sandbox_unavailable",
    "budget_exhausted",
})

REQUIRED_SYSTEM_PROPERTIES: tuple[str, ...] = (
    "modport.probe.side",
    "modport.probe.executionId",
    "modport.probe.nonce",
    "modport.probe.expectedMods",
)

CORE_REGISTRY_KEYS: tuple[str, ...] = (
    "block",
    "item",
    "block_entity_type",
    "entity_type",
    "menu",
    "creative_mode_tab",
    "recipe_type",
    "recipe_serializer",
    "sound_event",
    "fluid",
)
MODERN_REGISTRY_KEYS: tuple[str, ...] = (
    *CORE_REGISTRY_KEYS,
    "data_component_type",
)

CORE_SERVER_EXERCISED_KEYS: tuple[str, ...] = (
    "blocks",
    "items",
    "creative_tabs",
)
NEOFORGE_26_SERVER_EXERCISED_KEYS: tuple[str, ...] = (
    "blocks",
    "block_entities",
    "block_entity_roundtrips",
    "items",
    "creative_tabs",
    "network_payloads",
    "network_codec_roundtrips",
)

CORE_CLIENT_EXERCISED_KEYS: tuple[str, ...] = (
    "items",
    "creative_tabs",
)
NEOFORGE_26_CLIENT_EXERCISED_KEYS: tuple[str, ...] = (
    "items",
    "creative_tabs",
    "menus",
    "screens_laid_out",
)

SERVER_CHECK_IDS: tuple[str, ...] = (
    "mod_list_loaded",
    "runtime_registries_collected",
    "blocks_instantiated_and_placed",
    "block_entities_valid_and_roundtrip",
    "items_instantiated",
    "creative_tabs_inspected",
    "network_payloads_and_codec_roundtrip",
    "server_save_and_self_halt",
)
CLIENT_CHECK_IDS: tuple[str, ...] = (
    "client_diagnostics_markers",
    "title_screen_reached",
    "mod_list_loaded",
    "items_and_creative_tabs_title_safe",
    "menu_screen_bindings_and_layout",
    "screen_render_smoke",
    "runtime_registries_collected",
    "client_self_stop",
)

_STATIC_PASSED_BYPASS_RE = re.compile(
    r'\\"status\\":\\"passed\\"|\"status\":\"passed\"'
)


def _strip_java_comments(source: str) -> str:
    """Strip // line comments and /* ... */ block comments while preserving string/char literals."""
    out: list[str] = []
    n = len(source)
    i = 0
    while i < n:
        if source.startswith('"""', i):
            end = source.find('"""', i + 3)
            if end < 0:
                out.append(source[i:])
                break
            while end > i + 3 and source[end - 1] == "\\":
                nxt = source.find('"""', end + 1)
                if nxt < 0:
                    end = -1
                    break
                end = nxt
            if end < 0:
                out.append(source[i:])
                break
            out.append(source[i : end + 3])
            i = end + 3
            continue
        ch = source[i]
        if ch in ('"', "'"):
            quote_ch = ch
            out.append(ch)
            i += 1
            while i < n:
                c = source[i]
                out.append(c)
                i += 1
                if c == "\\" and i < n:
                    out.append(source[i])
                    i += 1
                elif c == quote_ch:
                    break
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            i += 2
            while i < n and not (source[i] == "*" and i + 1 < n and source[i + 1] == "/"):
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def is_mc_26_neoforge_target(target_loader: str, target_minecraft: str | None) -> bool:
    """Return True when the target is NeoForge on Minecraft 26.x+ (host-seeded probe era)."""
    if normalize_loader(target_loader) != "neoforge":
        return False
    nums = parse_mc_version_tuple(target_minecraft)
    return bool(nums and nums[0] >= 26)


def expected_probe_files(
    target_loader: str,
    target_minecraft: str | None = None,
) -> tuple[str, ...]:
    """Return the fixed relative file paths required in any probe source tree."""
    loader = normalize_loader(target_loader)
    if loader == "fabric":
        descriptor = "resources/fabric.mod.json"
    elif loader == "forge" or not neoforge_uses_neoforge_mods_toml(target_minecraft):
        descriptor = "resources/META-INF/mods.toml"
    else:
        descriptor = "resources/META-INF/neoforge.mods.toml"
    return (
        "src/modport/probe/ModPortProbeMod.java",
        "src/modport/probe/ModPortProbeClient.java",
        descriptor,
    )


def required_registry_keys(target_loader: str, target_minecraft: str | None) -> tuple[str, ...]:
    """Return registry keys required in runtime_registries for the target version."""
    if is_mc_26_neoforge_target(target_loader, target_minecraft):
        return MODERN_REGISTRY_KEYS
    return CORE_REGISTRY_KEYS


def required_exercised_keys(
    side: str,
    target_loader: str,
    target_minecraft: str | None,
) -> tuple[str, ...]:
    """Return exercised_counts keys required for the given side and target."""
    if is_mc_26_neoforge_target(target_loader, target_minecraft):
        return (
            NEOFORGE_26_SERVER_EXERCISED_KEYS
            if side == "server"
            else NEOFORGE_26_CLIENT_EXERCISED_KEYS
        )
    return CORE_SERVER_EXERCISED_KEYS if side == "server" else CORE_CLIENT_EXERCISED_KEYS


def probe_contract_document(
    target_loader: str,
    target_minecraft: str | None,
    *,
    loader_version: str | None = None,
) -> dict[str, Any]:
    """Build the fixed host probe contract handed read-only to probe_adapter."""
    loader = normalize_loader(target_loader)
    return {
        "schema_version": PROBE_CONTRACT_VERSION,
        "kind": "modport_probe_contract",
        "probe_mod_id": PROBE_MOD_ID,
        "marker_prefix": PROBE_MARKER_PREFIX,
        "report_schema_version": PROBE_REPORT_SCHEMA_VERSION,
        "report_kind": PROBE_REPORT_KIND,
        "target_loader": loader,
        "target_minecraft": str(target_minecraft or ""),
        "loader_version": str(loader_version or ""),
        "required_files": list(expected_probe_files(loader, target_minecraft)),
        "required_system_properties": list(REQUIRED_SYSTEM_PROPERTIES),
        "required_registry_keys": list(required_registry_keys(loader, target_minecraft)),
        "server_required_exercised_counts": list(
            required_exercised_keys("server", loader, target_minecraft)
        ),
        "client_required_exercised_counts": list(
            required_exercised_keys("client", loader, target_minecraft)
        ),
        "server_checks": list(SERVER_CHECK_IDS),
        "client_checks": list(CLIENT_CHECK_IDS),
        "error_row_schema": {
            "registry": "string",
            "id": "string",
            "phase": "string",
            "exception": "string",
            "message": "string",
        },
        "invariants": [
            "Read modport.probe.side, modport.probe.executionId, modport.probe.nonce, and modport.probe.expectedMods from System.getProperty.",
            "Emit exactly one single-line JSON report prefixed with 'MODPORT_NEOFORGE_PROBE ' on stdout and flush before halting.",
            "Set status='passed' ONLY when missing_mods is empty AND errors is empty (and reached_title=true on client); NEVER hardcode status='passed'.",
            "Report every expected mod either in loaded_mods or missing_mods (never silently drop unknown/missing mod IDs).",
            "Self-halt the server (server.halt(false)) and stop the client (mc.stop()) in finally blocks after emitting the report.",
            "Use modport.harness.ClientDiagnostics on client side to emit startup/resource_loading/onboarding/title/finished lifecycle markers via observe() (do not call observe() during characterization on TitleScreen without world/player).",
            "Do not use tab indentation in Java files and do not reference any specific migrated mod ID.",
        ],
    }


def validate_probe_source_tree(
    probe_dir: Path,
    *,
    target_loader: str,
    target_minecraft: str | None = None,
) -> list[str]:
    """Run static host checks on a candidate probe source directory."""
    errors: list[str] = []
    if not probe_dir.is_dir() or probe_dir.is_symlink():
        return [f"probe directory missing or symlink: {probe_dir}"]

    resolved_root = probe_dir.resolve()
    for p in probe_dir.rglob("*"):
        if p.is_symlink():
            errors.append(f"probe directory contains forbidden symlink: {p.relative_to(probe_dir).as_posix()}")
        elif not p.resolve().is_relative_to(resolved_root):
            errors.append(f"probe path escapes root: {p}")

    req_files = expected_probe_files(target_loader, target_minecraft)
    contents: dict[str, str] = {}
    for rel in req_files:
        fp = probe_dir / rel
        if not fp.is_file() or fp.is_symlink():
            errors.append(f"missing required probe file: {rel}")
            continue
        try:
            text = fp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"unreadable probe file {rel}: {exc}")
            continue
        if not text.strip():
            errors.append(f"empty probe file: {rel}")
            continue
        if rel.endswith(".java") and "\t" in text:
            errors.append(f"probe Java file contains tab characters: {rel}")
        contents[rel] = text

    if errors:
        return errors

    raw_combined_java = "\n".join(v for k, v in contents.items() if k.endswith(".java"))
    stripped_contents = {
        k: (_strip_java_comments(v) if k.endswith(".java") else v)
        for k, v in contents.items()
    }
    combined_java = "\n".join(v for k, v in stripped_contents.items() if k.endswith(".java"))
    for prop in REQUIRED_SYSTEM_PROPERTIES:
        if prop not in combined_java:
            errors.append(f"probe Java sources do not read required system property '{prop}'")

    if PROBE_MARKER_PREFIX.strip() not in combined_java:
        errors.append(f"probe Java sources do not emit marker prefix '{PROBE_MARKER_PREFIX.strip()}'")

    if "ClientDiagnostics" not in stripped_contents.get("src/modport/probe/ModPortProbeClient.java", ""):
        errors.append("ModPortProbeClient.java must emit lifecycle diagnostics via ClientDiagnostics")

    if _STATIC_PASSED_BYPASS_RE.search(raw_combined_java):
        errors.append("probe Java sources appear to hardcode status='passed' instead of deriving it from check results")

    desc_rel = req_files[2]
    desc_text = contents.get(desc_rel, "")
    if PROBE_MOD_ID not in desc_text:
        errors.append(f"probe descriptor {desc_rel} does not declare mod id '{PROBE_MOD_ID}'")

    return errors


def validate_probe_report_against_contract(
    report: Mapping[str, Any] | None,
    *,
    side: str,
    expected_mods: Sequence[str],
    target_loader: str,
    target_minecraft: str | None = None,
    expect_pass: bool = True,
    expected_missing_mods: Sequence[str] = (),
    expected_error_pairs: Sequence[tuple[str, str]] = (),
    min_exercised: Mapping[str, int] | None = None,
) -> list[str]:
    """Grade a parsed probe report (or summary dict) against the fixed host contract."""
    errors: list[str] = []
    if not isinstance(report, Mapping):
        return [f"{side} probe did not produce a structured report"]

    registries = report.get("runtime_registries")
    if not isinstance(registries, Mapping):
        errors.append(f"{side} probe report missing runtime_registries map")
    else:
        for key in required_registry_keys(target_loader, target_minecraft):
            val = registries.get(key)
            if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
                errors.append(f"{side} probe report missing or invalid runtime_registries[{key!r}]")

    counts = report.get("exercised_counts")
    if not isinstance(counts, Mapping):
        errors.append(f"{side} probe report missing exercised_counts map")
    else:
        for key in required_exercised_keys(side, target_loader, target_minecraft):
            val = counts.get(key)
            if type(val) is not int or val < 0:
                errors.append(f"{side} probe report missing or invalid exercised_counts[{key!r}]")
        for key, minimum in (min_exercised or {}).items():
            val = counts.get(key)
            if type(val) is not int or val < int(minimum):
                errors.append(
                    f"{side} probe exercised_counts[{key!r}]={val!r} < required minimum {int(minimum)}"
                )

    loaded = list(report.get("loaded_mods") or ())
    missing = list(report.get("missing_mods") or ())
    raw_errors = list(report.get("errors") or ())
    status = str(report.get("status") or "")

    if side == "client":
        if not bool(report.get("reached_title")):
            errors.append("client probe did not reach TitleScreen (reached_title != true)")
        if "process_executed" in report or "client_diagnostics" in report or "client_stages_seen" in report:
            client_diag = report.get("client_diagnostics")
            seen_stages = list(report.get("client_stages_seen") or ())
            diag_status = client_diag.get("status") if isinstance(client_diag, Mapping) else "absent"
            diag_err_cnt = int(client_diag.get("error_count") or 0) if isinstance(client_diag, Mapping) else 0
            if diag_status != "finished" or diag_err_cnt > 0:
                errors.append(
                    f"client probe lifecycle diagnostics did not finish cleanly "
                    f"(status={diag_status!r}, error_count={diag_err_cnt})"
                )
            elif "title" not in seen_stages or "finished" not in seen_stages:
                errors.append(
                    f"client probe lifecycle diagnostics missing title/finished stages (seen={seen_stages!r})"
                )

    if expect_pass:
        if status != "passed":
            errors.append(f"baseline {side} probe status was {status!r}, expected 'passed'")
        for mod_id in expected_mods:
            if mod_id not in loaded:
                errors.append(f"baseline {side} probe did not report expected mod {mod_id!r} in loaded_mods")
        if missing:
            errors.append(f"baseline {side} probe unexpectedly reported missing_mods={missing!r}")
        if raw_errors:
            errors.append(f"baseline {side} probe reported unexpected errors: {raw_errors[:4]!r}")
    else:
        if status == "passed":
            errors.append(f"negative-control {side} probe falsely reported status='passed'")
        for mod_id in expected_missing_mods:
            if mod_id not in missing:
                errors.append(
                    f"negative-control {side} probe failed to detect missing mod {mod_id!r} (missing_mods={missing!r})"
                )
        for req_reg, req_phase in expected_error_pairs:
            matched = False
            for row in raw_errors:
                if isinstance(row, Mapping):
                    if str(row.get("registry") or "") == req_reg and str(row.get("phase") or "") == req_phase:
                        matched = True
                        break
                elif isinstance(row, str):
                    if f"{req_reg}:" in row and f"({req_phase})" in row:
                        matched = True
                        break
            if not matched:
                errors.append(
                    f"negative-control {side} probe failed to detect planted fault "
                    f"registry={req_reg!r} phase={req_phase!r} (reported errors={raw_errors[:6]!r})"
                )

    return errors


def format_probe_validation_feedback(validation: Mapping[str, Any]) -> str:
    """Summarize host probe validation failures into concise instructions for probe_adapter."""
    phase = str(validation.get("phase") or "validation")
    errs = [str(e) for e in (validation.get("errors") or ())[:16]]
    log_tail = str(validation.get("log_tail") or "").strip()
    parts = [f"Host probe validation failed at phase '{phase}'."]
    if errs:
        parts.append("Errors:\n" + "\n".join(f"- {e}" for e in errs))
    if log_tail:
        parts.append("Compiler/runtime log tail:\n" + log_tail[-4000:])
    parts.append(
        "Fix the probe files under probe/ to satisfy .modport/in/probe-contract.json "
        "without weakening any check, and do not hardcode status='passed'."
    )
    return "\n\n".join(parts)
