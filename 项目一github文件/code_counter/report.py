"""终端展示和可核对的 JSON/CSV 报告。"""

from __future__ import annotations

import codecs
import csv
import io
import json
import os
import tempfile
from pathlib import Path
from statistics import mean, median
from typing import TextIO

from .file_types import CATEGORY_LABELS, ISSUE_TYPE_LABELS, category_for
from .models import LANGUAGE_LABELS, Aggregate, FileSuccess, ScanResult, function_status


COUNTING_RULES = {
    "physical_line": "0 字节为 0 行；末行无换行仍计行；LF 与 CRLF 同口径",
    "blank": "去除行结束符后仅含空白；在注释或多行字符串内也优先计空白",
    "comment": "非空白内容全部属于注释",
    "code": "注释之外含代码或字符串；代码与注释混合计一个代码行",
    "invariant": "total = blank + comment + code；总计 = 常规统计 + 特殊统计",
    "continuation": "续行标记和行号按原始物理行记录；拼接后行数仅供参考",
    "function_count": "统计有实现的命名函数、方法、构造和析构，以及已绑定的 JavaScript 箭头函数。include_lambda 为 true 时额外计入 Lambda 和匿名 JavaScript 箭头函数。纯声明不计数。",
    "code_line_distribution": "最大值、最小值、均值和中位数以该汇总分组内每个文件的代码行数为样本，包含零代码行文件",
    "physical_line_distribution": "最大值、最小值、均值和中位数以该汇总分组内每个文件的物理总行数为样本，包含零行文件",
    "function_length_distribution": "按已识别并纳入统计的函数计算，从签名到函数体结束。物理行含空白和纯注释。有效行沿用源码行分类，签名和独占一行的函数大括号计为代码行。嵌套函数各自作为样本。",
    "python_function_range": "Python 函数从 def 或 async def 到最后一条语句结束。函数内的空行和纯注释计入物理行。装饰器及末尾独立空行和注释只计入文件行数。Lambda 取表达式本身的行范围。",
    "function_details": "逐函数行号从 1 开始，包含起止行。CSV 用 FUNCTION 行保存明细。函数统计状态适用于文件及汇总，逐函数记录另列识别情况。函数诊断无法定位原始行时，line 为 null。",
    "latex": "LaTeX 排版源码按 .tex 和 .sty 分别统计。按常见 LaTeX 写法识别百分号注释、转义和逐字文本。",
    "category_scope": "常规源码只汇总纳入统计的源码。已选范围总计汇总常规源码和勾选纳入的其他文件类别。HTML 内嵌内容计入 HTML 一次。",
}
SCOPE_LABELS = {"overall": "已选范围总计", "source": "常规源码"}
CSV_COLUMNS = (
    "record_type", "relative_path", "language", "scope", "scope_key",
    "total", "blank", "comment", "code", "files", "reason_code",
    "reason_text", "scanned_at", "root_path", "config_json", "counting_rules_json",
    "group", "encoding", "encoding_source", "tags", "continuation_count",
    "continuation_lines", "physical_line_count", "spliced_line_count", "python_crlf_lines",
    "function_count", "function_count_partial", "function_count_partial_files",
    "max_code_lines", "min_code_lines", "mean_code_lines", "median_code_lines",
    "max_physical_lines", "min_physical_lines", "mean_physical_lines", "median_physical_lines",
    "category", "scope_label", "function_diagnostics",
    "function_status", "function_name", "function_kind", "function_start_line", "function_end_line",
    "function_physical_lines", "function_code_lines", "function_recognition",
)


def _function_distributions(result: ScanResult) -> dict[str, dict]:
    lengths: dict[str, list[tuple[int, int]]] = {}
    for item in result.files:
        if item.category == "source" and item.group != "optional":
            lengths.setdefault(item.language, []).extend(
                (func.physical_lines, func.code_lines) for func in item.functions
            )
    distributions = {}
    for language, samples in sorted(lengths.items()):
        fields = {"function_count": len(samples)}
        for column, suffix in enumerate(("physical_lines", "code_lines")):
            values = [pair[column] for pair in samples]
            fields.update({f"{stat.__name__}_{suffix}": stat(values) if values else None
                           for stat in (max, min, mean, median)})
        distributions[language] = fields
    return distributions


