"""命令行入口；进度和错误走 stderr，统计展示走 stdout。"""

from __future__ import annotations

import argparse
import sys
import time
import traceback
from pathlib import Path

from .file_types import CATEGORY_LABELS, EXTENDED_BY_SUFFIX
from .models import DEFAULT_EXCLUDED_DIRS, FALLBACK_ENCODINGS, LANGUAGE_BY_SUFFIX, LANGUAGE_LABELS, ScanConfig
from .report import display, export_report
from .scanner import ScanInputError, scan


class _Progress:
    def __init__(self) -> None:
        self.last_time = time.monotonic()
        self.last_count = 0

    def tick(self, count: int) -> None:
        now = time.monotonic()
        if count - self.last_count >= 25 or now - self.last_time >= 1:
            print(f"已处理 {count} 个文件…", file=sys.stderr)
            self.last_count = count
            self.last_time = now


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-counter",
        description="本地多语言代码量统计工具；只汇总完整解析成功的文件。",
        epilog=(
            f"支持 {'/'.join((*LANGUAGE_BY_SUFFIX, *EXTENDED_BY_SUFFIX))}；语言标识：{','.join(LANGUAGE_LABELS)}。"
            "物理行分为空白、纯注释、代码三类；"
            f"混合行计代码，空文件为 0 行。默认排除 {'/'.join(sorted(DEFAULT_EXCLUDED_DIRS))}。"
            "示例：code-counter -p ./project -e tests -l py,java -o result.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-p", "--path", required=True, type=Path, help="单个文件或项目目录")
    parser.add_argument("-e", "--exclude", action="append", default=[], help="额外排除路径或模式，可重复")
    parser.add_argument("-l", "--lang", help="逗号分隔的语言和类型标识，不区分大小写，仅显式指定辅助类型时才筛选辅助文件")
    parser.add_argument("-o", "--output", type=Path, help="报告路径，只支持 .json 或 .csv")
    parser.add_argument("--raw-csv", action="store_true", help="导出原始单表 CSV，供脚本读取")
    parser.add_argument("--sort", choices=("path", "language", "code"), default="path", help="逐文件展示排序")
    parser.add_argument("--fallback-encoding", action="append", default=[], choices=FALLBACK_ENCODINGS,
                        help="无 BOM 且非 UTF-8 时使用的备用编码，可重复并按给定顺序尝试")
    parser.add_argument("--include-python-crlf", action="store_true", help="将 Python 字符串 CRLF 续行文件纳入总计")
    parser.add_argument("--include-lambda", action="store_true", help="将 Lambda 和匿名 JavaScript 箭头函数纳入函数统计")
    parser.add_argument("--include-category", action="append", choices=CATEGORY_LABELS, default=[],
                        help="将指定的其他文件类别纳入总计，可重复")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.output is not None and args.output.suffix.lower() not in {".json", ".csv"}:
            raise ScanInputError("--output 只接受 .json 或 .csv 后缀")
        languages = None
        if args.lang is not None:
            names = [name.strip().lower() for name in args.lang.split(",")]
            if not names or any(not name or name not in LANGUAGE_LABELS for name in names):
                raise ScanInputError(f"--lang 只能包含 {','.join(LANGUAGE_LABELS)}，且不能留空")
            languages = frozenset(names)
        config = ScanConfig(args.path, tuple(args.exclude), languages,
                            include_python_crlf=args.include_python_crlf,
                            include_lambda=args.include_lambda,
                            include_categories=frozenset(args.include_category),
                            fallback_encodings=tuple(dict.fromkeys(args.fallback_encoding)))
        progress = _Progress()
        result = scan(config, progress.tick)
        if result.discovered:
            print(f"已处理 {result.discovered} 个文件。", file=sys.stderr)
        display(result, sort_by=args.sort, stream=sys.stdout)
        if args.output is not None:
            try:
                export_report(result, args.output, raw_csv=args.raw_csv)
            except (OSError, ValueError) as exc:
                print(f"报告导出失败：{exc}", file=sys.stderr)
                return 4
            print(f"报告已导出：{args.output}", file=sys.stderr)
        return 3 if result.partial else 0
    except ScanInputError as exc:
        print(f"输入错误：{exc}", file=sys.stderr)
        parser.print_usage(sys.stderr)
        return 2
    except Exception:
        print("程序内部错误（未记作正常跳过）：", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
