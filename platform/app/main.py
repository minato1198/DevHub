"""DevHub portal: accounts, workspace lifecycle and OpenCode auto-pairing."""

from __future__ import annotations

import asyncio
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
import time
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from docker.errors import DockerException, NotFound
from starlette.middleware.sessions import SessionMiddleware

from . import auth, db
from .config import settings as cfg
from .docker_manager import (
    IMPORT_MAX_BYTES,
    SESSION_COOKIE_MAX_AGE,
    SESSION_TITLE,
    WORKSPACE_DIR,
    DockerManager,
    WorkspaceError,
)
from .templates_repo import host_ports, load_templates, preview_span

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("devhub.portal")

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "web"))


def _static_version() -> str:
    """Cache-buster for the stylesheet: changes whenever style.css changes."""
    stat = (BASE_DIR / "static" / "style.css").stat()
    return hashlib.sha1(f"{stat.st_mtime_ns}:{stat.st_size}".encode()).hexdigest()[:12]


# ------------------------------------------------------------------ app lifespan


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
    app.state.templates_map = load_templates(cfg.TEMPLATES_DIR)
    app.state.manager = DockerManager(cfg, app.state.templates_map)
    app.state.static_version = _static_version()
    log.info("loaded %d templates from %s", len(app.state.templates_map), cfg.TEMPLATES_DIR)
    task = asyncio.create_task(_idle_loop(app))
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="DevHub Portal", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=cfg.session_secret(), same_site="lax", https_only=False)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


# ---------------------------------------------------------------------- helpers


def current_user(request: Request):
    user_id = request.session.get("uid")
    return db.get_user(int(user_id)) if user_id else None