def _report_overview(result: ScanResult) -> dict:
    overall, by_language, by_directory = result.aggregates()
    groups, encodings = result.special_aggregates()
    source, categories, by_type = result.category_aggregates()
    return {
        "summary": {
            "discovered": result.discovered,
            "successful": len(result.files),
            "counted": overall.files,
            "optional": groups["optional"].files,
            "skipped": len(result.skipped),
            "failed": len(result.failed),
            "directory_errors": len(result.directory_errors),
            **overall.as_dict(),
        },
        "aggregates": {
            "overall": overall.as_dict(),
            "source": source.as_dict(),
            "languages": {key: value.as_dict() for key, value in sorted(by_language.items())},
            "function_lengths": _function_distributions(result),
            "categories": {
                key: {
                    "included": key in result.config.include_categories,
                    "totals": categories[key].as_dict(),
                    "types": {name: aggregate.as_dict()
                              for name, aggregate in sorted(by_type[key].items())},
                }
                for key in CATEGORY_LABELS if key in categories
            },
            "groups": {key: value.as_dict() for key, value in groups.items()},
            "encodings": {key: value.as_dict() for key, value in sorted(encodings.items())},
            "directories": {key: value.as_dict() for key, value in sorted(by_directory.items())},
        },
    }


def report_data(result: ScanResult) -> dict:
    return {
        **_report_overview(result),
        "schema_version": "1.6",
        "scanned_at": result.scanned_at,
        "root_path": result.root_path,
        "config": result.config.as_dict(),
        "counting_rules": COUNTING_RULES,
        "scope_labels": SCOPE_LABELS,
        "files": [item.as_dict() for item in result.files],
        "skipped": [item.as_dict() for item in result.skipped],
        "failed": [item.as_dict() for item in result.failed],
        "directory_errors": result.directory_errors,
    }


def _write_csv_overview(stream: TextIO, report: dict) -> None:
    write = csv.writer(stream).writerow
    summary = report["summary"]
    aggregates = report["aggregates"]
    languages = aggregates.get("languages", {})
    core = [(key, row) for key, row in languages.items() if category_for(key) == "source"]
    line_fields = ("files", "total", "code", "blank", "comment")
    line_headers = ("文件数", "物理总行", "有效代码行", "空白行", "纯注释行", "代码占比")
    distribution_keys = ("max", "min", "mean", "median")
    distribution_headers = ("最大值", "最小值", "均值", "中位数")

    def percentage(part, whole):
        return f"{part / whole:.1%}" if part is not None and whole else "—"

    def line_values(row):
        return (*(row.get(key, "—") for key in line_fields),
                percentage(row.get("code"), row.get("total")))

    def function_values(row):
        count = row.get("function_count")
        status = row.get("function_status", "未统计" if count is None else "已统计")
        return ("—" if count is None else count, status, row.get("function_count_partial_files", "—"))

    def language_name(key):
        return "C/C++ 头文件" if key == "c-cpp" else LANGUAGE_LABELS.get(key, key)

    def section(title, headers, rows):
        write([])
        write([title])
        write(headers)
        for row in rows:
            write(row)

    write(["代码统计总览"])
    write(["统计时间", report.get("scanned_at", "—")])
    write(["发现文件", "成功解析", "纳入总计", "已统计未纳入", "跳过", "失败", "目录错误"])
    write([summary.get(key, "—") for key in
           ("discovered", "successful", "counted", "optional", "skipped", "failed", "directory_errors")])
    section("行数总览", ("统计范围", *line_headers, "函数数", "函数状态", "待复核文件"), (
        (SCOPE_LABELS[key], *line_values(row), *function_values(row))
        for key, row in (("overall", summary), ("source", aggregates.get("source", {})))
    ))
    if core:
        section("常规源码 · 按语言汇总", ("语言", *line_headers, "函数数", "函数状态", "待复核文件"), (
            (language_name(key), *line_values(row), *function_values(row)) for key, row in core
        ))

        for title, samples in (
            ("按单个函数统计长度", aggregates.get("function_lengths", {})),
            ("按单个源码文件统计长度", languages),
        ):
            headers = tuple(f"{label}{unit}" for unit in ("有效行", "物理行") for label in distribution_headers)
            rows = []
            for key, _ in core:
                sample = samples.get(key, {})
                numbers = (sample.get(f"{stat}_{unit}") for unit in ("code_lines", "physical_lines")
                           for stat in distribution_keys)
                rows.append((language_name(key), *(round(n, 2) if n is not None else "—" for n in numbers)))
            section(title, ("语言", *headers), rows)
        include_lambda = report.get("config", {}).get("include_lambda")
        lambda_label = {True: "已纳入", False: "未纳入"}.get(include_lambda, "旧报告未记录")
        write(["函数统计口径", f"Lambda 和匿名 JavaScript 箭头函数{lambda_label}", "纯声明不计入函数数"])
        if summary.get("function_count_partial_files"):
            write(["带「可能不完整」提示的语言，函数数量和函数长度以已识别的定义为样本。"])

    groups = aggregates.get("groups", {})
    group_labels = {"normal": "常规统计", "special": "特殊统计（已纳入）", "optional": "已统计，未纳入"}
    if groups:
        section("按纳入状态分组", ("分组", *line_headers), (
            (label, *line_values(groups[key])) for key, label in group_labels.items() if key in groups
        ))
    categories = aggregates.get("categories", {})
    if categories:
        section("其他可统计文件", ("类别", "纳入总计", *line_headers), (
            (CATEGORY_LABELS.get(key, key), "是" if row.get("included") else "否", *line_values(row["totals"]))
            for key, row in categories.items()
        ))
    if languages:
        section("语言与类型占比 · 按有效代码行", ("语言或类型", "有效代码行", "占已选范围"), (
            (language_name(key), row["code"], percentage(row["code"], summary.get("code")))
            for key, row in sorted(languages.items(), key=lambda entry: (-entry[1]["code"], entry[0]))
        ))
    write([])
    write(["完整明细（含汇总数据、扫描配置、文件、跳过原因和函数）"])


