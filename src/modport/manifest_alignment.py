"""Deterministic static manifest extraction and alignment across source, target, JAR, and live registries."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import tomllib
from typing import Any
from zipfile import BadZipFile, ZipFile


MAX_JAR_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_TEXT_FILE_BYTES = 4 * 1024 * 1024

_IGNORED_TREE_DIRS = frozenset({
    ".git", ".gradle", ".modport", "build", "run", "runs", "logs",
    "toolchains", "node_modules", "target", "out",
})
_RESOURCE_ID_RE = re.compile(r"^[a-z0-9_./-]+$")
_MOD_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_PROP_LINE_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*=\s*(.*?)\s*$")
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_.-]+)\}")
_FML_RUNTIME_PLACEHOLDERS = frozenset({
    "file.jarVersion", "global.mcVersion", "global.neoForgeVersion", "global.forgeVersion",
})
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)

_DATAPACK_SINGULAR_MAP: tuple[tuple[str, str, bool], ...] = (
    ("tags/blocks/", "tags/block", True),
    ("tags/block/", "tags/block", False),
    ("tags/items/", "tags/item", True),
    ("tags/item/", "tags/item", False),
    ("tags/fluids/", "tags/fluid", True),
    ("tags/fluid/", "tags/fluid", False),
    ("tags/entity_types/", "tags/entity_type", True),
    ("tags/entity_type/", "tags/entity_type", False),
    ("tags/game_events/", "tags/game_event", True),
    ("tags/game_event/", "tags/game_event", False),
    ("recipes/", "recipe", True),
    ("recipe/", "recipe", False),
    ("loot_tables/", "loot_table", True),
    ("loot_table/", "loot_table", False),
    ("advancements/", "advancement", True),
    ("advancement/", "advancement", False),
    ("predicates/", "predicate", True),
    ("predicate/", "predicate", False),
    ("item_modifiers/", "item_modifier", True),
    ("item_modifier/", "item_modifier", False),
    ("structures/", "structure", True),
    ("structure/", "structure", False),
    ("functions/", "function", True),
    ("function/", "function", False),
)

_DATAPACK_CATEGORY_EXTS: dict[str, tuple[str, ...]] = {
    "structure": (".nbt",),
    "function": (".mcfunction",),
}

_REGISTRY_TOKEN_MAP: dict[str, str] = {
    "BLOCKS": "block",
    "BLOCK": "block",
    "ITEMS": "item",
    "ITEM": "item",
    "BLOCK_ENTITY_TYPES": "block_entity_type",
    "BLOCK_ENTITY_TYPE": "block_entity_type",
    "BLOCK_ENTITIES": "block_entity_type",
    "ENTITY_TYPES": "entity_type",
    "ENTITY_TYPE": "entity_type",
    "ENTITIES": "entity_type",
    "MENUS": "menu",
    "MENU": "menu",
    "MENU_TYPES": "menu",
    "CONTAINERS": "menu",
    "CREATIVE_MODE_TABS": "creative_mode_tab",
    "CREATIVE_MODE_TAB": "creative_mode_tab",
    "RECIPE_TYPES": "recipe_type",
    "RECIPE_TYPE": "recipe_type",
    "RECIPE_SERIALIZERS": "recipe_serializer",
    "RECIPE_SERIALIZER": "recipe_serializer",
    "DATA_COMPONENT_TYPES": "data_component_type",
    "DATA_COMPONENT_TYPE": "data_component_type",
    "DATA_COMPONENTS": "data_component_type",
    "SOUND_EVENTS": "sound_event",
    "SOUND_EVENT": "sound_event",
    "FLUIDS": "fluid",
    "FLUID": "fluid",
    "FLUID_TYPES": "fluid_type",
}

_TYPE_ARG_KIND_MAP: dict[str, str] = {
    "Block": "block",
    "Item": "item",
    "BlockEntityType": "block_entity_type",
    "EntityType": "entity_type",
    "MenuType": "menu",
    "CreativeModeTab": "creative_mode_tab",
    "SoundEvent": "sound_event",
    "DataComponentType": "data_component_type",
    "Fluid": "fluid",
    "FluidType": "fluid_type",
}

_DEFERRED_DECL_RE = re.compile(
    r"\bDeferredRegister(?:\.(?P<subhelper>Blocks|Items|DataComponents|Entities))?"
    r"(?:\s*<(?P<type_arg>(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)*)>)?\s+(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"(?:[A-Za-z0-9_.]+\s*\.\s*)?(?P<factory>[A-Za-z_][A-Za-z0-9_]*)\s*\((?P<args>[^;{}]{0,300})\)",
    re.DOTALL,
)
_KOTLIN_DEFERRED_DECL_RE = re.compile(
    r"\b(?:val|var)\s+(?P<var>[A-Za-z_][A-Za-z0-9_]*)\b(?:"
    r"\s*:\s*DeferredRegister(?:\.(?P<subhelper>Blocks|Items|DataComponents|Entities))?"
    r"(?:\s*<(?P<type_arg>(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)*)>)?\s*=\s*"
    r"(?:[A-Za-z0-9_.]+\s*\.\s*)?(?P<factory>[A-Za-z_][A-Za-z0-9_]*)"
    r"|\s*=\s*DeferredRegister(?:\.(?P<subhelper2>Blocks|Items|DataComponents|Entities))?"
    r"\s*\.\s*(?P<factory2>[A-Za-z_][A-Za-z0-9_]*)"
    r")\s*\((?P<args>[^\n;{}]{0,300})\)",
)
_REGISTER_CALL_RE = re.compile(
    r"(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)?(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*"
    r"(?P<method>register(?:SimpleBlockItem|SimpleBlock|SimpleItem|Block|Item)?)\s*\(\s*"
    r"(?P<first_arg>[^,)\n]{1,200}?)\s*(?P<delim>[,)])",
)
_LITERAL_STR_RE = re.compile(r'^"([a-z0-9_./-]+)"\s*$')
_CONST_STR_RE = re.compile(
    r"\b(?:(?:static\s+final|final\s+static)\s+String|const\s+val)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\s*:\s*String)?\s*=\s*\"(?P<val>[a-z0-9_./-]+)\""
)
_CONST_REF_RE = re.compile(r"^(?:(?P<qual>[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)$")
_OUTER_TYPE_RE = re.compile(r"^\s*(?:[A-Za-z0-9_.]+\.)?([A-Za-z_][A-Za-z0-9_]*)")
_DATAGEN_HINT_RE = re.compile(r"\b(?:GatherDataEvent|implements\s+DataProvider|extends\s+[A-Za-z0-9_]*Provider)\b")
_GAMETEST_HINT_RE = re.compile(r"(?:@GameTest\b|RegisterGameTestsEvent\b)")
_FORBIDDEN_FORGE_RE = re.compile(r"net\.minecraftforge", re.IGNORECASE)
_CLIENT_CLASS_PREFIXES = (
    "net/minecraft/client/",
    "com/mojang/blaze3d/",
    "net/neoforged/neoforge/client/",
)
_COMMON_GAME_SUPER_PREFIXES = (
    "net/minecraft/world/",
    "net/minecraft/server/",
    "net/neoforged/neoforge/fluids/",
    "net/neoforged/neoforge/capabilities/",
)
_STRICT_COMMON_CP_PARENTS = frozenset({
    "net/minecraft/world/level/block/entity/BlockEntity",
    "net/minecraft/world/inventory/AbstractContainerMenu",
    "net/minecraft/world/level/saveddata/SavedData",
    "net/minecraft/world/level/chunk/ChunkGenerator",
})
_CUSTOM_PAYLOAD_IFACE = "net/minecraft/network/protocol/common/custom/CustomPacketPayload"
_DIST_GUARD_CLASSES = frozenset({
    "net/neoforged/api/distmarker/Dist",
    "net/neoforged/fml/loading/FMLEnvironment",
})
_EXPLICIT_MOD_TEXTURE_RE = re.compile(r"^([a-z0-9_.-]+):textures/([a-z0-9_./-]+\.png)$")
_DESCRIPTOR_OBJ_RE = re.compile(r"L([A-Za-z0-9_/$]+);")


def _is_valid_png(raw_bytes: bytes) -> bool:
    """Return True when raw_bytes has a valid PNG signature and non-zero IHDR dimensions."""
    if len(raw_bytes) < 24:
        return False
    if raw_bytes[:8] != b"\x89PNG\r\n\x1a\n" or raw_bytes[12:16] != b"IHDR":
        return False
    width, height = struct.unpack_from(">II", raw_bytes, 16)
    return width > 0 and height > 0


def _normalize_internal_class(raw_name: str) -> str:
    """Strip JVM array wrappers around L...; class descriptors."""
    name = raw_name
    while name.startswith("["):
        name = name[1:]
    if name.startswith("L") and name.endswith(";") and len(name) > 2:
        return name[1:-1]
    return name


def _parse_annotation_element(
    data: bytes,
    off: int,
    utf8: Any,
) -> tuple[str, Any, int] | None:
    if off >= len(data):
        return None
    tag = chr(data[off])
    off += 1
    if tag in {"B", "C", "D", "F", "I", "J", "S", "Z"}:
        return ("primitive", None, off + 2) if off + 2 <= len(data) else None
    if tag == "s":
        if off + 2 > len(data):
            return None
        idx, = struct.unpack_from(">H", data, off)
        return ("str", utf8(idx), off + 2)
    if tag == "e":
        if off + 4 > len(data):
            return None
        type_idx, const_idx = struct.unpack_from(">HH", data, off)
        return ("enum", (utf8(type_idx), utf8(const_idx)), off + 4)
    if tag == "c":
        return ("class", None, off + 2) if off + 2 <= len(data) else None
    if tag == "@":
        parsed = _parse_single_annotation(data, off, utf8)
        if parsed is None:
            return None
        _, _, next_off = parsed
        return ("annotation", None, next_off)
    if tag == "[":
        if off + 2 > len(data):
            return None
        count, = struct.unpack_from(">H", data, off)
        off += 2
        items = []
        for _ in range(count):
            elem = _parse_annotation_element(data, off, utf8)
            if elem is None:
                return None
            items.append((elem[0], elem[1]))
            off = elem[2]
        return ("array", items, off)
    return None


def _parse_single_annotation(
    data: bytes,
    off: int,
    utf8: Any,
) -> tuple[str, dict[str, tuple[str, Any]], int] | None:
    if off + 4 > len(data):
        return None
    type_idx, num_pairs = struct.unpack_from(">HH", data, off)
    off += 4
    pairs: dict[str, tuple[str, Any]] = {}
    for _ in range(num_pairs):
        if off + 2 > len(data):
            return None
        name_idx, = struct.unpack_from(">H", data, off)
        off += 2
        elem = _parse_annotation_element(data, off, utf8)
        if elem is None:
            return None
        pairs[utf8(name_idx)] = (elem[0], elem[1])
        off = elem[2]
    return utf8(type_idx), pairs, off


def _extract_enum_consts(entry: tuple[str, Any] | None) -> list[str]:
    if entry is None:
        return []
    kind, val = entry
    if kind == "enum" and isinstance(val, tuple) and len(val) == 2:
        return [str(val[1])]
    if kind == "array" and isinstance(val, list):
        out: list[str] = []
        for sub_kind, sub_val in val:
            if sub_kind == "enum" and isinstance(sub_val, tuple) and len(sub_val) == 2:
                out.append(str(sub_val[1]))
        return out
    return []


def _parse_class_bytecode(data: bytes) -> dict[str, Any] | None:
    """Parse JVM class constant pool, member descriptors, and side annotations without third-party libs."""
    if len(data) < 12 or struct.unpack_from(">I", data, 0)[0] != 0xCAFEBABE:
        return None
    _, _, cp_count = struct.unpack_from(">HHH", data, 4)
    if cp_count < 2:
        return None
    off = 10
    cp: list[tuple[Any, ...] | None] = [None] * cp_count
    i = 1
    while i < cp_count:
        if off >= len(data):
            return None
        tag = data[off]
        off += 1
        if tag == 1:
            if off + 2 > len(data):
                return None
            ln, = struct.unpack_from(">H", data, off)
            off += 2
            if off + ln > len(data):
                return None
            cp[i] = ("utf8", data[off : off + ln].decode("utf-8", errors="replace"))
            off += ln
        elif tag in (3, 4):
            off += 4
            cp[i] = ("num", None)
        elif tag in (5, 6):
            off += 8
            cp[i] = ("wide", None)
            i += 1
        elif tag in (7, 8, 16, 19, 20):
            if off + 2 > len(data):
                return None
            idx, = struct.unpack_from(">H", data, off)
            off += 2
            cp[i] = (tag, idx)
        elif tag in (9, 10, 11, 12, 17, 18):
            if off + 4 > len(data):
                return None
            a, b = struct.unpack_from(">HH", data, off)
            off += 4
            cp[i] = (tag, a, b)
        elif tag == 15:
            off += 3
            cp[i] = (tag, None)
        else:
            return None
        if off > len(data):
            return None
        i += 1

    def utf8(idx: int) -> str:
        if 0 < idx < cp_count:
            item = cp[idx]
            if item is not None and item[0] == "utf8":
                return str(item[1])
        return ""

    def cls_name(idx: int) -> str:
        if 0 < idx < cp_count:
            item = cp[idx]
            if item is not None and item[0] == 7:
                return _normalize_internal_class(utf8(int(item[1])))
        return ""

    if off + 8 > len(data):
        return None
    _, this_idx, super_idx, iface_count = struct.unpack_from(">HHHH", data, off)
    off += 8
    this_cls = cls_name(this_idx)
    super_cls = cls_name(super_idx)
    if not this_cls or off + 2 * iface_count > len(data):
        return None
    interfaces = [
        cls_name(struct.unpack_from(">H", data, off + 2 * k)[0])
        for k in range(iface_count)
    ]
    off += 2 * iface_count

    fields: list[tuple[str, str]] = []
    methods: list[tuple[str, str]] = []
    for bucket in (fields, methods):
        if off + 2 > len(data):
            return None
        member_count, = struct.unpack_from(">H", data, off)
        off += 2
        for _ in range(member_count):
            if off + 8 > len(data):
                return None
            _, name_idx, desc_idx, attr_count = struct.unpack_from(">HHHH", data, off)
            off += 8
            bucket.append((utf8(name_idx), utf8(desc_idx)))
            for _ in range(attr_count):
                if off + 6 > len(data):
                    return None
                _, attr_len = struct.unpack_from(">HI", data, off)
                off += 6 + attr_len
                if off > len(data):
                    return None

    mod_present = False
    mod_client_only = False
    ebs_present = False
    ebs_client_only = False
    onlyin_client = False
    if off + 2 <= len(data):
        class_attr_count, = struct.unpack_from(">H", data, off)
        off += 2
        for _ in range(class_attr_count):
            if off + 6 > len(data):
                break
            attr_name_idx, attr_len = struct.unpack_from(">HI", data, off)
            attr_name = utf8(attr_name_idx)
            attr_end = off + 6 + attr_len
            if attr_end > len(data):
                break
            if attr_name in {"RuntimeVisibleAnnotations", "RuntimeInvisibleAnnotations"} and attr_len >= 2:
                ann_count, = struct.unpack_from(">H", data, off + 6)
                pos = off + 8
                for _ in range(ann_count):
                    parsed = _parse_single_annotation(data, pos, utf8)
                    if parsed is None:
                        break
                    ann_desc, pairs, pos = parsed
                    if ann_desc == "Lnet/neoforged/fml/common/Mod;":
                        mod_present = True
                        mod_client_only = _extract_enum_consts(pairs.get("dist")) == ["CLIENT"]
                    elif ann_desc == "Lnet/neoforged/fml/common/EventBusSubscriber;":
                        ebs_present = True
                        ebs_client_only = _extract_enum_consts(pairs.get("value")) == ["CLIENT"]
                    elif ann_desc == "Lnet/neoforged/api/distmarker/OnlyIn;":
                        onlyin_client = _extract_enum_consts(pairs.get("value")) == ["CLIENT"]
            off = attr_end

    cp_classes: list[str] = []
    seen_classes: set[str] = set()
    cp_strings: list[str] = []
    for item in cp:
        if item is None:
            continue
        if item[0] == 7:
            norm = _normalize_internal_class(utf8(int(item[1])))
            if norm and norm not in seen_classes:
                seen_classes.add(norm)
                cp_classes.append(norm)
        elif item[0] == 8:
            text = utf8(int(item[1]))
            if text:
                cp_strings.append(text)

    return {
        "this_class": this_cls,
        "super_class": super_cls,
        "interfaces": interfaces,
        "fields": fields,
        "methods": methods,
        "mod_present": mod_present,
        "mod_client_only": mod_client_only,
        "ebs_present": ebs_present,
        "ebs_client_only": ebs_client_only,
        "onlyin_client": onlyin_client,
        "cp_classes": cp_classes,
        "cp_strings": cp_strings,
    }


def _find_signature_client_leaks(info: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Return (client_type, reason) pairs found in JVM super/interface/field/method signatures."""
    leaks: list[tuple[str, str]] = []
    super_cls = str(info.get("super_class") or "")
    if super_cls.startswith(_CLIENT_CLASS_PREFIXES):
        leaks.append((super_cls, "superclass"))
    for iface in info.get("interfaces") or ():
        if str(iface).startswith(_CLIENT_CLASS_PREFIXES):
            leaks.append((str(iface), "interface"))
    for fname, fdesc in info.get("fields") or ():
        for m in _DESCRIPTOR_OBJ_RE.finditer(fdesc):
            ref = m.group(1)
            if ref.startswith(_CLIENT_CLASS_PREFIXES):
                leaks.append((ref, f"field:{fname}"))
    for mname, mdesc in info.get("methods") or ():
        for m in _DESCRIPTOR_OBJ_RE.finditer(mdesc):
            ref = m.group(1)
            if ref.startswith(_CLIENT_CLASS_PREFIXES):
                leaks.append((ref, f"method:{mname}"))
    return leaks


