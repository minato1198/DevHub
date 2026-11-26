"""SQLite persistence for users, projects and platform settings."""

from __future__ import annotations

import re
import secrets
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import auth
from .config import settings as cfg

# v1: one workspaces row per user (UNIQUE user_id).
# v2: projects table, several rows per user, preview port block per project.
# v3: shared-container model — only the default project row carries the
#     container/network/volume names; extra projects ride on it (NULL columns).
#     Also the git status cache and bundle_path columns (spec 03).
SCHEMA_VERSION = 3

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")


class PortRangeError(RuntimeError):
    """The user's port block has no room left for another project."""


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
CREATE TABLE IF NOT EXISTS projects (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slug              TEXT    NOT NULL,
    name              TEXT    NOT NULL,
    template_id       TEXT    NOT NULL,
    container_name    TEXT    UNIQUE,          -- NULL: rides on the user's default container
    network           TEXT    UNIQUE,
    volume            TEXT    UNIQUE,
    base_port         INTEGER NOT NULL,          -- start of the user's block (OpenCode)
    port_start        INTEGER NOT NULL,          -- first preview port of this project
    port_count        INTEGER NOT NULL,          -- how many preview ports it owns
    opencode_password TEXT    NOT NULL,
    status            TEXT    NOT NULL DEFAULT 'stopped',
    last_active       TEXT,
    archived_at       TEXT,
    created_at        TEXT    NOT NULL,
    git_branch        TEXT,
    git_hash          TEXT,
    git_committed_at  TEXT,
    git_dirty         INTEGER,
    bundle_path       TEXT,
    UNIQUE(user_id, slug)
);
CREATE UNIQUE INDEX IF NOT EXISTS projects_active_port
    ON projects(port_start) WHERE archived_at IS NULL;
