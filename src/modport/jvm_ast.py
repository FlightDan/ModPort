"""Tree-sitter AST extraction for Java and Kotlin migration sources."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Callable

from tree_sitter import Language, Node, Parser
import tree_sitter_java as tsjava
import tree_sitter_kotlin as tskotlin

JAVA_LANGUAGE = Language(tsjava.language())
KOTLIN_LANGUAGE = Language(tskotlin.language())

_RESOURCE_ID_RE = re.compile(r"^[a-z0-9_./-]+$")
_REGISTER_METHODS = frozenset({
    "register",
    "registerSimpleBlock",
    "registerSimpleItem",
    "registerSimpleBlockItem",
    "registerBlock",
    "registerItem",
})
_SUBHELPERS = frozenset({"Blocks", "Items", "DataComponents", "Entities"})
_HOLDER_WRAPPERS = frozenset({
    "DeferredHolder",
    "DeferredBlock",
    "DeferredItem",
    "RegistryObject",
    "RegistryEntry",
    "RegistrySupplier",
    "Holder",
})
_NON_DOMAIN_TYPES = frozenset({
    "String",
    "CharSequence",
    "Object",
    "Boolean",
    "boolean",
    "Byte",
    "byte",
    "Short",
    "short",
    "Integer",
    "int",
    "Long",
    "long",
    "Float",
    "float",
    "Double",
    "double",
    "Character",
    "char",
    "Logger",
    "Pattern",
    "Gson",
    "Random",
    "RandomSource",
})
_UPPER_SNAKE_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


@dataclass(frozen=True, slots=True)
class DeferredDecl:
    var_name: str
    subhelper: str | None
    factory: str
    arg_identifiers: tuple[str, ...]
    type_arg: str | None


@dataclass(frozen=True, slots=True)
class RegisterCall:
    var_name: str
    method: str
    arg_count: int
    literal_arg: str | None
    const_ref: tuple[str | None, str] | None
    recv_qualifier: str | None = None


@dataclass(frozen=True, slots=True)
class DirectRegisterCall:
    registry_token: str
    literal_id: str | None
    const_ref: tuple[str | None, str] | None


@dataclass(frozen=True, slots=True)
class HolderRegistrationDecl:
    holder_type: str
    type_args: tuple[str, ...]
    literal_id: str | None
    const_ref: tuple[str | None, str] | None


@dataclass(frozen=True, slots=True)
class DomainObjectDecl:
    field_id: str | None
    literal_id: str | None
    const_ref: tuple[str | None, str] | None


@dataclass(frozen=True, slots=True)
class JvmSourceFacts:
    has_gametest_hint: bool
    has_datagen_hint: bool
    string_constants: tuple[tuple[str, str], ...]
    deferred_decls: tuple[DeferredDecl, ...]
    register_calls: tuple[RegisterCall, ...]
    direct_registrations: tuple[DirectRegisterCall, ...] = ()
    holder_registrations: tuple[HolderRegistrationDecl, ...] = ()
    domain_declarations: tuple[DomainObjectDecl, ...] = ()


def _byte_to_char_mapper(source: str, raw: bytes) -> Callable[[int], int]:
    if len(raw) == len(source):
        return lambda b: b
    byte_to_char = [0] * (len(raw) + 1)
    b_pos = 0
    for c_idx, ch in enumerate(source):
        byte_to_char[b_pos] = c_idx
        b_pos += len(ch.encode("utf-8"))
    byte_to_char[len(raw)] = len(source)
    return lambda b: byte_to_char[b]


def _slice(raw: bytes, node: Node) -> str:
    return raw[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def java_import_spans(source: str) -> list[tuple[str, int, int]]:
    """Extract non-wildcard Java ``import`` qualified-name character spans via Tree-sitter."""
    raw = source.encode("utf-8")
    tree = Parser(JAVA_LANGUAGE).parse(raw)
    to_char = _byte_to_char_mapper(source, raw)
    spans: list[tuple[str, int, int]] = []
    for node in tree.root_node.children:
        if node.type != "import_declaration" or node.has_error:
            continue
        if any(c.type == "asterisk" for c in node.children):
            continue
        target = next((c for c in node.children if c.type in {"scoped_identifier", "identifier"}), None)
        if target is None or target.has_error:
            continue
        start_c, end_c = to_char(target.start_byte), to_char(target.end_byte)
        imported = source[start_c:end_c]
        if "." in imported and not any(ch.isspace() for ch in imported):
            spans.append((imported, start_c, end_c))
    return spans


def _unquote_java_string(raw: bytes, node: Node) -> str | None:
    if node.type != "string_literal":
        return None
    text = _slice(raw, node).strip()
    if text.startswith('"""') or len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return None
    inner = text[1:-1]
    return inner if _RESOURCE_ID_RE.fullmatch(inner) else None