def _analyze_jar_client_leaks(
    parsed_classes: Sequence[Mapping[str, Any]],
    server_mixin_classes: set[str],
    client_mixin_classes: set[str],
) -> list[str]:
    """Identify client-only Minecraft/NeoForge class leaks in server-loaded or common mod classes."""
    class_map = {str(info["this_class"]): info for info in parsed_classes}

    def _walk_supers(start: str) -> list[str]:
        chain: list[str] = []
        seen: set[str] = set()
        cur = start
        for _ in range(16):
            if not cur or cur in seen:
                break
            seen.add(cur)
            entry = class_map.get(cur)
            if entry is None:
                break
            sup = str(entry.get("super_class") or "")
            if sup:
                chain.append(sup)
            cur = sup
        return chain

    def _inherits_common_game_type(cls_name: str) -> bool:
        entry = class_map.get(cls_name)
        if entry is not None and _CUSTOM_PAYLOAD_IFACE in (entry.get("interfaces") or ()):
            return True
        for sup in _walk_supers(cls_name):
            if sup.startswith(_COMMON_GAME_SUPER_PREFIXES):
                return True
        return False

    def _inherits_strict_common_cp_parent(cls_name: str) -> bool:
        entry = class_map.get(cls_name)
        if entry is not None and _CUSTOM_PAYLOAD_IFACE in (entry.get("interfaces") or ()):
            return True
        return any(sup in _STRICT_COMMON_CP_PARENTS for sup in _walk_supers(cls_name))

    def _inherits_client_type(cls_name: str) -> bool:
        entry = class_map.get(cls_name)
        if entry is not None:
            for iface in entry.get("interfaces") or ():
                if str(iface).startswith(_CLIENT_CLASS_PREFIXES):
                    return True
        return any(sup.startswith(_CLIENT_CLASS_PREFIXES) for sup in _walk_supers(cls_name))

    leaks: list[str] = []
    seen_leaks: set[str] = set()
    for info in parsed_classes:
        cls = str(info["this_class"])
        is_explicit_client = bool(
            info["mod_client_only"]
            or info["ebs_client_only"]
            or info["onlyin_client"]
            or (cls in client_mixin_classes and cls not in server_mixin_classes)
        )
        if is_explicit_client:
            continue
        is_server_root = bool(
            (info["mod_present"] and not info["mod_client_only"])
            or (info["ebs_present"] and not info["ebs_client_only"])
            or (cls in server_mixin_classes)
        )
        pkg_segments = cls.split("/")[:-1]
        in_client_pkg = any(seg in {"client", "datagen"} for seg in pkg_segments)
        is_common_game = (
            not in_client_pkg
            and not _inherits_client_type(cls)
            and _inherits_common_game_type(cls)
        )
        if not is_server_root and not is_common_game:
            continue

        sig_leaks = _find_signature_client_leaks(info)
        for ref, reason in sig_leaks:
            msg = f"{cls} -> {ref} ({reason})"
            if msg not in seen_leaks:
                seen_leaks.add(msg)
                leaks.append(msg)

        cp_set = set(info.get("cp_classes") or ())
        has_dist_guard = bool(cp_set & _DIST_GUARD_CLASSES)
        check_cp = is_server_root or _inherits_strict_common_cp_parent(cls)
        if check_cp and not has_dist_guard:
            sig_refs = {ref for ref, _ in sig_leaks}
            for ref in info.get("cp_classes") or ():
                if str(ref).startswith(_CLIENT_CLASS_PREFIXES) and ref not in sig_refs:
                    msg = f"{cls} -> {ref} (unguarded_constant_pool)"
                    if msg not in seen_leaks:
                        seen_leaks.add(msg)
                        leaks.append(msg)
    return sorted(leaks)


