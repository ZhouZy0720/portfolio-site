import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image
from werkzeug.security import generate_password_hash

from portfolio.app import create_app


def png_bytes():
    content = io.BytesIO()
    Image.new("RGB", (16, 16), "#548368").save(content, format="PNG")
    return content.getvalue()


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        folder = Path(self.temp.name)
        self.app = create_app(folder / "test.sqlite3", folder / "media", testing=True)
        self.client = self.app.test_client()
        with self.app.config["DB"].connection() as db:
            for number in range(1, 4):
                cursor = db.execute("INSERT INTO accounts(username,password_hash) VALUES (?,?)",
                                    (f"member{number}", generate_password_hash(f"Secret-pass-{number}")))
                db.execute("INSERT INTO member_profiles(account_id,display_name) VALUES (?,?)",
                           (cursor.lastrowid, f"成员{number}"))
        self.client.get("/login")

    def tearDown(self):
        self.temp.cleanup()

    def csrf(self):
        with self.client.session_transaction() as state:
            return state["csrf"]

    def login(self):
        response = self.client.post("/login", data={"csrf_token": self.csrf(), "username": "member1", "password": "Secret-pass-1"})
        self.assertEqual(response.status_code, 302)

    def post(self, path, data=None, **kwargs):
        return self.client.post(path, data={"csrf_token": self.csrf(), **(data or {})}, **kwargs)

    def create_draft(self, title="四则运算系统"):
        response = self.post("/admin/projects/new", {"title": title, "summary": "本地数学练习", "background": "课堂项目",
                                                    "implemented": "出题与判题", "run_instructions": "本地启动说明",
                                                    "tags": "Python, Flask", "contrib_1": "算法与测试"})
        self.assertEqual(response.status_code, 302)
        project_id = int(response.headers["Location"].split("/")[-2])
        return project_id

    def upload(self, project_id, role, data=None, filename="cover.png", mimetype="image/png"):
        return self.post(f"/admin/projects/{project_id}/upload",
                         {"role": role, "image": (io.BytesIO(data if data is not None else png_bytes()), filename, mimetype)},
                         content_type="multipart/form-data")

    def test_public_boundary_auth_and_csrf(self):
        response = self.client.post("/admin/projects/new", data={"title": "未授权"})
        self.assertEqual(response.status_code, 401)
        self.login()
        self.assertEqual(self.client.post("/admin/projects/new", data={"title": "缺 CSRF"}).status_code, 400)
        project_id = self.create_draft()
        self.assertNotIn("四则运算系统".encode(), self.client.get("/projects").data)
        self.assertEqual(self.client.get(f"/projects/{project_id}").status_code, 404)
        self.assertNotIn("四则运算系统".encode(), self.client.get("/projects?q=四则").data)

    def test_publish_featured_withdraw_delete_and_persistence(self):
        self.login()
        project_id = self.create_draft()
        refused = self.post(f"/admin/projects/{project_id}/publish", follow_redirects=True)
        self.assertIn("封面".encode(), refused.data)
        self.upload(project_id, "cover")
        self.upload(project_id, "screenshot", filename="screen.png")
        published = self.post(f"/admin/projects/{project_id}/publish")
        self.assertEqual(published.status_code, 302)
        self.assertIn("四则运算系统".encode(), self.client.get("/projects").data)
        self.assertIn("四则运算系统".encode(), self.client.get("/projects?q=四则&tag=Python&progress=developing").data)
        self.assertNotIn("四则运算系统".encode(), self.client.get("/projects?tag=Java").data)
        self.post("/admin/featured", {"project_ids": str(project_id)})
        self.assertIn("四则运算系统".encode(), self.client.get("/").data)
        second_app = create_app(self.app.config["DB"].path, self.app.config["MEDIA_ROOT"], testing=True)
        self.assertEqual(second_app.test_client().get(f"/projects/{project_id}").status_code, 200)
        self.post(f"/admin/projects/{project_id}/withdraw")
        self.assertEqual(self.client.get(f"/projects/{project_id}").status_code, 404)
        with self.app.config["DB"].connection() as db:
            self.assertIsNone(db.execute("SELECT featured_order FROM projects WHERE id=?", (project_id,)).fetchone()[0])
        self.post(f"/admin/projects/{project_id}/delete", {"confirm": "yes"})
        with self.app.config["DB"].connection() as db:
            self.assertIsNotNone(db.execute("SELECT deleted_at FROM projects WHERE id=?", (project_id,)).fetchone()[0])

    def test_private_images_and_invalid_upload(self):
        self.login()
        project_id = self.create_draft()
        self.upload(project_id, "cover")
        with self.app.config["DB"].connection() as db:
            filename = db.execute("SELECT filename FROM images WHERE project_id=?", (project_id,)).fetchone()[0]
        response = self.client.get(f"/media/{filename}")
        self.assertEqual(response.status_code, 200)
        response.close()
        self.post("/logout")
        self.assertEqual(self.client.get(f"/media/{filename}").status_code, 404)
        self.login()
        before = len(list(self.app.config["MEDIA_ROOT"].iterdir()))
        self.upload(project_id, "screenshot", data=b"not-an-image", filename="fake.png")
        after = len(list(self.app.config["MEDIA_ROOT"].iterdir()))
        self.assertEqual(before, after)

    def test_published_record_cannot_be_made_incomplete(self):
        self.login()
        project_id = self.create_draft()
        self.upload(project_id, "cover")
        self.upload(project_id, "screenshot", filename="screen.png")
        self.post(f"/admin/projects/{project_id}/publish")
        self.post(f"/admin/projects/{project_id}/edit", {"title": "", "summary": "", "background": "", "implemented": ""})
        with self.app.config["DB"].connection() as db:
            row = db.execute("SELECT title,status FROM projects WHERE id=?", (project_id,)).fetchone()
        self.assertEqual((row["title"], row["status"]), ("四则运算系统", "published"))

    def test_upload_mime_and_size_are_enforced(self):
        self.login()
        project_id = self.create_draft()
        self.upload(project_id, "cover", filename="fake.png", mimetype="text/plain")
        self.upload(project_id, "cover", data=b"x" * (5 * 1024 * 1024 + 1))
        with self.app.config["DB"].connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM images").fetchone()[0], 0)

    def test_invalid_new_project_does_not_leave_empty_draft(self):
        self.login()
        response = self.post("/admin/projects/new", {"title": "坏链接项目", "source_url": "javascript:alert(1)"})
        self.assertEqual(response.status_code, 302)
        with self.app.config["DB"].connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 0)

    def test_public_content_is_escaped_and_team_profile_is_separate(self):
        self.login()
        project_id = self.create_draft("<script>alert(1)</script>")
        self.upload(project_id, "cover")
        self.upload(project_id, "screenshot", filename="screen.png")
        self.post(f"/admin/projects/{project_id}/publish")
        page = self.client.get("/projects").data.decode()
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.post("/admin/team", {"name": "课程小组", "intro": "三个成员的作品", "display_1": "算法同学", "direction_1": "Python"})
        about = self.client.get("/about").data.decode()
        self.assertIn("算法同学", about)
        self.assertNotIn("Secret-pass-1", about)
        self.assertNotIn("member1", about)


if __name__ == "__main__":
    unittest.main()
