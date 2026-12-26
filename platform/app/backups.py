"""Backup, restore and download helpers for portal data and workspace volumes (plan 10)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import socket
import sqlite3
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db, secrets as secret_store
from .config import settings as cfg
from .docker_manager import MANAGED_LABEL

log = logging.getLogger("devhub.backups")

STAMP_RE = re.compile(r"^\d{8}T\d{6}Z$")
VOLUME_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
BACKUP_FORMAT = 1
BACKUP_RETRY_SECONDS = 3600
HELPER_TIMEOUT_SECONDS = 1800


class BackupError(RuntimeError):
    """Backup/restore failure with a user-safe message (never contains secrets)."""


# ----------------------------------------------------------------- pure helpers


def validate_stamp(stamp: str) -> bool:
    if not isinstance(stamp, str) or not STAMP_RE.fullmatch(stamp):
        return False
    try:
        datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
    except ValueError:
        return False
    return True


def new_stamp(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def validate_volume_name(name: str) -> bool:
    return isinstance(name, str) and bool(VOLUME_NAME_RE.fullmatch(name))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _safe_relative_path(path: str) -> bool:
    if not isinstance(path, str) or not path or path.startswith(("/", "\\")):
        return False
    if "\\" in path or "\0" in path:
        return False
    if ":" in path.split("/")[0]:
        return False
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return True


def safe_backup_path(directory: Path, relative: str) -> Path | None:
    """Resolve a manifest item path, refusing escapes from the backup directory."""
    if not _safe_relative_path(relative):
        return None
    root = Path(directory).resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def write_manifest(
    directory: Path,
    *,
    stamp: str,
    created_at: str | None = None,
    schema_version: int | None = None,
    items: list[dict] | None = None,
    volumes: list[dict] | None = None,
) -> dict:
    """Hash and record every backup payload file and write manifest.json."""
    directory = Path(directory)
    if items is None:
        collected: list[dict] = []
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path.name == "manifest.json":
                continue
            relative = path.relative_to(directory).as_posix()
            if relative in {"portal.db-wal", "portal.db-shm"}:
                continue
            collected.append(
                {
                    "path": relative,
                    "size": path.stat().st_size,
                    "sha256": sha256_file(path),
                }
            )
        items = collected
    manifest = {
        "format": BACKUP_FORMAT,
        "created_at": created_at or db.now_iso(),
        "stamp": stamp,
        "schema_version": db.SCHEMA_VERSION if schema_version is None else int(schema_version),
        "items": items,
        "volumes": volumes or [],
    }
    manifest_path = directory / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _chmod(manifest_path, 0o600)
    return manifest


def verify_manifest(directory: Path, *, expected_stamp: str | None = None) -> dict:
    """Load manifest.json and verify every item's size, sha256 and containment."""
    directory = Path(directory)
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        raise BackupError("manifest.json がありません")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise BackupError("manifest.json を読めません") from None
    if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT:
        raise BackupError("manifest の形式が不正です")
    stamp = manifest.get("stamp")
    if not isinstance(stamp, str) or not validate_stamp(stamp):
        raise BackupError("manifest の stamp が不正です")
    if expected_stamp is not None and stamp != expected_stamp:
        raise BackupError("manifest の stamp が一致しません")
    items = manifest.get("items")
    if not isinstance(items, list):
        raise BackupError("manifest の items が不正です")
    for item in items:
        if not isinstance(item, dict):
            raise BackupError("manifest の item が不正です")
        relative = item.get("path")
        if not isinstance(relative, str) or not _safe_relative_path(relative):
            raise BackupError("manifest に安全でないパスが含まれています")
        target = safe_backup_path(directory, relative)
        if target is None:
            raise BackupError("manifest のパスがバックアップ外を参照しています")
        if not target.is_file():
            raise BackupError(f"バックアップファイルが欠損しています: {relative}")
        size = target.stat().st_size
        if size != item.get("size"):
            raise BackupError(f"バックアップファイルのサイズが一致しません: {relative}")
        if sha256_file(target) != item.get("sha256"):
            raise BackupError(f"バックアップファイルの sha256 が一致しません: {relative}")
    return manifest


def find_manifest_item(manifest: dict, relative: str) -> dict | None:
    for item in manifest.get("items", []):
        if isinstance(item, dict) and item.get("path") == relative:
            return item
    return None


