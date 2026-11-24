"""DevHub portal: accounts, workspace lifecycle and OpenCode auto-pairing."""

from __future__ import annotations

import asyncio
import hmac
import logging
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import auth, db
from .config import settings as cfg
from .docker_manager import DockerManager, WorkspaceError
from .templates_repo import host_ports, load_templates

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("devhub.portal")

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "web"))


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
    context.setdefault("msg", request.query_params.get("msg", ""))
    return templates.TemplateResponse(request, name, context)


def public_host(request: Request, settings: dict | None = None) -> str:
    settings = settings or db.get_settings()
    value = (settings.get("public_host") or "").strip()
    if value:
        return value
    return request.url.hostname or "localhost"


def workspace_context(request: Request, user, workspace):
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
    for other in db.list_workspaces():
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


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", error="")


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(""), password: str = Form("")):
    user = db.get_user_by_name(username.strip().lower())
    if not user or not auth.verify_password(password, user["password_hash"]):
        db.audit("anonymous", "login_failed", username.strip().lower())
        return render(request, "login.html", error="ユーザー名またはパスワードが違います。")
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
    workspace = db.get_workspace(user["id"])
    if not workspace:
        raise HTTPException(status_code=500, detail="workspace record missing")
    live = manager(request).status(workspace)
    if live in {"running", "exited", "created", "paused", "dead"} and live != workspace["status"]:
        db.set_workspace_status(user["id"], live)
        workspace = db.get_workspace(user["id"])
    context = workspace_context(request, user, workspace)
    context["live_status"] = live
    context["ready"] = live == "running" and manager(request).is_ready(workspace)
    context["running_count"] = len(manager(request).running_workspaces())
    context["running_limit"] = running_limit(db.get_settings())
    return render(request, "dashboard.html", **context)


@app.get("/workspace/status")
def workspace_status(request: Request):
    user = require_user(request)
    workspace = db.get_workspace(user["id"])
    if not workspace:
        raise HTTPException(status_code=404)
    live = manager(request).status(workspace)
    if live in {"running", "exited", "created", "paused", "dead"}:
        db.set_workspace_status(user["id"], live)
    ready = live == "running" and manager(request).is_ready(workspace)
    context = workspace_context(request, user, workspace)
    return JSONResponse(
        {
            "state": live,
            "ready": ready,
            "opencode": context["opencode_url"],
            "previews": [{"name": p["name"], "url": p["url"]} for p in context["previews"]],
        }
    )


