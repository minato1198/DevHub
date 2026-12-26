"""Password hashing, login, CSRF, authorization and session invalidation (plan 13/16)."""

from __future__ import annotations

import os
import stat

import pytest

from app import auth, db, main

from conftest import create_user, current_csrf, fetch_csrf, login, login_ok


def test_password_hash_and_verify():
    hashed = auth.hash_password("correct horse battery")
    assert hashed.startswith("scrypt$")
    assert hashed != "correct horse battery"
    assert auth.verify_password("correct horse battery", hashed)
    assert not auth.verify_password("wrong password", hashed)
    assert not auth.verify_password("correct horse battery", "not-a-hash")
    assert not auth.verify_password("correct horse battery", "md5$00$00")
    assert auth.hash_password("correct horse battery") != hashed  # random salt


def test_session_secret_file_is_private_and_repaired(cfg, tmp_path, monkeypatch):
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    secret_file = tmp_path / "session-secret"
    monkeypatch.setattr(cfg, "SECRET_FILE", secret_file)

    first = cfg.session_secret()
    assert len(first) >= 32
    assert secret_file.read_text(encoding="utf-8").strip() == first
    if os.name != "nt":
        assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    assert cfg.session_secret() == first

    # An empty file is replaced instead of becoming a blank signing key.
    secret_file.write_text("", encoding="utf-8")
    repaired = cfg.session_secret()
    assert repaired
    assert secret_file.read_text(encoding="utf-8").strip() == repaired


def test_username_and_password_validation():
    assert auth.valid_username("alice")
    assert auth.valid_username("a-b-1")
    assert not auth.valid_username("ab")
    assert not auth.valid_username("Alice")
    assert not auth.valid_username("-alice")
    assert not auth.valid_username("alice-")
    assert not auth.valid_username("a_b")
    assert auth.valid_password("0123456789")
    assert auth.valid_password("x" * 200)
    assert not auth.valid_password("short")
    assert not auth.valid_password("x" * 201)


def test_login_success_and_failure(client, fake_manager):
    response = login(client)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    # A fresh client can see the dashboard.
    page = client.get("/")
    assert page.status_code == 200
    assert "DevHub" in page.text

    # Logout then a wrong password stays on the login page with an error.
    token = current_csrf(client, "/account")
    out = client.post("/logout", data={"csrf": token}, follow_redirects=False)
    assert out.status_code == 303
    assert out.headers["location"] == "/login"

    token = fetch_csrf(client, "/login")
    bad = client.post(
        "/login",
        data={"username": "admin", "password": "wrong-password", "csrf": token},
        follow_redirects=False,
    )
    assert bad.status_code == 200
    assert "ユーザー名またはパスワードが違います" in bad.text
    rows = db.list_audit(action="login_failed")
    assert rows and rows[0]["actor"] == "anonymous"


def test_login_throttle_blocks_even_correct_password(client, monkeypatch):
    monkeypatch.setattr(main, "LOGIN_MAX_ATTEMPTS", 3)
    token = fetch_csrf(client, "/login")
    for _ in range(3):
        response = client.post(
            "/login",
            data={"username": "admin", "password": "bad-password", "csrf": token},
            follow_redirects=False,
        )
        assert response.status_code == 200
    blocked = client.post(
        "/login",
        data={"username": "admin", "password": "admin-password-123", "csrf": token},
        follow_redirects=False,
    )
    assert blocked.status_code == 200
    assert "ログイン試行が多すぎます" in blocked.text
    assert db.list_audit(action="login_throttled")


