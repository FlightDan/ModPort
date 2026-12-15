"""Deterministic @Mixin target class, member, and descriptor verifier against target platform JARs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from difflib import get_close_matches
import json
import os
from pathlib import Path
import re
from typing import Any
import zipfile

from tree_sitter import Node, Parser

from .dependency_symbols import class_declarations
from .jvm_ast import JAVA_LANGUAGE, KOTLIN_LANGUAGE
from .manifest_alignment import _parse_class_bytecode
from .models import LockedManifest
from .shared_environment import _provenance_path, _version, shared_environment_layout, storage_root

MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_JAR_CLASS_BYTES = 4 * 1024 * 1024
MAX_MIXIN_MISMATCHES = 300

_ALWAYS_EXCLUDED_DIRS = frozenset({".git", ".gradle", ".modport"})
_EXCLUDED_DIRS = frozenset({
    ".git", ".gradle", ".modport", "build", "run", "runs",
    "out", "target", "logs", "toolchains", "node_modules",
})
_INJECTOR_ANNOTATIONS = frozenset({
    "Inject", "Redirect", "ModifyArg", "ModifyArgs", "ModifyVariable", "ModifyConstant",
    "WrapOperation", "ModifyExpressionValue", "ModifyReturnValue", "WrapWithCondition", "ModifyReceiver",
})
_MC_PACKAGE_PREFIXES = (
    "net/minecraft/",
    "com/mojang/blaze3d/",
    "com/mojang/math/",
    "com/mojang/realmsclient/",
)
_FOREIGN_LOADER_PREFIXES = (
    "net/minecraftforge/",
    "net/fabricmc/",
    "org/quiltmc/",
)
_NEOFORGE_PACKAGE_PREFIXES = (
    "net/neoforged/neoforge/",
    "net/neoforged/fml/",
    "net/neoforged/bus/",
)
_JDK_TRIVIAL_BASES = frozenset({
    "java/lang/Object",
    "java/lang/Record",
    "java/lang/Enum",
})
_JDK_BUILTIN_METHODS: dict[str, dict[str, set[str]]] = {
    "java/lang/Object": {
        "<init>": {"()V"},
        "getClass": {"()Ljava/lang/Class;"},
        "hashCode": {"()I"},
        "equals": {"(Ljava/lang/Object;)Z"},
        "clone": {"()Ljava/lang/Object;"},
        "toString": {"()Ljava/lang/String;"},
        "notify": {"()V"},
        "notifyAll": {"()V"},
        "wait": {"()V", "(J)V", "(JI)V"},
        "finalize": {"()V"},
    },
    "java/lang/Record": {
        "<init>": {"()V"},
        "equals": {"(Ljava/lang/Object;)Z"},
        "hashCode": {"()I"},
        "toString": {"()Ljava/lang/String;"},
    },
    "java/lang/Enum": {
        "name": {"()Ljava/lang/String;"},
        "ordinal": {"()I"},
        "toString": {"()Ljava/lang/String;"},
        "equals": {"(Ljava/lang/Object;)Z"},
        "hashCode": {"()I"},
        "compareTo": {"(Ljava/lang/Enum;)I", "(Ljava/lang/Object;)I"},
        "getDeclaringClass": {"()Ljava/lang/Class;"},
    },
    "java/lang/AutoCloseable": {"close": {"()V"}},
    "java/io/Closeable": {"close": {"()V"}},
    "java/lang/Runnable": {"run": {"()V"}},
    "java/util/concurrent/Executor": {"execute": {"(Ljava/lang/Runnable;)V"}},
}
_AT_INVOKE_RE = re.compile(r"^L([^;]+);([^(:]+)(\([^)]*\).+)$")
_AT_FIELD_RE = re.compile(r"^L([^;]+);([^:]+):(.+)$")
_AT_NEW_FULL_RE = re.compile(r"^\(([^)]*)\)L([^;]+);$")
_AT_NEW_CLASS_RE = re.compile(r"^L([^;]+);(?:<init>(\([^)]*\)V))?$")
_MIXIN_CONFIG_GLOBS = ("*.mixins.json", "mixins.*.json")


@dataclass(frozen=True, slots=True)
class MixinAtRef:
    value: str
    target: str
    line: int
    remap: bool = True


@dataclass(frozen=True, slots=True)
class MixinMemberDecl:
    kind: str  # shadow_field, shadow_method, overwrite, accessor, invoker, injector
    name: str
    line: int
    param_count: int | None
    explicit_targets: tuple[str, ...] = ()
    selectors: tuple[str, ...] = ()
    at_refs: tuple[MixinAtRef, ...] = ()
    prefix: str = "shadow$"
    remap: bool = True


@dataclass(frozen=True, slots=True)
class MixinClassDecl:
    path: str
    line: int
    class_name: str
    package_name: str
    explicit_imports: dict[str, str]
    wildcard_imports: tuple[str, ...]
    targets: tuple[tuple[str, bool], ...]  # (raw_token, is_string_target)
    pseudo: bool
    members: tuple[MixinMemberDecl, ...]


def _is_regular_file(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_file()
    except OSError:
        return False


def _is_regular_dir(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_dir()
    except OSError:
        return False


def _iter_jars_under(directory: Path, pattern: str) -> list[Path]:
    if not _is_regular_dir(directory):
        return []
    resolved_dir = directory.resolve()
    found: list[Path] = []
    for cand in sorted(resolved_dir.rglob(pattern)):
        name_low = cand.name.lower()
        if name_low.endswith(("-sources.jar", "-javadoc.jar", "-resources.jar")):
            continue
        if _is_regular_file(cand) and cand.stat().st_size > 0:
            found.append(cand)
    return found


def resolve_target_platform_jars(
    run_root: Path | str,
    workspace: Path | str | None,
    manifest: LockedManifest | Mapping[str, Any] | None = None,
    request: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Locate target Minecraft and loader bytecode JARs from shared environment caches."""
    root_p = Path(run_root)
    ws_p = Path(workspace) if workspace is not None else None
    diagnostics: list[str] = []
    req_map = dict(request or {})
    mc_ver = ""
    target_loader = str(req_map.get("target_loader") or "").strip().lower()
    loader_ver = str(req_map.get("target_loader_version") or "").strip()

    if isinstance(manifest, LockedManifest):
        mc_ver = str(manifest.minecraft_version or req_map.get("target_minecraft") or "").strip()
        target_loader = manifest.effective_target_loader
        loader_ver = str(manifest.effective_loader_version or "").strip()
        if not req_map:
            req_map = manifest.request.to_dict()
    elif isinstance(manifest, Mapping):
        mc_ver = str(manifest.get("minecraft_version") or req_map.get("target_minecraft") or "").strip()
        target_loader = str(manifest.get("target_loader") or target_loader or "neoforge").strip().lower()
        loader_ver = str(manifest.get("loader_version") or manifest.get("neoforge_version") or loader_ver).strip()
        if isinstance(manifest.get("request"), Mapping):
            req_map = {**dict(manifest["request"]), **req_map}

    layout = None
    try:
        layout = shared_environment_layout(
            root_p,
            payload={"request": req_map} if req_map else None,
            worktree=ws_p,
        )
    except Exception as exc:
        diagnostics.append(f"shared_layout_unavailable: {type(exc).__name__}")

    mc_jars: list[Path] = []
    loader_jars: list[Path] = []
    proj_build_root = layout.project_build_root if layout is not None else None
    mc_artifacts_root = layout.minecraft_artifacts_root if layout is not None else None
    gradle_user_home = layout.gradle_user_home if layout is not None else None

    if (mc_artifacts_root is None or gradle_user_home is None) and mc_ver and loader_ver:
        try:
            sroot = storage_root()
            stack_prefix = "neoforge-" if target_loader == "neoforge" else f"{_version(target_loader)}-"
            stack = Path(_version(mc_ver)) / (stack_prefix + _version(loader_ver))
            if mc_artifacts_root is None:
                mc_artifacts_root = sroot / "cache" / "minecraft" / stack / "moddev-artifacts"
            if gradle_user_home is None:
                gver = str((manifest.gradle_version if isinstance(manifest, LockedManifest) else (manifest or {}).get("gradle_version")) or "").strip()
                if gver:
                    gradle_user_home = sroot / "cache" / "gradle" / _version(gver)
            if proj_build_root is None and isinstance(req_map.get("source_repository"), str) and req_map["source_repository"]:
                proj = _provenance_path(sroot / "cache" / "projects", req_map["source_repository"])
                sub = req_map.get("source_subdirectory", req_map.get("project_subdirectory"))
                if isinstance(sub, str) and sub:
                    proj = _provenance_path(proj / "subdirectory", sub)
                proj_build_root = proj / stack / "build"
        except Exception:
            pass

    if proj_build_root is not None:
        mc_jars.extend(_iter_jars_under(proj_build_root / "minecraft-artifacts", "minecraft-patched-*.jar"))
    if mc_artifacts_root is not None:
        mc_jars.extend(_iter_jars_under(mc_artifacts_root, "minecraft-patched-*.jar"))
    # Prefer merged or plain patched JARs over client/server splits.
    mc_jars.sort(key=lambda p: (0 if p.name.endswith("-merged.jar") else 1, len(p.name), str(p)))

    if not mc_jars and gradle_user_home is not None and mc_ver:
        nfrt_dir = gradle_user_home / "caches" / "neoformruntime" / "artifacts"
        for suffix in ("client", "server"):
            cand = nfrt_dir / f"minecraft_{mc_ver}_{suffix}.jar"
            if _is_regular_file(cand) and cand.stat().st_size > 0:
                mc_jars.append(cand)

    if gradle_user_home is not None:
        mods_cache = gradle_user_home / "caches" / "modules-2" / "files-2.1"
        if target_loader == "neoforge" and loader_ver:
            nf_dir = mods_cache / "net.neoforged" / "neoforge" / loader_ver
            loader_jars.extend(_iter_jars_under(nf_dir, f"neoforge-{loader_ver}-universal.jar"))
            if not loader_jars:
                loader_jars.extend(_iter_jars_under(nf_dir, "neoforge-*.jar"))
            for group, art in (("net.neoforged.fancymodloader", "loader"), ("net.neoforged", "bus")):
                loader_jars.extend(_iter_jars_under(mods_cache / group / art, "*.jar"))
        elif target_loader == "forge" and loader_ver:
            coord = loader_ver if loader_ver.startswith(f"{mc_ver}-") else f"{mc_ver}-{loader_ver}"
            loader_jars.extend(_iter_jars_under(mods_cache / "net.minecraftforge" / "forge" / coord, "forge-*-universal.jar"))
        elif target_loader == "fabric" and loader_ver:
            loader_jars.extend(_iter_jars_under(mods_cache / "net.fabricmc" / "fabric-loader" / loader_ver, "*.jar"))

    seen: set[Path] = set()
    ordered: list[Path] = []
    for p in (*mc_jars, *loader_jars):
        if p not in seen:
            seen.add(p)
            ordered.append(p)
    return {
        "mc_jars": mc_jars,
        "loader_jars": loader_jars,
        "all_jars": ordered,
        "diagnostics": diagnostics,
    }


