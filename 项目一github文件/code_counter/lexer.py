"""保守的逐字符词法分类：不确定时拒绝整个文件，不输出部分行数。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import LineCounts


class UnsupportedSyntax(ValueError):
    """源文件包含无法可靠分类的结构。"""


_CPP_RAW_START = re.compile(r'(?:u8|u|U|L)?R"')
_JS_REGEX_PREFIX_WORDS = {
    "return", "throw", "case", "delete", "typeof", "void", "new",
    "yield", "await", "else", "do", "in", "instanceof", "of",
}
_JS_CONTROL_WORDS = {"if", "while", "for", "with", "switch", "catch"}
_C_LANGUAGES = {"c", "cpp", "c-cpp"}
_C_CONTINUATION = re.compile(r"\\\r?\n")
_CS_RAW_START = re.compile(r'"{3,}')


@dataclass
class LexicalNotes:
    continuation_lines: tuple[int, ...] = ()
    physical_line_count: int | None = None
    spliced_line_count: int | None = None
    python_crlf_lines: list[int] = field(default_factory=list)


def _splice_c_source(source: str) -> tuple[str, tuple[int, ...], tuple[int, ...]]:
    parts: list[str] = []
    boundaries: list[int] = []
    lines: list[int] = []
    start, logical_offset, physical_line = 0, 0, 1
    for mark in _C_CONTINUATION.finditer(source):
        part = source[start:mark.start()]
        parts.append(part)
        logical_offset += len(part)
        physical_line += part.count("\n")
        boundaries.append(logical_offset)
        lines.append(physical_line)
        physical_line += 1
        start = mark.end()
    if not boundaries:
        return source, (), ()
    return "".join((*parts, source[start:])), tuple(boundaries), tuple(lines)


class _Lexer:
    def __init__(self, source: str, original: str, splices: tuple[int, ...], notes: LexicalNotes):
        self.source = source
        self.index = 0
        self.line = 0
        self.rows = original.split("\n") if original else []
        if self.rows and self.rows[-1] == "":
            self.rows.pop()
        self.code = [False] * len(self.rows)
        self.comment = [False] * len(self.rows)
        self.template_depth = 0
        self.notes = notes
        self.pending_splices = iter(splices)
        self.next_splice = next(self.pending_splices, None)
        self.logical_kind: str | None = None

    def cross_splices(self, kind: str | None) -> None:
        while self.next_splice == self.index:
            # A line containing only the removed marker inherits its lexical context.
            # A line with actual tokens already has the classification it needs.
            if not (self.code[self.line] or self.comment[self.line]):
                target = self.comment if kind == "comment" else self.code
                target[self.line] = True
            self.line += 1
            self.next_splice = next(self.pending_splices, None)

    def starts(self, token: str) -> bool:
        return self.source.startswith(token, self.index)

    def advance(self, kind: str | None, count: int = 1) -> None:
        for _ in range(count):
            char = self.source[self.index]
            if self.next_splice == self.index:
                self.cross_splices(self.logical_kind if char == "\n" else kind)
            if char == "\n":
                self.line += 1
                self.logical_kind = None
            elif not char.isspace():
                if kind == "code":
                    self.code[self.line] = True
                elif kind == "comment":
                    self.comment[self.line] = True
                self.logical_kind = kind
            self.index += 1

    def line_comment(self, marker_size: int) -> None:
        self.advance("comment", marker_size)
        while self.index < len(self.source) and self.source[self.index] != "\n":
            self.advance("comment")

    def block_comment(self) -> None:
        self.advance("comment", 2)
        while self.index < len(self.source):
            if self.starts("*/"):
                self.advance("comment", 2)
                return
            self.advance("comment")
        raise UnsupportedSyntax("块注释未闭合")

    def quoted(self, quote: str, *, triple: bool = False, python: bool = False) -> None:
        delimiter = quote * (3 if triple else 1)
        self.advance("code", len(delimiter))
        while self.index < len(self.source):
            if self.source[self.index] == "\\":
                if self.index + 1 >= len(self.source):
                    raise UnsupportedSyntax("字符串末尾的转义符不完整")
                if self.starts("\\\r\n"):
                    if python and not triple:
                        self.notes.python_crlf_lines.append(self.line + 1)
                    self.advance("code", 3)
                else:
                    self.advance("code", 2)
                continue
            if self.starts(delimiter):
                self.advance("code", len(delimiter))
                return
            if self.source[self.index] == "\n" and not triple:
                raise UnsupportedSyntax("普通字符串跨行但未使用合法续行")
            self.advance("code")
        raise UnsupportedSyntax("字符串未闭合")

    def regex_literal(self) -> None:
        self.advance("code")  # opening slash
        in_character_class = False
        while self.index < len(self.source):
            char = self.source[self.index]
            if char == "\n":
                raise UnsupportedSyntax("JavaScript 正则字面量未闭合")
            if char == "\\":
                if self.index + 1 >= len(self.source):
                    raise UnsupportedSyntax("JavaScript 正则转义符不完整")
                self.advance("code", 2)
                continue
            if char == "[":
                in_character_class = True
            elif char == "]":
                in_character_class = False
            elif char == "/" and not in_character_class:
                self.advance("code")
                while self.index < len(self.source) and self.source[self.index].isalpha():
                    self.advance("code")
                return
            self.advance("code")
        raise UnsupportedSyntax("JavaScript 正则字面量未闭合")

    def template(self) -> None:
        self.template_depth += 1
        if self.template_depth > 64:
            raise UnsupportedSyntax("JavaScript 模板字符串嵌套超过安全上限 64 层")
        try:
            self.advance("code")  # opening backtick
            while self.index < len(self.source):
                if self.source[self.index] == "\\":
                    if self.index + 1 >= len(self.source):
                        raise UnsupportedSyntax("模板字符串转义符不完整")
                    self.advance("code", 2)
                elif self.starts("${"):
                    self.advance("code", 2)
                    self.js_code(stop_at_template_brace=True)
                elif self.source[self.index] == "`":
                    self.advance("code")
                    return
                else:
                    self.advance("code")
            raise UnsupportedSyntax("JavaScript 模板字符串未闭合")
        finally:
            self.template_depth -= 1

    def python_code(self) -> None:
        while self.index < len(self.source):
            char = self.source[self.index]
            if char == "#":
                self.line_comment(1)
            elif char in ("'", '"'):
                self.quoted(char, triple=self.starts(char * 3), python=True)
            else:
                self.advance("code")

    def c_style_code(self, language: str) -> None:
        while self.index < len(self.source):
            char = self.source[self.index]
            if self.starts("//"):
                self.line_comment(2)
            elif self.starts("/*"):
                self.block_comment()
            elif language in _C_LANGUAGES and _CPP_RAW_START.match(self.source, self.index):
                raise UnsupportedSyntax("C/C++ 原始字符串暂无法可靠分类")
            elif language == "cs" and (self.starts('$"') or self.starts('$@"') or self.starts('@$"')):
                raise UnsupportedSyntax("C# 插值字符串暂无法可靠分类")
            elif language == "cs" and self.starts('@"'):
                self.csharp_verbatim_string()
            elif language == "cs" and (opening := _CS_RAW_START.match(self.source, self.index)):
                self.csharp_raw_string(opening.group())
            elif language == "java" and self.starts('"""'):
                self.quoted('"', triple=True)
            elif char in ("'", '"'):
                self.quoted(char)
            else:
                self.advance("code")

    def csharp_verbatim_string(self) -> None:
        self.advance("code", 2)
        while self.index < len(self.source):
            if self.starts('""'):
                self.advance("code", 2)
            elif self.starts('"'):
                self.advance("code")
                return
            else:
                self.advance("code")
        raise UnsupportedSyntax("C# 逐字字符串未闭合")

    def csharp_raw_string(self, delimiter: str) -> None:
        self.advance("code", len(delimiter))
        end = self.source.find(delimiter, self.index)
        if end < 0:
            raise UnsupportedSyntax("C# 原始字符串未闭合")
        self.advance("code", end - self.index + len(delimiter))

    def js_code(self, *, stop_at_template_brace: bool = False) -> None:
        expect_expression = True
        previous_word = ""
        previous_kind = ""
        control_parens: list[bool] = []
        brace_depth = 0
        while self.index < len(self.source):
            char = self.source[self.index]
            if char.isspace():
                self.advance(None)
                continue
            if self.starts("//"):
                self.line_comment(2)
                continue
            if self.starts("/*"):
                self.block_comment()
                continue
            if char in ("'", '"'):
                self.quoted(char)
                expect_expression = False
                previous_kind = "value"
            elif char == "`":
                self.template()
                expect_expression = False
                previous_kind = "value"
            elif char == "/":
                if expect_expression:
                    self.regex_literal()
                    expect_expression = False
                    previous_kind = "value"
                elif previous_kind == "brace_close":
                    raise UnsupportedSyntax("JavaScript 花括号后的斜杠存在正则/除法歧义")
                else:
                    self.advance("code", 2 if self.starts("/=") else 1)
                    expect_expression = True
                    previous_kind = "operator"
            elif char.isalpha() or char in "_$":
                start = self.index
                while self.index < len(self.source) and (
                    self.source[self.index].isalnum() or self.source[self.index] in "_$"
                ):
                    self.advance("code")
                previous_word = self.source[start:self.index]
                expect_expression = previous_word in _JS_REGEX_PREFIX_WORDS
                previous_kind = "word"
                continue
            elif char.isdigit():
                while self.index < len(self.source) and (
                    self.source[self.index].isalnum() or self.source[self.index] in "._"
                ):
                    self.advance("code")
                expect_expression = False
                previous_kind = "value"
            elif char == "(":
                control_parens.append(previous_word in _JS_CONTROL_WORDS)
                self.advance("code")
                expect_expression = True
                previous_kind = "open"
            elif char == ")":
                if not control_parens:
                    raise UnsupportedSyntax("JavaScript 圆括号不匹配")
                control = control_parens.pop()
                self.advance("code")
                expect_expression = control
                previous_kind = "control_close" if control else "close"
            elif char == "{":
                brace_depth += 1
                self.advance("code")
                expect_expression = True
                previous_kind = "open"
            elif char == "}":
                if stop_at_template_brace and brace_depth == 0:
                    self.advance("code")
                    return
                if brace_depth == 0:
                    raise UnsupportedSyntax("JavaScript 花括号不匹配")
                brace_depth -= 1
                self.advance("code")
                expect_expression = False
                previous_kind = "brace_close"
            elif char == "[":
                self.advance("code")
                expect_expression = True
                previous_kind = "open"
            elif char == "]":
                self.advance("code")
                expect_expression = False
                previous_kind = "close"
            else:
                self.advance("code")
                expect_expression = char not in "."
                previous_kind = "operator"
            previous_word = ""
        if stop_at_template_brace:
            raise UnsupportedSyntax("JavaScript 模板插值未闭合")
        if control_parens or brace_depth > 0:
            raise UnsupportedSyntax("JavaScript 括号或花括号未闭合")

    def categories(self) -> list[str]:
        self.cross_splices(self.logical_kind)
        result = []
        for index, row in enumerate(self.rows):
            if not row.strip():
                result.append("blank")
            elif self.code[index]:
                result.append("code")
            elif self.comment[index]:
                result.append("comment")
            else:
                raise AssertionError(f"第 {index + 1} 行未被词法分析器分类")
        return result