def target_uses_singular_datapacks(target_minecraft: str | None) -> bool:
    """Return True for Minecraft 1.21+ and year-based versions (25.x, 26.x, ...)."""
    if not isinstance(target_minecraft, str) or not target_minecraft.strip():
        return False
    nums = [int(part) for part in re.findall(r"\d+", target_minecraft.strip())[:3]]
    if not nums:
        return False
    if nums[0] >= 25:
        return True
    if nums[0] == 1 and len(nums) >= 2 and nums[1] >= 21:
        return True
    return False


def normalize_datapack_path(rel_under_ns: str) -> tuple[str, str, bool] | None:
    """Normalize `data/<ns>/<rel>` across MC 1.21+ directory singularization."""
    norm = rel_under_ns.lstrip("/")
    for prefix, category, is_legacy_plural in _DATAPACK_SINGULAR_MAP:
        if not norm.startswith(prefix):
            continue
        remainder = norm[len(prefix):]
        allowed_exts = _DATAPACK_CATEGORY_EXTS.get(category, (".json",))
        for ext in allowed_exts:
            if remainder.endswith(ext) and len(remainder) > len(ext):
                return category, remainder[: -len(ext)], is_legacy_plural
        return None
    if norm.startswith("tags/worldgen/") and norm.endswith(".json"):
        parts = norm[len("tags/worldgen/"):].split("/", 1)
        if len(parts) == 2 and parts[1].endswith(".json"):
            return f"tags/worldgen/{parts[0]}", parts[1][: -len(".json")], False
    return None