def snapshot_sqlite(src_db: Path, dest_path: Path) -> None:
    """Create a consistent SQLite snapshot using the online backup API."""
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(src_db), timeout=30)
    try:
        dest = sqlite3.connect(str(dest_path))
        try:
            source.backup(dest)
            result = dest.execute("PRAGMA integrity_check").fetchone()
            if not result or str(result[0]).lower() != "ok":
                raise BackupError("SQLite スナップショットの整合性チェックに失敗しました")
        finally:
            dest.close()
    finally:
        source.close()
    _chmod(dest_path, 0o600)


def select_prunable(runs, keep: int) -> list:
    """Return ok runs that exceed `keep` newest entries; never returns non-ok runs."""
    keep = max(1, int(keep))
    ok_runs = []
    for row in runs:
        try:
            status = row["status"]
        except Exception:
            status = row.get("status")
        if status == "ok":
            ok_runs.append(row)
    def stamp_of(row):
        try:
            return row["stamp"]
        except Exception:
            return row.get("stamp", "")
    ok_runs.sort(key=stamp_of, reverse=True)
    return ok_runs[keep:]


# ------------------------------------------------------------------- backup dirs


def backup_dir() -> Path:
    return Path(cfg.BACKUP_DIR)


def ensure_backup_dir() -> Path:
    directory = backup_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _chmod(directory, 0o700)
    return directory


def backup_dir_for_stamp(stamp: str) -> Path:
    if not validate_stamp(stamp):
        raise BackupError("バックアップの stamp が不正です")
    directory = backup_dir() / stamp
    if safe_backup_path(backup_dir(), stamp) is None:
        raise BackupError("バックアップの stamp が不正です")
    return directory


def _backup_rel_to_data() -> str:
    """Backup directory relative to DATA_DIR as seen by the helper container."""
    data_dir = Path(cfg.DATA_DIR).resolve()
    target = backup_dir().resolve()
    try:
        return target.relative_to(data_dir).as_posix()
    except ValueError:
        raise BackupError("バックアップ先は DEVHUB_DATA_DIR 配下に配置してください") from None


def _parse_backup_settings(settings: dict) -> tuple[bool, int, int]:
    enabled = str(settings.get("backup_enabled", "true")).strip().lower() in {
        "true",
        "1",
        "on",
        "yes",
    }
    try:
        interval = int(str(settings.get("backup_interval_hours", "24")).strip())
    except (TypeError, ValueError):
        interval = 24
    if not 1 <= interval <= 168:
        interval = 24
    try:
        keep = int(str(settings.get("backup_keep", "7")).strip())
    except (TypeError, ValueError):
        keep = 7
    if not 1 <= keep <= 60:
        keep = 7
    return enabled, interval, keep


def validate_backup_settings(
    enabled: str, interval: str, keep: str
) -> tuple[dict[str, str] | None, str | None]:
    interval_text = (interval or "").strip()
    keep_text = (keep or "").strip()
    try:
        interval_value = int(interval_text)
    except ValueError:
        return None, "バックアップ間隔は 1〜168 の整数で入力してください"
    if not 1 <= interval_value <= 168:
        return None, "バックアップ間隔は 1〜168 時間の範囲で入力してください"
    try:
        keep_value = int(keep_text)
    except ValueError:
        return None, "保持件数は 1〜60 の整数で入力してください"
    if not 1 <= keep_value <= 60:
        return None, "保持件数は 1〜60 の範囲で入力してください"
    return (
        {
            "backup_enabled": "true" if enabled in {"true", "on", "1", "yes"} else "false",
            "backup_interval_hours": str(interval_value),
            "backup_keep": str(keep_value),
        },
        None,
    )


# -------------------------------------------------------------- docker helpers


