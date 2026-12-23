#!/usr/bin/env python3
"""Sync portal-managed shared skills into ~/.config/opencode/skills.

The portal sends a small JSON payload as a 0600 file. Only directories carrying
the DevHub marker are replaced or removed, so skills the user created directly
inside the container are left alone.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MARKER = ".devhub-managed"
MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
# SKILL.md plus up to 64 supporting files, matching platform/app/skills.py.
MAX_FILES = 65
MAX_FILE_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
EXECUTABLE_SUFFIXES = {".sh", ".bash", ".py", ".js", ".mjs", ".cjs", ".ts"}


def safe_path(path: object) -> bool:
    if not isinstance(path, str) or not path or len(path) > 240:
        return False
    if "\x00" in path or "\\" in path or path.startswith("/"):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    if re.match(r"^[A-Za-z]:", path):
        return False
    parts = path.split("/")
    if any(not part or part in {".", ".."} or part.startswith(".") for part in parts):
        return False
    if parts[-1] == "SKILL.md" and path != "SKILL.md":
        return False
    return True


def normalized_skills(raw: object) -> list[tuple[str, dict[str, str]]]:
    if not isinstance(raw, list):
        raise ValueError("skills must be a list")
    seen: set[str] = set()
    result: list[tuple[str, dict[str, str]]] = []
    total_files = 0
    total_bytes = 0
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("skill entry must be an object")
        slug = item.get("slug")
        if not isinstance(slug, str) or len(slug) > 64 or not SLUG_RE.fullmatch(slug):
            raise ValueError(f"invalid skill id: {slug!r}")
        if slug in seen:
            raise ValueError(f"duplicate skill id: {slug}")
        seen.add(slug)
        files = item.get("files")
        if not isinstance(files, dict) or "SKILL.md" not in files:
            raise ValueError(f"{slug}: files must include SKILL.md")
        cleaned: dict[str, str] = {}
        for path, content in files.items():
            if not safe_path(path):
                raise ValueError(f"{slug}: unsafe file path: {path!r}")
            if not isinstance(content, str):
                raise ValueError(f"{slug}: file content must be text: {path}")
            if "\x00" in content:
                raise ValueError(f"{slug}: NUL byte is not allowed: {path}")
            if path in cleaned:
                raise ValueError(f"{slug}: duplicate file path: {path}")
            size = len(content.encode("utf-8"))
            if size > MAX_FILE_BYTES:
                raise ValueError(f"{slug}: file too large: {path}")
            total_files += 1
            total_bytes += size
            if total_files > MAX_FILES:
                raise ValueError("too many skill files")
            if total_bytes > MAX_TOTAL_BYTES:
                raise ValueError("skill payload too large")
            cleaned[path] = content.replace("\r\n", "\n").replace("\r", "\n")
        for path in cleaned:
            parts = path.split("/")
            for index in range(1, len(parts)):
                if "/".join(parts[:index]) in cleaned:
                    raise ValueError(f"{slug}: conflicting file path: {path}")
        result.append((slug, cleaned))
    return result


def write_skill(directory: Path, files: dict[str, str]) -> None:
    directory.mkdir()
    os.chmod(directory, 0o755)
    (directory / MARKER).write_text("managed by DevHub\n", encoding="utf-8")
    for relative, content in files.items():
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        mode = 0o755 if target.suffix.lower() in EXECUTABLE_SUFFIXES else 0o644
        os.chmod(target, mode)


def sync(payload_path: Path) -> None:
    if payload_path.stat().st_size > MAX_PAYLOAD_BYTES:
        raise ValueError("payload file is too large")
    data = json.loads(payload_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("payload must be an object")
    skills = normalized_skills(data.get("skills"))

    home = Path(os.environ.get("HOME") or "/home/dev")
    config_dir = home / ".config" / "opencode"
    skills_dir = config_dir / "skills"
    config_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)

    staging = Path(tempfile.mkdtemp(prefix=".devhub-skills-", dir=str(config_dir)))
    try:
        for slug, files in skills:
            write_skill(staging / slug, files)

        incoming = {slug for slug, _ in skills}
        # Refuse to touch a directory the user created themselves. Validate
        # every target before removing/replacing anything.
        for slug in incoming:
            existing = skills_dir / slug
            if existing.exists() or existing.is_symlink():
                if (
                    existing.is_symlink()
                    or not existing.is_dir()
                    or not (existing / MARKER).is_file()
                ):
                    raise ValueError(
                        f"unmanaged skill directory already exists: {slug}"
                    )

        for entry in list(skills_dir.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            if (entry / MARKER).is_file():
                shutil.rmtree(entry)

        for slug, _ in skills:
            os.replace(staging / slug, skills_dir / slug)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: skills_sync.py <payload.json>", file=sys.stderr)
        return 2
    try:
        sync(Path(argv[1]))
    except Exception as exc:
        print(f"skills sync failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