def add_csv_overview(report: dict, csv_bytes: bytes) -> bytes:
    stream = io.StringIO(newline="")
    _write_csv_overview(stream, report)
    return stream.getvalue().encode("utf-8-sig") + csv_bytes.removeprefix(codecs.BOM_UTF8)


def _aggregate_row(scope: str, key: str, aggregate: Aggregate) -> dict:
    return {
        "record_type": "AGGREGATE",
        "scope": scope,
        "scope_key": key,
        **aggregate.as_dict(),
    }


def _write_csv(stream: TextIO, result: ScanResult, *, raw_csv: bool = False) -> None:
    if not raw_csv:
        _write_csv_overview(stream, {**_report_overview(result), "scanned_at": result.scanned_at,
                                     "config": result.config.as_dict()})
    writer = csv.DictWriter(stream, fieldnames=CSV_COLUMNS, extrasaction="raise")
    writer.writeheader()
    common = {"scanned_at": result.scanned_at, "root_path": result.root_path}

    def write(fields: dict) -> None:
        writer.writerow({**common, **fields})

    def write_file(fields: dict) -> None:
        for key in ("tags", "continuation_lines", "python_crlf_lines"):
            fields[key] = " ".join(map(str, fields[key]))
        if "function_diagnostics" in fields:
            fields["function_diagnostics"] = json.dumps(fields["function_diagnostics"], ensure_ascii=False)
        write(fields)

    overall, by_language, by_directory = result.aggregates()
    source, categories, by_type = result.category_aggregates()
    write({**_aggregate_row("overall", ".", overall), "scope_label": SCOPE_LABELS["overall"]})
    write({**_aggregate_row("category", "source", source), "category": "source", "scope_label": SCOPE_LABELS["source"]})
    for language, aggregate in sorted(by_language.items()):
        write(_aggregate_row("language", language, aggregate))
    for language, fields in _function_distributions(result).items():
        write({"record_type": "AGGREGATE", "scope": "function_length", "scope_key": language,
               "category": "source", "scope_label": SCOPE_LABELS["source"],
               "function_status": function_status(fields["function_count"],
                                                  bool(by_language[language].function_count_partial_files)),
               **fields})
    for key, aggregate in categories.items():
        group = "special" if key in result.config.include_categories else "optional"
        write({**_aggregate_row("category", key, aggregate), "category": key,
               "group": group})
        for language, item in sorted(by_type[key].items()):
            write({**_aggregate_row("category_type", language, item), "category": key,
                   "group": group})

    groups, encodings = result.special_aggregates()
    for group, aggregate in groups.items():
        write(_aggregate_row("group", group, aggregate))
    for encoding, aggregate in sorted(encodings.items()):
        write(_aggregate_row("encoding", encoding, aggregate))
    for directory, aggregate in sorted(by_directory.items()):
        write(_aggregate_row("directory", directory, aggregate))

    write({
        "record_type": "META",
        "scope": "scan",
        "scope_key": "configuration",
        "config_json": json.dumps(result.config.as_dict(), ensure_ascii=False, sort_keys=True),
        "counting_rules_json": json.dumps(COUNTING_RULES, ensure_ascii=False, sort_keys=True),
    })

    for item in result.files:
        write_file({"record_type": "OPTIONAL" if item.group == "optional" else "FILE",
                    **item.as_dict(include_functions=False)})
    for item in result.skipped + result.failed:
        fields = item.as_dict()
        write_file({"record_type": fields.pop("status"), **fields})
    for message in result.directory_errors:
        write({"record_type": "META", "scope": "directory_error", "reason_text": message})
    for item in result.files:
        for function in item.functions:
            write({
                "record_type": "FUNCTION", "relative_path": item.relative_path, "language": item.language,
                "category": item.category, "group": item.group,
                "function_name": function.name, "function_kind": function.kind,
                "function_start_line": function.start_line, "function_end_line": function.end_line,
                "function_physical_lines": function.physical_lines, "function_code_lines": function.code_lines,
                "function_recognition": function.status,
            })