def _portal_data_mount(client) -> dict:
    """Find the mount corresponding to DATA_DIR on the portal container."""
    hostname = socket.gethostname()
    containers = []
    candidates = [hostname, os.environ.get("DEVHUB_PORTAL_CONTAINER", "").strip()]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            containers.append(client.containers.get(candidate))
        except Exception:
            continue
    if not containers:
        # With network_mode: host the container hostname is the WSL host name
        # rather than the container id, so fall back to compose labels.
        for label in (
            "com.docker.compose.service=portal",
            "com.docker.compose.project=devhub",
        ):
            try:
                for container in client.containers.list(
                    all=True, filters={"label": label}
                ):
                    if container not in containers:
                        containers.append(container)
            except Exception:
                continue
    if not containers:
        raise BackupError("ポータルコンテナの mount 情報を取得できません")
    for container in containers:
        attrs = getattr(container, "attrs", {}) or {}
        for mount in attrs.get("Mounts", []) or []:
            if (mount.get("Destination") or mount.get("destination")) != str(cfg.DATA_DIR):
                continue
            mount_type = mount.get("Type") or mount.get("type")
            mount_name = mount.get("Name") or mount.get("name")
            source = mount.get("Source") or mount.get("source")
            if mount_type == "volume" and mount_name:
                return {"type": "volume", "source": mount_name}
            if source:
                return {"type": "bind", "source": source}
    raise BackupError("ポータルのデータ volume を特定できません")


def _portal_volume_name(mount: dict) -> str | None:
    return mount.get("source") if mount.get("type") == "volume" else None


def _run_helper(
    client,
    *,
    name: str,
    script: str,
    volumes: dict[str, dict],
    timeout: int = HELPER_TIMEOUT_SECONDS,
) -> None:
    """Run a short-lived helper container with only the devhub.backup label."""
    image = cfg.BACKUP_HELPER_IMAGE
    try:
        client.images.get(image)
    except Exception:
        raise BackupError(f"バックアップ用イメージ {image} が見つかりません") from None
    container = None
    try:
        container = client.containers.create(
            image=image,
            # Override the base image's devhub-start entrypoint: helpers only run
            # the short tar/restore script and must not start OpenCode.
            entrypoint=["bash", "-lc"],
            command=[script],
            name=name,
            labels={"devhub.backup": "true"},
            volumes=volumes,
            network_disabled=True,
        )
        container.start()
    except Exception as exc:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass
        raise BackupError(f"バックアップ helper を起動できません: {exc}") from None
    try:
        try:
            result = container.wait(timeout=timeout)
        except Exception:
            try:
                container.kill()
            except Exception:
                pass
            raise BackupError("バックアップ helper がタイムアウトしました") from None
        status = result.get("StatusCode") if isinstance(result, dict) else result
        if status != 0:
            raise BackupError(f"バックアップ helper が失敗しました (exit {status})")
    finally:
        try:
            container.remove(force=True)
        except Exception:
            pass


def _mount_spec(mount: dict, bind: str, mode: str) -> dict:
    return {"bind": bind, "mode": mode}


def _collect_managed_volumes(client, portal_mount: dict) -> tuple[list, list[dict]]:
    portal_volume = _portal_volume_name(portal_mount)
    try:
        volumes = client.volumes.list(filters={"label": f"{MANAGED_LABEL}=true"})
    except Exception as exc:
        raise BackupError(f"managed volume の一覧を取得できません: {exc}") from None
    selected = []
    for volume in volumes:
        name = getattr(volume, "name", None)
        if not name or not validate_volume_name(name):
            continue
        if portal_volume and name == portal_volume:
            continue
        labels = dict(getattr(volume, "attrs", {}).get("Labels", {}) or {})
        selected.append((volume, name, labels))
    selected.sort(key=lambda item: item[1])
    return selected, [
        {"name": name, "volume": name, "labels": labels}
        for _vol, name, labels in selected
    ]


def _remove_partial_dirs(parent: Path, keep: Path | None = None) -> None:
    try:
        children = list(parent.glob("*.partial"))
    except OSError:
        return
    for child in children:
        if keep is not None and child == keep:
            continue
        try:
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            pass


# ----------------------------------------------------------------- backup run


def _write_metadata_files(partial: Path) -> None:
    data_dir = Path(cfg.DATA_DIR)
    key_source = secret_store.key_path()
    if key_source.exists():
        dest = partial / "secrets-key"
        shutil.copy2(key_source, dest)
        _chmod(dest, 0o600)
    secret_file = Path(cfg.SECRET_FILE)
    if secret_file.exists():
        dest = partial / "session-secret"
        shutil.copy2(secret_file, dest)
        _chmod(dest, 0o600)
    bundles = data_dir / "bundles"
    if bundles.is_dir():
        dest = partial / "bundles.tar.gz"
        with tarfile.open(dest, "w:gz") as archive:
            archive.add(bundles, arcname="bundles")
        _chmod(dest, 0o600)