def classify_lines(source: str, language: str, *, notes: LexicalNotes | None = None) -> list[str]:
    """返回每个物理行的 blank/comment/code；无法可靠分类时抛出异常。"""
    notes = notes if notes is not None else LexicalNotes()
    original = source
    splices: tuple[int, ...] = ()
    if language in _C_LANGUAGES:
        source, splices, notes.continuation_lines = _splice_c_source(source)
        if splices:
            notes.physical_line_count = original.count("\n") + int(not original.endswith("\n"))
            notes.spliced_line_count = source.count("\n") + int(bool(source) and not source.endswith("\n"))
    lexer = _Lexer(source, original, splices, notes)
    if language in {"py", "cython"}:
        lexer.python_code()
    elif language == "js":
        lexer.js_code()
    elif language in _C_LANGUAGES | {"java", "cs"}:
        lexer.c_style_code(language)
    else:
        raise ValueError(f"不支持的语言标识: {language}")
    return lexer.categories()


def count_lines(source: str, language: str, *, notes: LexicalNotes | None = None) -> LineCounts:
    return count_line_categories(classify_lines(source, language, notes=notes))


def count_line_categories(categories: list[str]) -> LineCounts:
    return LineCounts(
        total=len(categories),
        blank=categories.count("blank"),
        comment=categories.count("comment"),
        code=categories.count("code"),
    )
