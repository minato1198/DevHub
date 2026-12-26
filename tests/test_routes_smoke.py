"""Basic authenticated route smoke tests (plan 16)."""

from __future__ import annotations

import json
import pathlib
import re
import sqlite3
from html.parser import HTMLParser

from app import db, main, templates_repo

from conftest import (
    FakeClient,
    FakeContainer,
    FakeDockerManager,
    FakeExecResult,
    create_user,
    current_csrf,
    login_ok,
)


def test_login_dashboard_and_workspace_status(cfg, client, fake_manager):
    login_ok(client)
    page = client.get("/")
    assert page.status_code == 200
    assert "DevHub" in page.text
    assert "プロジェクトを追加" in page.text

    status = client.get("/workspace/status")
    assert status.status_code == 200
    payload = status.json()
    assert payload["state"] == "stopped"
    assert payload["projects"][0]["slug"] == "default"

    fake_manager.status_value = "running"
    status = client.get("/workspace/status")
    assert status.status_code == 200
    assert status.json()["state"] == "running"


def test_project_create_and_env_mask(cfg, client, fake_manager):
    login_ok(client)
    token = current_csrf(client, "/")

    created = client.post(
        "/projects",
        data={
            "csrf": token,
            "name": "会計アプリ",
            "slug": "kakeibo",
            "template_id": "react-vite-fastapi",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    uid = db.get_user_by_name("admin")["id"]
    with db.connect() as conn:
        project = conn.execute(
            "SELECT * FROM projects WHERE user_id = ? AND slug = 'kakeibo'", (uid,)
        ).fetchone()
    assert project is not None
    assert project["name"] == "会計アプリ"

    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "会計アプリ" in dashboard.text
    assert "kakeibo" in dashboard.text

    env_page = client.get(f"/projects/{project['id']}/env")
    assert env_page.status_code == 200
    token = current_csrf(client, f"/projects/{project['id']}/env")

    secret_value = "super-secret-env-value-123"
    saved = client.post(
        f"/projects/{project['id']}/env",
        data={"csrf": token, "key": "weather_api_key", "value": secret_value},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    page = client.get(f"/projects/{project['id']}/env")
    assert page.status_code == 200
    assert "WEATHER_API_KEY" in page.text
    assert secret_value not in page.text
    assert "••••" in page.text
    assert db.project_env_map(db.get_user_by_name("admin")["id"]) == {
        "WEATHER_API_KEY": secret_value
    }

    # Reserved / invalid env key shows an error without echoing the value.
    rejected = client.post(
        f"/projects/{project['id']}/env",
        data={"csrf": token, "key": "LLM_API_KEY", "value": secret_value},
        follow_redirects=False,
    )
    assert rejected.status_code == 200
    assert "環境変数を保存できません" in rejected.text
    assert secret_value not in rejected.text

    # Deleting env removes the row.
    deleted = client.post(
        f"/projects/{project['id']}/env/delete",
        data={"csrf": token, "key": "WEATHER_API_KEY"},
        follow_redirects=False,
    )
    assert deleted.status_code == 303
    assert db.list_project_env(project["id"]) == []


def test_account_pages_render(cfg, client):
    login_ok(client)
    for path in ("/account", "/account/git", "/account/skills"):
        response = client.get(path)
        assert response.status_code == 200, path
    account = client.get("/account")
    assert "admin" in account.text
    skills_page = client.get("/account/skills")
    assert "スキル" in skills_page.text
    git_page = client.get("/account/git")
    assert "Personal Access Token" in git_page.text
    assert "まだ登録されていません" in git_page.text


def test_admin_pages_render(cfg, client):
    login_ok(client)
    redirect = client.get("/admin", follow_redirects=False)
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/admin/users"

    for path in (
        "/admin/users",
        "/admin/published",
        "/admin/settings",
        "/admin/templates",
        "/admin/skills",
        "/admin/audit",
        "/admin/resources",
        "/admin/backups",
        "/admin/notifications",
    ):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text[:400])

    # Every built-in template edit form renders.
    templates_map = client.app.state.templates_map
    for template_id in templates_map:
        response = client.get(f"/admin/templates?editing={template_id}")
        assert response.status_code == 200, template_id
        assert template_id in response.text

    # Unknown edit id does not crash the page.
    assert client.get("/admin/templates?editing=does-not-exist").status_code == 200

    # Notifications status filters are all accepted.
    for status_filter in ("pending", "sent", "dead", "weird"):
        assert client.get(f"/admin/notifications?status={status_filter}").status_code == 200


def test_admin_settings_monitoring_range_error_and_secret_hidden(cfg, client):
    login_ok(client)
    token = current_csrf(client, "/admin/settings")

    bad = client.post(
        "/admin/settings",
        data={
            "csrf": token,
            "disk_warn_percent": "100",
            "disk_critical_free_mb": "1024",
            "backup_stale_hours": "36",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 200
    assert "監視設定を保存できませんでした" in bad.text
    assert db.get_settings()["disk_warn_percent"] == "80"

    bad_critical = client.post(
        "/admin/settings",
        data={
            "csrf": token,
            "disk_warn_percent": "80",
            "disk_critical_free_mb": "-1",
            "backup_stale_hours": "36",
        },
        follow_redirects=False,
    )
    assert bad_critical.status_code == 200
    assert "監視設定を保存できませんでした" in bad_critical.text
    assert db.get_settings()["disk_critical_free_mb"] == "1024"

    secret = "settings-secret-should-not-render"
    saved = client.post(
        "/admin/settings",
        data={
            "csrf": token,
            "disk_warn_percent": "75",
            "disk_critical_free_mb": "2048",
            "backup_stale_hours": "48",
            "notify_webhook_secret": secret,
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    page = client.get("/admin/settings")
    assert page.status_code == 200
    assert secret not in page.text
    assert "設定済み" in page.text
    settings = db.get_settings()
    assert settings["disk_warn_percent"] == "75"
    assert settings["disk_critical_free_mb"] == "2048"
    assert settings["backup_stale_hours"] == "48"
    assert settings["notify_webhook_secret"] == secret


def test_dashboard_with_running_workspace_and_projects(cfg, client, fake_manager):
    login_ok(client)
    uid = db.get_user_by_name("admin")["id"]
    db.create_project(uid, "sub-app", "サブアプリ", "react-vite-fastapi", port_count=2)
    fake_manager.status_value = "running"
    page = client.get("/")
    assert page.status_code == 200
    assert "サブアプリ" in page.text
    assert "sub-app" in page.text
    # Running workspace shows OpenCode link and stop/restart controls.
    assert "OpenCode を開く" in page.text
    assert "/workspace/stop" in page.text

    # OpenCode 2.6+ pairing: session deep link with the one-time #pair fragment.
    # A loopback Host header counts as a trusted host for server-side pairing.
    pair = client.get(
        "/workspace/pair", headers={"host": "127.0.0.1:8090"}, follow_redirects=False
    )
    assert pair.status_code == 303
    location = pair.headers["location"]
    assert "/?session=sed-1#pair=fake-pair-code" in location
    assert "set-cookie" not in pair.headers

    # A declared public host wins over a spoofed Host header, so pairing never
    # targets the attacker-controlled name.
    db.save_settings({"public_host": "192.168.0.63"})
    spoofed = client.get(
        "/workspace/pair", headers={"host": "spoofed.example.com"}, follow_redirects=False
    )
    assert spoofed.status_code == 303
    assert spoofed.headers["location"].startswith("http://192.168.0.63:30000/")
    assert "spoofed.example.com" not in spoofed.headers["location"]

    # Without a declared host, a non-private Host header gets the browser-side
    # handoff page instead of a server-side pairing code.
    db.save_settings({"public_host": ""})
    handoff = client.get(
        "/workspace/pair", headers={"host": "spoofed.example.com"}, follow_redirects=False
    )
    assert handoff.status_code == 200
    assert "location" not in handoff.headers

    # Legacy OpenCode (< 2.6): fall back to forwarding the session cookie.
    fake_manager.browser_pair_fragment = lambda ws, host: None
    legacy = client.get(
        "/workspace/pair", headers={"host": "127.0.0.1:8090"}, follow_redirects=False
    )
    assert legacy.status_code == 303
    assert "opencode=cookie-value" in legacy.headers["set-cookie"]
    assert legacy.headers["location"].endswith("/?session=sed-1")


def test_pair_cookie_skips_unrelated_set_cookie_headers(cfg):
    from app.docker_manager import DockerManager

    fake_manager = FakeDockerManager({}, cfg)
    container = FakeContainer("devhub-ws-alice")
    fake_manager.containers[container.name] = container
    manager = DockerManager(
        cfg,
        {
            "tpl": {
                "id": "tpl",
                "ports": [{"name": "OpenCode", "container": 4096, "offset": 0}],
            }
        },
    )
    manager._client = FakeClient(fake_manager)

    def handler(call):
        if call["command"][0] == "opencode":
            return FakeExecResult(0, b"http://127.0.0.1:30000/auth/connect/code123")
        return FakeExecResult(
            0,
            b"HTTP/1.1 200 OK\r\n"
            b"Set-Cookie: session=portal-value; Path=/\r\n"
            b"Set-Cookie: opencode_session_30000=token-123; Path=/\r\n",
        )

    container.exec_handler = handler
    ws = {
        "template_id": "tpl",
        "container_name": container.name,
        "base_port": 30000,
        "opencode_password": "pw",
    }
    assert manager.pair_cookie(ws, "127.0.0.1") == (
        "opencode_session_30000",
        "token-123",
    )


def test_admin_create_user_distinguishes_duplicate_from_conflict(cfg, client, monkeypatch):
    login_ok(client)
    token = current_csrf(client, "/admin/users")
    data = {
        "csrf": token,
        "username": "admin",
        "display_name": "Admin",
        "password": "password-1234",
        "template_id": "react-vite-fastapi",
    }
    duplicate = client.post("/admin/users", data=data, follow_redirects=False)
    assert duplicate.status_code == 200
    assert "既に存在します" in duplicate.text

    def fail(*args, **kwargs):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: users.slot")

    monkeypatch.setattr(db, "create_user", fail)
    conflict = client.post(
        "/admin/users",
        data={**data, "username": "new-user"},
        follow_redirects=False,
    )
    assert conflict.status_code == 200
    assert "既に存在します" not in conflict.text
    assert "競合" in conflict.text


def test_session_link_url_encodes_session_id(cfg):
    from app.docker_manager import DockerManager

    manager = DockerManager(
        cfg,
        {"tpl": {"id": "tpl", "ports": [{"name": "OpenCode", "container": 4096, "offset": 0}]}},
    )
    ws = {"template_id": "tpl", "base_port": 30000}
    link = manager.session_link(ws, "192.168.0.63", "ses/1?x#pair=evil")
    assert link == "http://192.168.0.63:30000/?session=ses%2F1%3Fx%23pair%3Devil"


def test_project_ownership_and_unknown_template(cfg, client_factory):
    from conftest import create_user

    create_user("othersmoke", "user-password-123")
    admin_client = client_factory()
    login_ok(admin_client)
    token = current_csrf(admin_client, "/")
    # Unknown template is rejected with 400.
    response = admin_client.post(
        "/projects",
        data={
            "csrf": token,
            "name": "Bad",
            "slug": "bad-tpl",
            "template_id": "no-such-template",
        },
        follow_redirects=False,
    )
    assert response.status_code == 400

    # Another user cannot read or modify the admin's project.
    other_client = client_factory()
    login_ok(other_client, "othersmoke", "user-password-123")
    uid = db.get_user_by_name("admin")["id"]
    project = db.get_default_project(uid)
    assert project is not None
    assert other_client.get(f"/projects/{project['id']}/env").status_code == 404
    other_token = current_csrf(other_client, "/")
    denied = other_client.post(
        f"/projects/{project['id']}/env",
        data={"csrf": other_token, "key": "OK_KEY", "value": "x"},
        follow_redirects=False,
    )
    assert denied.status_code == 404
    assert db.list_project_env(project["id"]) == []

    # Invalid project slug returns the user-facing error page.
    invalid = admin_client.post(
        "/projects",
        data={"csrf": token, "name": "Bad", "slug": "Bad_Slug", "template_id": "nextjs"},
        follow_redirects=False,
    )
    assert invalid.status_code == 200
    assert "プロジェクト名が不正です" in invalid.text


def test_template_action_links_have_button_base_class():
    """Action links/summaries styled as buttons need the shared .button layout base."""
    web_dir = pathlib.Path(__file__).resolve().parents[1] / "platform" / "app" / "web"
    tag_re = re.compile(r"<(?:a|summary)\b[^>]*\bclass=\"([^\"]+)\"")
    flavored = {"ghost", "primary", "small-btn", "danger"}
    offenders = []
    for path in sorted(web_dir.glob("*.html")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in tag_re.finditer(line):
                classes = set(match.group(1).split())
                if classes & flavored and "button" not in classes:
                    offenders.append(f"{path.name}:{lineno}")
    assert offenders == []


class _LabelNestingParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.max_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "label":
            self.depth += 1
            self.max_depth = max(self.max_depth, self.depth)

    def handle_endtag(self, tag):
        if tag == "label":
            self.depth -= 1


def test_rendered_pages_have_no_nested_labels(cfg, client):
    login_ok(client)
    uid = db.get_user_by_name("admin")["id"]
    project = db.get_default_project(uid)
    paths = [
        "/",
        "/account",
        "/account/git",
        "/account/skills",
        f"/projects/{project['id']}/env",
        "/admin/users",
        "/admin/published",
        "/admin/published?only=live",
        "/admin/settings",
        "/admin/templates",
        "/admin/templates?editing=new",
        "/admin/skills",
        "/admin/skills?editing=new",
        "/admin/backups",
        "/admin/notifications",
    ]
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, path
        parser = _LabelNestingParser()
        parser.feed(response.text)
        assert parser.max_depth <= 1, f"nested <label> in {path}"


def test_format_jst_filter():
    assert main.format_jst("2026-12-24T12:48:58+00:00") == "2026-12-24 21:48:58 JST"
    assert main.format_jst("2026-12-24T12:48:58Z") == "2026-12-24 21:48:58 JST"
    assert main.format_jst("2026-12-24T12:48:58") == "2026-12-24 21:48:58 JST"
    assert main.format_jst("") == ""
    assert main.format_jst(None) == ""
    assert main.format_jst("not-a-date") == "not-a-date"


def test_audit_page_displays_jst(cfg, client):
    login_ok(client)
    db.audit("tester", "jst_probe", "detail")
    raw = db.list_audit(action="jst_probe")[0]["created_at"]
    assert raw.endswith("+00:00")
    page = client.get("/admin/audit?action=jst_probe")
    assert page.status_code == 200
    expected = main.format_jst(raw)
    assert expected.endswith(" JST")
    assert expected in page.text
    assert raw not in page.text


def test_admin_published_lists_all_users_previews(cfg, client, fake_manager):
    login_ok(client)
    admin_id = db.get_user_by_name("admin")["id"]
    db.create_project(admin_id, "admin-only", "Admin Only App", "react-vite-fastapi", port_count=2)

    alice_id = create_user("alice")
    alice_project = db.get_default_project(alice_id)
    ports = fake_manager.preview_ports(alice_project)
    assert ports
    live_port = ports[0]["port"]
    db.record_probe(alice_project["id"], live_port, True, 200, "Alice API")
    db.set_project_status(alice_project["id"], "running")

    page = client.get("/admin/published")
    assert page.status_code == 200
    assert "alice" in page.text
    assert "Alice API" in page.text
    assert f"http://testserver:{live_port}" in page.text
    assert "公開中" in page.text
    assert "Admin Only App" in page.text

    live_only = client.get("/admin/published?only=live")
    assert live_only.status_code == 200
    assert "Alice API" in live_only.text
    assert "Admin Only App" not in live_only.text
