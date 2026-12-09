"""路径遍历、过滤、源码解码和逐文件故障隔离。"""

from __future__ import annotations

import codecs
import fnmatch
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from itertools import accumulate
from pathlib import Path
from typing import Callable, Iterator

from .extended_lexer import count_extended_lines
from .file_types import CATEGORY_LABELS, EXTENDED_TYPES, ISSUE_TYPE_LABELS, category_for, extended_type, non_source_type, shebang_type
from .function_metrics import recognize_functions
from .lexer import LexicalNotes, UnsupportedSyntax, classify_lines, count_line_categories
from .models import (
    DEFAULT_EXCLUDED_DIRS,
    FALLBACK_ENCODINGS,
    FILE_ENCODINGS,
    LANGUAGE_BY_SUFFIX,
    LANGUAGE_LABELS,
    MAX_FILE_BYTES,
    MAX_FILE_MIB,
    SPECIAL_LANGUAGES,
    FileDetails,
    FileIssue,
    FileSuccess,
    FunctionDetail,
    ScanConfig,
    ScanResult,
)


class ScanInputError(ValueError):
    """参数或扫描根路径不合法。"""


class ScanCancelled(Exception):
    """用户取消扫描；不返回未完成的统计结果。"""


class SkippedFile(ValueError):
    def __init__(self, code: str, message: str, details: FileDetails | None = None, *, category: str | None = None):
        super().__init__(message)
        self.code = code
        self.details = details
        self.category = category


# 保留源码中正常使用的 TAB、LF、FF、CR；其余 ASCII 控制字节和 DEL
# 是明显的非文本信号。
_BINARY_CONTROL = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_RAW_BINARY_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_READ_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True)
class SourceText:
    text: str
    encoding: str
    encoding_source: str


def _normalized(path: str) -> str:
    return os.path.normcase(path.replace("/", os.sep).replace("\\", os.sep))


def validate_excludes(patterns: tuple[str, ...]) -> None:
    for pattern in patterns:
        if not pattern or pattern.isspace():
            raise ScanInputError("--exclude 不能是空模式")
        if pattern.count("[") != pattern.count("]"):
            raise ScanInputError(f"排除模式方括号不匹配: {pattern}")


