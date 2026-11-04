"""数据库结构和查询连接。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS member_profiles (
  account_id INTEGER PRIMARY KEY REFERENCES accounts(id), display_name TEXT NOT NULL,
  bio TEXT NOT NULL DEFAULT '', direction TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS team (
  id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL DEFAULT '我们的小组',
  intro TEXT NOT NULL DEFAULT '', image_id INTEGER
);
CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
  background TEXT NOT NULL DEFAULT '', goal TEXT NOT NULL DEFAULT '',
  implemented TEXT NOT NULL DEFAULT '', planned TEXT NOT NULL DEFAULT '',
  technology TEXT NOT NULL DEFAULT '', run_instructions TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '', demo_url TEXT NOT NULL DEFAULT '', report_url TEXT NOT NULL DEFAULT '',
  progress TEXT NOT NULL DEFAULT 'developing' CHECK(progress IN ('developing','completed')),
  status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','published','withdrawn')),
  featured_order INTEGER, published_at TEXT, deleted_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_tags (
  project_id INTEGER NOT NULL REFERENCES projects(id), tag TEXT NOT NULL,
  PRIMARY KEY(project_id, tag)
);
CREATE TABLE IF NOT EXISTS contributions (
  project_id INTEGER NOT NULL REFERENCES projects(id), account_id INTEGER NOT NULL REFERENCES accounts(id),
  description TEXT NOT NULL, PRIMARY KEY(project_id, account_id)
);
CREATE TABLE IF NOT EXISTS images (
  id INTEGER PRIMARY KEY, project_id INTEGER REFERENCES projects(id),
  role TEXT NOT NULL CHECK(role IN ('cover','screenshot','team','archived')),
  filename TEXT NOT NULL UNIQUE, mime TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_public ON projects(status,deleted_at,published_at);
CREATE INDEX IF NOT EXISTS idx_images_project ON images(project_id,role);
INSERT OR IGNORE INTO team(id) VALUES(1);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        try:
            with db:
                yield db
        finally:
            db.close()