def normalize_asset_path(rel_under_ns: str) -> tuple[str, str] | None:
    """Normalize `assets/<ns>/<rel>` into comparable logical asset categories."""
    norm = rel_under_ns.lstrip("/")
    if norm.startswith("blockstates/") and norm.endswith(".json"):
        stem = norm[len("blockstates/"): -len(".json")]
        return ("blockstates", stem) if stem else None
    if norm.startswith("items/") and norm.endswith(".json"):
        stem = norm[len("items/"): -len(".json")]
        return ("item_definitions", stem) if stem else None
    if norm.startswith("models/item/") and norm.endswith(".json"):
        stem = norm[len("models/item/"): -len(".json")]
        return ("item_definitions", stem) if stem else None
    if norm.startswith("models/block/") and norm.endswith(".json"):
        stem = norm[len("models/block/"): -len(".json")]
        return ("block_models", stem) if stem else None
    if norm.startswith("textures/") and len(norm) > len("textures/"):
        return ("textures", norm[len("textures/"):])
    return None


def _strip_comments(source: str) -> str:
    return _LINE_COMMENT_RE.sub("", _BLOCK_COMMENT_RE.sub("", source))


def _infer_registry_kind(
    subhelper: str | None,
    factory: str,
    args: str,
    var_name: str,
    type_arg: str | None = None,
) -> str:
    if subhelper == "Blocks" or factory == "createBlocks":
        return "block"
    if subhelper == "Items" or factory == "createItems":
        return "item"
    if subhelper == "DataComponents" or factory == "createDataComponents":
        return "data_component_type"
    if subhelper == "Entities" or factory == "createEntities":
        return "entity_type"
    upper_args = args.upper()
    for token, kind in _REGISTRY_TOKEN_MAP.items():
        if re.search(rf"(?<![A-Z0-9_]){re.escape(token)}(?![A-Z0-9_])", upper_args):
            return kind
    if type_arg:
        match = _OUTER_TYPE_RE.match(type_arg)
        if match and match.group(1) in _TYPE_ARG_KIND_MAP:
            return _TYPE_ARG_KIND_MAP[match.group(1)]
    upper_var = var_name.upper()
    for token, kind in _REGISTRY_TOKEN_MAP.items():
        if token in upper_var:
            return kind
    return "other"


def _infer_call_kind(default_kind: str, method: str) -> str:
    if method in {"registerSimpleBlock", "registerBlock"}:
        return "block"
    if method in {"registerSimpleItem", "registerSimpleBlockItem", "registerItem"}:
        return "item"
    return default_kind


def _load_gradle_properties(tree_root: Path) -> dict[str, str]:
    props: dict[str, str] = {}
    candidate = tree_root / "gradle.properties"
    if candidate.is_file() and not candidate.is_symlink() and candidate.stat().st_size <= MAX_TEXT_FILE_BYTES:
        for line in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "!")):
                continue
            match = _PROP_LINE_RE.match(stripped)
            if match:
                props[match.group(1)] = match.group(2)
    return props


