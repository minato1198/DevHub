"""Health snapshot, strict healthz, metrics and alarm dedupe tests (plan 11/16)."""

from __future__ import annotations

from collections import namedtuple
from datetime import datetime, timedelta, timezone

import pytest

from app import db, health, main

Usage = namedtuple("Usage", "total used free")


def _recent_backup(offset_hours: float = 0.0, status: str = "ok") -> str:
    stamp = (
        datetime.now(timezone.utc) - timedelta(hours=offset_hours, seconds=5)
    ).strftime("%Y%m%dT%H%M%SZ")
    db.start_backup_run(stamp, "scheduled")
    if status == "ok":
        db.finish_backup_run(stamp, True, size_bytes=1234)
    elif status == "failed":
        db.finish_backup_run(stamp, False, error="boom")
    return stamp


def _settings(**overrides):
    values = dict(db.get_settings())
    values.update(overrides)
    return values


def _healthy_settings():
    return _settings(disk_warn_percent="0", disk_critical_free_mb="0")


def test_monitoring_parsers_and_validation():
    assert health.parse_ranged_int("85", 80, 0, 99) == 85
    assert health.parse_ranged_int("", 80, 0, 99) == 80
    assert health.parse_ranged_int("100", 80, 0, 99) == 80
    assert health.parse_ranged_int("abc", 80, 0, 99) == 80
    assert health.parse_ranged_int(True, 80, 0, 99) == 80
    parsed = health.parse_monitoring_settings(
        {"disk_warn_percent": "70", "disk_critical_free_mb": "bad", "backup_stale_hours": "48"}
    )
    assert parsed == {"disk_warn_percent": 70, "disk_critical_free_mb": 1024, "backup_stale_hours": 48}

    value, error = health.validate_monitoring_value("disk_warn_percent", "50")
    assert (value, error) == (50, None)
    value, error = health.validate_monitoring_value("disk_warn_percent", "100")
    assert value is None and error
    value, error = health.validate_monitoring_value("disk_warn_percent", "abc")
    assert value is None and error
    value, error = health.validate_monitoring_value("disk_warn_percent", "+5")
    assert value is None and error
    value, error = health.validate_monitoring_value("backup_stale_hours", "0")
    assert value is None and error


def test_build_health_normal_snapshot(cfg, fake_manager):
    _recent_backup()
    now = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    started = (now - timedelta(hours=2, minutes=30)).isoformat()
    snapshot = health.build_health(
        fake_manager,
        {"nextjs": {}, "react-vite-fastapi": {}},
        [],
        _healthy_settings(),
        started,
        now=now,
    )
    assert snapshot["ok"] is True
    assert snapshot["docker"] is True
    assert snapshot["db"] is True
    assert snapshot["templates"] == ["nextjs", "react-vite-fastapi"]
    assert snapshot["templates_ok"] is True
    assert snapshot["template_errors"] == []
    assert snapshot["schema_version"] == db.SCHEMA_VERSION
    assert snapshot["disk"] is not None
    assert snapshot["disk"]["warn"] is False
    assert snapshot["backup"]["enabled"] is True
    assert snapshot["backup"]["last_ok_at"]
    assert snapshot["backup"]["stale"] is False
    assert snapshot["running_workspaces"] == 0
    assert snapshot["max_running_workspaces"] == 8
    assert snapshot["uptime_seconds"] == 9000
    assert snapshot["timestamp"] == "2025-06-01T12:00:00+00:00"
    assert health.health_status_code(snapshot, False) == 200
    assert health.health_status_code(snapshot, True) == 200


def test_build_health_docker_failure(cfg, fake_manager):
    fake_manager.docker_ok = False
    snapshot = health.build_health(
        fake_manager, {"nextjs": {}}, [], _healthy_settings(), None
    )
    assert snapshot["docker"] is False
    assert snapshot["ok"] is False
    assert health.health_status_code(snapshot, False) == 200
    assert health.health_status_code(snapshot, True) == 503


def test_build_health_db_failure(cfg, fake_manager, monkeypatch):
    settings = _healthy_settings()

    def broken_connect():
        raise RuntimeError("db down")

    monkeypatch.setattr(health.db, "connect", broken_connect)
    snapshot = health.build_health(
        fake_manager, {"nextjs": {}}, [], settings, None
    )
    assert snapshot["db"] is False
    assert snapshot["schema_version"] is None
    assert snapshot["ok"] is False
    # Backup status falls back to disabled when the DB is unavailable.
    assert snapshot["backup"]["enabled"] is False
    assert snapshot["backup"]["stale"] is False