@app.post("/workspace/start")
def workspace_start(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    workspace = db.get_workspace(user["id"])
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
        manager(request).start(workspace, settings)
    except Exception as exc:  # docker errors are surfaced to the user
        log.exception("start failed for %s", workspace["container_name"])
        db.set_workspace_status(user["id"], "error")
        return render(
            request,
            "error.html",
            title="ワークスペースを起動できませんでした",
            detail=str(exc)[:800],
            back="/",
        )
    db.set_workspace_status(user["id"], "running")
    db.touch_workspace(user["id"])
    manager(request).reset_idle(workspace)
    db.audit(user["username"], "workspace_start")
    return RedirectResponse("/workspace/starting", status_code=303)


@app.post("/workspace/stop")
def workspace_stop(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    workspace = db.get_workspace(user["id"])
    manager(request).stop(workspace)
    db.set_workspace_status(user["id"], "stopped")
    db.audit(user["username"], "workspace_stop")
    return RedirectResponse("/", status_code=303)


@app.post("/workspace/restart")
def workspace_restart(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    user = require_user(request)
    workspace = db.get_workspace(user["id"])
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
        manager(request).restart(workspace, settings)
    except Exception as exc:
        log.exception("restart failed")
        return render(request, "error.html", title="再起動に失敗しました", detail=str(exc)[:800], back="/")
    db.set_workspace_status(user["id"], "running")
    db.touch_workspace(user["id"])
    manager(request).reset_idle(workspace)
    return RedirectResponse("/workspace/starting", status_code=303)


@app.get("/workspace/starting", response_class=HTMLResponse)
def workspace_starting(request: Request):
    user = require_user(request)
    workspace = db.get_workspace(user["id"])
    context = workspace_context(request, user, workspace)
    return render(request, "starting.html", **context)


@app.get("/workspace/pair")
def workspace_pair(request: Request):
    user = require_user(request)
    workspace = db.get_workspace(user["id"])
    live = manager(request).status(workspace)
    if live != "running":
        db.set_workspace_status(user["id"], live)
        return RedirectResponse("/workspace/starting", status_code=303)
    if not manager(request).wait_ready(workspace, timeout=15):
        return RedirectResponse("/workspace/starting", status_code=303)
    try:
        link = manager(request).pairing_link(workspace, public_host(request))
    except WorkspaceError as exc:
        return render(
            request,
            "error.html",
            title="OpenCodeへのログインリンクを作成できませんでした",
            detail=str(exc),
            back="/",
        )
    db.touch_workspace(user["id"])
    db.audit(user["username"], "workspace_pair")
    return RedirectResponse(link, status_code=303)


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
        db.create_user(username, display_name.strip(), password, bool(is_admin), template_id)
    except sqlite3.IntegrityError:
        return render(request, "error.html", title="作成できません", detail=f"{username} は既に存在します。", back="/admin/users")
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
    workspace = db.get_workspace(user_id)
    if workspace:
        manager(request).destroy_stack(workspace, keep_volume=True)
    db.set_user_template(user_id, template_id)
    db.set_workspace_status(user_id, "stopped")
    return RedirectResponse(
        "/admin/users?msg=テンプレートを変更しました。次回起動時に再作成されます",
        status_code=303,
    )


@app.post("/admin/users/{user_id}/start")
def admin_start(request: Request, user_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    workspace = db.get_workspace(user_id)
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
        manager(request).start(workspace, settings)
    except Exception as exc:
        log.exception("admin start failed")
        return render(request, "error.html", title="起動に失敗しました", detail=str(exc)[:800], back="/admin/users")
    db.set_workspace_status(user_id, "running")
    db.touch_workspace(user_id)
    db.audit(admin["username"], "admin_workspace_start", str(user_id))
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/stop")
def admin_stop(request: Request, user_id: int, csrf: str = Form("")):
    check_csrf(request, csrf)
    admin = require_admin(request)
    workspace = db.get_workspace(user_id)
    if not workspace:
        raise HTTPException(status_code=404)
    manager(request).stop(workspace)
    db.set_workspace_status(user_id, "stopped")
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
    workspace = db.get_workspace(user_id)
    if workspace:
        manager(request).destroy_stack(workspace, keep_volume=not bool(delete_data))
    db.delete_user(user_id)
    db.audit(admin["username"], "delete_user", user["username"] if user else str(user_id))
    return RedirectResponse("/admin/users?msg=ユーザーを削除しました", status_code=303)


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
    restart_running: str = Form(""),
    csrf: str = Form(""),
):
    check_csrf(request, csrf)
    admin = require_admin(request)
    try:
        idle = max(0, int(idle_minutes))
    except ValueError:
        idle = 60
    try:
        max_running = max(0, int(max_running_workspaces))
    except ValueError:
        max_running = cfg.MAX_RUNNING_WORKSPACES
    values = {
        "public_host": public_host.strip(),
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
    }
    db.save_settings(values)
    db.audit(admin["username"], "save_settings")
    if restart_running:
        failures = []
        for workspace in db.list_workspaces():
            if manager(request).status(workspace) == "running":
                try:
                    manager(request).restart(workspace, db.get_settings())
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
    for workspace in db.list_workspaces():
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
            db.set_workspace_status(workspace["user_id"], "stopped")
            db.audit("system", "idle_stop", workspace["container_name"])
        except Exception:
            log.exception("failed to stop idle workspace")


async def _idle_loop(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(_idle_pass, app)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("idle monitor failed")
