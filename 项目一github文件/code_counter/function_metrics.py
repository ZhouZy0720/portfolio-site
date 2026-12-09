"""按源码语法统计有实现的函数和方法。"""

from __future__ import annotations

import io
import re
import token
import tokenize
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterator

from tree_sitter import Parser, Query, QueryCursor
from tree_sitter_language_pack import get_language

from .lexer import _splice_c_source


_GRAMMARS = {"py": "python", "c": "c", "cpp": "cpp", "c-cpp": "cpp",
             "java": "java", "js": "javascript", "cs": "csharp"}
_DEFINITIONS = {
    "python": "(function_definition name: (identifier) body: (block)) @definition",
    "c": "(function_definition declarator: (_) body: (_)) @definition",
    "cpp": """
        [(function_definition declarator: (_) body: (_))
         (function_definition declarator: (_) (try_statement body: (_)))] @definition
    """,
    "java": """
        [(method_declaration name: (identifier) body: (_))
         (constructor_declaration name: (identifier) body: (_))
         (compact_constructor_declaration name: (identifier) body: (_))] @definition
    """,
    "csharp": """
        [(method_declaration name: (identifier) body: (_))
         (local_function_statement name: (identifier) body: (_))
         (constructor_declaration name: (identifier) body: (_))
         (destructor_declaration name: (identifier) body: (_))
         (operator_declaration body: (_))
         (conversion_operator_declaration body: (_))] @definition
    """,
    "javascript": """
        [(function_declaration name: (_) body: (_))
         (generator_function_declaration name: (_) body: (_))
         (method_definition name: (_) body: (_))
         (function_expression body: (_))
         (generator_function body: (_))
         (arrow_function body: (_))] @definition
    """,
}
_LAMBDA_NODES = {
    "python": "lambda", "cpp": "lambda_expression", "java": "lambda_expression",
    "csharp": "lambda_expression", "javascript": "arrow_function",
}
FUNCTION_DIAGNOSTIC_LIMIT = 20


@dataclass(frozen=True, slots=True)
class FunctionSpan:
    start: int
    end: int
    name: str
    kind: str
    uncertain: bool = False