def report_bytes(result: ScanResult, format_name: str, *, raw_csv: bool = False) -> bytes:
    """供网页下载使用，沿用 CLI 的 JSON/CSV 内容与编码。"""
    if format_name == "json":
        return (json.dumps(report_data(result), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if format_name == "csv":
        stream = io.StringIO(newline="")
        _write_csv(stream, result, raw_csv=raw_csv)
        return stream.getvalue().encode("utf-8-sig")
    raise ValueError("报告格式只支持 json 或 csv")


def export_report(result: ScanResult, destination: Path, *, raw_csv: bool = False) -> None:
    suffix = destination.suffix.lower()
    if suffix not in {".json", ".csv"}:
        raise ValueError("报告格式只支持 .json 或 .csv")
    parent = destination.absolute().parent
    if not parent.is_dir():
        raise OSError(f"报告目录不存在：{parent}")
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8-sig" if suffix == ".csv" else "utf-8",
            newline="", prefix=".code-counter-", suffix=".tmp", dir=parent,
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            if suffix == ".csv":
                _write_csv(stream, result, raw_csv=raw_csv)
            else:
                json.dump(report_data(result), stream, ensure_ascii=False, indent=2)
                stream.write("\n")
        os.replace(temporary, destination)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _sorted_files(files: list[FileSuccess], order: str) -> list[FileSuccess]:
    if order == "language":
        return sorted(files, key=lambda item: (item.language, item.relative_path))
    if order == "code":
        return sorted(files, key=lambda item: (-item.counts.code, item.relative_path))
    return sorted(files, key=lambda item: item.relative_path)


def display(result: ScanResult, *, sort_by: str = "path", stream: TextIO) -> None:
    overall, by_language, by_directory = result.aggregates()
    groups, encodings = result.special_aggregates()
    source, categories, by_type = result.category_aggregates()
    source_languages = {key: value for key, value in by_language.items() if category_for(key) == "source"}
    print("扫描摘要", file=stream)
    print(f"  根路径：{result.root_path}", file=stream)
    print(
        f"  发现 {result.discovered}；成功解析 {len(result.files)}；计入 {overall.files}；"
        f"跳过 {len(result.skipped)}；失败 {len(result.failed)}",
        file=stream,
    )
    if result.directory_errors:
        print(f"  目录遍历错误 {len(result.directory_errors)}（本次结果部分完成）", file=stream)
    print(
        f"  合计：总行 {overall.counts.total}，空白 {overall.counts.blank}，"
        f"纯注释 {overall.counts.comment}，代码 {overall.counts.code}，"
        f"代码占比 {overall.counts.code_ratio}",
        file=stream,
    )
    print("  行数合计 = 常规统计 + 已计入的特殊统计。", file=stream)
    for label, key in (("常规统计", "normal"), ("特殊统计", "special"), ("未计入总计的已统计文件", "optional")):
        aggregate = groups[key]
        print(f"  {label}：{aggregate.files} 文件，{aggregate.counts.total} 物理行", file=stream)
    if encodings:
        print("按编码汇总（已计入）", file=stream)
        for encoding, aggregate in sorted(encodings.items()):
            print(f"  {encoding}：{aggregate.files} 文件，{aggregate.counts.total} 物理行", file=stream)
    print(f"常规源码 · 按语言汇总（{source.files} 文件，{source.counts.code} 有效行）", file=stream)
    if not source_languages:
        print("  暂无成功文件", file=stream)
    for language, aggregate in sorted(source_languages.items()):
        counts = aggregate.counts
        metrics = aggregate.as_dict()
        partial = aggregate.function_count_partial_files
        count = aggregate.as_dict()["function_count"]
        function_count = f"{count}（{partial} 个文件可能不完整）" if partial else str(count) if count is not None else "未统计"
        print(
            f"  {LANGUAGE_LABELS[language]}：{aggregate.files} 文件，"
            f"总行 {counts.total}，空白 {counts.blank}，注释 {counts.comment}，"
            f"代码 {counts.code}，占比 {counts.code_ratio}，函数 {function_count}，"
            f"每文件物理行最大 {metrics['max_physical_lines']}，最小 {metrics['min_physical_lines']}，"
            f"均值 {metrics['mean_physical_lines']:.2f}，中位数 {metrics['median_physical_lines']:g}；"
            f"每文件有效行最大 {metrics['max_code_lines']}，最小 {metrics['min_code_lines']}，"
            f"均值 {metrics['mean_code_lines']:.2f}，中位数 {metrics['median_code_lines']:g}",
            file=stream,
        )
    if categories:
        print("其他可统计文件", file=stream)
    for key in categories:
        included = "已纳入总计" if key in result.config.include_categories else "单独统计"
        print(f"  {CATEGORY_LABELS[key]}（{included}）", file=stream)
        for language, aggregate in sorted(by_type[key].items()):
            counts = aggregate.counts
            print(f"    {LANGUAGE_LABELS[language]}：{aggregate.files} 文件，物理行 {counts.total}，"
                  f"空白 {counts.blank}，注释 {counts.comment}，有效行 {counts.code}", file=stream)
    print("按目录汇总", file=stream)
    if not by_directory:
        print("  暂无成功文件", file=stream)
    for directory, aggregate in sorted(by_directory.items()):
        counts = aggregate.counts
        print(
            f"  {directory}：{aggregate.files} 文件，总行 {counts.total}，"
            f"空白 {counts.blank}，注释 {counts.comment}，代码 {counts.code}，"
            f"占比 {counts.code_ratio}",
            file=stream,
        )
    print("逐文件明细", file=stream)
    if not result.files:
        print("  暂无成功文件", file=stream)
    for item in _sorted_files(result.files, sort_by):
        counts = item.counts
        print(
            f"  {item.relative_path} [{item.language}] "
            f"总行={counts.total} 空白={counts.blank} 注释={counts.comment} "
            f"代码={counts.code} 占比={counts.code_ratio} 函数={item.function_count if item.function_count is not None else '未统计'}"
            + ("（可能不完整）" if item.function_count_partial else "")
            + ("（未计入总计）" if item.group == "optional" else ""),
            file=stream,
        )
    print("跳过／失败清单", file=stream)
    if not (result.skipped or result.failed or result.directory_errors):
        print("  无", file=stream)
    for item in result.skipped + result.failed:
        print(f"  {item.status} {item.relative_path} [{ISSUE_TYPE_LABELS[item.category]}] "
              f"[{item.reason_code}] {item.reason_text}", file=stream)
    for error in result.directory_errors:
        print(f"  FAIL 目录遍历 [{error}]", file=stream)
    print("特殊情况明细", file=stream)
    for item in [*result.files, *result.skipped]:
        details = item.details
        if not details.tags:
            continue
        parts = []
        if details.encoding:
            encoding_source = {"user": "（备用）", "override": "（逐文件指定）"}.get(details.encoding_source, "")
            parts.append(f"编码 {details.encoding}{encoding_source}")
        if details.continuation_lines:
            lines = "、".join(map(str, details.continuation_lines))
            parts.append(f"物理 {details.physical_line_count} 行，{len(details.continuation_lines)} 个续行标记"
                         f"（第 {lines} 行），拼接后 {details.spliced_line_count} 行")
        if details.python_crlf_lines:
            parts.append("Python 字符串 CRLF 续行在第 " + "、".join(map(str, details.python_crlf_lines)) + " 行")
        if isinstance(item, FileSuccess):
            parts.append(LANGUAGE_LABELS[item.language])
        else:
            parts.append(item.reason_text)
        print(f"  {item.relative_path} · " + " · ".join(parts), file=stream)