def _backup_volumes(client, partial: Path, stamp: str, portal_mount: dict) -> list[dict]:
    selected, metadata = _collect_managed_volumes(client, portal_mount)
    if not selected:
        return metadata
    rel_dir = _backup_rel_to_data()
    partial_rel = f"{rel_dir}/{stamp}.partial"
    mount_spec = _mount_spec(portal_mount, "/portal-data", "rw")
    volumes_map = {portal_mount["source"]: mount_spec}
    lines = ["set -e", f"mkdir -p /portal-data/{shlex.quote(partial_rel)}/volumes"]
    for index, (_vol, name, _labels) in enumerate(selected):
        volumes_map[name] = {"bind": f"/volumes/{index}", "mode": "ro"}
        target = f"/portal-data/{partial_rel}/volumes/{name}.tar.gz"
        lines.append(
            f"tar czf {shlex.quote(target)} -C /volumes/{index} ."
        )
    script = "\n".join(lines)
    _run_helper(
        client,
        name=f"devhub-backup-{stamp}",
        script=script,
        volumes=volumes_map,
    )
    return metadata


def run_backup(app, trigger: str) -> str:
    """Run one full backup. Returns stamp on success; records failure and raises BackupError."""
    stamp = new_stamp()
    directory = ensure_backup_dir()
    partial = directory / f"{stamp}.partial"
    final = directory / stamp
    if final.exists() or partial.exists():
        # Two runs within the same second: wait briefly for the next stamp.
        time.sleep(1.05)
        stamp = new_stamp()
        partial = directory / f"{stamp}.partial"
        final = directory / stamp
    db.start_backup_run(stamp, trigger)
    client = None
    try:
        free = shutil.disk_usage(directory).free
        if free < int(cfg.BACKUP_MIN_FREE_BYTES):
            raise BackupError("バックアップ先の空き容量が不足しています")
        partial.mkdir(parents=False, exist_ok=False)
        _chmod(partial, 0o700)

        snapshot_sqlite(Path(cfg.DB_PATH), partial / "portal.db")
        _write_metadata_files(partial)

        client = app.state.manager.client
        portal_mount = _portal_data_mount(client)
        volumes_meta = _backup_volumes(client, partial, stamp, portal_mount)

        manifest = write_manifest(
            partial,
            stamp=stamp,
            schema_version=db.SCHEMA_VERSION,
            volumes=volumes_meta,
        )
        verify_manifest(partial, expected_stamp=stamp)
        for item in manifest["items"]:
            path = safe_backup_path(partial, item["path"])
            if path is not None:
                _chmod(path, 0o600)
        _chmod(partial / "volumes", 0o700)

        os.replace(partial, final)
        _chmod(final, 0o700)
        manifest_size = (final / "manifest.json").stat().st_size
        total_size = sum(int(item["size"]) for item in manifest["items"]) + manifest_size
        db.finish_backup_run(stamp, True, size_bytes=total_size)
        db.audit(
            "system",
            "backup_complete",
            f"{stamp} trigger={trigger} size={total_size}",
        )

        _remove_partial_dirs(directory)
        settings = db.get_settings()
        _enabled, _interval, keep = _parse_backup_settings(settings)
        try:
            runs = db.list_backup_runs(limit=500)
            for row in select_prunable(runs, keep):
                old_stamp = row["stamp"]
                if not validate_stamp(old_stamp):
                    continue
                old_dir = directory / old_stamp
                if old_dir.is_dir():
                    shutil.rmtree(old_dir, ignore_errors=True)
                db.delete_backup_run(old_stamp)
                db.audit("system", "prune_backup", old_stamp)
        except Exception:
            log.exception("pruning old backups failed")
        return stamp
    except Exception as exc:
        message = str(exc)[:500] if not isinstance(exc, BackupError) else str(exc)[:500]
        if partial.exists():
            shutil.rmtree(partial, ignore_errors=True)
        _remove_partial_dirs(directory, keep=None if not partial.exists() else partial)
        try:
            db.finish_backup_run(stamp, False, error=message)
        except Exception:
            log.exception("could not record backup failure")
        try:
            db.audit("system", "backup_failed", f"{stamp} trigger={trigger} {message}"[:500])
        except Exception:
            log.exception("could not audit backup failure")
        if isinstance(exc, BackupError):
            raise
        raise BackupError(message or "バックアップに失敗しました") from None


