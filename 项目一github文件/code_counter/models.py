"""扫描、词法分析和报告模块共享的数据契约。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from statistics import median
from typing import Literal

from .file_types import EXTENDED_TYPES, category_for

LANGUAGE_BY_SUFFIX = {
    ".py": "py",
    ".pyi": "py",
    ".pyx": "cython",
    ".pxd": "cython",
    ".cs": "cs",
    ".java": "java",
    ".js": "js",
    ".c": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".h": "c-cpp",
    ".hpp": "c-cpp",
}
LANGUAGE_LABELS = {
    "py": "Python",
    "cython": "Cython",
    "cs": "C#",
    "java": "Java",
    "js": "JavaScript",
    "c": "C",
    "cpp": "C++",
    "c-cpp": "C/C++",
    **{key: spec[0] for key, spec in EXTENDED_TYPES.items()},
}
DEFAULT_EXCLUDED_DIRS = frozenset({".git", ".venv", "node_modules", "venv", "dist", "build"})
MAX_FILE_MIB = 16
MAX_FILE_BYTES = MAX_FILE_MIB * 1024 * 1024
FALLBACK_ENCODINGS = {"gb18030": "GB18030", "cp1252": "Windows-1252", "shift_jis": "Shift JIS",
                      "utf-16-le": "UTF-16 LE", "utf-16-be": "UTF-16 BE"}
FILE_ENCODINGS = {"utf-8": "UTF-8", **FALLBACK_ENCODINGS}
SPECIAL_LANGUAGES = frozenset({"cs", "cython"})


@dataclass(frozen=True)
class LineCounts:
    total: int = 0
    blank: int = 0
    comment: int = 0
    code: int = 0

    def __post_init__(self) -> None:
        if min(self.total, self.blank, self.comment, self.code) < 0:
            raise ValueError("行数不能为负数")
        if self.total != self.blank + self.comment + self.code:
            raise ValueError("行分类恒等式不成立")

    def __add__(self, other: LineCounts) -> LineCounts:
        return LineCounts(
            self.total + other.total,
            self.blank + other.blank,
            self.comment + other.comment,
            self.code + other.code,
        )

    def as_dict(self) -> dict[str, int]:
        return asdict(self)

    @property
    def code_ratio(self) -> str:
        return "—" if self.total == 0 else f"{self.code / self.total:.1%}"


@dataclass(frozen=True)
class FileDetails:
    encoding: str | None = None
    encoding_source: str | None = None
    tags: tuple[str, ...] = ()
    continuation_lines: tuple[int, ...] = ()
    physical_line_count: int | None = None
    spliced_line_count: int | None = None
    python_crlf_lines: tuple[int, ...] = ()

    def as_dict(self) -> dict:
        return {**asdict(self), "continuation_count": len(self.continuation_lines)}


def function_status(count: int | None, partial: bool) -> str:
    if count is None:
        return "未统计"
    return "可能不完整" if partial else "已统计"


@dataclass(frozen=True, slots=True)
class FunctionDetail:
    name: str
    kind: str
    start_line: int
    end_line: int
    physical_lines: int
    code_lines: int
    status: str


@dataclass(frozen=True)
class FileSuccess:
    relative_path: str
    language: str
    counts: LineCounts
    group: Literal["normal", "special", "optional"] = "normal"
    details: FileDetails = field(default_factory=FileDetails)
    function_count: int | None = 0
    function_count_partial: bool = False
    functions: tuple[FunctionDetail, ...] = ()
    function_diagnostics: tuple[tuple[int | None, str], ...] = ()

    @property
    def category(self) -> str:
        return category_for(self.language)

    def as_dict(self, *, include_functions: bool = True) -> dict:
        fields = {"relative_path": self.relative_path, "language": self.language, **self.counts.as_dict(),
                "group": self.group, "category": self.category, **self.details.as_dict(), "function_count": self.function_count,
                "function_status": function_status(self.function_count, self.function_count_partial),
                "function_count_partial": self.function_count_partial,
                "function_diagnostics": [{"line": line, "reason": reason} for line, reason in self.function_diagnostics]}
        if include_functions and self.function_count is not None:
            fields["functions"] = [asdict(item) for item in self.functions]
        return fields


@dataclass(frozen=True)
class FileIssue:
    relative_path: str
    reason_code: str
    reason_text: str
    status: Literal["SKIP", "FAIL"]
    details: FileDetails = field(default_factory=FileDetails)
    category: str = "unknown"

    def as_dict(self) -> dict:
        return {"relative_path": self.relative_path, "reason_code": self.reason_code,
                "reason_text": self.reason_text, "status": self.status, "category": self.category,
                **self.details.as_dict()}


@dataclass
class Aggregate:
    files: int = 0
    counts: LineCounts = field(default_factory=LineCounts)
    function_count: int = 0
    function_count_partial_files: int = 0
    function_files: int = 0
    code_lines_per_file: list[int] = field(default_factory=list, repr=False)
    physical_lines_per_file: list[int] = field(default_factory=list, repr=False)

    def add(self, item: FileSuccess) -> None:
        self.files += 1
        self.counts = self.counts + item.counts
        self.function_count += item.function_count or 0
        self.function_files += int(item.function_count is not None)
        self.function_count_partial_files += int(item.function_count_partial)
        self.code_lines_per_file.append(item.counts.code)
        self.physical_lines_per_file.append(item.counts.total)

    def as_dict(self) -> dict[str, int | float | str | None]:
        sizes = self.code_lines_per_file
        physical_sizes = self.physical_lines_per_file
        functions = self.function_count if self.function_files or not self.files else None
        return {
            "files": self.files, **self.counts.as_dict(),
            "function_count": functions,
            "function_status": function_status(functions, bool(self.function_count_partial_files)),
            "function_count_partial_files": self.function_count_partial_files,
            "max_code_lines": max(sizes, default=None),
            "min_code_lines": min(sizes, default=None),
            "mean_code_lines": self.counts.code / self.files if self.files else None,
            "median_code_lines": median(sizes) if sizes else None,
            "max_physical_lines": max(physical_sizes, default=None),
            "min_physical_lines": min(physical_sizes, default=None),
            "mean_physical_lines": self.counts.total / self.files if self.files else None,
            "median_physical_lines": median(physical_sizes) if physical_sizes else None,
        }


@dataclass(frozen=True)
class ScanConfig:
    root: Path
    excludes: tuple[str, ...] = ()
    languages: frozenset[str] | None = None
    fallback_encoding: str | None = None
    include_python_crlf: bool = False
    include_categories: frozenset[str] = frozenset()
    fallback_encodings: tuple[str, ...] = ()
    file_encodings: dict[str, str] = field(default_factory=dict)
    include_lambda: bool = False

    @property
    def encoding_candidates(self) -> tuple[str, ...]:
        return self.fallback_encodings or ((self.fallback_encoding,) if self.fallback_encoding else ())

    def as_dict(self) -> dict:
        candidates = self.encoding_candidates
        return {
            "exclude": list(self.excludes),
            "languages": sorted(self.languages) if self.languages is not None else None,
            "default_excluded_directories": sorted(DEFAULT_EXCLUDED_DIRS),
            "follow_symlinks": False,
            "max_file_bytes": MAX_FILE_BYTES,
            "fallback_encoding": candidates[0] if len(candidates) == 1 else None,
            "fallback_encodings": list(candidates),
            "file_encodings": dict(self.file_encodings),
            "include_lambda": self.include_lambda,
            "include_python_crlf": self.include_python_crlf,
            "include_categories": sorted(self.include_categories),
        }


@dataclass
class ScanResult:
    root_path: str
    config: ScanConfig
    scanned_at: str
    files: list[FileSuccess] = field(default_factory=list)
    skipped: list[FileIssue] = field(default_factory=list)
    failed: list[FileIssue] = field(default_factory=list)
    directory_errors: list[str] = field(default_factory=list)

    @property
    def discovered(self) -> int:
        return len(self.files) + len(self.skipped) + len(self.failed)

    @property
    def partial(self) -> bool:
        return bool(self.failed or self.directory_errors)

    def aggregates(self) -> tuple[Aggregate, dict[str, Aggregate], dict[str, Aggregate]]:
        overall = Aggregate()
        by_language: dict[str, Aggregate] = {}
        by_directory: dict[str, Aggregate] = {}
        for item in self.files:
            if item.group == "optional":
                continue
            overall.add(item)
            by_language.setdefault(item.language, Aggregate()).add(item)
            parent = Path(item.relative_path).parent
            parts = () if str(parent) == "." else parent.parts
            directories = ["."]
            directories.extend("/".join(parts[:index]) for index in range(1, len(parts) + 1))
            for directory in directories:
                by_directory.setdefault(directory, Aggregate()).add(item)
        return overall, by_language, by_directory

    def special_aggregates(self) -> tuple[dict[str, Aggregate], dict[str, Aggregate]]:
        groups = {name: Aggregate() for name in ("normal", "special", "optional")}
        encodings: dict[str, Aggregate] = {}
        for item in self.files:
            groups[item.group].add(item)
            if item.group != "optional" and item.details.encoding is not None:
                encodings.setdefault(item.details.encoding, Aggregate()).add(item)
        return groups, encodings

    def category_aggregates(self) -> tuple[Aggregate, dict[str, Aggregate], dict[str, dict[str, Aggregate]]]:
        source = Aggregate()
        categories: dict[str, Aggregate] = {}
        by_type: dict[str, dict[str, Aggregate]] = {}
        for item in self.files:
            if item.category == "source":
                if item.group != "optional":
                    source.add(item)
                continue
            categories.setdefault(item.category, Aggregate()).add(item)
            by_type.setdefault(item.category, {}).setdefault(item.language, Aggregate()).add(item)
        return source, categories, by_type
