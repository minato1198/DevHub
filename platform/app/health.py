"""Health snapshot and Prometheus metrics helpers (plan 11)."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import settings as cfg

MONITORING_DEFAULTS = {
    "disk_warn_percent": 80,
    "disk_critical_free_mb": 1024,
    "backup_stale_hours": 36,
}

MONITORING_RANGES = {
    "disk_warn_percent": (0, 99),
    "disk_critical_free_mb": (0, 1048576),
    "backup_stale_hours": (1, 720),
}

DEFAULT_SETTINGS_FALLBACK = {}


def parse_ranged_int(raw, default: int, low: int, high: int) -> int:
    """Lenient parser for stored settings; falls back to default when invalid."""
    try:
        if isinstance(raw, bool):
            raise ValueError
        text = str(raw).strip()
        if not text:
            raise ValueError
        value = int(text)
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


def validate_monitoring_value(key: str, raw: str) -> tuple[int | None, str | None]:
    """Strict form validation. Returns (value, error) with no secret in error."""
    low, high = MONITORING_RANGES[key]
    text = (raw or "").strip()
    if not text:
        return None, f"{key} を入力してください"
    if not text.lstrip("-").isdigit() or text.startswith("+"):
        return None, f"{key} は整数で入力してください"
    try:
        value = int(text)
    except ValueError:
        return None, f"{key} は整数で入力してください"
    if not low <= value <= high:
        return None, f"{key} は {low}〜{high} の範囲で入力してください"
    return value, None


def parse_monitoring_settings(settings: dict) -> dict[str, int]:
    return {
        key: parse_ranged_int(
            settings.get(key),
            MONITORING_DEFAULTS[key],
            MONITORING_RANGES[key][0],
            MONITORING_RANGES[key][1],
        )
        for key in MONITORING_DEFAULTS
    }


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in {"true", "1", "on", "yes"}


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result


def _db_status() -> tuple[bool, int | None]:
    try:
        conn = db.connect()
        try:
            conn.execute("SELECT 1").fetchone()
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        return True, int(version)
    except Exception:
        return False, None


def _docker_status(manager) -> bool:
    try:
        manager.client.ping()
        return True
    except Exception:
        return False


def _disk_status(settings: dict) -> tuple[dict | None, bool]:
    monitoring = parse_monitoring_settings(settings)
    backup_dir = Path(cfg.BACKUP_DIR)
    target = backup_dir if backup_dir.exists() else Path(cfg.DATA_DIR)
    try:
        usage = shutil.disk_usage(target)
    except Exception:
        return None, False
    used_percent = round(100.0 * usage.used / usage.total, 1) if usage.total else 0.0
    warn_threshold = monitoring["disk_warn_percent"]
    warn = warn_threshold > 0 and used_percent >= warn_threshold
    critical_mb = monitoring["disk_critical_free_mb"]
    critical = critical_mb > 0 and usage.free < critical_mb * 1024 * 1024
    return (
        {
            "free_bytes": int(usage.free),
            "total_bytes": int(usage.total),
            "used_percent": used_percent,
            "warn": bool(warn),
        },
        critical,
    )


def _backup_status(settings: dict, now: datetime) -> dict:
    enabled = _truthy(settings.get("backup_enabled", "true"))
    if not enabled:
        return {
            "enabled": False,
            "last_ok_at": None,
            "age_hours": None,
            "stale": False,
        }
    try:
        row = db.last_successful_backup()
    except Exception:
        # backup_runs table not available: fail safe and treat backup as disabled.
        return {
            "enabled": False,
            "last_ok_at": None,
            "age_hours": None,
            "stale": False,
        }
    if row is None:
        return {
            "enabled": True,
            "last_ok_at": None,
            "age_hours": None,
            "stale": True,
        }
    finished = _parse_iso(row["finished_at"])
    last_ok_at = row["finished_at"]
    stale_hours = parse_monitoring_settings(settings)["backup_stale_hours"]
    if finished is None:
        age_hours = None
        stale = True
    else:
        age_hours = round(max(0.0, (now - finished).total_seconds() / 3600.0), 1)
        stale = age_hours > stale_hours
    return {
        "enabled": True,
        "last_ok_at": last_ok_at,
        "age_hours": age_hours,
        "stale": bool(stale),
    }


def _running_status(manager, settings: dict) -> tuple[int | None, int]:
    max_running = parse_ranged_int(
        settings.get("max_running_workspaces"), cfg.MAX_RUNNING_WORKSPACES, 0, 10_000
    )
    try:
        running = len(manager.running_workspaces())
    except Exception:
        running = None
    return running, max_running


def build_health(
    manager,
    templates_map,
    template_errors,
    settings,
    started_at,
    *,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    settings = settings or {}

    docker_ok = _docker_status(manager)
    db_ok, schema_version = _db_status()

    templates = sorted((templates_map or {}).keys())
    errors = list(template_errors or [])
    templates_ok = len(templates) > 0 and len(errors) == 0

    disk, disk_critical = _disk_status(settings)
    backup = _backup_status(settings, now)
    running, max_running = _running_status(manager, settings)

    uptime_seconds = 0
    started = _parse_iso(started_at) if isinstance(started_at, str) else started_at
    if isinstance(started, datetime):
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        uptime_seconds = max(0, int((now - started).total_seconds()))

    ok = bool(
        docker_ok
        and db_ok
        and templates_ok
        and disk is not None
        and not disk_critical
    )
    return {
        "ok": ok,
        "docker": docker_ok,
        "db": db_ok,
        "templates": templates,
        "templates_ok": templates_ok,
        "template_errors": errors,
        "schema_version": schema_version,
        "disk": disk,
        "backup": backup,
        "running_workspaces": running,
        "max_running_workspaces": max_running,
        "timestamp": now.replace(microsecond=0).isoformat(),
        "uptime_seconds": uptime_seconds,
    }


def health_status_code(snapshot: dict, strict: bool) -> int:
    if not strict:
        return 200
    disk = snapshot.get("disk")
    backup = snapshot.get("backup") or {}
    warn = bool(disk and disk.get("warn"))
    stale = bool(backup.get("stale"))
    if not snapshot.get("ok") or warn or stale:
        return 503
    return 200


def _prom_escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _metric_value(value) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if value is None:
        return "0"
    return str(value)


def render_metrics(snapshot: dict, container_stats: dict | None = None) -> str:
    """Prometheus text exposition. Never raises on partial data."""
    lines: list[str] = []
    lines.append("devhub_up 1")
    lines.append(f"devhub_docker_ok {_metric_value(snapshot.get('docker'))}")
    lines.append(f"devhub_db_ok {_metric_value(snapshot.get('db'))}")
    schema = snapshot.get("schema_version")
    lines.append(f"devhub_schema_version {_metric_value(schema)}")

    disk = snapshot.get("disk")
    if disk:
        lines.append(f"devhub_disk_used_percent {disk.get('used_percent', 0)}")
        lines.append(f"devhub_disk_free_bytes {disk.get('free_bytes', 0)}")
        lines.append(f"devhub_disk_total_bytes {disk.get('total_bytes', 0)}")
    else:
        lines.append("devhub_disk_used_percent 0")
        lines.append("devhub_disk_free_bytes 0")
        lines.append("devhub_disk_total_bytes 0")

    lines.append(
        f"devhub_running_workspaces {_metric_value(snapshot.get('running_workspaces'))}"
    )
    lines.append(
        f"devhub_max_running_workspaces {_metric_value(snapshot.get('max_running_workspaces'))}"
    )
    lines.append(f"devhub_templates_total {len(snapshot.get('templates') or [])}")
    lines.append(
        f"devhub_template_errors {len(snapshot.get('template_errors') or [])}"
    )

    backup = snapshot.get("backup") or {}
    last_ok_at = backup.get("last_ok_at")
    parsed = _parse_iso(last_ok_at) if last_ok_at else None
    epoch = int(parsed.timestamp()) if parsed else 0
    lines.append(f"devhub_last_backup_timestamp_seconds {epoch}")
    lines.append(f"devhub_last_backup_ok {1 if parsed else 0}")
    age_hours = backup.get("age_hours")
    age_seconds = int(round(float(age_hours) * 3600)) if age_hours is not None else 0
    lines.append(f"devhub_backup_age_seconds {age_seconds}")
    lines.append(f"devhub_uptime_seconds {_metric_value(snapshot.get('uptime_seconds'))}")

    stats = container_stats
    if stats is None:
        try:
            stats = db.latest_container_stats()
        except Exception:
            stats = {}
    for name, row in sorted((stats or {}).items()):
        label = _prom_escape(name)
        def get(key, default=0):
            try:
                value = row[key]
            except Exception:
                return default
            return default if value is None else value
        lines.append(
            f'devhub_container_cpu_percent{{container="{label}"}} {get("cpu_percent", 0.0)}'
        )
        lines.append(
            f'devhub_container_mem_used_bytes{{container="{label}"}} {get("mem_used", 0)}'
        )
        lines.append(
            f'devhub_container_mem_limit_bytes{{container="{label}"}} {get("mem_limit", 0)}'
        )
        lines.append(f'devhub_container_pids{{container="{label}"}} {get("pids", 0)}')
    return "\n".join(lines) + "\n"