# 这些头文件宏用于标注声明或生成框架代码。只在函数解析副本内处理，
# 保持原始源码、行数和续行明细不变。其余宏由语法解析器按原样读入。
_C_ANNOTATIONS = re.compile(
    r"""(?P<literal>//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
    r"|(?m:^[ \t]*\#[^\n]*)"
    r"|(?m:^[ \t]*(?:DECLARE_(?:DYNAMIC|DYNCREATE|SERIAL|MESSAGE_MAP|DISPATCH_MAP|INTERFACE_MAP|OLECREATE"
    r"|OLECREATE_EX|OLETYPELIB|CONTROL|PROPPAGEIDS|EVENT_MAP|CONNECTION_MAP))[ \t]*\([^()\n]*\)[ \t]*;?)"
    r"|(?m:^[ \t]*IMPLEMENT_(?:DYNAMIC|DYNCREATE|SERIAL|OLECREATE|OLECREATE_EX|OLETYPELIB|OLECTLTYPE)"
    r"[ \t]*\([^()\n]*\)[ \t]*;?(?=[ \t]*(?://|/\*|$)))"
    r"|\b(?:afx_msg|AFX_EXPORT|AFX_EXT_CLASS|AFX_EXT_API|WINAPI|APIENTRY|CALLBACK|STDMETHODCALLTYPE|PASCAL|NEAR|FAR|"
    r"CYTHON_INLINE|CYTHON_UNUSED|ATTRIBUTE_PURE|ATTRIBUTE_CONST)\b"
)

_C_LITERAL_BYTES = rb"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""
_MSVC_KEYWORDS = re.compile(rb"\b(?:__try|__except|__finally|__?asm)\b")
_MSVC_TOKENS = re.compile(
    _C_LITERAL_BYTES + rb"|(?m:^[ \t]*#[^\n]*)"
    rb"|(?P<compound>\b(?:__try|__finally)\b)(?=\s*\{)"
    rb"|(?P<handler>\b__except\b)(?=\s*\()"
    rb"|(?P<asm>\b__?asm\b\s*\{)"
)
_ASM_TOKENS = re.compile(_C_LITERAL_BYTES + rb"|;[^\n]*|[{}]")
_MFC_MAP_NAME = rb"MESSAGE_MAP|DISPATCH_MAP|INTERFACE_MAP|EVENT_MAP|CONNECTION_MAP|CONNECTION_POINT_MAP|PROPPAGEIDS|COM_MAP|MSG_MAP|DHTML_EVENT_MAP"
_MFC_MAP_BOUNDARY = re.compile(
    _C_LITERAL_BYTES + rb"|(?m:^[ \t]*#[^\n]*)"
    rb"|(?m:^[ \t]*(?P<edge>BEGIN|END)_(?P<kind>" + _MFC_MAP_NAME
    + rb")[ \t]*\([^()\n]*\)[ \t]*;?(?=[ \t]*(?://|/\*|$)))"
)
_C_LITERALS = re.compile(_C_LITERAL_BYTES)
_MFC_MAP_ENTRY = re.compile(rb"[ \t]*(?:#[^\n]*|[A-Z][A-Z_0-9]*\s*\([^;{}]*\)\s*)?")
_CONDITIONAL_MARKER = re.compile(rb"#[ \t]*(if|ifdef|ifndef|elif|else|endif)\b")
_MACRO_CALL = re.compile(rb"((?:BEGIN|END|DECLARE|IMPLEMENT|DEFINE)_[A-Z0-9_]+)[ \t]*\(")
_MSVC_EXTENSION = re.compile(rb"(__declspec|__fastcall|__stdcall|__cdecl|__try|__except|__finally|__asm|_asm)\b")
_C_TRIVIA = rb"(?:\s|//[^\n]*|/\*[\s\S]*?\*/)*"
_MFC_TRY_START = rb"(?:\bTRY_DUAL[ \t]*\([^()\n]*\)|\bTRY\b)"
_MFC_TRY_TOKENS = re.compile(
    _C_LITERAL_BYTES + rb"|(?m:^[ \t]*#[^\n]*)"
    rb"|(?P<begin>" + _MFC_TRY_START + rb")(?=" + _C_TRIVIA + rb"\{)|(?P<brace>[{}])"
)
_MFC_TRY_TAIL = re.compile(
    _C_TRIVIA + rb"(?:"
    rb"(?P<handler>\b(?:CATCH|CATCH_ALL|AND_CATCH|AND_CATCH_ALL)\s*\([^()]*\))(?=" + _C_TRIVIA + rb"\{)"
    rb"|(?P<end>\b(?:END_TRY|END_CATCH|END_CATCH_ALL|CATCH_ALL_DUAL|END_DUAL)\b))"
)
_C_SIGNATURE_COMPAT = re.compile(
    _C_LITERAL_BYTES + rb"|(?m:^[ \t]*#[^\n]*)"
    rb"|(?P<interface>\bDECLARE_INTERFACE_?\(\s*(?P<interface_name>[A-Za-z_]\w*)[^()\n]*\))(?=\s*\{)"
    rb"|(?P<method>\b(?:STDMETHOD_\(\s*[^,()\n]+,\s*|STDMETHOD\(\s*)(?P<method_name>[A-Za-z_]\w*)\s*\))(?=\s*\()"
    rb"|(?P<attribute>\bATTRIBUTE_NONNULL\s*\((?:[^()\n]|\([^()\n]*\))*\))(?=\s+[A-Za-z_]\w*\s*\()"
    rb"|(?P<predicate>\bif[ \t]+(?:FAILED|SUCCEEDED))(?=[ \t]*\()"
    rb"|(?P<pure>(?<=\))[ \t]+PURE\b)(?=[ \t]*;)"
    rb"|(?m:^[ \t]*(?P<statement>(?:DEFINE_PROC(?:_NO_CHECK)?[ \t]*\("
    rb'(?:"(?:\\.|[^"\\\n])*"|[^;"\n])*\)[ \t]*(?=;)'
    rb"|(?:METHOD_PROLOGUE(?:_EX)?|DELEGATE_DUAL_INTERFACE)[ \t]*\([^()\n]*\)(?=[ \t]*(?://|$)))))"
)
_C_CONTROL_WORDS = {"if", "else", "while", "for", "switch", "do", "return", "catch", "try"}
_C_MACRO_STATEMENTS = {
    "CATCH", "CATCH_ALL", "AND_CATCH", "AND_CATCH_ALL", "CATCH_ALL_DUAL",
    "TRY_DUAL", "DECLARE_INTERFACE", "DECLARE_INTERFACE_", "DEFINE_PROC", "DEFINE_PROC_NO_CHECK",
}
_UNNAMED_JAVA_PATTERN = rb"[A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*\s+_\b"
_JAVA_SWITCH_TOKENS = re.compile(
    rb'"""(?:\\[\s\S]|(?!""")[^\\])*"""|' + _C_LITERAL_BYTES
    + rb"|\bcase\s+" + _UNNAMED_JAVA_PATTERN
    + rb"(?P<alternatives>(?:\s*,\s*" + _UNNAMED_JAVA_PATTERN + rb")+)(?=\s*(?:->|:|when\b))"
)
_IMPLICIT_MAIN = re.compile(rb"main" + _C_TRIVIA + rb"\([^(){};]*\)" + _C_TRIVIA + rb"\{")
_C_TOP_LEVEL_BRANCHES = {"preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif", "preproc_elifdef"}
_C_DIRECTIVES = re.compile(
    _C_LITERAL_BYTES
    + rb"|(?m:^[ \t]*#[ \t]*(?P<directive>if|ifdef|ifndef|elif|elifdef|elifndef|else|endif)\b[^\n]*)"
)
_C_BRANCH_VIEW_LIMIT = 10


def _mask_mfc_try(source: bytes) -> bytes:
    """解析配对的 MFC 异常宏，保留 try 和 handler 的原始代码范围。"""
    if b"TRY" not in source:
        return source
    masked = bytearray(source)
    starts: dict[int, list[tuple[int, int]]] = {}
    depth = 0
    for match in _MFC_TRY_TOKENS.finditer(source):
        if match["begin"]:
            starts[depth + 1] = [match.span("begin")]
        elif match["brace"] == b"{":
            depth += 1
        elif match["brace"] == b"}":
            chain = starts.pop(depth, None)
            tail = _MFC_TRY_TAIL.match(source, match.end()) if chain else None
            if tail and tail["handler"]:
                chain.append(tail.span("handler"))
                starts[depth] = chain
            elif tail:
                chain.append(tail.span("end"))
                for first, last in chain:
                    masked[first:last] = re.sub(rb"[^\n]", b" ", source[first:last])
            depth -= 1
    return bytes(masked)


def _normalize_c_macros(source: bytes) -> bytes:
    """改写已知宏的语法外壳，维持解析副本的字节位置。"""
    def replacement(match: re.Match) -> bytes:
        if not match.lastgroup:
            return match[0]
        if match["interface_name"]:
            token = b"struct " + match["interface_name"]
        elif match["method_name"]:
            token = b"int " + match["method_name"]
        elif match["predicate"]:
            token = b"if"
        elif match["pure"]:
            token = b" =0"
        else:
            token = b""
        # 宏参数可以跨行。用原有换行填充余下的字节。
        padding = re.sub(rb"[^\n]", b" ", match[0])
        if b"\n" in padding[:len(token)]:
            return match[0]
        return token + padding[len(token):]

    return _C_SIGNATURE_COMPAT.sub(replacement, source)


@dataclass
class _Conditional:
    parents: tuple[tuple[int, int], ...]
    arms: int = 1
    has_else: bool = False


def _c_branch_views(source: bytes) -> Iterator[bytes]:
    """为解析错误的文件构造有界的备选分支，保持所有字节及行号位置。"""
    directives = [m for m in _C_DIRECTIVES.finditer(source) if m["directive"]]
    groups: list[_Conditional] = []
    stack: list[tuple[int, int]] = []
    regions: list[tuple[int, int, tuple[tuple[int, int], ...]]] = []
    cursor = 0
    for mark in directives:
        regions.append((cursor, mark.start(), tuple(stack)))
        cursor = mark.end()
        kind = mark["directive"]
        if kind in {b"if", b"ifdef", b"ifndef"}:
            stack.append((len(groups), 0))
            groups.append(_Conditional(tuple(stack[:-1])))
        elif not stack:
            return
        elif kind == b"endif":
            stack.pop()
        else:
            index, arm = stack[-1]
            group = groups[index]
            if group.has_else:
                return
            group.has_else = kind == b"else"
            group.arms += 1
            stack[-1] = (index, arm + 1)
    if stack or not directives:
        return
    regions.append((cursor, len(source), ()))

    last = {index: group.arms - int(group.has_else) for index, group in enumerate(groups)}
    choices = [{}, last]
    for index, group in enumerate(groups):
        for arm in range(group.arms + int(not group.has_else)):
            overrides = dict(group.parents)
            if arm:
                overrides[index] = arm
            overrides = {key: value for key, value in overrides.items() if value}
            if overrides not in choices:
                choices.append(overrides)
            if len(choices) >= _C_BRANCH_VIEW_LIMIT:
                break
        if len(choices) >= _C_BRANCH_VIEW_LIMIT:
            break

    blanked = re.sub(rb"[^\n]", b" ", source)
    for choice in choices:
        projected = bytearray(blanked)
        for start, end, constraints in regions:
            if all(choice.get(index, 0) == arm for index, arm in constraints):
                projected[start:end] = source[start:end]
        yield bytes(projected)


def _mask_java_case_alternatives(source: bytes) -> bytes:
    """保留 case 的首个类型模式、条件和正文，供函数解析器定位方法范围。"""
    masked = bytearray(source)
    for match in _JAVA_SWITCH_TOKENS.finditer(source):
        if match["alternatives"]:
            start, end = match.span("alternatives")
            masked[start:end] = re.sub(rb"[^\n]", b" ", source[start:end])
    return bytes(masked)


def _restore_implicit_main(source: bytes, root, splice_offsets: list[int]) -> tuple[bytes, list[int]]:
    """补齐文件作用域内旧式 main 的隐式返回类型，保留物理行映射。"""
    if b"main" not in source:
        return source, splice_offsets
    positions = []
    pending = list(root.named_children)
    while pending:
        node = pending.pop()
        if node.type in _C_TOP_LEVEL_BRANCHES:
            pending.extend(node.named_children)
        elif node.type in {"declaration", "ERROR", "function_definition"} and _IMPLICIT_MAIN.match(source, node.start_byte):
            positions.append(node.start_byte)
    if not positions:
        return source, splice_offsets
    positions.sort()
    prefix = b"int "
    sections = zip([0, *positions], [*positions, len(source)])
    return (prefix.join(source[start:end] for start, end in sections),
            [offset + len(prefix) * bisect_left(positions, offset) for offset in splice_offsets])


def _mask_mfc_maps(source: bytes) -> bytes:
    """隐藏已配对且仅包含宏条目的 MFC/ATL 映射表。"""
    if b"BEGIN_" not in source:
        return source
    masked = bytearray(source)
    begin = None
    for match in _MFC_MAP_BOUNDARY.finditer(source):
        if match["edge"] == b"BEGIN":
            begin = match
        elif match["edge"] == b"END":
            if begin is not None and begin["kind"] == match["kind"]:
                body = source[begin.end():match.start()]
                body = _C_LITERALS.sub(lambda literal: re.sub(rb"[^\n]", b" ", literal[0]), body)
                if all(_MFC_MAP_ENTRY.fullmatch(line) for line in body.split(b"\n")):
                    start, end = begin.start(), match.end()
                    masked[start:end] = re.sub(rb"[^\n]", b" ", source[start:end])
            begin = None
    return bytes(masked)


def _mask_msvc_c_statements(source: bytes) -> bytes:
    """用普通语句替代 MSVC 结构，保持解析副本的字节位置和行号。"""
    if not _MSVC_KEYWORDS.search(source):
        return source
    masked = bytearray(source)
    offset = 0
    while match := _MSVC_TOKENS.search(source, offset):
        start, offset = match.span()
        replacement = b""
        if match.lastgroup == "handler":
            replacement = b"if"
        elif match.lastgroup == "asm":
            depth = 1
            for part in _ASM_TOKENS.finditer(source, offset):
                if part[0] == b"{":
                    depth += 1
                elif part[0] == b"}":
                    depth -= 1
                    if depth == 0:
                        offset = part.end()
                        break
            if depth:
                # 缺少闭合标记时保留原片段，让语法解析器报告异常。
                continue
            replacement = b";"
        elif match.lastgroup != "compound":
            continue
        masked[start:offset] = replacement + re.sub(rb"[^\n]", b" ", source[start + len(replacement):offset])
    return bytes(masked)


def _strip_c_annotations(source: str) -> str:
    return _C_ANNOTATIONS.sub(
        lambda match: match[0] if match["literal"] is not None or match[0].lstrip().startswith("#")
        else " " * len(match[0].encode("utf-8")),
        source,
    )


@lru_cache(maxsize=None)
def _grammar(name: str):
    language = get_language(name)
    return language, Query(language, _DEFINITIONS[name])


@lru_cache(maxsize=None)
def _lambda_query(name: str):
    return Query(_grammar(name)[0], f"({_LAMBDA_NODES[name]} body: (_)) @lambda")


def _physical_row(newlines: list[int], splices: list[int], offset: int) -> int:
    return bisect_left(newlines, offset) + bisect_right(splices, offset)


def _node_span(node, newlines: list[int], splices: list[int], *, end_byte: int | None = None) -> tuple[int, int]:
    first_row = _physical_row(newlines, splices, node.start_byte)
    end = node.end_byte if end_byte is None else end_byte
    end_row = bisect_left(newlines, end - 1) + bisect_left(splices, end) + 1
    return first_row, end_row


def _error_reason(source: bytes, offset: int, c_family: bool) -> str:
    if c_family:
        fragment = source[offset:offset + 160].lstrip(b" \t").split(b"\n", 1)[0]
        for pattern, description in (
            (_CONDITIONAL_MARKER, "条件编译指令附近的语法未能解析"),
            (_MACRO_CALL, "宏调用附近的语法未能解析"),
            (_MSVC_EXTENSION, "MSVC 扩展附近的语法未能解析"),
        ):
            match = pattern.match(fragment)
            if match:
                return f"{description}（{match[0].decode('ascii').rstrip(' (')}）"
    return "无法解析语法片段"


def _syntax_diagnostics(root, newlines: list[int], splices: list[int], source: bytes,
                        c_family: bool) -> list[tuple[int, str]]:
    pending = [root]
    diagnostics: dict[tuple[int, str], None] = {}
    while pending and len(diagnostics) < FUNCTION_DIAGNOSTIC_LIMIT:
        node = pending.pop()
        children = [child for child in node.children if child.has_error or child.is_missing]
        if node.is_missing or node.is_error:
            reason = (f"缺少语法标记 {node.type}" if node.is_missing
                      else _error_reason(source, node.start_byte, c_family))
        elif node.has_error and not children and node != root:
            # Some grammar-generated missing nodes are absent from the exposed child list.
            reason = (_error_reason(source, node.start_byte, c_family)
                      if node.type.startswith("preproc_") else f"语法解析未完成（{node.type}）")
        else:
            reason = None
        if reason is not None:
            line = _physical_row(newlines, splices, node.start_byte) + 1
            diagnostics[line, reason] = None
        pending.extend(reversed(children))
    return sorted(diagnostics)


def _javascript_binding(node):
    while node.parent is not None and node.parent.type == "parenthesized_expression":
        node = node.parent
    parent = node.parent
    if parent is None:
        return None
    fields = {
        "variable_declarator": ("value", "name"), "pair": ("value", "key"),
        "assignment_expression": ("right", "left"), "field_definition": ("value", "property"),
    }.get(parent.type)
    if fields and parent.child_by_field_name(fields[0]) == node:
        return parent.child_by_field_name(fields[1])
    return None


def _named_javascript_function(node) -> bool:
    return (node.type not in {"function_expression", "generator_function", "arrow_function"}
            or node.child_by_field_name("name") is not None or _javascript_binding(node) is not None)


def _function_label(node, source: bytes, language: str) -> tuple[str, str, int]:
    kind = {
        "method_declaration": "方法", "method_definition": "方法",
        "constructor_declaration": "构造函数", "compact_constructor_declaration": "构造函数",
        "destructor_declaration": "析构函数", "operator_declaration": "运算符",
        "conversion_operator_declaration": "转换运算符", "local_function_statement": "局部函数",
        "arrow_function": "箭头函数",
    }.get(node.type, "函数")
    label = node.child_by_field_name("name")
    if label is None and language == "javascript":
        label = _javascript_binding(node)
    if label is None and language in {"c", "cpp"}:
        label = node.child_by_field_name("declarator")
        while label is not None:
            if label.type in {"qualified_identifier", "identifier", "field_identifier", "operator_name",
                              "destructor_name", "template_function", "operator_cast"}:
                if label.type == "destructor_name":
                    kind = "析构函数"
                break
            child = label.child_by_field_name("declarator")
            if child is None and label.type in {"parenthesized_declarator", "reference_declarator"}:
                child = label.named_child(0)
            if child is None:
                label = None
                break
            label = child
    if label is None and node.type in {"operator_declaration", "conversion_operator_declaration"}:
        label = node.child_by_field_name("operator") or node.child_by_field_name("type")
    text = source[label.start_byte:label.end_byte].decode("utf-8") if label else ""
    return " ".join(text.split()) or "名称待核对", kind, label.start_byte if label else node.start_byte


def _python_statement_end(node) -> int:
    # Python's syntax tree can attach trailing, indented comments to nested blocks.
    while children := [child for child in node.children
                       if child.type != "comment" and not child.is_missing and child.end_byte > child.start_byte]:
        node = children[-1]
    return node.end_byte


def _python_implementation(node, stub: bool) -> bool:
    body = node.child_by_field_name("body")
    statements = [child for child in body.named_children if child.type != "comment"]
    if not statements:
        return False
    if stub and len(statements) == 1:
        statement = statements[0]
        if statement.type in {"pass_statement", "ellipsis"}:
            return False
        if statement.type == "expression_statement":
            return not any(child.type == "ellipsis" for child in statement.named_children)
    return True


def _cython_definition(statement: list[tokenize.TokenInfo]) -> str | None:
    parts = [item.string for item in statement]
    if parts[:2] == ["async", "def"]:
        parts = parts[1:]
    if len(parts) < 4 or parts[0] not in {"def", "cdef", "cpdef"}:
        return None
    if parts[1] in {"extern", "cimport", "class", "cppclass", "struct", "union", "enum", "fused", "packed"}:
        return None
    brackets: list[str] = []
    name = None
    for i, part in enumerate(parts[1:], 1):
        if part in {"(", "[", "{"}:
            if not brackets and part == "(" and i > 1 and parts[i-1].isidentifier():
                name = parts[i-1]
            brackets.append(part)
        elif part in {")", "]", "}"}:
            if not brackets:
                return None
            brackets.pop()
        elif part == ":" and not brackets:
            return name
    return None


def _cython_spans(source: str, diagnostics: list[tuple[int, str]] | None) -> tuple[list[FunctionSpan], bool]:
    """识别 Cython 的 def/cdef/cpdef 定义头，支持跨行参数。"""
    spans: list[FunctionSpan] = []
    suites: list[tuple[int, int, str]] = []
    pending = None
    depth = last_row = 0
    statement: list[tokenize.TokenInfo] = []
    try:
        for item in tokenize.generate_tokens(io.StringIO(source).readline):
            if item.type in {tokenize.COMMENT, tokenize.NL}:
                continue
            if item.type == token.DEDENT:
                if suites and suites[-1][0] == depth:
                    _, start, name = suites.pop()
                    spans.append(FunctionSpan(start, last_row, name, "函数"))
                depth -= 1
                continue
            if item.type == token.INDENT:
                depth += 1
                if pending is not None:
                    suites.append((depth, *pending))
                    pending = None
                continue
            if pending is not None:
                # 上一个定义头没有带正文的缩进块。
                if diagnostics is not None:
                    diagnostics.append((pending[0] + 1, "函数定义缺少缩进正文"))
                return spans, True
            if item.type in {token.NEWLINE, token.ENDMARKER}:
                if statement:
                    last_row = statement[-1].end[0]
                    if name := _cython_definition(statement):
                        start = statement[0].start[0] - 1
                        if statement[-1].string == ":":
                            pending = (start, name)
                        else:
                            spans.append(FunctionSpan(start, last_row, name, "函数"))
                statement.clear()
            else:
                statement.append(item)
    except tokenize.TokenError as exc:
        if diagnostics is not None:
            diagnostics.append((exc.args[1][0], "词法分析遇到不完整的标记"))
        return spans, True
    except IndentationError as exc:
        if diagnostics is not None and exc.lineno:
            diagnostics.append((exc.lineno, "缩进结构无效"))
        return spans, True
    return spans, pending is not None


def _named_spans(root, query, source: bytes, name: str, suffix: str, newlines, splice_offsets):
    definitions = QueryCursor(query).captures(root).get("definition", [])
    for node in definitions:
        if name == "javascript" and not _named_javascript_function(node):
            continue
        body = node.child_by_field_name("body")
        if name == "cpp" and body is None:
            # C++ 的函数 try 块挂在定义下，语法树没有直接标注 body 字段。
            body = next(child for child in node.named_children if child.type == "try_statement")
        if node.is_missing or body.is_missing:
            continue
        if body.type == "compound_statement":
            # 函数体仍有解析提示时，已识别且闭合的范围可以单独展示。
            closing = body.children[-1:]
            if not closing or closing[0].type != "}" or closing[0].is_missing:
                continue
        elif body.has_error:
            continue
        if name == "python" and not _python_implementation(node, suffix == ".pyi"):
            continue
        label, kind, position = _function_label(node, source, name)
        if name in {"c", "cpp"}:
            head = source[node.start_byte:body.start_byte]
            first = re.match(rb"[A-Za-z_]\w*", head)
            if label in _C_CONTROL_WORDS or (first and first[0].decode("ascii") in _C_CONTROL_WORDS):
                continue
            if label in _C_MACRO_STATEMENTS and first and first[0].decode("ascii") == label:
                continue
        end = _python_statement_end(body) if name == "python" else None
        uncertain = node.has_error or (node.parent is not None and node.parent.is_error)
        start, end = _node_span(node, newlines, splice_offsets, end_byte=end)
        yield (position, label), FunctionSpan(start, end, label, kind, uncertain)


def _lambda_spans(root, name: str, newlines, splice_offsets):
    nodes = QueryCursor(_lambda_query(name)).captures(root).get("lambda", [])
    for node in nodes:
        if node.has_error or (name == "javascript" and _named_javascript_function(node)):
            continue
        yield (node.start_byte, "Lambda"), FunctionSpan(
            *_node_span(node, newlines, splice_offsets), "（匿名）", "Lambda")


def recognize_functions(source: str, language: str, *, suffix: str, include_lambda: bool = False,
                        diagnostics: list[tuple[int, str]] | None = None) -> tuple[list[FunctionSpan], bool]:
    """返回名称、类型、原始物理行范围（从零起、右端不含）和部分统计标记。"""
    source = source.replace("\r\n", "\n")
    cython = language == "cython"
    spans, cython_partial = _cython_spans(source, diagnostics) if cython else ([], False)
    if cython and not include_lambda:
        return spans, cython_partial
    name = "python" if cython else _GRAMMARS[language]
    splice_offsets: list[int] = []
    if name in {"c", "cpp"}:
        source, splices, _ = _splice_c_source(source)
        previous = byte_offset = 0
        for offset in splices:
            byte_offset += len(source[previous:offset].encode("utf-8"))
            splice_offsets.append(byte_offset)
            previous = offset
    grammar, query = _grammar(name)
    parser = Parser(grammar)
    raw = source.encode("utf-8")
    analysis_source = _normalize_c_macros(raw) if name in {"c", "cpp"} else raw
    # The C/C++ grammar expects a line terminator on the last directive. Add it
    # to the parser input after line splicing so the original ranges stay intact.
    append_newline = name in {"c", "cpp"} and bool(raw) and not raw.endswith(b"\n")
    if append_newline:
        analysis_source += b"\n"
    if name == "c":
        analysis_source = _mask_msvc_c_statements(analysis_source)
    elif name == "cpp":
        analysis_source = _mask_mfc_try(analysis_source)
    tree = parser.parse(analysis_source)
    if tree.root_node.has_error and name in {"c", "cpp"}:
        stripped = _strip_c_annotations(source).encode("utf-8")
        stripped = _mask_msvc_c_statements(_normalize_c_macros(stripped))
        if name == "cpp":
            stripped = _mask_mfc_try(_mask_mfc_maps(stripped))
        if append_newline:
            stripped += b"\n"
        if stripped != analysis_source:
            analysis_source = stripped
            tree = parser.parse(analysis_source)
    if name == "c":
        restored, splice_offsets = _restore_implicit_main(analysis_source, tree.root_node, splice_offsets)
        if restored != analysis_source:
            analysis_source = restored
            tree = parser.parse(analysis_source)
    elif name == "java" and tree.root_node.has_error:
        stripped = _mask_java_case_alternatives(analysis_source)
        if stripped != analysis_source:
            analysis_source = stripped
            tree = parser.parse(analysis_source)
    root = tree.root_node
    partial = cython_partial if cython else root.has_error
    newlines = [match.start() for match in re.finditer(b"\n", analysis_source)]
    if diagnostics is not None and partial and not cython:
        diagnostics.extend(_syntax_diagnostics(root, newlines, splice_offsets, analysis_source, name in {"c", "cpp"}))
    count_lambdas = include_lambda and name in _LAMBDA_NODES
    found = dict(_lambda_spans(root, name, newlines, splice_offsets)) if count_lambdas else {}
    if not cython:
        found.update(_named_spans(root, query, analysis_source, name, suffix, newlines, splice_offsets))
    if partial and name in {"c", "cpp"}:
        recovered: dict[tuple[int, str], FunctionSpan] = {}
        conflicting: set[tuple[int, str]] = set()
        for view in _c_branch_views(analysis_source):
            branch = parser.parse(view).root_node
            for key, span in _named_spans(branch, query, view, name, suffix, newlines, splice_offsets):
                existing = found.get(key)
                if span.uncertain or (existing is not None and not existing.uncertain):
                    continue
                previous = recovered.get(key)
                if previous and (previous.start, previous.end) != (span.start, span.end):
                    conflicting.add(key)
                if previous is None or span.end > previous.end:
                    recovered[key] = span
            if count_lambdas:
                for key, span in _lambda_spans(branch, name, newlines, splice_offsets):
                    found.setdefault(key, span)
        found.update({
            key: FunctionSpan(span.start, span.end, span.name, span.kind, uncertain=True)
            if key in conflicting else span
            for key, span in recovered.items()
        })
    spans.extend(found.values())
    return spans, partial


def function_spans(source: str, language: str, *, suffix: str, include_lambda: bool = False,
                   diagnostics: list[tuple[int, str]] | None = None) -> tuple[list[tuple[int, int]], bool]:
    functions, partial = recognize_functions(source, language, suffix=suffix, include_lambda=include_lambda,
                                              diagnostics=diagnostics)
    return [(item.start, item.end) for item in functions], partial


def count_functions(source: str, language: str, *, suffix: str) -> tuple[int, bool]:
    spans, partial = function_spans(source, language, suffix=suffix)
    return len(spans), partial