def _unquote_kotlin_string(raw: bytes, node: Node) -> str | None:
    if node.type != "string_literal":
        return None
    if any(c.type in {"interpolated_identifier", "interpolated_expression"} for c in node.children):
        return None
    text = _slice(raw, node).strip()
    if text.startswith('"""') or len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return None
    inner = text[1:-1]
    return inner if _RESOURCE_ID_RE.fullmatch(inner) else None


def _infer_prefix_subhelper(type_name: str) -> str | None:
    lower = type_name.lower()
    if lower.startswith("block") and "entity" not in lower:
        return "Blocks"
    if lower.startswith("item"):
        return "Items"
    if lower.startswith("datacomponent"):
        return "DataComponents"
    if lower.startswith("entity"):
        return "Entities"
    return None


def _match_deferred_chain(parts: list[str]) -> tuple[bool, str | None]:
    if not parts:
        return False, None
    last = parts[-1]
    if last in {"DeferredRegister", "DependentDeferredRegister"}:
        return True, None
    if len(parts) >= 2 and parts[-2] in {"DeferredRegister", "DependentDeferredRegister"} and last in _SUBHELPERS:
        return True, last
    if last.endswith(("DeferredRegister", "Registrar")) and len(last) > len("Registrar"):
        return True, _infer_prefix_subhelper(last)
    return False, None


def _java_type_chain(raw: bytes, node: Node | None) -> list[str]:
    if node is None:
        return []
    ntype = node.type
    if ntype in {"type_identifier", "identifier"}:
        return [_slice(raw, node).strip()]
    if ntype == "generic_type":
        base = next((c for c in node.named_children if c.type != "type_arguments"), None)
        return _java_type_chain(raw, base)
    if ntype in {"scoped_type_identifier", "scoped_identifier"}:
        parts: list[str] = []
        for child in node.named_children:
            parts.extend(_java_type_chain(raw, child))
        return parts
    if ntype == "field_access":
        parts = _java_type_chain(raw, node.child_by_field_name("object"))
        fld = node.child_by_field_name("field")
        if fld is not None:
            parts.append(_slice(raw, fld).strip())
        return parts
    return []


def _java_outer_type_name(raw: bytes, node: Node | None) -> str | None:
    chain = _java_type_chain(raw, node)
    return chain[-1] if chain else None


def _java_parse_deferred_type(raw: bytes, type_node: Node | None) -> tuple[bool, str | None, str | None]:
    if type_node is None:
        return False, None, None
    base = type_node
    type_arg: str | None = None
    if type_node.type == "generic_type":
        base = next((c for c in type_node.named_children if c.type != "type_arguments"), None)
        targs = next((c for c in type_node.children if c.type == "type_arguments"), None)
        if targs is not None and targs.named_children:
            type_arg = _java_outer_type_name(raw, targs.named_children[0])
    is_def, sub = _match_deferred_chain(_java_type_chain(raw, base))
    return is_def, sub, type_arg


def _collect_ast_identifiers(
    raw: bytes,
    root: Node | None,
    *,
    skip_types: frozenset[str],
    ident_types: frozenset[str],
) -> tuple[str, ...]:
    if root is None:
        return ()
    found: list[str] = []
    stack: list[Node] = [root]
    while stack:
        cur = stack.pop()
        if cur.type in skip_types:
            continue
        if cur.type in ident_types:
            found.append(_slice(raw, cur).strip())
            continue
        stack.extend(reversed(cur.children))
    return tuple(found)


def _kotlin_user_type_chain(raw: bytes, node: Node | None) -> list[str]:
    if node is None:
        return []
    if node.type == "nullable_type":
        inner = next((c for c in node.named_children if c.type == "user_type"), None)
        return _kotlin_user_type_chain(raw, inner)
    if node.type == "identifier":
        return [_slice(raw, node).strip()]
    if node.type == "user_type":
        parts: list[str] = []
        for child in node.named_children:
            if child.type == "type_arguments":
                continue
            parts.extend(_kotlin_user_type_chain(raw, child))
        return parts
    return []


def _kotlin_parse_deferred_type(raw: bytes, type_node: Node | None) -> tuple[bool, str | None, str | None]:
    if type_node is None:
        return False, None, None
    utype = type_node
    if utype.type == "nullable_type":
        utype = next((c for c in utype.named_children if c.type == "user_type"), None)
    if utype is None or utype.type != "user_type":
        return False, None, None
    is_def, sub = _match_deferred_chain(_kotlin_user_type_chain(raw, utype))
    type_arg: str | None = None
    targs = next((c for c in utype.children if c.type == "type_arguments"), None)
    if targs is not None:
        proj = next((c for c in targs.named_children if c.type == "type_projection"), None)
        if proj is not None:
            arg_utype = next((c for c in proj.named_children if c.type in {"user_type", "nullable_type"}), None)
            arg_chain = _kotlin_user_type_chain(raw, arg_utype)
            if arg_chain:
                type_arg = arg_chain[-1]
    return is_def, sub, type_arg