def _has_unexpanded_value_placeholders(value: Any) -> bool:
    if isinstance(value, str):
        return any(m.group(1) not in _FML_RUNTIME_PLACEHOLDERS for m in _PLACEHOLDER_RE.finditer(value))
    if isinstance(value, Mapping):
        return any(_has_unexpanded_value_placeholders(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_unexpanded_value_placeholders(v) for v in value)
    return False


def _parse_mods_toml(raw_text: str, props: Mapping[str, str], fallback_mod_id: str | None) -> tuple[list[str], list[str], bool]:
    expanded = _PLACEHOLDER_RE.sub(
        lambda m: props.get(m.group(1), fallback_mod_id if m.group(1) in {"mod_id", "modid"} and fallback_mod_id else m.group(0)),
        raw_text,
    )
    mod_ids: list[str] = []
    mixin_configs: list[str] = []
    try:
        doc = tomllib.loads(expanded)
    except tomllib.TOMLDecodeError:
        doc = None
    has_unexpanded = False
    if isinstance(doc, Mapping):
        has_unexpanded = _has_unexpanded_value_placeholders(doc)
        for entry in doc.get("mods") or ():
            if isinstance(entry, Mapping) and isinstance(entry.get("modId"), str):
                val = entry["modId"].strip()
                if "${" in val:
                    has_unexpanded = True
                elif val and val not in mod_ids:
                    mod_ids.append(val)
        for entry in doc.get("mixins") or ():
            if isinstance(entry, Mapping) and isinstance(entry.get("config"), str):
                cfg = entry["config"].strip()
                if cfg and cfg not in mixin_configs:
                    mixin_configs.append(cfg)
    else:
        for line in expanded.splitlines():
            code_part = line.split("#", 1)[0]
            if any(m.group(1) not in _FML_RUNTIME_PLACEHOLDERS for m in _PLACEHOLDER_RE.finditer(code_part)):
                has_unexpanded = True
        for match in re.finditer(r'(?m)^\s*modId\s*=\s*["\']([^"\']+)["\']', expanded):
            val = match.group(1).strip()
            if "${" in val:
                has_unexpanded = True
            elif val and val not in mod_ids:
                mod_ids.append(val)
        for match in re.finditer(r'(?m)^\s*config\s*=\s*["\']([^"\']+)["\']', expanded):
            cfg = match.group(1).strip()
            if cfg and cfg not in mixin_configs:
                mixin_configs.append(cfg)
    if has_unexpanded and fallback_mod_id and "${mod_id}" in raw_text and fallback_mod_id not in mod_ids:
        mod_ids.append(fallback_mod_id)
    return mod_ids, mixin_configs, has_unexpanded


def _is_main_source_file(rel_parts: tuple[str, ...]) -> bool:
    if any(part in {"test", "tests", "gametest", "androidTest"} for part in rel_parts):
        return False
    return "main" in rel_parts


def _is_main_resource_root(rel_parts: tuple[str, ...]) -> bool:
    if any(part in {"test", "tests", "gametest"} for part in rel_parts):
        return False
    if len(rel_parts) >= 2 and rel_parts[-2:] == ("main", "resources"):
        return True
    if len(rel_parts) >= 2 and rel_parts[-2:] == ("generated", "resources"):
        return True
    return len(rel_parts) >= 2 and rel_parts[-2:] == ("main", "templates")


def _record_resource_file(
    rel_inside_res: str,
    raw_bytes: bytes,
    *,
    datapack_entries: dict[str, set[str]],
    legacy_plural_datapack_paths: list[str],
    asset_entries: dict[str, set[str]],
    lang_keys: dict[str, set[str]],
    invalid_json_paths: list[str],
    has_native_gametests: list[bool],
    full_label: str,
    invalid_png_paths: list[str] | None = None,
) -> None:
    parts = PurePosixPath(rel_inside_res).parts
    if rel_inside_res.endswith(".json"):
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
            invalid_json_paths.append(full_label)
    else:
        parsed = None

    if len(parts) >= 3 and parts[0] == "data":
        namespace = parts[1]
        sub_rel = "/".join(parts[2:])
        if sub_rel.startswith("test_instance/") and rel_inside_res.endswith(".json"):
            has_native_gametests[0] = True
        norm_dp = normalize_datapack_path(sub_rel)
        if norm_dp is not None:
            category, stem, is_legacy_plural = norm_dp
            datapack_entries.setdefault(category, set()).add(f"{namespace}:{stem}")
            if is_legacy_plural:
                legacy_plural_datapack_paths.append(full_label)
    elif len(parts) >= 3 and parts[0] == "assets":
        namespace = parts[1]
        sub_rel = "/".join(parts[2:])
        if sub_rel == "lang/en_us.json" and isinstance(parsed, Mapping):
            lang_keys.setdefault(namespace, set()).update(str(k) for k in parsed.keys())
        elif rel_inside_res.lower().endswith(".png") and invalid_png_paths is not None and not _is_valid_png(raw_bytes):
            invalid_png_paths.append(full_label)
        norm_asset = normalize_asset_path(sub_rel)
        if norm_asset is not None:
            category, stem = norm_asset
            asset_entries.setdefault(category, set()).add(f"{namespace}:{stem}")


def extract_tree_manifest(
    tree_root: str | Path,
    *,
    fallback_mod_id: str | None = None,
) -> dict[str, Any]:
    """Extract static registrations, mod descriptors, and resource inventories from a source/worktree directory."""
    root = Path(tree_root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"manifest extraction requires a regular directory: {tree_root}")
    resolved_root = root.resolve()
    props = _load_gradle_properties(resolved_root)

    declared_mod_ids: list[str] = []
    mixin_configs: list[str] = []
    has_neoforge_mods_toml = False
    has_legacy_mods_toml = False
    forbidden_forge_descriptors: list[str] = []
    invalid_json_paths: list[str] = []
    invalid_png_paths: list[str] = []
    by_category: dict[str, set[str]] = {}
    all_entry_names: set[str] = set()
    dynamic_registrations: list[str] = []
    datapack_entries: dict[str, set[str]] = {}
    legacy_plural_datapack_paths: list[str] = []
    asset_entries: dict[str, set[str]] = {}
    lang_keys: dict[str, set[str]] = {}
    has_datagen_providers = False
    has_native_gametests = [False]
    java_kotlin_files = 0
    main_sources: list[tuple[str, str]] = []
    qualified_consts: dict[tuple[str, str], str | None] = {}
    unambiguous_consts: dict[str, str | None] = {}

    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        parent = Path(dirpath)
        rel_dir = parent.relative_to(resolved_root)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _IGNORED_TREE_DIRS and not (parent / d).is_symlink()
        )
        if ".cache" in rel_dir.parts:
            dirnames[:] = []
            continue

        rel_dir_parts = rel_dir.parts
        for fname in sorted(filenames):
            fpath = parent / fname
            if fpath.is_symlink() or not stat.S_ISREG(fpath.lstat().st_mode):
                continue
            rel_posix = (rel_dir / fname).as_posix() if rel_dir_parts else fname
            rel_parts = PurePosixPath(rel_posix).parts
            size = fpath.stat().st_size

            if fname.endswith((".java", ".kt")) and size <= MAX_TEXT_FILE_BYTES:
                text = fpath.read_text(encoding="utf-8", errors="replace")
                if "gametest" in rel_parts or _GAMETEST_HINT_RE.search(text):
                    has_native_gametests[0] = True
                if _is_main_source_file(rel_parts):
                    java_kotlin_files += 1
                    cleaned = _strip_comments(text)
                    if _DATAGEN_HINT_RE.search(cleaned):
                        has_datagen_providers = True
                    main_sources.append((rel_posix, cleaned))
                    file_stem = PurePosixPath(rel_posix).stem
                    for const_match in _CONST_STR_RE.finditer(cleaned):
                        cname = const_match.group("name")
                        cval = const_match.group("val")
                        qkey = (file_stem, cname)
                        if qkey not in qualified_consts:
                            qualified_consts[qkey] = cval
                        elif qualified_consts[qkey] != cval:
                            qualified_consts[qkey] = None
                        if cname not in unambiguous_consts:
                            unambiguous_consts[cname] = cval
                        elif unambiguous_consts[cname] != cval:
                            unambiguous_consts[cname] = None
                continue

            if size > MAX_TEXT_FILE_BYTES:
                continue

            for idx in range(len(rel_parts)):
                prefix = rel_parts[: idx + 1]
                if _is_main_resource_root(prefix) and idx + 1 < len(rel_parts):
                    inside_res = "/".join(rel_parts[idx + 1:])
                    raw = fpath.read_bytes()
                    if inside_res == "META-INF/neoforge.mods.toml":
                        has_neoforge_mods_toml = True
                        ids, mixins, _ = _parse_mods_toml(raw.decode("utf-8", errors="replace"), props, fallback_mod_id)
                        for mid in ids:
                            if mid not in declared_mod_ids:
                                declared_mod_ids.append(mid)
                        for mc in mixins:
                            if mc not in mixin_configs:
                                mixin_configs.append(mc)
                    elif inside_res == "META-INF/mods.toml":
                        has_legacy_mods_toml = True
                        ids, mixins, _ = _parse_mods_toml(raw.decode("utf-8", errors="replace"), props, fallback_mod_id)
                        for mid in ids:
                            if mid not in declared_mod_ids:
                                declared_mod_ids.append(mid)
                        for mc in mixins:
                            if mc not in mixin_configs:
                                mixin_configs.append(mc)
                    elif inside_res.startswith(("data/", "assets/")):
                        _record_resource_file(
                            inside_res,
                            raw,
                            datapack_entries=datapack_entries,
                            legacy_plural_datapack_paths=legacy_plural_datapack_paths,
                            asset_entries=asset_entries,
                            lang_keys=lang_keys,
                            invalid_json_paths=invalid_json_paths,
                            has_native_gametests=has_native_gametests,
                            full_label=rel_posix,
                            invalid_png_paths=invalid_png_paths,
                        )
                    elif fname.endswith(".mixins.json"):
                        try:
                            text = raw.decode("utf-8")
                            json.loads(text)
                            if _FORBIDDEN_FORGE_RE.search(text):
                                forbidden_forge_descriptors.append(rel_posix)
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            invalid_json_paths.append(rel_posix)
                    break

    for rel_posix, cleaned in main_sources:
        file_stem = PurePosixPath(rel_posix).stem
        receivers: dict[str, str] = {}
        for pattern in (_DEFERRED_DECL_RE, _KOTLIN_DEFERRED_DECL_RE):
            for m in pattern.finditer(cleaned):
                gd = m.groupdict()
                var_name = gd["var"]
                subhelper = gd.get("subhelper") or gd.get("subhelper2")
                factory = gd.get("factory") or gd.get("factory2") or ""
                receivers[var_name] = _infer_registry_kind(
                    subhelper,
                    factory,
                    gd["args"],
                    var_name,
                    type_arg=gd.get("type_arg"),
                )
        if not receivers:
            continue
        for call in _REGISTER_CALL_RE.finditer(cleaned):
            var_name = call.group("var")
            if var_name not in receivers:
                continue
            if call.group("method") == "register" and call.group("delim") == ")":
                # 1-arg DeferredRegister.register(IEventBus) binds the register to the mod bus, not a game entry.
                continue
            first_arg = call.group("first_arg").strip()
            kind = _infer_call_kind(receivers[var_name], call.group("method"))
            lit = _LITERAL_STR_RE.match(first_arg)
            entry_name: str | None = lit.group(1) if lit else None
            if entry_name is None:
                const_ref = _CONST_REF_RE.match(first_arg)
                if const_ref:
                    qual = const_ref.group("qual")
                    cname = const_ref.group("name")
                    lookup_stem = qual if (qual and qual != "this") else file_stem
                    entry_name = qualified_consts.get((lookup_stem, cname))
                    if entry_name is None:
                        entry_name = unambiguous_consts.get(cname)
            if entry_name:
                by_category.setdefault(kind, set()).add(entry_name)
                all_entry_names.add(entry_name)
            else:
                dynamic_registrations.append(f"{var_name}.{call.group('method')}@{rel_posix}")

    return {
        "schema_version": 1,
        "kind": "tree_manifest",
        "declared_mod_ids": declared_mod_ids,
        "mixin_configs": mixin_configs,
        "has_neoforge_mods_toml": has_neoforge_mods_toml,
        "has_legacy_mods_toml": has_legacy_mods_toml,
        "forbidden_forge_descriptors": sorted(set(forbidden_forge_descriptors)),
        "invalid_json_paths": sorted(invalid_json_paths),
        "invalid_png_paths": sorted(invalid_png_paths),
        "java_kotlin_files": java_kotlin_files,
        "has_datagen_providers": has_datagen_providers,
        "has_native_gametests": has_native_gametests[0],
        "static_registrations": {
            "by_category": {k: sorted(v) for k, v in sorted(by_category.items())},
            "all_entry_names": sorted(all_entry_names),
            "dynamic_registrations": sorted(dict.fromkeys(dynamic_registrations)),
        },
        "datapack_entries": {k: sorted(v) for k, v in sorted(datapack_entries.items())},
        "legacy_plural_datapack_paths": sorted(legacy_plural_datapack_paths),
        "asset_entries": {k: sorted(v) for k, v in sorted(asset_entries.items())},
        "lang_keys": {k: sorted(v) for k, v in sorted(lang_keys.items())},
    }


