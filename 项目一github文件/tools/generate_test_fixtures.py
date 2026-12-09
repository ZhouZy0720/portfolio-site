"""生成不能用普通文本补丁准确表达的编码和大小边界样例。"""

from pathlib import Path

from code_counter.models import MAX_FILE_BYTES


ROOT = Path(__file__).resolve().parents[1] / "测试文件"
CASES = {
    "boundary/empty.py": b"",
    "boundary/whitespace.py": b" \t\r\n\t\n",
    "boundary/no_final_newline.py": b"answer = 42",
    "boundary/crlf.py": b"# CRLF comment\r\nx = 1\r\n\r\n",
    "boundary/utf8_bom.py": b"\xef\xbb\xbf# UTF-8 BOM\nvalue = 1\n",
    "skip_cases/non_utf8.py": b"message = \xff\n",
    "skip_cases/binary_nul.c": b"int value = 1;\x00\n",
    "skip_cases/oversize.py": b"#" + b"x" * MAX_FILE_BYTES,
    "known_issue/control_bytes.py": bytes([1, 2, 3, 10]),
}


def main() -> None:
    for relative, content in CASES.items():
        target = ROOT / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        print(f"{relative}: {len(content)} bytes")


if __name__ == "__main__":
    main()