def _kotlin_nav_chain(raw: bytes, node: Node | None) -> list[str]:
    if node is None:
        return []
    if node.type == "identifier":
        return [_slice(raw, node).strip()]
    if node.type == "navigation_expression":
        parts: list[str] = []
        for child in node.named_children:
            parts.extend(_kotlin_nav_chain(raw, child))
        return parts
    return []


def _extract_id_path_from_literal(text: str) -> str | None:
    if ":" in text:
        _ns, path = text.split(":", 1)
        return path if _RESOURCE_ID_RE.fullmatch(path) else None
    return text if _RESOURCE_ID_RE.fullmatch(text) else None


def _unquote_any_java_id_string(raw: bytes, node: Node) -> str | None:
    if node.type != "string_literal":
        return None
    text = _slice(raw, node).strip()
    if text.startswith('"""') or len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return None
    return _extract_id_path_from_literal(text[1:-1])


def _unquote_any_kotlin_id_string(raw: bytes, node: Node) -> str | None:
    if node.type != "string_literal":
        return None
    if any(c.type in {"interpolated_identifier", "interpolated_expression"} for c in node.children):
        return None
    text = _slice(raw, node).strip()
    if text.startswith('"""') or len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return None
    return _extract_id_path_from_literal(text[1:-1])


def _java_parse_generic_type_args(raw: bytes, type_node: Node | None) -> tuple[str, ...]:
    if type_node is None or type_node.type != "generic_type":
        return ()
    targs = next((c for c in type_node.children if c.type == "type_arguments"), None)
    if targs is None:
        return ()
    out: list[str] = []
    for child in targs.named_children:
        name = _java_outer_type_name(raw, child)
        if name:
            out.append(name)
    return tuple(out)


def _kotlin_parse_generic_type_args(raw: bytes, type_node: Node | None) -> tuple[str, ...]:
    if type_node is None:
        return ()
    utype = type_node
    if utype.type == "nullable_type":
        utype = next((c for c in utype.named_children if c.type == "user_type"), None)
    if utype is None or utype.type != "user_type":
        return ()
    targs = next((c for c in utype.children if c.type == "type_arguments"), None)
    if targs is None:
        return ()
    out: list[str] = []
    for proj in targs.named_children:
        if proj.type != "type_projection":
            continue
        arg_utype = next((c for c in proj.named_children if c.type in {"user_type", "nullable_type"}), None)
        arg_chain = _kotlin_user_type_chain(raw, arg_utype)
        if arg_chain:
            out.append(arg_chain[-1])
    return tuple(out)


def _normalized_const_field_id(var_name: str) -> str | None:
    if not var_name or not _UPPER_SNAKE_RE.fullmatch(var_name):
        return None
    lower = var_name.lower()
    return lower if _RESOURCE_ID_RE.fullmatch(lower) else None


def _parse_java_first_arg(raw: bytes, arg_node: Node) -> tuple[str | None, tuple[str | None, str] | None]:
    lit = _unquote_java_string(raw, arg_node)
    if lit is not None:
        return lit, None
    if arg_node.type == "identifier":
        return None, (None, _slice(raw, arg_node).strip())
    if arg_node.type == "field_access":
        obj = arg_node.child_by_field_name("object")
        fld = arg_node.child_by_field_name("field")
        if obj is not None and fld is not None and obj.type in {"identifier", "this"}:
            return None, (_slice(raw, obj).strip(), _slice(raw, fld).strip())
    if arg_node.type in {"method_invocation", "object_creation_expression"}:
        return _parse_java_id_expr(raw, arg_node)
    return None, None


def _parse_java_id_expr(raw: bytes, expr_node: Node | None) -> tuple[str | None, tuple[str | None, str] | None]:
    if expr_node is None:
        return None, None
    lit = _unquote_any_java_id_string(raw, expr_node)
    if lit is not None:
        return lit, None
    if expr_node.type == "identifier":
        return None, (None, _slice(raw, expr_node).strip())
    if expr_node.type == "field_access":
        obj = expr_node.child_by_field_name("object")
        fld = expr_node.child_by_field_name("field")
        if obj is not None and fld is not None and obj.type in {"identifier", "this"}:
            return None, (_slice(raw, obj).strip(), _slice(raw, fld).strip())
    if expr_node.type in {"method_invocation", "object_creation_expression"}:
        args_node = expr_node.child_by_field_name("arguments")
        if args_node is not None and args_node.named_children:
            last_arg = args_node.named_children[-1]
            lit_last = _unquote_any_java_id_string(raw, last_arg)
            if lit_last is not None:
                return lit_last, None
            if len(args_node.named_children) == 1:
                return _parse_java_first_arg(raw, last_arg)
    return None, None


