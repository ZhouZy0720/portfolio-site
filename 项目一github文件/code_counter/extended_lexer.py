"""辅助类型只做行分类。按语法识别注释，保留文件原有的物理行。"""

from functools import lru_cache
import re

from tree_sitter import Parser, Query, QueryCursor
from tree_sitter_language_pack import get_language

from .lexer import LexicalNotes, UnsupportedSyntax, _Lexer, count_line_categories
from .models import LineCounts


_PARSED_COMMENTS = {
    "shell": ("bash", ("comment",)), "perl": ("perl", ("comment", "pod")),
    "js": ("javascript", ("comment",)),
}
_BATCH_COMMENT = re.compile(r"^[ \t]*@?(?:rem(?=[ \t\r]|$)|::)", re.IGNORECASE)
_VB_REM = re.compile(r"rem(?=[ \t\r\n]|$)", re.IGNORECASE)
_RAW_TAG = re.compile(r"<(script|style)(?=[ \t\r\n/>])", re.IGNORECASE)
_RAW_CLOSE = {tag: re.compile(r"</" + tag + r"[ \t\r\n]*>", re.IGNORECASE) for tag in ("script", "style")}
_TAG_ATTRIBUTE = re.compile(r"""([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?""")
_LINE_COMMENTS = {"sql": "--", "thrift": "//", "vs-macro": "'", "fd": "!", "tex": "%", "sty": "%"}
_TEX_VERB = re.compile(r"\\verb\*?([^\w\s*])(?=[^\n]*?\1)")
_TEX_VERBATIM = re.compile(r"\\begin\{(verbatim\*?)\}")


def _is_javascript(attributes: str) -> bool:
    settings = {}
    for match in _TAG_ATTRIBUTE.finditer(attributes):
        value = next((part for part in match.groups()[1:] if part is not None), "")
        settings.setdefault(match[1].lower(), value.strip().lower())
    if media_type := settings.get("type"):
        return media_type.split(";", 1)[0].strip() in {
            "text/javascript", "application/javascript", "text/ecmascript", "application/ecmascript",
            "text/jscript", "text/livescript", "module",
        }
    language = settings.get("language", "")
    return not language or language.startswith(("javascript", "jscript", "ecmascript"))


@lru_cache(maxsize=None)
def _comment_query(language: str) -> tuple:
    name, nodes = _PARSED_COMMENTS[language]
    grammar = get_language(name)
    return grammar, Query(grammar, "[" + " ".join(f"({node})" for node in nodes) + "] @comment")


def _parsed_lines(source: str, language: str) -> list[str]:
    grammar, query = _comment_query(language)
    raw = source.encode("utf-8")
    tree = Parser(grammar).parse(raw)
    if tree.root_node.has_error:
        raise UnsupportedSyntax("脚本含无法可靠识别的语法")
    nodes = QueryCursor(query).captures(tree.root_node).get("comment", [])
    parts = []
    end = 0
    for node in sorted(nodes, key=lambda item: item.start_byte):
        if node.start_byte < end:
            continue
        parts.append(raw[end:node.start_byte])
        parts.append(b"\n" * raw[node.start_byte:node.end_byte].count(b"\n"))
        end = node.end_byte
    parts.append(raw[end:])
    cleaned = b"".join(parts).decode("utf-8")
    return _compare_lines(source, cleaned)


def _compare_lines(source: str, cleaned: str) -> list[str]:
    lines = source.split("\n")
    code = cleaned.split("\n")
    if not lines[-1]:
        lines.pop()
    return ["blank" if not original.strip() else "code" if content.strip() else "comment"
            for original, content in zip(lines, code[:len(lines)], strict=True)]


