"""Archive import path validation (plan 16)."""

from __future__ import annotations

import io
import tarfile

import pytest

from app.docker_manager import DockerManager, WorkspaceError, _read_bundle_archive


def _manager(cfg):
    return DockerManager(cfg, {})


def _bundle_tar(entries: list[tuple[str, bytes | None, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, kind, body in entries:
            info = tarfile.TarInfo(name)
            if kind == b"symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                archive.addfile(info)
                continue
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


def test_bundle_archive_requires_single_expected_file():
    name = "devhub-bundle-demo.bundle"
    valid = _bundle_tar([(name, b"file", b"# v2 git bundle\n")])
    assert _read_bundle_archive(valid, name) == b"# v2 git bundle\n"

    wrong_name = _bundle_tar([("other.bundle", b"file", b"data")])
    with pytest.raises(WorkspaceError, match="archive layout"):
        _read_bundle_archive(wrong_name, name)

    multiple = _bundle_tar(
        [
            (name, b"file", b"data"),
            ("extra.txt", b"file", b"extra"),
        ]
    )
    with pytest.raises(WorkspaceError, match="archive layout"):
        _read_bundle_archive(multiple, name)

    symlink = _bundle_tar([(name, b"symlink", b"")])
    with pytest.raises(WorkspaceError, match="archive layout"):
        _read_bundle_archive(symlink, name)


def test_valid_tar_listing_entries(cfg):
    manager = _manager(cfg)
    listing = "\n".join(
        [
            "drwxr-xr-x 1000/1000 0 2024-01-01 00:00 .",
            "drwxr-xr-x 1000/1000 0 2024-01-01 00:00 dir",
            "-rw-r--r-- 1000/1000 12 2024-01-01 00:00 file.txt",
            "-rw-r--r-- 1000/1000 12 2024-01-01 00:00 dir/file with spaces.txt",
            "-rw-r--r-- 1000/1000 0 2024-01-01 00:00 ./dir/nested.txt",
            "-rw-r--r-- 1000/1000 3 2024-01-01 00:00 ..hidden-file",
        ]
    )
    manager._validate_tar_listing(listing)  # does not raise


@pytest.mark.parametrize(
    "listing",
    [
        "",
        "   \n\n",
        "-rw-r--r-- owner 1",  # unreadable
        "lrwxrwxrwx 1000/1000 0 2024-01-01 00:00 link -> /etc/passwd",
        "hrw-r--r-- 1000/1000 0 2024-01-01 00:00 hard.link",
        "crw-rw-rw- 1000/1000 1 2024-01-01 00:00 null",
        "brw-rw---- 1000/1000 1 2024-01-01 00:00 sda",
        "-rw-r--r-- 1000/1000 1 2024-01-01 00:00 /etc/passwd",
        "-rw-r--r-- 1000/1000 1 2024-01-01 00:00 ../escape.txt",
        "-rw-r--r-- 1000/1000 1 2024-01-01 00:00 dir/../../escape.txt",
        "-rw-r--r-- 1000/1000 1 2024-01-01 00:00 dir/..",
        "--w-r--r-- 1000/1000 1 2024-01-01 00:00 ..",
    ],
)
def test_invalid_tar_listing_rejected(cfg, listing):
    manager = _manager(cfg)
    with pytest.raises(WorkspaceError):
        manager._validate_tar_listing(listing)


def test_too_many_entries_rejected(cfg):
    manager = _manager(cfg)
    line = "-rw-r--r-- 1000/1000 0 2024-01-01 00:00 file"
    listing = "\n".join([line] * 20001)
    with pytest.raises(WorkspaceError, match="too many entries"):
        manager._validate_tar_listing(listing)


def test_safe_backup_path_rejects_escapes(tmp_path):
    from app import backups

    root = tmp_path / "backup"
    root.mkdir()
    inside = tmp_path / "outside.txt"
    inside.write_text("outside", encoding="utf-8")
    assert backups.safe_backup_path(root, "portal.db") == (root / "portal.db").resolve()
    assert backups.safe_backup_path(root, "volumes/data.tar.gz") == (
        root / "volumes" / "data.tar.gz"
    ).resolve()
    for bad in ("", "/etc/passwd", "../outside.txt", "a/../../outside.txt", "a//b", "a/./b", "a\\b", "C:drive"):
        assert backups.safe_backup_path(root, bad) is None, bad
