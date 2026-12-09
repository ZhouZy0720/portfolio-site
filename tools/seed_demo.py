r"""写入演示用的两个项目：四则运算练习系统、代码量统计工具 CodeLens。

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

MATH_TITLE = "四则运算试题生成与练习评测系统"
MATH_SUMMARY = (
    "面向小学生的四则运算出题与练习工具：按年级自动配置难度，在线作答后自动判题，"
    "自动整理错题本，并支持导出试卷。"
)
MATH_BACKGROUND = (
    "小学低年级需要大量口算练习，老师和家长手工出题、批改费时，题目容易重复，"
    "错题也难以长期跟踪。本项目把出题、作答、批改、错题整理串成一条自动化流程。"
)
MATH_GOAL = (
    "让没有编程经验的家长也能一键生成合适难度的练习题，学生做完立即看到对错与用时，"
    "错题自动沉淀，便于针对性复习。"
)
MATH_IMPLEMENTED = """1. 1–6 年级难度预设，按年级自动套用数字范围、运算符、混合步数与括号；
2. 可切换「允许分数结果」「限制答案非负」，分数答案支持 3/4、1又1/2 等写法；
3. 套内题目天然不重复，可选「避开以前出过的题」与最近 5 万道跨练习去重；
4. 试卷导出支持 txt / html / doc，可只导空白卷或带答案与解题过程；
5. 错题本汇总所有做错的题，按时间倒序查看；
6. 单个练习最多 10000 题，出满一万题并保证零重复约 1 秒；
7. 练习评测按题顺序作答，首答唯一生效，统计用时与正确率。"""
MATH_PLANNED = "班级与多用户管理、错题智能推荐、移动端适配。"
MATH_TECH = (
    "Python 3 + Flask 提供本地 Web 服务，SQLite 保存练习与错题；"
    "出题与求值复用调度场算法与逆波兰表达式求值，前后端共用同一套接口契约。"
)
MATH_RUN = """在项目目录执行：
py -m venv .venv
.venv\\Scripts\\python -m pip install -r requirements.txt
.venv\\Scripts\\python -m mathquiz.web
然后浏览器打开 http://127.0.0.1:5001 。服务只监听本机，历史保存在 data/mathquiz.sqlite3。"""
MATH_TAGS = ["Flask", "Python", "SQLite", "Web", "教育"]
MATH_SOURCE = "https://github.com/17-sunny/software-engineering"
MATH_DEMO = "http://127.0.0.1:5003"
MATH_SHOTS = [f"mathquiz-{i}.png" for i in range(1, 9)]
MATH_CONTRIBUTIONS = [
    "算法与后端逻辑",
    "页面交互与前端样式",
    "测试用例与统计文档",
]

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


def insert_project(conn, title, summary, background, goal, implemented, planned, technology,
                   run_instructions, source_url, demo_url, tags, featured_order) -> int:
    timestamp = now()
    project_id = conn.execute(
        """INSERT INTO projects(title,summary,background,goal,implemented,planned,technology,
               run_instructions,source_url,demo_url,report_url,progress,status,featured_order,
               published_at,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (title, summary, background, goal, implemented, planned, technology,
         run_instructions, source_url, demo_url, "", "completed", "published",
         featured_order, timestamp, timestamp, timestamp),
    ).lastrowid
    conn.executemany(
        "INSERT INTO project_tags(project_id, tag) VALUES(?,?)",
        [(project_id, tag) for tag in tags],
    )
    return project_id


def ensure_mathquiz(conn, media: Path) -> None:
    row = conn.execute("SELECT id FROM projects WHERE title=?", (MATH_TITLE,)).fetchone()
    if row is None:
        project_id = insert_project(
            conn, MATH_TITLE, MATH_SUMMARY, MATH_BACKGROUND, MATH_GOAL,
            MATH_IMPLEMENTED, MATH_PLANNED, MATH_TECH, MATH_RUN,
            MATH_SOURCE, MATH_DEMO, MATH_TAGS, 1,
        )
        add_image(conn, project_id, "cover", SEED / "mathquiz-cover.png", media)
        for name in MATH_SHOTS:
            add_image(conn, project_id, "screenshot", SEED / name, media)
        accounts = conn.execute("SELECT id FROM accounts ORDER BY id LIMIT 3").fetchall()
        for account, description in zip(accounts, MATH_CONTRIBUTIONS):
            conn.execute(
                "INSERT OR IGNORE INTO contributions(project_id,account_id,description) VALUES(?,?,?)",
                (project_id, account[0], description),
            )
        print(f"已写入四则运算项目（编号 {project_id}）")
        return

    project_id = row[0]
    covers = conn.execute(
        "SELECT filename FROM images WHERE project_id=? AND role='cover'", (project_id,)
    ).fetchall()
    digest = sha256(SEED / "mathquiz-cover.png")
    if any(media_digest(media, item[0]) == digest for item in covers):
        print("四则运算项目已存在，封面也是最新，跳过")
        return
    conn.execute(
        "UPDATE images SET role='archived' WHERE project_id=? AND role='cover'", (project_id,)
    )
    add_image(conn, project_id, "cover", SEED / "mathquiz-cover.png", media)
    print("已更新四则运算项目封面")


def ensure_code_counter(conn, media: Path) -> None:
    exists = conn.execute("SELECT id FROM projects WHERE title=?", (CODE_TITLE,)).fetchone()
    if exists:
        print("CodeLens 项目已存在，跳过")
        return
    project_id = insert_project(
        conn, CODE_TITLE, CODE_SUMMARY, CODE_BACKGROUND, CODE_GOAL,
        CODE_IMPLEMENTED, CODE_PLANNED, CODE_TECH, CODE_RUN,
        CODE_SOURCE, CODE_DEMO, CODE_TAGS, 2,
    )
    add_image(conn, project_id, "cover", SEED / "codecounter-cover.png", media)
    for name in ("codecounter-1.png", "codecounter-2.png", "codecounter-3.png"):
        add_image(conn, project_id, "screenshot", SEED / name, media)
    account = conn.execute("SELECT id FROM accounts ORDER BY id LIMIT 1").fetchone()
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
        ensure_mathquiz(conn, MEDIA)
        ensure_code_counter(conn, MEDIA)
    print("完成。启动网站后可在首页看到两个精选项目。")


if __name__ == "__main__":
    main()
