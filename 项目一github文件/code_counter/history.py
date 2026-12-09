"""本机扫描历史。只保存统计报告，不保存上传的源文件。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path


DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "history.sqlite3"


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("""CREATE TABLE IF NOT EXISTS scan_history (
        id TEXT PRIMARY KEY,
        scanned_at TEXT NOT NULL,
        selected_files INTEGER NOT NULL,
        summary_json TEXT NOT NULL,
        report_json BLOB NOT NULL,
        report_csv BLOB NOT NULL
    )""")
    return connection


def save_history(path: Path, record_id: str, selected_files: int, report: dict,
                 json_bytes: bytes, csv_bytes: bytes) -> None:
    with closing(_connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO scan_history VALUES (?, ?, ?, ?, ?, ?)",
            (record_id, report["scanned_at"], selected_files,
             json.dumps(report["summary"], ensure_ascii=False), json_bytes, csv_bytes),
        )


def list_history(path: Path, limit: int, offset: int) -> dict:
    with closing(_connect(path)) as connection, connection:
        total = connection.execute("SELECT count(*) FROM scan_history").fetchone()[0]
        rows = connection.execute(
            "SELECT id, scanned_at, selected_files, summary_json FROM scan_history "
            "ORDER BY rowid DESC LIMIT ? OFFSET ?", (limit, offset),
        ).fetchall()
    return {"total": total, "items": [
        {"id": row["id"], "scanned_at": row["scanned_at"],
         "selected_files": row["selected_files"], "summary": json.loads(row["summary_json"])}
        for row in rows
    ]}


def get_history(path: Path, record_id: str) -> tuple[dict, bytes, bytes] | None:
    with closing(_connect(path)) as connection, connection:
        row = connection.execute(
            "SELECT report_json, report_csv FROM scan_history WHERE id = ?", (record_id,),
        ).fetchone()
    if row is None:
        return None
    return json.loads(row["report_json"]), row["report_json"], row["report_csv"]


def delete_history(path: Path, record_id: str) -> bool:
    with closing(_connect(path)) as connection, connection:
        cursor = connection.execute("DELETE FROM scan_history WHERE id = ?", (record_id,))
    return cursor.rowcount > 0
