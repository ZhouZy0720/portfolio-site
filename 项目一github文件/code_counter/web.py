"""项目一的本地网页入口；复用扫描与报告模块。"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.exceptions import RequestEntityTooLarge

from .file_types import CATEGORY_LABELS, EXTENDED_TYPES, ISSUE_TYPE_LABELS
from .models import DEFAULT_EXCLUDED_DIRS, FALLBACK_ENCODINGS, FILE_ENCODINGS, LANGUAGE_LABELS, MAX_FILE_MIB, ScanConfig, ScanResult
from .history import DEFAULT_DB, delete_history, get_history, list_history, save_history
from .report import add_csv_overview, report_bytes, report_data
from .scanner import ScanCancelled, ScanInputError, scan, validate_excludes


MIB = 1024 * 1024
MAX_UPLOAD_FILES = 10_000
MAX_UPLOAD_BYTES = 512 * MIB
MAX_ARCHIVE_MEMBERS = 20_000
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + MAX_UPLOAD_FILES * 4096  # 包含每份文件的 multipart 头部和路径字段
CHUNK_BYTES = 64 * 1024
RESULT_LIFETIME_SECONDS = 60 * 60
RAR_SIGNATURES = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")
ARCHIVE_SUFFIXES = {".zip", ".rar"}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
app.config["MAX_FORM_PARTS"] = 2 * MAX_UPLOAD_FILES + 200  # 文件和相对路径，预留空间返回明确的超限提示
app.config["APP_TOKEN"] = secrets.token_urlsafe(32)
app.config["HISTORY_DB"] = DEFAULT_DB

_lock = threading.Lock()
_jobs: dict[str, "Job"] = {}
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="code-counter-scan")


@dataclass
class Job:
    id: str
    root: Path
    config: ScanConfig
    selected_files: int
    created_at: float = field(default_factory=time.monotonic)
    status: str = "queued"
    processed: int = 0
    total_candidates: int = 0
    result: ScanResult | None = None
    error: str | None = None
    history_id: str | None = None
    history_error: str | None = None
    cancel_requested: threading.Event = field(default_factory=threading.Event)


class WebInputError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _error(code: str, message: str, status: int):
    return jsonify({"error": {"code": code, "message": message}}), status


def _require_token() -> None:
    if not secrets.compare_digest(request.headers.get("X-App-Token", ""), app.config["APP_TOKEN"]):
        raise WebInputError("FORBIDDEN", "请求未通过本地页面验证，请刷新页面后重试。", 403)


def _prune_old_jobs() -> None:
    now = time.monotonic()
    with _lock:
        for job_id, job in list(_jobs.items()):
            if now - job.created_at > RESULT_LIFETIME_SECONDS:
                job.cancel_requested.set()
                del _jobs[job_id]


def _safe_relative_path(raw: str) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > 600:
        raise WebInputError("INVALID_PATH", "上传文件路径为空或过长。")
    normalized = raw.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise WebInputError("INVALID_PATH", "上传文件必须使用相对路径。")
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise WebInputError("INVALID_PATH", "上传路径包含无效目录段。")
    if any(re.search(r'[<>:"|?*\x00-\x1f]', part) for part in parts):
        raise WebInputError("INVALID_PATH", "上传文件名包含系统不支持的字符。")
    if any(part.rstrip(" .") != part for part in parts):
        raise WebInputError("INVALID_PATH", "上传文件名不能以空格或句点结尾。")
    if any(part.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]} for part in parts):
        raise WebInputError("INVALID_PATH", "上传文件名属于系统保留名称。")
    return "/".join(parts)


def _parse_config() -> ScanConfig:
    try:
        payload = json.loads(request.form.get("config", ""))
    except (ValueError, TypeError) as exc:
        raise WebInputError("INVALID_CONFIG", "统计配置不是有效的 JSON。") from exc
    if not isinstance(payload, dict):
        raise WebInputError("INVALID_CONFIG", "统计配置格式不正确。")
    raw_languages = payload.get("languages")
    raw_excludes = payload.get("excludes", [])
    if not isinstance(raw_languages, list) or not raw_languages or any(
        not isinstance(item, str) or item not in LANGUAGE_LABELS for item in raw_languages
    ):
        raise WebInputError("INVALID_LANGUAGE", "请至少选择一种支持的语言。")
    if not isinstance(raw_excludes, list) or len(raw_excludes) > 30 or any(
        not isinstance(item, str) or not item.strip() or len(item) > 200 for item in raw_excludes
    ):
        raise WebInputError("INVALID_EXCLUDE", "排除项不能为空，最多 30 项，每项不超过 200 字。")
    excludes = tuple(item.strip() for item in raw_excludes)
    for pattern in excludes:
        if pattern.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", pattern):
            raise WebInputError("INVALID_EXCLUDE", "网页排除项应填写上传目录内的相对路径或模式。")
        if ".." in pattern.replace("\\", "/").split("/"):
            raise WebInputError("INVALID_EXCLUDE", "排除项不能包含上级目录。")
    try:
        validate_excludes(excludes)
    except ScanInputError as exc:
        raise WebInputError("INVALID_EXCLUDE", str(exc)) from exc
    encoding = payload.get("fallback_encoding")
    if encoding is not None and (not isinstance(encoding, str) or encoding not in FALLBACK_ENCODINGS):
        raise WebInputError("INVALID_ENCODING", "请选择受支持的备用编码。")
    encodings = payload.get("fallback_encodings", [encoding] if encoding else [])
    if not isinstance(encodings, list) or len(encodings) > len(FALLBACK_ENCODINGS) or any(
        not isinstance(item, str) or item not in FALLBACK_ENCODINGS for item in encodings
    ) or len(set(encodings)) != len(encodings):
        raise WebInputError("INVALID_ENCODING", "请选择受支持且不重复的备用编码。")
    include_python_crlf = payload.get("include_python_crlf", False)
    if type(include_python_crlf) is not bool:
        raise WebInputError("INVALID_CONFIG", "Python 字符串续行设置必须是布尔值。")
    include_lambda = payload.get("include_lambda", False)
    if type(include_lambda) is not bool:
        raise WebInputError("INVALID_CONFIG", "Lambda 统计设置必须是布尔值。")
    raw_file_encodings = payload.get("file_encodings", {})
    if not isinstance(raw_file_encodings, dict) or len(raw_file_encodings) > MAX_UPLOAD_FILES:
        raise WebInputError("INVALID_ENCODING", "逐文件编码设置应提供文件路径和对应编码。")
    file_encodings = {}
    for path, codec in raw_file_encodings.items():
        relative = _safe_relative_path(path)
        if not isinstance(codec, str) or codec not in FILE_ENCODINGS or relative in file_encodings:
            raise WebInputError("INVALID_ENCODING", "请为每个文件路径指定一种受支持的编码。")
        file_encodings[relative] = codec
    categories = payload.get("include_categories", [])
    if not isinstance(categories, list) or len(categories) > len(CATEGORY_LABELS) or any(
        not isinstance(item, str) or item not in CATEGORY_LABELS for item in categories
    ):
        raise WebInputError("INVALID_CATEGORY", "请选择有效的其他文件类别。")
    return ScanConfig(Path("."), excludes, frozenset(raw_languages),
                      include_python_crlf=include_python_crlf, include_categories=frozenset(categories),
                      fallback_encodings=tuple(encodings), file_encodings=file_encodings, include_lambda=include_lambda)


@lru_cache(maxsize=1)
def _rar_reader() -> str | None:
    system_tar = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"
    candidate = str(system_tar) if os.name == "nt" and system_tar.is_file() else (
        shutil.which("bsdtar") or shutil.which("tar")
    )
    if candidate:
        try:
            version = subprocess.run([candidate, "--version"], capture_output=True, timeout=5,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            return None
        if version.returncode == 0 and b"libarchive" in version.stdout:
            return candidate
    return None


@contextmanager
def _open_rar(stream):
    if not stream.read(8).startswith(RAR_SIGNATURES):
        raise WebInputError("INVALID_ARCHIVE", "文件内容不是有效的 RAR 压缩包。")
    reader = _rar_reader()
    if reader is None:
        raise WebInputError("RAR_UNAVAILABLE", "本机需要带 libarchive 的 bsdtar 才能展开 RAR。也可上传 ZIP。", 503)
    # Werkzeug 的上传流支持 fileno。小文件会在此转存到系统临时文件。
    # 重置实际文件描述符的位置，让子进程从完整的 RAR 文件头开始读取。
    stream.seek(0)
    os.lseek(stream.fileno(), 0, os.SEEK_SET)
    try:
        process = subprocess.Popen(
            [reader, "-c", "--format=pax", "-f", "-", "@-"],
            stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise WebInputError("RAR_UNAVAILABLE", "无法启动本机 RAR 解压工具。", 503) from exc
    bad_rar = "RAR 文件损坏、加密，或使用了不支持的分卷或压缩方式。"
    try:
        # 读取转换后的归档流。每个成员由 Python 校验后写入临时上传目录。
        with tarfile.open(fileobj=process.stdout, mode="r|", encoding="utf-8", errors="strict") as archive:
            yield archive
        while process.stdout.read(CHUNK_BYTES):
            pass
        if process.wait():
            raise WebInputError("INVALID_ARCHIVE", bad_rar)
    except (tarfile.TarError, EOFError, UnicodeError) as exc:
        raise WebInputError("INVALID_ARCHIVE", bad_rar) from exc
    finally:
        if process.poll() is None:
            process.kill()
        process.stdout.close()
        process.wait()


def _save_uploads(root: Path, files: list, paths: list[str], *, encoding_paths: set[str] | None = None) -> int:
    if not files:
        raise WebInputError("NO_FILES", "请先选择文件或文件夹。")
    if len(files) > MAX_UPLOAD_FILES:
        raise WebInputError("TOO_MANY_FILES", f"一次最多上传 {MAX_UPLOAD_FILES} 个文件。")
    if len(files) != len(paths):
        raise WebInputError("INVALID_UPLOAD", "上传文件与相对路径数量不一致。")
    seen_uploads: set[str] = set()
    seen_files: set[str] = set()
    seen_directories: set[str] = set()
    uploaded_bytes = 0
    expanded_bytes = 0
    size_limit = f"{MAX_UPLOAD_BYTES / MIB:g} MiB"
    size_error = f"文件总大小超过 {size_limit}，请减少文件后重试。"
    expanded_error = f"压缩包展开后与普通文件合计超过 {size_limit}，请减少文件后重试。"

    def reserve(relative: str) -> Path:
        parts = relative.split("/")
        key = os.path.normcase(relative)
        parents = {os.path.normcase("/".join(parts[:i])) for i in range(1, len(parts))}
        if key in seen_files or key in seen_directories or not seen_files.isdisjoint(parents):
            raise WebInputError("DUPLICATE_PATH", f"上传内容存在重复或冲突的路径：{relative}")
        if len(seen_files) >= MAX_UPLOAD_FILES:
            raise WebInputError("TOO_MANY_FILES", f"压缩包展开后与普通文件合计最多 {MAX_UPLOAD_FILES} 个文件。")
        seen_files.add(key)
        seen_directories.update(parents)
        if encoding_paths is not None:
            encoding_paths.discard(relative)
        return root.joinpath(*parts)

    def copy_limited(source, target, *, archive: bool) -> None:
        nonlocal uploaded_bytes, expanded_bytes
        while True:
            chunk = source.read(CHUNK_BYTES)
            if not chunk:
                break
            if archive:
                expanded_bytes += len(chunk)
                if expanded_bytes > MAX_UPLOAD_BYTES:
                    raise WebInputError("ARCHIVE_TOO_LARGE", expanded_error, 413)
            else:
                uploaded_bytes += len(chunk)
                expanded_bytes += len(chunk)
                if uploaded_bytes > MAX_UPLOAD_BYTES:
                    raise WebInputError("UPLOAD_TOO_LARGE", size_error, 413)
                if expanded_bytes > MAX_UPLOAD_BYTES:
                    raise WebInputError("ARCHIVE_TOO_LARGE", expanded_error, 413)
            target.write(chunk)

    def store_member(prefix: str, member: str, source) -> None:
        destination = reserve(_safe_relative_path(f"{prefix}/{member}"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("wb") as output:
            copy_limited(source, output, archive=True)

    for storage, raw_path in zip(files, paths):
        relative = _safe_relative_path(raw_path)
        upload_key = os.path.normcase(relative)
        if upload_key in seen_uploads:
            raise WebInputError("DUPLICATE_PATH", f"同一批文件中存在重复路径：{relative}")
        seen_uploads.add(upload_key)
        suffix = Path(relative).suffix.lower()
        if suffix not in ARCHIVE_SUFFIXES:
            destination = reserve(relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("wb") as output:
                copy_limited(storage.stream, output, archive=False)
            continue

        prefix = _safe_relative_path(relative[:-len(suffix)])
        storage.stream.seek(0, os.SEEK_END)
        uploaded_bytes += storage.stream.tell()
        if uploaded_bytes > MAX_UPLOAD_BYTES:
            raise WebInputError("UPLOAD_TOO_LARGE", size_error, 413)
        storage.stream.seek(0)
        if suffix == ".rar":
            has_files = False
            with _open_rar(storage.stream) as archive:
                for count, info in enumerate(archive, start=1):
                    if count > MAX_ARCHIVE_MEMBERS:
                        raise WebInputError("TOO_MANY_FILES", "RAR 内的目录项过多。")
                    member = _safe_relative_path(info.name.replace("\\", "/").rstrip("/"))
                    if info.isdir():
                        continue
                    if not info.isreg() or info.issparse() or info.size < 0:
                        raise WebInputError("INVALID_ARCHIVE", "RAR 包含链接或其他特殊文件。")
                    if expanded_bytes + info.size > MAX_UPLOAD_BYTES:
                        raise WebInputError("ARCHIVE_TOO_LARGE", expanded_error, 413)
                    has_files = True
                    with archive.extractfile(info) as source:
                        store_member(prefix, member, source)
            if not has_files:
                raise WebInputError("EMPTY_ARCHIVE", "RAR 内没有文件。")
            continue
        try:
            with zipfile.ZipFile(storage.stream) as archive:
                members = archive.infolist()
                if len(members) > MAX_ARCHIVE_MEMBERS:
                    raise WebInputError("TOO_MANY_FILES", "ZIP 内的目录项过多。")
                regular = [info for info in members if not info.is_dir()]
                if not regular:
                    raise WebInputError("EMPTY_ARCHIVE", "ZIP 内没有文件。")
                if len(seen_files) + len(regular) > MAX_UPLOAD_FILES:
                    raise WebInputError("TOO_MANY_FILES", f"压缩包展开后与普通文件合计最多 {MAX_UPLOAD_FILES} 个文件。")
                if expanded_bytes + sum(info.file_size for info in regular) > MAX_UPLOAD_BYTES:
                    raise WebInputError("ARCHIVE_TOO_LARGE", expanded_error, 413)
                for info in members:
                    member = _safe_relative_path(info.filename.replace("\\", "/").rstrip("/"))
                    file_type = stat.S_IFMT(info.external_attr >> 16)
                    if info.flag_bits & 1:
                        raise WebInputError("INVALID_ARCHIVE", "不支持加密的 ZIP 文件。")
                    if info.is_dir():
                        if file_type not in {0, stat.S_IFDIR}:
                            raise WebInputError("INVALID_ARCHIVE", "ZIP 包含不支持的目录项。")
                        continue
                    if file_type not in {0, stat.S_IFREG}:
                        raise WebInputError("INVALID_ARCHIVE", "ZIP 包含符号链接或其他特殊文件。")
                    with archive.open(info) as source:
                        store_member(prefix, member, source)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError) as exc:
            raise WebInputError("INVALID_ARCHIVE", "ZIP 文件损坏、加密或使用了不支持的压缩方式。") from exc
    return uploaded_bytes


def _run_job(job: Job) -> None:
    try:
        with _lock:
            job.status = "running"
        def update(count: int) -> None:
            with _lock:
                job.processed = count

        def set_total(count: int) -> None:
            with _lock:
                job.total_candidates = count

        result = scan(job.config, progress=update, cancel=job.cancel_requested.is_set, total=set_total)
        result.root_path = "本次上传（临时文件）"
        result.directory_errors = [
            message.replace(str(job.root), ".") for message in result.directory_errors
        ]
        shutil.rmtree(job.root, ignore_errors=True)
        with _lock:
            if job.cancel_requested.is_set():
                job.status = "cancelled"
            else:
                try:
                    record = report_data(result)
                    save_history(Path(app.config["HISTORY_DB"]), job.id, job.selected_files,
                                 record, report_bytes(result, "json"), report_bytes(result, "csv", raw_csv=True))
                    job.history_id = job.id
                except Exception:
                    app.logger.exception("扫描结果保存到历史记录失败")
                    job.history_error = "统计已完成，但保存历史记录失败。请及时下载本次报告。"
                job.result = result
                job.status = "completed"
    except ScanCancelled:
        with _lock:
            job.status = "cancelled"
    except Exception:
        app.logger.exception("网页扫描任务内部错误")
        with _lock:
            job.status = "failed"
            job.error = "扫描发生内部错误；本次未生成统计结果。请检查日志。"
    finally:
        shutil.rmtree(job.root, ignore_errors=True)


@app.errorhandler(WebInputError)
def _handle_input_error(exc: WebInputError):
    return _error(exc.code, str(exc), exc.status)


@app.errorhandler(RequestEntityTooLarge)
def _handle_request_too_large(_exc: RequestEntityTooLarge):
    return _error("UPLOAD_TOO_LARGE", f"一次最多上传 {MAX_UPLOAD_FILES} 个文件、合计 {MAX_UPLOAD_BYTES // MIB} MiB。", 413)


@app.after_request
def _secure_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'self'"
    )
    return response


@app.get("/")
def index():
    return render_template(
        "index.html", app_token=app.config["APP_TOKEN"],
        max_upload_files=MAX_UPLOAD_FILES, max_upload_bytes=MAX_UPLOAD_BYTES,
        max_upload_mib=MAX_UPLOAD_BYTES // MIB, max_file_mib=MAX_FILE_MIB,
        default_excluded_dirs=sorted(DEFAULT_EXCLUDED_DIRS),
        encoding_options=FALLBACK_ENCODINGS, file_encodings=FILE_ENCODINGS, category_labels=CATEGORY_LABELS,
        issue_type_labels=ISSUE_TYPE_LABELS,
        extended_labels={key: spec[0] for key, spec in EXTENDED_TYPES.items()},
    )


@app.post("/api/jobs")
def create_job():
    _require_token()
    _prune_old_jobs()
    options = _parse_config()
    with _lock:
        active = sum(job.status in {"queued", "running"} for job in _jobs.values())
    if active >= 2:
        raise WebInputError("BUSY", "已有统计任务正在运行，请等待或取消后重试。", 429)
    files = request.files.getlist("files")
    paths = request.form.getlist("paths")
    temporary = Path(tempfile.mkdtemp(prefix="code-counter-upload-"))
    try:
        unmatched_paths = set(options.file_encodings)
        _save_uploads(temporary, files, paths, encoding_paths=unmatched_paths)
        if unmatched_paths:
            raise WebInputError("INVALID_ENCODING", f"本批文件中没有此逐文件编码路径：{min(unmatched_paths)}")
        config = replace(options, root=temporary)
        job = Job(uuid4().hex, temporary, config, len(files))
        with _lock:
            _jobs[job.id] = job
        try:
            _executor.submit(_run_job, job)
        except Exception:
            with _lock:
                _jobs.pop(job.id, None)
            raise
        return jsonify({"job_id": job.id, "selected_files": job.selected_files}), 202
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    finally:
        for storage in files:
            storage.close()


def _get_job(job_id: str) -> Job:
    _prune_old_jobs()
    with _lock:
        job = _jobs.get(job_id)
    if job is None:
        raise WebInputError("JOB_NOT_FOUND", "统计任务不存在或已清除。", 404)
    return job


@app.get("/api/jobs/<job_id>")
def job_status(job_id: str):
    _require_token()
    job = _get_job(job_id)
    with _lock:
        status = job.status
        processed = job.processed
        total_candidates = job.total_candidates
        selected = job.selected_files
        result = job.result
        error = job.error
    body = {"status": status, "processed": processed, "total_candidates": total_candidates, "selected_files": selected}
    if status == "completed" and result is not None:
        body["report"] = report_data(result)
        body["history_id"] = job.history_id
        body["history_error"] = job.history_error
    elif status == "failed":
        body["error"] = error
    return jsonify(body)


@app.delete("/api/jobs/<job_id>")
def delete_job(job_id: str):
    _require_token()
    with _lock:
        job = _jobs.pop(job_id, None)
        if job is not None:
            job.cancel_requested.set()
            job.result = None
    return ("", 204)


@app.get("/api/jobs/<job_id>/report.<format_name>")
def download_report(job_id: str, format_name: str):
    _require_token()
    if format_name not in {"json", "csv"}:
        raise WebInputError("INVALID_FORMAT", "只支持 JSON 或 CSV 报告。")
    job = _get_job(job_id)
    with _lock:
        if job.status != "completed" or job.result is None:
            raise WebInputError("REPORT_NOT_READY", "统计尚未完成，暂不能导出。", 409)
        result = job.result
    from io import BytesIO

    payload = report_bytes(result, format_name, raw_csv=request.args.get("raw") == "1")
    return send_file(
        BytesIO(payload),
        mimetype="application/json" if format_name == "json" else "text/csv; charset=utf-8",
        as_attachment=True,
        download_name=f"code-counter-report.{format_name}",
    )


@app.get("/api/history")
def history_list():
    _require_token()
    try:
        limit = int(request.args.get("limit", "20"))
        offset = int(request.args.get("offset", "0"))
    except ValueError as exc:
        raise WebInputError("INVALID_PAGINATION", "历史记录分页参数必须是整数。") from exc
    if not 1 <= limit <= 100 or not 0 <= offset <= 100000:
        raise WebInputError("INVALID_PAGINATION", "历史记录分页参数超出范围。")
    return jsonify(list_history(Path(app.config["HISTORY_DB"]), limit, offset))


def _history_record(record_id: str) -> tuple[dict, bytes, bytes]:
    record = get_history(Path(app.config["HISTORY_DB"]), record_id)
    if record is None:
        raise WebInputError("HISTORY_NOT_FOUND", "历史记录不存在或已删除。", 404)
    return record


@app.get("/api/history/<record_id>")
def history_detail(record_id: str):
    _require_token()
    return jsonify(_history_record(record_id)[0])


@app.get("/api/history/<record_id>/report.<format_name>")
def history_download(record_id: str, format_name: str):
    _require_token()
    if format_name not in {"json", "csv"}:
        raise WebInputError("INVALID_FORMAT", "只支持 JSON 或 CSV 报告。")
    from io import BytesIO

    record = _history_record(record_id)
    if format_name == "json":
        payload = record[1]
    elif request.args.get("raw") == "1":
        payload = record[2]
    else:
        payload = add_csv_overview(record[0], record[2])
    return send_file(
        BytesIO(payload),
        mimetype="application/json" if format_name == "json" else "text/csv; charset=utf-8",
        as_attachment=True,
        download_name=f"code-counter-{record_id[:8]}.{format_name}",
    )


@app.delete("/api/history/<record_id>")
def history_delete(record_id: str):
    _require_token()
    if not delete_history(Path(app.config["HISTORY_DB"]), record_id):
        raise WebInputError("HISTORY_NOT_FOUND", "历史记录不存在或已删除。", 404)
    return ("", 204)


if __name__ == "__main__":
    print("项目一网页已启动：http://127.0.0.1:5001")
    app.run(host="127.0.0.1", port=5001, debug=False, threaded=True, use_reloader=False)