def test_build_health_disk_failure_and_critical_and_warn(cfg, fake_manager, monkeypatch):
    def fail_usage(_target):
        raise OSError("stat failed")

    monkeypatch.setattr(health.shutil, "disk_usage", fail_usage)
    snapshot = health.build_health(
        fake_manager, {"nextjs": {}}, [], _healthy_settings(), None
    )
    assert snapshot["disk"] is None
    assert snapshot["ok"] is False

    # Low free space is critical and fails ok.
    monkeypatch.setattr(
        health.shutil,
        "disk_usage",
        lambda _target: Usage(total=100 * 1024**3, used=99 * 1024**3, free=100 * 1024**2),
    )
    settings = _settings(disk_warn_percent="0", disk_critical_free_mb="1024")
    snapshot = health.build_health(fake_manager, {"nextjs": {}}, [], settings, None)
    assert snapshot["disk"]["free_bytes"] == 100 * 1024**2
    assert snapshot["disk"]["warn"] is False
    assert snapshot["ok"] is False

    # Used percent above the warning threshold warns but does not fail ok.
    monkeypatch.setattr(
        health.shutil,
        "disk_usage",
        lambda _target: Usage(total=100, used=85, free=15),
    )
    settings = _settings(disk_warn_percent="80", disk_critical_free_mb="0")
    snapshot = health.build_health(fake_manager, {"nextjs": {}}, [], settings, None)
    assert snapshot["disk"]["used_percent"] == 85.0
    assert snapshot["disk"]["warn"] is True
    assert snapshot["ok"] is True
    assert health.health_status_code(snapshot, False) == 200
    assert health.health_status_code(snapshot, True) == 503

    # Threshold 0 disables the warning.
    settings = _settings(disk_warn_percent="0", disk_critical_free_mb="0")
    snapshot = health.build_health(fake_manager, {"nextjs": {}}, [], settings, None)
    assert snapshot["disk"]["warn"] is False


def test_build_health_backup_disabled_never_stale_and_recent(cfg, fake_manager):
    snapshot = health.build_health(
        fake_manager,
        {"nextjs": {}},
        [],
        _healthy_settings() | {"backup_enabled": "false"},
        None,
    )
    assert snapshot["backup"] == {
        "enabled": False,
        "last_ok_at": None,
        "age_hours": None,
        "stale": False,
    }
    assert health.health_status_code(snapshot, True) == 200

    # Enabled, never succeeded -> stale.
    snapshot = health.build_health(
        fake_manager, {"nextjs": {}}, [], _healthy_settings(), None
    )
    assert snapshot["backup"]["enabled"] is True
    assert snapshot["backup"]["last_ok_at"] is None
    assert snapshot["backup"]["stale"] is True
    assert health.health_status_code(snapshot, True) == 503

    # Old success -> stale; failed run does not count as last success.
    old_stamp = _recent_backup(offset_hours=40)
    _recent_backup(offset_hours=1, status="failed")
    now = datetime.now(timezone.utc)
    snapshot = health.build_health(
        fake_manager,
        {"nextjs": {}},
        [],
        _healthy_settings() | {"backup_stale_hours": "36"},
        None,
        now=now,
    )
    assert snapshot["backup"]["last_ok_at"] is not None
    # force the stored finished_at older than the stale window for stable timing
    with db.connect() as conn:
        conn.execute(
            "UPDATE backup_runs SET finished_at = ? WHERE stamp = ?",
            ((now - timedelta(hours=40)).isoformat(), old_stamp),
        )
    snapshot = health.build_health(
        fake_manager,
        {"nextjs": {}},
        [],
        _healthy_settings() | {"backup_stale_hours": "36"},
        None,
        now=now,
    )
    assert snapshot["backup"]["age_hours"] >= 39.0
    assert snapshot["backup"]["stale"] is True

    # A recent success clears stale.
    _recent_backup(offset_hours=0)
    snapshot = health.build_health(
        fake_manager,
        {"nextjs": {}},
        [],
        _healthy_settings() | {"backup_stale_hours": "36"},
        None,
        now=now,
    )
    assert snapshot["backup"]["stale"] is False
    assert snapshot["backup"]["age_hours"] < 1.0


