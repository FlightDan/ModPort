"""Repository invariant linter for ModPort 2.0.0 (workflow v1).

Stdlib-only AST, static, and import-time checks enforcing mechanically
verifiable repository rules without introducing any hash, checksum, or
fingerprint verification.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys
from typing import Iterable, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]

# Rule 1: target modules where unsolicited hash/checksum/fingerprint gates are forbidden
NO_HASH_IMPORT_MODULES = (
    "src/modport/client_harness.py",
    "src/modport/contracts.py",
)
NO_HASH_GATE_MODULES = (
    "src/modport/client_harness.py",
    "src/modport/contracts.py",
    "src/modport/prompts.py",
    "src/modport/neoforge_probe.py",
    "src/modport/manifest_alignment.py",
)
FORBIDDEN_HASH_IMPORTS = frozenset({"hashlib", "hmac", "zlib"})
FORBIDDEN_HASH_CALLS = frozenset({"sha1", "sha256", "sha512", "md5", "blake2b", "blake2s", "adler32", "crc32"})
UNSOLICITED_FINGERPRINT_KEYS = frozenset({
    "source_fingerprint",
    "candidate_fingerprint",
    "rubric_fingerprint",
    "expected_sha256",
    "expected_sha1",
    "expected_checksum",
    "expected_hash",
    "rubric_sha256",
    "rubric_sha1",
})
CLIENT_HARNESS_FORBIDDEN_STRINGS = re.compile(
    r"(?:MessageDigest|SHA-?256|SHA-?1|source_fingerprint|checksum|fingerprint|hashlib)",
    re.IGNORECASE,
)
PROMPT_HARNESS_AFFIRMATIVE_HASH_GATE = re.compile(
    r"(?:"
    r"MessageDigest\s*\.\s*getInstance"
    r"|(?:must|should|always)\s+(?:verify|compare|check|compute|calculate|validate|assert)\s+"
    r"(?:the\s+|a\s+|an\s+)?(?:sha-?256|sha-?1|checksum|fingerprint|source_fingerprint|digest|hash)"
    r"|(?:verify|compare|assert)\s+(?:that\s+)?(?:source_fingerprint|candidate_fingerprint|rubric_fingerprint|"
    r"sha-?256|sha-?1|checksum)"
    r")",
    re.IGNORECASE,
)
PROHIBITION_CONTEXT = re.compile(
    r"\b(?:do not|don't|must not|never|without|prohibits?|forbidden|cannot|not compare|not calculate|no additional)\b",
    re.IGNORECASE,
)

# Rule 2: public docs & release scripts boundary
PUBLIC_DOC_FILES = (
    "README.md",
    "README.en.md",
    "CONTRIBUTING.md",
)
PUBLIC_RELEASE_FILES = (
    "scripts/build_source.py",
    "MANIFEST.in",
)
MARKDOWN_INTERNAL_LINK = re.compile(
    r"\]\(\s*(?:\./)?(?:devdoc|legacy)/[^)]*\)"
    r"|^\s*\[[^\]]+\]:\s*(?:\./)?(?:devdoc|legacy)/",
    re.MULTILINE,
)
INTERNAL_FILE_PATH_REF = re.compile(r"(?<![A-Za-z0-9_.-])(?:devdoc|legacy)/[A-Za-z0-9_.*-]+")
MANIFEST_INTERNAL_INCLUDE = re.compile(
    r"^\s*(?:include|recursive-include|graft)\s+.*\b(?:devdoc|legacy)(?:/|\b)",
    re.MULTILINE,
)

# Rule 3: legacy/deployments references
LEGACY_DEPLOYMENTS_PATTERN = re.compile(
    r"(?:legacy[/\\]+deployments|\bfrom\s+legacy\b|\bimport\s+legacy\b)"
)

# Rule 4: Dispatcher SDK SQLite database names (read-only allowed; writes forbidden)
SDK_DATABASE_NAMES = (
    "kernel.db",
    "kernel.sqlite3",
    "orchestrator.db",
    "orchestrator.sqlite3",
    "agent_control.db",
    "agent_control.sqlite3",
    "settlement_journal.db",
    "settlement_journal.sqlite3",
    "control.sqlite3",
    "budget.sqlite3",
    "state.sqlite3",
)
MODPORT_OWNED_DB_NAMES = (
    "desktop.sqlite3",
    "context-graph.sqlite3",
    "wiki-graph.sqlite3",
)
SQL_WRITE_PATTERN = re.compile(
    r"\b(?:INSERT\s+INTO|INSERT\s+OR|UPDATE\s+\w+\s+SET|DELETE\s+FROM|REPLACE\s+INTO|"
    r"DROP\s+TABLE|ALTER\s+TABLE|CREATE\s+TABLE|CREATE\s+INDEX|VACUUM|ATTACH\s+DATABASE)\b",
    re.IGNORECASE,
)

# Rule 6: mod-specific or host-specific hardcoding in framework modules
MOD_HARDCODING_PATTERN = re.compile(
    r"(?:"
    r"\bhyperbox\b"
    r"|\binfiniverse\b"
    r"|\bHDDworkspace\b"
    r"|\bmodport-archives\b"
    r"|(?<![A-Za-z0-9_.-])/root/modport(?:/|\b)"
    r"|(?<![A-Za-z0-9_.-])/root/(?:runs|deployments)(?:/|\b)"
    r"|(?<![A-Za-z0-9_.-])/home/[A-Za-z0-9_.-]+/"
    r"|[A-Za-z]:\\\\Users\\\\"
    r"|[A-Za-z]:/Users/"
    r")",
    re.IGNORECASE,
)

# Rule 7: forbidden side-effect imports and filesystem calls in models.py
MODELS_FORBIDDEN_IMPORTS = frozenset({
    "subprocess",
    "shutil",
    "socket",
    "http",
    "urllib.request",
    "ssl",
    "ftplib",
    "smtplib",
    "requests",
    "httpx",
    "aiohttp",
    "sqlite3",
    "os",
    "tempfile",
    "glob",
    "asyncio",
    "multiprocessing",
    "threading",
})
MODELS_FORBIDDEN_ATTR_CALLS = frozenset({
    "read_text",
    "write_text",
    "read_bytes",
    "write_bytes",
    "exists",
    "is_file",
    "is_dir",
    "mkdir",
    "unlink",
    "rmdir",
    "open",
    "stat",
    "lstat",
    "iterdir",
    "glob",
    "rglob",
})

# Rule 8: snake_case module name pattern
SNAKE_CASE_MODULE = re.compile(r"^(?:_+[a-z0-9_]+|[a-z][a-z0-9_]*)$")

# Rule 9: runtime rule & skill path extraction
RULE_OR_SKILL_REF_PATTERN = re.compile(
    r"(artifacts/rules/debug-skills/[A-Za-z0-9_./-]+|"
    r"artifacts/rules/[A-Za-z0-9_.-]+\.(?:md|json)|"
    r"(?<![A-Za-z0-9_.-])rules/[A-Za-z0-9_./-]+\.(?:md|json)|"
    r"(?<![A-Za-z0-9_.-])vendor_skills/[A-Za-z0-9_./-]+)"
)
STALE_REQUEST_REWORK_ALLOW = re.compile(
    r"(?:alias|compatibility|legacy|submit_decision|decide)",
    re.IGNORECASE,
)

# Documented dispatcher-sdk pins must match pyproject.toml
SDK_PIN_PATTERN = re.compile(r"dispatcher[-_]sdk==([0-9][0-9A-Za-z._-]*)")

# Release notices required in scripts/build_source.py
REQUIRED_RELEASE_NOTICES = (
    "LICENSE",
    "NOTICE",
    "ATTRIBUTION.md",
    "THIRD_PARTY_NOTICES.md",
)
FORBIDDEN_RELEASE_PREFIXES = ("devdoc/", "legacy/", ".codex/", "runs/")

POSIX_ONLY_STDLIB_MODULES = frozenset({
    "crypt",
    "curses",
    "dbm.gnu",
    "dbm.ndbm",
    "fcntl",
    "grp",
    "nis",
    "pty",
    "pwd",
    "readline",
    "resource",
    "spwd",
    "syslog",
    "termios",
    "tty",
})


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int | None
    message: str

    def format(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line is not None else self.path
        return f"[{self.rule}] {loc}: {self.message}"


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _parse_python(path: Path, root: Path, rule: str) -> tuple[str, ast.Module] | list[Violation]:
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [Violation(rule, _rel(path, root), None, f"unable to read file: {exc}")]
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return [Violation(rule, _rel(path, root), exc.lineno, f"syntax error: {exc.msg}")]
    return source, tree


def _iter_imported_modules(tree: ast.AST) -> Iterable[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base:
                yield base, node.lineno
            for alias in node.names:
                if base:
                    yield f"{base}.{alias.name}", node.lineno
                else:
                    yield alias.name, node.lineno


def _string_literals(tree: ast.AST) -> Iterable[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value, node.lineno


def _compare_references_fingerprint_or_hash(node: ast.Compare) -> str | None:
    """Return offending symbol name if an AST comparison gates on fingerprint/hash equality."""
    all_parts = [node.left, *node.comparators]
    text_parts = [ast.unparse(part) for part in all_parts]
    joined = " ".join(text_parts)
    for key in UNSOLICITED_FINGERPRINT_KEYS:
        if key in joined:
            # Comparing a literal key name for dict/schema filtering like `k != 'source_fingerprint'`
            # is schema stripping, not a value comparison gate; detect value comparisons.
            is_key_filter = any(
                isinstance(part, ast.Constant) and part.value == key
                for part in all_parts
            )
            if not is_key_filter:
                return key
    for part in all_parts:
        for sub in ast.walk(part):
            if isinstance(sub, ast.Call):
                func_name = ast.unparse(sub.func)
                if any(
                    func_name == name or func_name.endswith("." + name)
                    for name in ("sha256", "sha1", "md5", "hexdigest")
                ):
                    return func_name
    return None


def check_no_unsolicited_hash_verification(root: Path, *, check_runtime: bool = True) -> list[Violation]:
    """Rule 1: forbid unsolicited hash/checksum/fingerprint verification gates."""
    rule = "no_unsolicited_hash_verification"
    violations: list[Violation] = []

    # 1a. client_harness.py & author_contracts.py must never import hash modules or call hash funcs
    for rel_path in NO_HASH_IMPORT_MODULES:
        path = root / rel_path
        if not path.is_file():
            continue
        parsed = _parse_python(path, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
            continue
        _, tree = parsed
        for mod, lineno in _iter_imported_modules(tree):
            top = mod.split(".")[0]
            if top in FORBIDDEN_HASH_IMPORTS:
                violations.append(
                    Violation(rule, rel_path, lineno, f"forbidden hash/checksum import '{mod}'")
                )
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                callee = ast.unparse(node.func)
                leaf = callee.rsplit(".", 1)[-1]
                if leaf in FORBIDDEN_HASH_CALLS:
                    violations.append(
                        Violation(rule, rel_path, node.lineno, f"forbidden hash/checksum call '{callee}'")
                    )
        if rel_path.endswith("client_harness.py"):
            for value, lineno in _string_literals(tree):
                match = CLIENT_HARNESS_FORBIDDEN_STRINGS.search(value)
                if match and not PROHIBITION_CONTEXT.search(value):
                    violations.append(
                        Violation(
                            rule,
                            rel_path,
                            lineno,
                            f"generated client harness template references '{match.group(0)}'",
                        )
                    )

    # 1b. All four harness/prompt/contract/test modules: no fingerprint/hash comparison gates or
    #     affirmative verification instructions in templates/prompts
    for rel_path in NO_HASH_GATE_MODULES:
        path = root / rel_path
        if not path.is_file():
            continue
        parsed = _parse_python(path, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
            continue
        _, tree = parsed
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                offender = _compare_references_fingerprint_or_hash(node)
                if offender is not None:
                    violations.append(
                        Violation(
                            rule,
                            rel_path,
                            node.lineno,
                            f"unsolicited hash/fingerprint comparison gate involving '{offender}'",
                        )
                    )
        for value, lineno in _string_literals(tree):
            match = PROMPT_HARNESS_AFFIRMATIVE_HASH_GATE.search(value)
            if match and not PROHIBITION_CONTEXT.search(value):
                violations.append(
                    Violation(
                        rule,
                        rel_path,
                        lineno,
                        f"prompt/harness string instructs hash/fingerprint verification: '{match.group(0)}'",
                    )
                )

    # 1c. Self-check: linter and repo invariant tests must never import hash modules
    for rel_path in ("scripts/lint_repo_invariants.py", "tests/test_repo_invariants.py"):
        path = root / rel_path
        if not path.is_file():
            continue
        parsed = _parse_python(path, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
            continue
        _, tree = parsed
        for mod, lineno in _iter_imported_modules(tree):
            top = mod.split(".")[0]
            if top in FORBIDDEN_HASH_IMPORTS:
                violations.append(
                    Violation(rule, rel_path, lineno, f"invariant enforcement must not import '{mod}'")
                )

    return violations


def check_public_docs_audience_boundary(root: Path) -> list[Violation]:
    """Rule 2: public docs & release packaging must not link to or depend on devdoc/ or legacy/."""
    rule = "public_docs_audience_boundary"
    violations: list[Violation] = []

    docs_dir = root / "docs"
    doc_paths: list[Path] = []
    if docs_dir.is_dir():
        doc_paths.extend(sorted(docs_dir.glob("*.md")))
    for rel_path in PUBLIC_DOC_FILES:
        candidate = root / rel_path
        if candidate.is_file():
            doc_paths.append(candidate)

    for path in doc_paths:
        rel_path = _rel(path, root)
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if MARKDOWN_INTERNAL_LINK.search(line):
                violations.append(
                    Violation(rule, rel_path, lineno, "public doc links to internal devdoc/ or legacy/")
                )
            elif INTERNAL_FILE_PATH_REF.search(line):
                violations.append(
                    Violation(
                        rule,
                        rel_path,
                        lineno,
                        f"public doc references internal file path: '{INTERNAL_FILE_PATH_REF.search(line).group(0)}'",
                    )
                )

    build_source = root / "scripts" / "build_source.py"
    if build_source.is_file():
        parsed = _parse_python(build_source, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
        else:
            _, tree = parsed
            project_files: list[str] = []
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "PROJECT_FILES":
                            if isinstance(node.value, (ast.Tuple, ast.List)):
                                for elt in node.value.elts:
                                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                        project_files.append(elt.value)
            for entry in project_files:
                if any(entry == p.rstrip("/") or entry.startswith(p) for p in FORBIDDEN_RELEASE_PREFIXES):
                    violations.append(
                        Violation(rule, "scripts/build_source.py", None, f"PROJECT_FILES includes excluded path '{entry}'")
                    )
            for notice in REQUIRED_RELEASE_NOTICES:
                if project_files and notice not in project_files:
                    violations.append(
                        Violation(rule, "scripts/build_source.py", None, f"PROJECT_FILES missing required notice '{notice}'")
                    )
            for value, lineno in _string_literals(tree):
                if re.search(r"(?:^|/)(?:devdoc|legacy)(?:/|$)", value):
                    violations.append(
                        Violation(rule, "scripts/build_source.py", lineno, f"build_source references internal path '{value}'")
                    )

    manifest_in = root / "MANIFEST.in"
    if manifest_in.is_file():
        for lineno, line in enumerate(manifest_in.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if MANIFEST_INTERNAL_INCLUDE.search(line):
                violations.append(
                    Violation(rule, "MANIFEST.in", lineno, f"MANIFEST.in includes internal directory: {stripped}")
                )

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="replace")
        license_line = next(
            (line for line in text.splitlines() if line.strip().startswith("license-files")),
            None,
        )
        if license_line is not None:
            for notice in REQUIRED_RELEASE_NOTICES:
                if f'"{notice}"' not in license_line and f"'{notice}'" not in license_line:
                    violations.append(
                        Violation(
                            rule,
                            "pyproject.toml",
                            None,
                            f"pyproject.toml license-files missing required notice '{notice}'",
                        )
                    )

    return violations


def check_no_legacy_deployments_references(root: Path) -> list[Violation]:
    """Rule 3: no legacy/deployments/ imports or copy references in src/modport/ or tests/."""
    rule = "no_legacy_deployments_references"
    violations: list[Violation] = []

    for folder in ("src/modport", "tests"):
        base = root / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel_path = _rel(path, root)
            try:
                source = path.read_text(encoding="utf-8")
            except OSError as exc:
                violations.append(Violation(rule, rel_path, None, f"unable to read file: {exc}"))
                continue
            if "legacy" not in source:
                continue
            for lineno, line in enumerate(source.splitlines(), 1):
                if LEGACY_DEPLOYMENTS_PATTERN.search(line):
                    violations.append(
                        Violation(rule, rel_path, lineno, "forbidden legacy/deployments reference or legacy import")
                    )
            if "deployments" in source:
                try:
                    tree = ast.parse(source, filename=str(path))
                except SyntaxError as exc:
                    violations.append(Violation(rule, rel_path, exc.lineno, f"syntax error: {exc.msg}"))
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                        rendered = ast.unparse(node)
                        if ("'legacy'" in rendered and "'deployments'" in rendered) or (
                            '"legacy"' in rendered and '"deployments"' in rendered
                        ):
                            violations.append(
                                Violation(
                                    rule,
                                    rel_path,
                                    node.lineno,
                                    "forbidden Path join referencing legacy/deployments",
                                )
                            )

    return violations


def _is_readonly_sqlite_connect(call: ast.Call, scope_assignments: dict[str, str]) -> bool:
    """Return True if sqlite3.connect(...) explicitly opens in read-only URI mode."""
    has_uri_true = any(
        kw.arg == "uri" and isinstance(kw.value, ast.Constant) and kw.value.value is True
        for kw in call.keywords
    )
    if not has_uri_true or not call.args:
        return False
    target_src = ast.unparse(call.args[0])
    if "mode=ro" in target_src:
        return True
    if isinstance(call.args[0], ast.Name):
        assigned = scope_assignments.get(call.args[0].id, "")
        if "mode=ro" in assigned:
            return True
    return False


def _scope_mentions_sdk_db(scope: ast.AST, call: ast.Call) -> str | None:
    """Identify if a sqlite3.connect call or its enclosing function targets an SDK database."""
    target_src = ast.unparse(call.args[0]) if call.args else ""
    if any(owned in target_src for owned in MODPORT_OWNED_DB_NAMES):
        return None
    for db in SDK_DATABASE_NAMES:
        if db in target_src:
            return db
    scope_src = ast.unparse(scope)
    if any(owned in scope_src for owned in MODPORT_OWNED_DB_NAMES) and not any(
        db in target_src for db in SDK_DATABASE_NAMES
    ):
        # e.g. desktop_state.py connects to self.database = self.root / 'desktop.sqlite3'
        return None
    for db in SDK_DATABASE_NAMES:
        if db in scope_src:
            return db
    return None


def check_no_direct_sqlite_writes_to_sdk_dbs(root: Path) -> list[Violation]:
    """Rule 4: forbid direct SQLite writes to Dispatcher SDK databases in src/modport/."""
    rule = "no_direct_sqlite_writes_to_sdk_dbs"
    violations: list[Violation] = []
    base = root / "src" / "modport"
    if not base.is_dir():
        return violations

    for path in sorted(base.rglob("*.py")):
        rel_path = _rel(path, root)
        try:
            raw_source = path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(Violation(rule, rel_path, None, f"unable to read file: {exc}"))
            continue
        if "connect(" not in raw_source and "dispatcher_sdk.core." not in raw_source:
            continue
        try:
            tree = ast.parse(raw_source, filename=str(path))
        except SyntaxError as exc:
            violations.append(Violation(rule, rel_path, exc.lineno, f"syntax error: {exc.msg}"))
            continue

        for mod, lineno in _iter_imported_modules(tree):
            if mod == "dispatcher_sdk.core.db" or mod.startswith("dispatcher_sdk.core.db.") or mod == "dispatcher_sdk.core._tables" or mod.startswith("dispatcher_sdk.core._tables."):
                violations.append(
                    Violation(
                        rule,
                        rel_path,
                        lineno,
                        f"forbidden internal SDK database table import '{mod}'; use public dispatcher_sdk APIs",
                    )
                )
        if "connect(" not in raw_source:
            continue

        # Walk function/async-function scopes plus module-level statements
        scopes: list[ast.AST] = [tree]
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scopes.append(node)

        checked_connect_lines: set[int] = set()
        checked_exec_lines: set[int] = set()

        for scope in reversed(scopes):  # innermost functions first
            # Collect local variable assignments for URI/path tracing
            assignments: dict[str, str] = {}
            scope_nodes = list(ast.walk(scope))
            for n in scope_nodes:
                if isinstance(n, ast.Assign):
                    rhs = ast.unparse(n.value)
                    for target in n.targets:
                        if isinstance(target, ast.Name):
                            assignments[target.id] = rhs
                elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
                    assignments[n.target.id] = ast.unparse(n.value)

            scope_has_sdk_connect = False
            for n in scope_nodes:
                if not isinstance(n, ast.Call):
                    continue
                callee = ast.unparse(n.func)
                if callee == "sqlite3.connect" or callee.endswith(".connect"):
                    if not (callee == "sqlite3.connect" or callee == "connect"):
                        continue
                    if n.lineno in checked_connect_lines:
                        continue
                    # Resolve argument variable if needed
                    arg_src = ast.unparse(n.args[0]) if n.args else ""
                    resolved_arg = assignments.get(arg_src, arg_src)
                    if any(owned in resolved_arg for owned in MODPORT_OWNED_DB_NAMES):
                        checked_connect_lines.add(n.lineno)
                        continue
                    sdk_db = None
                    for db in SDK_DATABASE_NAMES:
                        if db in resolved_arg:
                            sdk_db = db
                            break
                    if sdk_db is None:
                        sdk_db = _scope_mentions_sdk_db(scope, n)
                    if sdk_db is not None:
                        checked_connect_lines.add(n.lineno)
                        scope_has_sdk_connect = True
                        if not _is_readonly_sqlite_connect(n, assignments):
                            violations.append(
                                Violation(
                                    rule,
                                    rel_path,
                                    n.lineno,
                                    f"non-readonly sqlite3.connect targeting SDK database '{sdk_db}'",
                                )
                            )

            if scope_has_sdk_connect:
                for n in scope_nodes:
                    if not isinstance(n, ast.Call) or n.lineno in checked_exec_lines:
                        continue
                    if isinstance(n.func, ast.Attribute) and n.func.attr in {
                        "execute",
                        "executemany",
                        "executescript",
                    }:
                        for arg in n.args:
                            for text, _ in _string_literals(arg):
                                match = SQL_WRITE_PATTERN.search(text)
                                if match:
                                    checked_exec_lines.add(n.lineno)
                                    violations.append(
                                        Violation(
                                            rule,
                                            rel_path,
                                            n.lineno,
                                            f"SQLite write statement '{match.group(0)}' in SDK DB scope",
                                        )
                                    )

    return violations


def check_single_workflow_version_source_of_truth(
    root: Path, *, check_runtime: bool = True
) -> list[Violation]:
    """Rule 5: single workflow version source of truth & decoupled models.json."""
    rule = "single_workflow_version_source_of_truth"
    violations: list[Violation] = []

    wv_path = root / "src" / "modport" / "workflow_version.py"
    wf_path = root / "src" / "modport" / "workflow.py"
    mp_path = root / "src" / "modport" / "model_policy.py"
    models_json = root / "src" / "modport" / "rules" / "models.json"

    # 5a. workflow_version.py defines NEWEST_WORKFLOW_VERSION = 1
    if not wv_path.is_file():
        violations.append(Violation(rule, "src/modport/workflow_version.py", None, "missing workflow_version.py"))
    else:
        parsed = _parse_python(wv_path, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
        else:
            _, tree = parsed
            found_val: object = None
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "NEWEST_WORKFLOW_VERSION":
                            if isinstance(node.value, ast.Constant):
                                found_val = node.value.value
            if found_val != 1 or type(found_val) is not int:
                violations.append(
                    Violation(
                        rule,
                        "src/modport/workflow_version.py",
                        None,
                        f"NEWEST_WORKFLOW_VERSION must be integer literal 1, got {found_val!r}",
                    )
                )

    # 5b. workflow.py imports WORKFLOW_VERSION from .workflow_version rather than redefining
    if wf_path.is_file():
        parsed = _parse_python(wf_path, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
        else:
            _, tree = parsed
            imported_alias = False
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.module == "workflow_version":
                    for alias in node.names:
                        if alias.name == "NEWEST_WORKFLOW_VERSION" and alias.asname == "WORKFLOW_VERSION":
                            imported_alias = True
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "WORKFLOW_VERSION":
                            violations.append(
                                Violation(
                                    rule,
                                    "src/modport/workflow.py",
                                    node.lineno,
                                    "WORKFLOW_VERSION must be imported from .workflow_version, not reassigned",
                                )
                            )
            if not imported_alias:
                violations.append(
                    Violation(
                        rule,
                        "src/modport/workflow.py",
                        None,
                        "workflow.py must import NEWEST_WORKFLOW_VERSION as WORKFLOW_VERSION from .workflow_version",
                    )
                )

    # 5c. No other module under src/modport/ defines NEWEST_WORKFLOW_VERSION or WORKFLOW_VERSION
    src_pkg = root / "src" / "modport"
    if src_pkg.is_dir():
        for path in sorted(src_pkg.glob("*.py")):
            if path.name in {"workflow_version.py", "workflow.py"}:
                continue
            try:
                raw_source = path.read_text(encoding="utf-8")
            except OSError as exc:
                violations.append(Violation(rule, _rel(path, root), None, f"unable to read file: {exc}"))
                continue
            if "WORKFLOW_VERSION" not in raw_source:
                continue
            try:
                tree = ast.parse(raw_source, filename=str(path))
            except SyntaxError as exc:
                violations.append(Violation(rule, _rel(path, root), exc.lineno, f"syntax error: {exc.msg}"))
                continue
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id in {
                            "NEWEST_WORKFLOW_VERSION",
                            "WORKFLOW_VERSION",
                        }:
                            violations.append(
                                Violation(
                                    rule,
                                    _rel(path, root),
                                    node.lineno,
                                    f"duplicate workflow version constant '{target.id}' outside workflow_version.py",
                                )
                            )

    # 5d. model_policy.py and rules/models.json must be decoupled from workflow version
    if mp_path.is_file():
        parsed = _parse_python(mp_path, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
        else:
            source, tree = parsed
            for mod, lineno in _iter_imported_modules(tree):
                if "workflow_version" in mod or mod.endswith("workflow"):
                    violations.append(
                        Violation(
                            rule,
                            "src/modport/model_policy.py",
                            lineno,
                            f"model_policy.py must stay decoupled from workflow version (imported '{mod}')",
                        )
                    )
            for lineno, line in enumerate(source.splitlines(), 1):
                if "NEWEST_WORKFLOW_VERSION" in line or "WORKFLOW_VERSION" in line:
                    violations.append(
                        Violation(
                            rule,
                            "src/modport/model_policy.py",
                            lineno,
                            "model_policy.py must not reference WORKFLOW_VERSION or NEWEST_WORKFLOW_VERSION",
                        )
                    )

    if models_json.is_file():
        try:
            data = json.loads(models_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            violations.append(Violation(rule, "src/modport/rules/models.json", None, f"invalid JSON: {exc}"))
        else:
            if not isinstance(data, dict):
                violations.append(Violation(rule, "src/modport/rules/models.json", None, "models.json must be an object"))
            else:
                for forbidden_key in ("workflow_version", "NEWEST_WORKFLOW_VERSION", "WORKFLOW_VERSION"):
                    if forbidden_key in data:
                        violations.append(
                            Violation(
                                rule,
                                "src/modport/rules/models.json",
                                None,
                                f"models.json must be decoupled from workflow version (found key '{forbidden_key}')",
                            )
                        )

    # 5d-bis. pyproject.toml dispatcher-sdk pin matches src/modport/sdk_compat.py SDK_VERSION
    pyproject = root / "pyproject.toml"
    sdk_compat = root / "src" / "modport" / "sdk_compat.py"
    if pyproject.is_file() and sdk_compat.is_file():
        py_text = pyproject.read_text(encoding="utf-8", errors="replace")
        sdk_match = re.search(r"dispatcher-sdk==([0-9A-Za-z._-]+)", py_text)
        parsed = _parse_python(sdk_compat, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
        elif sdk_match is not None:
            _, tree = parsed
            compat_version: str | None = None
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "SDK_VERSION":
                            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                                compat_version = node.value.value
            if compat_version is not None and compat_version != sdk_match.group(1):
                violations.append(
                    Violation(
                        rule,
                        "src/modport/sdk_compat.py",
                        None,
                        f"SDK_VERSION ({compat_version!r}) disagrees with pyproject.toml dispatcher-sdk=={sdk_match.group(1)}",
                    )
                )
    # 5d-ter. Documented dispatcher-sdk pins must equal pyproject's pin
    if pyproject.is_file():
        pin_match = re.search(r"dispatcher-sdk==([0-9A-Za-z._-]+)", pyproject.read_text(encoding="utf-8", errors="replace"))
        if pin_match is not None:
            pinned = pin_match.group(1)
            pin_docs: list[Path] = [root / "THIRD_PARTY_NOTICES.md", root / "README.md", root / "README.en.md"]
            if (root / "docs").is_dir():
                pin_docs.extend(sorted((root / "docs").glob("*.md")))
            for doc in pin_docs:
                if not doc.is_file():
                    continue
                for lineno, line in enumerate(doc.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    for found in SDK_PIN_PATTERN.finditer(line):
                        if found.group(1) != pinned:
                            violations.append(
                                Violation(
                                    rule,
                                    _rel(doc, root),
                                    lineno,
                                    f"documented dispatcher-sdk=={found.group(1)} differs from pyproject pin =={pinned}",
                                )
                            )

    # 5e. Import-time check
    if check_runtime and wv_path.is_file() and wf_path.is_file():
        src_dir = str((root / "src").resolve())
        inserted = src_dir not in sys.path
        if inserted:
            sys.path.insert(0, src_dir)
        try:
            from modport import workflow, workflow_version

            if not (
                workflow.WORKFLOW_VERSION
                == workflow_version.NEWEST_WORKFLOW_VERSION
                == workflow_version.newest_workflow_version()
                == 1
            ):
                violations.append(
                    Violation(
                        rule,
                        "src/modport/workflow.py",
                        None,
                        "runtime WORKFLOW_VERSION != NEWEST_WORKFLOW_VERSION != 1",
                    )
                )
        except Exception as exc:
            violations.append(Violation(rule, "src/modport/workflow.py", None, f"import check failed: {exc}"))
        finally:
            if inserted and src_dir in sys.path:
                sys.path.remove(src_dir)

    return violations


def check_no_mod_specific_hardcoding(root: Path) -> list[Violation]:
    """Rule 6: framework modules under src/modport/ must not hardcode mod names or machine paths."""
    rule = "no_mod_specific_hardcoding"
    violations: list[Violation] = []
    base = root / "src" / "modport"
    if not base.is_dir():
        return violations

    for path in sorted(base.rglob("*.py")):
        rel_path = _rel(path, root)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(Violation(rule, rel_path, None, f"unable to read file: {exc}"))
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            match = MOD_HARDCODING_PATTERN.search(line)
            if match:
                violations.append(
                    Violation(
                        rule,
                        rel_path,
                        lineno,
                        f"mod-specific or machine-specific hardcoding '{match.group(0)}'",
                    )
                )

    return violations


def _dataclass_is_frozen(decorator: ast.expr) -> bool:
    if isinstance(decorator, ast.Call):
        for kw in decorator.keywords:
            if kw.arg == "frozen" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                return True
    return False


def _is_dataclass_decorator(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    rendered = ast.unparse(target)
    return rendered == "dataclass" or rendered.endswith(".dataclass")


def check_value_model_purity(root: Path) -> list[Violation]:
    """Rule 7: src/modport/models.py must stay pure (no side-effect imports/IO) and frozen dataclasses."""
    rule = "value_model_purity"
    violations: list[Violation] = []
    models_path = root / "src" / "modport" / "models.py"
    if not models_path.is_file():
        return violations

    parsed = _parse_python(models_path, root, rule)
    if isinstance(parsed, list):
        return parsed
    _, tree = parsed

    for mod, lineno in _iter_imported_modules(tree):
        top = mod.split(".")[0]
        if mod in MODELS_FORBIDDEN_IMPORTS or top in MODELS_FORBIDDEN_IMPORTS:
            violations.append(
                Violation(rule, "src/modport/models.py", lineno, f"side-effect import '{mod}' in value model module")
            )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                violations.append(
                    Violation(rule, "src/modport/models.py", node.lineno, "filesystem open() call in value model module")
                )
            elif isinstance(node.func, ast.Attribute) and node.func.attr in MODELS_FORBIDDEN_ATTR_CALLS:
                violations.append(
                    Violation(
                        rule,
                        "src/modport/models.py",
                        node.lineno,
                        f"filesystem/side-effect method '.{node.func.attr}()' in value model module",
                    )
                )
        elif isinstance(node, ast.ClassDef):
            dc_decorators = [d for d in node.decorator_list if _is_dataclass_decorator(d)]
            if dc_decorators and not any(_dataclass_is_frozen(d) for d in dc_decorators):
                violations.append(
                    Violation(
                        rule,
                        "src/modport/models.py",
                        node.lineno,
                        f"dataclass '{node.name}' in models.py must set frozen=True",
                    )
                )

    return violations


def check_coding_style_and_test_conventions(root: Path) -> list[Violation]:
    """Rule 8: no tab indentation, snake_case module names, unittest.TestCase with test_* methods."""
    rule = "coding_style_and_test_conventions"
    violations: list[Violation] = []

    py_files: list[Path] = []
    src_dir = root / "src" / "modport"
    tests_dir = root / "tests"
    if src_dir.is_dir():
        py_files.extend(sorted(src_dir.rglob("*.py")))
    if tests_dir.is_dir():
        py_files.extend(sorted(tests_dir.glob("*.py")))

    for path in py_files:
        rel_path = _rel(path, root)
        if not SNAKE_CASE_MODULE.fullmatch(path.stem):
            violations.append(
                Violation(rule, rel_path, None, f"module filename '{path.name}' must be snake_case")
            )
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(Violation(rule, rel_path, None, f"unable to read file: {exc}"))
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if line.startswith("\t") or re.match(r"^ +\t", line):
                violations.append(
                    Violation(rule, rel_path, lineno, "tab indentation found; use 4-space indentation")
                )

    if tests_dir.is_dir():
        for path in sorted(tests_dir.glob("test_*.py")):
            rel_path = _rel(path, root)
            parsed = _parse_python(path, root, rule)
            if isinstance(parsed, list):
                violations.extend(parsed)
                continue
            _, tree = parsed
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                    violations.append(
                        Violation(
                            rule,
                            rel_path,
                            node.lineno,
                            f"top-level test function '{node.name}' must live inside a unittest.TestCase class",
                        )
                    )
            test_classes = []
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    methods = [
                        m.name
                        for m in node.body
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test_")
                    ]
                    if methods:
                        test_classes.append(node)
                        bases = [ast.unparse(b) for b in node.bases]
                        if not any(
                            "TestCase" in b or "Test" in b or "Base" in b
                            for b in bases
                        ):
                            violations.append(
                                Violation(
                                    rule,
                                    rel_path,
                                    node.lineno,
                                    f"test class '{node.name}' must inherit from unittest.TestCase",
                                )
                            )
            if not test_classes:
                violations.append(
                    Violation(
                        rule,
                        rel_path,
                        None,
                        "test file defines no unittest.TestCase class with test_* methods",
                    )
                )

    return violations


def _resolve_packaged_rule_or_skill(root: Path, ref: str) -> Path | None:
    """Resolve a referenced runtime rule or vendor skill path against packaged assets."""
    pkg = root / "src" / "modport"
    if ref.startswith("artifacts/rules/debug-skills/"):
        rel = ref[len("artifacts/rules/debug-skills/"):]
        candidate = pkg / "vendor_skills" / rel
        return candidate if candidate.exists() else None
    if ref.startswith("artifacts/rules/"):
        rel = ref[len("artifacts/rules/"):]
        for candidate in (pkg / "rules" / rel, root / "docs" / rel):
            if candidate.exists():
                return candidate
        return None
    if ref == "rules/debug-skills" or ref.startswith("rules/debug-skills/"):
        rel = ref[len("rules/debug-skills"):].lstrip("/")
        candidate = (pkg / "vendor_skills" / rel) if rel else (pkg / "vendor_skills")
        return candidate if candidate.exists() else None
    if ref.startswith("rules/"):
        rel = ref[len("rules/"):]
        for candidate in (pkg / "rules" / rel, root / "docs" / rel):
            if candidate.exists():
                return candidate
        return None
    if ref.startswith("vendor_skills/"):
        candidate = pkg / ref
        return candidate if candidate.exists() else None
    return None


def _extract_path_join_rule_refs(tree: ast.AST) -> Iterable[tuple[str, int]]:
    """Extract Path(...) / 'rules' / '<file>' and Path(...) / 'vendor_skills' / '<file>' AST joins."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Div):
            continue
        parts: list[str] = []
        cur: ast.expr = node
        while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
            if isinstance(cur.right, ast.Constant) and isinstance(cur.right.value, str):
                parts.append(cur.right.value)
            else:
                break
            cur = cur.left
        parts.reverse()
        if len(parts) >= 2 and parts[0] in {"rules", "vendor_skills"}:
            yield "/".join(parts), node.lineno