def require_user(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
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


def project_cards(request: Request, user) -> list[dict]:
    """One dashboard card per project, with preview probe state (spec 13.7).

    `usage` is the share of the last 24h of probes that found the port
    answering; `title` is the page title the portal last saw there.
    """
    docker_manager = manager(request)
    host = public_host(request)
    workspace = db.get_default_project(user["id"])
    container_running = bool(workspace) and docker_manager.status(workspace) == "running"
    cards = []
    for project in db.list_projects(user["id"], include_archived=True):
        template = request.app.state.templates_map.get(project["template_id"], {})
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
        cards.append(
            {
                "project": project,
                "template": template,
                "directory": docker_manager.project_directory(project),
                "previews": previews,
                "git": _project_git(docker_manager, workspace, project, container_running),
            }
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
_login_attempts: dict[str, list[float]] = {}


def _login_key(request: Request, username: str) -> str:
    client = request.client.host if request.client else "unknown"
    return f"{username}|{client}"


def _login_blocked(key: str) -> bool:
    now = time.monotonic()
    attempts = [t for t in _login_attempts.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    if attempts:
        _login_attempts[key] = attempts
    else:
        _login_attempts.pop(key, None)
    if len(_login_attempts) > 4096:
        _login_attempts.clear()
    return len(attempts) >= LOGIN_MAX_ATTEMPTS


def _login_failed(key: str) -> None:
    _login_attempts.setdefault(key, []).append(time.monotonic())


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", error="")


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
    _login_attempts.pop(key, None)
    request.session.clear()
    request.session["uid"] = user["id"]
    request.session["csrf"] = secrets.token_urlsafe(24)
    db.audit(user["username"], "login")
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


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
    context["running_limit"] = running_limit(db.get_settings())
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

    cookie: tuple[str, str] | None = None
    if session_url and server_side_pairing_allowed(host, declared):
        # Mint the OpenCode session cookie here and hand it to the browser, so the
        # browser never loads an OpenCode page while still unauthenticated: those
        # requests answer 401 + WWW-Authenticate: Basic and the browser pops a
        # sign-in dialog for a moment.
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
    return render(
        request,
        "admin_users.html",
        users=db.list_users(),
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
    except sqlite3.IntegrityError:
        return render(request, "error.html", title="作成できません", detail=f"{username} は既に存在します。", back="/admin/users")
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
    require_admin(request)
    if not auth.valid_password(password):
        return render(request, "error.html", title="パスワードが短すぎます", detail="10文字以上。", back="/admin/users")
    db.update_password(user_id, password)
    return RedirectResponse("/admin/users?msg=パスワードを更新しました", status_code=303)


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
    return render(request, "admin_settings.html")


@app.post("/admin/settings")
def admin_save_settings(
    request: Request,
    public_host: str = Form(""),
    idle_minutes: str = Form("60"),
    max_running_workspaces: str = Form("8"),
    llm_base_url: str = Form(""),
    llm_model_id: str = Form("coder"),
    llm_model_name: str = Form(""),
    llm_api_key: str = Form(""),
    llm_context: str = Form("32768"),
    llm_output: str = Form("8192"),
    llm_provider_name: str = Form("Local LLM"),
    llm_tools: str = Form("true"),
    llm_reasoning: str = Form("false"),
    llm_vision: str = Form("false"),
    llm_local_only: str = Form("true"),
    notify_webhook_url: str = Form(""),
    notify_events: str = Form(""),
    restart_running: str = Form(""),
    csrf: str = Form(""),
):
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
        "llm_model_id": llm_model_id.strip() or "coder",
        "llm_model_name": llm_model_name.strip(),
        "llm_api_key": llm_api_key.strip(),
        "llm_context": llm_context.strip() or "32768",
        "llm_output": llm_output.strip() or "8192",
        "llm_provider_name": llm_provider_name.strip() or "Local LLM",
        "llm_tools": "true" if llm_tools in {"true", "on", "1"} else "false",
        "llm_reasoning": "true" if llm_reasoning in {"true", "on", "1"} else "false",
        "llm_vision": "true" if llm_vision in {"true", "on", "1"} else "false",
        "llm_local_only": "true" if llm_local_only in {"true", "on", "1"} else "false",
        "notify_webhook_url": notify_webhook_url.strip(),
        "notify_events": ",".join(
            sorted({e.strip() for e in notify_events.split(",") if e.strip() in NOTIFY_EVENTS})
        ),
    }
    db.save_settings(values)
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


@app.get("/healthz")
def healthz(request: Request):
    docker_ok = True
    try:
        request.app.state.manager.client.ping()
    except Exception:
        docker_ok = False
    return JSONResponse(
        {
            "ok": docker_ok,
            "docker": docker_ok,
            "templates": sorted(request.app.state.templates_map.keys()),
        }
    )


# --------------------------------------------------------------------- idle loop


def _idle_pass(app: FastAPI) -> None:
    settings = db.get_settings()
    try:
        idle_minutes = int(settings.get("idle_minutes", "60"))
    except ValueError:
        idle_minutes = 60
    if idle_minutes <= 0:
        return
    docker_manager: DockerManager = app.state.manager
    now = datetime.now(timezone.utc)
    for workspace in db.list_projects():
        if workspace["slug"] != "default":
            continue  # extra projects share the default container
        if docker_manager.status(workspace) != "running":
            continue
        try:
            cpu, net = docker_manager.activity(workspace)
        except Exception:
            continue
        count = docker_manager.track_idle(workspace, cpu, net)
        if count < 3:
            continue
        stamp = workspace["last_active"] or workspace["created_at"]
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
        for port in docker_manager.preview_ports(project):
            ok, status_code, title = docker_manager.probe_preview(port["port"])
            db.record_probe(int(project["id"]), port["port"], ok, status_code, title)
    db.prune_probes()


# ------------------------------------------------------------------- notify


NOTIFY_EVENTS = {"idle_stop", "start_blocked", "probe_down"}


def _notify(url: str, text: str) -> bool:
    """POST {"text": ...} to the webhook. Never logs the URL (it may carry a key)."""
    payload = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return 200 <= resp.status < 300
    except Exception:
        log.warning("webhook notify failed", exc_info=True)
        return False


def _notify_audit_text(row) -> str:
    actor, action, detail = row["actor"], row["action"], row["detail"]
    if action == "idle_stop":
        return f"DevHub: {detail} をアイドル停止しました"
    if action == "start_blocked":
        return f"DevHub: {actor} のワークスペース起動をブロックしました（{detail}）"
    return f"DevHub: {action} {detail}".strip()


def _notify_pass(app: FastAPI) -> None:
    """Send webhook notifications for audit events and probe flaps (spec 04).

    Every notification is keyed in notify_sent, so a cycle that fails to send
    simply retries next cycle and a sent one never repeats.
    """
    settings = db.get_settings()
    url = settings.get("notify_webhook_url", "").strip()
    if not url:
        return
    events = {e.strip() for e in settings.get("notify_events", "").split(",") if e.strip()}
    events &= NOTIFY_EVENTS
    if not events:
        return

    for row in db.recent_audit(sorted(events & {"idle_stop", "start_blocked"})):
        key = f"audit:{row['id']}"
        if db.was_notified(key):
            continue
        if _notify(url, _notify_audit_text(row)):
            db.mark_notified(key)

    if "probe_down" in events:
        docker_manager: DockerManager = app.state.manager
        running = set(docker_manager.running_workspaces())
        containers = {int(p["user_id"]): p for p in db.list_projects() if p["slug"] == "default"}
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
            if _notify(url, f"DevHub: {container['username']} の {project['name']} プレビュー :{port} が down に転落しました"):
                db.mark_notified(key)


async def _idle_loop(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(60)
        for pass_fn in (_idle_pass, _probe_pass, _notify_pass):
            try:
                await asyncio.to_thread(pass_fn, app)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s failed", pass_fn.__name__)
