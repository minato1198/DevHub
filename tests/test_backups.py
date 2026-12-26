"""Backup/restore pure logic and download route validation (plan 10/16)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import backups, db

from conftest import current_csrf, login_ok


def test_stamp_and_volume_name_validation():
    assert backups.validate_stamp("20250102T030405Z")
    assert not backups.validate_stamp("20250102T030405")
    assert not backups.validate_stamp("20250102T030405z")
    assert not backups.validate_stamp("20251301T000000Z")
    assert not backups.validate_stamp("20250230T000000Z")
    assert not backups.validate_stamp("../../20250102T030405Z")
    assert not backups.validate_stamp(None)
    when = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert backups.new_stamp(when) == "20250102T030405Z"

    assert backups.validate_volume_name("devhub-home-alice")
    assert backups.validate_volume_name("devhub_home.alice-1")
    for bad in ("", "-leading", "has space", "slash/name", "a" * 129, "日本語"):
        assert not backups.validate_volume_name(bad), bad


def test_manifest_write_and_verify(tmp_path):
    stamp = "20250102T030405Z"
    directory = tmp_path / stamp
    directory.mkdir()
    (directory / "portal.db").write_bytes(b"sqlite-data")
    (directory / "volumes").mkdir()
    (directory / "volumes" / "devhub-home-alice.tar.gz").write_bytes(b"tar-archive")
    (directory / "secrets-key").write_bytes(b"key-material")

    manifest = backups.write_manifest(
        directory,
        stamp=stamp,
        created_at="2025-01-02T03:04:05+00:00",
        schema_version=8,
        volumes=[{"name": "devhub-home-alice", "volume": "devhub-home-alice", "labels": {"devhub.managed": "true"}}],
    )
    paths = {item["path"] for item in manifest["items"]}
    assert paths == {"portal.db", "secrets-key", "volumes/devhub-home-alice.tar.gz"}
    assert manifest["format"] == backups.BACKUP_FORMAT
    assert manifest["stamp"] == stamp
    assert manifest["schema_version"] == 8
    assert manifest["volumes"][0]["volume"] == "devhub-home-alice"
    assert backups.find_manifest_item(manifest, "portal.db")["size"] == len(b"sqlite-data")

    verified = backups.verify_manifest(directory, expected_stamp=stamp)
    assert verified["stamp"] == stamp
    with pytest.raises(backups.BackupError):
        backups.verify_manifest(directory, expected_stamp="20250103T000000Z")


def test_manifest_verify_detects_tampering_and_unsafe_paths(tmp_path):
    stamp = "20250102T030405Z"
    directory = tmp_path / stamp
    directory.mkdir()
    (directory / "portal.db").write_bytes(b"original")
    backups.write_manifest(directory, stamp=stamp)

    # Missing manifest
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(backups.BackupError, match="manifest"):
        backups.verify_manifest(empty)

    # Corrupt manifest JSON
    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "manifest.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(backups.BackupError, match="読めません"):
        backups.verify_manifest(corrupt)

    # Tampered content (same size) is caught by sha256.
    target = directory / "portal.db"
    original = target.read_bytes()
    target.write_bytes(b"tampered")
    with pytest.raises(backups.BackupError, match="sha256|サイズ"):
        backups.verify_manifest(directory)
    target.write_bytes(original)
    assert backups.verify_manifest(directory)["stamp"] == stamp

    # Size mismatch is caught.
    target.write_bytes(b"short")
    with pytest.raises(backups.BackupError, match="サイズ"):
        backups.verify_manifest(directory)
    target.write_bytes(original)

    # Missing payload file is caught.
    target.unlink()
    with pytest.raises(backups.BackupError, match="欠損"):
        backups.verify_manifest(directory)
    target.write_bytes(original)

    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Manifest item pointing outside the backup dir is rejected.
    bad = json.loads(json.dumps(manifest))
    bad["items"].append({"path": "../outside.txt", "size": 0, "sha256": "0" * 64})
    manifest_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(backups.BackupError):
        backups.verify_manifest(directory)

    # Absolute path is rejected.
    bad = json.loads(json.dumps(manifest))
    bad["items"] = [{"path": "/etc/passwd", "size": 0, "sha256": "0" * 64}]
    manifest_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(backups.BackupError):
        backups.verify_manifest(directory)

    # Wrong format is rejected.
    bad = json.loads(json.dumps(manifest))
    bad["format"] = 99
    manifest_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(backups.BackupError, match="形式"):
        backups.verify_manifest(directory)

    # Invalid stamp inside manifest.
    bad = json.loads(json.dumps(manifest))
    bad["stamp"] = "bad-stamp"
    manifest_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(backups.BackupError, match="stamp"):
        backups.verify_manifest(directory)


def test_snapshot_sqlite_is_consistent_while_wal_active(tmp_path):
    source_path = tmp_path / "live.db"
    source = sqlite3.connect(str(source_path))
    try:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT)")
        source.executemany(
            "INSERT INTO items(value) VALUES(?)", [(f"row-{i}",) for i in range(200)]
        )
        source.commit()
        # Keep a write in the WAL (not checkpointed) and keep the connection open.
        source.execute("INSERT INTO items(value) VALUES('latest')")
        source.commit()
        snapshot = tmp_path / "snapshot.db"
        backups.snapshot_sqlite(source_path, snapshot)
        conn = sqlite3.connect(str(snapshot))
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            latest = conn.execute("SELECT value FROM items WHERE value='latest'").fetchone()
        finally:
            conn.close()
        assert integrity == "ok"
        assert count == 201
        assert latest is not None
    finally:
        source.close()


def test_select_prunable_keeps_newest_ok_runs_only():
    runs = [
        {"stamp": "20250105T000000Z", "status": "ok"},
        {"stamp": "20250104T000000Z", "status": "failed"},
        {"stamp": "20250103T000000Z", "status": "ok"},
        {"stamp": "20250102T000000Z", "status": "running"},
        {"stamp": "20250101T000000Z", "status": "ok"},
        {"stamp": "20241231T000000Z", "status": "ok"},
    ]
    prunable = backups.select_prunable(runs, 2)
    assert [row["stamp"] for row in prunable] == [
        "20250101T000000Z",
        "20241231T000000Z",
    ]
    assert all(row["status"] == "ok" for row in prunable)
    # Keep is clamped to at least 1.
    assert [r["stamp"] for r in backups.select_prunable(runs, 0)] == [
        "20250103T000000Z",
        "20250101T000000Z",
        "20241231T000000Z",
    ]
    assert backups.select_prunable([], 3) == []


def test_backup_settings_and_due():
    values, error = backups.validate_backup_settings("true", "24", "7")
    assert error is None
    assert values == {
        "backup_enabled": "true",
        "backup_interval_hours": "24",
        "backup_keep": "7",
    }
    values, error = backups.validate_backup_settings("", " 168 ", " 60 ")
    assert error is None
    assert values["backup_enabled"] == "false"
    assert values["backup_interval_hours"] == "168"
    assert values["backup_keep"] == "60"
    for enabled, interval, keep in (
        ("true", "0", "7"),
        ("true", "169", "7"),
        ("true", "abc", "7"),
        ("true", "24", "0"),
        ("true", "24", "61"),
        ("true", "24", "x"),
    ):
        values, error = backups.validate_backup_settings(enabled, interval, keep)
        assert values is None and error

    now = datetime(2025, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    assert backups.backup_due({"backup_enabled": "false"}, None, now) is False
    assert backups.backup_due({"backup_enabled": "true"}, None, now) is True
    started = now - timedelta(hours=23)
    recent = {"status": "ok", "started_at": started.isoformat()}
    assert backups.backup_due({"backup_enabled": "true", "backup_interval_hours": "24"}, recent, now) is False
    old = {"status": "ok", "started_at": (now - timedelta(hours=25)).isoformat()}
    assert backups.backup_due({"backup_enabled": "true", "backup_interval_hours": "24"}, old, now) is True
    failed_recent = {"status": "failed", "started_at": (now - timedelta(minutes=30)).isoformat()}
    assert backups.backup_due({"backup_enabled": "true"}, failed_recent, now) is False
    failed_old = {"status": "failed", "started_at": (now - timedelta(minutes=61)).isoformat()}
    assert backups.backup_due({"backup_enabled": "true"}, failed_old, now) is True


def _make_backup(cfg, stamp: str, files: dict[str, bytes]) -> Path:
    directory = Path(cfg.BACKUP_DIR) / stamp
    directory.mkdir(parents=True, exist_ok=True)
    for relative, content in files.items():
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    db.start_backup_run(stamp, "manual")
    db.finish_backup_run(stamp, True, size_bytes=sum(len(v) for v in files.values()))
    backups.write_manifest(directory, stamp=stamp, schema_version=db.SCHEMA_VERSION)
    return directory


def test_backup_download_route_only_allows_manifest_items(cfg, client):
    stamp = "20250102T030405Z"
    directory = _make_backup(
        cfg,
        stamp,
        {
            "portal.db": b"portal-db-bytes",
            "volumes/devhub-home-alice.tar.gz": b"volume-archive",
            "not-in-manifest.txt": b"should-not-download",
        },
    )
    # Remove the extra file from the manifest but leave it on disk.
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["items"] = [item for item in manifest["items"] if item["path"] != "not-in-manifest.txt"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    login_ok(client)
    allowed = client.get(f"/admin/backups/{stamp}/file/portal.db")
    assert allowed.status_code == 200
    assert allowed.content == b"portal-db-bytes"

    allowed_volume = client.get(
        f"/admin/backups/{stamp}/file/volumes/devhub-home-alice.tar.gz"
    )
    assert allowed_volume.status_code == 200
    assert allowed_volume.content == b"volume-archive"

    # On-disk file not listed in manifest is not downloadable.
    assert client.get(f"/admin/backups/{stamp}/file/not-in-manifest.txt").status_code == 404
    # Missing item and traversal attempts are 404.
    assert client.get(f"/admin/backups/{stamp}/file/missing.bin").status_code == 404
    assert client.get(f"/admin/backups/{stamp}/file/volumes%2F..%2F..%2Fsecret.txt").status_code == 404
    # Invalid stamp is 404.
    assert client.get(f"/admin/backups/bad-stamp/file/portal.db").status_code == 404
    # Listing page renders the backup and its manifest items.
    page = client.get("/admin/backups")
    assert page.status_code == 200
    assert stamp in page.text


def test_volume_labels_filters_untrusted_manifest_values():
    assert backups.volume_labels({"labels": {"devhub.workspace": "devhub-ws-a"}}) == {
        "devhub.workspace": "devhub-ws-a"
    }
    assert backups.volume_labels({"labels": {"ok": "1", "num": 2, 3: "bad"}}) == {"ok": "1"}
    assert backups.volume_labels({"labels": ["not", "a", "dict"]}) == {}
    assert backups.volume_labels("not-a-dict") == {}


def test_backup_metadata_uses_resolved_secrets_key_path(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "SECRETS_KEY_FILE", Path("keys") / "secrets-key")
    resolved = Path(cfg.DATA_DIR) / "keys" / "secrets-key"
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_bytes(b"resolved-key")
    # A stale file at the old default location must not be backed up instead.
    (Path(cfg.DATA_DIR) / "secrets-key").write_bytes(b"stale-key")

    partial = tmp_path / "partial"
    partial.mkdir()
    backups._write_metadata_files(partial)
    assert (partial / "secrets-key").read_bytes() == b"resolved-key"


def test_volume_restore_script_stages_extraction_before_swap():
    script = backups._volume_restore_script(
        "/portal-data/backups/stamp/volumes/v.tar.gz"
    )
    assert 'tar xzf /portal-data/backups/stamp/volumes/v.tar.gz -C "$stage"' in script
    assert script.index("tar xzf") < script.index('for entry in "$target"/*')
    assert "find /restore-target" not in script
    restore_helper = script.split("restore_old() {", 1)[1].split("\n}", 1)[0]
    assert 'mv -- "$entry" "$target"/' in restore_helper
    assert 'rmdir -- "$old_dir"' in restore_helper
    assert "rm -rf" not in restore_helper


def test_restore_portal_db_ignores_unmanifested_secrets_key(cfg):
    from cryptography.fernet import Fernet

    stamp = "20250106T030405Z"
    directory = Path(cfg.BACKUP_DIR) / stamp
    directory.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(directory / "portal.db"))
    conn.execute("CREATE TABLE git_credentials(id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO git_credentials(id) VALUES (1)")
    conn.commit()
    conn.close()
    db.start_backup_run(stamp, "manual")
    db.finish_backup_run(stamp, True, size_bytes=1)
    backups.write_manifest(directory, stamp=stamp, schema_version=db.SCHEMA_VERSION)
    # A valid key on disk that is not listed in the manifest must not be used.
    (directory / "secrets-key").write_bytes(Fernet.generate_key())

    with pytest.raises(backups.BackupError, match="secrets-key"):
        backups.restore_portal_db(None, stamp)


def test_restore_portal_db_writes_secrets_key_to_resolved_path(cfg, client, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(cfg, "SECRETS_KEY_FILE", Path("keys") / "secrets-key")
    key = Fernet.generate_key()
    stamp = "20250107T030405Z"
    directory = Path(cfg.BACKUP_DIR) / stamp
    directory.mkdir(parents=True, exist_ok=True)
    backups.snapshot_sqlite(Path(cfg.DB_PATH), directory / "portal.db")
    (directory / "secrets-key").write_bytes(key)
    (directory / "secrets-key").chmod(0o600)
    db.start_backup_run(stamp, "manual")
    db.finish_backup_run(stamp, True, size_bytes=1)
    backups.write_manifest(directory, stamp=stamp, schema_version=db.SCHEMA_VERSION)
    # Pre-restore safety backup is exercised elsewhere; stub it for this check.
    monkeypatch.setattr(backups, "run_backup", lambda app, trigger: stamp)

    backups.restore_portal_db(client.app, stamp)

    target = Path(cfg.DATA_DIR) / "keys" / "secrets-key"
    assert target.read_bytes().strip() == key
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_restore_portal_db_rejects_bad_backups_before_docker(cfg, client):
    # Missing portal.db item in manifest
    stamp = "20250102T030405Z"
    directory = _make_backup(cfg, stamp, {"volumes/other.tar.gz": b"x"})
    with pytest.raises(backups.BackupError, match="portal.db"):
        backups.restore_portal_db(client.app, stamp)

    # Corrupt portal.db
    stamp2 = "20250103T030405Z"
    _make_backup(cfg, stamp2, {"portal.db": b"not a sqlite database"})
    with pytest.raises(backups.BackupError, match="壊れています"):
        backups.restore_portal_db(client.app, stamp2)

    # Newer schema version than this portal supports
    stamp3 = "20250104T030405Z"
    dir3 = Path(cfg.BACKUP_DIR) / stamp3
    dir3.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(dir3 / "portal.db"))
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    db.start_backup_run(stamp3, "manual")
    db.finish_backup_run(stamp3, True, size_bytes=1)
    backups.write_manifest(dir3, stamp=stamp3, schema_version=db.SCHEMA_VERSION + 1)
    with pytest.raises(backups.BackupError, match="新しすぎます"):
        backups.restore_portal_db(client.app, stamp3)

    # Git credentials present without secrets-key must abort restore.
    stamp4 = "20250105T030405Z"
    dir4 = Path(cfg.BACKUP_DIR) / stamp4
    dir4.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(dir4 / "portal.db"))
    conn.execute("CREATE TABLE git_credentials(id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO git_credentials(id) VALUES (1)")
    conn.commit()
    conn.close()
    db.start_backup_run(stamp4, "manual")
    db.finish_backup_run(stamp4, True, size_bytes=1)
    backups.write_manifest(dir4, stamp=stamp4, schema_version=db.SCHEMA_VERSION)
    with pytest.raises(backups.BackupError, match="secrets-key"):
        backups.restore_portal_db(client.app, stamp4)
    assert directory is not None


def test_backup_settings_route_range_validation(cfg, client):
    login_ok(client)
    token = current_csrf(client, "/admin/backups")
    bad = client.post(
        "/admin/backups/settings",
        data={
            "csrf": token,
            "backup_enabled": "true",
            "backup_interval_hours": "0",
            "backup_keep": "7",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 200
    assert "1〜168" in bad.text
    assert db.get_settings()["backup_interval_hours"] == "24"

    good = client.post(
        "/admin/backups/settings",
        data={
            "csrf": token,
            "backup_enabled": "true",
            "backup_interval_hours": "12",
            "backup_keep": "5",
        },
        follow_redirects=False,
    )
    assert good.status_code == 303
    settings = db.get_settings()
    assert settings["backup_interval_hours"] == "12"
    assert settings["backup_keep"] == "5"
