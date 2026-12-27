"""DevHub portal: accounts, workspace lifecycle and OpenCode auto-pairing."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from docker.errors import DockerException, NotFound
from starlette.middleware.sessions import SessionMiddleware

from . import auth, backups, db, git_auth, health, llm_config, notifier, skills
from . import secrets as secret_store
from .config import settings as cfg
from .docker_manager import (
    IMPORT_MAX_BYTES,
    SESSION_COOKIE_MAX_AGE,
    SESSION_TITLE,
    WORKSPACE_DIR,
    DockerManager,
    WorkspaceError,
)
from .templates_repo import host_ports, load_templates, preview_span, validate_spec

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("devhub.portal")

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "web"))

JST = timezone(timedelta(hours=9))


def format_jst(value) -> str:
    """Format a stored UTC timestamp as JST for UI display."""
    if not value:
        return ""
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST")


templates.env.filters["jst"] = format_jst


def _static_version() -> str:
    """Cache-buster for the stylesheet: changes whenever style.css changes."""
    stat = (BASE_DIR / "static" / "style.css").stat()
    return hashlib.sha1(f"{stat.st_mtime_ns}:{stat.st_size}".encode()).hexdigest()[:12]


# ------------------------------------------------------------------ app lifespan


def reload_templates(app: FastAPI) -> dict[str, dict]:
    """Reload templates from disk + DB, keeping invalid entries as errors (plan 12)."""
    errors: list[dict] = []
    templates_map = load_templates(cfg.TEMPLATES_DIR, errors=errors)
    app.state.templates_map = templates_map
    app.state.template_errors = errors
    manager_obj = getattr(app.state, "manager", None)
    if manager_obj is not None and hasattr(manager_obj, "templates"):
        manager_obj.templates = templates_map
    for entry in errors:
        summary = "; ".join(entry.get("errors", []))
        log.warning(
            "template %s (%s) skipped: %s",
            entry.get("id", "?"),
            entry.get("source", "?"),
            summary[:300],
        )
    return templates_map


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    generated = db.bootstrap()
    if generated:
        log.warning(
            "initial admin '%s' created with password: %s  (change it in the portal)",
            cfg.ADMIN_USERNAME,
            generated,
        )
    reload_templates(app)
    app.state.manager = DockerManager(cfg, app.state.templates_map)
    app.state.static_version = _static_version()
    app.state.started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    app.state.backup_lock = threading.Lock()
    try:
        backups.ensure_backup_dir()
    except Exception as exc:
        log.warning("backup directory unavailable; backups disabled: %s", str(exc)[:200])
    log.info("loaded %d templates from %s", len(app.state.templates_map), cfg.TEMPLATES_DIR)
    task = asyncio.create_task(_idle_loop(app))
    backup_task = asyncio.create_task(_backup_loop(app))
    try:
        yield
    finally:
        task.cancel()
        backup_task.cancel()


app = FastAPI(title="DevHub Portal", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=cfg.session_secret(), same_site="lax", https_only=False)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


# ---------------------------------------------------------------------- helpers


def current_user(request: Request):
    user_id = request.session.get("uid")
    if not user_id:
        return None
    try:
        user = db.get_user(int(user_id))
    except (TypeError, ValueError):
        return None
    if not user:
        return None
    stored = request.session.get("sv")
    if stored is None:
        return None
    try:
        if int(stored) != int(user["session_version"] or 0):
            return None
    except (TypeError, ValueError):
        return None
    return user


def session_expired(request: Request) -> bool:
    return bool(request.session.get("uid")) and current_user(request) is None


def require_user(request: Request):
    if not request.session.get("uid"):
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    user = current_user(request)
    if not user:
        request.session.clear()
        raise HTTPException(status_code=303, headers={"Location": "/login?expired=1"})
    return user


def require_admin(request: Request):
    user = require_user(request)
    if not user["is_admin"]:
        raise HTTPException(status_code=403, detail="admin only")
    return user


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, token: str) -> None:
    expected = request.session.get("csrf", "")
    if not expected or not token or not hmac.compare_digest(expected, token):
        raise HTTPException(status_code=400, detail="invalid CSRF token")


def render(request: Request, name: str, **context):
    context.setdefault("user", current_user(request))
    context.setdefault("csrf", csrf_token(request))
    context.setdefault("settings", db.get_settings())
    context.setdefault("templates_map", request.app.state.templates_map)
    context.setdefault("static_v", getattr(request.app.state, "static_version", ""))
    context.setdefault("msg", request.query_params.get("msg", ""))
    return templates.TemplateResponse(request, name, context)


# A public host must be a bare hostname or IP literal: it is embedded in workspace
# URLs, pairing links and cookie names.
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")


def public_host_info(request: Request, settings: dict | None = None) -> tuple[str, bool]:
    """Return (host used for workspace URLs, whether the operator declared it)."""
    settings = settings or db.get_settings()
    configured = (settings.get("public_host") or "").strip()
    if HOST_RE.match(configured):
        return configured, True
    derived = (request.url.hostname or "localhost").strip().lower()
    if not HOST_RE.match(derived):
        log.warning("rejected unusable Host header: %r", derived[:120])
        return "localhost", False
    return derived, False


def public_host(request: Request, settings: dict | None = None) -> str:
    return public_host_info(request, settings)[0]


def server_side_pairing_allowed(host: str, declared: bool) -> bool:
    """Whether the portal may apply a pairing link for `host` itself.

    Applying a pairing link makes the workspace container fetch `http://host:<port>/`,
    so a host taken from the Host header would leak the one-time token to whatever the
    header points at. Only an operator-declared host or a private address is trusted.
    """
    if declared:
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def workspace_context(request: Request, user, workspace):
    """Render context for one project. `workspace` is a projects row."""
    template = request.app.state.templates_map.get(workspace["template_id"], {})
    ports = host_ports(template, workspace["base_port"])
    host = public_host(request)
    for port in ports:
        port["url"] = f"http://{host}:{port['host']}"
    return {
        "workspace": workspace,
        "template": template,
        "ports": ports,
        "public_host": host,
        "previews": [p for p in ports if p["offset"] != 0],
        "opencode_url": next((p["url"] for p in ports if p["offset"] == 0), ""),
    }


def _project_previews(docker_manager: DockerManager, project, host: str) -> list[dict]:
    """Preview port cards for a project, with 24h probe state (spec 13.7).

    `usage` is the share of the last 24h of probes that found the port
    answering; `title` is the page title the portal last saw there.
    """
    stats = db.probe_stats(int(project["id"]))
    previews = []
    for port in docker_manager.preview_ports(project):
        entry = stats.get(port["port"], {})
        total = int(entry.get("total", 0))
        up = int(entry.get("up", 0))
        last_ok = entry.get("last_ok_at")
        previews.append(
            {
                "name": port["name"],
                "port": port["port"],
                "url": f"http://{host}:{port['port']}",
                "total": total,
                "up": up,
                "usage": round(100 * up / total) if total else None,
                # The most recent probe answered: something is listening now.
                "live": bool(total) and entry.get("last_checked_at") == last_ok,
                "seen_min": _minutes_since(last_ok) if last_ok else None,
                "title": entry.get("title"),
                # 24 hourly buckets, oldest first: 1 up / 0 down / -1 unobserved.
                "spark": db.probe_sparkline(int(project["id"]), port["port"]),
            }
        )
    return previews


def project_cards(request: Request, user) -> list[dict]:
    """One dashboard card per project, with preview probe state (spec 13.7)."""
    docker_manager = manager(request)
    host = public_host(request)
    workspace = db.get_default_project(user["id"])
    container_running = bool(workspace) and docker_manager.status(workspace) == "running"
    cards = []
    for project in db.list_projects(user["id"], include_archived=True):
        template = request.app.state.templates_map.get(project["template_id"], {})
        cards.append(
            {
                "project": project,
                "template": template,
                "directory": docker_manager.project_directory(project),
                "previews": _project_previews(docker_manager, project, host),
                "git": _project_git(docker_manager, workspace, project, container_running),
            }
        )
    return cards


def published_cards(request: Request) -> list[dict]:
    """Admin-wide list of every active project's preview URL and probe state."""
    docker_manager = manager(request)
    host = public_host(request)
    cards = []
    for project in db.list_projects():
        previews = _project_previews(docker_manager, project, host)
        if not previews:
            continue
        cards.append(
            {
                "project": project,
                "template": request.app.state.templates_map.get(project["template_id"], {}),
                "previews": previews,
                "live_count": sum(1 for preview in previews if preview["live"]),
            }
        )
    cards.sort(
        key=lambda card: (
            0 if card["live_count"] else 1,
            card["project"]["username"].lower(),
            card["project"]["slug"],
        )
    )
    return cards


def _project_git(docker_manager: DockerManager, workspace, project, container_running: bool) -> dict | None:
    """Git line for a dashboard row (spec 03).

    Running containers get one fresh exec per project; anything else shows
    the last cached snapshot. None renders as「git なし」and never breaks
    the dashboard.
    """
    fresh = None
    if project["archived_at"] is None and container_running and workspace:
        fresh = docker_manager.git_status(workspace, project)
        if fresh is not None:
            db.record_git_status(
                int(project["id"]),
                fresh["branch"],
                fresh["hash"],
                fresh["committed_at"],
                fresh["dirty"],
            )
    if fresh is not None:
        fresh["ago"] = _humanize_age(fresh["committed_at"])
        return fresh
    if project["git_branch"] is None:
        return None
    return {
        "branch": project["git_branch"],
        "hash": project["git_hash"],
        "committed_at": project["git_committed_at"],
        "dirty": bool(project["git_dirty"]),
        "ago": _humanize_age(project["git_committed_at"]),
    }


def _humanize_age(stamp: str | None) -> str:
    minutes = _minutes_since(stamp)
    if minutes < 60:
        return f"{minutes}分前"
    if minutes < 24 * 60:
        return f"{minutes // 60}時間前"
    return f"{minutes // (24 * 60)}日前"


def manager(request: Request) -> DockerManager:
    return request.app.state.manager


def running_limit(settings: dict) -> int:
    """Concurrent workspace limit. 0 disables the limit."""
    try:
        return max(0, int(settings.get("max_running_workspaces", cfg.MAX_RUNNING_WORKSPACES)))
    except (TypeError, ValueError):
        return cfg.MAX_RUNNING_WORKSPACES


