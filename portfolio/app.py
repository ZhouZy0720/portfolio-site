"""本地作品集网站。运行：python -m portfolio.app。"""
from __future__ import annotations

import getpass
import io
import os
import re
import secrets
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, flash, g, redirect, render_template, request, send_from_directory, session, url_for
from PIL import Image, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash

from .db import Database


MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_FORMATS = {"JPEG": ("jpg", "image/jpeg"), "PNG": ("png", "image/png"), "WEBP": ("webp", "image/webp")}
Image.MAX_IMAGE_PIXELS = 25_000_000


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def valid_url(value: str) -> bool:
    if not value:
        return True
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and not any(c.isspace() for c in value)


def create_app(database: str | Path | None = None, media: str | Path | None = None, testing: bool = False) -> Flask:
    app = Flask(__name__)
    root = Path(__file__).resolve().parents[1]
    data_root = Path(database).parent if database else root / "data"
    data_root.mkdir(parents=True, exist_ok=True)
    key_path = data_root / "secret.key"
    if not key_path.exists():
        key_path.write_bytes(secrets.token_bytes(32))
    app.secret_key = key_path.read_bytes()
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=MAX_IMAGE_BYTES + 1024 * 1024,
                      TESTING=testing)
    db = Database(database or os.environ.get("PORTFOLIO_DB") or data_root / "portfolio.sqlite3")
    media_root = Path(media or os.environ.get("PORTFOLIO_MEDIA") or data_root / "media")
    media_root.mkdir(parents=True, exist_ok=True)
    app.config["DB"] = db
    app.config["MEDIA_ROOT"] = media_root

    def fetch_project(project_id: int, public: bool = False):
        with db.connection() as conn:
            query = "SELECT * FROM projects WHERE id=? AND deleted_at IS NULL"
            if public:
                query += " AND status='published'"
            return conn.execute(query, (project_id,)).fetchone()

    def details(project_id: int):
        with db.connection() as conn:
            tags = [row["tag"] for row in conn.execute("SELECT tag FROM project_tags WHERE project_id=? ORDER BY tag", (project_id,))]
            images = conn.execute("SELECT * FROM images WHERE project_id=? AND role IN ('cover','screenshot') ORDER BY role,id", (project_id,)).fetchall()
            contributions = conn.execute("""SELECT m.display_name,c.description FROM contributions c
                JOIN member_profiles m ON m.account_id=c.account_id WHERE c.project_id=? ORDER BY c.account_id""", (project_id,)).fetchall()
        cover = next((item for item in images if item["role"] == "cover"), None)
        screenshots = [item for item in images if item["role"] == "screenshot"]
        return {"tags": tags, "cover": cover, "screenshots": screenshots, "contributions": contributions}

    def save_image(file, project_id: int | None, role: str) -> int:
        if not file or not file.filename:
            raise ValueError("请选择图片")
        extension = Path(file.filename).suffix.lower().lstrip(".")
        if extension not in {"jpg", "jpeg", "png", "webp"}:
            raise ValueError("只接受 JPG、PNG 或 WebP 图片")
        data = file.stream.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("单张图片不能超过 5 MiB")
        try:
            picture = Image.open(io.BytesIO(data))
            picture.load()
            fmt = picture.format
            if fmt not in IMAGE_FORMATS:
                raise ValueError("图片内容格式不受支持")
            wanted_extension, mime = IMAGE_FORMATS[fmt]
            if extension not in ({"jpg", "jpeg"} if fmt == "JPEG" else {wanted_extension}):
                raise ValueError("文件后缀与图片内容不一致")
            if file.mimetype.lower() != mime:
                raise ValueError("图片 MIME 类型与内容不一致")
            output = io.BytesIO()
            if fmt == "JPEG" and picture.mode not in {"RGB", "L"}:
                picture = picture.convert("RGB")
            picture.save(output, format=fmt)
            sanitized = output.getvalue()
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("图片无法安全解码") from exc
        filename = f"{uuid.uuid4().hex}.{wanted_extension}"
        target = media_root / filename
        try:
            target.write_bytes(sanitized)
            with db.connection() as conn:
                if role == "cover":
                    conn.execute("UPDATE images SET role='archived' WHERE project_id=? AND role='cover'", (project_id,))
                if role == "team":
                    conn.execute("UPDATE images SET role='archived' WHERE role='team'")
                cursor = conn.execute("INSERT INTO images(project_id,role,filename,mime,created_at) VALUES (?,?,?,?,?)",
                                      (project_id, role, filename, mime, utc_now()))
                if role == "team":
                    conn.execute("UPDATE team SET image_id=? WHERE id=1", (cursor.lastrowid,))
                return cursor.lastrowid
        except Exception:
            target.unlink(missing_ok=True)
            raise

    @app.before_request
    def load_auth():
        g.member = None
        if session.get("account_id"):
            with db.connection() as conn:
                g.member = conn.execute("SELECT id,username FROM accounts WHERE id=? AND enabled=1", (session["account_id"],)).fetchone()
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.path.startswith("/admin/") or request.path == "/logout":
                if g.member is None:
                    abort(401)
            token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not token or not secrets.compare_digest(token, session["csrf"]):
                abort(400, "表单已过期，请刷新页面后重试")
        if request.path.startswith("/admin") and g.member is None:
            if request.method == "GET":
                return redirect(url_for("login"))
            abort(401)

    @app.context_processor
    def template_globals():
        return {"member": g.get("member"), "csrf_token": session.get("csrf")}

    @app.errorhandler(401)
    def unauthorized(_):
        return render_template("error.html", title="需要登录", message="请先使用小组成员账号登录。"), 401

    @app.errorhandler(404)
    def not_found(_):
        return render_template("error.html", title="页面不可见", message="项目不存在，或尚未对访客公开。"), 404

    @app.errorhandler(400)
    def bad_request(error):
        return render_template("error.html", title="请求无效", message=str(error.description)), 400

    @app.errorhandler(413)
    def too_large(_):
        return render_template("error.html", title="上传失败", message="图片超过 5 MiB 上限。"), 413

    @app.errorhandler(sqlite3.Error)
    def storage_error(error):
        app.logger.exception("Database failure: %s", error)
        return render_template("error.html", title="保存失败", message="数据库暂时不可用，旧资料未被更改。"), 500

    @app.get("/")
    def home():
        with db.connection() as conn:
            team = conn.execute("SELECT * FROM team WHERE id=1").fetchone()
            members = conn.execute("SELECT * FROM member_profiles ORDER BY account_id").fetchall()
            featured = conn.execute("""SELECT * FROM projects WHERE status='published' AND deleted_at IS NULL
                AND featured_order IS NOT NULL ORDER BY featured_order,id""").fetchall()
            team_image = conn.execute("SELECT filename FROM images WHERE id=?", (team["image_id"],)).fetchone() if team["image_id"] else None
        return render_template("home.html", team=team, team_image=team_image, members=members, projects=featured, details=details)

    @app.get("/projects")
    def public_projects():
        keyword = request.args.get("q", "").strip()[:100]
        tag = request.args.get("tag", "").strip()[:40]
        progress = request.args.get("progress", "").strip()
        if progress not in {"", "developing", "completed"}:
            progress = ""
        query = "SELECT DISTINCT p.* FROM projects p WHERE p.status='published' AND p.deleted_at IS NULL"
        args = []
        if keyword:
            query += " AND (p.title LIKE ? OR p.summary LIKE ?)"
            args.extend([f"%{keyword}%", f"%{keyword}%"])
        if tag:
            query += " AND EXISTS (SELECT 1 FROM project_tags t WHERE t.project_id=p.id AND t.tag=?)"
            args.append(tag)
        if progress:
            query += " AND p.progress=?"
            args.append(progress)
        query += " ORDER BY p.published_at DESC,p.id DESC"
        with db.connection() as conn:
            projects = conn.execute(query, args).fetchall()
            tags = conn.execute("""SELECT DISTINCT t.tag FROM project_tags t JOIN projects p ON p.id=t.project_id
                WHERE p.status='published' AND p.deleted_at IS NULL ORDER BY t.tag""").fetchall()
        return render_template("projects.html", projects=projects, tags=tags, q=keyword, tag=tag, progress=progress, details=details)

    @app.get("/projects/<int:project_id>")
    def public_detail(project_id):
        project = fetch_project(project_id, public=True)
        if not project:
            abort(404)
        return render_template("detail.html", project=project, extra=details(project_id))

    @app.get("/about")
    def about():
        with db.connection() as conn:
            team = conn.execute("SELECT * FROM team WHERE id=1").fetchone()
            members = conn.execute("SELECT * FROM member_profiles ORDER BY account_id").fetchall()
            participation = {member["account_id"]: conn.execute("""SELECT p.id,p.title FROM projects p JOIN contributions c ON c.project_id=p.id
                WHERE c.account_id=? AND p.status='published' AND p.deleted_at IS NULL ORDER BY p.published_at DESC""",
                (member["account_id"],)).fetchall() for member in members}
            team_image = conn.execute("SELECT filename FROM images WHERE id=?", (team["image_id"],)).fetchone() if team["image_id"] else None
        return render_template("about.html", team=team, team_image=team_image, members=members, participation=participation)

    @app.get("/media/<path:filename>")
    def image_file(filename):
        with db.connection() as conn:
            image = conn.execute("SELECT * FROM images WHERE filename=? AND role!='archived'", (filename,)).fetchone()
            if image is None:
                abort(404)
            if image["role"] != "team":
                project = conn.execute("SELECT status,deleted_at FROM projects WHERE id=?", (image["project_id"],)).fetchone()
                if not project or project["deleted_at"] is not None:
                    abort(404)
                if project["status"] != "published" and g.member is None:
                    abort(404)
        if not (media_root / filename).is_file():
            app.logger.error("Missing image file for %s", filename)
            abort(404)
        return send_from_directory(media_root, filename, mimetype=image["mime"], max_age=3600)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            with db.connection() as conn:
                account = conn.execute("SELECT * FROM accounts WHERE username=? AND enabled=1", (username,)).fetchone()
            if account and check_password_hash(account["password_hash"], password):
                session.clear()
                session["account_id"] = account["id"]
                session["csrf"] = secrets.token_urlsafe(32)
                return redirect(url_for("admin_projects"))
            flash("账号或密码不正确", "error")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("home"))

    @app.get("/admin")
    def admin_root():
        return redirect(url_for("admin_projects"))

    @app.get("/admin/projects")
    def admin_projects():
        with db.connection() as conn:
            projects = conn.execute("SELECT * FROM projects WHERE deleted_at IS NULL ORDER BY updated_at DESC,id DESC").fetchall()
        return render_template("admin_projects.html", projects=projects, details=details)

    @app.route("/admin/projects/new", methods=["GET", "POST"])
    def new_project():
        if request.method == "POST":
            return save_project(None)
        with db.connection() as conn:
            members = conn.execute("SELECT * FROM member_profiles ORDER BY account_id").fetchall()
        return render_template("edit_project.html", project=None, members=members, tags="", contributions={}, extra=None)

    def save_project(project_id: int | None):
        project = fetch_project(project_id) if project_id is not None else None
        if project_id is not None and not project:
            abort(404)
        error_page = url_for("edit_project", project_id=project_id) if project_id is not None else url_for("new_project")
        fields = ["title", "summary", "background", "goal", "implemented", "planned", "technology", "run_instructions", "source_url", "demo_url", "report_url"]
        values = {field: request.form.get(field, "").strip() for field in fields}
        if len(values["title"]) > 120 or len(values["summary"]) > 500 or any(len(values[field]) > 10000 for field in fields):
            flash("字段内容过长", "error")
            return redirect(error_page)
        if any(not valid_url(values[field]) for field in ("source_url", "demo_url", "report_url")):
            flash("成果链接只能是完整的 http 或 https 地址", "error")
            return redirect(error_page)
        progress = request.form.get("progress", "developing")
        if progress not in {"developing", "completed"}:
            abort(400)
        tags = list(dict.fromkeys(tag.strip() for tag in request.form.get("tags", "").split(",") if tag.strip()))
        if len(tags) > 20 or any(len(tag) > 40 for tag in tags):
            flash("最多 20 个标签，每个不超过 40 字", "error")
            return redirect(error_page)
        with db.connection() as conn:
            members = conn.execute("SELECT account_id FROM member_profiles").fetchall()
            contributions = [(member["account_id"], request.form.get(f"contrib_{member['account_id']}", "").strip())
                             for member in members]
            contributions = [row for row in contributions if row[1]]
            if project is not None and project["status"] == "published":
                cover = conn.execute("SELECT 1 FROM images WHERE project_id=? AND role='cover'", (project_id,)).fetchone()
                screenshot = conn.execute("SELECT 1 FROM images WHERE project_id=? AND role='screenshot'", (project_id,)).fetchone()
                if not all((values["title"], values["summary"], values["background"], values["implemented"], contributions, cover)) or (not values["demo_url"] and (not screenshot or not values["run_instructions"])):
                    flash("已发布项目必须继续满足发布条件；可先撤回再修改。", "error")
                    return redirect(url_for("edit_project", project_id=project_id))
            if project_id is None:
                cursor = conn.execute("INSERT INTO projects(created_at,updated_at) VALUES (?,?)", (utc_now(), utc_now()))
                project_id = cursor.lastrowid
            conn.execute("UPDATE projects SET " + ",".join(f"{field}=?" for field in fields) + ",progress=?,updated_at=? WHERE id=?",
                         [*values.values(), progress, utc_now(), project_id])
            conn.execute("DELETE FROM project_tags WHERE project_id=?", (project_id,))
            conn.executemany("INSERT INTO project_tags(project_id,tag) VALUES (?,?)", [(project_id, tag) for tag in tags])
            conn.execute("DELETE FROM contributions WHERE project_id=?", (project_id,))
            conn.executemany("INSERT INTO contributions(project_id,account_id,description) VALUES (?,?,?)",
                             [(project_id, account_id, description) for account_id, description in contributions])
        flash("项目资料已保存", "success")
        return redirect(url_for("edit_project", project_id=project_id))

    @app.route("/admin/projects/<int:project_id>/edit", methods=["GET", "POST"])
    def edit_project(project_id):
        project = fetch_project(project_id)
        if not project:
            abort(404)
        if request.method == "POST":
            return save_project(project_id)
        with db.connection() as conn:
            members = conn.execute("SELECT * FROM member_profiles ORDER BY account_id").fetchall()
            contributions = {row["account_id"]: row["description"] for row in conn.execute("SELECT * FROM contributions WHERE project_id=?", (project_id,))}
        extra = details(project_id)
        return render_template("edit_project.html", project=project, members=members, tags=", ".join(extra["tags"]), contributions=contributions, extra=extra)

    @app.post("/admin/projects/<int:project_id>/upload")
    def upload_project(project_id):
        if not fetch_project(project_id):
            abort(404)
        role = request.form.get("role")
        if role not in {"cover", "screenshot"}:
            abort(400)
        with db.connection() as conn:
            count = conn.execute("SELECT COUNT(*) FROM images WHERE project_id=? AND role='screenshot'", (project_id,)).fetchone()[0]
        if role == "screenshot" and count >= 10:
            flash("每个项目最多 10 张截图", "error")
            return redirect(url_for("edit_project", project_id=project_id))
        try:
            save_image(request.files.get("image"), project_id, role)
            flash("图片上传成功", "success")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("edit_project", project_id=project_id))

    @app.post("/admin/projects/<int:project_id>/publish")
    def publish(project_id):
        project = fetch_project(project_id)
        if not project:
            abort(404)
        extra = details(project_id)
        missing = [label for label, present in [("名称", project["title"]), ("简介", project["summary"]),
                   ("封面", extra["cover"]), ("背景", project["background"]), ("已实现功能", project["implemented"]),
                   ("成员分工", extra["contributions"])] if not present]
        if not project["demo_url"] and (not extra["screenshots"] or not project["run_instructions"]):
            missing.append("无在线演示时需提供截图和本地运行说明")
        if missing:
            flash("暂不能发布，请补齐：" + "、".join(missing), "error")
            return redirect(url_for("edit_project", project_id=project_id))
        with db.connection() as conn:
            conn.execute("UPDATE projects SET status='published',published_at=?,updated_at=? WHERE id=?",
                         (utc_now(), utc_now(), project_id))
        flash("项目已发布", "success")
        return redirect(url_for("edit_project", project_id=project_id))

    @app.post("/admin/projects/<int:project_id>/withdraw")
    def withdraw(project_id):
        if not fetch_project(project_id):
            abort(404)
        with db.connection() as conn:
            conn.execute("UPDATE projects SET status='withdrawn',featured_order=NULL,updated_at=? WHERE id=?", (utc_now(), project_id))
        flash("项目已撤回并取消精选", "success")
        return redirect(url_for("admin_projects"))

    @app.post("/admin/projects/<int:project_id>/delete")
    def delete(project_id):
        if not fetch_project(project_id):
            abort(404)
        if request.form.get("confirm") != "yes":
            abort(400, "删除需要二次确认")
        with db.connection() as conn:
            conn.execute("UPDATE projects SET deleted_at=?,featured_order=NULL,updated_at=? WHERE id=?", (utc_now(), utc_now(), project_id))
        flash("项目已逻辑删除", "success")
        return redirect(url_for("admin_projects"))

    @app.post("/admin/featured")
    def update_featured():
        raw_ids = [item.strip() for item in request.form.get("project_ids", "").split(",") if item.strip()]
        if any(not item.isdecimal() for item in raw_ids) or len(raw_ids) != len(set(raw_ids)):
            abort(400, "请输入互不重复的项目编号")
        ids = [int(item) for item in raw_ids]
        with db.connection() as conn:
            available = {row["id"] for row in conn.execute("SELECT id FROM projects WHERE status='published' AND deleted_at IS NULL")}
            if not set(ids) <= available:
                abort(400, "只有已发布项目可以精选")
            conn.execute("UPDATE projects SET featured_order=NULL")
            for position, project_id in enumerate(ids, 1):
                conn.execute("UPDATE projects SET featured_order=? WHERE id=?", (position, project_id))
        flash("精选顺序已更新", "success")
        return redirect(url_for("admin_projects"))

    @app.route("/admin/team", methods=["GET", "POST"])
    def edit_team():
        if request.method == "POST":
            name = request.form.get("name", "").strip()[:100] or "我们的小组"
            intro = request.form.get("intro", "").strip()[:5000]
            with db.connection() as conn:
                members = conn.execute("SELECT account_id FROM member_profiles").fetchall()
                conn.execute("UPDATE team SET name=?,intro=? WHERE id=1", (name, intro))
                for member in members:
                    member_id = member["account_id"]
                    display = request.form.get(f"display_{member_id}", "").strip()[:100]
                    bio = request.form.get(f"bio_{member_id}", "").strip()[:2000]
                    direction = request.form.get(f"direction_{member_id}", "").strip()[:500]
                    conn.execute("UPDATE member_profiles SET display_name=?,bio=?,direction=? WHERE account_id=?",
                                 (display or "小组成员", bio, direction, member_id))
            flash("小组资料已保存", "success")
            return redirect(url_for("edit_team"))
        with db.connection() as conn:
            team = conn.execute("SELECT * FROM team WHERE id=1").fetchone()
            members = conn.execute("SELECT * FROM member_profiles ORDER BY account_id").fetchall()
            image = conn.execute("SELECT filename FROM images WHERE id=?", (team["image_id"],)).fetchone() if team["image_id"] else None
        return render_template("edit_team.html", team=team, members=members, image=image)

    @app.post("/admin/team/upload")
    def upload_team():
        try:
            save_image(request.files.get("image"), None, "team")
            flash("小组图片已上传", "success")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("edit_team"))

    return app