def backup_due(settings: dict, last_run, now: datetime | None = None) -> bool:
    """Whether the scheduled backup loop should run now."""
    enabled, interval_hours, _keep = _parse_backup_settings(settings)
    if not enabled:
        return False
    now = now or datetime.now(timezone.utc)
    if last_run is None:
        return True
    try:
        started = datetime.fromisoformat(last_run["started_at"])
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, KeyError):
        return True
    if last_run["status"] == "failed":
        return (now - started).total_seconds() >= BACKUP_RETRY_SECONDS
    return (now - started).total_seconds() >= interval_hours * 3600


# -------------------------------------------------------------------- restores


def load_verified_manifest(stamp: str) -> tuple[Path, dict]:
    directory = backup_dir_for_stamp(stamp)
    if not directory.is_dir():
        raise BackupError("指定されたバックアップが存在しません")
    manifest = verify_manifest(directory, expected_stamp=stamp)
    return directory, manifest


def volume_labels(entry) -> dict[str, str]:
    """Return only string labels from a manifest volume entry."""
    if not isinstance(entry, dict):
        return {}
    raw = entry.get("labels")
    if not isinstance(raw, dict):
        return {}
    return {
        key: value
        for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def _volume_restore_script(archive: str, target: str = "/restore-target") -> str:
    """Build a restore script that extracts to a staging directory before swapping.

    The original volume contents stay untouched if tar fails. Once extraction
    succeeds, old entries are moved aside and staged entries are moved into
    place on the same filesystem; any failure during the swap rolls back.
    """
    return f"""set -euo pipefail
target={shlex.quote(target)}
stage=$(mktemp -d "$target/.devhub-restore-stage.XXXXXX")
cleanup() {{
  rc=$?
  if [ "${{stage:-}}" != "" ] && [ -d "$stage" ]; then
    rm -rf -- "$stage" || true
  fi
  exit "$rc"
}}
trap cleanup EXIT
tar xzf {shlex.quote(archive)} -C "$stage"
old_dir=$(mktemp -d "$target/.devhub-restore-old.XXXXXX")
shopt -s dotglob nullglob
stage_name=${{stage##*/}}
old_name=${{old_dir##*/}}
restore_old() {{
  local entry failed=0
  for entry in "$old_dir"/*; do
    if ! mv -- "$entry" "$target"/; then
      failed=1
    fi
  done
  # Remove only an emptied directory: if any original entry could not be
  # moved back, keep it inside old_dir so no data is deleted.
  rmdir -- "$old_dir" 2>/dev/null || true
  return "$failed"
}}
for entry in "$target"/*; do
  base=${{entry##*/}}
  if [ "$base" = "$stage_name" ] || [ "$base" = "$old_name" ]; then
    continue
  fi
  if ! mv -- "$entry" "$old_dir"/; then
    restore_old || echo "rollback incomplete; original entries kept in $old_dir" >&2
    exit 1
  fi
done
for entry in "$stage"/*; do
  if ! mv -- "$entry" "$target"/; then
    for new_entry in "$target"/*; do
      new_base=${{new_entry##*/}}
      if [ "$new_base" = "$stage_name" ] || [ "$new_base" = "$old_name" ]; then
        continue
      fi
      rm -rf -- "$new_entry" || true
    done
    restore_old || echo "rollback incomplete; original entries kept in $old_dir" >&2
    exit 1
  fi
done
rm -rf -- "$stage" "$old_dir"
stage=""
trap - EXIT
"""


def restore_volume(app, stamp: str, volume_name: str) -> None:
    """Restore one workspace volume from a verified backup."""
    directory, manifest = load_verified_manifest(stamp)
    if not validate_volume_name(volume_name):
        raise BackupError("volume 名が不正です")
    item_path = f"volumes/{volume_name}.tar.gz"
    if find_manifest_item(manifest, item_path) is None:
        raise BackupError("このバックアップに指定の volume は含まれていません")
    volume_meta = next(
        (
            entry
            for entry in manifest.get("volumes", [])
            if isinstance(entry, dict) and entry.get("volume") == volume_name
        ),
        None,
    )
    labels = volume_labels(volume_meta)
    client = app.state.manager.client
    try:
        client.volumes.get(volume_name)
    except Exception:
        try:
            client.volumes.create(name=volume_name, labels=labels)
        except Exception as exc:
            raise BackupError(f"volume を作成できません: {exc}") from None
    try:
        portal_mount = _portal_data_mount(client)
    except BackupError:
        raise
    rel_dir = _backup_rel_to_data()
    archive = f"/portal-data/{rel_dir}/{stamp}/{item_path}"
    volumes_map = {
        portal_mount["source"]: _mount_spec(portal_mount, "/portal-data", "ro"),
        volume_name: {"bind": "/restore-target", "mode": "rw"},
    }
    _run_helper(
        client,
        name=f"devhub-restore-{stamp}-{volume_name}"[:120],
        script=_volume_restore_script(archive),
        volumes=volumes_map,
    )


def _sqlite_ok(path: Path) -> tuple[bool, int | None]:
    try:
        conn = sqlite3.connect(str(path))
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                return False, None
            version = conn.execute("PRAGMA user_version").fetchone()
            return True, int(version[0]) if version else 0
        finally:
            conn.close()
    except Exception:
        return False, None


def _backup_has_git_credentials(path: Path) -> bool:
    try:
        conn = sqlite3.connect(str(path))
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='git_credentials'"
            ).fetchone()
            if not exists:
                return False
            count = conn.execute("SELECT COUNT(*) FROM git_credentials").fetchone()[0]
            return int(count) > 0
        finally:
            conn.close()
    except Exception:
        return True


