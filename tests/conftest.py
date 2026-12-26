"""Shared pytest fixtures: isolated config, fake Docker manager, TestClient helpers."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]

# config.py creates a Config() at import time, and main.py reads the session
# secret at import time. Point both at a private temp directory before any app
# module is imported so tests never touch /data or the developer's real data.
_IMPORT_TMP = Path(tempfile.mkdtemp(prefix="devhub-pytest-import-"))
os.environ["DEVHUB_DATA_DIR"] = str(_IMPORT_TMP / "data")
os.environ["DEVHUB_TEMPLATES_DIR"] = str(ROOT / "templates")
os.environ["SESSION_SECRET"] = "pytest-session-secret-not-a-real-secret"
os.environ.setdefault("DEVHUB_ADMIN_USER", "admin")
os.environ.setdefault("DEVHUB_ADMIN_NAME", "Administrator")
os.environ.pop("DEVHUB_METRICS_TOKEN", None)
os.environ.pop("DEVHUB_PUBLIC_HOST", None)
if str(ROOT / "platform") not in sys.path:
    sys.path.insert(0, str(ROOT / "platform"))


class FakeDockerError(RuntimeError):
    pass


class FakeContainers:
    def __init__(self, manager: "FakeDockerManager"):
        self.manager = manager

    def get(self, name):
        self.manager.get_container_calls.append(name)
        if name in self.manager.containers:
            return self.manager.containers[name]
        raise FakeDockerError(f"no such container: {name}")


class FakeClient:
    def __init__(self, manager: "FakeDockerManager"):
        self.manager = manager
        self.containers = FakeContainers(manager)

    def ping(self):
        if not self.manager.docker_ok:
            raise FakeDockerError("docker daemon unavailable")
        return True


class FakeExecResult:
    def __init__(self, exit_code: int = 0, output: bytes = b""):
        self.exit_code = exit_code
        self.output = output


class FakeContainer:
    def __init__(self, name: str, attrs: dict | None = None):
        self.id = f"id-{name}"
        self.name = name
        self.attrs = attrs or {}
        self.exec_calls: list[dict] = []
        self.exec_handler = None

    def exec_run(self, command, user=None, demux=False, environment=None):
        call = {
            "command": list(command),
            "user": user,
            "demux": demux,
            "environment": environment,
        }
        self.exec_calls.append(call)
        if self.exec_handler is not None:
            result = self.exec_handler(call)
            if isinstance(result, FakeExecResult):
                return result
            return FakeExecResult(result if isinstance(result, int) else 0)
        return FakeExecResult(0, b"")


class FakeDockerManager:
    """Stand-in for DockerManager that records calls and never talks to Docker."""

    def __init__(self, templates: dict | None = None, cfg_obj=None):
        self.templates = templates if templates is not None else {}
        self.cfg = cfg_obj
        self.calls: list[tuple] = []
        self.status_value = "stopped"
        self.docker_ok = True
        self.sync_result = True
        self.sync_error: Exception | None = None
        self.move_error: Exception | None = None
        self.start_error: Exception | None = None
        self.restart_error: Exception | None = None
        self.running_names: list[str] = []
        self.containers: dict[str, FakeContainer] = {}
        self.get_container_calls: list[str] = []
        self.container_stats_rows: list[dict] = []
        self.probe_ok = True
        self.export_bytes = b""
        self.bundle_bytes = b""
        self.preview_ports_value: list[dict] | None = None

    @property
    def client(self) -> FakeClient:
        return FakeClient(self)

    def _record(self, name: str, *args, **kwargs):
        self.calls.append((name, args, kwargs))

    def status(self, ws):
        self._record("status", ws)
        return self.status_value

    def running_workspaces(self):
        self._record("running_workspaces")
        if self.running_names:
            return [{"container_name": name, "slug": "default"} for name in self.running_names]
        if self.status_value == "running":
            return [{"container_name": "devhub-ws-fake", "slug": "default"}]
        return []

    def start(self, ws, settings, public_host=""):
        self._record("start", ws, settings, public_host)
        if self.start_error:
            raise self.start_error

    def stop(self, ws):
        self._record("stop", ws)

    def restart(self, ws, settings, public_host=""):
        self._record("restart", ws, settings, public_host)
        if self.restart_error:
            raise self.restart_error

    def reset_idle(self, ws):
        self._record("reset_idle", ws)

    def is_ready(self, ws):
        return self.status_value == "running"

    def wait_ready(self, ws, timeout=15):
        return self.status_value == "running"

    def provision_project(self, ws, project):
        self._record("provision_project", ws, project)

    def git_status(self, ws, project):
        self._record("git_status", ws, project)
        return None

    def run_configure(self, ws):
        self._record("run_configure", ws)

    def sync_git_credentials(self, ws, credentials):
        self._record("sync_git_credentials", ws, credentials)
        if self.sync_error:
            raise self.sync_error
        return self.sync_result

    def sync_skills(self, ws, skills_payload):
        self._record("sync_skills", ws, skills_payload)
        if self.sync_error:
            raise self.sync_error
        return self.sync_result

    def project_directory(self, project):
        slug = project["slug"] if not isinstance(project, dict) or "slug" in project.keys() else ""
        if slug == "default":
            return "/home/dev/workspace"
        return f"/home/dev/projects/{slug}"

    def preview_ports(self, project):
        self._record("preview_ports", project)
        if self.preview_ports_value is not None:
            return self.preview_ports_value
        template = self.templates.get(project["template_id"], {})
        return [
            {
                "name": port.get("name", "preview"),
                "port": int(project["port_start"]) + int(port.get("offset", 1)) - 1,
            }
            for port in template.get("ports", [])
            if int(port.get("offset", 0)) > 0
        ]

    def move_project_directory(self, ws, project, new_slug):
        self._record("move_project_directory", dict(project), new_slug)
        if self.move_error:
            raise self.move_error

    def remove_project_directory(self, ws, project):
        self._record("remove_project_directory", ws, project)

    def destroy_stack(self, ws, keep_volume=False):
        self._record("destroy_stack", ws, keep_volume)

    def create_bundle(self, ws, project):
        self._record("create_bundle", ws, project)
        return self.bundle_bytes

    def export_archive(self, ws, project):
        self._record("export_archive", ws, project)
        data = self.export_bytes

        def _gen():
            yield data

        return _gen()

    def probe_preview(self, host_port):
        return self.probe_ok, (200 if self.probe_ok else None), ("ok" if self.probe_ok else None)

    def activity(self, ws):
        return 0.0, 0

    def track_idle(self, ws, cpu, net):
        return 0

    def container_stats(self):
        return self.container_stats_rows

    def pairing_link(self, ws, host):
        return f"http://{host}:30000/auth/connect/fake-code"

    def browser_pair_fragment(self, ws, host):
        return "#pair=fake-pair-code"

    def pair_cookie(self, ws, host):
        return ("opencode", "cookie-value")

    def session_link(self, ws, public_host, session_id):
        return f"http://{public_host}:30000/?session={session_id}"

    def open_session(self, ws, directory, title):
        self._record("open_session", directory, title)
        return "sed-1"

    def _opencode_api(self, ws, method, path, payload=None):
        return {"data": []}


@pytest.fixture(autouse=True)
def _reset_globals(monkeypatch):
    from app import main

    main._login_attempts.clear()
    yield
    main._login_attempts.clear()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    from app import db
    from app.config import settings as cfg_obj

    data = tmp_path / "data"
    data.mkdir()
    backups_dir = data / "backups"
    templates_dir = tmp_path / "templates"
    shutil.copytree(ROOT / "templates", templates_dir)

    monkeypatch.setattr(cfg_obj, "PUBLIC_HOST", "")
    monkeypatch.setitem(db.DEFAULT_SETTINGS, "public_host", "")
    monkeypatch.setattr(cfg_obj, "DATA_DIR", data)
    monkeypatch.setattr(cfg_obj, "DB_PATH", data / "portal.db")
    monkeypatch.setattr(cfg_obj, "SECRET_FILE", data / "session-secret")
    monkeypatch.setattr(cfg_obj, "SECRETS_KEY_FILE", data / "secrets-key")
    monkeypatch.setattr(cfg_obj, "BACKUP_DIR", backups_dir)
    monkeypatch.setattr(cfg_obj, "BACKUP_HELPER_IMAGE", "devhub/base:latest")
    monkeypatch.setattr(cfg_obj, "BACKUP_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(cfg_obj, "TEMPLATES_DIR", templates_dir)
    monkeypatch.setattr(cfg_obj, "METRICS_TOKEN", "")
    monkeypatch.setattr(cfg_obj, "ADMIN_USERNAME", "admin")
    monkeypatch.setattr(cfg_obj, "ADMIN_PASSWORD", "admin-password-123")
    monkeypatch.setattr(cfg_obj, "ADMIN_DISPLAY_NAME", "Administrator")
    monkeypatch.setattr(cfg_obj, "IDLE_MINUTES", 60)
    monkeypatch.setattr(cfg_obj, "MAX_RUNNING_WORKSPACES", 8)
    monkeypatch.setattr(cfg_obj, "WORKSPACE_SLOT_STRIDE", 10)
    monkeypatch.setattr(cfg_obj, "WORKSPACE_MEMORY", "2560m")
    monkeypatch.setattr(cfg_obj, "WORKSPACE_CPUS", 1.5)
    monkeypatch.setattr(cfg_obj, "WORKSPACE_PIDS", 1024)
    monkeypatch.setattr(cfg_obj, "WORKSPACE_PORT_BASE", 30000)

    db.init()
    db.bootstrap()
    return cfg_obj


@pytest.fixture
def fake_manager(cfg):
    return FakeDockerManager({}, cfg)


@pytest.fixture
def client_factory(cfg, fake_manager):
    from fastapi.testclient import TestClient

    from app import main

    stack = ExitStack()
    created: list[TestClient] = []

    def _make():
        test_client = stack.enter_context(TestClient(main.app))
        main.app.state.manager = fake_manager
        fake_manager.templates = main.app.state.templates_map
        created.append(test_client)
        return test_client

    yield _make
    stack.close()


@pytest.fixture
def client(client_factory):
    return client_factory()


@pytest.fixture
def webhook_server():
    state = {
        "requests": [],
        "status": 200,
        "delay": 0.0,
        "headers": {},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length else b""
            state["requests"].append(
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )
            if state["delay"]:
                time.sleep(state["delay"])
            self.send_response(state["status"])
            for key, value in state["headers"].items():
                self.send_header(key, value)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/hook"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ------------------------------------------------------------------- helpers


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf"\s+value="([^"]+)"', html)
    if not match:
        match = re.search(r'value="([^"]+)"\s+name="csrf"', html)
    assert match, "csrf token not found in HTML"
    return match.group(1)


def fetch_csrf(client, path: str = "/login") -> str:
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 200, (path, response.status_code, response.text[:200])
    return csrf_from(response.text)


def login(client, username: str = "admin", password: str = "admin-password-123"):
    token = fetch_csrf(client, "/login")
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf": token},
        follow_redirects=False,
    )
    return response


def login_ok(client, username: str = "admin", password: str = "admin-password-123"):
    response = login(client, username, password)
    assert response.status_code == 303, (response.status_code, response.text[:300])
    assert response.headers["location"] == "/"
    return response


def current_csrf(client, path: str = "/") -> str:
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 200, (path, response.status_code)
    return csrf_from(response.text)


def create_user(
    username: str,
    password: str = "user-password-123",
    *,
    is_admin: bool = False,
    template_id: str = "react-vite-fastapi",
    display_name: str = "",
):
    from app import db

    return db.create_user(
        username,
        display_name or username,
        password,
        is_admin,
        template_id,
        port_count=2,
    )


def write_template(directory: Path, template_id: str, spec: dict | None = None) -> Path:
    folder = directory / template_id
    folder.mkdir(parents=True, exist_ok=True)
    data = {
        "id": template_id,
        "name": template_id,
        "description": "",
        "image": f"devhub/{template_id}:latest",
        "ports": [
            {"name": "OpenCode", "container": 4096, "offset": 0},
            {"name": "Web", "container": 5173, "offset": 1},
        ],
        "sidecars": [],
    }
    if spec is not None:
        data = spec
    path = folder / "template.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def valid_spec():
    return {
        "id": "demo",
        "name": "Demo workspace",
        "description": "demo template",
        "image": "devhub/demo:latest",
        "ports": [
            {"name": "OpenCode", "container": 4096, "offset": 0},
            {"name": "Web", "container": 5173, "offset": 1},
        ],
        "sidecars": [],
        "env": {},
    }