class _ExtendedLexer(_Lexer):
    def delimited(self, opening: str, closing: str, kind: str) -> None:
        self.advance(kind, len(opening))
        end = self.source.find(closing, self.index)
        if end < 0:
            raise UnsupportedSyntax("注释或标签未闭合")
        self.advance(kind, end + len(closing) - self.index)

    def doubled_quote(self, closing: str, *, multiline: bool) -> None:
        self.advance("code")
        while self.index < len(self.source):
            if self.starts(closing * 2):
                self.advance("code", 2)
            elif self.starts(closing):
                self.advance("code")
                return
            elif not multiline and self.starts("\n"):
                break
            else:
                self.advance("code")
        raise UnsupportedSyntax("字符串或引用标识符未闭合")

    def sql_block(self) -> None:
        self.advance("comment", 2)
        depth = 1
        while self.index < len(self.source) and depth:
            if self.starts("/*"):
                depth += 1
                self.advance("comment", 2)
            elif self.starts("*/"):
                depth -= 1
                self.advance("comment", 2)
            else:
                self.advance("comment")
        if depth:
            raise UnsupportedSyntax("SQL 块注释未闭合")

    def htc_script(self, end: int) -> None:
        raw = self.source[self.index:end].encode("utf-8")
        grammar, query = _comment_query("js")
        tree = Parser(grammar).parse(raw)
        comments = QueryCursor(query).captures(tree.root_node).get("comment", [])
        previous = 0
        for node in sorted(comments, key=lambda item: item.start_byte):
            self.advance("code", len(raw[previous:node.start_byte].decode("utf-8")))
            self.advance("comment", len(raw[node.start_byte:node.end_byte].decode("utf-8")))
            previous = node.end_byte
        self.advance("code", end - self.index)

    def markup(self, language: str) -> None:
        while self.index < len(self.source):
            if self.starts("<!--"):
                self.delimited("<!--", "-->", "comment")
            elif self.starts("<![CDATA["):
                self.delimited("<![CDATA[", "]]>", "code")
            elif self.starts("<") and self.index + 1 < len(self.source) and (
                self.source[self.index + 1].isalpha() or self.source[self.index + 1] in "/!?"
            ):
                raw = _RAW_TAG.match(self.source, self.index)
                self.advance("code")
                while self.index < len(self.source) and not self.starts(">"):
                    char = self.source[self.index]
                    if char in "\"'":
                        self.delimited(char, char, "code")
                    else:
                        self.advance("code")
                if self.index == len(self.source):
                    raise UnsupportedSyntax("HTML 标签未闭合")
                self.advance("code")
                if raw and self.source[self.index - 2:self.index] != "/>":
                    closing = _RAW_CLOSE[raw[1].lower()].search(self.source, self.index)
                    if closing is None:
                        raise UnsupportedSyntax("HTML 脚本或样式区块未闭合")
                    if (language == "htc" and raw[1].lower() == "script"
                            and _is_javascript(self.source[raw.end():self.index - 1])):
                        self.htc_script(closing.start())
                    self.advance("code", closing.end() - self.index)
            else:
                self.advance("code")

    def auxiliary(self, language: str) -> None:
        if language in {"html", "htc"}:
            self.markup(language)
            return
        if language in {"idl", "rc", "installscript"}:
            self.c_style_code(language)
            return
        line_comment = _LINE_COMMENTS.get(language)
        statement_start = True
        while self.index < len(self.source):
            char = self.source[self.index]
            if language in {"tex", "sty"} and char == "\\":
                verbatim = _TEX_VERBATIM.match(self.source, self.index)
                verb = _TEX_VERB.match(self.source, self.index)
                if self.starts("\\\\") or self.starts("\\%"):
                    self.advance("code", 2)
                elif verbatim:
                    self.delimited(verbatim[0], "\\end{" + verbatim[1] + "}", "code")
                elif verb:
                    self.delimited(verb[0], verb[1], "code")
                else:
                    self.advance("code")
            elif language == "sql" and self.starts("/*"):
                self.sql_block()
            elif language in {"css", "thrift"} and self.starts("/*"):
                self.block_comment()
            elif line_comment and self.starts(line_comment):
                self.line_comment(len(line_comment))
            elif language == "thrift" and char == "#":
                self.line_comment(1)
            elif language == "vs-macro" and statement_start and _VB_REM.match(self.source, self.index):
                self.line_comment(3)
            elif (language in {"css", "thrift"} and char in "\"'"):
                self.quoted(char)
            elif language == "sql" and char in "\"'[":
                self.doubled_quote("]" if char == "[" else char, multiline=True)
                statement_start = False
            elif (language == "vs-macro" and char == '"') or (language == "fd" and char in "\"'"):
                self.doubled_quote(char, multiline=False)
                statement_start = False
            else:
                if char == "\n" or (language == "vs-macro" and char == ":"):
                    statement_start = True
                elif not char.isspace():
                    statement_start = False
                self.advance("code")


def _make_lines(source: str) -> list[str]:
    lexer = _ExtendedLexer(source, source, (), LexicalNotes())
    recipe = False
    while lexer.index < len(source):
        char = source[lexer.index]
        if lexer.index == 0 or source[lexer.index - 1] == "\n":
            recipe = char == "\t"
        if char == "#" and not recipe:
            lexer.line_comment(1)
            # A continued make comment consumes the following recipe or rule line.
            while lexer.index < len(source):
                line_start = source.rfind("\n", 0, lexer.index) + 1
                line = source[line_start:lexer.index].rstrip("\r")
                if (len(line) - len(line.rstrip("\\"))) % 2 == 0:
                    break
                lexer.advance("comment")
                lexer.line_comment(0)
        elif char == "\\" and lexer.index + 1 < len(source) and not recipe:
            lexer.advance("code", 2)
        else:
            lexer.advance("code")
    return lexer.categories()


def count_extended_lines(source: str, language: str) -> LineCounts:
    if language in {"shell", "perl"}:
        categories = _parsed_lines(source, language)
    elif language == "batch":
        cleaned = "\n".join("" if _BATCH_COMMENT.match(line) else line for line in source.split("\n"))
        categories = _compare_lines(source, cleaned)
    elif language == "make":
        categories = _make_lines(source)
    else:
        lexer = _ExtendedLexer(source, source, (), LexicalNotes())
        lexer.auxiliary(language)
        categories = lexer.categories()
    return count_line_categories(categories)