def _minutes_since(stamp: str | None) -> int:
    if not stamp:
        return 0
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return 0
    return max(0, int((datetime.now(timezone.utc) - when).total_seconds() // 60))


def capacity_block(request: Request, workspace, settings: dict) -> str | None:
    """Describe why this workspace may not start now, or None when it may."""
    limit = running_limit(settings)
    if limit <= 0:
        return None
    running = manager(request).running_workspaces()
    if workspace["container_name"] in running or len(running) < limit:
        return None
    lines = []
    for other in db.list_projects():
        if other["container_name"] not in running:
            continue
        minutes = _minutes_since(other["last_active"] or other["created_at"])
        lines.append(f"  {other['username']} … {minutes}分前から起動中")
    return (
        f"同時に起動できるワークスペースは {limit} 個までです（現在 {len(running)} 個）。\n"
        + "\n".join(lines)
        + "\n他のワークスペースを停止してから、もう一度試してください。"
    )


# ------------------------------------------------------------------------- auth

# scrypt makes each attempt expensive, so a fixed window per username + client is
# enough to keep a LAN client from grinding through passwords.
LOGIN_WINDOW_SECONDS = 60.0
LOGIN_MAX_ATTEMPTS = 10
LOGIN_MAX_TRACKED_KEYS = 4096
_login_attempts: dict[str, list[float]] = {}
_login_lock = threading.Lock()


def _login_key(request: Request, username: str) -> str:
    client = request.client.host if request.client else "unknown"
    return f"{username}|{client}"


def _prune_login_attempts(now: float) -> None:
    """Drop expired attempts. Caller must hold _login_lock."""
    for key in list(_login_attempts):
        attempts = [t for t in _login_attempts[key] if now - t < LOGIN_WINDOW_SECONDS]
        if attempts:
            _login_attempts[key] = attempts
        else:
            _login_attempts.pop(key, None)


def _login_blocked(key: str) -> bool:
    now = time.monotonic()
    with _login_lock:
        attempts = [t for t in _login_attempts.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        if attempts:
            _login_attempts[key] = attempts
        else:
            _login_attempts.pop(key, None)
        if len(_login_attempts) > LOGIN_MAX_TRACKED_KEYS:
            _prune_login_attempts(now)
            # If fresh keys still exceed the cap, evict the oldest entries that are
            # not currently blocked instead of clearing everyone's lockouts.
            while len(_login_attempts) > LOGIN_MAX_TRACKED_KEYS:
                evictable = [
                    k for k, values in _login_attempts.items()
                    if len(values) < LOGIN_MAX_ATTEMPTS
                ]
                if not evictable:
                    break
                oldest = min(evictable, key=lambda k: _login_attempts[k][0])
                _login_attempts.pop(oldest, None)
    return len(attempts) >= LOGIN_MAX_ATTEMPTS


def _login_failed(key: str) -> None:
    with _login_lock:
        _login_attempts.setdefault(key, []).append(time.monotonic())


def _login_succeeded(key: str) -> None:
    with _login_lock:
        _login_attempts.pop(key, None)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    error = ""
    if request.query_params.get("expired") == "1":
        error = "セッションの有効期限が切れました。再度ログインしてください。"
    return render(request, "login.html", error=error)


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(""), password: str = Form(""), csrf: str = Form("")):
    check_csrf(request, csrf)
    username = username.strip().lower()
    key = _login_key(request, username)
    if _login_blocked(key):
        db.audit("anonymous", "login_throttled", username)
        return render(request, "login.html", error="ログイン試行が多すぎます。1分待ってから再試行してください。")
    user = db.get_user_by_name(username)
    if not user or not auth.verify_password(password, user["password_hash"]):
        _login_failed(key)
        db.audit("anonymous", "login_failed", username)
        return render(request, "login.html", error="ユーザー名またはパスワードが違います。")
    _login_succeeded(key)
    request.session.clear()
    request.session["uid"] = user["id"]
    request.session["sv"] = int(user["session_version"] or 0)
    request.session["csrf"] = secrets.token_urlsafe(24)
    db.audit(user["username"], "login")
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# -------------------------------------------------------------------- account


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
    user = require_user(request)
    return render(request, "account.html", account_user=user)


def _account_error(request: Request, title: str, detail: str):
    return render(request, "error.html", title=title, detail=detail, back="/account")


@app.post("/account/profile")
def account_update_profile(
    request: Request,
    display_name: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    user = require_user(request)
    value = display_name.strip()
    if not 1 <= len(value) <= 60:
        return _account_error(
            request, "表示名を変更できません", "表示名は 1〜60 文字で入力してください。"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return _account_error(
            request, "表示名を変更できません", "表示名に制御文字は使えません。"
        )
    db.update_display_name(int(user["id"]), value)
    db.audit(user["username"], "update_profile", value)
    msg = urllib.parse.quote("表示名を更新しました")
    return RedirectResponse(f"/account?msg={msg}", status_code=303)


@app.post("/account/password")
def account_change_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    user = require_user(request)
    if not auth.verify_password(current_password, user["password_hash"]):
        db.audit(user["username"], "change_password_failed", user["username"])
        return _account_error(
            request, "パスワードを変更できません", "現在のパスワードが正しくありません。"
        )
    if not auth.valid_password(new_password):
        return _account_error(
            request, "パスワードを変更できません", "新しいパスワードは10〜200文字で入力してください。"
        )
    if new_password == current_password:
        return _account_error(
            request, "パスワードを変更できません", "現在のパスワードと異なるパスワードを設定してください。"
        )
    if new_password != confirm_password:
        return _account_error(
            request, "パスワードを変更できません", "確認欄のパスワードが一致しません。"
        )
    new_version = db.update_password(int(user["id"]), new_password)
    refreshed = db.get_user(int(user["id"]))
    request.session.clear()
    request.session["uid"] = int(user["id"])
    request.session["sv"] = int(
        refreshed["session_version"] if refreshed is not None else (new_version or 0)
    )
    request.session["csrf"] = secrets.token_urlsafe(24)
    db.audit(user["username"], "change_password", user["username"])
    msg = urllib.parse.quote("パスワードを変更しました。他のセッションはログアウトされました")
    return RedirectResponse(f"/account?msg={msg}", status_code=303)


# ---------------------------------------------------------------- git auth


def sync_user_git_credentials(app: FastAPI, user_id: int, *, configure: bool = True) -> bool:
    """Push one user's decrypted Git credentials into their running container."""
    workspace = db.get_default_project(user_id)
    if not workspace:
        return True
    docker_manager = app.state.manager
    try:
        status = docker_manager.status(workspace)
    except Exception:
        return False
    if status != "running":
        return False
    try:
        rows = db.list_git_credentials_for_sync(user_id)
        payload = git_auth.build_sync_payload(rows, secret_store.decrypt)
    except Exception:
        log.warning("git credential payload build failed for user %s", user_id)
        return False
    ok = False
    try:
        result = docker_manager.sync_git_credentials(workspace, payload)
        ok = True if result is None else bool(result)
    except Exception:
        log.warning("git credential sync failed for user %s", user_id)
        ok = False
    if configure:
        try:
            docker_manager.run_configure(workspace)
        except Exception:
            log.warning("configure after git sync failed for user %s", user_id)
    return ok


def sync_user_skills(app: FastAPI, user_id: int) -> bool:
    """Push one user's enabled shared skills into their running container."""
    workspace = db.get_default_project(user_id)
    if not workspace:
        return True
    docker_manager = app.state.manager
    try:
        status = docker_manager.status(workspace)
    except Exception:
        return False
    if status != "running":
        return False
    try:
        rows = db.list_enabled_skills_for_sync(user_id)
        payload = skills.build_sync_payload(rows)
    except Exception:
        log.warning("skills payload build failed for user %s", user_id)
        return False
    try:
        result = docker_manager.sync_skills(workspace, payload)
        return True if result is None else bool(result)
    except Exception:
        log.warning("skills sync failed for user %s", user_id)
        return False


def sync_all_users_skills(app: FastAPI) -> None:
    """Best-effort refresh of every running user workspace after skill changes."""
    for row in db.list_users():
        try:
            sync_user_skills(app, int(row["id"]))
        except Exception:
            log.warning("skills sync failed for user %s", row["id"])


def _git_credential_rows(user_id: int) -> list[dict]:
    rows = []
    for row in db.list_git_credentials(user_id):
        item = dict(row)
        item["fingerprint"] = (
            git_auth.ssh_fingerprint(item.get("public_key", ""))
            if item.get("kind") == "ssh"
            else ""
        )
        rows.append(item)
    return rows


def _render_git_page(request: Request, user, editing=None, form_error: str = ""):
    return render(
        request,
        "account_git.html",
        credentials=_git_credential_rows(int(user["id"])),
        editing=editing,
        form_error=form_error,
        credential_count=db.git_credential_count(int(user["id"])),
        max_credentials=git_auth.MAX_CREDENTIALS_PER_USER,
        default_pat_username=git_auth.DEFAULT_PAT_USERNAME,
    )


@app.get("/account/git", response_class=HTMLResponse)
def account_git_page(request: Request, edit: str = ""):
    user = require_user(request)
    editing = None
    if edit:
        try:
            credential_id = int(edit)
        except ValueError:
            raise HTTPException(status_code=404)
        row = db.get_git_credential(int(user["id"]), credential_id)
        if row is None:
            raise HTTPException(status_code=404)
        editing = dict(row)
        editing["fingerprint"] = (
            git_auth.ssh_fingerprint(editing.get("public_key", ""))
            if editing.get("kind") == "ssh"
            else ""
        )
    return _render_git_page(request, user, editing=editing)


@app.post("/account/git")
def account_git_save(
    request: Request,
    credential_id: str = Form(""),
    host: str = Form(""),
    kind: str = Form(""),
    username: str = Form(""),
    label: str = Form(""),
    secret: str = Form(""),
    action: str = Form("save"),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    user = require_user(request)
    uid = int(user["id"])
    existing = None
    edit_id: int | None = None
    if credential_id.strip():
        try:
            edit_id = int(credential_id.strip())
        except ValueError:
            raise HTTPException(status_code=404)
        existing = db.get_git_credential_secret(uid, edit_id)
        if existing is None:
            raise HTTPException(status_code=404)

    editing_form = {
        "id": edit_id,
        "host": host,
        "kind": kind,
        "username": username,
        "label": label,
        "public_key": (existing["public_key"] if existing else ""),
    }
    try:
        kind_value = (kind or "").strip()
        normalized_host = git_auth.normalize_host(host)
        if kind_value not in {"pat", "ssh"}:
            raise git_auth.ValidationError("種類は PAT または SSH のどちらかです")
        label_value = git_auth.validate_label(label)
        same_target = bool(
            existing
            and existing["host"] == normalized_host
            and existing["kind"] == kind_value
        )
        secret_value = secret or ""
        if existing is not None and same_target and not secret_value.strip():
            # Keep the stored secret (and SSH public key) when the field is left blank.
            if kind_value == "pat":
                normalized_username = git_auth.normalize_username(username)
                public_key = ""
            else:
                normalized_username = ""
                public_key = existing["public_key"] or ""
            secret_enc = existing["secret_enc"]
        else:
            validated = git_auth.validate_credential_inputs(
                normalized_host, kind_value, username, label, secret_value
            )
            normalized_host = validated["host"]
            normalized_username = validated["username"]
            label_value = validated["label"]
            secret_enc = secret_store.encrypt(validated["secret"])
            public_key = validated["public_key"]

        # Enforce the per-user cap when this would add a new (host, kind) row.
        existing_rows = db.list_git_credentials(uid)
        target_exists = any(
            row["host"] == normalized_host and row["kind"] == kind_value
            for row in existing_rows
        )
        if not target_exists and len(existing_rows) >= git_auth.MAX_CREDENTIALS_PER_USER:
            return _render_git_page(
                request,
                user,
                editing=editing_form,
                form_error=f"Git 認証情報は 1 ユーザー {git_auth.MAX_CREDENTIALS_PER_USER} 件までです。不要な項目を削除してください。",
            )
        db.upsert_git_credential(
            uid,
            normalized_host,
            kind_value,
            normalized_username,
            label_value,
            secret_enc,
            public_key,
        )
    except git_auth.ValidationError as exc:
        return _render_git_page(request, user, editing=editing_form, form_error=str(exc))
    except Exception:
        log.warning("saving git credential failed for user %s", uid)
        return _render_git_page(
            request,
            user,
            editing=editing_form,
            form_error="認証情報を暗号化して保存できませんでした。管理者に連絡してください。",
        )

    action_label = "update" if edit_id else "create"
    db.audit(
        user["username"],
        "git_credential_save",
        f"{normalized_host} kind={kind_value} action={action_label}",
    )
    synced = sync_user_git_credentials(request.app, uid)
    if synced:
        msg_text = "Git 認証情報を保存しました"
    else:
        msg_text = "Git 認証情報を保存しました。ワークスペースが停止中または同期に失敗したため、次回起動時に再同期されます"
    return RedirectResponse(
        f"/account/git?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.post("/account/git/{credential_id}/delete")
def account_git_delete(request: Request, credential_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    uid = int(user["id"])
    row = db.get_git_credential(uid, credential_id)
    if row is None:
        raise HTTPException(status_code=404)
    db.delete_git_credential(uid, credential_id)
    db.audit(
        user["username"],
        "git_credential_delete",
        f"{row['host']} kind={row['kind']}",
    )
    synced = sync_user_git_credentials(request.app, uid)
    msg_text = (
        "Git 認証情報を削除しました"
        if synced
        else "Git 認証情報を削除しました。ワークスペースが停止中または同期に失敗したため、次回起動時に反映されます"
    )
    return RedirectResponse(
        f"/account/git?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


# ------------------------------------------------------------ user skills


@app.get("/account/skills", response_class=HTMLResponse)
def account_skills_page(request: Request):
    user = require_user(request)
    rows = db.list_skills_for_user(int(user["id"]))
    return render(
        request,
        "account_skills.html",
        skill_rows=rows,
        enabled_count=sum(1 for row in rows if row["enabled"]),
    )


@app.post("/account/skills")
def account_skills_save(
    request: Request,
    enabled: list[str] = Form(default=[]),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    user = require_user(request)
    uid = int(user["id"])
    known = {row["slug"] for row in db.list_skills()}
    selected = {slug for slug in enabled if slug in known}
    count = db.set_user_skills(uid, selected)
    db.audit(
        user["username"],
        "skills_update",
        f"enabled={count} slugs={','.join(sorted(selected))[:300]}",
    )
    synced = sync_user_skills(request.app, uid)
    if synced:
        msg_text = "スキルの選択を保存し、ワークスペースへ反映しました"
    else:
        msg_text = "スキルの選択を保存しました。ワークスペースが停止中または同期に失敗したため、次回起動時に反映されます"
    return RedirectResponse(
        f"/account/skills?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


# -------------------------------------------------------------------- dashboard


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    user = require_user(request)
    workspace = db.get_default_project(user["id"])
    if not workspace:
        raise HTTPException(status_code=500, detail="workspace record missing")
    live = manager(request).status(workspace)
    if live in {"running", "exited", "created", "paused", "dead"} and live != workspace["status"]:
        db.set_container_status(user["id"], live)
        workspace = db.get_default_project(user["id"])
    context = workspace_context(request, user, workspace)
    context["live_status"] = live
    context["ready"] = live == "running" and manager(request).is_ready(workspace)
    context["projects"] = project_cards(request, user)
    context["running_count"] = len(manager(request).running_workspaces())
    dashboard_settings = db.get_settings()
    context["running_limit"] = running_limit(dashboard_settings)
    context["llm_models"], context["llm_default_model"] = llm_config.resolve_models(
        dashboard_settings
    )
    return render(request, "dashboard.html", **context)


@app.get("/workspace/status")
def workspace_status(request: Request):
    user = require_user(request)
    workspace = db.get_default_project(user["id"])
    if not workspace:
        raise HTTPException(status_code=404)
    live = manager(request).status(workspace)
    if live in {"running", "exited", "created", "paused", "dead"}:
        db.set_container_status(user["id"], live)
    ready = live == "running" and manager(request).is_ready(workspace)
    context = workspace_context(request, user, workspace)
    return JSONResponse(
        {
            "state": live,
            "ready": ready,
            "opencode": context["opencode_url"],
            "previews": [{"name": p["name"], "url": p["url"]} for p in context["previews"]],
            "projects": [
                {
                    "slug": card["project"]["slug"],
                    "name": card["project"]["name"],
                    "status": card["project"]["status"],
                    "previews": [
                        {
                            "name": p["name"],
                            "url": p["url"],
                            "up": p["up"],
                            "total": p["total"],
                            "spark": p["spark"],
                        }
                        for p in card["previews"]
                    ],
                }
                for card in project_cards(request, user)
            ],
        }
    )


@app.post("/workspace/start")
def workspace_start(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    workspace = db.get_default_project(user["id"])
    settings = db.get_settings()
    blocked = capacity_block(request, workspace, settings)
    if blocked:
        db.audit(user["username"], "start_blocked", f"limit {running_limit(settings)}")
        return render(
            request,
            "error.html",
            title="これ以上起動できません",
            detail=blocked,
            back="/",
        )
    try:
        manager(request).start(workspace, settings, public_host(request, settings))
    except Exception as exc:  # docker errors are surfaced to the user
        log.exception("start failed for %s", workspace["container_name"])
        db.set_project_status(workspace["id"], "error")
        return render(
            request,
            "error.html",
            title="ワークスペースを起動できませんでした",
            detail=str(exc)[:800],
            back="/",
        )
    provision_projects(request, workspace)
    db.set_project_status(workspace["id"], "running")
    db.touch_project(workspace["id"])
    manager(request).reset_idle(workspace)
    db.audit(user["username"], "workspace_start")
    return RedirectResponse("/workspace/starting", status_code=303)


def provision_projects(request: Request, workspace) -> None:
    """Make sure every live project of this user has its directory and ports.

    Runs right after the container is up (and after project creation while it
    is running). Failures are logged, not fatal: the container itself works,
    the project directories can be retried on the next start.
    """
    docker_manager = manager(request)
    try:
        for project in db.list_projects(int(workspace["user_id"])):
            docker_manager.provision_project(workspace, project)
        sync_user_git_credentials(request.app, int(workspace["user_id"]), configure=False)
        sync_user_skills(request.app, int(workspace["user_id"]))
        docker_manager.run_configure(workspace)
    except Exception as exc:  # logged only: the container itself is up
        log.warning("project provisioning failed for %s: %s", workspace["container_name"], exc)


@app.post("/workspace/stop")
def workspace_stop(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    workspace = db.get_default_project(user["id"])
    manager(request).stop(workspace)
    db.set_container_status(user["id"], "stopped")
    db.audit(user["username"], "workspace_stop")
    return RedirectResponse("/", status_code=303)


@app.post("/workspace/restart")
def workspace_restart(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    workspace = db.get_default_project(user["id"])
    settings = db.get_settings()
    blocked = capacity_block(request, workspace, settings)
    if blocked:
        db.audit(user["username"], "start_blocked", f"limit {running_limit(settings)}")
        return render(
            request,
            "error.html",
            title="これ以上起動できません",
            detail=blocked,
            back="/",
        )
    try:
        manager(request).restart(workspace, settings, public_host(request, settings))
    except Exception as exc:
        log.exception("restart failed")
        return render(request, "error.html", title="再起動に失敗しました", detail=str(exc)[:800], back="/")
    provision_projects(request, workspace)
    db.set_project_status(workspace["id"], "running")
    db.touch_project(workspace["id"])
    manager(request).reset_idle(workspace)
    return RedirectResponse("/workspace/starting", status_code=303)


@app.get("/workspace/starting", response_class=HTMLResponse)
def workspace_starting(request: Request):
    user = require_user(request)
    workspace = db.get_default_project(user["id"])
    context = workspace_context(request, user, workspace)
    return render(request, "starting.html", **context)


@app.get("/workspace/pair")
def workspace_pair(request: Request):
    user = require_user(request)
    workspace = db.get_default_project(user["id"])
    return open_project_session(request, user, workspace, WORKSPACE_DIR, SESSION_TITLE)


def open_project_session(request: Request, user, workspace, directory: str, title: str):
    """Pair into OpenCode with a session rooted at `directory` (spec 13.8)."""
    docker_manager = manager(request)
    live = docker_manager.status(workspace)
    if live != "running":
        db.set_container_status(int(workspace["user_id"]), live)
        return RedirectResponse("/workspace/starting", status_code=303)
    if not docker_manager.wait_ready(workspace, timeout=15):
        return RedirectResponse("/workspace/starting", status_code=303)
    host, declared = public_host_info(request)
    session_url = ""
    try:
        session_url = docker_manager.session_link(
            workspace, host, docker_manager.open_session(workspace, directory, title)
        )
    except WorkspaceError as exc:
        log.warning("session link failed for %s (%s): %s", user["username"], directory, exc)

    # OpenCode 2.6+ authenticates the browser through a one-time #pair=<code>
    # fragment (stored as a localStorage token) instead of a session cookie.
    # Combine it with the session deep link so one navigation opens the project.
    # The pairing link is applied inside the workspace container against `host`,
    # so only trusted hosts (declared, localhost, private) may receive a code.
    allowed = server_side_pairing_allowed(host, declared)
    fragment: str | None = None
    if session_url and allowed:
        try:
            fragment = docker_manager.browser_pair_fragment(workspace, host)
        except WorkspaceError as exc:
            log.warning("workspace pairing code failed for %s: %s", user["username"], exc)
        except AttributeError:
            fragment = None
    if session_url and fragment:
        db.touch_project(int(workspace["id"]))
        db.audit(user["username"], "workspace_pair", directory)
        target = session_url.split("#", 1)[0] + fragment
        return RedirectResponse(target, status_code=303)

    cookie: tuple[str, str] | None = None
    if session_url and allowed:
        # Legacy OpenCode (< 2.6): mint the session cookie here and hand it to the
        # browser so it never loads an OpenCode page while still unauthenticated.
        try:
            cookie = docker_manager.pair_cookie(workspace, host)
        except WorkspaceError as exc:
            log.warning("workspace session cookie failed for %s: %s", user["username"], exc)

    db.touch_project(int(workspace["id"]))
    db.audit(user["username"], "workspace_pair", directory)

    if cookie:
        name, value = cookie
        response = RedirectResponse(session_url, status_code=303)
        response.set_cookie(
            name,
            value,
            max_age=SESSION_COOKIE_MAX_AGE,
            path="/",
            httponly=True,
            samesite="lax",
        )
        return response

    try:
        link = docker_manager.pairing_link(workspace, host)
    except WorkspaceError as exc:
        return render(
            request,
            "error.html",
            title="OpenCodeへのログインリンクを作成できませんでした",
            detail=str(exc),
            back="/",
        )
    if not session_url:
        return RedirectResponse(link, status_code=303)
    return render(
        request,
        "open_session.html",
        title="OpenCode を開いています · DevHub",
        pair_link=link,
        session_url=session_url,
        workspace_dir=directory,
    )


# ---------------------------------------------------------------------- projects


def owned_project(request: Request, user, project_id: int):
    project = db.get_project(project_id)
    if not project or (int(project["user_id"]) != user["id"] and not user["is_admin"]):
        raise HTTPException(status_code=404)
    return project


@app.post("/projects")
def project_create(
    request: Request,
    name: str = Form(""),
    slug: str = Form(""),
    template_id: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    user = require_user(request)
    slug = slug.strip().lower()
    name = name.strip() or slug
    if slug == "default" or not db.valid_slug(slug):
        return render(
            request,
            "error.html",
            title="プロジェクト名が不正です",
            detail="スラッグは3〜32文字の小文字英数字とハイフン(先頭と末尾は英数字)。`default` は予約済みです。",
            back="/",
        )
    if template_id not in request.app.state.templates_map:
        raise HTTPException(status_code=400, detail="unknown template")
    try:
        db.create_project(
            user["id"],
            slug,
            name,
            template_id,
            port_count=preview_span(request.app.state.templates_map[template_id]),
        )
    except sqlite3.IntegrityError:
        return render(request, "error.html", title="作成できません", detail=f"スラッグ {slug} は既に使われています。", back="/")
    except db.PortRangeError as exc:
        return render(request, "error.html", title="ポートを確保できません", detail=str(exc), back="/")
    workspace = db.get_default_project(user["id"])
    if workspace and manager(request).status(workspace) == "running":
        # Container is up: create the directory and publish the new ports now.
        provision_projects(request, workspace)
    db.audit(user["username"], "create_project", slug)
    return RedirectResponse(f"/?msg=プロジェクト {slug} を作成しました", status_code=303)


@app.post("/projects/{project_id}/rename")
def project_rename(
    request: Request,
    project_id: int,
    name: str = Form(""),
    slug: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    user = require_user(request)
    project = owned_project(request, user, project_id)
    old_slug = project["slug"]
    new_name = name.strip()
    if not 1 <= len(new_name) <= 80:
        return render(
            request,
            "error.html",
            title="プロジェクト名を変更できません",
            detail="表示名は 1〜80 文字で入力してください。",
            back="/",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in new_name):
        return render(
            request,
            "error.html",
            title="プロジェクト名を変更できません",
            detail="表示名に制御文字は使えません。",
            back="/",
        )
    new_slug = slug.strip().lower() or old_slug
    if old_slug == "default":
        if new_slug != "default":
            return render(
                request,
                "error.html",
                title="スラッグを変更できません",
                detail="default のスラッグは変更できません。",
                back="/",
            )
    elif new_slug == "default":
        return render(
            request,
            "error.html",
            title="スラッグを変更できません",
            detail="default は予約済みのスラッグです。",
            back="/",
        )
    elif not db.valid_slug(new_slug):
        return render(
            request,
            "error.html",
            title="スラッグを変更できません",
            detail="スラッグは3〜32文字の小文字英数字とハイフン(先頭と末尾は英数字)で入力してください。",
            back="/",
        )

    slug_changing = new_slug != old_slug
    workspace = db.get_default_project(int(project["user_id"]))
    docker_manager = manager(request)
    if slug_changing:
        if project["archived_at"] is not None:
            return render(
                request,
                "error.html",
                title="スラッグを変更できません",
                detail="アーカイブ済みプロジェクトのスラッグは変更できません。先に復元してください。",
                back="/",
            )
        if db.slug_in_use(int(project["user_id"]), new_slug, exclude_project_id=int(project["id"])):
            return render(
                request,
                "error.html",
                title="スラッグを変更できません",
                detail=f"スラッグ {new_slug} は既に使われています。",
                back="/",
            )
        if not workspace or docker_manager.status(workspace) != "running":
            return render(
                request,
                "error.html",
                title="スラッグを変更できません",
                detail="スラッグの変更はコンテナ起動中のみ可能です。プロジェクトを起動中に変更してください。",
                back="/",
            )

    moved = False
    if slug_changing:
        try:
            docker_manager.move_project_directory(workspace, project, new_slug)
            moved = True
        except WorkspaceError as exc:
            return render(
                request,
                "error.html",
                title="スラッグを変更できません",
                detail=str(exc)[:500],
                back="/",
            )
    try:
        db.rename_project(int(project["id"]), new_name, new_slug)
    except sqlite3.IntegrityError:
        if moved:
            try:
                docker_manager.move_project_directory(workspace, {"slug": new_slug}, old_slug)
            except Exception as comp_exc:
                log.warning("rename compensation failed for %s: %s", old_slug, comp_exc)
        return render(
            request,
            "error.html",
            title="スラッグを変更できません",
            detail=f"スラッグ {new_slug} は既に使われています。",
            back="/",
        )
    except Exception as exc:
        if moved:
            try:
                docker_manager.move_project_directory(workspace, {"slug": new_slug}, old_slug)
            except Exception as comp_exc:
                log.warning("rename compensation failed for %s: %s", old_slug, comp_exc)
        return render(
            request,
            "error.html",
            title="プロジェクトを更新できません",
            detail=str(exc)[:500],
            back="/",
        )

    if workspace and docker_manager.status(workspace) == "running":
        provision_projects(request, workspace)
    db.audit(
        user["username"],
        "rename_project",
        f"{project['id']} {old_slug}->{new_slug} name={new_name}",
    )
    msg = urllib.parse.quote(
        "プロジェクトを更新しました。スラッグを変更した場合、既存の OpenCode セッションは新しいパスで開き直してください"
    )
    return RedirectResponse(f"/?msg={msg}", status_code=303)


@app.post("/projects/{project_id}/idle")
def project_idle(
    request: Request,
    project_id: int,
    idle_minutes: str = Form(""),
    csrf: str = Form(""),
):
    """Per-project idle grace: '' = global, 0 = never auto-stop (spec 05)."""
    check_csrf(request, csrf)
    user = require_user(request)
    project = owned_project(request, user, project_id)
    value: int | None
    if idle_minutes == "":
        value = None
    elif idle_minutes in {"30", "60", "120", "0"}:
        value = int(idle_minutes)
    else:
        raise HTTPException(status_code=400, detail="invalid idle_minutes")
    db.set_project_idle(int(project["id"]), value)
    label = {None: "既定", 0: "停止しない"}.get(value, f"{value}分")
    db.audit(user["username"], "set_project_idle", f"{project['slug']} -> {label}")
    return RedirectResponse("/", status_code=303)


@app.post("/projects/{project_id}/auto-start")
def project_auto_start(
    request: Request,
    project_id: int,
    auto_start: str = Form(""),
    csrf: str = Form(""),
):
    """Daily JST auto-start for the container-owning project (spec 05)."""
    check_csrf(request, csrf)
    user = require_user(request)
    project = owned_project(request, user, project_id)
    auto_start = auto_start.strip()
    if auto_start and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", auto_start):
        # time inputs submit "HH:MM"; reject anything else
        return render(request, "error.html", title="時刻が不正です", detail="HH:MM の形で指定してください。", back="/")
    if auto_start and project["slug"] != "default":
        return render(
            request,
            "error.html",
            title="定時起動はコンテナ単位です",
            detail="定時起動は default プロジェクトに設定してください(default の起動で全プロジェクトが起動します)。",
            back="/",
        )
    db.set_project_auto_start(int(project["id"]), auto_start or None)
    db.audit(user["username"], "set_auto_start", f"{project['slug']} -> {auto_start or 'off'}")
    return RedirectResponse("/", status_code=303)


def env_mask(value: str) -> str:
    """Values never appear in plain text in the portal UI (spec 06)."""
    return "•" * 4 + value[-4:] if len(value) > 4 else "•" * max(len(value), 1)


@app.get("/projects/{project_id}/env", response_class=HTMLResponse)
def project_env_page(request: Request, project_id: int):
    user = require_user(request)
    project = owned_project(request, user, project_id)
    rows = db.list_project_env(int(project["id"]))
    return render(
        request,
        "project_env.html",
        card_project=project,
        env_rows=[{"key": r["key"], "mask": env_mask(r["value"]), "updated_at": r["updated_at"]} for r in rows],
    )


@app.post("/projects/{project_id}/env")
def project_env_save(
    request: Request,
    project_id: int,
    key: str = Form(""),
    value: str = Form(""),
    apply_now: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    user = require_user(request)
    project = owned_project(request, user, project_id)
    key = key.strip().upper()
    try:
        db.set_project_env(int(project["id"]), key, value)
    except ValueError as exc:
        return render(request, "error.html", title="環境変数を保存できません", detail=str(exc),
                      back=f"/projects/{project_id}/env")
    db.audit(user["username"], "set_project_env", f"{project['slug']}.{key}")
    # Fingerprint changes either way; recreating now is an explicit choice so a
    # running dev server is never dropped by a save alone (spec 06).
    if apply_now:
        workspace = db.get_default_project(int(project["user_id"]))
        if workspace and manager(request).status(workspace) == "running":
            settings = db.get_settings()
            try:
                manager(request).restart(workspace, settings, public_host(request, settings))
                provision_projects(request, workspace)
                db.audit(user["username"], "restart_for_env", workspace["container_name"])
            except Exception as exc:
                log.exception("env apply-now restart failed")
                return render(request, "error.html", title="再起動に失敗しました", detail=str(exc)[:800], back="/")
    return RedirectResponse(f"/projects/{project_id}/env", status_code=303)


@app.post("/projects/{project_id}/env/delete")
def project_env_delete(
    request: Request,
    project_id: int,
    key: str = Form(""),
    apply_now: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    user = require_user(request)
    project = owned_project(request, user, project_id)
    key = key.strip().upper()
    db.delete_project_env(int(project["id"]), key)
    db.audit(user["username"], "delete_project_env", f"{project['slug']}.{key}")
    if apply_now:
        workspace = db.get_default_project(int(project["user_id"]))
        if workspace and manager(request).status(workspace) == "running":
            settings = db.get_settings()
            try:
                manager(request).restart(workspace, settings, public_host(request, settings))
                provision_projects(request, workspace)
                db.audit(user["username"], "restart_for_env", workspace["container_name"])
            except Exception as exc:
                log.exception("env apply-now restart failed")
                return render(request, "error.html", title="再起動に失敗しました", detail=str(exc)[:800], back="/")
    return RedirectResponse(f"/projects/{project_id}/env", status_code=303)


@app.get("/projects/{project_id}/open")
def project_open(request: Request, project_id: int):
    user = require_user(request)
    project = owned_project(request, user, project_id)
    workspace = db.get_default_project(int(project["user_id"]))
    if not workspace:
        raise HTTPException(status_code=404)
    return open_project_session(
        request, user, workspace, manager(request).project_directory(project), project["name"]
    )


@app.post("/projects/{project_id}/archive")
def project_archive(request: Request, project_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    project = owned_project(request, user, project_id)
    workspace = db.get_default_project(int(project["user_id"]))
    try:
        db.archive_project(project_id)
    except ValueError as exc:
        return render(request, "error.html", title="アーカイブできません", detail=str(exc), back="/")
    # The archive gets substance: keep a git bundle (spec 03). A bundle
    # failure never blocks the archive itself.
    note = "（git バンドル保存済み）"
    if workspace and manager(request).status(workspace) == "running":
        try:
            data = manager(request).create_bundle(workspace, project)
            bundle_dir = cfg.DATA_DIR / "bundles" / str(project_id)
            bundle_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            bundle = bundle_dir / f"{project['slug']}-{stamp}.bundle"
            bundle.write_bytes(data)
            db.set_bundle_path(project_id, str(bundle))
        except (WorkspaceError, NotFound, DockerException, OSError) as exc:
            log.warning("bundle for %s failed: %s", project["slug"], exc)
            note = "（git バンドルは保存できませんでした）"
    db.audit(user["username"], "archive_project", project["slug"])
    return RedirectResponse(f"/?msg=プロジェクトをアーカイブしました{note}", status_code=303)


@app.get("/projects/{project_id}/bundle")
def project_bundle(request: Request, project_id: int):
    """Download the git bundle saved at archive time (spec 03).

    `git clone <file>.bundle` restores the full history anywhere.
    """
    user = require_user(request)
    project = owned_project(request, user, project_id)
    path = project["bundle_path"]
    if not path or not Path(path).is_file():
        return render(
            request,
            "error.html",
            title="バンドルがありません",
            detail="このプロジェクトのアーカイブ時に git バンドルが保存されていません。",
            back="/",
        )
    db.audit(user["username"], "download_bundle", project["slug"])
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=Path(path).name,
        headers={"Content-Disposition": f'attachment; filename="{Path(path).name}"'},
    )


@app.post("/projects/{project_id}/restore")
def project_restore(request: Request, project_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    project = owned_project(request, user, project_id)
    try:
        db.restore_project(project_id)
    except db.PortRangeError as exc:
        return render(request, "error.html", title="復元できません", detail=str(exc), back="/")
    workspace = db.get_default_project(int(project["user_id"]))
    if workspace and manager(request).status(workspace) == "running":
        # Ports may have moved while archived: rewrite .devhub.json + AGENTS.md.
        provision_projects(request, workspace)
    db.audit(user["username"], "restore_project", project["slug"])
    return RedirectResponse("/?msg=プロジェクトを復元しました", status_code=303)


@app.post("/projects/{project_id}/delete")
def project_delete(request: Request, project_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    project = owned_project(request, user, project_id)
    workspace = db.get_default_project(int(project["user_id"]))
    if workspace and manager(request).status(workspace) == "running":
        manager(request).remove_project_directory(workspace, project)
    try:
        db.delete_project_row(project_id)
    except ValueError as exc:
        return render(request, "error.html", title="削除できません", detail=str(exc), back="/")
    db.audit(user["username"], "delete_project", project["slug"])
    return RedirectResponse("/?msg=プロジェクトを削除しました", status_code=303)


@app.get("/projects/{project_id}/export")
def project_export(request: Request, project_id: int):
    """Stream the project directory as tar.gz (spec 01). Read-only, running only."""
    user = require_user(request)
    project = owned_project(request, user, project_id)
    workspace = db.get_default_project(int(project["user_id"]))
    if not workspace or manager(request).status(workspace) != "running":
        return render(
            request,
            "error.html",
            title="書き出せません",
            detail="プロジェクトの書き出しはコンテナの起動中だけです。",
            back="/",
        )
    try:
        stream = manager(request).export_archive(workspace, project)
    except (WorkspaceError, NotFound, DockerException) as exc:
        log.exception("export failed for %s", project["slug"])
        return render(request, "error.html", title="書き出しに失敗しました", detail=str(exc)[:800], back="/")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    filename = f"{project['slug']}-{stamp}.tar.gz"
    db.audit(user["username"], "export_project", project["slug"])
    return StreamingResponse(
        stream,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/projects/import")
def project_import(
    request: Request,
    file: UploadFile = File(None),
    name: str = Form(""),
    slug: str = Form(""),
    template_id: str = Form(""),
    csrf: str = Form(""),
):
    """Create a new project from an uploaded tar.gz or git bundle (spec 01, 03).

    Never overwrites an existing project: the slug is validated and allocated
    like any other create. A failed extraction rolls the project back.
    """
    check_csrf(request, csrf)
    user = require_user(request)
    slug = slug.strip().lower()
    name = name.strip() or slug
    if slug == "default" or not db.valid_slug(slug):
        return render(
            request,
            "error.html",
            title="プロジェクト名が不正です",
            detail="スラッグは3〜32文字の小文字英数字とハイフン(先頭と末尾は英数字)。`default` は予約済みです。",
            back="/",
        )
    if template_id not in request.app.state.templates_map:
        raise HTTPException(status_code=400, detail="unknown template")
    if file is None:
        return render(request, "error.html", title="復元できません", detail="tar.gz または .bundle ファイルを選択してください。", back="/")
    workspace = db.get_default_project(user["id"])
    if not workspace or manager(request).status(workspace) != "running":
        return render(
            request,
            "error.html",
            title="復元できません",
            detail="復元はコンテナの起動中だけです。先にワークスペースを起動してください。",
            back="/",
        )

    is_bundle = (file.filename or "").lower().endswith(".bundle")
    token = secrets.token_hex(8)
    # Scratch must stay on the portal's local fs: /data is a Windows bind
    # mount (drvfs), and a file written there is not reliably readable by a
    # second open in the same request — tarfile saw a 0-byte member.
    tmpdir = tempfile.mkdtemp(prefix="devhub-import-")
    spool = Path(tmpdir) / f"{token}{'bundle' if is_bundle else '.tar.gz'}"
    size = 0
    try:
        with spool.open("wb") as out:
            while chunk := file.file.read(1 << 20):
                size += len(chunk)
                if size > IMPORT_MAX_BYTES:
                    return render(
                        request,
                        "error.html",
                        title="復元できません",
                        detail=f"アップロードは {IMPORT_MAX_BYTES // (1024 * 1024)} MiB までです。",
                        back="/",
                    )
                out.write(chunk)
        if size == 0:
            return render(request, "error.html", title="復元できません", detail="空のファイルです。", back="/")
        try:
            project_id = db.create_project(
                user["id"],
                slug,
                name,
                template_id,
                port_count=preview_span(request.app.state.templates_map[template_id]),
            )
        except sqlite3.IntegrityError:
            return render(request, "error.html", title="作成できません", detail=f"スラッグ {slug} は既に使われています。", back="/")
        except db.PortRangeError as exc:
            return render(request, "error.html", title="ポートを確保できません", detail=str(exc), back="/")

        project = db.get_project(project_id)
        docker_manager = manager(request)
        try:
            docker_manager.provision_project(workspace, project)
            if is_bundle:
                # git clone creates the directory itself: drop the starter copy.
                docker_manager.remove_project_directory(workspace, project)
                docker_manager.import_bundle(workspace, project, spool)
            else:
                docker_manager.import_archive(workspace, project, spool)
            # The archive may carry an old .devhub.json: rewrite portal-owned
            # files so ports and AGENTS.md match this portal's allocation.
            docker_manager.provision_project(workspace, project)
            docker_manager.run_configure(workspace)
        except WorkspaceError as exc:
            log.warning("import failed for %s: %s", slug, exc)
            docker_manager.remove_project_directory(workspace, project)
            db.delete_project_row(project_id)
            return render(request, "error.html", title="復元に失敗しました", detail=str(exc)[:800], back="/")
        db.audit(user["username"], "import_project", slug)
        return RedirectResponse(f"/?msg=プロジェクト {slug} を復元しました", status_code=303)
    finally:
        spool.unlink(missing_ok=True)
        shutil.rmtree(tmpdir, ignore_errors=True)


# ------------------------------------------------------------------------ admin


@app.get("/admin", response_class=HTMLResponse)
def admin_root(request: Request):
    require_admin(request)
    return RedirectResponse("/admin/users", status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request):
    require_admin(request)
    stats = db.latest_container_stats()
    usage = {}
    for user in db.list_users():
        row = stats.get(f"devhub-ws-{user['username']}")
        usage[user["id"]] = row
    return render(
        request,
        "admin_users.html",
        users=db.list_users(),
        usage=usage,
        running_count=len(manager(request).running_workspaces()),
        running_limit=running_limit(db.get_settings()),
    )


@app.post("/admin/users")
def admin_create_user(
    request: Request,
    username: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    template_id: str = Form(...),
    is_admin: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    require_admin(request)
    username = username.strip().lower()
    if not auth.valid_username(username):
        return render(
            request,
            "error.html",
            title="ユーザー名が不正です",
            detail="3〜32文字の半角英数字とハイフン。先頭と末尾は英数字にしてください。",
            back="/admin/users",
        )
    if not auth.valid_password(password):
        return render(
            request,
            "error.html",
            title="パスワードが短すぎます",
            detail="10文字以上で設定してください。",
            back="/admin/users",
        )
    if template_id not in request.app.state.templates_map:
        raise HTTPException(status_code=400, detail="unknown template")
    try:
        db.create_user(
            username,
            display_name.strip(),
            password,
            bool(is_admin),
            template_id,
            port_count=preview_span(request.app.state.templates_map[template_id]),
        )
    except db.UsernameTakenError:
        return render(request, "error.html", title="作成できません", detail=f"{username} は既に存在します。", back="/admin/users")
    except sqlite3.IntegrityError:
        return render(
            request,
            "error.html",
            title="作成できません",
            detail="ユーザー情報の競合により作成できませんでした。もう一度お試しください。",
            back="/admin/users",
        )
    except db.PortRangeError as exc:
        return render(request, "error.html", title="ポートを確保できません", detail=str(exc), back="/admin/users")
    return RedirectResponse(f"/admin/users?msg={username} を作成しました", status_code=303)


@app.post("/admin/users/{user_id}/password")
def admin_reset_password(
    request: Request,
    user_id: int,
    password: str = Form(...),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    target = db.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404)
    if not auth.valid_password(password):
        return render(request, "error.html", title="パスワードが短すぎます", detail="10文字以上。", back="/admin/users")
    db.update_password(user_id, password)
    db.audit(
        admin["username"],
        "reset_password",
        f"target={target['username']} by={admin['username']}",
    )
    if int(user_id) == int(admin["id"]):
        request.session.clear()
        return RedirectResponse("/login?expired=1", status_code=303)
    msg = urllib.parse.quote("パスワードを更新しました。対象ユーザーは再ログインが必要です")
    return RedirectResponse(f"/admin/users?msg={msg}", status_code=303)


@app.post("/admin/users/{user_id}/template")
def admin_set_template(
    request: Request,
    user_id: int,
    template_id: str = Form(...),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    require_admin(request)
    if template_id not in request.app.state.templates_map:
        raise HTTPException(status_code=400, detail="unknown template")
    workspace = db.get_default_project(user_id)
    if workspace:
        manager(request).destroy_stack(workspace, keep_volume=True)
    db.set_user_template(user_id, template_id)
    if workspace:
        db.set_project_status(workspace["id"], "stopped")
    return RedirectResponse(
        "/admin/users?msg=テンプレートを変更しました。次回起動時に再作成されます",
        status_code=303,
    )


@app.post("/admin/users/{user_id}/limits")
def admin_set_limits(
    request: Request,
    user_id: int,
    mem_limit: str = Form(""),
    cpus: str = Form(""),
    pids: str = Form(""),
    csrf: str = Form(""),
):
    """Per-user resource caps (spec 07). Empty = follow the global default."""
    check_csrf(request, csrf)
    admin = require_admin(request)
    if db.get_user(user_id) is None:
        raise HTTPException(status_code=404)
    mem = mem_limit.strip().lower() or None
    if mem and not re.fullmatch(r"\d{1,6}(?:kb|mb|gb|k|m|g)?", mem):
        return render(request, "error.html", title="メモリ上限が不正です",
                      detail="例: 2560m / 3g (数字と単位 k,m,g)。", back="/admin/users")
    cpu_value: float | None = None
    if cpus.strip():
        try:
            cpu_value = float(cpus)
        except ValueError:
            return render(request, "error.html", title="CPU 上限が不正です", detail="数値で入力してください。", back="/admin/users")
        if not 0.1 <= cpu_value <= 64:
            return render(request, "error.html", title="CPU 上限が不正です", detail="0.1〜64 の範囲で入力してください。", back="/admin/users")
    pids_value: int | None = None
    if pids.strip():
        try:
            pids_value = int(pids)
        except ValueError:
            return render(request, "error.html", title="プロセス上限が不正です", detail="整数で入力してください。", back="/admin/users")
        if not 32 <= pids_value <= 1_000_000:
            return render(request, "error.html", title="プロセス上限が不正です", detail="32〜1000000 の範囲で入力してください。", back="/admin/users")
    db.set_user_limits(user_id, mem, cpu_value, pids_value)
    db.audit(admin["username"], "set_user_limits",
             f"user {user_id}: mem={mem or 'global'} cpus={cpu_value if cpu_value is not None else 'global'} pids={pids_value if pids_value is not None else 'global'}")
    return RedirectResponse(
        "/admin/users?msg=上限を変更しました。次回起動時に再作成されます",
        status_code=303,
    )


@app.post("/admin/users/{user_id}/start")
def admin_start(request: Request, user_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    workspace = db.get_default_project(user_id)
    if not workspace:
        raise HTTPException(status_code=404)
    settings = db.get_settings()
    blocked = capacity_block(request, workspace, settings)
    if blocked:
        db.audit(admin["username"], "start_blocked", f"limit {running_limit(settings)}")
        return render(
            request,
            "error.html",
            title="これ以上起動できません",
            detail=blocked,
            back="/admin/users",
        )
    try:
        manager(request).start(workspace, settings, public_host(request, settings))
    except Exception as exc:
        log.exception("admin start failed")
        return render(request, "error.html", title="起動に失敗しました", detail=str(exc)[:800], back="/admin/users")
    provision_projects(request, workspace)
    db.set_project_status(workspace["id"], "running")
    db.touch_project(workspace["id"])
    db.audit(admin["username"], "admin_workspace_start", str(user_id))
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/stop")
def admin_stop(request: Request, user_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    workspace = db.get_default_project(user_id)
    if not workspace:
        raise HTTPException(status_code=404)
    manager(request).stop(workspace)
    db.set_project_status(workspace["id"], "stopped")
    db.audit(admin["username"], "admin_workspace_stop", str(user_id))
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/delete")
def admin_delete_user(
    request: Request,
    user_id: int,
    delete_data: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    if admin["id"] == user_id:
        return render(request, "error.html", title="削除できません", detail="自分自身は削除できません。", back="/admin/users")
    user = db.get_user(user_id)
    workspace = db.get_default_project(user_id)
    if workspace:
        manager(request).destroy_stack(workspace, keep_volume=not bool(delete_data))
    db.delete_user(user_id)
    db.audit(admin["username"], "delete_user", user["username"] if user else str(user_id))
    return RedirectResponse("/admin/users?msg=ユーザーを削除しました", status_code=303)


@app.get("/admin/published", response_class=HTMLResponse)
def admin_published(request: Request, only: str = ""):
    """Cross-user list of published Web/API preview URLs and probe status."""
    require_admin(request)
    cards = published_cards(request)
    total_projects = len(cards)
    total_urls = sum(len(card["previews"]) for card in cards)
    live_urls = sum(card["live_count"] for card in cards)
    only_live = only == "live"
    if only_live:
        cards = [card for card in cards if card["live_count"]]
    return render(
        request,
        "admin_published.html",
        cards=cards,
        total_projects=total_projects,
        total_urls=total_urls,
        live_urls=live_urls,
        only_live=only_live,
    )


@app.get("/admin/audit", response_class=HTMLResponse)
def admin_audit(
    request: Request,
    actor: str = "",
    action: str = "",
    q: str = "",
    before: int = 0,
):
    """Audit log browser: filters + keyset pagination (spec 04)."""
    require_admin(request)
    rows = db.list_audit(
        actor=actor.strip() or None,
        action=action.strip() or None,
        q=q.strip() or None,
        before=before or None,
    )
    has_next = len(rows) > 200
    rows = rows[:200]
    actors, actions = db.audit_filter_values()
    return render(
        request,
        "admin_audit.html",
        rows=rows,
        has_next=has_next,
        actors=actors,
        actions=actions,
        f_actor=actor,
        f_action=action,
        f_q=q,
    )


@app.get("/admin/settings", response_class=HTMLResponse)
def admin_settings(request: Request):
    require_admin(request)
    settings = dict(db.get_settings())
    secret_set = bool(settings.get("notify_webhook_secret"))
    settings["notify_webhook_secret"] = ""
    models, default_model = llm_config.resolve_models(settings)
    return render(
        request,
        "admin_settings.html",
        settings=settings,
        llm_models=models,
        llm_default_model=default_model,
        webhook_secret_set=secret_set,
    )


def _template_rows(request: Request) -> list[dict]:
    """Templates for the admin table: merged map + origin + usage."""
    db_specs = db.list_template_specs()
    disk_ids = _disk_template_ids()
    rows = []
    for template_id, template in sorted(request.app.state.templates_map.items()):
        rows.append(
            {
                "id": template_id,
                "name": template.get("name", template_id),
                "description": template.get("description", ""),
                "image": template.get("image", ""),
                "ports": template.get("ports", []),
                "sidecars": template.get("sidecars", []),
                "env": template.get("env", {}),
                "env_count": len(template.get("env") or {}),
                "sidecar_count": len(template.get("sidecars") or []),
                "span": preview_span(template),
                "usage": db.template_usage(template_id),
                "in_db": template_id in db_specs,
                "on_disk": template_id in disk_ids,
                "updated_at": db_specs.get(template_id, {}).get("_updated_at", ""),
            }
        )
    return rows


def _disk_template_ids() -> set[str]:
    if not cfg.TEMPLATES_DIR.exists():
        return set()
    return {p.parent.name for p in cfg.TEMPLATES_DIR.glob("*/template.json")}


@app.get("/admin/templates", response_class=HTMLResponse)
def admin_templates(request: Request, editing: str = ""):
    require_admin(request)
    creating = editing == "new"
    template = None
    if creating:
        template = {
            "id": "", "name": "", "description": "", "image": "",
            "ports": [{"name": "OpenCode", "container": 4096, "offset": 0},
                      {"name": "Web", "container": 5173, "offset": 1}],
            "sidecars": [],
            "env": {},
        }
    elif editing:
        template = request.app.state.templates_map.get(editing)
    env_text = json.dumps(
        (template or {}).get("env", {}) or {}, ensure_ascii=False, indent=2
    )
    return render(
        request,
        "admin_templates.html",
        template_rows=_template_rows(request),
        editing=template,
        creating=creating,
        env_text=env_text,
        stride=cfg.WORKSPACE_SLOT_STRIDE,
    )


@app.post("/admin/templates")
def admin_save_template(
    request: Request,
    template_id: str = Form(...),
    name: str = Form(""),
    description: str = Form(""),
    image: str = Form(""),
    ports_name: list[str] = Form(default=[]),
    ports_container: list[str] = Form(default=[]),
    ports_offset: list[str] = Form(default=[]),
    sidecars_json: str = Form(""),
    env_json: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    template_id = template_id.strip().lower()

    def fail(errors: list[str]):
        return render(
            request,
            "admin_templates.html",
            template_rows=_template_rows(request),
            editing={
                "id": template_id,
                "name": name,
                "description": description,
                "image": image,
                "ports": [
                    {"name": n, "container": c, "offset": o}
                    for n, c, o in zip(ports_name, ports_container, ports_offset)
                ],
                "sidecars": [],
                "env": {},
            },
            form_errors=errors,
            sidecars_raw=sidecars_json,
            env_raw=env_json,
            stride=cfg.WORKSPACE_SLOT_STRIDE,
            back=True,
        )

    sidecars: list = []
    if sidecars_json.strip():
        try:
            sidecars = json.loads(sidecars_json)
        except json.JSONDecodeError as exc:
            return fail([f"sidecars JSON が不正です: {exc}"])
        if not isinstance(sidecars, list):
            return fail(["sidecars は JSON 配列である必要があります"])

    env: dict = {}
    if env_json.strip():
        try:
            parsed_env = json.loads(env_json)
        except json.JSONDecodeError as exc:
            return fail([f"env_json が JSON として不正です: {exc}"])
        if not isinstance(parsed_env, dict):
            return fail(["env は JSON object である必要があります"])
        env = parsed_env

    ports = [
        {"name": n.strip(), "container": c.strip(), "offset": o.strip()}
        for n, c, o in zip(ports_name, ports_container, ports_offset)
        if n.strip() or c.strip() or o.strip()
    ]
    # Preserve unknown top-level keys from the existing definition (file or DB).
    existing = copy.deepcopy(request.app.state.templates_map.get(template_id, {}))
    for key in list(existing.keys()):
        if key.startswith("_"):
            existing.pop(key, None)
    spec = existing
    spec.update(
        {
            "id": template_id,
            "name": name.strip() or template_id,
            "description": description.strip(),
            "image": image.strip(),
            "ports": ports,
            "sidecars": sidecars,
            "env": env,
        }
    )
    errors = validate_spec(spec)
    if errors:
        return fail(errors)
    for port in spec["ports"]:
        port["container"] = int(port["container"])
        port["offset"] = int(port["offset"])

    db.upsert_template_spec(template_id, spec)
    db.audit(
        admin["username"],
        "save_template",
        f"{template_id} (ports={len(ports)}, env={len(env)})",
    )
    reload_templates(request.app)
    return RedirectResponse(
        "/admin/templates?msg=テンプレートを保存しました。次回起動時に再作成されます",
        status_code=303,
    )


@app.post("/admin/templates/{template_id}/delete")
def admin_delete_template(request: Request, template_id: str, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    usage = db.template_usage(template_id)
    if usage:
        return RedirectResponse(
            f"/admin/templates?msg={template_id} は {usage} プロジェクトで使用中のため削除できません",
            status_code=303,
        )
    if not db.list_template_specs().get(template_id):
        return RedirectResponse(
            f"/admin/templates?msg={template_id} はファイル由来です (DB 上書きはありません)",
            status_code=303,
        )
    db.delete_template_spec(template_id)
    db.audit(admin["username"], "delete_template", template_id)
    reload_templates(request.app)
    return RedirectResponse(
        "/admin/templates?msg=DB 上の定義を削除しました。ファイル由来の定義に戻る場合はそのまま復活します",
        status_code=303,
    )


def _render_admin_skills(
    request: Request,
    *,
    editing=None,
    creating: bool = False,
    form_error: str = "",
    form: dict | None = None,
):
    if form is None:
        form = {
            "slug": editing["slug"] if editing else "",
            "name": editing["name"] if editing else "",
            "description": editing["description"] if editing else "",
            "body": editing["body"] if editing else "",
        }
    return render(
        request,
        "admin_skills.html",
        skill_rows=db.list_skills(),
        editing=editing,
        creating=creating,
        form_error=form_error,
        form=form,
        skill_files=db.list_skill_files(int(editing["id"])) if editing else [],
    )


@app.get("/admin/skills", response_class=HTMLResponse)
def admin_skills(request: Request, editing: str = ""):
    require_admin(request)
    creating = editing == "new"
    row = None
    if editing and not creating:
        try:
            skill_id = int(editing)
        except ValueError:
            raise HTTPException(status_code=404)
        row = db.get_skill(skill_id)
        if row is None:
            raise HTTPException(status_code=404)
    return _render_admin_skills(request, editing=row, creating=creating)


@app.post("/admin/skills")
def admin_skills_save(
    request: Request,
    skill_id: str = Form(""),
    slug: str = Form(""),
    name: str = Form(""),
    description: str = Form(""),
    body: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    form = {
        "slug": slug,
        "name": name,
        "description": description,
        "body": body,
    }
    existing = None
    if skill_id.strip():
        try:
            existing_id = int(skill_id.strip())
        except ValueError:
            raise HTTPException(status_code=404)
        existing = db.get_skill(existing_id)
        if existing is None:
            raise HTTPException(status_code=404)
        form["slug"] = existing["slug"]
    try:
        if existing is None:
            slug_value = skills.validate_skill_id(slug)
        else:
            slug_value = existing["slug"]
        name_value, description_value = skills.validate_metadata(name, description)
        body_value = skills.validate_body(body)
    except skills.SkillValidationError as exc:
        return _render_admin_skills(
            request,
            editing=existing,
            creating=existing is None,
            form_error=str(exc),
            form=form,
        )

    if existing is None:
        try:
            db.create_skill(slug_value, name_value, description_value, body_value)
        except sqlite3.IntegrityError:
            return _render_admin_skills(
                request,
                creating=True,
                form_error=f"スキル ID {slug_value} は既に使われています",
                form=form,
            )
        action = "skill_create"
        msg_text = f"スキル {slug_value} を追加しました"
    else:
        db.update_skill(
            int(existing["id"]), name_value, description_value, body_value
        )
        action = "skill_update"
        msg_text = f"スキル {slug_value} を保存しました"
    db.audit(admin["username"], action, slug_value)
    sync_all_users_skills(request.app)
    return RedirectResponse(
        f"/admin/skills?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.post("/admin/skills/import")
def admin_skills_import(
    request: Request,
    file: UploadFile = File(None),
    slug: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    if file is None:
        return RedirectResponse(
            "/admin/skills?msg=ZIP ファイルを選択してください", status_code=303
        )
    data = file.file.read(skills.MAX_ARCHIVE_BYTES + 1)
    try:
        if not data:
            raise skills.SkillValidationError("ZIP ファイルが空です")
        if len(data) > skills.MAX_ARCHIVE_BYTES:
            raise skills.SkillValidationError(
                f"ZIP は {skills.MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB 以内にしてください"
            )
        parsed = skills.parse_skill_archive(data)
        slug_value = (
            skills.validate_skill_id(slug)
            if slug.strip()
            else skills.validate_skill_id(parsed["slug_hint"])
        )
    except skills.SkillValidationError as exc:
        return _render_admin_skills(request, form_error=str(exc))

    existing = db.get_skill_by_slug(slug_value)
    if existing is None:
        db.create_skill(
            slug_value,
            parsed["name"],
            parsed["description"],
            parsed["body"],
            files=parsed["files"],
        )
        action = "skill_import_create"
        msg_text = f"スキル {slug_value} を ZIP から追加しました"
    else:
        db.update_skill(
            int(existing["id"]),
            parsed["name"],
            parsed["description"],
            parsed["body"],
            files=parsed["files"],
            replace_files=True,
        )
        action = "skill_import_update"
        msg_text = f"スキル {slug_value} を ZIP の内容で更新しました"
    db.audit(admin["username"], action, f"{slug_value} files={len(parsed['files'])}")
    sync_all_users_skills(request.app)
    return RedirectResponse(
        f"/admin/skills?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.post("/admin/skills/{skill_id}/delete")
def admin_skills_delete(request: Request, skill_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    row = db.get_skill(skill_id)
    if row is None:
        raise HTTPException(status_code=404)
    db.delete_skill(skill_id)
    db.audit(admin["username"], "skill_delete", row["slug"])
    sync_all_users_skills(request.app)
    msg_text = f"スキル {row['slug']} を削除しました"
    return RedirectResponse(
        f"/admin/skills?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.get("/admin/resources", response_class=HTMLResponse)
def admin_resources(request: Request):
    """Live usage of every managed container plus 24h peaks (spec 07)."""
    require_admin(request)
    latest = db.latest_container_stats()
    peaks = db.container_peaks()
    rows = []
    for name, row in sorted(latest.items()):
        peak_cpu, peak_mem = peaks.get(name, (0.0, 0))
        started = ""
        uptime = ""
        try:
            container = manager(request).client.containers.get(name)
            started = (container.attrs.get("State") or {}).get("StartedAt") or ""
            if started:
                started_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
                delta = datetime.now(timezone.utc) - started_dt
                hours = int(delta.total_seconds() // 3600)
                uptime = f"{hours}時間" if hours >= 1 else f"{int(delta.total_seconds() // 60)}分"
        except Exception:
            pass
        rows.append(
            {
                "container": name,
                "sampled_at": row["sampled_at"],
                "cpu": row["cpu_percent"] or 0.0,
                "mem_used": row["mem_used"] or 0,
                "mem_limit": row["mem_limit"] or 0,
                "pids": row["pids"] or 0,
                "peak_cpu": peak_cpu,
                "peak_mem": peak_mem,
                "uptime": uptime,
                "spark": db.container_cpu_spark(name),
            }
        )
    health_snapshot = health.build_health(
        manager(request),
        request.app.state.templates_map,
        getattr(request.app.state, "template_errors", []),
        db.get_settings(),
        getattr(request.app.state, "started_at", None),
    )
    return render(
        request,
        "admin_resources.html",
        resource_rows=rows,
        health=health_snapshot,
    )


def _is_float_in(raw: str, low: float, high: float) -> bool:
    try:
        return low <= float(raw) <= high
    except (TypeError, ValueError):
        return False


def _is_int_in(raw: str, low: int, high: int) -> bool:
    try:
        return low <= int(raw) <= high
    except (TypeError, ValueError):
        return False


@app.post("/admin/settings")
async def admin_save_settings(request: Request):
    form = await request.form()

    def text(name: str, default: str = "") -> str:
        if name not in form:
            return default
        value = form.get(name)
        return default if value is None else str(value)

    csrf = text("csrf")
    public_host = text("public_host")
    idle_minutes = text("idle_minutes", "60")
    max_running_workspaces = text("max_running_workspaces", "8")
    llm_base_url = text("llm_base_url")
    llm_model_id = text("llm_model_id", "coder")
    llm_model_name = text("llm_model_name")
    llm_api_key = text("llm_api_key")
    llm_context = text("llm_context", "32768")
    llm_output = text("llm_output", "8192")
    llm_provider_name = text("llm_provider_name", "Local LLM")
    llm_tools = text("llm_tools", "true")
    llm_reasoning = text("llm_reasoning", "false")
    llm_reasoning_efforts = text("llm_reasoning_efforts")
    llm_vision = text("llm_vision", "false")
    llm_local_only = text("llm_local_only", "true")
    notify_webhook_url = text("notify_webhook_url")
    notify_webhook_secret = text("notify_webhook_secret")
    notify_webhook_secret_clear = text("notify_webhook_secret_clear")
    notify_events = (
        ",".join(str(v) for v in form.getlist("notify_events"))
        if "notify_events" in form
        else ""
    )
    disk_warn_percent = text("disk_warn_percent")
    disk_critical_free_mb = text("disk_critical_free_mb")
    backup_stale_hours = text("backup_stale_hours")
    workspace_memory = text("workspace_memory")
    workspace_cpus = text("workspace_cpus")
    workspace_pids = text("workspace_pids")
    restart_running = text("restart_running")

    check_csrf(request, csrf)
    admin = require_admin(request)
    public_host_value = public_host.strip()
    if public_host_value and not HOST_RE.match(public_host_value):
        return render(
            request,
            "error.html",
            title="公開ホストを設定できませんでした",
            detail="ホスト名またはIPアドレスのみ入力してください（http:// 、ポート、パスは不要）。",
            back="/admin/settings",
        )
    url_value, url_error = notifier.validate_webhook_url(notify_webhook_url)
    if url_value is None:
        return render(
            request,
            "error.html",
            title="Webhook URL を設定できませんでした",
            detail=url_error,
            back="/admin/settings",
        )
    existing_settings = db.get_settings()
    if "llm_base_url" not in form:
        llm_base_url = existing_settings.get("llm_base_url", "")
    if "llm_api_key" not in form:
        llm_api_key = existing_settings.get("llm_api_key", "")
    if "llm_provider_name" not in form:
        llm_provider_name = existing_settings.get("llm_provider_name", "Local LLM")
    if "llm_local_only" not in form:
        llm_local_only = existing_settings.get("llm_local_only", "true")
    existing_models, existing_default = llm_config.resolve_models(existing_settings)
    if "llm_model_row_id" in form:
        models, model_error = llm_config.parse_model_rows(
            [str(v) for v in form.getlist("llm_model_row_id")],
            [str(v) for v in form.getlist("llm_model_row_name")],
            [str(v) for v in form.getlist("llm_model_row_context")],
            [str(v) for v in form.getlist("llm_model_row_output")],
            [str(v) for v in form.getlist("llm_model_row_tools")],
            [str(v) for v in form.getlist("llm_model_row_reasoning")],
            [str(v) for v in form.getlist("llm_model_row_vision")],
            [str(v) for v in form.getlist("llm_model_row_reasoning_efforts")],
        )
        if model_error:
            return render(
                request,
                "error.html",
                title="モデル設定を保存できませんでした",
                detail=model_error,
                back="/admin/settings",
            )
        requested_default = text("llm_default_model").strip()
        default_model_id = (
            requested_default
            if any(model["id"] == requested_default for model in models)
            else models[0]["id"]
        )
    elif "llm_model_id" in form and not form.get("llm_models_present"):
        # Older clients posted the single-model fields directly.
        candidate = dict(existing_settings)
        candidate.update(
            {
                "llm_model_id": llm_model_id,
                "llm_model_name": llm_model_name,
                "llm_context": llm_context,
                "llm_output": llm_output,
                "llm_tools": llm_tools,
                "llm_reasoning": llm_reasoning,
                "llm_vision": llm_vision,
            }
        )
        if "llm_reasoning_efforts" in form:
            candidate["llm_reasoning_efforts"] = llm_reasoning_efforts
        model = llm_config.normalize_model(llm_config.legacy_model(candidate))
        if model is None:
            models, default_model_id = existing_models, existing_default
        else:
            models, default_model_id = [model], model["id"]
    else:
        # Partial POSTs without the model table keep the configured models.
        models, default_model_id = existing_models, existing_default
    default_model = next(model for model in models if model["id"] == default_model_id)
    if "llm_model_discovery" in form:
        discovery = text("llm_model_discovery").strip().lower()
        if discovery not in llm_config.DISCOVERY_FORMATS:
            discovery = llm_config.resolve_discovery(existing_settings)
    else:
        discovery = llm_config.resolve_discovery(existing_settings)
    existing_secret = existing_settings.get("notify_webhook_secret", "")
    if notify_webhook_secret_clear.strip().lower() in {"1", "true", "on", "yes"}:
        secret_value = ""
    elif notify_webhook_secret.strip():
        candidate_secret = notify_webhook_secret.strip()
        if not 1 <= len(candidate_secret) <= 512:
            return render(
                request,
                "error.html",
                title="Webhook 署名秘密を設定できませんでした",
                detail="署名秘密は 1〜512 文字で入力してください。",
                back="/admin/settings",
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate_secret):
            return render(
                request,
                "error.html",
                title="Webhook 署名秘密を設定できませんでした",
                detail="署名秘密に制御文字は使えません。",
                back="/admin/settings",
            )
        secret_value = candidate_secret
    else:
        secret_value = existing_secret

    current_monitoring = health.parse_monitoring_settings(existing_settings)
    monitoring_values: dict[str, str] = {}
    for key, raw in (
        ("disk_warn_percent", disk_warn_percent),
        ("disk_critical_free_mb", disk_critical_free_mb),
        ("backup_stale_hours", backup_stale_hours),
    ):
        if not (raw or "").strip():
            monitoring_values[key] = str(current_monitoring[key])
            continue
        value, error = health.validate_monitoring_value(key, raw)
        if error:
            return render(
                request,
                "error.html",
                title="監視設定を保存できませんでした",
                detail=error,
                back="/admin/settings",
            )
        monitoring_values[key] = str(value)
    try:
        idle = max(0, int(idle_minutes))
    except ValueError:
        idle = 60
    try:
        max_running = max(0, int(max_running_workspaces))
    except ValueError:
        max_running = cfg.MAX_RUNNING_WORKSPACES
    values = {
        "public_host": public_host_value,
        "idle_minutes": str(idle),
        "max_running_workspaces": str(max_running),
        "llm_base_url": llm_base_url.strip(),
        "llm_models": llm_config.models_env_json(models),
        "llm_model_discovery": discovery,
        "llm_model_id": default_model_id,
        "llm_model_name": default_model["name"],
        "llm_api_key": llm_api_key.strip(),
        "llm_context": str(default_model["context"]),
        "llm_output": str(default_model["output"]),
        "llm_provider_name": llm_provider_name.strip() or "Local LLM",
        "llm_tools": "true" if default_model["tools"] else "false",
        "llm_reasoning": "true" if default_model["reasoning"] else "false",
        "llm_reasoning_efforts": ",".join(default_model["reasoning_efforts"]),
        "llm_vision": "true" if default_model["vision"] else "false",
        "llm_local_only": "true" if llm_local_only in {"true", "on", "1"} else "false",
        "notify_webhook_url": url_value,
        "notify_webhook_secret": secret_value,
        "notify_events": ",".join(
            sorted({e.strip() for e in notify_events.split(",") if e.strip() in NOTIFY_EVENTS})
        ),
        **monitoring_values,
        "workspace_memory": (
            workspace_memory.strip().lower()
            if re.fullmatch(r"\d{1,6}(?:kb|mb|gb|k|m|g)?", workspace_memory.strip().lower())
            else cfg.WORKSPACE_MEMORY
        ),
        "workspace_cpus": (
            str(float(workspace_cpus))
            if _is_float_in(workspace_cpus, 0.1, 64)
            else str(cfg.WORKSPACE_CPUS)
        ),
        "workspace_pids": (
            str(int(workspace_pids))
            if _is_int_in(workspace_pids, 32, 1_000_000)
            else str(cfg.WORKSPACE_PIDS)
        ),
    }
    db.save_settings(values)
    enabled_events = set(values["notify_events"].split(",")) if values["notify_events"] else set()
    for event_name in NOTIFY_EVENTS - enabled_events:
        try:
            db.delete_notify_deliveries_by_event(event_name)
        except Exception:
            log.exception("could not purge pending notifications for %s", event_name)
    db.audit(admin["username"], "save_settings")
    if restart_running:
        settings = db.get_settings()
        host = public_host_info(request, settings)[0]
        failures = []
        for workspace in db.list_projects():
            if workspace["slug"] != "default":
                continue
            if manager(request).status(workspace) == "running":
                try:
                    manager(request).restart(workspace, settings, host)
                    provision_projects(request, workspace)
                except Exception as exc:
                    failures.append(f"{workspace['container_name']}: {exc}")
        if failures:
            return render(
                request,
                "error.html",
                title="設定は保存しましたが、一部の再作成に失敗しました",
                detail="\n".join(failures)[:1200],
                back="/admin/settings",
            )
    return RedirectResponse("/admin/settings?msg=設定を保存しました", status_code=303)


@app.post("/admin/settings/webhook-test")
def admin_test_webhook(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    settings = db.get_settings()
    url = (settings.get("notify_webhook_url") or "").strip()
    if not url:
        return render(
            request,
            "error.html",
            title="テスト送信できません",
            detail="Webhook URL を保存してからテスト送信してください。",
            back="/admin/settings",
        )
    secret = settings.get("notify_webhook_secret") or ""
    ok, error = notifier.send_webhook(
        url,
        secret,
        "test",
        "DevHub: Webhook テスト通知",
        f"test:{int(time.time())}",
        timeout=5,
    )
    if ok:
        db.audit(admin["username"], "test_webhook", "ok")
        msg_text = "テスト通知を送信しました"
    else:
        db.audit(admin["username"], "test_webhook", f"failed {error}")
        msg_text = f"テスト通知の送信に失敗しました: {error}"
    return RedirectResponse(
        f"/admin/settings?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.get("/admin/notifications", response_class=HTMLResponse)
def admin_notifications(request: Request, status: str = ""):
    require_admin(request)
    status_filter = status if status in {"pending", "sent", "dead"} else ""
    rows = db.list_notify_deliveries(
        limit=100, status=status_filter or None
    )
    return render(
        request,
        "admin_notifications.html",
        deliveries=rows,
        status_filter=status_filter,
        events=sorted(NOTIFY_EVENTS),
    )


@app.post("/admin/notifications/retry")
def admin_retry_notification(
    request: Request,
    key: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    key = key.strip()
    if key and db.retry_notify_delivery(key):
        db.audit(admin["username"], "retry_notification", key[:200])
        msg_text = "通知の再送を予約しました (次の60秒パスで送信されます)"
    else:
        msg_text = "再送対象が見つかりませんでした"
    return RedirectResponse(
        f"/admin/notifications?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


def _backup_views() -> list[dict]:
    views = []
    rows = list(db.list_backup_runs(limit=50))
    for row in rows:
        entry = dict(row)
        stamp = row["stamp"]
        directory = None
        manifest = None
        items: list[dict] = []
        volumes: list[dict] = []
        manifest_error = ""
        if backups.validate_stamp(stamp):
            directory = backups.backup_dir_for_stamp(stamp)
            manifest_path = directory / "manifest.json"
            if manifest_path.is_file():
                try:
                    parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    parsed = None
                    manifest_error = "manifest.json を読めません"
                if isinstance(parsed, dict):
                    manifest = parsed
                    raw_volumes = parsed.get("volumes")
                    if isinstance(raw_volumes, list):
                        volumes = [v for v in raw_volumes if isinstance(v, dict)]
                    raw_items = parsed.get("items")
                    if isinstance(raw_items, list):
                        for item in raw_items:
                            if not isinstance(item, dict):
                                continue
                            rel = item.get("path")
                            target = (
                                backups.safe_backup_path(directory, rel)
                                if isinstance(rel, str)
                                else None
                            )
                            items.append(
                                {
                                    "path": rel if isinstance(rel, str) else "",
                                    "size": item.get("size", 0),
                                    "exists": bool(target and target.is_file()),
                                }
                            )
        entry.update(
            {
                "directory_exists": bool(directory and directory.is_dir()),
                "manifest": manifest,
                "manifest_error": manifest_error,
                "items": items,
                "volumes": volumes,
            }
        )
        views.append(entry)
    return views


def _backup_summary() -> dict:
    settings = db.get_settings()
    last_ok = db.last_successful_backup()
    latest = db.latest_backup_run()
    enabled = str(settings.get("backup_enabled", "true")).strip().lower() in {
        "true",
        "1",
        "on",
        "yes",
    }
    return {
        "enabled": enabled,
        "interval_hours": settings.get("backup_interval_hours", "24"),
        "keep": settings.get("backup_keep", "7"),
        "last_ok_at": last_ok["finished_at"] if last_ok else None,
        "last_size": last_ok["size_bytes"] if last_ok else None,
        "latest_status": latest["status"] if latest else None,
    }


@app.get("/admin/backups", response_class=HTMLResponse)
def admin_backups(request: Request):
    require_admin(request)
    lock = getattr(request.app.state, "backup_lock", None)
    return render(
        request,
        "admin_backups.html",
        backup_views=_backup_views(),
        backup_summary=_backup_summary(),
        backup_running=bool(lock and lock.locked()),
    )


@app.post("/admin/backups")
async def admin_backups_run(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    lock = getattr(request.app.state, "backup_lock", None)
    if lock is None:
        lock = threading.Lock()
        request.app.state.backup_lock = lock
    # _run_backup_safe acquires the same lock inside the worker thread.
    if lock.locked():
        msg_text = "バックアップは既に実行中です"
        return RedirectResponse(
            f"/admin/backups?msg={urllib.parse.quote(msg_text)}", status_code=303
        )
    app_obj = request.app
    db.audit(admin["username"], "backup_start", "manual")
    asyncio.create_task(asyncio.to_thread(_run_backup_safe, app_obj, "manual"))
    msg_text = "バックアップを開始しました。結果は一覧で確認してください"
    return RedirectResponse(
        f"/admin/backups?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.post("/admin/backups/settings")
def admin_backup_settings(
    request: Request,
    backup_enabled: str = Form(""),
    backup_interval_hours: str = Form(""),
    backup_keep: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    values, error = backups.validate_backup_settings(
        backup_enabled, backup_interval_hours, backup_keep
    )
    if error or values is None:
        return render(
            request,
            "error.html",
            title="バックアップ設定を保存できませんでした",
            detail=error or "入力が不正です",
            back="/admin/backups",
        )
    db.save_settings(values)
    db.audit(
        admin["username"],
        "save_backup_settings",
        f"enabled={values['backup_enabled']} interval={values['backup_interval_hours']} keep={values['backup_keep']}",
    )
    return RedirectResponse(
        f"/admin/backups?msg={urllib.parse.quote('バックアップ設定を保存しました')}",
        status_code=303,
    )


@app.post("/admin/backups/{stamp}/delete")
def admin_backup_delete(request: Request, stamp: str, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    if not backups.validate_stamp(stamp):
        raise HTTPException(status_code=404)
    directory = backups.backup_dir_for_stamp(stamp)
    existed = directory.is_dir()
    if existed:
        shutil.rmtree(directory, ignore_errors=True)
    db.delete_backup_run(stamp)
    db.audit(admin["username"], "delete_backup", stamp)
    msg_text = "バックアップを削除しました" if existed else "対象のバックアップは存在しませんでした"
    return RedirectResponse(
        f"/admin/backups?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.post("/admin/backups/{stamp}/restore/volume")
def admin_restore_volume(
    request: Request,
    stamp: str,
    volume: str = Form(""),
    confirm: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    if not confirm:
        return render(
            request,
            "error.html",
            title="復元できません",
            detail="確認チェックボックスを入れてください。",
            back="/admin/backups",
        )
    if not backups.validate_stamp(stamp) or not backups.validate_volume_name(volume):
        raise HTTPException(status_code=404)
    try:
        _directory, manifest = backups.load_verified_manifest(stamp)
    except backups.BackupError as exc:
        return render(
            request, "error.html", title="復元できません", detail=str(exc), back="/admin/backups"
        )
    meta = next(
        (
            entry
            for entry in manifest.get("volumes", [])
            if isinstance(entry, dict) and entry.get("volume") == volume
        ),
        None,
    )
    if meta is None:
        return render(
            request,
            "error.html",
            title="復元できません",
            detail="このバックアップに指定の volume は含まれていません。",
            back="/admin/backups",
        )
    labels = backups.volume_labels(meta)
    container_name = labels.get("devhub.workspace")
    if container_name:
        for project in db.list_projects():
            if project["slug"] != "default" or project["container_name"] != container_name:
                continue
            try:
                if manager(request).status(project) == "running":
                    return render(
                        request,
                        "error.html",
                        title="復元できません",
                        detail="先に該当ユーザーのワークスペースを停止してください。",
                        back="/admin/backups",
                    )
            except Exception:
                pass
    try:
        backups.restore_volume(request.app, stamp, volume)
    except Exception as exc:
        log.warning("volume restore failed for %s: %s", stamp, str(exc)[:200])
        db.audit(
            admin["username"],
            "restore_volume_failed",
            f"stamp={stamp} volume={volume} {str(exc)[:200]}",
        )
        return render(
            request,
            "error.html",
            title="volume の復元に失敗しました",
            detail=str(exc)[:500],
            back="/admin/backups",
        )
    db.audit(admin["username"], "restore_volume", f"stamp={stamp} volume={volume}")
    msg_text = f"volume {volume} を復元しました"
    return RedirectResponse(
        f"/admin/backups?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.post("/admin/backups/{stamp}/restore/portal-db")
def admin_restore_portal_db(
    request: Request,
    stamp: str,
    confirm_stamp: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    if not backups.validate_stamp(stamp):
        raise HTTPException(status_code=404)
    if confirm_stamp.strip() != stamp:
        return render(
            request,
            "error.html",
            title="ポータル DB を復元できません",
            detail="確認文字列が stamp と一致しません。",
            back="/admin/backups",
        )
    lock = getattr(request.app.state, "backup_lock", None)
    if lock is None:
        lock = threading.Lock()
        request.app.state.backup_lock = lock
    if not lock.acquire(blocking=False):
        return render(
            request,
            "error.html",
            title="ポータル DB を復元できません",
            detail="バックアップまたは復元が実行中です。完了後に再試行してください。",
            back="/admin/backups",
        )
    try:
        backups.restore_portal_db(request.app, stamp, reload_templates)
    except Exception as exc:
        log.warning("portal db restore failed for %s: %s", stamp, str(exc)[:200])
        return render(
            request,
            "error.html",
            title="ポータル DB の復元に失敗しました",
            detail=str(exc)[:500],
            back="/admin/backups",
        )
    finally:
        lock.release()
    msg_text = "ポータル DB を復元しました"
    return RedirectResponse(
        f"/admin/backups?msg={urllib.parse.quote(msg_text)}", status_code=303
    )


@app.get("/admin/backups/{stamp}/file/{path:path}")
def admin_backup_file(request: Request, stamp: str, path: str):
    require_admin(request)
    if not backups.validate_stamp(stamp):
        raise HTTPException(status_code=404)
    directory = backups.backup_dir_for_stamp(stamp)
    try:
        _directory, manifest = backups.load_verified_manifest(stamp)
    except backups.BackupError:
        raise HTTPException(status_code=404)
    if backups.find_manifest_item(manifest, path) is None:
        raise HTTPException(status_code=404)
    target = backups.safe_backup_path(directory, path)
    if target is None or not target.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(
        target,
        media_type="application/octet-stream",
        filename=target.name,
    )


@app.get("/healthz")
def healthz(request: Request, strict: str = ""):
    snapshot = health.build_health(
        manager(request),
        request.app.state.templates_map,
        getattr(request.app.state, "template_errors", []),
        db.get_settings(),
        getattr(request.app.state, "started_at", None),
    )
    strict_on = strict.strip().lower() in {"1", "true", "yes", "on"}
    status_code = health.health_status_code(snapshot, strict_on)
    return JSONResponse(
        snapshot,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/metrics")
def metrics(request: Request):
    token = cfg.METRICS_TOKEN
    if not token:
        raise HTTPException(status_code=404)
    header = request.headers.get("Authorization", "")
    expected = f"Bearer {token}"
    if not hmac.compare_digest(header, expected):
        return Response(
            "unauthorized\n",
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
            media_type="text/plain; charset=utf-8",
        )
    try:
        snapshot = health.build_health(
            manager(request),
            request.app.state.templates_map,
            getattr(request.app.state, "template_errors", []),
            db.get_settings(),
            getattr(request.app.state, "started_at", None),
        )
        body = health.render_metrics(snapshot)
    except Exception:
        log.exception("metrics rendering failed")
        body = "devhub_up 1\n"
    return Response(
        body,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


# --------------------------------------------------------------------- idle loop


def _activity_pass(app: FastAPI) -> None:
    """OpenCode session activity keeps last_active fresh (spec 05).

    One API round-trip per running container per cycle; failures are ignored.
    """
    docker_manager: DockerManager = app.state.manager
    for workspace in db.list_projects():
        if workspace["slug"] != "default":
            continue
        if docker_manager.status(workspace) != "running":
            continue
        try:
            listed = docker_manager._opencode_api(workspace, "GET", "/api/session")
        except Exception:
            log.debug("opencode session probe failed for %s", workspace["container_name"])
            continue
        newest = 0.0
        for session in listed.get("data", []):
            stamp = (session.get("time") or {}).get("updated") or 0
            newest = max(newest, float(stamp))
        if newest <= 0:
            continue
        last = workspace["last_active"] or workspace["created_at"]
        try:
            last_dt = datetime.fromisoformat(last)
        except (TypeError, ValueError):
            last_dt = datetime.min.replace(tzinfo=timezone.utc)
        session_dt = datetime.fromtimestamp(newest / 1000.0, tz=timezone.utc)
        if session_dt > last_dt:
            db.touch_project(int(workspace["id"]))


def _idle_pass(app: FastAPI) -> None:
    settings = db.get_settings()
    try:
        global_idle = int(settings.get("idle_minutes", cfg.IDLE_MINUTES))
    except ValueError:
        global_idle = 60
    if global_idle <= 0:
        return
    docker_manager: DockerManager = app.state.manager
    now = datetime.now(timezone.utc)
    for workspace in db.list_projects():
        if workspace["slug"] != "default":
            continue  # extra projects share the default container
        if docker_manager.status(workspace) != "running":
            continue
        # per-container grace: the default project's idle_minutes wins (spec 05)
        idle_minutes = workspace["idle_minutes"]
        if idle_minutes is None:
            idle_minutes = global_idle
        if idle_minutes <= 0:
            continue  # 0 = never auto-stop
        try:
            cpu, net = docker_manager.activity(workspace)
        except Exception:
            continue
        count = docker_manager.track_idle(workspace, cpu, net)
        if count < 3:
            continue
        # the container stays up while ANY of the user's projects is active
        # (a live preview or an OpenCode session touches that project's row)
        stamp = workspace["last_active"] or workspace["created_at"]
        for other in db.list_projects(int(workspace["user_id"])):
            other_stamp = other["last_active"] or other["created_at"]
            if other_stamp and other_stamp > stamp:
                stamp = other_stamp
        try:
            last = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            last = now
        if (now - last).total_seconds() < idle_minutes * 60:
            continue
        log.info("stopping idle workspace %s", workspace["container_name"])
        try:
            docker_manager.stop(workspace)
            db.set_container_status(int(workspace["user_id"]), "stopped")
            db.audit("system", "idle_stop", workspace["container_name"])
        except Exception:
            log.exception("failed to stop idle workspace")


def _probe_pass(app: FastAPI) -> None:
    """Probe every preview port of every live project (spec 13.7).

    The portal shares the host network namespace, so 127.0.0.1:<published port>
    reaches the workspace exactly as the user's browser would.
    """
    docker_manager: DockerManager = app.state.manager
    running = set(docker_manager.running_workspaces())
    if not running:
        return
    containers = {int(p["user_id"]): p for p in db.list_projects() if p["slug"] == "default"}
    for project in db.list_projects():
        container = containers.get(int(project["user_id"]))
        if container is None or container["container_name"] not in running:
            continue
        alive = False
        for port in docker_manager.preview_ports(project):
            ok, status_code, title = docker_manager.probe_preview(port["port"])
            db.record_probe(int(project["id"]), port["port"], ok, status_code, title)
            alive = alive or ok
        if alive:
            db.touch_project(int(project["id"]))  # a live preview is activity (spec 05)
    db.prune_probes()


# ------------------------------------------------------------------- notify


NOTIFY_EVENTS = {
    "idle_stop",
    "start_blocked",
    "probe_down",
    "disk_low",
    "backup_failed",
    "backup_stale",
}
NOTIFY_MAX_ATTEMPTS = 5
NOTIFY_BACKOFF = (60, 300, 900, 3600)


def _notify(url: str, text: str, *, event: str = "idle_stop", delivery_key: str = "") -> bool:
    """Send a notification through notifier.send_webhook (plan 14).

    Kept as a thin wrapper so older call sites stay readable. Never logs the
    URL or any secret.
    """
    settings = db.get_settings()
    secret = settings.get("notify_webhook_secret", "") or ""
    try:
        ok, error = notifier.send_webhook(
            url, secret, event, text, delivery_key or f"adhoc:{int(time.time())}"
        )
    except Exception:
        log.warning("webhook notify failed (event=%s)", event)
        return False
    if not ok:
        log.warning("webhook notify failed (event=%s error=%s)", event, error)
    return ok


def _notify_audit_text(row) -> str:
    actor, action, detail = row["actor"], row["action"], row["detail"]
    if action == "idle_stop":
        return f"DevHub: {detail} をアイドル停止しました"
    if action == "start_blocked":
        return f"DevHub: {actor} のワークスペース起動をブロックしました（{detail}）"
    if action == "disk_low":
        match = re.search(r"used ([\d.]+)% free (\d+)MiB", detail or "")
        if match:
            percent, free_mb = match.group(1), int(match.group(2))
            if free_mb >= 1024:
                free_text = f"{free_mb / 1024:.1f}GiB"
            else:
                free_text = f"{free_mb}MiB"
            return f"DevHub: ディスク使用率が {percent}% に達しました(空き {free_text})"
        return f"DevHub: ディスク使用率が逼迫しています（{detail}）"
    if action == "backup_failed":
        return f"DevHub: バックアップに失敗しました: {detail}".strip()
    if action == "backup_stale":
        return "DevHub: バックアップが長期間成功していません" + (
            f"（{detail}）" if detail else ""
        )
    return f"DevHub: {action} {detail}".strip()


def _notify_pass(app: FastAPI) -> None:
    """Queue and deliver webhook notifications (spec 04, plan 14).

    Candidates from audit events and probe flaps are enqueued in
    notify_deliveries; due rows are delivered with HMAC signing and a bounded
    exponential backoff. Legacy notify_sent keys are still honoured so an
    upgrade never double-sends.
    """
    settings = db.get_settings()
    url = (settings.get("notify_webhook_url") or "").strip()
    if not url:
        return
    secret = settings.get("notify_webhook_secret") or ""
    events = {e.strip() for e in settings.get("notify_events", "").split(",") if e.strip()}
    events &= NOTIFY_EVENTS
    for event_name in NOTIFY_EVENTS - events:
        db.delete_notify_deliveries_by_event(event_name)
    if not events:
        return

    audit_events = NOTIFY_EVENTS - {"probe_down"}
    for row in db.recent_audit(sorted(events & audit_events)):
        key = f"audit:{row['id']}"
        if db.was_notified(key):
            continue
        text = _notify_audit_text(row)
        db.ensure_notify_delivery(key, row["action"], text)

    if "probe_down" in events:
        docker_manager: DockerManager = app.state.manager
        running = set(docker_manager.running_workspaces())
        containers = {
            int(p["user_id"]): p for p in db.list_projects() if p["slug"] == "default"
        }
        for project_id, port, checked_at in db.probe_flaps():
            key = f"probe:{project_id}:{port}:{checked_at}"
            if db.was_notified(key):
                continue
            project = db.get_project(project_id)
            if not project or project["archived_at"] is not None:
                db.mark_notified(key)  # nothing to tell about
                continue
            container = containers.get(int(project["user_id"]))
            if not container or container["container_name"] not in running:
                db.mark_notified(key)  # down because the user stopped it: not news
                continue
            text = (
                f"DevHub: {container['username']} の {project['name']} "
                f"プレビュー :{port} が down に転落しました"
            )
            db.ensure_notify_delivery(key, "probe_down", text)

    now = db.now_iso()
    for row in db.due_notify_deliveries(now, limit=10):
        event_name = row["event"]
        if event_name not in events:
            continue
        try:
            ok, error = notifier.send_webhook(
                url,
                secret,
                event_name,
                row["text"],
                row["dedupe_key"],
            )
        except Exception:
            ok, error = False, "internal_error"
        if ok:
            db.mark_notified(row["dedupe_key"])
            db.record_notify_success(row["dedupe_key"], now)
        else:
            db.record_notify_failure(
                row["dedupe_key"],
                error,
                now,
                max_attempts=NOTIFY_MAX_ATTEMPTS,
                backoff=NOTIFY_BACKOFF,
            )
    db.prune_notify_deliveries()


# ------------------------------------------------------------------- health pass


def _health_pass(app: FastAPI) -> None:
    """Record at most one disk_low / backup_stale audit per UTC day (plan 11)."""
    settings = db.get_settings()
    monitoring = health.parse_monitoring_settings(settings)
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")

    try:
        back_dir = Path(cfg.BACKUP_DIR)
        target = back_dir if back_dir.exists() else Path(cfg.DATA_DIR)
        usage = shutil.disk_usage(target)
        used_percent = round(100.0 * usage.used / usage.total, 1) if usage.total else 0.0
        free_mb = int(usage.free // (1024 * 1024))
    except Exception:
        usage = None
        used_percent = 0.0
        free_mb = 0
    warn_threshold = monitoring["disk_warn_percent"]
    if usage is not None and warn_threshold > 0 and used_percent >= warn_threshold:
        key = f"alarm:disk_low:{day}"
        if not db.was_notified(key):
            db.audit(
                "system",
                "disk_low",
                f"used {used_percent:.1f}% free {free_mb}MiB",
            )
            db.mark_notified(key)

    backup_enabled = str(settings.get("backup_enabled", "true")).strip().lower() in {
        "true",
        "1",
        "on",
        "yes",
    }
    if backup_enabled:
        try:
            last_ok = db.last_successful_backup()
        except Exception:
            last_ok = None
        stale = True
        if last_ok is not None:
            try:
                finished = datetime.fromisoformat(str(last_ok["finished_at"]))
                if finished.tzinfo is None:
                    finished = finished.replace(tzinfo=timezone.utc)
                age_hours = (now - finished).total_seconds() / 3600.0
                stale = age_hours > monitoring["backup_stale_hours"]
            except (TypeError, ValueError):
                stale = True
        if stale:
            key = f"alarm:backup_stale:{day}"
            if not db.was_notified(key):
                last_ok_at = last_ok["finished_at"] if last_ok is not None else None
                db.audit("system", "backup_stale", f"last_ok={last_ok_at or 'never'}")
                db.mark_notified(key)


# ------------------------------------------------------------------- backups loop


def _run_backup_safe(app: FastAPI, trigger: str) -> None:
    """Run one backup under the non-blocking lock; never raises to the caller."""
    lock = getattr(app.state, "backup_lock", None)
    if lock is None:
        lock = threading.Lock()
        app.state.backup_lock = lock
    if not lock.acquire(blocking=False):
        log.info("backup skipped (%s): already running", trigger)
        return
    try:
        backups.run_backup(app, trigger)
    except backups.BackupError as exc:
        log.warning("backup failed (%s): %s", trigger, str(exc)[:200])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("backup crashed (%s): %s", trigger, str(exc)[:200])
        try:
            db.audit(
                "system",
                "backup_failed",
                f"trigger={trigger} {str(exc)[:300]}",
            )
        except Exception:
            log.exception("could not audit backup failure")
    finally:
        try:
            lock.release()
        except RuntimeError:
            pass


async def _backup_loop(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            settings = db.get_settings()
            latest = db.latest_backup_run()
            if latest is not None and latest["status"] == "running":
                continue
            if backups.backup_due(settings, latest):
                await asyncio.to_thread(_run_backup_safe, app, "scheduled")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("backup loop failed")


def _schedule_pass(app: FastAPI) -> None:
    """Start stopped workspaces whose project says 'HH:MM' JST (spec 05).

    Each (project, minute) fires at most once: auto_start_fired records the
    attempt, so a failed start is not retried until the next scheduled minute.
    """
    docker_manager: DockerManager = app.state.manager
    settings = db.get_settings()
    now_jst = datetime.now(JST)
    minute = now_jst.strftime("%H:%M")
    stamp = now_jst.strftime("%Y-%m-%dT%H:%M")
    for workspace in db.list_projects():
        if workspace["slug"] != "default" or not workspace["auto_start"]:
            continue
        if workspace["auto_start"] != minute:
            continue
        if docker_manager.status(workspace) == "running":
            continue
        if db.auto_start_fired(int(workspace["id"]), stamp):
            continue
        db.mark_auto_start_fired(int(workspace["id"]), stamp)
        limit = running_limit(settings)
        running = docker_manager.running_workspaces()
        if limit > 0 and len(running) >= limit:
            db.audit("system", "start_blocked", f"auto_start limit {limit}")
            continue
        try:
            docker_manager.start(workspace, settings, settings.get("public_host", ""))
            provision_projects_no_request(app, workspace)
            db.set_project_status(int(workspace["id"]), "running")
            db.touch_project(int(workspace["id"]))
            docker_manager.reset_idle(workspace)
            db.audit("system", "auto_start", workspace["container_name"])
        except Exception:
            log.exception("auto_start failed for %s", workspace["container_name"])
            db.set_project_status(int(workspace["id"]), "error")


def provision_projects_no_request(app: FastAPI, workspace) -> None:
    """provision_projects without a request (background passes)."""
    docker_manager: DockerManager = app.state.manager
    try:
        for project in db.list_projects(int(workspace["user_id"])):
            docker_manager.provision_project(workspace, project)
        sync_user_git_credentials(app, int(workspace["user_id"]), configure=False)
        sync_user_skills(app, int(workspace["user_id"]))
        docker_manager.run_configure(workspace)
    except Exception as exc:
        log.warning("auto_start provisioning failed for %s: %s", workspace["container_name"], exc)


def _stats_pass(app: FastAPI) -> None:
    """Sample every managed container once per cycle (spec 07)."""
    docker_manager: DockerManager = app.state.manager
    samples = docker_manager.container_stats()
    if samples:
        db.record_container_stats(samples)
    db.prune_container_stats()


async def _idle_loop(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(60)
        for pass_fn in (
            _idle_pass,
            _probe_pass,
            _activity_pass,
            _schedule_pass,
            _stats_pass,
            _health_pass,
            _notify_pass,
        ):
            try:
                await asyncio.to_thread(pass_fn, app)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s failed", pass_fn.__name__)