def _decode_class_entry(raw: bytes) -> dict[str, Any] | None:
    if len(raw) > MAX_JAR_CLASS_BYTES:
        return None
    try:
        return class_declarations(raw)
    except ValueError:
        parsed = _parse_class_bytecode(raw)
        if parsed is None:
            return None
        return {
            "name": parsed["this_class"],
            "superclass": parsed["super_class"] or None,
            "interfaces": [i for i in parsed["interfaces"] if i],
            "fields": [{"name": n, "descriptor": d} for n, d in parsed["fields"]],
            "methods": [{"name": n, "descriptor": d} for n, d in parsed["methods"]],
        }


class LazyJarClassIndex:
    """Lazy, bounded class declaration reader across one or more target JARs."""

    def __init__(self, jar_paths: Sequence[Path | str]) -> None:
        self._jar_paths = [Path(p) for p in jar_paths]
        self._archives: list[zipfile.ZipFile] = []
        self.entry_by_internal: dict[str, tuple[zipfile.ZipFile, str]] = {}
        self.internals_by_simple: dict[str, list[str]] = {}
        self.indexed_roots: set[str] = set()
        self.indexed_jar_names: list[str] = []
        self._class_cache: dict[str, dict[str, Any] | None] = {}

    def __enter__(self) -> LazyJarClassIndex:
        for jar in self._jar_paths:
            if not _is_regular_file(jar):
                continue
            try:
                zf = zipfile.ZipFile(jar, "r")
            except (OSError, zipfile.BadZipFile):
                continue
            self._archives.append(zf)
            self.indexed_jar_names.append(jar.name)
            for info in zf.infolist():
                fname = info.filename
                if not fname.endswith(".class") or fname.startswith("META-INF/") or fname == "module-info.class":
                    continue
                internal = fname[:-6]
                if internal not in self.entry_by_internal:
                    self.entry_by_internal[internal] = (zf, fname)
                    simple = internal.rsplit("/", 1)[-1]
                    self.internals_by_simple.setdefault(simple, []).append(internal)
                    if "$" in simple:
                        tail = simple.rsplit("$", 1)[-1]
                        if tail and not tail.isdigit():
                            self.internals_by_simple.setdefault(tail, []).append(internal)
                for prefix in (*_MC_PACKAGE_PREFIXES, *_NEOFORGE_PACKAGE_PREFIXES, *_FOREIGN_LOADER_PREFIXES):
                    if internal.startswith(prefix):
                        self.indexed_roots.add(prefix)
        for key in self.internals_by_simple:
            self.internals_by_simple[key] = sorted(set(self.internals_by_simple[key]))
        return self

    def __exit__(self, *_args: Any) -> None:
        for zf in self._archives:
            try:
                zf.close()
            except Exception:
                pass
        self._archives.clear()

    def has_class(self, internal_name: str) -> bool:
        return internal_name in self.entry_by_internal

    def covers_platform_class(self, internal_name: str, *, target_loader: str = "neoforge") -> bool:
        if any(internal_name.startswith(prefix) for prefix in self.indexed_roots):
            return True
        if target_loader == "neoforge" and self.entry_by_internal and internal_name.startswith(_FOREIGN_LOADER_PREFIXES):
            return True
        return False

    def get_class(self, internal_name: str) -> dict[str, Any] | None:
        if internal_name in self._class_cache:
            return self._class_cache[internal_name]
        loc = self.entry_by_internal.get(internal_name)
        if loc is None:
            self._class_cache[internal_name] = None
            return None
        zf, entry_name = loc
        try:
            raw = zf.read(entry_name)
        except (OSError, KeyError, zipfile.BadZipFile):
            self._class_cache[internal_name] = None
            return None
        if len(raw) > MAX_JAR_CLASS_BYTES:
            self._class_cache[internal_name] = None
            return None
        parsed = _decode_class_entry(raw)
        self._class_cache[internal_name] = parsed
        return parsed

    def collect_declared_members(
        self,
        internal_name: str,
    ) -> tuple[dict[str, set[str]], dict[str, set[str]], bool]:
        methods_by_name: dict[str, set[str]] = {}
        fields_by_name: dict[str, set[str]] = {}
        if internal_name in _JDK_BUILTIN_METHODS:
            for mname, descs in _JDK_BUILTIN_METHODS[internal_name].items():
                methods_by_name.setdefault(mname, set()).update(descs)
            return methods_by_name, fields_by_name, True
        cls = self.get_class(internal_name)
        if cls is None:
            return methods_by_name, fields_by_name, False
        for fld in cls.get("fields") or ():
            fields_by_name.setdefault(str(fld["name"]), set()).add(str(fld["descriptor"]))
        for mth in cls.get("methods") or ():
            methods_by_name.setdefault(str(mth["name"]), set()).add(str(mth["descriptor"]))
        return methods_by_name, fields_by_name, True

    def find_inherited_declaring_owners(
        self,
        internal_name: str,
        member_name: str,
        *,
        is_field: bool,
        max_depth: int = 24,
    ) -> list[str]:
        owners: list[str] = []
        visited: set[str] = {internal_name}
        root_cls = self.get_class(internal_name)
        if root_cls is None:
            return owners
        queue: list[tuple[str, int]] = []
        sup0 = root_cls.get("superclass")
        if isinstance(sup0, str) and sup0:
            queue.append((sup0, 1))
        for iface0 in root_cls.get("interfaces") or ():
            if isinstance(iface0, str) and iface0:
                queue.append((iface0, 1))
        while queue:
            cur, depth = queue.pop(0)
            if cur in visited or depth > max_depth:
                continue
            visited.add(cur)
            if cur in _JDK_BUILTIN_METHODS:
                if not is_field and member_name not in {"<init>", "<clinit>"} and member_name in _JDK_BUILTIN_METHODS[cur]:
                    owners.append(cur)
                continue
            cls = self.get_class(cur)
            if cls is None:
                continue
            if is_field:
                if any(str(f["name"]) == member_name for f in cls.get("fields") or ()):
                    owners.append(cur)
            else:
                if member_name not in {"<init>", "<clinit>"} and any(str(m["name"]) == member_name for m in cls.get("methods") or ()):
                    owners.append(cur)
            sup = cls.get("superclass")
            if isinstance(sup, str) and sup and sup not in visited:
                queue.append((sup, depth + 1))
            for iface in cls.get("interfaces") or ():
                if isinstance(iface, str) and iface and iface not in visited:
                    queue.append((iface, depth + 1))
        return owners

    def collect_hierarchy_members(
        self,
        internal_name: str,
        *,
        max_depth: int = 24,
    ) -> tuple[dict[str, set[str]], dict[str, set[str]], bool]:
        methods_by_name: dict[str, set[str]] = {}
        fields_by_name: dict[str, set[str]] = {}
        visited: set[str] = set()
        queue: list[tuple[str, int]] = [(internal_name, 0)]
        complete = True

        while queue:
            cur, depth = queue.pop(0)
            if cur in visited:
                continue
            visited.add(cur)
            if depth > max_depth:
                complete = False
                continue
            if cur in _JDK_BUILTIN_METHODS:
                for mname, descs in _JDK_BUILTIN_METHODS[cur].items():
                    if depth > 0 and mname in {"<init>", "<clinit>"}:
                        continue
                    methods_by_name.setdefault(mname, set()).update(descs)
                continue
            cls = self.get_class(cur)
            if cls is None:
                if cur.startswith(("java/", "javax/", "jdk/")):
                    # Missing JDK concrete superclasses can define inherited members, while JDK marker interfaces rarely hide concrete targets.
                    if depth > 0:
                        pass
                complete = False
                continue
            for fld in cls.get("fields") or ():
                fields_by_name.setdefault(str(fld["name"]), set()).add(str(fld["descriptor"]))
            for mth in cls.get("methods") or ():
                mname = str(mth["name"])
                if depth > 0 and mname in {"<init>", "<clinit>"}:
                    continue
                methods_by_name.setdefault(mname, set()).add(str(mth["descriptor"]))
            sup = cls.get("superclass")
            if isinstance(sup, str) and sup and sup not in visited:
                if sup not in _JDK_TRIVIAL_BASES and not self.has_class(sup) and sup not in _JDK_BUILTIN_METHODS:
                    complete = False
                else:
                    queue.append((sup, depth + 1))
            for iface in cls.get("interfaces") or ():
                if not isinstance(iface, str) or not iface or iface in visited:
                    continue
                if self.has_class(iface) or iface in _JDK_BUILTIN_METHODS:
                    queue.append((iface, depth + 1))
                elif not iface.startswith(("java/", "javax/", "jdk/")):
                    complete = False

        return methods_by_name, fields_by_name, complete