def extract_jar_manifest(
    jar_path: str | Path,
    *,
    fallback_mod_id: str | None = None,
) -> dict[str, Any]:
    """Extract structural mod descriptor, class count, and resource inventory from a built JAR."""
    path = Path(jar_path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"packaged JAR is missing or unsafe: {jar_path}")

    declared_mod_ids: list[str] = []
    mixin_configs: list[str] = []
    has_neoforge_mods_toml = False
    has_legacy_mods_toml = False
    forbidden_forge_descriptors: list[str] = []
    invalid_json_entries: list[str] = []
    invalid_png_entries: list[str] = []
    unexpanded_toml_placeholders: list[str] = []
    datapack_entries: dict[str, set[str]] = {}
    legacy_plural_datapack_paths: list[str] = []
    asset_entries: dict[str, set[str]] = {}
    lang_keys: dict[str, set[str]] = {}
    has_native_gametests = [False]
    class_count = 0
    parsed_classes: list[dict[str, Any]] = []
    server_mixin_classes: set[str] = set()
    client_mixin_classes: set[str] = set()
    referenced_textures: set[str] = set()

    try:
        with ZipFile(path) as archive:
            seen: set[str] = set()
            total_size = 0
            for info in archive.infolist():
                entry_path = PurePosixPath(info.filename)
                if (
                    entry_path.is_absolute()
                    or ".." in entry_path.parts
                    or "\\" in info.filename
                    or info.filename in seen
                    or stat.S_ISLNK(info.external_attr >> 16)
                ):
                    raise ValueError(f"unsafe or duplicate JAR entry: {info.filename}")
                seen.add(info.filename)
                if info.is_dir():
                    continue
                total_size += info.file_size
                if total_size > MAX_JAR_EXPANDED_BYTES:
                    raise ValueError("packaged JAR exceeds expanded size limit")

                if info.filename.endswith(".class"):
                    class_count += 1
                    if (
                        info.file_size <= MAX_TEXT_FILE_BYTES
                        and not info.filename.startswith("META-INF/")
                        and not info.filename.endswith(("/module-info.class", "/package-info.class"))
                        and info.filename not in {"module-info.class", "package-info.class"}
                    ):
                        parsed_cls = _parse_class_bytecode(archive.read(info))
                        if parsed_cls is not None:
                            parsed_classes.append(parsed_cls)
                            for s in parsed_cls["cp_strings"]:
                                m = _EXPLICIT_MOD_TEXTURE_RE.match(s)
                                if m:
                                    referenced_textures.add(f"{m.group(1)}:{m.group(2)}")
                    continue

                if info.file_size > MAX_TEXT_FILE_BYTES:
                    continue

                if info.filename == "META-INF/neoforge.mods.toml":
                    has_neoforge_mods_toml = True
                    text = archive.read(info).decode("utf-8", errors="replace")
                    if _FORBIDDEN_FORGE_RE.search(text):
                        forbidden_forge_descriptors.append(info.filename)
                    ids, mixins, unexpanded = _parse_mods_toml(text, {}, fallback_mod_id=None)
                    if unexpanded:
                        unexpanded_toml_placeholders.append(info.filename)
                    for mid in ids:
                        if mid not in declared_mod_ids:
                            declared_mod_ids.append(mid)
                    for mc in mixins:
                        if mc not in mixin_configs:
                            mixin_configs.append(mc)
                elif info.filename == "META-INF/mods.toml":
                    has_legacy_mods_toml = True
                    text = archive.read(info).decode("utf-8", errors="replace")
                    if _FORBIDDEN_FORGE_RE.search(text):
                        forbidden_forge_descriptors.append(info.filename)
                elif info.filename.startswith(("data/", "assets/")):
                    _record_resource_file(
                        info.filename,
                        archive.read(info),
                        datapack_entries=datapack_entries,
                        legacy_plural_datapack_paths=legacy_plural_datapack_paths,
                        asset_entries=asset_entries,
                        lang_keys=lang_keys,
                        invalid_json_paths=invalid_json_entries,
                        has_native_gametests=has_native_gametests,
                        full_label=info.filename,
                        invalid_png_paths=invalid_png_entries,
                    )
                elif info.filename.endswith(".json") and not info.filename.startswith("META-INF/jarjar/"):
                    raw = archive.read(info)
                    try:
                        text = raw.decode("utf-8")
                        json.loads(text)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        invalid_json_entries.append(info.filename)
            declared = {name.lstrip("/") for name in mixin_configs}
            files = {name for name in seen if not name.endswith("/")}
            missing_mixin_configs = sorted(declared - files)
            for name in sorted((declared & files) | {n for n in files if n.endswith(".mixins.json")}):
                if archive.getinfo(name).file_size > MAX_TEXT_FILE_BYTES:
                    invalid_json_entries.append(name)
                    continue
                try:
                    text = archive.read(name).decode("utf-8")
                    parsed_json = json.loads(text)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    invalid_json_entries.append(name)
                    continue
                if _FORBIDDEN_FORGE_RE.search(text):
                    forbidden_forge_descriptors.append(name)
                if isinstance(parsed_json, Mapping):
                    pkg = str(parsed_json.get("package") or "").strip().strip(".").replace(".", "/")
                    for arr_key, bucket in (
                        ("mixins", server_mixin_classes),
                        ("server", server_mixin_classes),
                        ("client", client_mixin_classes),
                    ):
                        for item in parsed_json.get(arr_key) or ():
                            if isinstance(item, str) and item.strip():
                                rel_cls = item.strip().replace(".", "/")
                                bucket.add(f"{pkg}/{rel_cls}" if pkg else rel_cls)
    except BadZipFile as exc:
        raise ValueError(f"invalid packaged JAR archive: {jar_path}") from exc

    if not declared_mod_ids and fallback_mod_id and unexpanded_toml_placeholders:
        # Leave declared_mod_ids empty so alignment flags unexpanded template modId.
        pass

    client_side_leaks = _analyze_jar_client_leaks(
        parsed_classes,
        server_mixin_classes,
        client_mixin_classes,
    )

    return {
        "schema_version": 1,
        "kind": "jar_manifest",
        "jar_name": path.name,
        "class_count": class_count,
        "declared_mod_ids": declared_mod_ids,
        "mixin_configs": mixin_configs,
        "missing_mixin_configs": missing_mixin_configs,
        "has_neoforge_mods_toml": has_neoforge_mods_toml,
        "has_legacy_mods_toml": has_legacy_mods_toml,
        "unexpanded_toml_placeholders": sorted(unexpanded_toml_placeholders),
        "forbidden_forge_descriptors": sorted(set(forbidden_forge_descriptors)),
        "invalid_json_entries": sorted(set(invalid_json_entries)),
        "invalid_png_entries": sorted(invalid_png_entries),
        "client_side_leaks": client_side_leaks,
        "referenced_mod_textures": sorted(referenced_textures),
        "has_native_gametests": has_native_gametests[0],
        "datapack_entries": {k: sorted(v) for k, v in sorted(datapack_entries.items())},
        "legacy_plural_datapack_paths": sorted(legacy_plural_datapack_paths),
        "asset_entries": {k: sorted(v) for k, v in sorted(asset_entries.items())},
        "lang_keys": {k: sorted(v) for k, v in sorted(lang_keys.items())},
    }