CREATE TABLE IF NOT EXISTS preview_probes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    port        INTEGER NOT NULL,
    checked_at  TEXT    NOT NULL,
    ok          INTEGER NOT NULL,
    status_code INTEGER,
    title       TEXT
);
CREATE INDEX IF NOT EXISTS preview_probes_lookup
    ON preview_probes(project_id, port, checked_at);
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
CREATE TABLE IF NOT EXISTS notify_sent (
    key      TEXT PRIMARY KEY,          -- audit:<id> or probe:<project>:<port>:<stamp>
    sent_at  TEXT NOT NULL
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
    "notify_webhook_url": "",
    "notify_events": "idle_stop,start_blocked,probe_down",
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
        _migrate(conn)
        _migrate_shared_container(conn)
        _migrate_git_columns(conn)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _migrate(conn: sqlite3.Connection) -> None:
    """Move a v1 database (one workspaces row per user) to projects.

    The old table is renamed instead of dropped so a failed rollout can be
    rolled back by hand. The migration is idempotent: it runs only while a
    `workspaces` table exists.
    """
    if _table_exists(conn, "workspaces"):
        rows = conn.execute(
            """SELECT w.*, u.username FROM workspaces w
               JOIN users u ON u.id = w.user_id"""
        ).fetchall()
        for row in rows:
            conn.execute(
                """INSERT INTO projects
                     (user_id, slug, name, template_id, container_name, network,
                      volume, base_port, port_start, port_count,
                      opencode_password, status, last_active, created_at)
                   VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, 2, ?, ?, ?, ?)
                   ON CONFLICT(user_id, slug) DO NOTHING""",
                (
                    row["user_id"],
                    row["username"],
                    row["template_id"],
                    row["container_name"],
                    row["network"],
                    row["volume"],
                    row["base_port"],
                    row["base_port"] + 1,
                    row["opencode_password"],
                    row["status"],
                    row["last_active"],
                    row["created_at"],
                ),
            )
        conn.execute("ALTER TABLE workspaces RENAME TO workspaces_v1")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _migrate_shared_container(conn: sqlite3.Connection) -> None:
    """v2 -> v3: only the default project owns the container stack.

    The v2 table declared container_name/network/volume NOT NULL, so extra
    projects had to invent names they never used. SQLite cannot relax NOT
    NULL in place: rebuild the table, keep the default rows' names and NULL
    out the rest. Idempotent — it runs only while the columns are NOT NULL.
    """
    columns = conn.execute("PRAGMA table_info(projects)").fetchall()
    if not columns or not any(c[1] == "container_name" and c[3] for c in columns):
        return
    # Early v2 drafts had no archived_at column; treat them as unarchived.
    archived_col = "archived_at" if any(c[1] == "archived_at" for c in columns) else "NULL"
    conn.execute("BEGIN")
    conn.execute(
        """CREATE TABLE projects_v3 (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slug              TEXT    NOT NULL,
    name              TEXT    NOT NULL,
    template_id       TEXT    NOT NULL,
    container_name    TEXT    UNIQUE,
    network           TEXT    UNIQUE,
    volume            TEXT    UNIQUE,
    base_port         INTEGER NOT NULL,
    port_start        INTEGER NOT NULL,
    port_count        INTEGER NOT NULL,
    opencode_password TEXT    NOT NULL,
    status            TEXT    NOT NULL DEFAULT 'stopped',
    last_active       TEXT,
    archived_at       TEXT,
    created_at        TEXT    NOT NULL,
    UNIQUE(user_id, slug)
)"""
    )
    conn.execute(
        f"""INSERT INTO projects_v3
             (id, user_id, slug, name, template_id, container_name, network, volume,
              base_port, port_start, port_count, opencode_password, status,
              last_active, archived_at, created_at)
           SELECT id, user_id, slug, name, template_id,
                  CASE WHEN slug = 'default' THEN container_name END,
                  CASE WHEN slug = 'default' THEN network END,
                  CASE WHEN slug = 'default' THEN volume END,
                  base_port, port_start, port_count, opencode_password, status,
                  last_active, {archived_col} AS archived_at, created_at
           FROM projects"""
    )
    conn.execute("DROP TABLE projects")
    conn.execute("ALTER TABLE projects_v3 RENAME TO projects")
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS projects_active_port
           ON projects(port_start) WHERE archived_at IS NULL"""
    )
    conn.execute("COMMIT")


def _migrate_git_columns(conn: sqlite3.Connection) -> None:
    """v3 (spec 03): git status cache + bundle_path on projects.

    Idempotent: adds only the columns that are still missing.
    """
    existing = {c[1] for c in conn.execute("PRAGMA table_info(projects)").fetchall()}
    for column, kind in (
        ("git_branch", "TEXT"),
        ("git_hash", "TEXT"),
        ("git_committed_at", "TEXT"),
        ("git_dirty", "INTEGER"),
        ("bundle_path", "TEXT"),
    ):
        if column not in existing:
            conn.execute(f"ALTER TABLE projects ADD COLUMN {column} {kind}")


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
            _insert_project(
                conn,
                int(user_id),
                cfg.ADMIN_USERNAME,
                "react-vite-fastapi",
                1,
                name=cfg.ADMIN_DISPLAY_NAME,
                port_count=2,
            )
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
            """SELECT u.*, p.status AS workspace_status, p.base_port, p.slug AS project_slug
               FROM users u
               LEFT JOIN projects p ON p.id = (
                   SELECT id FROM projects
                   WHERE user_id = u.id AND slug = 'default'
               )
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
    port_count: int = 2,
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
        _insert_project(
            conn,
            user_id,
            username,
            template_id,
            int(slot),
            name=display_name or username,
            port_count=port_count,
        )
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
    """Change the stack of the user's default project only.

    Additional projects keep their own template; changing stacks is done by
    creating a project (spec 13.4), so only the single-project legacy UI path
    is served here.
    """
    with connect() as conn:
        conn.execute("UPDATE users SET template_id = ? WHERE id = ?", (template_id, user_id))
        conn.execute(
            "UPDATE projects SET template_id = ? WHERE user_id = ? AND slug = 'default'",
            (template_id, user_id),
        )
        _audit(conn, "admin", "set_template", f"{user_id}:{template_id}")


# ------------------------------------------------------------------------ projects


def _block_start(slot: int) -> int:
    return cfg.WORKSPACE_PORT_BASE + (slot - 1) * cfg.WORKSPACE_SLOT_STRIDE


def _active_ranges(conn: sqlite3.Connection, user_id: int) -> list[tuple[int, int]]:
    return [
        (int(item["port_start"]), int(item["port_start"]) + int(item["port_count"]) - 1)
        for item in conn.execute(
            """SELECT port_start, port_count FROM projects
               WHERE user_id = ? AND archived_at IS NULL""",
            (user_id,),
        )
    ]


def _range_is_free(used: list[tuple[int, int]], start: int, size: int) -> bool:
    end = start + size - 1
    return all(end < low or start > high for low, high in used)


def allocate_port_start(conn: sqlite3.Connection, user_id: int, size: int) -> int:
    """Find the first free run of `size` preview ports in the user's block."""
    row = conn.execute("SELECT slot FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise PortRangeError(f"unknown user: {user_id}")
    stride = cfg.WORKSPACE_SLOT_STRIDE
    if size < 1 or size > stride - 1:
        raise PortRangeError(f"project needs {size} preview ports; the block holds {stride - 1}")
    block = _block_start(int(row["slot"]))
    used = _active_ranges(conn, user_id)
    for start in range(block + 1, block + stride - size + 1):
        if _range_is_free(used, start, size):
            return start
    raise PortRangeError(
        f"no room for {size} preview port(s) in {block + 1}-{block + stride - 1}"
    )


def _insert_project(
    conn: sqlite3.Connection,
    user_id: int,
    username: str,
    template_id: str,
    slot: int,
    *,
    slug: str = "default",
    name: str | None = None,
    port_count: int = 2,
) -> int:
    base_port = _block_start(slot)
    port_start = allocate_port_start(conn, user_id, port_count)
    # The default project keeps the v1 names and owns the user's container;
    # extra projects ride on it and carry no container/network/volume of their
    # own (spec 13.1: one container per user).
    names = (
        (f"devhub-ws-{username}", f"devhub-net-{username}", f"devhub-home-{username}")
        if slug == "default"
        else (None, None, None)
    )
    conn.execute(
        """INSERT INTO projects
             (user_id, slug, name, template_id, container_name, network, volume,
              base_port, port_start, port_count, opencode_password, status, created_at)
           VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'stopped', ?)""",
        (
            user_id,
            slug,
            name or slug,
            template_id,
            names[0],
            names[1],
            names[2],
            base_port,
            port_start,
            port_count,
            secrets.token_urlsafe(24),
            now_iso(),
        ),
    )
    return int(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])


def valid_slug(slug: str) -> bool:
    return bool(SLUG_RE.match(slug))


def create_project(
    user_id: int,
    slug: str,
    name: str,
    template_id: str,
    port_count: int = 2,
) -> int:
    if not valid_slug(slug):
        raise ValueError("invalid project slug")
    with connect() as conn:
        user = conn.execute("SELECT username, slot FROM users WHERE id = ?", (user_id,)).fetchone()
        if user is None:
            raise ValueError("unknown user")
        project_id = _insert_project(
            conn,
            user_id,
            user["username"],
            template_id,
            int(user["slot"]),
            slug=slug,
            name=name.strip() or slug,
            port_count=port_count,
        )
        _audit(conn, "portal", "create_project", f"{user_id}:{slug}")
        return project_id


def get_project(project_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()


def get_default_project(user_id: int) -> sqlite3.Row | None:
    """The project that owns the user's container stack."""
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM projects WHERE user_id = ? AND slug = 'default'",
            (user_id,),
        ).fetchone()


def list_projects(user_id: int | None = None, include_archived: bool = False) -> list[sqlite3.Row]:
    where = []
    params: list = []
    if user_id is not None:
        where.append("p.user_id = ?")
        params.append(user_id)
    if not include_archived:
        where.append("p.archived_at IS NULL")
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with connect() as conn:
        return conn.execute(
            f"""SELECT p.*, u.username, u.display_name
                FROM projects p JOIN users u ON u.id = p.user_id
                {clause}
                ORDER BY p.base_port, p.port_start""",
            params,
        ).fetchall()


def set_project_status(project_id: int, status: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE projects SET status = ? WHERE id = ?", (status, project_id))


def touch_project(project_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE projects SET last_active = ? WHERE id = ?", (now_iso(), project_id)
        )


def record_git_status(
    project_id: int, branch: str | None, commit_hash: str | None,
    committed_at: str | None, dirty: bool | None,
) -> None:
    """Cache the last git snapshot so stopped projects still show something."""
    with connect() as conn:
        conn.execute(
            """UPDATE projects
               SET git_branch = ?, git_hash = ?, git_committed_at = ?, git_dirty = ?
               WHERE id = ?""",
            (branch, commit_hash, committed_at, None if dirty is None else int(dirty), project_id),
        )


def set_bundle_path(project_id: int, path: str | None) -> None:
    with connect() as conn:
        conn.execute("UPDATE projects SET bundle_path = ? WHERE id = ?", (path, project_id))


def archive_project(project_id: int) -> None:
    with connect() as conn:
        project = conn.execute("SELECT slug FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            raise ValueError("unknown project")
        if project["slug"] == "default":
            # Stage 3 (per-project UI) can relax this; today the dashboard and
            # the admin list resolve a user through the default project.
            raise ValueError("the default project cannot be archived")
        conn.execute(
            "UPDATE projects SET archived_at = ?, status = 'stopped' WHERE id = ?",
            (now_iso(), project_id),
        )
        _audit(conn, "portal", "archive_project", str(project_id))


def restore_project(project_id: int) -> int:
    """Un-archive a project, keeping its ports when they are still free."""
    with connect() as conn:
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            raise ValueError("unknown project")
        if project["archived_at"] is None:
            return int(project["port_start"])
        user_id = int(project["user_id"])
        size = int(project["port_count"])
        port_start = int(project["port_start"])
        # The row is still archived here, so it is not in the active ranges.
        if not _range_is_free(_active_ranges(conn, user_id), port_start, size):
            port_start = allocate_port_start(conn, user_id, size)
        conn.execute(
            "UPDATE projects SET archived_at = NULL, port_start = ? WHERE id = ?",
            (port_start, project_id),
        )
        _audit(conn, "portal", "restore_project", str(project_id))
        return port_start


def delete_project_row(project_id: int) -> None:
    with connect() as conn:
        project = conn.execute("SELECT slug, bundle_path FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            raise ValueError("unknown project")
        if project["slug"] == "default":
            raise ValueError("the default project cannot be deleted")
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        _audit(conn, "portal", "delete_project", str(project_id))
    # Bundles live under DATA_DIR/bundles/<id>/ — portal-owned paths only.
    if project["bundle_path"]:
        bundle = Path(project["bundle_path"])
        bundle.unlink(missing_ok=True)
        if bundle.parent != cfg.DATA_DIR / "bundles":
            shutil.rmtree(bundle.parent, ignore_errors=True)


# ----------------------------------------------------------------- preview probes


def set_container_status(user_id: int, status: str) -> None:
    """A container-level status change shows on every live project of the user."""
    with connect() as conn:
        conn.execute(
            "UPDATE projects SET status = ? WHERE user_id = ? AND archived_at IS NULL",
            (status, user_id),
        )


def record_probe(project_id: int, port: int, ok: bool, status_code: int | None = None, title: str | None = None) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO preview_probes(project_id, port, checked_at, ok, status_code, title)
               VALUES(?, ?, ?, ?, ?, ?)""",
            (project_id, port, now_iso(), int(ok), status_code, title),
        )


def probe_stats(project_id: int, hours: int = 24) -> dict[int, dict]:
    """Per-port summary of the recent probe window.

    {port: {total, up, last_ok_at, last_checked_at, title}} — `up / total` is
    how much of the window the app was answering, `title` is the page title
    the portal last saw on that port.
    """
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with connect() as conn:
        rows = conn.execute(
            """SELECT port, checked_at, ok, title FROM preview_probes
               WHERE project_id = ? AND checked_at >= ?
               ORDER BY port, checked_at""",
            (project_id, since),
        ).fetchall()
    stats: dict[int, dict] = {}
    for row in rows:
        entry = stats.setdefault(
            int(row["port"]),
            {"total": 0, "up": 0, "last_ok_at": None, "last_checked_at": None, "title": None},
        )
        entry["total"] += 1
        if row["ok"]:
            entry["up"] += 1
            entry["last_ok_at"] = row["checked_at"]
            if row["title"]:
                entry["title"] = row["title"]
        entry["last_checked_at"] = row["checked_at"]
    return stats


def probe_sparkline(project_id: int, port: int, hours: int = 24, buckets: int = 24) -> list[int]:
    """Hourly up/down history for one preview port, oldest bucket first.

    1 = the port answered at least once in that hour, 0 = probed but never
    answered, -1 = no probe recorded for that hour.
    """
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=hours)).isoformat()
    with connect() as conn:
        rows = conn.execute(
            """SELECT checked_at, ok FROM preview_probes
               WHERE project_id = ? AND port = ? AND checked_at >= ?""",
            (project_id, port, since),
        ).fetchall()
    state = [-1] * buckets
    span = hours / buckets
    for row in rows:
        try:
            when = datetime.fromisoformat(row["checked_at"])
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        age = (now - when).total_seconds() / 3600.0
        index = buckets - 1 - int(age / span)
        if index < 0:
            index = 0
        elif index >= buckets:
            continue
        if row["ok"]:
            state[index] = 1
        elif state[index] != 1:
            state[index] = 0
    return state


def prune_probes(hours: int = 48) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with connect() as conn:
        return conn.execute("DELETE FROM preview_probes WHERE checked_at < ?", (cutoff,)).rowcount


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


# ------------------------------------------------------------------ audit view


def list_audit(
    actor: str | None = None,
    action: str | None = None,
    q: str | None = None,
    before: int | None = None,
    limit: int = 200,
) -> list[sqlite3.Row]:
    """Newest audit rows first; fetch limit+1 so the caller can page (spec 04)."""
    where: list[str] = []
    params: list = []
    if actor:
        where.append("actor = ?")
        params.append(actor)
    if action:
        where.append("action = ?")
        params.append(action)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("detail LIKE ? ESCAPE '\\'")
        params.append(f"%{escaped}%")
    if before:
        where.append("id < ?")
        params.append(int(before))
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with connect() as conn:
        return conn.execute(
            f"SELECT * FROM audit {clause} ORDER BY id DESC LIMIT ?",
            params + [limit + 1],
        ).fetchall()


def audit_filter_values() -> tuple[list[str], list[str]]:
    """Distinct actors and actions for the audit page filter selects."""
    with connect() as conn:
        actors = [r[0] for r in conn.execute("SELECT DISTINCT actor FROM audit ORDER BY actor")]
        actions = [r[0] for r in conn.execute("SELECT DISTINCT action FROM audit ORDER BY action")]
    return actors, actions


def recent_audit(actions: list[str], since_seconds: int = 90) -> list[sqlite3.Row]:
    """Audit rows with these actions written in the last window (for notify)."""
    if not actions:
        return []
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=since_seconds)).isoformat()
    marks = ",".join("?" for _ in actions)
    with connect() as conn:
        return conn.execute(
            f"SELECT * FROM audit WHERE action IN ({marks}) AND created_at >= ? ORDER BY id",
            actions + [cutoff],
        ).fetchall()


# ------------------------------------------------------------------- notify


def was_notified(key: str) -> bool:
    with connect() as conn:
        return conn.execute("SELECT 1 FROM notify_sent WHERE key = ?", (key,)).fetchone() is not None


def mark_notified(key: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO notify_sent(key, sent_at) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
            (key, now_iso()),
        )


def probe_flaps(since_seconds: int = 150) -> list[tuple[int, int, str]]:
    """Preview ports that flipped up->down within the window (spec 04).

    Returns (project_id, port, checked_at) for the down probe that directly
    follows an up probe.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=since_seconds)).isoformat()
    with connect() as conn:
        pairs = conn.execute(
            "SELECT DISTINCT project_id, port FROM preview_probes WHERE checked_at >= ?",
            (cutoff,),
        ).fetchall()
        flaps: list[tuple[int, int, str]] = []
        for pair in pairs:
            rows = conn.execute(
                """SELECT ok, checked_at FROM preview_probes
                   WHERE project_id = ? AND port = ?
                   ORDER BY checked_at DESC, id DESC LIMIT 2""",
                (pair["project_id"], pair["port"]),
            ).fetchall()
            if len(rows) == 2 and not rows[0]["ok"] and rows[1]["ok"]:
                flaps.append((int(pair["project_id"]), int(pair["port"]), rows[0]["checked_at"]))
        return flaps
