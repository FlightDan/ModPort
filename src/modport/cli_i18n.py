"""Localization support for the Click-based command line interface."""
from __future__ import annotations

from functools import lru_cache
import importlib.resources
import json
import locale
import os
from pathlib import Path
from typing import Any

import click

from .user_paths import data_root

SUPPORTED_LANGUAGES = ("en", "zh-CN")

# English is the source catalog and the fallback for untranslated content.
ENGLISH = {
    "program.description": "Forge to NeoForge migration on Dispatcher SDK",
    "help.lang": "interface language (en or zh-CN); a manual choice is remembered",
    "help.models": "show or edit model settings independently of workflow versions",
    "help.models.show": "show effective model settings",
    "help.models.set": "save a model and reasoning effort for one role",
    "help.models.config_show": "model JSON file (default: modport-models.json in the current directory)",
    "help.models.config_set": "model JSON file to update (default: modport-models.json in the current directory)",
    "help.web": "serve a password-protected read-only LAN progress page",
    "help.handoff_create": "package selected evidence and Git commits without scheduler history",
    "help.handoff_include": "explicit source-relative evidence file; repeat for each file",
    "help.handoff_head": "exclude uncommitted target worktree changes and package only HEAD",
    "help.run_model_config": "model JSON file to freeze for this Run",
    "help.run_handoff": "verified artifact-only handoff package for a fresh Run",
    "help.run_verify_artifact": "run fresh contract and behavior verification against the handed-off target artifact",
    "help.run_inherit_harness": "restore handoff harness sources before fresh verification (requires --handoff)",
    "help.dependency_cache": "verified Maven seed store (default: dependency-cache beside output root)",
    "help.no_dependency_cache": "start without a shared dependency seed",
    "help.validation_scope": "compile_package defers runtime/game behavior tests and keeps acceptance unverified",
    "help.requirements": "additional migration and acceptance scope, frozen with the Run",
    "help.skill_generate": "generate or reuse an independently approved exact-version skill",
    "help.recover_native_goals": "resume interrupted coder goals in their existing native threads",
    "help.status_detail": "read the full Run snapshot; may require a bounded database backup",
    "help.status_task": "read one task's latest SDK attempt without expanding the Run",
    "help.recover_cleanup": "reconcile one settled OpenCode process tree without rerunning its author",
    "help.cleanup_command_id": "exact settled coder execution ID with unconfirmed cleanup",
    "help.reopen": "formally reopen one settled failed stage in the same SDK Run",
    "help.reopen_verification": "reopen a reconciled interrupted verification under the current host deployment",
    "help.research_import": "import administrator evidence, independently review and resume affected tasks",
    "help.sdk_inspect": "inspect imported SDK and both stores without opening writers",
    "help.dependency_cache_command": "fetch or verify pinned host-managed Maven dependencies",
    "help.cache_fetch": "fetch HTTPS bytes or import a verified local download",
    "help.cache_coordinate": "group:artifact:version",
    "help.cache_url": "source provenance URL",
    "help.cache_sha256": "expected artifact SHA-256",
    "help.cache_file": "import a local download instead of requesting URL",
    "help.cache_pom_url": "original POM URL; requires --pom-sha256",
    "help.cache_no_transitive": "explicitly publish a bare JAR with a generated minimal POM",
    "help.cache_pom_file": "original POM file for --file imports",
    "help.cache_verify": "verify every cached byte and print its manifest",
    "help.continue": "retain settled work and continue in a new SDK segment",
    "help.continue_start_stage": "explicitly reopen the selected target verification tail",
    "help.continue_seconds": "continuation preserves the original deadline; finite extensions are rejected",
    "help.continue_upgrade": "create an explicitly linked segment with the installed workflow definition",
    "help.continue_isolate_runtime": "preserve prior worlds and use a new persistent target test environment; requires current workflow",
    "help.continue_model_config": "explicit model settings for the new segment; omit to retain frozen settings",
    "help.continue_assignments": "continuation preserves the assignment budget; only zero is accepted",
    "help.continue_no_assignment_limit": "removing the original assignment limit is unsupported",
    "help.continue_progress": "continue for 8h; extend only on observed progress within a 12h cap",
    "help.retry_dependency_cache": "explicit verified dependency store for the new Run",
    "help.unlimited_budget": "remove time, token, and agent call/turn limits (retains rework round and disk safety guards; also via MODPORT_UNLIMITED_BUDGET=1)",
    "help.argparse_help": "show this help message and exit",
    "help.argparse_usage": "usage:",
    "help.argparse_positionals": "positional arguments:",
    "help.argparse_options": "options:",
    "help.argparse_optional_arguments": "optional arguments:",
    "error.prefix": "modport",
    "error.verify_requires_handoff": "run --verify-artifact requires --handoff",
    "error.verify_no_harness": "run --verify-artifact uses a fresh contract and cannot inherit a harness",
    "error.inherit_requires_handoff": "run --inherit-harness requires --handoff",
    "error.platform_requires_versions": "platform generation requires source and target Minecraft versions",
    "error.pom_file_requires_file": "--pom-file requires --file",
    "error.keyboard_interrupt": "host stopped; inspect the v2 Run before resume/recover",
}


