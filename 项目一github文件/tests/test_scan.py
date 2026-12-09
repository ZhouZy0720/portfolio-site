import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from code_counter.models import MAX_FILE_BYTES, ScanConfig
from code_counter.scanner import ScanInputError, scan


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def put(self, name: str, data: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_empty_directory_and_missing_root(self):
        result = scan(ScanConfig(self.root))
        self.assertEqual((result.discovered, len(result.files), len(result.skipped), len(result.failed)), (0, 0, 0, 0))
        with self.assertRaises(ScanInputError):
            scan(ScanConfig(self.root / "missing"))

    def test_default_exclusion_user_exclusion_language_mapping_and_aggregates(self):
        self.put("src/main.py", b"x = 1\n# note\n")
        self.put("src/header.h", b"#define X 1\n")
        self.put("src/example.hpp", b"int x;\n")
        self.put("tests/check.py", b"assert True\n")
        self.put("extra.py", b"x = 2\n")
        self.put("node_modules/dep.js", b"const x = 1;\n")
        self.put("src/unknown.txt", b"content")
        result = scan(ScanConfig(self.root, ("tests", "extra.py"), frozenset({"py", "c-cpp"})))
        self.assertEqual(result.discovered, 5)
        self.assertEqual(len(result.files), 3)
        self.assertEqual({item.language for item in result.files}, {"py", "c-cpp"})
        self.assertEqual({item.reason_code for item in result.skipped}, {"EXCLUDED", "NON_SOURCE"})
        overall, languages, directories = result.aggregates()
        self.assertEqual(overall.counts.total, 4)
        self.assertEqual(overall.files, 3)
        self.assertEqual(directories["."].counts.total, 4)
        self.assertEqual(directories["src"].counts.total, 4)
        self.assertEqual(languages["c-cpp"].files, 2)

    def test_git_configuration_files_are_skipped_as_configuration(self):
        self.put(".gitattributes", b"*.py text\n")
        self.put("src/.gitmodules", b'[submodule "lib"]\n    path = lib\n')
        self.put("main.py", b"answer = 42\n")
        result = scan(ScanConfig(self.root))
        self.assertEqual(result.discovered, 3)
        self.assertEqual([item.relative_path for item in result.files], ["main.py"])
        self.assertEqual(
            {item.relative_path: (item.reason_code, item.category) for item in result.skipped},
            {".gitattributes": ("NON_SOURCE", "configuration"),
             "src/.gitmodules": ("NON_SOURCE", "configuration")},
        )
        self.assertEqual(result.aggregates()[0].counts.code, 1)

    def test_unlocated_function_warning_keeps_file_counts_and_explains_the_status(self):
        path = self.put("sample.cpp", b"int count = 1;")
        with patch("code_counter.scanner.recognize_functions", return_value=([], True)):
            item = scan(ScanConfig(path)).files[0]
        self.assertEqual(item.counts.code, 1)
        self.assertTrue(item.function_count_partial)
        diagnostics = item.as_dict()["function_diagnostics"]
        self.assertEqual(len(diagnostics), 1)
        self.assertIsNone(diagnostics[0]["line"])
        self.assertIn("未能定位", diagnostics[0]["reason"])

    def test_exact_size_limit_bom_binary_and_encoding(self):
        code = b"answer = 42\n"
        self.put("exact.py", code + b" " * (MAX_FILE_BYTES - len(code)))
        self.put("large.py", b" " * (MAX_FILE_BYTES + 1))
        self.put("bom.py", b"\xef\xbb\xbf# ok\n")
        self.put("bad.py", b"\xff")
        self.put("binary.py", b"a\x00b")
        result = scan(ScanConfig(self.root))
        self.assertEqual(len(result.files), 2)
        exact = next(item for item in result.files if item.relative_path == "exact.py")
        self.assertEqual((exact.counts.total, exact.counts.code, exact.counts.blank), (2, 1, 1))
        self.assertEqual(
            {item.reason_code for item in result.skipped},
            {"TOO_LARGE", "BINARY_CONTENT", "NON_UTF8"},
        )

    def test_ascii_control_bytes_are_binary_but_normal_whitespace_is_text(self):
        self.put("control.py", bytes([1, 2, 3, 10]))
        self.put("tabs_crlf.py", b"\tvalue = 1\r\n")
        self.put("form_feed.py", b"\fvalue = 2\n")
        result = scan(ScanConfig(self.root))
        self.assertEqual(len(result.files), 2)
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(result.skipped[0].relative_path, "control.py")
        self.assertEqual(result.skipped[0].reason_code, "BINARY_CONTENT")
        self.assertIn("0x01", result.skipped[0].reason_text)
        self.assertEqual(result.aggregates()[0].counts.code, 2)

    def test_all_frozen_language_extensions(self):
        samples = {
            "a.py": b"x=1", "b.java": b"class B {}", "c.js": b"const x=1;",
            "d.c": b"int x;", "e.cpp": b"int x;", "f.h": b"#define X 1",
            "g.hpp": b"int x;", "types.pyi": b"def answer() -> int: ...", "no-extension": b"unknown",
        }
        for name, data in samples.items():
            self.put(name, data)
        result = scan(ScanConfig(self.root))
        self.assertEqual(
            {item.language for item in result.files},
            {"py", "java", "js", "c", "cpp", "c-cpp"},
        )
        self.assertEqual(len(result.files), 8)
        stub = next(item for item in result.files if item.relative_path == "types.pyi")
        self.assertEqual((stub.language, stub.counts.code), ("py", 1))
        self.assertEqual(result.skipped[0].reason_code, "UNKNOWN_LANGUAGE")

    def test_file_read_failures_are_local_but_internal_bugs_escape(self):
        self.put("good.py", b"print(1)\n")
        self.put("permission.py", b"print(2)\n")
        self.put("vanished.py", b"print(3)\n")
        from code_counter.scanner import read_source as real_read

        def simulated_read(path):
            if path.name == "permission.py":
                raise PermissionError("denied")
            if path.name == "vanished.py":
                raise FileNotFoundError("gone")
            return real_read(path)

        with patch("code_counter.scanner.read_source", side_effect=simulated_read):
            result = scan(ScanConfig(self.root))
        self.assertEqual((result.discovered, len(result.files), len(result.failed)), (3, 1, 2))
        self.assertEqual({item.reason_code for item in result.failed}, {"PERMISSION_DENIED", "FILE_DISAPPEARED"})
        self.assertTrue(result.partial)
        with patch("code_counter.scanner.classify_lines", side_effect=AssertionError("bug")):
            with self.assertRaisesRegex(AssertionError, "bug"):
                scan(ScanConfig(self.root))

    def test_single_file_path_and_progress(self):
        target = self.put("deep/example.py", b"x = 1")
        progress = []
        result = scan(ScanConfig(target), progress.append)
        self.assertEqual(progress, [1])
        self.assertEqual(result.files[0].relative_path, "example.py")

    def test_invalid_exclude_and_file_symlink(self):
        self.put("target.py", b"x=1")
        with self.assertRaises(ScanInputError):
            scan(ScanConfig(self.root, ("[bad",)))
        link = self.root / "link.py"
        try:
            link.symlink_to(self.root / "target.py")
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不能创建符号链接")
        result = scan(ScanConfig(self.root))
        self.assertEqual(len(result.files), 1)
        self.assertEqual(result.skipped[0].reason_code, "SYMLINK")


if __name__ == "__main__":
    unittest.main()
