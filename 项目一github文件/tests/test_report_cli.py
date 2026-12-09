import contextlib
import csv
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from itertools import dropwhile

from code_counter.cli import main
from code_counter.models import FileIssue, ScanConfig, ScanResult
from code_counter.report import CSV_COLUMNS, display, export_report, report_data
from code_counter.scanner import scan


class ReportAndCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "a.py").write_text("# note\nx=1\n", encoding="utf-8")
        (self.root / "b.js").write_text("const x=2;\n", encoding="utf-8")

    def test_json_csv_consistency_bom_and_quote_roundtrip(self):
        result = scan(ScanConfig(self.root))
        special = '原因,含"引号"\n和换行'
        result.skipped.append(FileIssue("odd.txt", "EXCLUDED", special, "SKIP"))
        json_path = self.root / "result.json"
        csv_path = self.root / "result.csv"
        export_report(result, json_path)
        export_report(result, csv_path)
        self.assertFalse(json_path.read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertTrue(csv_path.read_bytes().startswith(b"\xef\xbb\xbf"))
        data = json.loads(json_path.read_text(encoding="utf-8"))
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            contents = list(csv.reader(stream))
        header = contents.index(list(CSV_COLUMNS))
        self.assertEqual(contents[0], ["代码统计总览"])
        self.assertEqual(contents[3][:7], ["3", "2", "2", "0", "1", "0", "0"])
        self.assertEqual(contents[7][:7], ["已选范围总计", "2", "3", "2", "0", "1", "66.7%"])
        self.assertIn(["常规源码 · 按语言汇总"], contents[:header])
        self.assertIn(["按单个函数统计长度"], contents[:header])
        self.assertIn(["按单个源码文件统计长度"], contents[:header])
        self.assertIn(["函数统计口径", "Lambda 和匿名 JavaScript 箭头函数未纳入", "纯声明不计入函数数"],
                      contents[:header])
        self.assertIn(["按纳入状态分组"], contents[:header])
        self.assertIn(["语言与类型占比 · 按有效代码行"], contents[:header])
        rows = [dict(zip(contents[header], row, strict=True)) for row in contents[header + 1:]]
        self.assertEqual(list(data)[:2], ["summary", "aggregates"])
        self.assertEqual(list(data["aggregates"])[:4],
                         ["overall", "source", "languages", "function_lengths"])
        self.assertEqual([(row["scope"], row["scope_key"]) for row in rows[:2]],
                         [("overall", "."), ("category", "source")])
        aggregate_count = sum(row["record_type"] == "AGGREGATE" for row in rows)
        self.assertTrue(all(row["record_type"] == "AGGREGATE" for row in rows[:aggregate_count]))
        self.assertEqual(rows[aggregate_count]["scope"], "scan")
        self.assertEqual(int(rows[0]["total"]), data["summary"]["total"])
        self.assertEqual(data["summary"]["total"], 3)
        self.assertEqual(data["skipped"][0]["reason_text"], special)
        self.assertEqual(next(row for row in rows if row["record_type"] == "SKIP")["reason_text"], special)
        self.assertEqual(sum(int(row["total"]) for row in rows if row["record_type"] == "FILE"), 3)
        self.assertTrue({"META", "FILE", "SKIP", "AGGREGATE"}.issubset({row["record_type"] for row in rows}))

    def test_zero_denominator_and_directory_aggregation(self):
        empty = self.root / "empty.py"
        empty.write_bytes(b"")
        result = scan(ScanConfig(empty))
        output = io.StringIO()
        display(result, stream=output)
        self.assertIn("占比 —", output.getvalue())
        self.assertEqual(report_data(result)["summary"]["total"], 0)

    def test_language_function_counts_and_distribution_in_exports(self):
        (self.root / "empty.py").touch()
        (self.root / "function.py").write_text("def named():\n    return 1\n", encoding="utf-8")
        (self.root / "more.py").write_text("# comment\n\ndef another():\n    x = 1\n    return x\n", encoding="utf-8")
        (self.root / "excluded.py").write_bytes(b'def optional():\r\n    return "a\\\r\nb"\r\n')
        result = scan(ScanConfig(self.root))
        json_path = self.root / "stats.json"
        csv_path = self.root / "stats.csv"
        export_report(result, json_path)
        export_report(result, csv_path)
        data = json.loads(json_path.read_text(encoding="utf-8"))
        language = data["aggregates"]["languages"]["py"]
        expected = {
            "files": 4, "function_count": 2, "function_count_partial_files": 0,
            "max_code_lines": 3, "min_code_lines": 0,
            "mean_code_lines": 1.5, "median_code_lines": 1.5,
            "max_physical_lines": 5, "min_physical_lines": 0,
            "mean_physical_lines": 2.25, "median_physical_lines": 2,
        }
        self.assertEqual({key: language[key] for key in expected}, expected)
        self.assertEqual(data["aggregates"]["groups"]["optional"]["function_count"], 1)
        function_stats = data["aggregates"]["function_lengths"]["py"]
        self.assertEqual(function_stats, {
            "function_count": 2,
            "max_physical_lines": 3, "min_physical_lines": 2,
            "mean_physical_lines": 2.5, "median_physical_lines": 2.5,
            "max_code_lines": 3, "min_code_lines": 2,
            "mean_code_lines": 2.5, "median_code_lines": 2.5,
        })
        self.assertIsNone(data["aggregates"]["function_lengths"]["js"]["mean_code_lines"])
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(dropwhile(lambda line: not line.startswith("record_type,"), stream)))
        language_row = next(row for row in rows if row["scope"] == "language" and row["scope_key"] == "py")
        self.assertEqual({key: float(language_row[key]) for key in expected}, expected)
        stats_row = next(row for row in rows if row["scope"] == "function_length" and row["scope_key"] == "py")
        self.assertEqual({key: float(stats_row[key]) for key in function_stats}, function_stats)
        file_row = next(row for row in rows if row["record_type"] == "FILE")
        function_row = next(row for row in rows if row["record_type"] == "FUNCTION")
        self.assertLess(rows.index(language_row), rows.index(stats_row))
        self.assertLess(rows.index(stats_row), rows.index(file_row))
        self.assertLess(rows.index(file_row), rows.index(function_row))

    def test_special_groups_preserve_counts_and_encoding_in_exports(self):
        (self.root / "splice.c").write_bytes(b"/\\\n/ comment\n")
        (self.root / "escaped.py").write_bytes(b's = "first\\\r\nsecond"\r\n')
        (self.root / "wide.c").write_bytes("/* UTF-16 */\nint n;\n".encode("utf-16"))
        (self.root / "legacy.c").write_bytes(b"// caf\xe9\nint n;\n")
        (self.root / "image.py").write_bytes(b"\xff\xd8\xff\xe0\x00")
        default = report_data(scan(ScanConfig(self.root)))
        self.assertEqual({row["relative_path"]: row["tags"] for row in default["skipped"]},
                         {"image.py": ("jpeg",), "legacy.c": ("encoding_unknown",)})
        self.assertEqual((default["summary"]["successful"], default["summary"]["counted"]), (5, 4))
        self.assertEqual(default["aggregates"]["groups"]["optional"]["total"], 2)

        result = scan(ScanConfig(self.root, fallback_encoding="cp1252", include_python_crlf=True))
        report = report_data(result)
        groups = report["aggregates"]["groups"]
        self.assertEqual(groups["optional"]["files"], 0)
        self.assertEqual(report["summary"]["total"], groups["normal"]["total"] + groups["special"]["total"])
        files = {row["relative_path"]: row for row in report["files"]}
        self.assertEqual(files["escaped.py"]["python_crlf_lines"], (1,))
        self.assertEqual((files["wide.c"]["encoding"], files["wide.c"]["encoding_source"]), ("utf-16-le", "bom"))
        self.assertEqual((files["legacy.c"]["encoding"], files["legacy.c"]["encoding_source"]), ("cp1252", "user"))
        csv_path = self.root / "details.csv"
        export_report(result, csv_path)
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            details = dropwhile(lambda line: not line.startswith("record_type,"), stream)
            row = next(item for item in csv.DictReader(details) if item["relative_path"] == "splice.c")
        self.assertEqual((row["group"], row["continuation_lines"], row["spliced_line_count"]), ("special", "1", "1"))

    def test_cli_exit_codes_and_help(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["-p", str(self.root), "-l", "bad"]), 2)
            self.assertEqual(main(["-p", str(self.root), "-o", "x.txt"]), 2)
            self.assertEqual(main(["-p", str(self.root / "missing")]), 2)
            self.assertEqual(main(["-p", str(self.root), "-o", str(self.root / "missing" / "x.json")]), 4)
            with self.assertRaises(SystemExit) as caught:
                main(["--help"])
            self.assertEqual(caught.exception.code, 0)

    def test_cli_partial_and_internal_error(self):
        from code_counter.scanner import read_source as real_read

        def fail_one(path):
            if path.name == "b.js":
                raise PermissionError("no")
            return real_read(path)

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with patch("code_counter.scanner.read_source", side_effect=fail_one):
                self.assertEqual(main(["-p", str(self.root)]), 3)
            with patch("code_counter.cli.scan", side_effect=RuntimeError("internal bug")):
                self.assertEqual(main(["-p", str(self.root)]), 5)

    def test_atomic_export_failure_does_not_corrupt_prior_report(self):
        result = scan(ScanConfig(self.root))
        destination = self.root / "prior.json"
        destination.write_text("original", encoding="utf-8")
        with patch("code_counter.report.os.replace", side_effect=OSError("disk failed")):
            with self.assertRaises(OSError):
                export_report(result, destination)
        self.assertEqual(destination.read_text(encoding="utf-8"), "original")
        self.assertFalse(list(self.root.glob(".code-counter-*.tmp")))


if __name__ == "__main__":
    unittest.main()