def initialize_accounts(app: Flask):
    db = app.config["DB"]
    with db.connection() as conn:
        if conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]:
            raise SystemExit("已有账号；为避免覆盖，初始化已停止。")
    print("请依次输入每位成员的独立账号、公开姓名和密码。密码不会显示或写入源代码。")
    print("直接回车跳过登录名即可结束输入；也可以不定人数，随时补充。")
    people = []
    passwords = []
    number = 0
    while True:
        number += 1
        username = input(f"成员 {number} 登录名（直接回车结束）：").strip()
        if not username:
            if not people:
                raise SystemExit("未创建任何账号。")
            break
        display = input(f"成员 {number} 公开姓名：").strip()
        password = getpass.getpass(f"成员 {number} 密码（至少 10 位）：")
        if not re.fullmatch(r"[A-Za-z0-9_]{3,30}", username) or not display or len(password) < 10:
            raise SystemExit("登录名须为 3–30 位字母/数字/下划线，姓名不能为空，密码至少 10 位。未创建任何账号。")
        if username in {person[0] for person in people}:
            raise SystemExit(f"登录名 {username} 重复。未创建任何账号。")
        if password in passwords:
            raise SystemExit("每位成员必须使用不同的密码。未创建任何账号。")
        passwords.append(password)
        people.append((username, display, generate_password_hash(password)))
    with db.connection() as conn:
        for username, display, password_hash in people:
            cursor = conn.execute("INSERT INTO accounts(username,password_hash) VALUES (?,?)", (username, password_hash))
            conn.execute("INSERT INTO member_profiles(account_id,display_name) VALUES (?,?)", (cursor.lastrowid, display))
    print(f"已创建 {len(people)} 个独立账号：{', '.join(person[0] for person in people)}")


if __name__ == "__main__":
    application = create_app()
    if len(sys.argv) > 1 and sys.argv[1] == "init-users":
        initialize_accounts(application)
    else:
        application.run(host="127.0.0.1", port=5002, debug=False)
