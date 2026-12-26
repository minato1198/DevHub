"""Schema init, migrations, port allocation and settings defaults (plan 16)."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import db


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _legacy_db(cfg, monkeypatch, name: str = "legacy.db"):
    """Point the app at a fresh DB path and return a connection to seed it."""
    path = Path(cfg.DB_PATH).parent / name
    monkeypatch.setattr(cfg, "DB_PATH", path)
    return sqlite3.connect(path)


def test_init_is_idempotent_and_sets_schema_version(cfg):
    db.init()
    db.init()
    with db.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    for name in (
        "users",
        "projects",
        "settings",
        "audit",
        "project_env",
        "templates",
        "git_credentials",
        "backup_runs",
        "notify_deliveries",
    ):
        assert name in tables


def test_v1_database_migrates_workspaces_to_projects(cfg, monkeypatch):
    conn = _legacy_db(cfg, monkeypatch)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            slot INTEGER NOT NULL UNIQUE,
            template_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE workspaces (
            user_id INTEGER NOT NULL UNIQUE,
            template_id TEXT NOT NULL,
            container_name TEXT NOT NULL,
            network TEXT NOT NULL,
            volume TEXT NOT NULL,
            base_port INTEGER NOT NULL,
            opencode_password TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'stopped',
            last_active TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO users(id, username, display_name, password_hash, is_admin, slot, template_id, created_at)
        VALUES (7, 'legacy', 'Legacy', 'scrypt$00$00', 0, 3, 'nextjs', '2025-01-01T00:00:00+00:00');
        INSERT INTO workspaces(user_id, template_id, container_name, network, volume, base_port, opencode_password, status, created_at)
        VALUES (7, 'nextjs', 'devhub-ws-legacy', 'devhub-net-legacy', 'devhub-home-legacy', 30020, 'pw', 'running', '2025-01-01T00:00:00+00:00');
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()

    db.init()

    with db.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert db._table_exists(conn, "workspaces_v1")
        project = conn.execute(
            "SELECT * FROM projects WHERE user_id = 7 AND slug = 'default'"
        ).fetchone()
        assert project is not None
        assert project["container_name"] == "devhub-ws-legacy"
        assert project["port_start"] == 30021
        assert project["status"] == "running"
        # session_version and user limit columns were added too
        assert "session_version" in _columns(conn, "users")
        assert {"mem_limit", "cpus", "pids"} <= _columns(conn, "users")
        assert {"idle_minutes", "auto_start"} <= _columns(conn, "projects")


def test_v2_database_rebuilds_projects_with_shared_container(cfg, monkeypatch):
    conn = _legacy_db(cfg, monkeypatch)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            slot INTEGER NOT NULL UNIQUE,
            template_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            template_id TEXT NOT NULL,
            container_name TEXT NOT NULL UNIQUE,
            network TEXT NOT NULL UNIQUE,
            volume TEXT NOT NULL UNIQUE,
            base_port INTEGER NOT NULL,
            port_start INTEGER NOT NULL,
            port_count INTEGER NOT NULL,
            opencode_password TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'stopped',
            last_active TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(user_id, slug)
        );
        INSERT INTO users(id, username, display_name, password_hash, is_admin, slot, template_id, created_at)
        VALUES (1, 'alice', 'Alice', 'scrypt$00$00', 0, 1, 'nextjs', '2025-01-01T00:00:00+00:00');
        INSERT INTO projects(id, user_id, slug, name, template_id, container_name, network, volume,
                             base_port, port_start, port_count, opencode_password, status, created_at)
        VALUES
          (1, 1, 'default', 'Default', 'nextjs', 'devhub-ws-alice', 'devhub-net-alice', 'devhub-home-alice',
           30000, 30001, 2, 'pw1', 'running', '2025-01-01T00:00:00+00:00'),
          (2, 1, 'api', 'API', 'nextjs', 'unused-name', 'unused-net', 'unused-vol',
           30000, 30003, 2, 'pw2', 'stopped', '2025-01-01T00:00:00+00:00');
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()

    db.init()

    with db.connect() as conn:
        rows = {
            row["id"]: row
            for row in conn.execute("SELECT * FROM projects ORDER BY id").fetchall()
        }
    assert rows[1]["container_name"] == "devhub-ws-alice"
    assert rows[2]["container_name"] is None
    assert rows[2]["network"] is None
    assert rows[2]["volume"] is None
    assert rows[1]["archived_at"] is None


def test_v4_database_adds_new_columns_and_preserves_rows(cfg, monkeypatch):
    conn = _legacy_db(cfg, monkeypatch)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            slot INTEGER NOT NULL UNIQUE,
            template_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            template_id TEXT NOT NULL,
            container_name TEXT UNIQUE,
            network TEXT UNIQUE,
            volume TEXT UNIQUE,
            base_port INTEGER NOT NULL,
            port_start INTEGER NOT NULL,
            port_count INTEGER NOT NULL,
            opencode_password TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'stopped',
            last_active TEXT,
            archived_at TEXT,
            created_at TEXT NOT NULL,
            git_branch TEXT,
            git_hash TEXT,
            git_committed_at TEXT,
            git_dirty INTEGER,
            bundle_path TEXT,
            UNIQUE(user_id, slug)
        );
        INSERT INTO users(id, username, display_name, password_hash, is_admin, slot, template_id, created_at)
        VALUES (3, 'bob', 'Bob', 'scrypt$00$00', 0, 2, 'nextjs', '2025-01-01T00:00:00+00:00');
        INSERT INTO projects(user_id, slug, name, template_id, base_port, port_start, port_count,
                             opencode_password, created_at)
        VALUES (3, 'default', 'Bob', 'nextjs', 30010, 30011, 2, 'pw', '2025-01-01T00:00:00+00:00');
        PRAGMA user_version = 4;
        """
    )
    conn.commit()
    conn.close()

    db.init()

    with db.connect() as conn:
        user_cols = _columns(conn, "users")
        project_cols = _columns(conn, "projects")
        user = conn.execute("SELECT * FROM users WHERE id = 3").fetchone()
        assert "session_version" in user_cols
        assert {"mem_limit", "cpus", "pids"} <= user_cols
        assert {"idle_minutes", "auto_start"} <= project_cols
        assert user["session_version"] == 0
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