def _matches_exclude(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    normalized_relative = _normalized(relative)
    parts = Path(relative).parts
    for pattern in patterns:
        candidate = Path(pattern)
        has_glob = any(char in pattern for char in "*?[")
        if candidate.is_absolute():
            actual = _normalized(str(path.absolute()))
            target = _normalized(str(candidate.absolute()))
            if (fnmatch.fnmatchcase(actual, target) if has_glob
                    else actual == target or actual.startswith(target + os.sep)):
                return True
            continue
        normalized_pattern = _normalized(pattern)
        if os.sep not in normalized_pattern:
            if any(
                fnmatch.fnmatchcase(_normalized(part), normalized_pattern)
                if has_glob else _normalized(part) == normalized_pattern
                for part in parts
            ):
                return True
        elif has_glob:
            if fnmatch.fnmatchcase(normalized_relative, normalized_pattern):
                return True
        elif normalized_relative == normalized_pattern or normalized_relative.startswith(normalized_pattern + os.sep):
            return True
    return False


def read_source(path: Path, fallback_encoding: str | tuple[str, ...] | None = None, *,
                override_encoding: str | None = None) -> SourceText:
    """有 BOM 时按标记解码；无标记时优先 UTF-8，再按指定顺序尝试。"""
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise SkippedFile("TOO_LARGE", f"文件超过 {MAX_FILE_MIB} MiB（{size} 字节）")
    raw = bytearray()
    with path.open("rb") as stream:
        while chunk := stream.read(min(_READ_CHUNK_BYTES, MAX_FILE_BYTES - len(raw) + 1)):
            raw.extend(chunk)
            if len(raw) > MAX_FILE_BYTES:
                raise SkippedFile("TOO_LARGE", f"读取期间文件增长并超过 {MAX_FILE_MIB} MiB")
    if raw.startswith(b"\xff\xd8\xff"):
        raise SkippedFile("BINARY_CONTENT", "检测到 JPEG 图片", FileDetails(tags=("jpeg",)), category="media")
    if raw.startswith((b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")):
        raise SkippedFile("BINARY_CONTENT", "检测到图片文件签名", category="media")
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise SkippedFile("NON_UTF8", "检测到 UTF-32 BOM，当前解码选项不支持",
                          FileDetails(tags=("encoding_unknown",)))
    for bom, encoding in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                          (codecs.BOM_UTF16_BE, "utf-16-be")):
        if raw.startswith(bom):
            if override_encoding is not None and override_encoding != encoding:
                raise SkippedFile("NON_UTF8", f"指定编码 {override_encoding} 与文件 BOM（{encoding}）冲突",
                                  FileDetails(encoding_source="override", tags=("encoding_unknown",)))
            text = raw[len(bom):].decode(encoding)
            _reject_control(_BINARY_CONTROL.search(text))
            return SourceText(text, encoding, "override" if override_encoding else "bom")

    if override_encoding is not None:
        if not override_encoding.startswith("utf-16-"):
            _reject_control(_RAW_BINARY_CONTROL.search(raw))
        text = raw.decode(override_encoding)
        _reject_control(_BINARY_CONTROL.search(text))
        return SourceText(text, override_encoding, "override")

    candidates = (fallback_encoding,) if isinstance(fallback_encoding, str) else fallback_encoding or ()
    control = _RAW_BINARY_CONTROL.search(raw)
    if control is None:
        try:
            return SourceText(raw.decode("utf-8"), "utf-8", "default")
        except UnicodeDecodeError:
            pass

    # 无 BOM 时，要求 UTF-16 的 NUL 字节明显集中于对应字节位。
    # 仅凭解码成功会把普通单字节编码误读成 UTF-16。
    utf16_candidate = None
    if control is not None and b"\x00" in raw and any(name.startswith("utf-16-") for name in candidates):
        even_nuls = raw[::2].count(b"\x00")
        odd_nuls = raw[1::2].count(b"\x00")
        if odd_nuls >= 2 and odd_nuls > 2 * even_nuls:
            utf16_candidate = "utf-16-le"
        elif even_nuls >= 2 and even_nuls > 2 * odd_nuls:
            utf16_candidate = "utf-16-be"

    for encoding in candidates:
        if encoding.startswith("utf-16-"):
            if encoding != utf16_candidate:
                continue
        elif control is not None:
            continue
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if not _BINARY_CONTROL.search(text):
            return SourceText(text, encoding, "user")

    _reject_control(control)
    raise SkippedFile("NON_UTF8", "编码未确认或文件无法按所选编码解码",
                      FileDetails(tags=("encoding_unknown",)))


def _reject_control(match: re.Match | None) -> None:
    if match is None:
        return
    value = match.group()[0]
    code = value if isinstance(value, int) else ord(value)
    raise SkippedFile("BINARY_CONTENT", f"文件含异常控制字符 0x{code:02X}，视为二进制内容")


def _iter_files(root: Path, result: ScanResult) -> Iterator[Path]:
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                children = sorted(entries, key=lambda item: item.name)
        except OSError as exc:
            if directory == root:
                raise ScanInputError(f"无法遍历扫描根目录：{exc}") from exc
            result.directory_errors.append(f"{directory}: {exc}")
            continue
        next_directories: list[Path] = []
        for entry in children:
            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            try:
                if entry.is_symlink():
                    # Directory links are pruned; file links enter the skip list.
                    if entry.is_dir(follow_symlinks=True):
                        continue
                    yield path
                elif entry.is_dir(follow_symlinks=False):
                    if _normalized(entry.name) in {_normalized(name) for name in DEFAULT_EXCLUDED_DIRS}:
                        continue
                    if _matches_exclude(path, relative, result.config.excludes):
                        continue
                    next_directories.append(path)
                else:
                    yield path
            except OSError:
                # A vanished or inaccessible entry is still a discovered file.
                yield path
        stack.extend(reversed(next_directories))


def _issue(relative: str, code: str, reason: str, *, failed: bool = False,
           details: FileDetails | None = None, category: str = "unknown") -> FileIssue:
    return FileIssue(relative, code, reason, "FAIL" if failed else "SKIP", details or FileDetails(), category)


def _details(source: SourceText, language: str, notes: LexicalNotes) -> FileDetails:
    tags = []
    if source.encoding != "utf-8":
        tags.append("non_utf8")
    if source.encoding_source == "override":
        tags.append("encoding_override")
    if notes.continuation_lines:
        tags.append("c_continuation")
    if notes.python_crlf_lines:
        tags.append("python_crlf")
    if language in SPECIAL_LANGUAGES:
        tags.append("additional_language")
    return FileDetails(
        encoding=source.encoding, encoding_source=source.encoding_source, tags=tuple(tags),
        continuation_lines=notes.continuation_lines, physical_line_count=notes.physical_line_count,
        spliced_line_count=notes.spliced_line_count, python_crlf_lines=tuple(notes.python_crlf_lines),
    )


def _process_file(path: Path, root: Path, config: ScanConfig, *, single_file: bool) -> FileSuccess | FileIssue:
    relative = path.name if single_file else path.relative_to(root).as_posix()
    non_source = non_source_type(path)
    language = LANGUAGE_BY_SUFFIX.get(path.suffix.lower()) or extended_type(path)
    category = non_source or (category_for(language) if language else "unknown")
    if path.is_symlink():
        return _issue(relative, "SYMLINK", "默认不跟随文件符号链接", category=category)
    if _matches_exclude(path, relative, config.excludes):
        return _issue(relative, "EXCLUDED", "匹配用户排除项", category=category)
    if non_source:
        return _issue(relative, "NON_SOURCE", f"按文件名识别为{ISSUE_TYPE_LABELS[category]}，单独列出", category=category)
    override = config.file_encodings.get(relative)
    try:
        if not stat.S_ISREG(path.stat(follow_symlinks=False).st_mode):
            raise SkippedFile("NOT_REGULAR_FILE", "不是普通文件，不读取")
        if language is None and not path.suffix:
            with path.open("rb") as stream:
                language = shebang_type(stream.readline(512))
            if language:
                category = category_for(language)
        if language is None:
            return _issue(relative, "UNKNOWN_LANGUAGE", "没有匹配的扩展名、文件名或脚本解释器")
        if config.languages is not None and language not in config.languages:
            # A language-only selection leaves auxiliary types available for separate reporting.
            if category == "source" or not config.languages.isdisjoint(EXTENDED_TYPES):
                return _issue(relative, "LANGUAGE_FILTERED", "不在指定语言分类内", category=category)
        candidates = config.encoding_candidates
        if override is not None:
            source = read_source(path, override_encoding=override)
        else:
            source = read_source(path, candidates) if candidates else read_source(path)
    except SkippedFile as exc:
        return _issue(relative, exc.code, str(exc), details=exc.details, category=exc.category or category)
    except UnicodeDecodeError:
        reason = f"文件无法按指定编码 {override} 解码" if override else "编码未确认或文件无法按所选编码解码"
        return _issue(relative, "NON_UTF8", reason, category=category,
                      details=FileDetails(encoding_source="override" if override else None, tags=("encoding_unknown",)))
    except FileNotFoundError:
        return _issue(relative, "FILE_DISAPPEARED", "扫描期间文件消失", failed=True, category=category)
    except PermissionError:
        return _issue(relative, "PERMISSION_DENIED", "没有读取权限", failed=True, category=category)
    except OSError as exc:
        return _issue(relative, "IO_ERROR", f"读取失败：{exc}", failed=True, category=category)
    notes = LexicalNotes()
    try:
        if category == "source":
            lines = classify_lines(source.text, language, notes=notes)
            counts = count_line_categories(lines)
        else:
            counts = count_extended_lines(source.text, language)
    except UnsupportedSyntax as exc:
        return _issue(relative, "UNSUPPORTED_SYNTAX", str(exc), details=_details(source, language, notes), category=category)
    details = _details(source, language, notes)
    if category != "source":
        group = "special" if category in config.include_categories else "optional"
    elif notes.python_crlf_lines and not config.include_python_crlf:
        group = "optional"
    else:
        group = "special" if details.tags else "normal"
    functions, partial = (None, False) if category != "source" else (0, False)
    function_details = ()
    diagnostics: list[tuple[int | None, str]] = []
    if category == "source" and counts.code:
        located: list[tuple[int, str]] = []
        spans, partial = recognize_functions(source.text, language, suffix=path.suffix.lower(),
                                             include_lambda=config.include_lambda, diagnostics=located)
        diagnostics.extend((line if 1 <= line <= counts.total else None, reason) for line, reason in located)
        if partial and not diagnostics:
            diagnostics.append((None, "语法解析未完成，未能定位异常行"))
        functions = len(spans)
        if spans:
            prefix = list(accumulate((line == "code" for line in lines), initial=0))
            function_details = tuple(
                FunctionDetail(span.name, span.kind, span.start + 1, span.end, span.end - span.start,
                               prefix[span.end] - prefix[span.start],
                               "边界待核对" if span.uncertain else "已识别")
                for span in sorted(spans, key=lambda item: (item.start, item.end, item.name))
            )
    return FileSuccess(relative, language, counts, group, details, functions, partial, function_details, tuple(diagnostics))


def scan(
    config: ScanConfig,
    progress: Callable[[int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    total: Callable[[int], None] | None = None,
) -> ScanResult:
    validate_excludes(config.excludes)
    if any(encoding not in FALLBACK_ENCODINGS for encoding in config.encoding_candidates):
        raise ScanInputError("备用编码不受支持")
    if any(encoding not in FILE_ENCODINGS for encoding in config.file_encodings.values()):
        raise ScanInputError("逐文件指定的编码不受支持")
    if config.languages is not None and not config.languages:
        raise ScanInputError("语言筛选不能为空")
    if config.languages is not None and not config.languages.issubset(LANGUAGE_LABELS):
        raise ScanInputError("语言筛选包含未知分类")
    if not config.include_categories.issubset(CATEGORY_LABELS):
        raise ScanInputError("纳入总计的文件类别无效")
    root = config.root.absolute()
    if not root.exists():
        raise ScanInputError(f"扫描路径不存在：{root}")
    if root.is_symlink():
        raise ScanInputError("扫描根路径是符号链接；默认不跟随")
    single_file = root.is_file()
    if not (single_file or root.is_dir()):
        raise ScanInputError("扫描路径必须是普通文件或目录")
    result = ScanResult(
        root_path=str(root),
        config=config,
        scanned_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    paths = [root] if single_file else _iter_files(root, result)
    if total is not None:
        # 网页限制单次文件数，可先计数以显示准确进度；CLI 继续流式遍历。
        paths = list(paths)
        total(len(paths))
    for path in paths:
        if cancel is not None and cancel():
            raise ScanCancelled("扫描已取消")
        item = _process_file(path, root, config, single_file=single_file)
        if isinstance(item, FileSuccess):
            result.files.append(item)
        elif item.status == "SKIP":
            result.skipped.append(item)
        else:
            result.failed.append(item)
        if progress is not None:
            progress(result.discovered)
    if cancel is not None and cancel():
        raise ScanCancelled("扫描已取消")
    result.files.sort(key=lambda item: item.relative_path)
    result.skipped.sort(key=lambda item: item.relative_path)
    result.failed.sort(key=lambda item: item.relative_path)
    return result