def check_runtime_rule_and_skill_integrity(root: Path) -> list[Violation]:
    """Rule 9: runtime rule/skill path reference integrity & no stale unaliased request_rework prose."""
    rule = "runtime_rule_and_skill_integrity"
    violations: list[Violation] = []
    pkg = root / "src" / "modport"
    if not pkg.is_dir():
        return violations

    # 9a. Every referenced rules/... or vendor_skills/... or artifacts/rules/debug-skills/... resolves
    for path in sorted(pkg.glob("*.py")):
        rel_path = _rel(path, root)
        try:
            raw_source = path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(Violation(rule, rel_path, None, f"unable to read file: {exc}"))
            continue
        if not any(tok in raw_source for tok in ("rules", "vendor_skills", "debug-skills")):
            continue
        try:
            tree = ast.parse(raw_source, filename=str(path))
        except SyntaxError as exc:
            violations.append(Violation(rule, rel_path, exc.lineno, f"syntax error: {exc.msg}"))
            continue
        seen: set[tuple[str, int]] = set()
        for value, lineno in _string_literals(tree):
            for match in RULE_OR_SKILL_REF_PATTERN.finditer(value):
                ref = match.group(1).rstrip(".,;:")
                if (ref, lineno) in seen:
                    continue
                seen.add((ref, lineno))
                if _resolve_packaged_rule_or_skill(root, ref) is None:
                    violations.append(
                        Violation(
                            rule,
                            rel_path,
                            lineno,
                            f"referenced runtime rule/skill path '{ref}' does not resolve to a packaged file",
                        )
                    )
        for ref, lineno in _extract_path_join_rule_refs(tree):
            if (ref, lineno) in seen:
                continue
            seen.add((ref, lineno))
            if _resolve_packaged_rule_or_skill(root, ref) is None:
                violations.append(
                    Violation(
                        rule,
                        rel_path,
                        lineno,
                        f"Path-joined runtime rule/skill path '{ref}' does not resolve to a packaged file",
                    )
                )

    # 9b. operations.py rule bundle tuple entries resolve to packaged files
    ops_path = pkg / "operations.py"
    if ops_path.is_file():
        parsed = _parse_python(ops_path, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
        else:
            _, tree = parsed
            for node in ast.walk(tree):
                if isinstance(node, ast.Tuple) and len(node.elts) == 2:
                    if (
                        isinstance(node.elts[0], ast.Constant)
                        and isinstance(node.elts[1], ast.Constant)
                        and isinstance(node.elts[0].value, str)
                        and isinstance(node.elts[1].value, str)
                        and node.elts[1].value.endswith(".md")
                        and node.elts[0].value in {"agent_rules", "evidence_protocol", "workflow_rules"}
                    ):
                        ref = f"rules/{node.elts[1].value}"
                        if _resolve_packaged_rule_or_skill(root, ref) is None:
                            violations.append(
                                Violation(
                                    rule,
                                    "src/modport/operations.py",
                                    node.lineno,
                                    f"bundled rule file '{ref}' is missing from src/modport/rules/ and docs/",
                                )
                            )

    # 9c. Stale request_rework wording contradicting submit_decision(action="rework") in rules/*.md
    #     and active prompt files (compatibility alias mentions remain allowed)
    #     plus runtime rule size caps and dead-file checks.
    rules_dir = pkg / "rules"
    if rules_dir.is_dir():
        total_rule_md_bytes = 0
        for md_path in sorted(rules_dir.glob("*.md")):
            rel_path = _rel(md_path, root)
            if md_path.name == "WORKFLOW.md":
                violations.append(
                    Violation(
                        rule,
                        rel_path,
                        None,
                        "dead runtime rule file src/modport/rules/WORKFLOW.md must not be packaged",
                    )
                )
            raw_bytes = md_path.read_bytes()
            total_rule_md_bytes += len(raw_bytes)
            if len(raw_bytes) > 8 * 1024:
                violations.append(
                    Violation(
                        rule,
                        rel_path,
                        None,
                        f"runtime rule file exceeds 8 KiB budget ({len(raw_bytes)} bytes)",
                    )
                )
            for lineno, line in enumerate(raw_bytes.decode("utf-8", errors="replace").splitlines(), 1):
                if "request_rework" in line and not STALE_REQUEST_REWORK_ALLOW.search(line):
                    violations.append(
                        Violation(
                            rule,
                            rel_path,
                            lineno,
                            "stale unaliased 'request_rework' reference; use submit_decision(action=\"rework\")",
                        )
                    )
        if total_rule_md_bytes > 16 * 1024:
            violations.append(
                Violation(
                    rule,
                    "src/modport/rules",
                    None,
                    f"total runtime rule markdown exceeds 16 KiB budget ({total_rule_md_bytes} bytes)",
                )
            )

    for prompt_rel in ("src/modport/prompts.py", "src/modport/watchdog_supervisor.py"):
        prompt_path = root / prompt_rel
        if not prompt_path.is_file():
            continue
        for lineno, line in enumerate(prompt_path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if "request_rework" in line and not STALE_REQUEST_REWORK_ALLOW.search(line):
                violations.append(
                    Violation(
                        rule,
                        prompt_rel,
                        lineno,
                        "unaliased 'request_rework' prompt wording; use submit_decision(action=\"rework\")",
                    )
                )

    return violations


def _is_platform_guard_expr(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name):
            if (sub.value.id, sub.attr) in {("os", "name"), ("sys", "platform"), ("platform", "system")}:
                return True
    return False


def _try_catches_import_error(node: ast.Try) -> bool:
    caught = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
    for handler in node.handlers:
        if handler.type is None:
            return True
        if isinstance(handler.type, ast.Name) and handler.type.id in caught:
            return True
        if isinstance(handler.type, ast.Tuple) and any(
            isinstance(elt, ast.Name) and elt.id in caught for elt in handler.type.elts
        ):
            return True
    return False


def check_cross_platform_posix_import_safety(root: Path) -> list[Violation]:
    """Ensure POSIX-only stdlib modules are never imported without an ImportError or OS guard."""
    rule = "cross_platform_posix_import_safety"
    src_pkg = root / "src" / "modport"
    if not src_pkg.is_dir():
        return []
    violations: list[Violation] = []
    for py_path in sorted(src_pkg.rglob("*.py")):
        parsed = _parse_python(py_path, root, rule)
        if isinstance(parsed, list):
            violations.extend(parsed)
            continue
        _source_text, tree = parsed
        rel_path = _rel(py_path, root)

        parent_map: dict[int, tuple[ast.AST, str]] = {}
        for parent in ast.walk(tree):
            for field_name, value in ast.iter_fields(parent):
                if isinstance(value, list):
                    for item in value:
                        if isinstance(item, ast.AST):
                            parent_map[id(item)] = (parent, field_name)
                elif isinstance(value, ast.AST):
                    parent_map[id(value)] = (parent, field_name)

        def _is_guarded(import_node: ast.AST) -> bool:
            cur = import_node
            while id(cur) in parent_map:
                anc, field_name = parent_map[id(cur)]
                if isinstance(anc, ast.Try) and field_name == "body" and _try_catches_import_error(anc):
                    return True
                if isinstance(anc, ast.If) and field_name in {"body", "orelse"} and _is_platform_guard_expr(anc.test):
                    return True
                cur = anc
            return False

        for node in ast.walk(tree):
            imported: list[str] = []
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported = [node.module]
            for mod_name in imported:
                top = mod_name.split(".")[0]
                if (mod_name in POSIX_ONLY_STDLIB_MODULES or top in POSIX_ONLY_STDLIB_MODULES) and not _is_guarded(node):
                    violations.append(
                        Violation(
                            rule,
                            rel_path,
                            node.lineno,
                            f"unguarded POSIX-only stdlib import '{mod_name}' breaks Windows startup; "
                            "wrap in try/except ImportError or an os.name/sys.platform guard",
                        )
                    )
    return violations


ALL_CHECKS = (
    ("no_unsolicited_hash_verification", check_no_unsolicited_hash_verification),
    ("public_docs_audience_boundary", check_public_docs_audience_boundary),
    ("no_legacy_deployments_references", check_no_legacy_deployments_references),
    ("no_direct_sqlite_writes_to_sdk_dbs", check_no_direct_sqlite_writes_to_sdk_dbs),
    ("single_workflow_version_source_of_truth", check_single_workflow_version_source_of_truth),
    ("no_mod_specific_hardcoding", check_no_mod_specific_hardcoding),
    ("value_model_purity", check_value_model_purity),
    ("coding_style_and_test_conventions", check_coding_style_and_test_conventions),
    ("runtime_rule_and_skill_integrity", check_runtime_rule_and_skill_integrity),
    ("cross_platform_posix_import_safety", check_cross_platform_posix_import_safety),
)


def run_all_checks(
    root: Path = REPO_ROOT,
    *,
    skip_rules: Sequence[str] = (),
    check_runtime: bool = True,
) -> list[Violation]:
    """Run all repository invariant checks against `root`."""
    skipped = set(skip_rules)
    violations: list[Violation] = []
    for name, fn in ALL_CHECKS:
        if name in skipped:
            continue
        if name in {"no_unsolicited_hash_verification", "single_workflow_version_source_of_truth"}:
            violations.extend(fn(root, check_runtime=check_runtime))
        else:
            violations.extend(fn(root))
    return violations


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root to lint")
    parser.add_argument(
        "--skip-rule",
        action="append",
        default=[],
        help="Rule name to skip (repeatable)",
    )
    parser.add_argument(
        "--no-runtime",
        action="store_true",
        help="Skip import-time runtime checks (AST/static checks only)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    violations = run_all_checks(
        args.root.resolve(),
        skip_rules=args.skip_rule,
        check_runtime=not args.no_runtime,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "root": str(args.root.resolve()),
                    "ok": not violations,
                    "checks": [name for name, _ in ALL_CHECKS if name not in set(args.skip_rule)],
                    "violations": [asdict(v) for v in violations],
                },
                indent=2,
            )
        )
    else:
        if violations:
            for item in violations:
                print(item.format(), file=sys.stderr)
            print(f"FAILED: {len(violations)} repository invariant violation(s) found.", file=sys.stderr)
        else:
            active = [name for name, _ in ALL_CHECKS if name not in set(args.skip_rule)]
            print(f"OK: {len(active)} repository invariant check(s) passed with 0 violations.")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