def _parse_kotlin_id_expr(raw: bytes, expr: Node | None) -> tuple[str | None, tuple[str | None, str] | None]:
    if expr is None:
        return None, None
    lit = _unquote_any_kotlin_id_string(raw, expr)
    if lit is not None:
        return lit, None
    if expr.type == "identifier":
        return None, (None, _slice(raw, expr).strip())
    if expr.type == "navigation_expression" and len(expr.named_children) == 2:
        lhs, rhs = expr.named_children
        if lhs.type in {"identifier", "this_expression"} and rhs.type == "identifier":
            return None, (_slice(raw, lhs).strip(), _slice(raw, rhs).strip())
    if expr.type == "call_expression":
        unpacked = _unpack_kotlin_call(raw, expr)
        if unpacked and unpacked[1]:
            last_v = unpacked[1][-1]
            last_e = last_v.named_children[-1] if last_v.named_children else None
            if last_e is not None:
                lit_last = _unquote_any_kotlin_id_string(raw, last_e)
                if lit_last is not None:
                    return lit_last, None
                if len(unpacked[1]) == 1:
                    return _parse_kotlin_id_expr(raw, last_e)
    return None, None


def _parse_kotlin_first_arg(raw: bytes, val_arg_node: Node) -> tuple[str | None, tuple[str | None, str] | None]:
    expr = next((c for c in val_arg_node.named_children if c.type != "identifier" or len(val_arg_node.named_children) == 1), None)
    if val_arg_node.named_children:
        # If named argument `name = expr`, take last named child
        expr = val_arg_node.named_children[-1]
    if expr is None:
        return None, None
    lit = _unquote_kotlin_string(raw, expr)
    if lit is not None:
        return lit, None
    if expr.type == "identifier":
        return None, (None, _slice(raw, expr).strip())
    if expr.type == "navigation_expression" and len(expr.named_children) == 2:
        lhs, rhs = expr.named_children
        if lhs.type in {"identifier", "this_expression"} and rhs.type == "identifier":
            return None, (_slice(raw, lhs).strip(), _slice(raw, rhs).strip())
    if expr.type == "call_expression":
        return _parse_kotlin_id_expr(raw, expr)
    return None, None


def _extract_java_call_id(raw: bytes, val_node: Node) -> tuple[str | None, tuple[str | None, str] | None]:
    if val_node.type not in {"method_invocation", "object_creation_expression"}:
        return None, None
    args_node = val_node.child_by_field_name("arguments")
    if args_node is None or not args_node.named_children:
        return None, None
    arg_exprs = args_node.named_children
    lit, cref = _parse_java_first_arg(raw, arg_exprs[0])
    if lit is not None or cref is not None:
        # Guard against `ResourceKey.create(Registries.FOO, id("bar"))` where arg 0 is `Registries.FOO`
        if cref is not None and cref[0] in {"Registries", "BuiltInRegistries", "ForgeRegistries", "NeoForgeRegistries", "Keys"} and len(arg_exprs) >= 2:
            return _parse_java_id_expr(raw, arg_exprs[1])
        return lit, cref
    if len(arg_exprs) >= 2:
        return _parse_java_id_expr(raw, arg_exprs[1])
    return None, None


def _collect_java_lambda_register_calls(
    raw: bytes,
    lambda_node: Node,
    reg_token: str,
    direct_regs: list[DirectRegisterCall],
) -> None:
    params_node = lambda_node.child_by_field_name("parameters")
    param_names: set[str] = set()
    if params_node is not None:
        if params_node.type == "identifier":
            param_names.add(_slice(raw, params_node).strip())
        else:
            for p in params_node.named_children:
                if p.type == "identifier":
                    param_names.add(_slice(raw, p).strip())
                else:
                    nm = p.child_by_field_name("name")
                    if nm is not None:
                        param_names.add(_slice(raw, nm).strip())
    if not param_names:
        return
    body = lambda_node.child_by_field_name("body")
    if body is None:
        return
    sub_stack: list[Node] = [body]
    while sub_stack:
        cur = sub_stack.pop()
        if cur.type in {"line_comment", "block_comment"}:
            continue
        if cur.type == "method_invocation":
            obj = cur.child_by_field_name("object")
            mname = cur.child_by_field_name("name")
            args = cur.child_by_field_name("arguments")
            if (
                obj is not None
                and mname is not None
                and args is not None
                and obj.type == "identifier"
                and _slice(raw, obj).strip() in param_names
                and _slice(raw, mname).strip() == "register"
                and len(args.named_children) >= 2
            ):
                lit_id, cref = _parse_java_id_expr(raw, args.named_children[0])
                direct_regs.append(DirectRegisterCall(
                    registry_token=reg_token,
                    literal_id=lit_id,
                    const_ref=cref,
                ))
        sub_stack.extend(reversed(cur.children))


