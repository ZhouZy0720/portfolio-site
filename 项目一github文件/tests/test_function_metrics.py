import unittest

from code_counter.function_metrics import count_functions, function_spans, recognize_functions


class FunctionMetricsTests(unittest.TestCase):
    def test_python_ranges_end_at_last_statement_and_names_are_retained(self):
        source = (
            "@decorator\r\n"
            "async def measured():\r\n"
            "    # Included before the last statement\r\n"
            "    if True:\r\n"
            "        return lambda x: (\r\n"
            "            x + 1\r\n"
            "        )\r\n"
            "\r\n"
            "        # Excluded even inside a nested block\r\n"
            "    # Excluded at the function's indentation\r\n"
        )
        spans, partial = recognize_functions(source, "py", suffix=".py", include_lambda=True)
        self.assertFalse(partial)
        self.assertEqual({item.name: (item.start + 1, item.end) for item in spans},
                         {"measured": (2, 7), "（匿名）": (5, 7)})

    def test_names_preserve_original_ranges_for_other_languages(self):
        samples = (
            ("cpp", ".cpp", "int Example::compute() { return 1; }", "Example::compute"),
            ("java", ".java", "class A { void compute() {} }", "compute"),
            ("cs", ".cs", "class A { void Compute() {} }", "Compute"),
            ("js", ".js", "const compute = () => 1;", "compute"),
            ("cython", ".pyx", "cpdef int compute():\n    return 1\n", "compute"),
        )
        for language, suffix, source, name in samples:
            with self.subTest(language=language):
                spans, partial = recognize_functions(source, language, suffix=suffix)
                self.assertFalse(partial)
                self.assertEqual([item.name for item in spans], [name])

    def test_msvc_handlers_and_inline_asm_keep_real_function_ranges(self):
        source = "\n".join((
            '#define MESSAGE "__except (bad) { }"',
            "int guarded(void) {",
            '    const char *label = "é __asm { __try }";',
            "    __try {",
            "        _asm",
            "        {",
            "            mov eax, eax ; ignored brace }",
            "        }",
            "    } __except (filter()) {",
            "        return 0;",
            "    }",
            "    return 1;",
            "}",
            "void cleanup(void) {",
            "    __try { __asm { nop } } __finally { done(); }",
            "}",
            "/* __asm { } */",
            "void next(void) {}",
        ))
        spans, partial = function_spans(source, "c", suffix=".c")
        self.assertEqual((sorted(spans), partial), ([(1, 13), (13, 16), (17, 18)], False))

    def test_function_ranges_cover_original_physical_lines(self):
        c = "// é\nint n; \\\nint f(\\\r\nvoid) {\n    return 1;\n}\n"
        self.assertEqual(function_spans(c, "c", suffix=".c"), ([(2, 6)], False))
        cython = "cdef int f():\n    def nested():\n        return 1\n\n    # comment\n    return nested()\n\nx = 1\n"
        spans, partial = function_spans(cython, "cython", suffix=".pyx")
        self.assertEqual((sorted(spans), partial), ([(0, 6), (1, 3)], False))

    def test_counts_implementations_by_language(self):
        samples = (
            ("py", ".py", "# def comment(): ...\nasync def f():\n    def inner(): pass\n    return inner\n", 2),
            ("py", ".pyi", "def declared() -> int: ...\ndef implemented() -> int: return 1\n", 1),
            ("c", ".c", "int f(int);\nint f\\\n(int a) { return a; }\n", 1),
            ("cpp", ".cpp", "class A { public: A() {} ~A() {} void f(); }; void A::f() {}", 3),
            ("cpp", ".cpp", "struct A { A() try {} catch (...) {} operator bool() const { return true; } };", 2),
            ("cpp", ".cpp", "class A {\nDECLARE_MESSAGE_MAP()\npublic: afx_msg void F(); };\nvoid WINAPI A::F() {}", 1),
            ("c-cpp", ".hpp", "inline int impl() { return 0; }\nint declared();", 1),
            ("java", ".java", "interface A { void f(); } record R(int x) { R {} int f() { return x; } }", 2),
            ("cs", ".cs", "abstract class A { abstract void X(); int F() => 1; void M() { int L() => 2; } }", 3),
            ("js", ".js", 'function* g() {} const f = () => 1; [].map(() => 2); "function fake() {}";', 2),
            ("cython", ".pyx", 'cdef extern from "a.h":\n    int ext(int)\ncdef int f(int x): return x\n'
             'cpdef int g(\n    int x):\n    return x\n', 2),
        )
        for language, suffix, source, count in samples:
            with self.subTest(language=language, suffix=suffix):
                self.assertEqual(count_functions(source, language, suffix=suffix), (count, False))

    def test_partial_parse_preserves_recognized_definitions(self):
        self.assertEqual(count_functions("def f():\n    return 1\nx = (\n", "py", suffix=".py"), (1, True))

    def test_mfc_handler_chain_dual_macros_and_com_methods(self):
        source = """DECLARE_INTERFACE_(IExample, IUnknown) {
    STDMETHOD(Declare)() PURE;
};
class Impl {
    STDMETHOD(Execute)(int n) {
        TRY { Run(n); }
        CATCH(Error, error) { Log(error); }
        AND_CATCH_ALL(error) { Reset(); }
        END_CATCH_ALL
        return n;
    }
    STDMETHOD_(int, Invoke)() {
        METHOD_PROLOGUE(Impl, Example)
        TRY_DUAL(IID_Example) { return Run(); }
        CATCH_ALL_DUAL
    }
};
int CATCH(int n) { return n; }
"""
        spans, partial = recognize_functions(source, "c-cpp", suffix=".h")
        self.assertFalse(partial)
        self.assertEqual({s.name: (s.start + 1, s.end) for s in spans},
                         {"Execute": (5, 11), "Invoke": (12, 16), "CATCH": (18, 18)})

    def test_cpp_macros_in_statements_do_not_become_functions(self):
        source = """void load() {
    DEFINE_PROC(p, int*, "foo);", 0);
    DEFINE_PROC_NO_CHECK(q, int*, "bar", 0);
    if FAILED(hr) { return; }
}
"""
        spans, partial = recognize_functions(source, "cpp", suffix=".cpp")
        self.assertFalse(partial)
        self.assertEqual([(s.name, s.start + 1, s.end) for s in spans], [("load", 1, 5)])

    def test_conditionals_recover_enclosing_function_and_keep_branch_definitions(self):
        source = """int outer(void) {
    if (a) {
        yes();
    }
#if ENABLE
    else if (b) {
        middle();
    }
#endif
    else {
        no();
    }
    return 0;
}
#if A
int up(void) { return 1; }
#else
int down(void) { return 2; }
#endif
static int ATTRIBUTE_NONNULL ()
read_value(int *value) { return *value; }
"""
        spans, partial = recognize_functions(source, "c", suffix=".c")
        self.assertTrue(partial)
        self.assertEqual({s.name: (s.start + 1, s.end) for s in spans},
                         {"outer": (1, 14), "up": (16, 16), "down": (18, 18), "read_value": (20, 21)})

    def test_conditional_open_braces_recover_one_definition(self):
        source = """int split(void) {
#if FLAG
    if (good) {
#else
    if (bad) {
#endif
        Run();
    }
    return 1;
}
"""
        spans, partial = recognize_functions(source, "c", suffix=".c")
        self.assertTrue(partial)
        self.assertEqual([(s.name, s.start + 1, s.end) for s in spans], [("split", 1, 10)])

    def test_mfc_maps_preserve_function_ranges(self):
        source = "\n".join((
            "IMPLEMENT_DYNCREATE(View, Base)",
            "BEGIN_MESSAGE_MAP(View, Base)",
            "    ON_COMMAND(ID_EDIT, OnEdit)",
            "END_MESSAGE_MAP()",
            "void View::OnEdit()",
            "{",
            "    __try { Update(); } __finally { Finish(); }",
            "}",
        ))
        self.assertEqual(function_spans(source, "cpp", suffix=".cpp"), ([(4, 8)], False))
        self.assertTrue(function_spans(source.replace("END_MESSAGE_MAP()", ""), "cpp", suffix=".cpp")[1])

    def test_mfc_try_blocks_do_not_absorb_the_next_function(self):
        source = "\n".join((
            "BOOL WINAPI Filter() {",
            "    TRY /* MFC */ {",
            '        log("} END_TRY");',
            "        return Run();",
            "    }",
            "    END_TRY",
            "    return FALSE;",
            "}",
            "static int Next() { return 1; }",
        ))
        spans, partial = recognize_functions(source, "cpp", suffix=".cpp")
        self.assertFalse(partial)
        self.assertEqual([(item.name, item.start + 1, item.end) for item in spans],
                         [("Filter", 1, 8), ("Next", 9, 9)])
        self.assertTrue(function_spans(source.replace("    END_TRY\n", ""), "cpp", suffix=".cpp")[1])

    def test_java_switch_with_multiple_unnamed_patterns_keeps_methods_and_lambdas(self):
        source = "\n".join((
            "class Example {",
            "    int scale(Object value) {",
            "        return switch (value) {",
            "            case java.lang.Integer _,",
            "                 Float _, Double _ -> ((java.util.function.IntSupplier) (() -> 1)).getAsInt();",
            "            default -> 0;",
            "        };",
            "    }",
            "    int next() { return 2; }",
            "}",
        ))
        spans, partial = recognize_functions(source, "java", suffix=".java", include_lambda=True)
        self.assertFalse(partial)
        self.assertEqual({item.name: (item.start + 1, item.end) for item in spans},
                         {"scale": (2, 8), "（匿名）": (5, 5), "next": (9, 9)})

    def test_legacy_c_main_preserves_spliced_lines_and_excludes_calls(self):
        source = (
            "// 原始源码\r\n"
            "#ifdef BUILD_PROGRAM\r\n"
            "main(\\\r\n"
            "int argc, char *argv[])\r\n"
            "{\r\n"
            "    return argc;\r\n"
            "}\r\n"
            "#endif\r\n"
            "int call_main(void) {\r\n"
            "    main(0, 0);\r\n"
            "    return 0;\r\n"
            "}\r\n"
        )
        spans, partial = recognize_functions(source, "c", suffix=".c")
        self.assertFalse(partial)
        self.assertEqual([(item.name, item.start + 1, item.end) for item in spans],
                         [("main", 3, 7), ("call_main", 9, 12)])
        for signature in ("main()", "main(void)"):
            with self.subTest(signature=signature):
                spans, partial = recognize_functions(f"{signature} {{ return 0; }}", "c", suffix=".c")
                self.assertFalse(partial)
                self.assertEqual([item.name for item in spans], ["main"])

    def test_diagnostics_use_original_physical_lines_after_splicing(self):
        source = "int f(\\\r\nvoid) { return 1; }\r\nint broken = ;\r\n"
        diagnostics = []
        spans, partial = function_spans(source, "c", suffix=".c", diagnostics=diagnostics)
        self.assertEqual(spans, [(0, 2)])
        self.assertTrue(partial)
        self.assertTrue(any(line == 3 and reason for line, reason in diagnostics), diagnostics)

    def test_c_family_directives_at_end_of_file_do_not_create_false_warnings(self):
        samples = (
            ("c-cpp", ".h", "#define RESOURCE_ID 1"),
            ("cpp", ".cpp", '#include "stdafx.h"'),
            ("c", ".c", "int working(void) { return 1; }\n#pragma once"),
        )
        for language, suffix, source in samples:
            with self.subTest(language=language):
                diagnostics = []
                spans, partial = function_spans(source, language, suffix=suffix, diagnostics=diagnostics)
                self.assertEqual(spans, [(0, 1)] if language == "c" else [])
                self.assertFalse(partial)
                self.assertEqual(diagnostics, [])

    def test_mfc_export_annotations_preserve_class_and_method_boundaries(self):
        source = (
            'extern "C" AFX_EXT_API void WINAPI init();\n'
            "class AFX_EXT_CLASS View : public Base\n"
            "{\n"
            "    DECLARE_DYNCREATE(View)\n"
            "    void action();\n"
            "};\n"
            "int STDMETHODCALLTYPE View::handler()\n"
            "{ return 1; }\n"
        )
        spans, partial = recognize_functions(source, "cpp", suffix=".cpp")
        self.assertFalse(partial)
        self.assertEqual([(item.name, item.start, item.end) for item in spans], [("View::handler", 6, 8)])

    def test_lambda_selection_counts_each_expression_once(self):
        samples = (
            ("py", ".py", "def f():\n    return lambda x: x\n", 1),
            ("cpp", ".cpp", "int f() { auto inc = [](int x) { return x + 1; }; return inc(1); }", 1),
            ("java", ".java", "class A { void f() { Runnable r = () -> {}; } }", 1),
            ("cs", ".cs", "class A { void F() { System.Action a = () => {}; } }", 1),
            ("js", ".js", "const f = () => 1; [1].map(x => x + 1);", 1),
            ("cython", ".pyx", "cdef int f():\n    inc = lambda x: x + 1\n    return inc(1)\n", 1),
        )
        for language, suffix, source, named in samples:
            with self.subTest(language=language):
                self.assertEqual(len(function_spans(source, language, suffix=suffix)[0]), named)
                spans, partial = function_spans(source, language, suffix=suffix, include_lambda=True)
                self.assertEqual((len(spans), partial), (named + 1, False))
