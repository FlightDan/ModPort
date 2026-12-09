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


@dataclass(frozen=True, slots=True)
class JvmSourceFacts:
    has_gametest_hint: bool
    has_datagen_hint: bool
    string_constants: tuple[tuple[str, str], ...]
    deferred_decls: tuple[DeferredDecl, ...]
    register_calls: tuple[RegisterCall, ...]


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


def _match_deferred_chain(parts: list[str]) -> tuple[bool, str | None]:
    if not parts:
        return False, None
    if parts[-1] == "DeferredRegister":
        return True, None
    if len(parts) >= 2 and parts[-2] == "DeferredRegister" and parts[-1] in _SUBHELPERS:
        return True, parts[-1]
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
    return None, None


def _analyze_java(raw: bytes) -> JvmSourceFacts:
    tree = Parser(JAVA_LANGUAGE).parse(raw)
    has_gametest = False
    has_datagen = False
    consts: list[tuple[str, str]] = []
    decls: list[DeferredDecl] = []
    calls: list[RegisterCall] = []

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

        elif ntype in {"field_declaration", "local_variable_declaration"}:
            mods_node = next((c for c in node.children if c.type == "modifiers"), None)
            mods_txt = _slice(raw, mods_node) if mods_node is not None else ""
            type_node = node.child_by_field_name("type")
            type_chain = _java_type_chain(raw, type_node)
            is_def_type, type_sub, type_arg = _java_parse_deferred_type(raw, type_node)
            is_static_final_str = (
                ntype == "field_declaration"
                and "static" in mods_txt.split()
                and "final" in mods_txt.split()
                and (type_chain == ["String"] or type_chain == ["java", "lang", "String"])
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

        elif ntype == "method_invocation":
            obj_node = node.child_by_field_name("object")
            mname_node = node.child_by_field_name("name")
            args_node = node.child_by_field_name("arguments")
            if obj_node is not None and mname_node is not None and args_node is not None:
                method = _slice(raw, mname_node).strip()
                if method in _REGISTER_METHODS:
                    recv_var: str | None = None
                    if obj_node.type == "identifier":
                        recv_var = _slice(raw, obj_node).strip()
                    elif obj_node.type == "field_access":
                        fld = obj_node.child_by_field_name("field")
                        if fld is not None:
                            recv_var = _slice(raw, fld).strip()
                    if recv_var:
                        arg_exprs = args_node.named_children
                        lit_arg, cref = _parse_java_first_arg(raw, arg_exprs[0]) if arg_exprs else (None, None)
                        calls.append(RegisterCall(
                            var_name=recv_var,
                            method=method,
                            arg_count=len(arg_exprs),
                            literal_arg=lit_arg,
                            const_ref=cref,
                        ))

        stack.extend(reversed(node.children))

    return JvmSourceFacts(has_gametest, has_datagen, tuple(consts), tuple(decls), tuple(calls))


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
            mods_txt = _slice(raw, mods_node) if mods_node is not None else ""
            vdecl = next((c for c in node.children if c.type == "variable_declaration"), None)
            if vdecl is not None:
                id_node = next((c for c in vdecl.children if c.type == "identifier"), None)
                utype_node = next((c for c in vdecl.children if c.type in {"user_type", "nullable_type"}), None)
                var_name = _slice(raw, id_node).strip() if id_node is not None else ""
                is_def_type, type_sub, type_arg = _kotlin_parse_deferred_type(raw, utype_node)

                if "const" in mods_txt.split() and var_name:
                    str_node = next((c for c in node.children if c.type == "string_literal"), None)
                    if str_node is not None:
                        cval = _unquote_kotlin_string(raw, str_node)
                        if cval is not None:
                            consts.append((var_name, cval))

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
                    if method in _REGISTER_METHODS:
                        recv_var: str | None = None
                        if lhs.type == "identifier":
                            recv_var = _slice(raw, lhs).strip()
                        elif lhs.type == "navigation_expression" and lhs.named_children:
                            recv_var = _slice(raw, lhs.named_children[-1]).strip()
                        if recv_var:
                            lit_arg, cref = _parse_kotlin_first_arg(raw, vargs[0]) if vargs else (None, None)
                            calls.append(RegisterCall(
                                var_name=recv_var,
                                method=method,
                                arg_count=total_args,
                                literal_arg=lit_arg,
                                const_ref=cref,
                            ))

        stack.extend(reversed(node.children))

    return JvmSourceFacts(has_gametest, has_datagen, tuple(consts), tuple(decls), tuple(calls))


def extract_jvm_manifest_facts(source: str, *, is_kotlin: bool = False) -> JvmSourceFacts:
    """Extract constants, DeferredRegister declarations, registration calls, and hints via Tree-sitter."""
    raw = source.encode("utf-8")
    return _analyze_kotlin(raw) if is_kotlin else _analyze_java(raw)