def test_login_throttle_cleanup_preserves_existing_blocks(monkeypatch):
    monkeypatch.setattr(main, "LOGIN_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(main, "LOGIN_MAX_TRACKED_KEYS", 5)
    now = 1000.0
    monkeypatch.setattr(main.time, "monotonic", lambda: now)
    victim = "admin|10.0.0.1"
    for _ in range(3):
        main._login_failed(victim)
    assert main._login_blocked(victim)

    for index in range(20):
        key = f"nobody-{index}|10.0.0.1"
        assert not main._login_blocked(key)
        main._login_failed(key)

    assert main._login_blocked(victim)
    now = 1061.0
    assert not main._login_blocked(victim)


def test_login_throttle_is_safe_under_concurrency(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(main, "LOGIN_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(main, "LOGIN_MAX_TRACKED_KEYS", 10)
    monkeypatch.setattr(main.time, "monotonic", lambda: 1000.0)

    def attempt(index: int):
        key = f"user-{index % 40}|10.0.0.1"
        main._login_failed(key)
        main._login_blocked(key)
        main._login_succeeded(key)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(attempt, range(400)))
    assert not main._login_attempts


def test_csrf_missing_or_mismatched_returns_400(client):
    missing = client.post(
        "/login",
        data={"username": "admin", "password": "admin-password-123"},
        follow_redirects=False,
    )
    assert missing.status_code == 400
    wrong = client.post(
        "/login",
        data={"username": "admin", "password": "admin-password-123", "csrf": "nope"},
        follow_redirects=False,
    )
    assert wrong.status_code == 400

    login_ok(client)
    token = current_csrf(client, "/account")
    assert client.post("/account/profile", data={"display_name": "X"}, follow_redirects=False).status_code == 400
    assert (
        client.post(
            "/account/profile",
            data={"display_name": "X", "csrf": token + "x"},
            follow_redirects=False,
        ).status_code
        == 400
    )


def test_non_admin_cannot_access_admin_pages(client_factory, cfg):
    create_user("plainuser", "user-password-123", is_admin=False)
    user_client = client_factory()
    login_ok(user_client, "plainuser", "user-password-123")
    for path in (
        "/admin/users",
        "/admin/published",
        "/admin/settings",
        "/admin/templates",
        "/admin/audit",
        "/admin/resources",
        "/admin/backups",
        "/admin/notifications",
    ):
        response = user_client.get(path, follow_redirects=False)
        assert response.status_code == 403, path


def test_anonymous_redirected_to_login(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_password_change_keeps_current_session_and_invalidates_others(client_factory, cfg):
    user_id = create_user("sessionuser", "user-password-123")
    client_a = client_factory()
    client_b = client_factory()
    login_ok(client_a, "sessionuser", "user-password-123")
    login_ok(client_b, "sessionuser", "user-password-123")

    token = current_csrf(client_a, "/account")
    response = client_a.post(
        "/account/password",
        data={
            "current_password": "user-password-123",
            "new_password": "new-user-password-456",
            "confirm_password": "new-user-password-456",
            "csrf": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/account")
    # Current session was refreshed with the new session_version.
    assert client_a.get("/account", follow_redirects=False).status_code == 200

    # The other session's signed cookie is rejected.
    expired = client_b.get("/", follow_redirects=False)
    assert expired.status_code == 303
    assert expired.headers["location"] == "/login?expired=1"
    # The session was cleared, so the login page explains the expiry on next hit.
    assert client_b.get("/login?expired=1").status_code == 200

    # Old password no longer works; new password does.
    fresh = client_factory()
    assert login(fresh, "sessionuser", "user-password-123").status_code == 200
    assert login(fresh, "sessionuser", "new-user-password-456").status_code == 303
    assert db.get_user(user_id)["session_version"] == 1

    # Audit trail contains no passwords.
    details = " ".join(row["detail"] for row in db.list_audit())
    assert "new-user-password-456" not in details
    assert "user-password-123" not in details


def test_password_change_wrong_current_password(client_factory, cfg):
    create_user("changer", "user-password-123")
    user_client = client_factory()
    login_ok(user_client, "changer", "user-password-123")
    token = current_csrf(user_client, "/account")
    response = user_client.post(
        "/account/password",
        data={
            "current_password": "not-the-password",
            "new_password": "another-password-123",
            "confirm_password": "another-password-123",
            "csrf": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "現在のパスワードが正しくありません" in response.text
    assert db.list_audit(action="change_password_failed")


def test_admin_password_reset_invalidates_user_sessions(client_factory, cfg):
    user_id = create_user("resetme", "user-password-123")
    user_client = client_factory()
    admin_client = client_factory()
    login_ok(user_client, "resetme", "user-password-123")
    login_ok(admin_client)

    token = current_csrf(admin_client, "/admin/users")
    response = admin_client.post(
        f"/admin/users/{user_id}/password",
        data={"password": "reset-password-456", "csrf": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/users?msg=")

    expired = user_client.get("/", follow_redirects=False)
    assert expired.status_code == 303
    assert expired.headers["location"] == "/login?expired=1"

    audits = db.list_audit(action="reset_password")
    assert audits
    detail = audits[0]["detail"]
    assert "resetme" in detail and "admin" in detail
    assert "reset-password-456" not in detail
    assert "user-password-123" not in detail

    fresh = client_factory()
    assert login(fresh, "resetme", "reset-password-456").status_code == 303


def test_display_name_update_and_validation(client_factory, cfg):
    create_user("profileuser", "user-password-123")
    user_client = client_factory()
    login_ok(user_client, "profileuser", "user-password-123")
    token = current_csrf(user_client, "/account")
    ok = user_client.post(
        "/account/profile",
        data={"display_name": "New Name", "csrf": token},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    row = db.get_user_by_name("profileuser")
    assert row["display_name"] == "New Name"
    bad = user_client.post(
        "/account/profile",
        data={"display_name": "   ", "csrf": token},
        follow_redirects=False,
    )
    assert bad.status_code == 200
    assert "表示名" in bad.text


def test_session_expired_helper_with_missing_session_version(client_factory, cfg):
    user_id = create_user("legacyuser", "user-password-123")
    # An old-signed session without `sv` must be rejected too.
    from fastapi.testclient import TestClient

    user_client = client_factory()
    login_ok(user_client, "legacyuser", "user-password-123")
    db.update_password(user_id, "another-password-789")
    response = user_client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?expired=1"