def test_fk_cascade_deletes_user_children(cfg):
    uid = db.create_user("carol", "Carol", "password-1234", False, "nextjs", port_count=2)
    project = db.get_default_project(uid)
    db.set_project_env(int(project["id"]), "FOO", "bar")
    db.upsert_git_credential(uid, "github.com", "pat", "x-access-token", "", "enc", "")
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM projects WHERE user_id = ?", (uid,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM project_env WHERE project_id = ?", (project["id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM git_credentials WHERE user_id = ?", (uid,)).fetchone()[0] == 1
    db.delete_user(uid)
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM projects WHERE user_id = ?", (uid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM git_credentials WHERE user_id = ?", (uid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM project_env").fetchone()[0] == 0


def test_create_user_serializes_slots_and_separates_username_conflict(cfg):
    names = [f"parallel-{index}" for index in range(6)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = list(
            pool.map(
                lambda name: db.create_user(
                    name, name, "password-1234", False, "nextjs", port_count=2
                ),
                names,
            )
        )
    slots = sorted(int(db.get_user(uid)["slot"]) for uid in ids)
    assert slots == list(range(2, 8))
    base_ports = {int(db.get_default_project(uid)["base_port"]) for uid in ids}
    assert len(base_ports) == len(ids)

    with pytest.raises(db.UsernameTakenError):
        db.create_user("parallel-0", "Dup", "password-1234", False, "nextjs", port_count=2)
    assert db.get_user_by_name("parallel-0")["id"] == ids[0]


def test_port_allocation_archive_and_restore(cfg):
    uid = db.create_user("dave", "Dave", "password-1234", False, "nextjs", port_count=2)
    default = db.get_default_project(uid)
    block = default["base_port"]
    assert default["port_start"] == block + 1
    first_id = db.create_project(uid, "first", "First", "nextjs", port_count=1)
    second_id = db.create_project(uid, "second", "Second", "nextjs", port_count=1)
    third_id = db.create_project(uid, "third", "Third", "nextjs", port_count=1)
    first = db.get_project(first_id)
    second = db.get_project(second_id)
    third = db.get_project(third_id)
    assert (first["port_start"], second["port_start"], third["port_start"]) == (
        block + 3,
        block + 4,
        block + 5,
    )

    db.archive_project(first_id)
    assert db.get_project(first_id)["archived_at"] is not None
    # archived projects are not listed by default
    assert first_id not in {p["id"] for p in db.list_projects(uid)}
    assert first_id in {p["id"] for p in db.list_projects(uid, include_archived=True)}

    # A new project reuses the freed port.
    fourth_id = db.create_project(uid, "fourth", "Fourth", "nextjs", port_count=1)
    assert db.get_project(fourth_id)["port_start"] == block + 3

    # Restoring the archived project moves it to the next free port.
    new_port = db.restore_project(first_id)
    assert new_port == block + 6
    restored = db.get_project(first_id)
    assert restored["archived_at"] is None
    assert restored["port_start"] == block + 6

    # Default project cannot be archived.
    with pytest.raises(ValueError):
        db.archive_project(int(default["id"]))


def test_port_allocation_exhaustion(cfg):
    uid = db.create_user("erin", "Erin", "password-1234", False, "nextjs", port_count=2)
    stride = cfg.WORKSPACE_SLOT_STRIDE
    # default already holds 2 preview ports; fill the rest one at a time.
    for index in range(stride - 3):
        db.create_project(uid, f"p-{index}", f"P {index}", "nextjs", port_count=1)
    with pytest.raises(db.PortRangeError):
        db.create_project(uid, "overflow", "Overflow", "nextjs", port_count=1)


def test_invalid_slug_and_duplicate_slug(cfg):
    uid = db.create_user("frank", "Frank", "password-1234", False, "nextjs", port_count=2)
    for bad in ("", "UPPER", "-abc", "abc-", "has space", "a" * 33):
        assert not db.valid_slug(bad)
    assert db.valid_slug("default")
    with pytest.raises(ValueError):
        db.create_project(uid, "Bad_Slug", "Bad", "nextjs")
    db.create_project(uid, "api", "API", "nextjs")
    assert db.slug_in_use(uid, "api")
    other = db.create_user("grace", "Grace", "password-1234", False, "nextjs", port_count=2)
    assert not db.slug_in_use(other, "api")
    with pytest.raises(sqlite3.IntegrityError):
        db.create_project(uid, "api", "API again", "nextjs")


def test_default_settings_values(cfg):
    db.init()
    db.bootstrap()
    settings = db.get_settings()
    expected = {
        "notify_webhook_url": "",
        "notify_webhook_secret": "",
        "backup_enabled": "true",
        "backup_interval_hours": "24",
        "backup_keep": "7",
        "disk_warn_percent": "80",
        "disk_critical_free_mb": "1024",
        "backup_stale_hours": "36",
    }
    for key, value in expected.items():
        assert settings[key] == value
    assert set(db.DEFAULT_SETTINGS) >= set(expected)


def test_init_marks_interrupted_backup_runs_failed(cfg):
    db.init()
    db.start_backup_run("20250101T000000Z", "scheduled")
    assert db.latest_backup_run()["status"] == "running"
    db.init()
    latest = db.latest_backup_run()
    assert latest["status"] == "failed"
    assert latest["error"] == "interrupted"


def test_env_key_validation_and_storage(cfg):
    uid = db.create_user("heidi", "Heidi", "password-1234", False, "nextjs", port_count=2)
    project = db.get_default_project(uid)
    pid = int(project["id"])
    db.set_project_env(pid, "API_URL", "https://example.test")
    assert db.project_env_map(uid) == {"API_URL": "https://example.test"}
    for bad in ("LLM_API_KEY", "DEVHUB_FOO", "PATH", "lower", "1ABC", "HOME"):
        with pytest.raises(ValueError):
            db.set_project_env(pid, bad, "x")
    with pytest.raises(ValueError):
        db.set_project_env(pid, "MULTILINE", "a\nb")
    db.delete_project_env(pid, "API_URL")
    assert db.list_project_env(pid) == []