def _analyze_java(raw: bytes) -> JvmSourceFacts:
    tree = Parser(JAVA_LANGUAGE).parse(raw)
    has_gametest = False
    has_datagen = False
    consts: list[tuple[str, str]] = []
    decls: list[DeferredDecl] = []
    calls: list[RegisterCall] = []
    direct_regs: list[DirectRegisterCall] = []
    holder_regs: list[HolderRegistrationDecl] = []
    domain_decls: list[DomainObjectDecl] = []

    stack: list[Node] = [tree.root_node]
    while stack:
        node = stack.pop()
        ntype = node.type
        if ntype in {"line_comment", "block_comment"}:
            continue

        if ntype in {"identifier", "type_identifier"}:
            ident = _slice(raw, node)
            if ident in {"GameTest", "RegisterGameTestsEvent"}:
                has_gametest = True
            elif ident == "GatherDataEvent":
                has_datagen = True

        elif ntype == "class_declaration":
            sup = node.child_by_field_name("superclass")
            if sup is not None:
                for child in sup.named_children:
                    sup_name = _java_outer_type_name(raw, child)
                    if sup_name and sup_name.endswith("Provider"):
                        has_datagen = True
            ifaces = node.child_by_field_name("interfaces")
            if ifaces is not None:
                tlist = next((c for c in ifaces.named_children if c.type == "type_list"), ifaces)
                for child in tlist.named_children:
                    iface_name = _java_outer_type_name(raw, child)
                    if iface_name == "DataProvider":
                        has_datagen = True

        elif ntype in {"field_declaration", "local_variable_declaration", "constant_declaration"}:
            mods_node = next((c for c in node.children if c.type == "modifiers"), None)
            mods_words = set(_slice(raw, mods_node).split()) if mods_node is not None else set()
            in_iface = ntype == "constant_declaration" or (node.parent is not None and node.parent.type == "interface_body")
            is_static_final_field = in_iface or (
                ntype == "field_declaration" and "static" in mods_words and "final" in mods_words
            )
            type_node = node.child_by_field_name("type")
            type_chain = _java_type_chain(raw, type_node)
            outer_type = type_chain[-1] if type_chain else ""
            is_def_type, type_sub, type_arg = _java_parse_deferred_type(raw, type_node)
            generic_targs = _java_parse_generic_type_args(raw, type_node)
            is_static_final_str = is_static_final_field and (
                type_chain == ["String"] or type_chain == ["java", "lang", "String"]
            )
            for decl in (c for c in node.children if c.type == "variable_declarator"):
                name_node = decl.child_by_field_name("name")
                val_node = decl.child_by_field_name("value")
                if name_node is None or val_node is None:
                    continue
                var_name = _slice(raw, name_node).strip()
                if is_static_final_str:
                    cval = _unquote_java_string(raw, val_node)
                    if cval is not None:
                        consts.append((var_name, cval))
                is_def_recv = False
                if val_node.type == "method_invocation":
                    obj_node = val_node.child_by_field_name("object")
                    mname_node = val_node.child_by_field_name("name")
                    args_node = val_node.child_by_field_name("arguments")
                    factory = _slice(raw, mname_node).strip() if mname_node is not None else ""
                    is_def_recv, recv_sub = _match_deferred_chain(_java_type_chain(raw, obj_node))
                    if is_def_type or is_def_recv:
                        arg_idents = _collect_ast_identifiers(
                            raw,
                            args_node,
                            skip_types=frozenset({"line_comment", "block_comment", "string_literal", "character_literal"}),
                            ident_types=frozenset({"identifier", "type_identifier"}),
                        )
                        decls.append(DeferredDecl(
                            var_name=var_name,
                            subhelper=type_sub or recv_sub,
                            factory=factory,
                            arg_identifiers=arg_idents,
                            type_arg=type_arg,
                        ))
                if not (is_def_type or is_def_recv):
                    if outer_type in _HOLDER_WRAPPERS and val_node.type == "method_invocation":
                        args_node = val_node.child_by_field_name("arguments")
                        arg_exprs = args_node.named_children if args_node is not None else []
                        if arg_exprs:
                            lit_h, cref_h = _parse_java_first_arg(raw, arg_exprs[0])
                            if lit_h is not None or cref_h is not None:
                                holder_regs.append(HolderRegistrationDecl(
                                    holder_type=outer_type,
                                    type_args=generic_targs,
                                    literal_id=lit_h,
                                    const_ref=cref_h,
                                ))
                    if is_static_final_field and outer_type and outer_type not in _NON_DOMAIN_TYPES:
                        fld_id = _normalized_const_field_id(var_name)
                        lit_d, cref_d = _extract_java_call_id(raw, val_node)
                        if fld_id is not None or lit_d is not None or cref_d is not None:
                            domain_decls.append(DomainObjectDecl(
                                field_id=fld_id,
                                literal_id=lit_d,
                                const_ref=cref_d,
                            ))

        elif ntype == "method_invocation":
            obj_node = node.child_by_field_name("object")
            mname_node = node.child_by_field_name("name")
            args_node = node.child_by_field_name("arguments")
            if obj_node is not None and mname_node is not None and args_node is not None:
                method = _slice(raw, mname_node).strip()
                recv_chain = _java_type_chain(raw, obj_node)
                arg_exprs = args_node.named_children
                if method == "create" and recv_chain and recv_chain[-1] in {"ResourceKey", "TagKey"} and len(arg_exprs) >= 2:
                    lit_rk, cref_rk = _parse_java_id_expr(raw, arg_exprs[1])
                    if lit_rk is not None or cref_rk is not None:
                        domain_decls.append(DomainObjectDecl(field_id=None, literal_id=lit_rk, const_ref=cref_rk))
                if method == "register" and len(arg_exprs) == 2 and arg_exprs[1].type == "lambda_expression":
                    reg_chain = _java_type_chain(raw, arg_exprs[0])
                    reg_token = reg_chain[-1] if reg_chain else "other"
                    _collect_java_lambda_register_calls(raw, arg_exprs[1], reg_token, direct_regs)
                if method in _REGISTER_METHODS:
                    if recv_chain and recv_chain[-1] == "Registry" and len(arg_exprs) >= 3 and method == "register":
                        reg_chain = _java_type_chain(raw, arg_exprs[0])
                        if len(reg_chain) >= 2 and reg_chain[-2] in {"BuiltInRegistries", "Registry", "Registries"}:
                            lit_id, cref = _parse_java_id_expr(raw, arg_exprs[1])
                            direct_regs.append(DirectRegisterCall(
                                registry_token=reg_chain[-1],
                                literal_id=lit_id,
                                const_ref=cref,
                            ))
                    recv_var: str | None = None
                    recv_qual: str | None = None
                    if obj_node.type == "identifier":
                        recv_var = _slice(raw, obj_node).strip()
                    elif obj_node.type == "field_access":
                        sub_obj = obj_node.child_by_field_name("object")
                        fld = obj_node.child_by_field_name("field")
                        if fld is not None:
                            recv_var = _slice(raw, fld).strip()
                        if sub_obj is not None and sub_obj.type in {"identifier", "this"}:
                            recv_qual = _slice(raw, sub_obj).strip()
                    if recv_var:
                        lit_arg, cref = _parse_java_first_arg(raw, arg_exprs[0]) if arg_exprs else (None, None)
                        calls.append(RegisterCall(
                            var_name=recv_var,
                            method=method,
                            arg_count=len(arg_exprs),
                            literal_arg=lit_arg,
                            const_ref=cref,
                            recv_qualifier=recv_qual,
                        ))

        stack.extend(reversed(node.children))

    return JvmSourceFacts(
        has_gametest,
        has_datagen,
        tuple(consts),
        tuple(decls),
        tuple(calls),
        tuple(direct_regs),
        tuple(holder_regs),
        tuple(domain_decls),
    )


