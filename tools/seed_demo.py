# -*- coding: utf-8 -*-
r"""写入演示用的两个项目：四则运算练习系统的封面、代码量统计工具 CodeLens 整个项目。

用法（在仓库根目录执行）：

    .\.venv\Scripts\python tools\seed_demo.py

脚本只读取 assets/seed/ 下的图片，写入 data/portfolio.sqlite3 与 data/media/；
重复执行不会重复插入。data/ 目录不进 Git，换一台机器跑一次即可得到同样的演示数据。
"""
from __future__ import annotations

import hashlib
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from portfolio.db import Database  # noqa: E402

DATA = ROOT / "data"
MEDIA = DATA / "media"
SEED = ROOT / "assets" / "seed"

CODE_TITLE = "多语言代码量统计工具 CodeLens"
CODE_SUMMARY = (
    "命令行与网页双入口的代码量统计工具：扫描 Python、Java、JavaScript、C/C++、C#、Cython "
    "源码，按统一口径给出物理行、有效代码行、注释与空行，并支持导出与历史回看。"
)
CODE_BACKGROUND = (
    "课程项目需要量化代码规模，但不同编辑器和统计工具的注释、字符串、空行口径不一致，"
    "同一份代码能算出好几个结果；组内评审和提交材料也缺少可追溯的统计依据。"
)
CODE_GOAL = (
    "用一套词法分析核心保证口径统一：注释、字符串和多行结构都按词法解析，"
    "网页与命令行共用同一份统计结果，报告可导出、可回看。"
)
CODE_IMPLEMENTED = """1. 支持 8 种语言（Python、Java、JavaScript、C、C++、C/C++ 头文件、C#、Cython）的词法统计，正确处理注释、字符串与多行结构；
2. 网页端支持文件、文件夹、ZIP/RAR 压缩包与拖放上传，显示上传进度与实际处理文件数，可中途取消；
3. 结果包含汇总卡片、按语言/目录汇总、逐文件明细，支持搜索与排序；
4. 报告可导出 JSON/CSV，扫描结果写入本机历史库，重启后仍可查看、下载或删除；
5. 命令行入口与网页共用同一统计核心，支持路径、排除规则、语言筛选与排序。"""
CODE_PLANNED = "两次扫描的增量对比、多人协作汇总、与 CI 流水线集成。"
CODE_TECH = (
    "Python 3 + Flask 提供网页端；tree-sitter-language-pack 做多语言词法解析；"
    "SQLite 保存历史记录；原生 JavaScript 与 CSS 实现上传、图表与明细交互。"
)
CODE_RUN = """进入项目目录执行：
py -3 -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
.\\.venv\\Scripts\\python.exe -m code_counter.web
浏览器打开 http://127.0.0.1:5001（只监听本机）。"""
CODE_TAGS = ["Python", "Flask", "tree-sitter", "SQLite", "Web"]
CODE_SOURCE = "https://github.com/17-sunny/code-counter-project1"
CODE_DEMO = "http://127.0.0.1:5001"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def media_digest(media: Path, filename: str) -> str | None:
    path = media / filename
    return sha256(path) if path.is_file() else None


def add_image(conn, project_id: int, role: str, src: Path, media: Path) -> str:
    filename = f"{uuid.uuid4().hex}{src.suffix.lower()}"
    shutil.copyfile(src, media / filename)
    conn.execute(
        "INSERT INTO images(project_id,role,filename,mime,created_at) VALUES(?,?,?,?,?)",
        (project_id, role, filename, "image/png", now()),
    )
    return filename


def ensure_mathquiz_cover(conn, media: Path) -> None:
    src = SEED / "mathquiz-cover.png"
    if not src.is_file():
        print("跳过：找不到 assets/seed/mathquiz-cover.png")
        return
    row = conn.execute(
        "SELECT id FROM projects WHERE title LIKE '%四则运算%' ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        print("跳过封面：数据库里没有「四则运算」项目")
        return
    project_id = row[0]
    covers = conn.execute(
        "SELECT filename FROM images WHERE project_id=? AND role='cover'", (project_id,)
    ).fetchall()
    digest = sha256(src)
    if any(media_digest(media, item[0]) == digest for item in covers):
        print("封面已是最新，跳过")
        return
    conn.execute(
        "UPDATE images SET role='archived' WHERE project_id=? AND role='cover'", (project_id,)
    )
    add_image(conn, project_id, "cover", src, media)
    print("已更新「四则运算」项目封面")


def ensure_code_counter(conn, media: Path) -> None:
    exists = conn.execute("SELECT id FROM projects WHERE title=?", (CODE_TITLE,)).fetchone()
    if exists:
        print("CodeLens 项目已存在，跳过")
        return
    timestamp = now()
    project_id = conn.execute(
        """INSERT INTO projects(title,summary,background,goal,implemented,planned,technology,
               run_instructions,source_url,demo_url,report_url,progress,status,featured_order,
               published_at,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (CODE_TITLE, CODE_SUMMARY, CODE_BACKGROUND, CODE_GOAL, CODE_IMPLEMENTED,
         CODE_PLANNED, CODE_TECH, CODE_RUN, CODE_SOURCE, CODE_DEMO, "",
         "completed", "published", 2, timestamp, timestamp, timestamp),
    ).lastrowid
    conn.executemany(
        "INSERT INTO project_tags(project_id, tag) VALUES(?,?)",
        [(project_id, tag) for tag in CODE_TAGS],
    )
    add_image(conn, project_id, "cover", SEED / "codecounter-cover.png", media)
    for name in ("codecounter-1.png", "codecounter-2.png", "codecounter-3.png"):
        add_image(conn, project_id, "screenshot", SEED / name, media)
    account = conn.execute(
        "SELECT id FROM accounts ORDER BY id LIMIT 1"
    ).fetchone()
    if account:
        conn.execute(
            "INSERT OR IGNORE INTO contributions(project_id,account_id,description) VALUES(?,?,?)",
            (project_id, account[0], "需求分析、词法统计核心、命令行与网页实现、测试与文档"),
        )
    print(f"已写入 CodeLens 项目（编号 {project_id}）")


def main() -> None:
    MEDIA.mkdir(parents=True, exist_ok=True)
    db = Database(DATA / "portfolio.sqlite3")
    with db.connection() as conn:
        ensure_mathquiz_cover(conn, MEDIA)
        ensure_code_counter(conn, MEDIA)
    print("完成。启动网站后可在首页看到两个精选项目。")


if __name__ == "__main__":
    main()
