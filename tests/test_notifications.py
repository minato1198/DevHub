"""Signed webhook delivery, retries, delivery history and settings UI (plan 14/16)."""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
from datetime import datetime, timedelta, timezone

import pytest

from app import db, notifier

from conftest import create_user, current_csrf, login_ok


def test_sign_known_vector_and_compare_digest():
    secret = "test-secret"
    timestamp = "1700000000"
    body = b'{"text":"hello","event":"test"}'
    expected = "sha256=8d5686aae9eff55b55a5cf3fa05b40b75c3d5fc903586f8637e30437c14dfa2e"
    signature = notifier.sign(secret, timestamp, body)
    assert signature == expected
    assert hmac.compare_digest(signature, expected)
    assert not hmac.compare_digest(signature, notifier.sign(secret + "x", timestamp, body))


def test_build_payload_utf8_bytes():
    payload = notifier.build_payload("test", "日本語テキスト")
    raw = payload
    assert isinstance(raw, bytes)
    decoded = json.loads(raw.decode("utf-8"))
    assert decoded == {"text": "日本語テキスト", "event": "test"}
    # ensure_ascii=False: Japanese is encoded as UTF-8, not \u escapes.
    assert "日本語テキスト".encode("utf-8") in raw
    assert b"\\u65e5" not in raw


def test_validate_webhook_url():
    assert notifier.validate_webhook_url("  https://hooks.example.test/path?token=abc  ") == (
        "https://hooks.example.test/path?token=abc",
        "",
    )
    assert notifier.validate_webhook_url("") == ("", "")
    assert notifier.validate_webhook_url("   ") == ("", "")
    for bad in (
        "ftp://example.test/hook",
        "example.test/hook",
        "https:///path",
        "https://example.test/hook#frag",
        "https://example.test/hook with space",
        "https://example.test/hook\nnext",
        "https://example.test/" + "a" * 2048,
    ):
        url, error = notifier.validate_webhook_url(bad)
        assert url is None and error, bad


def test_send_webhook_signs_headers_and_body(cfg, webhook_server):
    secret = "webhook-test-secret"
    ok, error = notifier.send_webhook(
        webhook_server["url"],
        secret,
        "idle_stop",
        "日本語の通知",
        "audit:1",
        timeout=5,
        now=1700000000,
    )
    assert (ok, error) == (True, "")
    assert len(webhook_server["requests"]) == 1
    request = webhook_server["requests"][0]
    headers = request["headers"]
    assert request["path"] == "/hook"
    assert headers["user-agent"] == notifier.USER_AGENT
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert headers["x-devhub-event"] == "idle_stop"
    assert headers["x-devhub-delivery"] == "audit:1"
    assert headers["x-devhub-timestamp"] == "1700000000"
    expected_body = notifier.build_payload("idle_stop", "日本語の通知")
    assert request["body"] == expected_body
    expected_signature = notifier.sign(secret, "1700000000", request["body"])
    assert headers["x-devhub-signature-256"] == expected_signature
    # Signature verifies over the exact raw UTF-8 bytes.
    message = b"1700000000." + request["body"]
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    assert hmac.compare_digest("sha256=" + digest, headers["x-devhub-signature-256"])


def test_send_webhook_without_secret_omits_signature(cfg, webhook_server):
    ok, error = notifier.send_webhook(
        webhook_server["url"], "", "test", "hello", "test:1", timeout=5, now=123
    )
    assert (ok, error) == (True, "")
    request = webhook_server["requests"][0]
    assert "x-devhub-signature-256" not in request["headers"]
    assert request["headers"]["x-devhub-timestamp"] == "123"