def _runtime_entry_sets(
    runtime_registries: Mapping[str, Sequence[str]] | None,
    allowed_namespaces: set[str],
) -> tuple[dict[str, set[str]], set[str]]:
    by_category: dict[str, set[str]] = {}
    all_paths: set[str] = set()
    if not isinstance(runtime_registries, Mapping):
        return by_category, all_paths
    reg_alias = {
        "minecraft:block": "block",
        "block": "block",
        "minecraft:item": "item",
        "item": "item",
        "minecraft:block_entity_type": "block_entity_type",
        "block_entity_type": "block_entity_type",
        "minecraft:entity_type": "entity_type",
        "entity_type": "entity_type",
        "minecraft:menu": "menu",
        "menu": "menu",
        "minecraft:creative_mode_tab": "creative_mode_tab",
        "creative_mode_tab": "creative_mode_tab",
    }
    for reg_key, entries in runtime_registries.items():
        if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
            continue
        cat = reg_alias.get(str(reg_key))
        bucket = by_category.setdefault(cat, set()) if cat else None
        for raw_entry in entries:
            if not isinstance(raw_entry, str) or not raw_entry:
                continue
            if ":" in raw_entry:
                ns, path = raw_entry.split(":", 1)
                if allowed_namespaces and ns not in allowed_namespaces:
                    continue
            else:
                path = raw_entry
            if bucket is not None:
                bucket.add(path)
            all_paths.add(path)
    return by_category, all_paths