def canonical_cli_language(value: str) -> str:
    """Normalize common language tags while leaving unsupported values intact."""
    tag = value.strip().split(".", 1)[0].split("@", 1)[0].replace("_", "-").lower()
    if tag == "zh" or tag.startswith("zh-") or tag.startswith("chinese"):
        return "zh-CN"
    if tag == "en" or tag.startswith("en-") or tag.startswith("english"):
        return "en"
    return value


def _supported_language(value: str | None) -> str | None:
    if value is None:
        return None
    canonical = canonical_cli_language(value)
    return canonical if canonical in SUPPORTED_LANGUAGES else None


def system_language() -> str:
    """Select Chinese or English from the process/system locale."""
    for name in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
        value = os.environ.get(name)
        if value:
            candidate = value.split(":", 1)[0] if name == "LANGUAGE" else value
            return _supported_language(candidate) or "en"
    try:
        message_locale = locale.getlocale(locale.LC_MESSAGES)[0]
    except (AttributeError, TypeError, ValueError):
        message_locale = None
    try:
        process_locale = locale.getlocale()[0]
    except (TypeError, ValueError):
        process_locale = None
    for candidate in (message_locale, process_locale):
        language = _supported_language(candidate)
        if language:
            return language
    return "en"


def preference_path() -> Path:
    """Return a per-user preference location without creating it."""
    return data_root() / "cli-language.json"


def load_preference(path: Path | None = None) -> str | None:
    try:
        value = json.loads((path or preference_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(value, dict):
        return None
    return _supported_language(value.get("language")) if isinstance(value.get("language"), str) else None


def save_preference(language: str, path: Path | None = None) -> None:
    """Remember an explicit supported CLI language, outside every Run directory."""
    selected = _supported_language(language)
    if selected is None:
        return
    target = path or preference_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"language": selected}, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        return


def language_from_arguments(argv: list[str] | tuple[str, ...] | None) -> str | None:
    """Find the last valid --lang value without consuming or validating argv."""
    if argv is None:
        return None
    found = None
    index = 0
    while index < len(argv):
        item = argv[index]
        value = None
        if item == "--lang" and index + 1 < len(argv) and not argv[index + 1].startswith("-"):
            value = argv[index + 1]
            index += 1
        elif item.startswith("--lang="):
            value = item.partition("=")[2]
        if value:
            found = _supported_language(value)
        index += 1
    return found


def resolve_language(explicit: str | None = None) -> str:
    """Resolve an explicit choice, a saved manual choice, then the system locale."""
    return _supported_language(explicit) or load_preference() or system_language()


def translate(key: str, language: str = "en", **values: Any) -> str:
    english = ENGLISH.get(key, key)
    selected = _supported_language(language) or "en"
    translated = _chinese_catalog().get(key, english) if selected != "en" else english
    try:
        return translated.format(**values) if values else translated
    except (KeyError, ValueError):
        return translated


@lru_cache(maxsize=1)
def _chinese_catalog() -> dict[str, str]:
    try:
        resource = importlib.resources.files("modport").joinpath("locales", "cli_zh-CN.json")
        catalog = json.loads(resource.read_text(encoding="utf-8"))
    except (OSError, ModuleNotFoundError, ValueError, TypeError):
        return {}
    return catalog if isinstance(catalog, dict) else {}


def format_click_error(exc: click.ClickException, language: str) -> str:
    """Format structured Click exceptions directly without scraping English prose."""
    if _supported_language(language) != "zh-CN":
        return exc.format_message()
    if isinstance(exc, click.NoSuchOption):
        return f"无法识别的参数：{exc.option_name}"
    if isinstance(exc, click.MissingParameter):
        hint = exc.param.get_error_hint(exc.ctx) if exc.param is not None and exc.ctx is not None else ""
        return f"以下参数为必填项：{hint}" if hint else "缺少必填参数"
    if isinstance(exc, click.BadParameter):
        hint = exc.param.get_error_hint(exc.ctx) if exc.param is not None and exc.ctx is not None else ""
        if exc.param is not None and isinstance(exc.param.type, click.Choice):
            choices = ", ".join(repr(str(c)) for c in exc.param.type.choices)
            return f"参数 {hint}：无效选项：（可选值：{choices}）"
        return f"参数 {hint}：{exc.message}" if hint else exc.message
    return exc.format_message()