def test_send_webhook_error_classes(cfg, webhook_server, monkeypatch):
    webhook_server["status"] = 500
    ok, error = notifier.send_webhook(
        webhook_server["url"], "", "test", "hello", "test:500", timeout=5, now=1
    )
    assert (ok, error) == (False, "http_500")

    webhook_server["status"] = 404
    ok, error = notifier.send_webhook(
        webhook_server["url"], "", "test", "hello", "test:404", timeout=5, now=1
    )
    assert (ok, error) == (False, "http_404")

    ok, error = notifier.send_webhook(
        "not-a-url", "", "test", "hello", "test:bad", timeout=5, now=1
    )
    assert (ok, error) == (False, "invalid_url")

    # Timeout
    webhook_server["status"] = 200
    webhook_server["delay"] = 0.4
    ok, error = notifier.send_webhook(
        webhook_server["url"], "", "test", "hello", "test:timeout", timeout=0.05, now=1
    )
    assert (ok, error) == (False, "timeout")
    webhook_server["delay"] = 0.0

    # Connection failure: simulate a refused connection deterministically.
    import urllib.error

    webhook_server["delay"] = 0.0

    def refuse(_request, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr(notifier.urllib.request, "urlopen", refuse)
    ok, error = notifier.send_webhook(
        webhook_server["url"], "", "test", "hello", "test:conn", timeout=2, now=1
    )
    assert (ok, error) == (False, "connection_error")


def test_notify_delivery_state_transitions_and_backoff(cfg):
    base = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

    def iso(seconds=0):
        return (base + timedelta(seconds=seconds)).isoformat()

    db.ensure_notify_delivery("k1", "idle_stop", "text", iso())
    # Duplicate key does not overwrite.
    db.ensure_notify_delivery("k1", "idle_stop", "other text", iso())
    row = db.get_notify_delivery("k1")
    assert row["text"] == "text"
    assert row["status"] == "pending"
    assert row["attempts"] == 0
    assert [r["dedupe_key"] for r in db.due_notify_deliveries(iso())] == ["k1"]
    assert db.due_notify_deliveries(iso(-1)) == []

    # Each failure schedules exponential backoff until attempt 5 -> dead.
    delays = [60, 300, 900, 3600]
    now = iso()
    for attempt, delay in enumerate(delays, start=1):
        db.record_notify_failure("k1", f"error-{attempt}", now, max_attempts=5, backoff=tuple(delays))
        row = db.get_notify_delivery("k1")
        assert row["status"] == "pending"
        assert row["attempts"] == attempt
        assert row["last_error"] == f"error-{attempt}"
        expected_next = (datetime.fromisoformat(now) + timedelta(seconds=delay)).isoformat()
        assert row["next_attempt_at"] == expected_next
        # Not due until next_attempt_at.
        assert db.due_notify_deliveries(now) == []
        assert [r["dedupe_key"] for r in db.due_notify_deliveries(expected_next)] == ["k1"]

    db.record_notify_failure("k1", "error-5", now, max_attempts=5, backoff=tuple(delays))
    row = db.get_notify_delivery("k1")
    assert row["status"] == "dead"
    assert row["attempts"] == 5
    assert row["next_attempt_at"] is None
    assert row["last_error"] == "error-5"
    assert db.due_notify_deliveries(iso(999999)) == []

    # Manual retry resets attempts and makes it due immediately.
    assert db.retry_notify_delivery("k1", iso(10)) is True
    row = db.get_notify_delivery("k1")
    assert row["status"] == "pending" and row["attempts"] == 0
    assert row["next_attempt_at"] == iso(10)
    assert [r["dedupe_key"] for r in db.due_notify_deliveries(iso(10))] == ["k1"]

    # Success marks sent; sent rows are not resent or retried.
    db.record_notify_success("k1", iso(20))
    row = db.get_notify_delivery("k1")
    assert row["status"] == "sent"
    assert row["attempts"] == 1
    assert row["sent_at"] == iso(20)
    assert row["next_attempt_at"] is None
    assert db.due_notify_deliveries(iso(999999)) == []
    assert db.retry_notify_delivery("k1", iso(30)) is False
    # Failing a sent row does not resurrect it via due list.
    db.record_notify_failure("k1", "late", iso(30), max_attempts=5, backoff=tuple(delays))
    assert db.get_notify_delivery("k1")["status"] == "sent"


def test_notify_delivery_event_disable_and_prune(cfg):
    now = datetime.now(timezone.utc)
    recent = now.isoformat()
    old = (now - timedelta(days=40)).isoformat()
    db.ensure_notify_delivery("pending-idle", "idle_stop", "pending", recent)
    db.ensure_notify_delivery("sent-idle", "idle_stop", "sent", recent)
    db.record_notify_success("sent-idle", recent)
    db.ensure_notify_delivery("dead-probe", "probe_down", "dead", recent)
    db.retry_notify_delivery("dead-probe", recent)
    # add old sent/dead rows with old created_at
    db.ensure_notify_delivery("old-sent", "idle_stop", "old", old)
    db.record_notify_success("old-sent", old)
    db.ensure_notify_delivery("old-pending", "probe_down", "old pending", old)

    db.delete_notify_deliveries_by_event("idle_stop")
    remaining = {r["dedupe_key"] for r in db.list_notify_deliveries(100)}
    assert "pending-idle" not in remaining
    assert "sent-idle" in remaining
    assert "dead-probe" in remaining

    removed = db.prune_notify_deliveries(days=30)
    assert removed == 1
    remaining = {r["dedupe_key"] for r in db.list_notify_deliveries(100)}
    assert "old-sent" not in remaining
    assert "old-pending" in remaining
    assert "sent-idle" in remaining


def test_notify_pass_enqueues_and_delivers_once(cfg, client, webhook_server):
    db.save_settings(
        {
            "notify_webhook_url": webhook_server["url"],
            "notify_webhook_secret": "notify-secret",
            "notify_events": "idle_stop",
        }
    )
    db.audit("alice", "idle_stop", "alice 60m")
    main = __import__("app.main", fromlist=["_notify_pass"])
    main._notify_pass(client.app)
    assert len(webhook_server["requests"]) == 1
    request = webhook_server["requests"][0]
    assert request["headers"]["x-devhub-event"] == "idle_stop"
    assert request["headers"]["x-devhub-signature-256"] == notifier.sign(
        "notify-secret", request["headers"]["x-devhub-timestamp"], request["body"]
    )
    rows = db.list_notify_deliveries(100)
    assert len(rows) == 1
    assert rows[0]["event"] == "idle_stop"
    assert rows[0]["status"] == "sent"
    assert rows[0]["dedupe_key"].startswith("audit:")

    # Running the pass again does not resend a delivered notification.
    main._notify_pass(client.app)
    assert len(webhook_server["requests"]) == 1
    assert len(db.list_notify_deliveries(100)) == 1


def test_notify_pass_failure_keeps_pending_with_backoff_and_disabled_event_purges(
    cfg, client, webhook_server
):
    db.save_settings(
        {
            "notify_webhook_url": webhook_server["url"],
            "notify_webhook_secret": "",
            "notify_events": "idle_stop",
        }
    )
    webhook_server["status"] = 500
    db.audit("alice", "idle_stop", "alice 60m")
    from app import main

    main._notify_pass(client.app)
    assert len(webhook_server["requests"]) == 1
    rows = db.list_notify_deliveries(100)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    assert row["last_error"] == "http_500"
    assert row["next_attempt_at"] is not None
    # Immediate re-run is not due yet.
    main._notify_pass(client.app)
    assert len(webhook_server["requests"]) == 1

    # Disabling the event deletes pending deliveries for it.
    db.save_settings({"notify_events": ""})
    main._notify_pass(client.app)
    assert db.list_notify_deliveries(100) == []


def test_admin_settings_webhook_validation_and_secret_not_shown(cfg, client):
    login_ok(client)
    token = current_csrf(client, "/admin/settings")

    # Invalid URL: error page, and the raw URL is not echoed.
    bad_url = "ftp://internal.example.test/secret-path?token=supersecret"
    invalid = client.post(
        "/admin/settings",
        data={"csrf": token, "notify_webhook_url": bad_url},
        follow_redirects=False,
    )
    assert invalid.status_code == 200
    assert "Webhook URL" in invalid.text
    assert "internal.example.test" not in invalid.text
    assert "supersecret" not in invalid.text
    assert db.get_settings()["notify_webhook_url"] == ""

    # Invalid secret length / control chars are rejected.
    too_long = client.post(
        "/admin/settings",
        data={
            "csrf": token,
            "notify_webhook_url": "https://hooks.example.test/hook",
            "notify_webhook_secret": "x" * 513,
        },
        follow_redirects=False,
    )
    assert too_long.status_code == 200
    assert "512" in too_long.text
    assert db.get_settings()["notify_webhook_secret"] == ""

    # Valid URL + secret saves and the secret is never rendered back.
    secret = "webhook-signing-secret-xyz"
    saved = client.post(
        "/admin/settings",
        data={
            "csrf": token,
            "notify_webhook_url": "https://hooks.example.test/hook",
            "notify_webhook_secret": secret,
            "notify_events": "idle_stop,backup_failed",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    settings = db.get_settings()
    assert settings["notify_webhook_url"] == "https://hooks.example.test/hook"
    assert settings["notify_webhook_secret"] == secret
    assert set(settings["notify_events"].split(",")) == {"idle_stop", "backup_failed"}

    page = client.get("/admin/settings")
    assert page.status_code == 200
    assert secret not in page.text
    assert "https://hooks.example.test/hook" in page.text

    # Leaving the secret field blank keeps the stored secret.
    kept = client.post(
        "/admin/settings",
        data={
            "csrf": token,
            "notify_webhook_url": "https://hooks.example.test/hook",
            "notify_webhook_secret": "",
            "notify_events": "idle_stop,backup_failed",
        },
        follow_redirects=False,
    )
    assert kept.status_code == 303
    assert db.get_settings()["notify_webhook_secret"] == secret

    # Explicit clear removes it.
    cleared = client.post(
        "/admin/settings",
        data={
            "csrf": token,
            "notify_webhook_url": "https://hooks.example.test/hook",
            "notify_webhook_secret_clear": "1",
            "notify_events": "idle_stop",
        },
        follow_redirects=False,
    )
    assert cleared.status_code == 303
    assert db.get_settings()["notify_webhook_secret"] == ""


def test_admin_notifications_auth_listing_and_retry(cfg, client_factory):
    create_user("regular", "user-password-123")
    user_client = client_factory()
    login_ok(user_client, "regular", "user-password-123")
    assert user_client.get("/admin/notifications", follow_redirects=False).status_code == 403

    db.ensure_notify_delivery("dead-key", "idle_stop", "failed notification", db.now_iso())
    for _ in range(5):
        db.record_notify_failure("dead-key", "http_500", db.now_iso())
    assert db.get_notify_delivery("dead-key")["status"] == "dead"

    admin = client_factory()
    login_ok(admin)
    page = admin.get("/admin/notifications")
    assert page.status_code == 200
    assert "dead-key" in page.text
    filtered = admin.get("/admin/notifications?status=dead")
    assert filtered.status_code == 200
    assert "dead-key" in filtered.text
    assert admin.get("/admin/notifications?status=weird").status_code == 200

    token = current_csrf(admin, "/admin/notifications")
    missing_csrf = admin.post(
        "/admin/notifications/retry",
        data={"key": "dead-key"},
        follow_redirects=False,
    )
    assert missing_csrf.status_code == 400

    retried = admin.post(
        "/admin/notifications/retry",
        data={"csrf": token, "key": "dead-key"},
        follow_redirects=False,
    )
    assert retried.status_code == 303
    row = db.get_notify_delivery("dead-key")
    assert row["status"] == "pending"
    assert row["attempts"] == 0
    assert db.list_audit(action="retry_notification")

    # Unknown key is harmless.
    missing = admin.post(
        "/admin/notifications/retry",
        data={"csrf": token, "key": "does-not-exist"},
        follow_redirects=False,
    )
    assert missing.status_code == 303