def align_manifests(
    source_manifest: Mapping[str, Any] | None,
    target_manifest: Mapping[str, Any] | None,
    jar_manifest: Mapping[str, Any],
    *,
    mod_id: str | None = None,
    target_minecraft: str | None = None,
    runtime_registries: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Compare structural source, target, JAR, and optional runtime registry inventories."""
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    singular = target_uses_singular_datapacks(target_minecraft)
    jar_mod_ids = list(jar_manifest.get("declared_mod_ids") or ())
    if not mod_id:
        candidate_ids = (
            list((source_manifest or {}).get("declared_mod_ids") or ())
            or jar_mod_ids
            or list((target_manifest or {}).get("declared_mod_ids") or ())
        )
        mod_id = str(candidate_ids[0]) if candidate_ids else ""

    def add_violation(code: str, detail: str, *, items: Sequence[str] = ()) -> None:
        row: dict[str, Any] = {"code": code, "detail": detail}
        if items:
            row["items"] = list(items)[:64]
            if len(items) > 64:
                row["total_count"] = len(items)
        violations.append(row)

    def add_warning(code: str, detail: str, *, items: Sequence[str] = ()) -> None:
        row: dict[str, Any] = {"code": code, "detail": detail}
        if items:
            row["items"] = list(items)[:64]
        warnings.append(row)

    if missing := jar_manifest.get("missing_mixin_configs"):
        add_violation("missing_mixin_config", "Missing declared Mixin configuration: " + ", ".join(missing[:64]), items=missing)

    if int(jar_manifest.get("class_count") or 0) <= 0:
        add_violation("empty_jar_classes", "Packaged target JAR contains no compiled .class files.")

    if singular and not jar_manifest.get("has_neoforge_mods_toml"):
        add_violation(
            "missing_neoforge_mods_toml",
            f"Target Minecraft {target_minecraft} requires META-INF/neoforge.mods.toml in the packaged JAR.",
        )

    if jar_manifest.get("unexpanded_toml_placeholders"):
        add_violation(
            "unexpanded_mods_toml_placeholder",
            "Packaged META-INF/neoforge.mods.toml retains unexpanded ${...} template placeholders.",
            items=jar_manifest["unexpanded_toml_placeholders"],
        )

    jar_mod_ids = list(jar_manifest.get("declared_mod_ids") or ())
    if mod_id and mod_id not in jar_mod_ids:
        add_violation(
            "mod_id_missing_in_jar",
            f"Requested mod_id {mod_id!r} was not found in packaged mod descriptor ({jar_mod_ids}).",
        )

    if jar_manifest.get("forbidden_forge_descriptors"):
        add_violation(
            "forge_descriptor_remnant_in_jar",
            "Packaged descriptors or mixin configs still reference net.minecraftforge.",
            items=jar_manifest["forbidden_forge_descriptors"],
        )

    if jar_manifest.get("client_side_leaks"):
        add_violation(
            "dedicated_server_client_leak",
            "Server-loaded or common mod classes reference client-only Minecraft/NeoForge classes that crash Dedicated Server.",
            items=jar_manifest["client_side_leaks"],
        )

    invalid_json = sorted({
        *(target_manifest.get("invalid_json_paths") or () if isinstance(target_manifest, Mapping) else ()),
        *(jar_manifest.get("invalid_json_entries") or ()),
    })
    if invalid_json:
        add_violation(
            "malformed_resource_json",
            "Target workspace or packaged JAR contains syntactically invalid JSON resources.",
            items=invalid_json,
        )

    invalid_png = sorted({
        *(target_manifest.get("invalid_png_paths") or () if isinstance(target_manifest, Mapping) else ()),
        *(jar_manifest.get("invalid_png_entries") or ()),
    })
    if invalid_png:
        add_violation(
            "corrupt_or_empty_png_texture",
            "Target workspace or packaged JAR contains invalid or zero-dimension PNG textures.",
            items=invalid_png,
        )

    if singular and jar_manifest.get("legacy_plural_datapack_paths"):
        add_violation(
            "unmigrated_legacy_datapack_directory",
            f"Target Minecraft {target_minecraft} requires singular datapack directory names in the packaged JAR.",
            items=jar_manifest["legacy_plural_datapack_paths"],
        )

    src_namespaces = {x for x in set((source_manifest or {}).get("declared_mod_ids") or ()) | {mod_id} if x}
    tgt_namespaces = {x for x in set(jar_mod_ids) | set((target_manifest or {}).get("declared_mod_ids") or ()) | {mod_id} if x}
    runtime_by_cat, runtime_all_paths = _runtime_entry_sets(runtime_registries, tgt_namespaces)

    src_regs = (source_manifest or {}).get("static_registrations") or {}
    tgt_regs = (target_manifest or {}).get("static_registrations") or {}
    src_all_entries = set(src_regs.get("all_entry_names") or ())
    tgt_all_entries = set(tgt_regs.get("all_entry_names") or ())

    if src_all_entries and target_manifest is not None:
        missing_static = sorted(
            name for name in src_all_entries
            if name not in tgt_all_entries and name not in runtime_all_paths
        )
        if missing_static:
            add_violation(
                "missing_static_registration",
                "Source literal registrations are missing from target static DeferredRegister declarations.",
                items=missing_static,
            )

    if src_regs and runtime_registries is not None:
        src_by_cat = src_regs.get("by_category") or {}
        for cat in ("block", "item", "block_entity_type", "entity_type", "menu", "creative_mode_tab"):
            expected = set(src_by_cat.get(cat) or ())
            observed = runtime_by_cat.get(cat, set())
            missing_rt = sorted(name for name in expected if name not in observed)
            if missing_rt:
                add_violation(
                    "missing_runtime_registry_entry",
                    f"Source {cat} registrations were not observed in live NeoForge BuiltInRegistries.",
                    items=[f"{cat}:{name}" for name in missing_rt],
                )

    def _filtered_ns_entries(raw_map: Mapping[str, Any] | None) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for cat, entries in (raw_map or {}).items():
            for entry in entries or ():
                if ":" in entry:
                    ns, _ = entry.split(":", 1)
                    if ns in src_namespaces:
                        out.setdefault(cat, set()).add(entry)
        return out

    src_dp = _filtered_ns_entries((source_manifest or {}).get("datapack_entries"))
    jar_dp = _filtered_ns_entries(jar_manifest.get("datapack_entries"))
    missing_dp = sorted(
        f"data/{cat}/{entry}"
        for cat, entries in src_dp.items()
        for entry in entries
        if entry not in jar_dp.get(cat, set())
    )
    if missing_dp:
        add_violation(
            "missing_datapack_resource",
            "Source mod datapack entries are missing from the packaged target JAR.",
            items=missing_dp,
        )

    src_assets = _filtered_ns_entries((source_manifest or {}).get("asset_entries"))
    jar_assets = _filtered_ns_entries(jar_manifest.get("asset_entries"))
    missing_assets = sorted(
        f"assets/{cat}/{entry}"
        for cat in ("blockstates", "item_definitions")
        for entry in src_assets.get(cat, set())
        if entry not in jar_assets.get(cat, set())
    )
    if missing_assets:
        add_violation(
            "missing_asset_definition",
            "Source mod blockstate or item model/client-item definitions are missing from the packaged target JAR.",
            items=missing_assets,
        )

    jar_textures = set((jar_manifest.get("asset_entries") or {}).get("textures") or ())
    missing_textures = sorted(
        entry
        for entry in (jar_manifest.get("referenced_mod_textures") or ())
        if isinstance(entry, str) and ":" in entry and entry.split(":", 1)[0] in tgt_namespaces and entry not in jar_textures
    )
    if missing_textures:
        add_violation(
            "missing_referenced_texture",
            "Compiled classes reference mod texture PNG paths that are absent from packaged JAR assets.",
            items=missing_textures,
        )

    dyn = sorted({
        *(src_regs.get("dynamic_registrations") or ()),
        *(tgt_regs.get("dynamic_registrations") or ()),
    })
    if dyn:
        add_warning(
            "dynamic_registrations_observed",
            "Dynamic non-literal registrations detected; rely on live NeoForge runtime probe registry dump for completeness.",
            items=dyn,
        )

    src_lang = set(((source_manifest or {}).get("lang_keys") or {}).get(mod_id) or ())
    jar_lang = set((jar_manifest.get("lang_keys") or {}).get(mod_id) or ())
    missing_lang = sorted(src_lang - jar_lang)
    if missing_lang:
        add_warning(
            "missing_en_us_lang_keys",
            "Some en_us.json translation keys from source are absent in the packaged JAR.",
            items=missing_lang,
        )

    return {
        "schema_version": 1,
        "status": "passed" if not violations else "failed",
        "mod_id": mod_id,
        "target_minecraft": target_minecraft,
        "singular_datapacks": singular,
        "runtime_registries_checked": runtime_registries is not None,
        "summary": {
            "jar_class_count": int(jar_manifest.get("class_count") or 0),
            "declared_mod_ids": jar_mod_ids,
            "source_literal_registrations": len(src_all_entries),
            "target_literal_registrations": len(tgt_all_entries) if target_manifest is not None else None,
            "source_datapack_count": sum(len(v) for v in src_dp.values()),
            "jar_datapack_count": sum(len(v) for v in jar_dp.values()),
            "violation_count": len(violations),
            "warning_count": len(warnings),
        },
        "violations": violations,
        "errors": [f"{row['code']}: {row['detail']}" for row in violations],
        "warnings": warnings,
    }