def _jvm_descriptor_param_count(descriptor: str) -> int | None:
    if not descriptor.startswith("(") or ")" not in descriptor:
        return None
    params = descriptor[1:descriptor.index(")")]
    idx = 0
    count = 0
    n = len(params)
    while idx < n:
        ch = params[idx]
        while ch == "[":
            idx += 1
            if idx >= n:
                return None
            ch = params[idx]
        if ch in ("B", "C", "D", "F", "I", "J", "S", "Z"):
            idx += 1
        elif ch == "L":
            semi = params.find(";", idx + 1)
            if semi == -1:
                return None
            idx = semi + 1
        else:
            return None
        count += 1
    return count


def _slice(raw: bytes, node: Node) -> str:
    return raw[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _unquote_string_node(raw: bytes, node: Node) -> str | None:
    if node.type != "string_literal":
        return None
    text = _slice(raw, node).strip()
    if text.startswith('"""') or len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return None
    inner = text[1:-1]
    return inner.replace(r"\"", '"').replace(r"\\", "\\")


def _collect_string_values(raw: bytes, node: Node | None) -> list[str]:
    if node is None:
        return []
    if node.type == "string_literal":
        val = _unquote_string_node(raw, node)
        return [val] if val is not None else []
    if node.type in {"element_value_array_initializer", "collection_literal"}:
        out: list[str] = []
        for c in node.named_children:
            out.extend(_collect_string_values(raw, c))
        return out
    return []


def _collect_class_tokens(raw: bytes, node: Node | None, *, is_kotlin: bool) -> list[str]:
    if node is None:
        return []
    if node.type in {"element_value_array_initializer", "collection_literal"}:
        out: list[str] = []
        for c in node.named_children:
            out.extend(_collect_class_tokens(raw, c, is_kotlin=is_kotlin))
        return out
    if not is_kotlin and node.type == "class_literal":
        t = _slice(raw, node).strip()
        if t.endswith(".class"):
            return [t[:-6].strip()]
    if is_kotlin and node.type == "navigation_expression":
        t = _slice(raw, node).strip()
        if t.endswith("::class"):
            return [t[:-7].strip()]
    return []


def _short_ann_name(raw_name: str) -> str:
    return raw_name.rsplit(".", 1)[-1].strip()


def _parse_java_annotation(raw: bytes, ann: Node) -> tuple[str, list[tuple[str | None, Node]]]:
    name = ""
    args: list[tuple[str | None, Node]] = []
    for child in ann.named_children:
        if child.type in {"identifier", "scoped_identifier"} and not name:
            name = _short_ann_name(_slice(raw, child))
        elif child.type == "annotation_argument_list":
            for arg in child.named_children:
                if arg.type == "element_value_pair":
                    key_n = arg.child_by_field_name("key") or (arg.named_children[0] if arg.named_children else None)
                    val_n = arg.child_by_field_name("value") or (arg.named_children[-1] if len(arg.named_children) >= 2 else None)
                    if key_n is not None and val_n is not None:
                        args.append((_slice(raw, key_n).strip(), val_n))
                else:
                    args.append((None, arg))
    return name, args


def _parse_kotlin_annotation(raw: bytes, node: Node) -> tuple[str, list[tuple[str | None, Node]]]:
    target = node
    if node.type == "annotation":
        ctor = next((c for c in node.named_children if c.type == "constructor_invocation"), None)
        if ctor is not None:
            target = ctor
        else:
            ut = next((c for c in node.named_children if c.type == "user_type"), None)
            return (_short_ann_name(_slice(raw, ut)) if ut is not None else ""), []
    name = ""
    args: list[tuple[str | None, Node]] = []
    for child in target.named_children:
        if child.type in {"user_type", "identifier"} and not name:
            name = _short_ann_name(_slice(raw, child))
        elif child.type == "value_arguments":
            for varg in child.named_children:
                if varg.type != "value_argument":
                    continue
                ident = next((c for c in varg.children if c.type == "identifier"), None)
                has_eq = any(_slice(raw, c) == "=" for c in varg.children)
                val_n = varg.named_children[-1] if varg.named_children else None
                if val_n is None:
                    continue
                if has_eq and ident is not None:
                    args.append((_slice(raw, ident).strip(), val_n))
                else:
                    args.append((None, val_n))
    return name, args


def _extract_at_refs(raw: bytes, node: Node, *, is_kotlin: bool) -> list[MixinAtRef]:
    refs: list[MixinAtRef] = []
    stack: list[Node] = [node]
    ann_types = {"annotation", "marker_annotation"} if not is_kotlin else {"annotation", "call_expression"}
    while stack:
        cur = stack.pop()
        if cur is not node and cur.type in ann_types:
            aname, aargs = _parse_kotlin_annotation(raw, cur) if is_kotlin else _parse_java_annotation(raw, cur)
            if aname == "At":
                at_val = ""
                at_tgt = ""
                remap = True
                for key, val_n in aargs:
                    if key in (None, "value") and not at_val:
                        vals = _collect_string_values(raw, val_n)
                        if vals:
                            at_val = vals[0]
                    elif key == "target":
                        vals = _collect_string_values(raw, val_n)
                        if vals:
                            at_tgt = vals[0]
                    elif key == "remap":
                        if _slice(raw, val_n).strip() == "false":
                            remap = False
                if at_val and at_tgt:
                    refs.append(MixinAtRef(value=at_val.strip(), target=at_tgt.strip(), line=cur.start_point[0] + 1, remap=remap))
        stack.extend(reversed(cur.named_children))
    return refs


def _annotations_on_node(raw: bytes, decl_node: Node, *, is_kotlin: bool) -> list[tuple[str, list[tuple[str | None, Node]], Node]]:
    mods = next((c for c in decl_node.children if c.type == "modifiers"), None)
    if mods is None:
        return []
    out: list[tuple[str, list[tuple[str | None, Node]], Node]] = []
    ann_types = {"annotation", "marker_annotation"} if not is_kotlin else {"annotation"}
    for child in mods.named_children:
        if child.type in ann_types:
            aname, aargs = _parse_kotlin_annotation(raw, child) if is_kotlin else _parse_java_annotation(raw, child)
            if aname:
                out.append((aname, aargs, child))
    return out


def _extract_mixin_members(raw: bytes, body: Node | None, *, is_kotlin: bool) -> tuple[MixinMemberDecl, ...]:
    if body is None:
        return ()
    members: list[MixinMemberDecl] = []
    for child in body.named_children:
        if not is_kotlin and child.type == "field_declaration":
            anns = _annotations_on_node(raw, child, is_kotlin=False)
            shadow = next((a for a in anns if a[0] == "Shadow"), None)
            if shadow is None:
                continue
            aliases, prefix, remap = _shadow_options(raw, shadow[1])
            for vdecl in (c for c in child.named_children if c.type == "variable_declarator"):
                name_n = vdecl.child_by_field_name("name")
                if name_n is None:
                    continue
                members.append(MixinMemberDecl(
                    kind="shadow_field",
                    name=_slice(raw, name_n).strip(),
                    line=child.start_point[0] + 1,
                    param_count=None,
                    explicit_targets=aliases,
                    prefix=prefix,
                    remap=remap,
                ))
        elif is_kotlin and child.type == "property_declaration":
            anns = _annotations_on_node(raw, child, is_kotlin=True)
            shadow = next((a for a in anns if a[0] == "Shadow"), None)
            if shadow is None:
                continue
            aliases, prefix, remap = _shadow_options(raw, shadow[1])
            vdecl = next((c for c in child.named_children if c.type == "variable_declaration"), None)
            id_n = next((c for c in vdecl.named_children if c.type == "identifier"), None) if vdecl is not None else None
            if id_n is not None:
                members.append(MixinMemberDecl(
                    kind="shadow_field",
                    name=_slice(raw, id_n).strip(),
                    line=child.start_point[0] + 1,
                    param_count=None,
                    explicit_targets=aliases,
                    prefix=prefix,
                    remap=remap,
                ))
        elif (not is_kotlin and child.type == "method_declaration") or (is_kotlin and child.type == "function_declaration"):
            anns = _annotations_on_node(raw, child, is_kotlin=is_kotlin)
            if not anns:
                continue
            mname_n = child.child_by_field_name("name") if not is_kotlin else next((c for c in child.named_children if c.type == "identifier"), None)
            if mname_n is None:
                continue
            mname = _slice(raw, mname_n).strip()
            params_n = (
                child.child_by_field_name("parameters")
                if not is_kotlin
                else next((c for c in child.named_children if c.type == "function_value_parameters"), None)
            )
            pcount = 0
            if params_n is not None:
                ptypes = {"formal_parameter", "spread_parameter"} if not is_kotlin else {"parameter"}
                pcount = sum(1 for c in params_n.named_children if c.type in ptypes)
            for aname, aargs, ann_node in anns:
                if aname == "Shadow":
                    aliases, prefix, remap = _shadow_options(raw, aargs)
                    members.append(MixinMemberDecl(
                        kind="shadow_method",
                        name=mname,
                        line=ann_node.start_point[0] + 1,
                        param_count=pcount,
                        explicit_targets=aliases,
                        prefix=prefix,
                        remap=remap,
                    ))
                elif aname == "Overwrite":
                    members.append(MixinMemberDecl(
                        kind="overwrite",
                        name=mname,
                        line=ann_node.start_point[0] + 1,
                        param_count=pcount,
                    ))
                elif aname in {"Accessor", "Invoker"}:
                    exp: list[str] = []
                    for key, val_n in aargs:
                        if key in (None, "value"):
                            exp.extend(_collect_string_values(raw, val_n))
                    members.append(MixinMemberDecl(
                        kind=aname.lower(),
                        name=mname,
                        line=ann_node.start_point[0] + 1,
                        param_count=pcount,
                        explicit_targets=tuple(exp),
                    ))
                elif aname in _INJECTOR_ANNOTATIONS:
                    selectors: list[str] = []
                    remap = True
                    for key, val_n in aargs:
                        if key == "method":
                            selectors.extend(_collect_string_values(raw, val_n))
                        elif key == "remap" and _slice(raw, val_n).strip() == "false":
                            remap = False
                    at_refs = _extract_at_refs(raw, ann_node, is_kotlin=is_kotlin)
                    members.append(MixinMemberDecl(
                        kind="injector",
                        name=mname,
                        line=ann_node.start_point[0] + 1,
                        param_count=pcount,
                        selectors=tuple(selectors),
                        at_refs=tuple(at_refs),
                        remap=remap,
                    ))
    return tuple(members)


def _shadow_options(raw: bytes, aargs: Sequence[tuple[str | None, Node]]) -> tuple[tuple[str, ...], str, bool]:
    aliases: list[str] = []
    prefix = "shadow$"
    remap = True
    for key, val_n in aargs:
        if key in ("aliases", "value"):
            aliases.extend(_collect_string_values(raw, val_n))
        elif key == "prefix":
            vals = _collect_string_values(raw, val_n)
            if vals:
                prefix = vals[0]
        elif key == "remap" and _slice(raw, val_n).strip() == "false":
            remap = False
    return tuple(aliases), prefix, remap


def _parse_mixin_source_file(rel_path: str, source_text: str, *, is_kotlin: bool) -> list[MixinClassDecl]:
    raw = source_text.encode("utf-8", errors="replace")
    tree = Parser(KOTLIN_LANGUAGE if is_kotlin else JAVA_LANGUAGE).parse(raw)
    pkg = ""
    explicit_imports: dict[str, str] = {}
    wildcard_imports: list[str] = []
    decls: list[MixinClassDecl] = []

    for node in tree.root_node.children:
        if not is_kotlin and node.type == "package_declaration":
            ident = next((c for c in node.named_children if c.type in {"scoped_identifier", "identifier"}), None)
            if ident is not None:
                pkg = _slice(raw, ident).strip().replace(".", "/")
        elif is_kotlin and node.type == "package_header":
            ident = next((c for c in node.named_children if c.type in {"qualified_identifier", "identifier"}), None)
            if ident is not None:
                pkg = _slice(raw, ident).strip().replace(".", "/")
        elif not is_kotlin and node.type == "import_declaration":
            is_static = any(_slice(raw, c) == "static" for c in node.children)
            if is_static:
                continue
            has_star = any(c.type == "asterisk" for c in node.children)
            ident = next((c for c in node.named_children if c.type in {"scoped_identifier", "identifier"}), None)
            if ident is None:
                continue
            qname = _slice(raw, ident).strip()
            if has_star:
                wildcard_imports.append(qname.replace(".", "/"))
            elif "." in qname:
                simple = qname.rsplit(".", 1)[-1]
                explicit_imports[simple] = qname.replace(".", "/")
        elif is_kotlin and node.type == "import":
            has_star = any(_slice(raw, c) == "*" for c in node.children)
            ident = next((c for c in node.named_children if c.type in {"qualified_identifier", "identifier"}), None)
            if ident is None:
                continue
            qname = _slice(raw, ident).strip()
            alias_n = next((c for c in node.named_children if c.type == "import_alias"), None)
            if has_star:
                wildcard_imports.append(qname.replace(".", "/"))
            elif "." in qname:
                simple = qname.rsplit(".", 1)[-1]
                if alias_n is not None:
                    id_a = next((c for c in alias_n.named_children if c.type == "identifier"), None)
                    if id_a is not None:
                        simple = _slice(raw, id_a).strip()
                explicit_imports[simple] = qname.replace(".", "/")

    type_nodes = {"class_declaration", "interface_declaration", "record_declaration"} if not is_kotlin else {"class_declaration", "object_declaration"}
    stack: list[Node] = [tree.root_node]
    while stack:
        cur = stack.pop()
        if cur.type in type_nodes:
            anns = _annotations_on_node(raw, cur, is_kotlin=is_kotlin)
            mixin_ann = next((a for a in anns if a[0] == "Mixin"), None)
            if mixin_ann is not None:
                pseudo = any(a[0] == "Pseudo" for a in anns)
                targets: list[tuple[str, bool]] = []
                for key, val_n in mixin_ann[1]:
                    if key in (None, "value"):
                        for tok in _collect_class_tokens(raw, val_n, is_kotlin=is_kotlin):
                            targets.append((tok, False))
                    elif key == "targets":
                        for tok in _collect_string_values(raw, val_n):
                            targets.append((tok, True))
                cname_n = (
                    cur.child_by_field_name("name")
                    if not is_kotlin
                    else next((c for c in cur.named_children if c.type in {"identifier", "type_identifier"}), None)
                )
                cname = _slice(raw, cname_n).strip() if cname_n is not None else Path(rel_path).stem
                body_n = (
                    cur.child_by_field_name("body")
                    if not is_kotlin
                    else next((c for c in cur.named_children if c.type in {"class_body", "enum_class_body"}), None)
                )
                members = _extract_mixin_members(raw, body_n, is_kotlin=is_kotlin)
                decls.append(MixinClassDecl(
                    path=rel_path,
                    line=mixin_ann[2].start_point[0] + 1,
                    class_name=cname,
                    package_name=pkg,
                    explicit_imports=dict(explicit_imports),
                    wildcard_imports=tuple(wildcard_imports),
                    targets=tuple(targets),
                    pseudo=pseudo,
                    members=members,
                ))
        stack.extend(reversed(cur.named_children))
    return decls


def _is_inside_src_content_root(rel_parts: tuple[str, ...]) -> bool:
    for idx, part in enumerate(rel_parts):
        if part == "src" and idx + 2 < len(rel_parts) and rel_parts[idx + 2] in {
            "java", "kotlin", "scala", "groovy", "resources", "templates",
        }:
            return True
    return False


def _discover_source_roots(workspace: Path) -> list[Path]:
    try:
        ws_res = workspace.resolve()
    except OSError:
        return []
    if not ws_res.is_dir():
        return []
    roots: list[Path] = []
    for cur, dirs, _files in os.walk(ws_res, followlinks=False):
        cur_p = Path(cur)
        rel_parts = cur_p.relative_to(ws_res).parts
        excl = _ALWAYS_EXCLUDED_DIRS if _is_inside_src_content_root(rel_parts) else _EXCLUDED_DIRS
        dirs[:] = sorted(d for d in dirs if d not in excl and not (cur_p / d).is_symlink())
        if cur_p.name in {"java", "kotlin"} and cur_p.parent.parent.name == "src" and _is_regular_dir(cur_p):
            roots.append(cur_p)
    return sorted(set(roots))


def extract_workspace_mixins(workspace: Path | str) -> dict[str, Any]:
    """Scan workspace for *.mixins.json configs and @Mixin Java/Kotlin classes."""
    ws_raw = Path(workspace)
    configs: list[dict[str, Any]] = []
    missing_sources: list[dict[str, Any]] = []
    mixin_classes: list[MixinClassDecl] = []
    try:
        is_sym = ws_raw.is_symlink()
        ws = ws_raw.resolve()
    except OSError:
        return {"workspace_available": False, "configs": configs, "missing_sources": missing_sources, "mixin_classes": mixin_classes}
    if not ws.is_dir():
        return {"workspace_available": not is_sym and not ws_raw.exists(), "configs": configs, "missing_sources": missing_sources, "mixin_classes": mixin_classes}
    source_roots = _discover_source_roots(ws)

    for cur, dirs, files in os.walk(ws, followlinks=False):
        cur_p = Path(cur)
        rel_parts = cur_p.relative_to(ws).parts
        excl = _ALWAYS_EXCLUDED_DIRS if _is_inside_src_content_root(rel_parts) else _EXCLUDED_DIRS
        dirs[:] = sorted(d for d in dirs if d not in excl and not (cur_p / d).is_symlink())
        for fname in sorted(files):
            fpath = cur_p / fname
            if not _is_regular_file(fpath):
                continue
            rel = fpath.relative_to(ws).as_posix()
            if fname.endswith(".mixins.json") or fname.startswith("mixins.") and fname.endswith(".json"):
                try:
                    raw_bytes = fpath.read_bytes()
                    if len(raw_bytes) <= MAX_SOURCE_BYTES:
                        cfg = json.loads(raw_bytes.decode("utf-8"))
                    else:
                        cfg = None
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    cfg = None
                if isinstance(cfg, Mapping):
                    pkg = str(cfg.get("package") or "").strip().strip(".")
                    declared: list[str] = []
                    for section in ("mixins", "client", "server"):
                        items = cfg.get(section)
                        if isinstance(items, list):
                            declared.extend(str(x).strip() for x in items if isinstance(x, str) and x.strip())
                    configs.append({"path": rel, "package": pkg, "classes": declared})
                    if pkg and source_roots:
                        pkg_rel = pkg.replace(".", "/")
                        for cls_rel in declared:
                            top_cls = cls_rel.replace(".", "/").split("$", 1)[0]
                            found = any(
                                (sroot / pkg_rel / f"{top_cls}{ext}").is_file()
                                for sroot in source_roots
                                for ext in (".java", ".kt")
                            )
                            if not found:
                                missing_sources.append({
                                    "mismatch_kind": "missing_mixin_source",
                                    "path": rel,
                                    "line": 1,
                                    "target_class": f"{pkg_rel}/{cls_rel.replace('.', '/')}",
                                    "summary": f"Mixin config '{rel}' declares '{pkg}.{cls_rel}', but no corresponding .java/.kt source file was found.",
                                    "recommendation": f"Add '{pkg_rel}/{top_cls}.java' (or remove stale entry '{cls_rel}' from '{rel}').",
                                })
                continue

            if fname.endswith((".java", ".kt")):
                try:
                    if fpath.stat().st_size > MAX_SOURCE_BYTES:
                        continue
                    text = fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if "@Mixin" not in text:
                    continue
                mixin_classes.extend(_parse_mixin_source_file(rel, text, is_kotlin=fname.endswith(".kt")))

    return {
        "workspace_available": True,
        "configs": configs,
        "missing_sources": missing_sources,
        "mixin_classes": mixin_classes,
    }


def _resolve_target_internal(
    raw_token: str,
    is_string: bool,
    decl: MixinClassDecl,
    index: LazyJarClassIndex,
) -> tuple[str | None, bool]:
    """Resolve a @Mixin target token to JVM internal class name and whether namespace is explicit."""
    tok = raw_token.strip()
    if not tok:
        return None, False
    if is_string or "/" in tok:
        norm = tok.replace(".", "/")
        if index.has_class(norm):
            return norm, True
        parts = norm.split("/")
        for split_idx in range(len(parts) - 1, 0, -1):
            cand = "/".join(parts[:split_idx]) + "/" + "$".join(parts[split_idx:])
            if index.has_class(cand):
                return cand, True
        # Heuristic fallback: lowercase package segments followed by UpperCase Outer/Inner.
        for idx, seg in enumerate(parts):
            if seg and seg[0].isupper() and idx < len(parts) - 1:
                return "/".join(parts[:idx]) + "/" + "$".join(parts[idx:]), True
        return norm, True

    parts = [p.strip() for p in tok.split(".") if p.strip()]
    if not parts:
        return None, False
    if parts[0][0].islower() and len(parts) >= 2:
        norm = "/".join(parts)
        if index.has_class(norm):
            return norm, True
        for idx, seg in enumerate(parts):
            if seg and seg[0].isupper():
                cand = "/".join(parts[:idx]) + "/" + "$".join(parts[idx:])
                if index.has_class(cand):
                    return cand, True
                return cand, True
        return norm, True

    head, rest = parts[0], parts[1:]
    suffix = ("$" + "$".join(rest)) if rest else ""
    if head in decl.explicit_imports:
        return decl.explicit_imports[head] + suffix, True
    if decl.package_name:
        same_pkg = f"{decl.package_name}/{head}{suffix}"
        if index.has_class(same_pkg):
            return same_pkg, True
    for wc in decl.wildcard_imports:
        cand = f"{wc}/{head}{suffix}"
        if index.has_class(cand):
            return cand, True
    for wc in decl.wildcard_imports:
        if any(f"{wc}/".startswith(p) for p in (*_MC_PACKAGE_PREFIXES, *_NEOFORGE_PACKAGE_PREFIXES, *_FOREIGN_LOADER_PREFIXES)):
            return f"{wc}/{head}{suffix}", True
    return (f"{decl.package_name}/{head}{suffix}" if decl.package_name else f"{head}{suffix}"), False


def _decap(name: str) -> str:
    if not name:
        return name
    if len(name) >= 2 and name[0].isupper() and name[1].isupper():
        return name
    return name[0].lower() + name[1:]


def _accessor_field_candidates(member: MixinMemberDecl) -> list[str]:
    if member.explicit_targets:
        return list(member.explicit_targets)
    mname = member.name
    for pfx in ("get", "set"):
        if mname.startswith(pfx) and len(mname) > len(pfx):
            rest = mname[len(pfx):]
            return list(dict.fromkeys([_decap(rest), rest]))
    if mname.startswith("is") and len(mname) > 2:
        rest = mname[2:]
        return list(dict.fromkeys([_decap(rest), rest]))
    return [mname]


def _invoker_method_candidates(member: MixinMemberDecl) -> list[str]:
    if member.explicit_targets:
        return list(member.explicit_targets)
    mname = member.name
    for pfx in ("call", "invoke"):
        if mname.startswith(pfx) and len(mname) > len(pfx):
            rest = mname[len(pfx):]
            return list(dict.fromkeys([_decap(rest), rest]))
    for pfx in ("new", "create"):
        if mname.startswith(pfx) and len(mname) > len(pfx):
            rest = mname[len(pfx):]
            return list(dict.fromkeys([_decap(rest), rest, "<init>"]))
    return [mname]


def _parse_method_selector(raw_sel: str, default_owner: str) -> tuple[str, str, str | None, bool]:
    """Return (owner_internal, method_name, method_desc_or_none, is_regex_or_wildcard)."""
    sel = raw_sel.strip()
    if sel.startswith("^") or sel.endswith("$"):
        return default_owner, sel, None, True
    owner = default_owner
    if sel.startswith("L") and ";" in sel:
        semi = sel.index(";")
        if "(" not in sel or semi < sel.index("("):
            owner = sel[1:semi]
            sel = sel[semi + 1:]
    # Strip trailing Mixin quantifier like `{1}` or `+` if attached before descriptor or end.
    sel = re.sub(r"\{\d+(?:,\d*)?\}(?=\(|$)", "", sel)
    if "(" in sel and ")" in sel and "*" not in sel:
        idx = sel.index("(")
        return owner, sel[:idx], sel[idx:], False
    if "*" in sel or "?" in sel:
        return owner, sel, None, True
    return owner, sel, None, False


def _similar_names(query: str, candidates: Sequence[str], *, limit: int = 4) -> list[str]:
    q_low = query.lower()
    substr = [c for c in candidates if q_low and (c.lower().startswith(q_low) or q_low in c.lower())]
    fuzzy = get_close_matches(query, candidates, n=limit, cutoff=0.5)
    return list(dict.fromkeys([*substr, *fuzzy]))[:limit]


def _format_overloads(name: str, descs: set[str], limit: int = 5) -> str:
    items = sorted(f"{name}{d}" for d in descs)
    suffix = f" (+{len(items) - limit} more)" if len(items) > limit else ""
    return ", ".join(items[:limit]) + suffix


def _target_class_recommendation(internal_name: str, index: LazyJarClassIndex) -> str:
    simple = internal_name.rsplit("/", 1)[-1]
    tail = simple.rsplit("$", 1)[-1] if "$" in simple else simple
    cands = index.internals_by_simple.get(simple) or index.internals_by_simple.get(tail) or []
    if cands:
        return f"Target class '{internal_name}' is absent; candidate class(es) in target JARs: {', '.join(cands[:5])}."
    return f"Target class '{internal_name}' does not exist in target platform JARs; check package/class rename or removal."


def _check_at_ref(
    at_ref: MixinAtRef,
    *,
    mixin_path: str,
    target_loader: str,
    index: LazyJarClassIndex,
    mismatches: list[dict[str, Any]],
    unindexed_external: list[str],
) -> None:
    val_upper = at_ref.value.upper()
    if val_upper in {"INVOKE", "INVOKE_ASSIGN", "INVOKE_STRING"}:
        m = _AT_INVOKE_RE.match(at_ref.target)
        if not m:
            return
        owner, m_name, m_desc = m.groups()
        if not index.has_class(owner):
            if index.covers_platform_class(owner, target_loader=target_loader):
                mismatches.append({
                    "mismatch_kind": "missing_at_target_owner",
                    "path": mixin_path,
                    "line": at_ref.line,
                    "target_class": owner,
                    "summary": f"@At({at_ref.value}) references missing class '{owner}' for '{m_name}{m_desc}'.",
                    "recommendation": _target_class_recommendation(owner, index),
                })
            else:
                unindexed_external.append(owner)
            return
        methods, _fields, hier_ok = index.collect_hierarchy_members(owner)
        if m_name in methods:
            if m_desc not in methods[m_name]:
                mismatches.append({
                    "mismatch_kind": "at_invoke_descriptor_mismatch",
                    "path": mixin_path,
                    "line": at_ref.line,
                    "target_class": owner,
                    "summary": f"@At({at_ref.value}) target '{owner};{m_name}{m_desc}' does not match any overload on target class.",
                    "recommendation": f"Update @At target descriptor to an existing overload: {_format_overloads(m_name, methods[m_name])}.",
                })
        elif hier_ok:
            close = _similar_names(m_name, sorted(methods))
            hint = f" Similar methods on '{owner}': {', '.join(close)}." if close else ""
            mismatches.append({
                "mismatch_kind": "missing_at_invoke_method",
                "path": mixin_path,
                "line": at_ref.line,
                "target_class": owner,
                "summary": f"@At({at_ref.value}) method '{m_name}{m_desc}' not found on '{owner}'.",
                "recommendation": f"Verify method rename or removal in '{owner}'.{hint}",
            })
    elif val_upper == "FIELD":
        m = _AT_FIELD_RE.match(at_ref.target)
        if not m:
            return
        owner, f_name, f_desc = m.groups()
        if not index.has_class(owner):
            if index.covers_platform_class(owner, target_loader=target_loader):
                mismatches.append({
                    "mismatch_kind": "missing_at_target_owner",
                    "path": mixin_path,
                    "line": at_ref.line,
                    "target_class": owner,
                    "summary": f"@At(FIELD) references missing class '{owner}' for '{f_name}:{f_desc}'.",
                    "recommendation": _target_class_recommendation(owner, index),
                })
            else:
                unindexed_external.append(owner)
            return
        _methods, fields, hier_ok = index.collect_hierarchy_members(owner)
        if f_name in fields:
            if f_desc not in fields[f_name]:
                mismatches.append({
                    "mismatch_kind": "at_field_descriptor_mismatch",
                    "path": mixin_path,
                    "line": at_ref.line,
                    "target_class": owner,
                    "summary": f"@At(FIELD) '{owner};{f_name}:{f_desc}' has changed field type.",
                    "recommendation": f"Update @At(FIELD) type descriptor; target defines {', '.join(sorted(f_name + ':' + d for d in fields[f_name]))}.",
                })
        elif hier_ok:
            close = _similar_names(f_name, sorted(fields))
            hint = f" Similar fields on '{owner}': {', '.join(close)}." if close else ""
            mismatches.append({
                "mismatch_kind": "missing_at_field",
                "path": mixin_path,
                "line": at_ref.line,
                "target_class": owner,
                "summary": f"@At(FIELD) field '{f_name}:{f_desc}' not found on '{owner}'.",
                "recommendation": f"Verify field rename or replacement in '{owner}'.{hint}",
            })
    elif val_upper == "NEW":
        ctor_desc: str | None = None
        m_full = _AT_NEW_FULL_RE.match(at_ref.target)
        m_cls = _AT_NEW_CLASS_RE.match(at_ref.target)
        if m_full:
            owner = m_full.group(2)
            ctor_desc = f"({m_full.group(1)})V"
        elif m_cls:
            owner = m_cls.group(1)
            ctor_desc = m_cls.group(2)
        else:
            return
        if not index.has_class(owner):
            if index.covers_platform_class(owner, target_loader=target_loader):
                mismatches.append({
                    "mismatch_kind": "missing_at_target_owner",
                    "path": mixin_path,
                    "line": at_ref.line,
                    "target_class": owner,
                    "summary": f"@At(NEW) references missing class '{owner}'.",
                    "recommendation": _target_class_recommendation(owner, index),
                })
            else:
                unindexed_external.append(owner)
            return
        if ctor_desc is not None:
            methods, _fields, _hier_ok = index.collect_hierarchy_members(owner)
            ctors = methods.get("<init>", set())
            if ctors and ctor_desc not in ctors:
                mismatches.append({
                    "mismatch_kind": "at_new_descriptor_mismatch",
                    "path": mixin_path,
                    "line": at_ref.line,
                    "target_class": owner,
                    "summary": f"@At(NEW) constructor '{owner};<init>{ctor_desc}' does not match target constructors.",
                    "recommendation": f"Available constructors on '{owner}': {_format_overloads('<init>', ctors)}.",
                })


def _check_mixin_member(
    member: MixinMemberDecl,
    *,
    mixin_path: str,
    target_cls: str,
    target_loader: str,
    methods: dict[str, set[str]],
    fields: dict[str, set[str]],
    hier_ok: bool,
    index: LazyJarClassIndex,
    mismatches: list[dict[str, Any]],
    unindexed_external: list[str],
) -> None:
    if member.kind == "shadow_field":
        own_name = member.name[len(member.prefix):] if (member.prefix and member.name.startswith(member.prefix)) else member.name
        cands = list(dict.fromkeys([own_name, *member.explicit_targets])) if member.explicit_targets else [own_name]
        if any(c in fields for c in cands):
            return
        if hier_ok:
            rep_name = member.explicit_targets[0] if member.explicit_targets else cands[0]
            inh = [o for c in cands for o in index.find_inherited_declaring_owners(target_cls, c, is_field=True)]
            inh_hint = f" Declared on ancestor '{inh[0]}'; target '{inh[0]}' in @Mixin instead." if inh else ""
            close = _similar_names(own_name, sorted(fields)) or _similar_names(rep_name, sorted(fields))
            hint = f" Similar fields on '{target_cls}': {', '.join(close)}." if close else ""
            mismatches.append({
                "mismatch_kind": "missing_shadow_field",
                "path": mixin_path,
                "line": member.line,
                "target_class": target_cls,
                "summary": f"@Shadow field '{own_name}' not found on '{target_cls}'.",
                "recommendation": f"Verify field rename or removal in '{target_cls}'.{inh_hint}{hint}",
            })
        return

    if member.kind in {"shadow_method", "overwrite", "invoker"}:
        if member.kind == "shadow_method":
            own_name = member.name[len(member.prefix):] if (member.prefix and member.name.startswith(member.prefix)) else member.name
            cands = list(dict.fromkeys([own_name, *member.explicit_targets])) if member.explicit_targets else [own_name]
            label = "@Shadow method"
            miss_kind = "missing_shadow_method"
            sig_kind = "shadow_method_signature_mismatch"
        elif member.kind == "overwrite":
            cands = [member.name]
            label = "@Overwrite method"
            miss_kind = "missing_overwrite_method"
            sig_kind = "overwrite_method_signature_mismatch"
        else:
            cands = _invoker_method_candidates(member)
            label = "@Invoker target"
            miss_kind = "missing_invoker_method"
            sig_kind = "invoker_signature_mismatch"

        present_cands = [c for c in cands if c in methods]
        if not present_cands:
            if hier_ok:
                inh = [o for c in cands for o in index.find_inherited_declaring_owners(target_cls, c, is_field=False)]
                inh_hint = f" Declared on ancestor '{inh[0]}'; target '{inh[0]}' in @Mixin instead." if inh else ""
                close = _similar_names(cands[0], sorted(methods))
                hint = f" Similar methods on '{target_cls}': {', '.join(close)}." if close else ""
                mismatches.append({
                    "mismatch_kind": miss_kind,
                    "path": mixin_path,
                    "line": member.line,
                    "target_class": target_cls,
                    "summary": f"{label} '{cands[0]}' not found on '{target_cls}'.",
                    "recommendation": f"Verify method rename or removal in '{target_cls}'.{inh_hint}{hint}",
                })
            return
        if member.param_count is not None:
            for cand_name in present_cands:
                arities = {_jvm_descriptor_param_count(d) for d in methods[cand_name]}
                if None in arities or member.param_count in arities:
                    return
            matched_name = present_cands[0]
            descs = methods[matched_name]
            mismatches.append({
                "mismatch_kind": sig_kind,
                "path": mixin_path,
                "line": member.line,
                "target_class": target_cls,
                "summary": (
                    f"{label} '{matched_name}' declares {member.param_count} parameter(s), "
                    f"but '{target_cls}' has no overload with that arity."
                ),
                "recommendation": f"Update signature to match target overload(s): {_format_overloads(matched_name, descs)}.",
            })
        return

    if member.kind == "accessor":
        cands = _accessor_field_candidates(member)
        if any(c in fields for c in cands):
            return
        if hier_ok:
            inh = [o for c in cands for o in index.find_inherited_declaring_owners(target_cls, c, is_field=True)]
            inh_hint = f" Declared on ancestor '{inh[0]}'; target '{inh[0]}' in @Mixin instead." if inh else ""
            close = _similar_names(cands[0], sorted(fields))
            hint = f" Similar fields on '{target_cls}': {', '.join(close)}." if close else ""
            mismatches.append({
                "mismatch_kind": "missing_accessor_field",
                "path": mixin_path,
                "line": member.line,
                "target_class": target_cls,
                "summary": f"@Accessor '{member.name}' targets field '{cands[0]}', which is missing on '{target_cls}'.",
                "recommendation": f"Check renamed field or specify @Accessor(\"newName\").{inh_hint}{hint}",
            })
        return

    if member.kind == "injector":
        selectors = list(member.selectors) or [member.name]
        for raw_sel in selectors:
            owner, m_name, m_desc, is_pattern = _parse_method_selector(raw_sel, target_cls)
            if owner == target_cls:
                o_methods, o_hier = methods, hier_ok
            elif index.has_class(owner):
                o_methods, _of, o_hier = index.collect_declared_members(owner)
            elif index.covers_platform_class(owner, target_loader=target_loader):
                mismatches.append({
                    "mismatch_kind": "missing_target_class",
                    "path": mixin_path,
                    "line": member.line,
                    "target_class": owner,
                    "summary": f"Injector selector '{raw_sel}' references missing class '{owner}'.",
                    "recommendation": _target_class_recommendation(owner, index),
                })
                continue
            else:
                unindexed_external.append(owner)
                continue

            if is_pattern:
                if "*" in m_name and not m_name.startswith("^"):
                    prefix = m_name.split("*", 1)[0]
                    if prefix and not any(k.startswith(prefix) for k in o_methods) and o_hier:
                        mismatches.append({
                            "mismatch_kind": "missing_injector_method",
                            "path": mixin_path,
                            "line": member.line,
                            "target_class": owner,
                            "summary": f"Injector wildcard selector '{raw_sel}' matched no methods on '{owner}'.",
                            "recommendation": f"Verify target method name on '{owner}'.",
                        })
                continue

            if m_name in o_methods:
                if m_desc is not None and m_desc not in o_methods[m_name]:
                    mismatches.append({
                        "mismatch_kind": "injector_descriptor_mismatch",
                        "path": mixin_path,
                        "line": member.line,
                        "target_class": owner,
                        "summary": f"Injector selector '{m_name}{m_desc}' does not match any overload on '{owner}'.",
                        "recommendation": f"Update injector selector descriptor to match target: {_format_overloads(m_name, o_methods[m_name])}.",
                    })
            elif o_hier:
                inh = index.find_inherited_declaring_owners(owner, m_name, is_field=False)
                inh_hint = f" Declared on ancestor '{inh[0]}'; target '{inh[0]}' in @Mixin instead." if inh else ""
                close = _similar_names(m_name, sorted(o_methods))
                hint = f" Similar methods on '{owner}': {', '.join(close)}." if close else ""
                mismatches.append({
                    "mismatch_kind": "missing_injector_method",
                    "path": mixin_path,
                    "line": member.line,
                    "target_class": owner,
                    "summary": f"Injector target method '{raw_sel}' not found on '{owner}'.",
                    "recommendation": f"Check renamed or removed target method in '{owner}'.{inh_hint}{hint}",
                })

        for at_ref in member.at_refs:
            _check_at_ref(
                at_ref,
                mixin_path=mixin_path,
                target_loader=target_loader,
                index=index,
                mismatches=mismatches,
                unindexed_external=unindexed_external,
            )


def verify_mixin_targets(
    workspace: Path | str,
    *,
    run_root: Path | str | None = None,
    manifest: LockedManifest | Mapping[str, Any] | None = None,
    request: Mapping[str, Any] | None = None,
    jar_paths: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Verify @Mixin target classes, @Shadow/@Accessor/@Invoker, injectors, and @At descriptors against target JARs."""
    ws = Path(workspace)
    extracted = extract_workspace_mixins(ws)
    if not extracted.get("workspace_available", True):
        return {
            "schema_version": 1,
            "mixin_check_complete": False,
            "reason": "workspace_unavailable",
            "checked_mixins": 0,
            "config_count": 0,
            "mismatch_count": 0,
            "mismatches": [],
            "mismatches_truncated": False,
            "unindexed_external_targets": [],
            "indexed_jars": [],
            "acceptance_evidence": False,
        }
    configs = extracted["configs"]
    mixin_classes: list[MixinClassDecl] = extracted["mixin_classes"]
    mismatches: list[dict[str, Any]] = list(extracted["missing_sources"])

    if not configs and not mixin_classes:
        return {
            "schema_version": 1,
            "mixin_check_complete": True,
            "reason": "no_mixins_present",
            "checked_mixins": 0,
            "config_count": 0,
            "mismatch_count": 0,
            "mismatches": [],
            "mismatches_truncated": False,
            "unindexed_external_targets": [],
            "indexed_jars": [],
            "acceptance_evidence": False,
        }

    target_loader = "neoforge"
    if isinstance(manifest, LockedManifest):
        target_loader = manifest.effective_target_loader
    elif isinstance(manifest, Mapping):
        target_loader = str(manifest.get("target_loader") or (request or {}).get("target_loader") or "neoforge").strip().lower()
    elif isinstance(request, Mapping) and request.get("target_loader"):
        target_loader = str(request["target_loader"]).strip().lower()

    if jar_paths is not None:
        resolved_jars = [Path(p) for p in jar_paths]
        jar_diags: list[str] = []
        has_mc_bytecode = bool(resolved_jars)
    elif run_root is not None:
        jar_info = resolve_target_platform_jars(run_root, ws, manifest, request)
        resolved_jars = jar_info["all_jars"]
        jar_diags = list(jar_info["diagnostics"])
        has_mc_bytecode = bool(jar_info["mc_jars"])
    else:
        resolved_jars = []
        jar_diags = ["run_root_and_jar_paths_missing"]
        has_mc_bytecode = False

    if not resolved_jars or not has_mc_bytecode:
        return {
            "schema_version": 1,
            "mixin_check_complete": False,
            "reason": "target_jars_unavailable",
            "checked_mixins": len(mixin_classes),
            "config_count": len(configs),
            "mismatch_count": len(mismatches),
            "mismatches": mismatches[:MAX_MIXIN_MISMATCHES],
            "mismatches_truncated": len(mismatches) > MAX_MIXIN_MISMATCHES,
            "unindexed_external_targets": [],
            "indexed_jars": [],
            "diagnostics": jar_diags,
            "acceptance_evidence": False,
        }

    unindexed_external: list[str] = []
    with LazyJarClassIndex(resolved_jars) as index:
        if not index.entry_by_internal:
            return {
                "schema_version": 1,
                "mixin_check_complete": False,
                "reason": "target_jars_unavailable",
                "checked_mixins": len(mixin_classes),
                "config_count": len(configs),
                "mismatch_count": len(mismatches),
                "mismatches": mismatches[:MAX_MIXIN_MISMATCHES],
                "mismatches_truncated": len(mismatches) > MAX_MIXIN_MISMATCHES,
                "unindexed_external_targets": [],
                "indexed_jars": index.indexed_jar_names,
                "diagnostics": [*jar_diags, "no_class_entries_indexed"],
                "acceptance_evidence": False,
            }

        for decl in mixin_classes:
            resolved_targets: list[str] = []
            for raw_tok, is_str in decl.targets:
                internal, explicit_ns = _resolve_target_internal(raw_tok, is_str, decl, index)
                if not internal:
                    continue
                if index.has_class(internal):
                    resolved_targets.append(internal)
                    continue
                if decl.pseudo:
                    unindexed_external.append(internal)
                    continue
                if explicit_ns and index.covers_platform_class(internal, target_loader=target_loader):
                    mismatches.append({
                        "mismatch_kind": "missing_target_class",
                        "path": decl.path,
                        "line": decl.line,
                        "target_class": internal,
                        "summary": f"@Mixin class '{decl.class_name}' targets missing class '{internal}'.",
                        "recommendation": _target_class_recommendation(internal, index),
                    })
                else:
                    unindexed_external.append(internal)

            for target_cls in resolved_targets:
                methods, fields, hier_ok = index.collect_declared_members(target_cls)
                for member in decl.members:
                    _check_mixin_member(
                        member,
                        mixin_path=decl.path,
                        target_cls=target_cls,
                        target_loader=target_loader,
                        methods=methods,
                        fields=fields,
                        hier_ok=hier_ok,
                        index=index,
                        mismatches=mismatches,
                        unindexed_external=unindexed_external,
                    )
            if not resolved_targets and any(m.at_refs for m in decl.members):
                for member in decl.members:
                    for at_ref in member.at_refs:
                        _check_at_ref(
                            at_ref,
                            mixin_path=decl.path,
                            target_loader=target_loader,
                            index=index,
                            mismatches=mismatches,
                            unindexed_external=unindexed_external,
                        )

        indexed_jars = list(index.indexed_jar_names)

    deduped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, int, str, str]] = set()
    for item in sorted(
        mismatches,
        key=lambda row: (str(row.get("path") or ""), int(row.get("line") or 0), str(row.get("mismatch_kind") or ""), str(row.get("summary") or "")),
    ):
        key = (
            str(item.get("mismatch_kind") or ""),
            str(item.get("path") or ""),
            int(item.get("line") or 0),
            str(item.get("target_class") or ""),
            str(item.get("summary") or ""),
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(item)

    truncated = len(deduped) > MAX_MIXIN_MISMATCHES
    bounded = deduped[:MAX_MIXIN_MISMATCHES]
    return {
        "schema_version": 1,
        "mixin_check_complete": True,
        "reason": "verified",
        "checked_mixins": len(mixin_classes),
        "config_count": len(configs),
        "mismatch_count": len(deduped),
        "mismatches": bounded,
        "mismatches_truncated": truncated,
        "unindexed_external_targets": sorted(set(unindexed_external))[:64],
        "indexed_jars": indexed_jars,
        "acceptance_evidence": False,
    }
