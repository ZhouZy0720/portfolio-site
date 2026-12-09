import contextlib
import csv
import io
import json
import tarfile
import threading
import tempfile
import time
import unittest
import zipfile
import stat
import warnings
from pathlib import Path
from unittest.mock import patch

from code_counter import cli, web
from code_counter.scanner import ScanCancelled


class WebTests(unittest.TestCase):
    @staticmethod
    def make_zip(entries):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, content in entries:
                archive.writestr(name, content)
        return payload.getvalue()

    def setUp(self):
        self.history_dir = tempfile.TemporaryDirectory()
        self.previous_db = web.app.config["HISTORY_DB"]
        web.app.config["HISTORY_DB"] = Path(self.history_dir.name) / "history.sqlite3"
        self.client = web.app.test_client()
        self.headers = {"X-App-Token": web.app.config["APP_TOKEN"]}

    def tearDown(self):
        with web._lock:
            jobs = list(web._jobs.values())
            web._jobs.clear()
        for job in jobs:
            job.cancel_requested.set()
        web.app.config["HISTORY_DB"] = self.previous_db
        self.history_dir.cleanup()

    def upload(self, files, *, languages=None, excludes=None, **options):
        return self.client.post(
            "/api/jobs",
            headers=self.headers,
            data={
                "config": json.dumps({
                    "languages": ["py", "js"] if languages is None else languages,
                    "excludes": [] if excludes is None else excludes,
                    **options,
                }),
                "files": [(io.BytesIO(content), path.split("/")[-1]) for path, content in files],
                "paths": [path for path, _ in files],
            },
        )

    def completed(self, job_id):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            response = self.client.get(f"/api/jobs/{job_id}", headers=self.headers)
            self.assertEqual(response.status_code, 200)
            body = response.get_json()
            if body["status"] in {"completed", "failed", "cancelled"}:
                return body
            time.sleep(0.02)
        self.fail("扫描任务未在预期时间内结束")

    def test_home_and_shared_core_report_downloads(self):
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn(b"CodeLens", home.data)
        self.assertIn(b".venv", home.data)
        asset = self.client.get("/static/app.js")
        self.assertEqual(asset.status_code, 200)
        asset.close()

        response = self.upload([
            ("src/demo.py", b'# pure\ntext = "# string"\nvalue = 1  # tail\n\n'),
            ("src/demo.js", b'// pure\nconst text = "/* string */";\n'),
        ])
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["job_id"]
        result = self.completed(job_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["processed"], 2)
        self.assertEqual(result["total_candidates"], 2)
        report = result["report"]
        self.assertEqual(report["summary"]["total"], 6)
        self.assertEqual(report["summary"]["blank"], 1)
        self.assertEqual(report["summary"]["comment"], 2)
        self.assertEqual(report["summary"]["code"], 3)
        self.assertEqual(report["root_path"], "本次上传（临时文件）")
        self.assertEqual(report["aggregates"]["directories"]["src"]["total"], 6)
        self.assertEqual({item["relative_path"] for item in report["files"]}, {"src/demo.py", "src/demo.js"})
        self.assertFalse(web._jobs[job_id].root.exists(), "扫描完成后应清理上传源码")

        json_response = self.client.get(f"/api/jobs/{job_id}/report.json", headers=self.headers)
        csv_response = self.client.get(f"/api/jobs/{job_id}/report.csv", headers=self.headers)
        self.assertEqual(json_response.status_code, 200)
        self.assertEqual(csv_response.status_code, 200)
        downloaded = json.loads(json_response.data)
        self.assertEqual(list(downloaded)[:2], ["summary", "aggregates"])
        self.assertEqual(downloaded["summary"], report["summary"])
        self.assertFalse(json_response.data.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(csv_response.data.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(csv_response.data.decode("utf-8-sig").startswith("代码统计总览\r\n"))
        raw_csv = self.client.get(f"/api/jobs/{job_id}/report.csv?raw=1", headers=self.headers)
        self.assertEqual(raw_csv.status_code, 200)
        self.assertTrue(csv_response.data.endswith(raw_csv.data.removeprefix(b"\xef\xbb\xbf")))
        rows = csv.DictReader(io.StringIO(raw_csv.data.decode("utf-8-sig")))
        first_row = next(rows)
        self.assertEqual((first_row["record_type"], first_row["scope"]), ("AGGREGATE", "overall"))
        self.assertEqual(int(first_row["code"]), report["summary"]["code"])

    def test_file_encoding_override_for_zip_and_function_settings(self):
        archive = self.make_zip([("special.py", b"# \xe9\ncallback = lambda x: x\n")])
        files = [("code.ZIP", archive), ("src/original.py", b"# \xe9\nx = 1\n"),
                 ("broken.js", b"const broken = ;\n")]
        response = self.upload(files, file_encodings={"code/special.py": "cp1252"}, include_lambda=True)
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["job_id"]
        report = self.completed(job_id)["report"]
        decoded = next(item for item in report["files"] if item["relative_path"] == "code/special.py")
        self.assertEqual((decoded["encoding"], decoded["encoding_source"], decoded["function_count"]), ("cp1252", "override", 1))
        self.assertEqual(report["aggregates"]["function_lengths"]["py"]["max_code_lines"], 1)
        self.assertEqual(report["skipped"][0]["relative_path"], "src/original.py")
        self.assertEqual(report["scope_labels"], {"overall": "已选范围总计", "source": "常规源码"})
        broken = next(item for item in report["files"] if item["relative_path"] == "broken.js")
        self.assertEqual(broken["function_diagnostics"][0]["line"], 1)
        csv_response = self.client.get(f"/api/jobs/{job_id}/report.csv?raw=1", headers=self.headers)
        rows = list(csv.DictReader(io.StringIO(csv_response.data.decode("utf-8-sig"))))
        self.assertTrue(any(row["scope"] == "overall" and row["scope_label"] == "已选范围总计" for row in rows))
        csv_broken = next(row for row in rows if row["relative_path"] == "broken.js")
        self.assertEqual(json.loads(csv_broken["function_diagnostics"]), broken["function_diagnostics"])
        self.assertEqual(self.upload(files, file_encodings={"code/missing.py": "cp1252"}).status_code, 400)
        self.assertEqual(self.upload(files, file_encodings={"../special.py": "cp1252"}).status_code, 400)

    def test_explicit_encoding_does_not_override_a_conflicting_bom_or_jpeg(self):
        response = self.upload([("with-bom.py", b"\xef\xbb\xbfx = 1\n"), ("photo.py", b"\xff\xd8\xff\x00")],
                               file_encodings={"with-bom.py": "cp1252", "photo.py": "utf-16-le"})
        self.assertEqual(response.status_code, 202)
        report = self.completed(response.get_json()["job_id"])["report"]
        self.assertFalse(report["files"])
        self.assertEqual({item["relative_path"]: item["reason_code"] for item in report["skipped"]},
                         {"with-bom.py": "NON_UTF8", "photo.py": "BINARY_CONTENT"})

    def test_function_details_and_latex_keep_distinct_statistics(self):
        files = [
            ("main.py", b"def value():\n    return 1\n\n    # trailing\n"),
            ("empty.py", b"# No functions\n"),
            ("broken.js", b"const wrong = ;\n"),
            ("template.tex", b"% comment\n\\% inline\n\n\\verb|%|\n"),
            ("style.sty", b"\\\\% tail\n    % comment\n"),
        ]
        for include in ([], ["latex"]):
            with self.subTest(include=include):
                response = self.upload(files, include_categories=include)
                job_id = response.get_json()["job_id"]
                report = self.completed(job_id)["report"]
                latex = report["aggregates"]["categories"]["latex"]
                self.assertEqual(latex["included"], bool(include))
                self.assertEqual(report["summary"]["counted"], 5 if include else 3)
                self.assertEqual((latex["types"]["tex"]["code"], latex["types"]["sty"]["comment"]), (2, 1))
                self.assertIsNone(latex["types"]["tex"]["function_count"])
                self.assertEqual(latex["types"]["tex"]["function_status"], "未统计")
                entries = {item["relative_path"]: item for item in report["files"]}
                self.assertEqual((entries["empty.py"]["function_count"], entries["empty.py"]["function_status"]), (0, "已统计"))
                self.assertEqual(entries["broken.js"]["function_status"], "可能不完整")
                self.assertEqual(entries["main.py"]["functions"], [{
                    "name": "value", "kind": "函数", "start_line": 1, "end_line": 2,
                    "physical_lines": 2, "code_lines": 2, "status": "已识别",
                }])
                csv_response = self.client.get(f"/api/jobs/{job_id}/report.csv?raw=1", headers=self.headers)
                rows = list(csv.DictReader(io.StringIO(csv_response.data.decode("utf-8-sig"))))
                detail = next(row for row in rows if row["record_type"] == "FUNCTION")
                self.assertEqual((detail["function_name"], detail["function_end_line"]), ("value", "2"))
                aux = next(row for row in rows if row["relative_path"] == "template.tex")
                self.assertEqual((aux["function_count"], aux["function_status"]), ("", "未统计"))

    def test_exclusion_and_skip_remain_visible(self):
        response = self.upload([
            ("src/ok.py", b"x=1\n"),
            ("tests/ignored.py", b"x=2\n"),
            ("notes.txt", b"plain text\n"),
        ], languages=["py"], excludes=["tests"])
        body = self.completed(response.get_json()["job_id"])
        report = body["report"]
        self.assertEqual(report["summary"]["successful"], 1)
        self.assertEqual(report["summary"]["skipped"], 1)
        self.assertEqual(report["summary"]["code"], 1)
        self.assertEqual(report["skipped"][0]["reason_code"], "NON_SOURCE")

    def test_cli_and_web_share_language_scope_and_default_excludes(self):
        files = [
            ("main.py", b"x = 1\n"),
            ("extra.js", b"const n = 1;\n"),
            ("db.sql", b"SELECT 1;\n"),
            ("tool.sh", b"echo ok\n"),
            ("site.htm", b"<p>Page</p>\n"),
            ("src/.venv/ignored.py", b"ignored = True\n"),
        ]
        root = Path(self.history_dir.name) / "source"
        for name, content in files:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        output = root.parent / "result.json"

        def cli_report(*options):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["-p", str(root), "-o", str(output), *options]), 0)
            return json.loads(output.read_text(encoding="utf-8"))

        for categories, options, total in (([], [], 1), (["scripts"], ["--include-category", "scripts"], 3)):
            with self.subTest(categories=categories):
                from_cli = cli_report("-l", "py", *options)
                response = self.upload(files, languages=["py"], include_categories=categories)
                self.assertEqual(response.status_code, 202)
                body = self.completed(response.get_json()["job_id"])
                self.assertEqual(body["status"], "completed")
                from_web = body["report"]
                for key in ("summary", "aggregates", "files", "skipped", "failed"):
                    self.assertEqual(from_cli[key], from_web[key])
                self.assertEqual(from_cli["summary"]["code"], total)
                self.assertEqual(from_cli["summary"]["discovered"], 5)
                self.assertIn(".venv", from_cli["config"]["default_excluded_directories"])
                self.assertEqual(
                    [(item["relative_path"], item["reason_code"]) for item in from_cli["skipped"]],
                    [("extra.js", "LANGUAGE_FILTERED")],
                )

        explicit = cli_report("-l", "py,sql", "--include-category", "scripts")
        self.assertEqual({item["relative_path"] for item in explicit["files"]}, {"main.py", "db.sql"})
        self.assertEqual(explicit["summary"]["code"], 2)

    def test_extended_file_categories_and_optional_total(self):
        files = [
            ("main.py", b"x = 1\n"),
            ("site.htm", b"<!-- note -->\n<style>\na { color: red; }\n</style>\n"),
            ("db.sql", b"-- comment\nSELECT '-- string';\n"),
            ("tool", b"#!/usr/bin/env perl\nprint '# string'; # trailing\n"),
            ("Makefile", b"# comment\nall:\n\t@echo '# value'\n"),
            ("contract.thrift", b"# comment\nstruct Item { 1: string value }\n"),
            ("app.rc2", b"// comment\n#define IDS_LABEL 101\n"),
            ("ReadMe.htm", b"<p>Documentation</p>\n"),
            ("project.csproj", b"<Project />\n"),
            ("data.class", b"\xca\xfe\xba\xbe"),
            ("photo.java", b"\xff\xd8\xff\x00"),
        ]
        for include in ([], ["scripts", "web"]):
            with self.subTest(include=include):
                response = self.upload(files, languages=["py", "java"], include_categories=include)
                self.assertEqual(response.status_code, 202)
                job_id = response.get_json()["job_id"]
                report = self.completed(job_id)["report"]
                summary, aggregates = report["summary"], report["aggregates"]
                self.assertEqual((summary["discovered"], summary["successful"], summary["skipped"]), (11, 7, 4))
                self.assertEqual(aggregates["source"]["code"], 1)
                self.assertEqual((summary["counted"], summary["code"]), (4, 6) if include else (1, 1))
                self.assertEqual(set(aggregates["categories"]), {"scripts", "web", "interfaces", "build", "resources"})
                scripts = aggregates["categories"]["scripts"]
                self.assertEqual(scripts["included"], bool(include))
                self.assertEqual((scripts["types"]["perl"]["code"], scripts["types"]["sql"]["comment"]), (1, 1))
                self.assertEqual({row["category"] for row in report["skipped"]},
                                 {"document", "configuration", "artifact", "media"})
                csv_report = self.client.get(f"/api/jobs/{job_id}/report.csv", headers=self.headers)
                self.assertIn(b"category_type,perl", csv_report.data)
        self.assertNotIn("tests/ignored.py", str(report))

    def test_uploaded_control_bytes_do_not_enter_web_summary(self):
        response = self.upload([
            ("control.py", bytes([1, 2, 3, 10])),
            ("valid.py", b"value = 1\n"),
        ], languages=["py"])
        report = self.completed(response.get_json()["job_id"])["report"]
        self.assertEqual(report["summary"]["successful"], 1)
        self.assertEqual(report["summary"]["skipped"], 1)
        self.assertEqual(report["summary"]["total"], 1)
        self.assertEqual(report["summary"]["code"], 1)
        self.assertEqual(report["skipped"][0]["reason_code"], "BINARY_CONTENT")

    def test_zip_upload_uses_existing_scanner_and_keeps_internal_paths(self):
        archive = self.make_zip([
            ("src/demo.py", b"# note\nvalue = 1\n"),
            ("src/demo.js", b"const x = 2;\n"),
            ("node_modules/ignored.js", b"const y = 3;\n"),
            (".venv/ignored.py", b"ignored = True\n"),
            ("notes.txt", b"plain\n"),
        ])
        response = self.upload([("course.zip", archive), ("standalone.py", b"z = 4\n")])
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["job_id"]
        body = self.completed(job_id)
        self.assertEqual(body["status"], "completed")
        report = body["report"]
        self.assertEqual(report["summary"]["discovered"], 4)
        self.assertEqual(report["summary"]["successful"], 3)
        self.assertEqual(report["summary"]["skipped"], 1)
        self.assertEqual(report["summary"]["code"], 3)
        self.assertEqual({item["relative_path"] for item in report["files"]}, {
            "course/src/demo.py", "course/src/demo.js", "standalone.py",
        })
        self.assertEqual(report["skipped"][0]["relative_path"], "course/notes.txt")
        self.assertFalse(web._jobs[job_id].root.exists())

    def test_zip_rejects_traversal_special_file_and_corruption(self):
        link = zipfile.ZipInfo("link.py")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        cases = (
            (self.make_zip([("../escape.py", b"x=1\n")]), "INVALID_PATH"),
            (self.make_zip([("..\\escape.py", b"x=1\n")]), "INVALID_PATH"),
            (self.make_zip([("/absolute.py", b"x=1\n")]), "INVALID_PATH"),
            (self.make_zip([("C:/drive.py", b"x=1\n")]), "INVALID_PATH"),
            (self.make_zip([(link, b"target.py")]), "INVALID_ARCHIVE"),
            (b"not a ZIP", "INVALID_ARCHIVE"),
        )
        for content, code in cases:
            with self.subTest(code=code, content=content[:8]):
                response = self.upload([("source.zip", content)])
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["error"]["code"], code)
                with web._lock:
                    self.assertFalse(web._jobs)

    def test_rar_member_stream_uses_the_same_counting_and_limits(self):
        def archive_for(member, content):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w") as archive:
                archive.addfile(member, io.BytesIO(content))
            buffer.seek(0)
            return tarfile.open(fileobj=buffer, mode="r|")

        content = b"x = 1\n"
        name = "src/demo.py"
        member = tarfile.TarInfo(name)
        member.size = len(content)
        with patch.object(web, "_open_rar", return_value=archive_for(member, content)):
            response = self.upload([("project.RAR", b"rar stream")])
        self.assertEqual(response.status_code, 202)
        report = self.completed(response.get_json()["job_id"])["report"]
        self.assertEqual(report["files"][0]["relative_path"], "project/src/demo.py")
        self.assertEqual(report["files"][0]["code"], 1)

        with patch.object(web, "_open_rar", return_value=archive_for(member, content)), \
                patch.object(web, "MAX_UPLOAD_BYTES", len(content) - 1):
            response = self.upload([("project.rar", b"rar")])
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.get_json()["error"]["code"], "ARCHIVE_TOO_LARGE")

        member = tarfile.TarInfo("link.py")
        member.type = tarfile.SYMTYPE
        member.linkname = "target"
        with patch.object(web, "_open_rar", return_value=archive_for(member, b"")):
            response = self.upload([("project.rar", b"rar stream")])
        self.assertEqual(response.get_json()["error"]["code"], "INVALID_ARCHIVE")

    def test_rar_requires_a_real_signature_and_supported_reader(self):
        response = self.upload([("project.rar", self.make_zip([("x.py", b"x = 1")]))])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "INVALID_ARCHIVE")
        with patch.object(web, "_rar_reader", return_value=None):
            response = self.upload([("project.rar", web.RAR_SIGNATURES[1])])
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["error"]["code"], "RAR_UNAVAILABLE")

    def test_zip_expanded_limits_and_path_conflicts(self):
        oversized = self.make_zip([("large.py", b"a" * 10000)])
        with patch.object(web, "MAX_UPLOAD_BYTES", 500):
            response = self.upload([("tiny.zip", oversized)])
            self.assertEqual(response.status_code, 413)
            self.assertEqual(response.get_json()["error"]["code"], "ARCHIVE_TOO_LARGE")
        many = self.make_zip([(f"f{i}.py", b"") for i in range(web.MAX_UPLOAD_FILES + 1)])
        response = self.upload([("many.zip", many)])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "TOO_MANY_FILES")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            duplicate = self.make_zip([("same.py", b"x=1"), ("same.py", b"x=2")])
        response = self.upload([("dup.zip", duplicate)])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "DUPLICATE_PATH")

    def test_upload_validation_and_local_token(self):
        unauthorized = self.client.post("/api/jobs", data={})
        self.assertEqual(unauthorized.status_code, 403)
        for bad_path in ("../escape.py", "C:/escape.py", "src/../../escape.py"):
            with self.subTest(path=bad_path):
                self.assertEqual(self.upload([(bad_path, b"x=1\n")]).status_code, 400)
        self.assertEqual(self.upload([("a.py", b"x=1"), ("a.py", b"x=2")]).status_code, 400)
        with patch.object(web, "MAX_UPLOAD_BYTES", 2):
            self.assertEqual(self.upload([("large.py", b"123")]).status_code, 413)
        too_many = [(f"f{i}.py", b"x=1\n") for i in range(web.MAX_UPLOAD_FILES + 1)]
        response = self.upload(too_many)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "TOO_MANY_FILES")

    def test_server_rejects_invalid_scan_configuration(self):
        cases = (
            ([], [], "INVALID_LANGUAGE"),
            (["unknown"], [], "INVALID_LANGUAGE"),
            (["py"], ["x"] * 31, "INVALID_EXCLUDE"),
            (["py"], ["x" * 201], "INVALID_EXCLUDE"),
            (["py"], ["/absolute"], "INVALID_EXCLUDE"),
            (["py"], ["../outside"], "INVALID_EXCLUDE"),
        )
        for languages, excludes, code in cases:
            with self.subTest(languages=languages, excludes=excludes[:1]):
                response = self.upload([("valid.py", b"x=1\n")], languages=languages, excludes=excludes)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["error"]["code"], code)
                with web._lock:
                    self.assertFalse(web._jobs)

    def test_web_options_include_python_continuation_and_apply_selected_encoding(self):
        response = self.upload([
            ("folder/multiline.py", b's = "line 1\\\r\nline 2"\r\n'),
            ("folder/legacy.c", b"// caf\xe9\nint n;\n"),
        ], languages=["py", "c"], include_python_crlf=True, fallback_encoding="cp1252")
        self.assertEqual(response.status_code, 202)
        report = self.completed(response.get_json()["job_id"])["report"]
        self.assertEqual((report["summary"]["counted"], report["summary"]["total"]), (2, 4))
        self.assertEqual(report["aggregates"]["groups"]["special"]["files"], 2)
        self.assertEqual(report["aggregates"]["encodings"]["cp1252"]["files"], 1)
        self.assertEqual(self.upload([("a.py", b"x=1")], fallback_encoding="unknown").status_code, 400)

    def test_ordered_fallback_encodings_and_binary_detection(self):
        response = self.upload([
            ("chinese.c", "// 中文\nint a;\n".encode("gb18030")),
            ("western.c", b"// caf\xe9\nint b;\n"),
            ("nobom.c", "int c;\n".encode("utf-16-le")),
            ("bom.c", "int d;\n".encode("utf-16")),
            ("photo.c", b"\xff\xd8\xff\x00"),
            ("unknown.c", b"\x81\n"),
        ], languages=["c"], fallback_encodings=["utf-16-le", "gb18030", "cp1252"])
        self.assertEqual(response.status_code, 202)
        report = self.completed(response.get_json()["job_id"])["report"]
        self.assertEqual(report["config"]["fallback_encodings"], ["utf-16-le", "gb18030", "cp1252"])
        self.assertEqual({row["relative_path"]: (row["encoding"], row["encoding_source"]) for row in report["files"]}, {
            "chinese.c": ("gb18030", "user"), "western.c": ("cp1252", "user"),
            "nobom.c": ("utf-16-le", "user"), "bom.c": ("utf-16-le", "bom"),
        })
        self.assertEqual({row["relative_path"]: row["reason_code"] for row in report["skipped"]},
                         {"photo.c": "BINARY_CONTENT", "unknown.c": "NON_UTF8"})
        for invalid in ("cp1252", ["cp1252", "cp1252"], ["unknown"], [[]]):
            with self.subTest(encodings=invalid):
                response = self.upload([("a.py", b"x=1")], fallback_encodings=invalid)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["error"]["code"], "INVALID_ENCODING")

    def test_maximum_number_of_files_fits_multipart_form_limit(self):
        files = [(f"src/f{i}.py", b"x=1\n") for i in range(web.MAX_UPLOAD_FILES)]
        response = self.upload(files, languages=["py"])
        self.assertEqual(response.status_code, 202)
        body = self.completed(response.get_json()["job_id"])
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["report"]["summary"]["successful"], web.MAX_UPLOAD_FILES)
        self.assertEqual(body["report"]["summary"]["code"], web.MAX_UPLOAD_FILES)

    def test_cancellation_discards_partial_result_and_temp_files(self):
        started = threading.Event()

        def slow_scan(_config, progress=None, cancel=None, total=None):
            started.set()
            while not cancel():
                time.sleep(0.005)
            raise ScanCancelled("cancelled")

        with patch.object(web, "scan", side_effect=slow_scan):
            response = self.upload([("slow.py", b"x=1\n")])
            self.assertEqual(response.status_code, 202)
            job_id = response.get_json()["job_id"]
            self.assertTrue(started.wait(timeout=2))
            root = web._jobs[job_id].root
            pending_report = self.client.get(f"/api/jobs/{job_id}/report.json", headers=self.headers)
            self.assertEqual(pending_report.status_code, 409)
            self.assertEqual(pending_report.get_json()["error"]["code"], "REPORT_NOT_READY")
            self.assertEqual(self.client.delete(f"/api/jobs/{job_id}", headers=self.headers).status_code, 204)
            self.assertEqual(self.client.get(f"/api/jobs/{job_id}", headers=self.headers).status_code, 404)
            cancelled_report = self.client.get(f"/api/jobs/{job_id}/report.csv", headers=self.headers)
            self.assertEqual(cancelled_report.status_code, 404)
            self.assertEqual(cancelled_report.get_json()["error"]["code"], "JOB_NOT_FOUND")
            for _ in range(100):
                if not root.exists():
                    break
                time.sleep(0.02)
            self.assertFalse(root.exists())
            history = self.client.get("/api/history", headers=self.headers)
            self.assertEqual(history.get_json()["total"], 0)

    def test_history_survives_job_cleanup_and_supports_export_and_delete(self):
        response = self.upload([
            ("course/src/demo.py", b"# note\nvalue = 1\n"),
            ("course/readme.txt", b"text\n"),
        ], languages=["py"])
        job_id = response.get_json()["job_id"]
        completed = self.completed(job_id)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["history_id"], job_id)
        self.assertIsNone(completed["history_error"])
        report = completed["report"]

        self.assertEqual(self.client.get("/api/history").status_code, 403)
        listing = self.client.get("/api/history?limit=10", headers=self.headers).get_json()
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["items"][0]["selected_files"], 2)
        self.assertEqual(listing["items"][0]["summary"], report["summary"])
        self.assertEqual(self.client.get("/api/history?limit=0", headers=self.headers).status_code, 400)

        self.assertEqual(self.client.delete(f"/api/jobs/{job_id}", headers=self.headers).status_code, 204)
        detail = self.client.get(f"/api/history/{job_id}", headers=self.headers)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.get_json(), report)
        json_export = self.client.get(f"/api/history/{job_id}/report.json", headers=self.headers)
        csv_export = self.client.get(f"/api/history/{job_id}/report.csv", headers=self.headers)
        raw_csv = self.client.get(f"/api/history/{job_id}/report.csv?raw=1", headers=self.headers)
        self.assertEqual(json.loads(json_export.data), report)
        self.assertTrue(csv_export.data.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(csv_export.data.decode("utf-8-sig").startswith("代码统计总览\r\n"))
        self.assertTrue(raw_csv.data.decode("utf-8-sig").startswith("record_type,"))
        self.assertTrue(csv_export.data.endswith(raw_csv.data.removeprefix(b"\xef\xbb\xbf")))

        # 新连接读取同一个数据库，模拟页面刷新和服务重启后的读取。
        self.assertEqual(self.client.get("/api/history", headers=self.headers).get_json()["total"], 1)
        self.assertEqual(self.client.delete(f"/api/history/{job_id}", headers=self.headers).status_code, 204)
        self.assertEqual(self.client.get(f"/api/history/{job_id}", headers=self.headers).status_code, 404)
        self.assertEqual(self.client.get("/api/history", headers=self.headers).get_json()["total"], 0)


if __name__ == "__main__":
    unittest.main()