def restore_portal_db(app, stamp: str, reload_templates_fn=None) -> None:
    """Restore portal.db (and secrets-key when present) from a verified backup."""
    directory, manifest = load_verified_manifest(stamp)
    if find_manifest_item(manifest, "portal.db") is None:
        raise BackupError("このバックアップに portal.db が含まれていません")
    portal_item = safe_backup_path(directory, "portal.db")
    if portal_item is None or not portal_item.is_file():
        raise BackupError("バックアップの portal.db が見つかりません")

    tmpdir = Path(tempfile.mkdtemp(prefix="devhub-restore-"))
    temp_db = tmpdir / "portal.db"
    try:
        shutil.copy2(portal_item, temp_db)
        ok, version = _sqlite_ok(temp_db)
        if not ok:
            raise BackupError("バックアップの portal.db が壊れています")
        if version is not None and version > db.SCHEMA_VERSION:
            raise BackupError("バックアップのスキーマバージョンが新しすぎます")
        # Only a secrets-key listed in the verified manifest may be applied.
        has_key = find_manifest_item(manifest, "secrets-key") is not None
        backup_key = safe_backup_path(directory, "secrets-key") if has_key else None
        if has_key and (backup_key is None or not backup_key.is_file()):
            raise BackupError("バックアップの secrets-key が見つかりません")
        if not has_key and _backup_has_git_credentials(temp_db):
            raise BackupError(
                "secrets-key が無いため Git 認証情報を復号できません。復元を中止しました"
            )

        # Always keep a pre-restore safety backup first.
        try:
            run_backup(app, "manual")
        except Exception as exc:
            raise BackupError(f"復元前の自動バックアップに失敗したため中止しました: {exc}") from None

        if has_key:
            from cryptography.fernet import Fernet

            raw_key = backup_key.read_bytes().strip()
            try:
                Fernet(raw_key)
            except Exception:
                raise BackupError("バックアップの secrets-key が不正です") from None
            current_key = secret_store.key_path()
            current_key.parent.mkdir(parents=True, exist_ok=True)
            temp_key = current_key.parent / f".{current_key.name}.restore-tmp"
            temp_key.write_bytes(raw_key)
            _chmod(temp_key, 0o600)
            os.replace(temp_key, current_key)
            _chmod(current_key, 0o600)

        source = sqlite3.connect(str(temp_db))
        try:
            target = sqlite3.connect(str(cfg.DB_PATH), timeout=30)
            try:
                target.execute("PRAGMA busy_timeout = 30000")
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()

        db.init()
        if reload_templates_fn is not None:
            reload_templates_fn(app)
        db.audit("admin", "restore_portal_db", stamp)
    except Exception as exc:
        try:
            db.audit("admin", "restore_portal_db_failed", f"{stamp} {str(exc)[:300]}")
        except Exception:
            pass
        if isinstance(exc, BackupError):
            raise
        raise BackupError(f"ポータル DB の復元に失敗しました: {str(exc)[:300]}") from None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
