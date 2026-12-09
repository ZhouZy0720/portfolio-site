import unittest

from code_counter.extended_lexer import count_extended_lines
from code_counter.lexer import LexicalNotes, UnsupportedSyntax, classify_lines, count_lines
from code_counter.models import LineCounts


class EmbeddedScriptTests(unittest.TestCase):
    def test_htc_preserves_code_on_lines_with_strings_regex_and_comments(self):
        source = (
            "<script> // inline\r\n"
            "  // comment\r\n"
            "  /* block\r\n"
            "     comment */\r\n"
            "  let url = 'https://example.com'; // inline\r\n"
            "  let matcher = /https?:\\/\\//;\r\n"
            "\r\n"
            "</script>\r\n"
        )
        self.assertEqual(count_extended_lines(source, "htc").as_dict(),
                         {"total": 8, "blank": 1, "comment": 3, "code": 4})

    def test_htc_respects_explicit_script_type(self):
        template = '<script data-note="type=example" type="{}">\n// comment\n</script>\n'
        self.assertEqual(count_extended_lines(template.format("text/javascript"), "htc").comment, 1)
        self.assertEqual(count_extended_lines(template.format("text/vbscript"), "htc").comment, 0)

class LexerTests(unittest.TestCase):
    def test_inconsistent_line_counts_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "恒等式不成立"):
            LineCounts(total=2, blank=1, comment=1, code=1)
        with self.assertRaisesRegex(ValueError, "不能为负数"):
            LineCounts(total=0, blank=-1, comment=1, code=0)

    def test_physical_lines_and_invariant(self):
        cases = [
            ("", (0, 0, 0, 0)),
            ("\n", (1, 1, 0, 0)),
            ("x", (1, 0, 0, 1)),
            ("x\n", (1, 0, 0, 1)),
            ("x\r\n\r\n", (2, 1, 0, 1)),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                counts = count_lines(source, "py")
                self.assertEqual((counts.total, counts.blank, counts.comment, counts.code), expected)

    def test_python_comments_strings_and_triple_quotes(self):
        source = "# only\nx = '# not comment' # tail\n'''\n# string text\n\n'''\n"
        self.assertEqual(
            classify_lines(source, "py"),
            ["comment", "code", "code", "code", "blank", "code"],
        )
        self.assertEqual(classify_lines('x = "\\\"#"\n', "py"), ["code"])

    def test_c_and_cpp(self):
        source = '#include <stdio.h>\n/* first\n   middle\n*/ int x; // tail\nchar *s="//";\n'
        self.assertEqual(
            classify_lines(source, "c"),
            ["code", "comment", "comment", "code", "code"],
        )
        with self.assertRaisesRegex(UnsupportedSyntax, "原始字符串"):
            count_lines('auto s = R"tag(// not comment)tag";', "cpp")

    def test_c_continuation_retains_physical_lines(self):
        notes = LexicalNotes()
        source = "/\\\r\n/ comment\\\ncontinues\n#define SUM 1 + \\\n2\n"
        self.assertEqual(classify_lines(source, "c", notes=notes), ["comment"] * 3 + ["code"] * 2)
        self.assertEqual(notes.continuation_lines, (1, 2, 4))
        self.assertEqual((notes.physical_line_count, notes.spliced_line_count), (5, 2))
        self.assertEqual(classify_lines("// note\\\n\\\n\n", "cpp"), ["comment", "comment", "blank"])
        self.assertEqual(classify_lines("x\\\n", "c"), ["code"])

    def test_csharp_and_cython_string_and_comment_rules(self):
        source = 'var a = @"\n// text "" quote\n";\nvar b = """\n/* text */\n""";\n// comment\n'
        self.assertEqual(classify_lines(source, "cs"), ["code"] * 6 + ["comment"])
        self.assertEqual(classify_lines('cdef int n = 1\n# comment\ns = "# text"\n', "cython"),
                         ["code", "comment", "code"])

    def test_java_text_block_and_javadoc(self):
        source = '/** docs */\nString text = """\n// still string\n\n""";\n'
        self.assertEqual(
            classify_lines(source, "java"),
            ["comment", "code", "code", "blank", "code"],
        )

    def test_javascript_regex_division_template_and_comments(self):
        source = (
            'const r = /https?:\\/\\/example[/*]/; // tail\n'
            'const average = total / count;\n'
            'const s = `line one\n// template text ${1 + 2}\n`;\n'
            'if (ok) /a\\/b/.test(s);\n'
        )
        self.assertEqual(classify_lines(source, "js"), ["code"] * 6)
        self.assertEqual(
            classify_lines("const x = `${1 + /* note */ 2}`;", "js"),
            ["code"],
        )
        with self.assertRaisesRegex(UnsupportedSyntax, "正则字面量"):
            count_lines("const r = /unterminated", "js")
        with self.assertRaisesRegex(UnsupportedSyntax, "歧义"):
            count_lines("const x = {} /maybe/", "js")

    def test_unclosed_structures_are_not_partially_counted(self):
        for source, language in [
            ("/* never closes", "java"),
            ("''' never closes", "py"),
            ("`never closes", "js"),
            ("const x = `${1 + 2`", "js"),
        ]:
            with self.subTest(language=language, source=source):
                with self.assertRaises(UnsupportedSyntax):
                    count_lines(source, language)


if __name__ == "__main__":
    unittest.main()