def test_build_health_template_failures(cfg, fake_manager):
    snapshot = health.build_health(fake_manager, {}, [], _healthy_settings(), None)
    assert snapshot["templates"] == []
    assert snapshot["templates_ok"] is False
    assert snapshot["ok"] is False

    errors = [{"id": "broken", "source": "file", "errors": ["ports が空です"]}]
    snapshot = health.build_health(
        fake_manager, {"nextjs": {}}, errors, _healthy_settings(), None
    )
    assert snapshot["templates_ok"] is False
    assert snapshot["template_errors"] == errors
    assert snapshot["ok"] is False


def test_healthz_route_fields_and_strict(cfg, client, fake_manager):
    response = client.get("/healthz?strict=0")
    assert response.status_code == 200
    body = response.json()
    for key in (
        "ok",
        "docker",
        "db",
        "templates",
        "templates_ok",
        "template_errors",
        "schema_version",
        "disk",
        "backup",
        "running_workspaces",
        "max_running_workspaces",
        "timestamp",
        "uptime_seconds",
    ):
        assert key in body, key
    assert body["docker"] is True
    assert body["db"] is True
    assert body["templates"]
    assert response.headers.get("cache-control") == "no-store"

    # Default settings + no successful backup -> strict returns 503.
    strict = client.get("/healthz?strict=1")
    assert strict.status_code == 503

    # Make everything healthy, then strict returns 200.
    _recent_backup()
    db.save_settings({"disk_warn_percent": "0", "disk_critical_free_mb": "0"})
    ok_strict = client.get("/healthz?strict=1")
    assert ok_strict.status_code == 200
    assert ok_strict.json()["ok"] is True

    # Docker down makes ok false and strict 503, while non-strict stays 200.
    fake_manager.docker_ok = False
    assert client.get("/healthz").status_code == 200
    down = client.get("/healthz?strict=1")
    assert down.status_code == 503
    assert down.json()["docker"] is False
    assert down.json()["ok"] is False


def test_metrics_token_gating_and_contents(cfg, client, monkeypatch):
    # No token configured -> 404 (endpoint disabled).
    assert client.get("/metrics").status_code == 404

    monkeypatch.setattr(cfg, "METRICS_TOKEN", "metrics-secret-token")
    unauthorized = client.get("/metrics")
    assert unauthorized.status_code == 401
    assert "Bearer" in unauthorized.headers.get("www-authenticate", "")
    wrong = client.get("/metrics", headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 401

    db.record_container_stats(
        [
            {
                "container": "devhub-ws-admin",
                "sampled_at": db.now_iso(),
                "cpu_percent": 1.5,
                "mem_used": 1024,
                "mem_limit": 2048,
                "pids": 7,
            }
        ]
    )
    ok = client.get("/metrics", headers={"Authorization": "Bearer metrics-secret-token"})
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("text/plain")
    text = ok.text
    for needle in (
        "devhub_up 1",
        "devhub_docker_ok 1",
        "devhub_db_ok 1",
        f"devhub_schema_version {db.SCHEMA_VERSION}",
        "devhub_disk_used_percent ",
        "devhub_disk_free_bytes ",
        "devhub_disk_total_bytes ",
        "devhub_running_workspaces ",
        "devhub_max_running_workspaces ",
        "devhub_templates_total ",
        "devhub_template_errors ",
        "devhub_last_backup_timestamp_seconds ",
        "devhub_last_backup_ok ",
        "devhub_backup_age_seconds ",
        "devhub_uptime_seconds ",
        'devhub_container_cpu_percent{container="devhub-ws-admin"} 1.5',
        'devhub_container_mem_used_bytes{container="devhub-ws-admin"} 1024',
        'devhub_container_pids{container="devhub-ws-admin"} 7',
    ):
        assert needle in text, needle


def test_render_metrics_handles_partial_snapshot():
    text = health.render_metrics(
        {"docker": False, "db": True, "templates": [], "template_errors": [], "disk": None, "backup": {}},
        {},
    )
    assert "devhub_up 1" in text
    assert "devhub_docker_ok 0" in text
    assert "devhub_disk_used_percent 0" in text
    assert text.endswith("\n")


def test_health_pass_daily_dedupe(cfg, client, monkeypatch):
    monkeypatch.setattr(
        main.shutil,
        "disk_usage",
        lambda _target: Usage(total=100, used=90, free=10),
    )
    # Default settings warn at 80%; no successful backup -> backup_stale too.
    main._health_pass(client.app)
    main._health_pass(client.app)
    main._health_pass(client.app)
    actions = [row["action"] for row in db.list_audit()]
    assert actions.count("disk_low") == 1
    assert actions.count("backup_stale") == 1