def _unpack_kotlin_call(raw: bytes, node: Node) -> tuple[Node | None, list[Node], int] | None:
    """Unwrap a Kotlin ``call_expression`` (including trailing-lambda wrapping) into ``(callee, value_args, total_arg_count)``."""
    if node.type != "call_expression":
        return None
    has_trailing_lambda = any(c.type == "annotated_lambda" for c in node.children)
    inner = next((c for c in node.children if c.type == "call_expression"), None)
    if has_trailing_lambda and inner is not None:
        callee = inner.named_children[0] if inner.named_children else None
        vargs_node = next((c for c in inner.children if c.type == "value_arguments"), None)
        vargs = [c for c in (vargs_node.named_children if vargs_node is not None else ()) if c.type == "value_argument"]
        return callee, vargs, len(vargs) + 1
    callee = node.named_children[0] if node.named_children else None
    vargs_node = next((c for c in node.children if c.type == "value_arguments"), None)
    vargs = [c for c in (vargs_node.named_children if vargs_node is not None else ()) if c.type == "value_argument"]
    return callee, vargs, len(vargs) + (1 if has_trailing_lambda else 0)


def _analyze_kotlin(raw: bytes) -> JvmSourceFacts:
    tree = Parser(KOTLIN_LANGUAGE).parse(raw)
    has_gametest = False
    has_datagen = False
    consts: list[tuple[str, str]] = []
    decls: list[DeferredDecl] = []
    calls: list[RegisterCall] = []
    direct_regs: list[DirectRegisterCall] = []
    holder_regs: list[HolderRegistrationDecl] = []
    domain_decls: list[DomainObjectDecl] = []
    skip_nodes: set[int] = set()

    stack: list[Node] = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.id in skip_nodes:
            continue
        ntype = node.type
        if ntype in {"line_comment", "multiline_comment"}:
            continue

        if ntype == "identifier":
            ident = _slice(raw, node)
            if ident in {"GameTest", "RegisterGameTestsEvent"}:
                has_gametest = True
            elif ident in {"GatherDataEvent", "DataProvider"}:
                has_datagen = True

        elif ntype == "delegation_specifier":
            spec_utype = next((c for c in node.named_children if c.type in {"user_type", "nullable_type"}), None)
            if spec_utype is None:
                ctor = next((c for c in node.named_children if c.type == "constructor_invocation"), None)
                if ctor is not None:
                    spec_utype = next((c for c in ctor.named_children if c.type in {"user_type", "nullable_type"}), None)
            spec_chain = _kotlin_user_type_chain(raw, spec_utype)
            if spec_chain and (spec_chain[-1] == "DataProvider" or spec_chain[-1].endswith("Provider")):
                has_datagen = True

        elif ntype == "property_declaration":
            mods_node = next((c for c in node.children if c.type == "modifiers"), None)
            mods_words = set(_slice(raw, mods_node).split()) if mods_node is not None else set()
            is_val = any(c.type == "binding_pattern_kind" and _slice(raw, c).strip() == "val" for c in node.children) or "val" in _slice(raw, node).split()[:4]
            vdecl = next((c for c in node.children if c.type == "variable_declaration"), None)
            if vdecl is not None:
                id_node = next((c for c in vdecl.children if c.type == "identifier"), None)
                utype_node = next((c for c in vdecl.children if c.type in {"user_type", "nullable_type"}), None)
                var_name = _slice(raw, id_node).strip() if id_node is not None else ""
                utype_chain = _kotlin_user_type_chain(raw, utype_node)
                outer_type = utype_chain[-1] if utype_chain else ""
                generic_targs = _kotlin_parse_generic_type_args(raw, utype_node)
                is_def_type, type_sub, type_arg = _kotlin_parse_deferred_type(raw, utype_node)

                if "const" in mods_words and var_name:
                    str_node = next((c for c in node.children if c.type == "string_literal"), None)
                    if str_node is not None:
                        cval = _unquote_kotlin_string(raw, str_node)
                        if cval is not None:
                            consts.append((var_name, cval))

                is_def_recv = False
                call_node = next((c for c in node.children if c.type == "call_expression"), None)
                if call_node is not None and var_name:
                    unpacked = _unpack_kotlin_call(raw, call_node)
                    if unpacked is not None and unpacked[0] is not None:
                        callee, vargs, _ = unpacked
                        callee_chain = _kotlin_nav_chain(raw, callee)
                        recv_parts = callee_chain[:-1] if len(callee_chain) >= 2 else []
                        factory = callee_chain[-1] if callee_chain else ""
                        is_def_recv, recv_sub = _match_deferred_chain(recv_parts)
                        if is_def_type or is_def_recv:
                            arg_idents = tuple(
                                ident
                                for varg in vargs
                                for ident in _collect_ast_identifiers(
                                    raw,
                                    varg,
                                    skip_types=frozenset({"line_comment", "multiline_comment", "string_literal", "character_literal"}),
                                    ident_types=frozenset({"identifier"}),
                                )
                            )
                            decls.append(DeferredDecl(
                                var_name=var_name,
                                subhelper=type_sub or recv_sub,
                                factory=factory,
                                arg_identifiers=arg_idents,
                                type_arg=type_arg,
                            ))
                        elif outer_type in _HOLDER_WRAPPERS and vargs:
                            lit_h, cref_h = _parse_kotlin_first_arg(raw, vargs[0])
                            if lit_h is not None or cref_h is not None:
                                holder_regs.append(HolderRegistrationDecl(
                                    holder_type=outer_type,
                                    type_args=generic_targs,
                                    literal_id=lit_h,
                                    const_ref=cref_h,
                                ))
                        if not (is_def_type or is_def_recv) and is_val and "const" not in mods_words:
                            inferred_domain = (outer_type and outer_type not in _NON_DOMAIN_TYPES) or (not outer_type and bool(factory))
                            if inferred_domain:
                                fld_id = _normalized_const_field_id(var_name)
                                lit_d, cref_d = _parse_kotlin_first_arg(raw, vargs[0]) if vargs else (None, None)
                                if cref_d is not None and cref_d[0] in {"Registries", "BuiltInRegistries", "ForgeRegistries", "NeoForgeRegistries", "Keys"} and len(vargs) >= 2:
                                    e1 = vargs[1].named_children[-1] if vargs[1].named_children else None
                                    lit_d, cref_d = _parse_kotlin_id_expr(raw, e1)
                                if fld_id is not None or lit_d is not None or cref_d is not None:
                                    domain_decls.append(DomainObjectDecl(
                                        field_id=fld_id,
                                        literal_id=lit_d,
                                        const_ref=cref_d,
                                    ))

        elif ntype == "call_expression":
            has_trailing = any(c.type == "annotated_lambda" for c in node.children)
            inner_call = next((c for c in node.children if c.type == "call_expression"), None)
            if has_trailing and inner_call is not None:
                skip_nodes.add(inner_call.id)
            unpacked = _unpack_kotlin_call(raw, node)
            if unpacked is not None and unpacked[0] is not None:
                callee, vargs, total_args = unpacked
                if callee.type == "navigation_expression" and len(callee.named_children) >= 2:
                    lhs, rhs = callee.named_children[-2], callee.named_children[-1]
                    method = _slice(raw, rhs).strip()
                    lhs_chain = _kotlin_nav_chain(raw, lhs)
                    if method == "create" and lhs_chain and lhs_chain[-1] in {"ResourceKey", "TagKey"} and len(vargs) >= 2:
                        id_expr = vargs[1].named_children[-1] if vargs[1].named_children else None
                        lit_rk, cref_rk = _parse_kotlin_id_expr(raw, id_expr)
                        if lit_rk is not None or cref_rk is not None:
                            domain_decls.append(DomainObjectDecl(field_id=None, literal_id=lit_rk, const_ref=cref_rk))
                    if method in _REGISTER_METHODS:
                        if lhs_chain and lhs_chain[-1] == "Registry" and len(vargs) >= 3 and method == "register":
                            reg_expr = vargs[0].named_children[-1] if vargs[0].named_children else None
                            id_expr = vargs[1].named_children[-1] if vargs[1].named_children else None
                            reg_chain = _kotlin_nav_chain(raw, reg_expr)
                            if len(reg_chain) >= 2 and reg_chain[-2] in {"BuiltInRegistries", "Registry", "Registries"}:
                                lit_id, cref_d = _parse_kotlin_id_expr(raw, id_expr)
                                if lit_id is None and cref_d is None:
                                    lit_id, cref_d = _parse_kotlin_first_arg(raw, vargs[1])
                                direct_regs.append(DirectRegisterCall(
                                    registry_token=reg_chain[-1],
                                    literal_id=lit_id,
                                    const_ref=cref_d,
                                ))
                        recv_var: str | None = None
                        recv_qual: str | None = None
                        if lhs.type == "identifier":
                            recv_var = _slice(raw, lhs).strip()
                        elif lhs.type == "navigation_expression" and lhs.named_children:
                            recv_var = _slice(raw, lhs.named_children[-1]).strip()
                            if len(lhs.named_children) >= 2 and lhs.named_children[-2].type in {"identifier", "this_expression"}:
                                recv_qual = _slice(raw, lhs.named_children[-2]).strip()
                        if recv_var:
                            lit_arg, cref = _parse_kotlin_first_arg(raw, vargs[0]) if vargs else (None, None)
                            calls.append(RegisterCall(
                                var_name=recv_var,
                                method=method,
                                arg_count=total_args,
                                literal_arg=lit_arg,
                                const_ref=cref,
                                recv_qualifier=recv_qual,
                            ))

        stack.extend(reversed(node.children))

    return JvmSourceFacts(
        has_gametest,
        has_datagen,
        tuple(consts),
        tuple(decls),
        tuple(calls),
        tuple(direct_regs),
        tuple(holder_regs),
        tuple(domain_decls),
    )


def extract_jvm_manifest_facts(source: str, *, is_kotlin: bool = False) -> JvmSourceFacts:
    """Extract constants, DeferredRegister declarations, registration calls, and hints via Tree-sitter."""
    raw = source.encode("utf-8")
    return _analyze_kotlin(raw) if is_kotlin else _analyze_java(raw)
