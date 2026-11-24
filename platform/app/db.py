"""SQLite persistence for users, workspaces and platform settings."""

from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime, timezone

from . import auth
from .config import settings as cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    slot          INTEGER NOT NULL UNIQUE,
    template_id   TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspaces (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    template_id    TEXT NOT NULL,
    container_name TEXT NOT NULL UNIQUE,
    network        TEXT NOT NULL UNIQUE,
    volume         TEXT NOT NULL UNIQUE,
    base_port      INTEGER NOT NULL UNIQUE,
    opencode_password TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'stopped',
    last_active    TEXT,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    actor     TEXT NOT NULL,
    action    TEXT NOT NULL,
    detail    TEXT NOT NULL DEFAULT ''
);
"""

DEFAULT_SETTINGS = {
    "public_host": cfg.PUBLIC_HOST,
    "idle_minutes": str(cfg.IDLE_MINUTES),
    "max_running_workspaces": str(cfg.MAX_RUNNING_WORKSPACES),
    "llm_base_url": cfg.LLM_BASE_URL,
    "llm_model_id": cfg.LLM_MODEL_ID,
    "llm_model_name": cfg.LLM_MODEL_NAME,
    "llm_api_key": cfg.LLM_API_KEY,
    "llm_context": cfg.LLM_CONTEXT,
    "llm_output": cfg.LLM_OUTPUT,
    "llm_provider_name": cfg.LLM_PROVIDER_NAME,
    "llm_tools": cfg.LLM_TOOLS,
    "llm_reasoning": cfg.LLM_REASONING,
    "llm_vision": cfg.LLM_VISION,
    "llm_local_only": cfg.LLM_LOCAL_ONLY,
}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def bootstrap() -> str | None:
    """Create the initial admin and default settings. Returns a generated password."""
    generated: str | None = None
    with connect() as conn:
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
                (key, value),
            )
        row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        if row["n"] == 0:
            password = cfg.ADMIN_PASSWORD
            if not password:
                password = secrets.token_urlsafe(12)
                generated = password
            conn.execute(
                """INSERT INTO users(username, display_name, password_hash, is_admin, slot, template_id, created_at)
                   VALUES(?, ?, ?, 1, 1, ?, ?)""",
                (
                    cfg.ADMIN_USERNAME,
                    cfg.ADMIN_DISPLAY_NAME,
                    auth.hash_password(password),
                    "react-vite-fastapi",
                    now_iso(),
                ),
            )
            user_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            _insert_workspace(conn, user_id, cfg.ADMIN_USERNAME, "react-vite-fastapi", 1)
            _audit(conn, "system", "bootstrap_admin", cfg.ADMIN_USERNAME)
    return generated


# --------------------------------------------------------------------------- users


def get_user(user_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def get_user_by_name(username: str) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def list_users() -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            """SELECT u.*, w.status AS workspace_status, w.base_port
               FROM users u LEFT JOIN workspaces w ON w.user_id = u.id
               ORDER BY u.slot"""
        ).fetchall()


def next_slot() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COALESCE(MAX(slot), 0) + 1 AS slot FROM users").fetchone()
        return int(row["slot"])


def create_user(
    username: str,
    display_name: str,
    password: str,
    is_admin: bool,
    template_id: str,
) -> int:
    with connect() as conn:
        slot = conn.execute("SELECT COALESCE(MAX(slot), 0) + 1 AS slot FROM users").fetchone()["slot"]
        conn.execute(
            """INSERT INTO users(username, display_name, password_hash, is_admin, slot, template_id, created_at)
               VALUES(?, ?, ?, ?, ?, ?, ?)""",
            (
                username,
                display_name or username,
                auth.hash_password(password),
                int(is_admin),
                slot,
                template_id,
                now_iso(),
            ),
        )
        user_id = int(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
        _insert_workspace(conn, user_id, username, template_id, int(slot))
        _audit(conn, "admin", "create_user", username)
        return user_id


def update_password(user_id: int, password: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (auth.hash_password(password), user_id),
        )
        _audit(conn, "admin", "reset_password", str(user_id))


def delete_user(user_id: int) -> None:
    with connect() as conn:
        row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        if row:
            _audit(conn, "admin", "delete_user", row["username"])


def set_user_template(user_id: int, template_id: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE users SET template_id = ? WHERE id = ?", (template_id, user_id))
        conn.execute("UPDATE workspaces SET template_id = ? WHERE user_id = ?", (template_id, user_id))
        _audit(conn, "admin", "set_template", f"{user_id}:{template_id}")


# ----------------------------------------------------------------------- workspaces


def _insert_workspace(conn: sqlite3.Connection, user_id: int, username: str, template_id: str, slot: int) -> None:
    base_port = cfg.WORKSPACE_PORT_BASE + (slot - 1) * cfg.WORKSPACE_SLOT_STRIDE
    conn.execute(
        """INSERT INTO workspaces
             (user_id, template_id, container_name, network, volume, base_port, opencode_password, status, created_at)
           VALUES(?, ?, ?, ?, ?, ?, ?, 'stopped', ?)""",
        (
            user_id,
            template_id,
            f"devhub-ws-{username}",
            f"devhub-net-{username}",
            f"devhub-home-{username}",
            base_port,
            secrets.token_urlsafe(24),
            now_iso(),
        ),
    )


def get_workspace(user_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM workspaces WHERE user_id = ?", (user_id,)).fetchone()


def get_workspace_by_name(container_name: str) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM workspaces WHERE container_name = ?", (container_name,)
        ).fetchone()


def list_workspaces() -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            """SELECT w.*, u.username, u.display_name
               FROM workspaces w JOIN users u ON u.id = w.user_id
               ORDER BY w.base_port"""
        ).fetchall()


def set_workspace_status(user_id: int, status: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE workspaces SET status = ? WHERE user_id = ?", (status, user_id))


def touch_workspace(user_id: int) -> None:
    with connect() as conn:
        conn.execute("UPDATE workspaces SET last_active = ? WHERE user_id = ?", (now_iso(), user_id))


# ------------------------------------------------------------------------- settings


def get_settings() -> dict[str, str]:
    with connect() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    data = dict(DEFAULT_SETTINGS)
    data.update({row["key"]: row["value"] for row in rows})
    return data


def save_settings(values: dict[str, str]) -> None:
    with connect() as conn:
        for key, value in values.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
        _audit(conn, "admin", "save_settings", ",".join(sorted(values)))


def _audit(conn: sqlite3.Connection, actor: str, action: str, detail: str) -> None:
    conn.execute(
        "INSERT INTO audit(created_at, actor, action, detail) VALUES(?, ?, ?, ?)",
        (now_iso(), actor, action, detail),
    )


def audit(actor: str, action: str, detail: str = "") -> None:
    with connect() as conn:
        _audit(conn, actor, action, detail)
