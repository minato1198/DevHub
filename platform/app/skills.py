"""Shared OpenCode skills: validation, SKILL.md rendering and archive import.

A skill is identified by a lowercase kebab-case slug. The portal stores the
SKILL.md metadata/body separately from supporting text files, then stages a
directory layout the OpenCode ``skills`` discovery understands:

    ~/.config/opencode/skills/<slug>/SKILL.md
    ~/.config/opencode/skills/<slug>/<supporting files>
"""

from __future__ import annotations

import io
import json
import re
import stat
import zipfile
from pathlib import PurePosixPath

SKILL_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_SKILL_ID = 64
MAX_NAME = 80
MAX_DESCRIPTION = 500
MAX_BODY_BYTES = 256 * 1024
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_UNCOMPRESSED = 2 * 1024 * 1024
MAX_FILES = 64
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_FILE_BYTES = 1024 * 1024


class SkillValidationError(ValueError):
    """A user-facing validation error for a shared skill."""


def validate_skill_id(value: str) -> str:
    skill_id = (value or "").strip().lower()
    if (
        not skill_id
        or len(skill_id) > MAX_SKILL_ID
        or not SKILL_ID_RE.fullmatch(skill_id)
    ):
        raise SkillValidationError(
            "スキル ID は 1〜64 文字の小文字英数字とハイフンで、先頭と末尾は英数字にしてください"
        )
    return skill_id


def _single_line(value: str, label: str, limit: int) -> str:
    text = (value or "").strip()
    if not text:
        raise SkillValidationError(f"{label}は必須です")
    if len(text) > limit:
        raise SkillValidationError(f"{label}は {limit} 文字以内にしてください")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise SkillValidationError(f"{label}に制御文字や改行は使えません")
    return text


def validate_metadata(name: str, description: str) -> tuple[str, str]:
    return (
        _single_line(name, "表示名", MAX_NAME),
        _single_line(description, "説明", MAX_DESCRIPTION),
    )


def validate_body(body: str) -> str:
    if not isinstance(body, str):
        raise SkillValidationError("スキル本文が不正です")
    text = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise SkillValidationError("スキル本文は必須です")
    if "\x00" in text:
        raise SkillValidationError("スキル本文に NUL 文字は使えません")
    if len(text.encode("utf-8")) > MAX_BODY_BYTES:
        raise SkillValidationError(
            f"スキル本文は {MAX_BODY_BYTES // 1024} KiB 以内にしてください"
        )
    return text


def validate_supporting_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise SkillValidationError("補助ファイルのパスが空です")
    path = path.replace("\\", "/")
    if "\x00" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise SkillValidationError(f"補助ファイルのパスが不正です: {path[:120]}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise SkillValidationError(f"補助ファイルのパスに制御文字は使えません: {path[:120]}")
    if len(path) > 240:
        raise SkillValidationError(f"補助ファイルのパスが長すぎます: {path[:120]}")
    parts = path.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        raise SkillValidationError(f"補助ファイルのパスが不正です: {path[:120]}")
    if any(part.startswith(".") for part in parts):
        raise SkillValidationError(
            f"補助ファイルに隠しファイルは使えません: {path[:120]}"
        )
    if path == "SKILL.md" or PurePosixPath(path).name == "SKILL.md":
        raise SkillValidationError("SKILL.md はスキル本文として編集してください")
    return path


def validate_supporting_files(files: dict[str, str] | list[tuple[str, str]]) -> dict[str, str]:
    if isinstance(files, dict):
        items = list(files.items())
    else:
        items = list(files)
    if len(items) > MAX_FILES:
        raise SkillValidationError(f"補助ファイルは {MAX_FILES} 個までです")
    cleaned: dict[str, str] = {}
    total = 0
    for raw_path, raw_content in items:
        path = validate_supporting_path(str(raw_path))
        if path in cleaned:
            raise SkillValidationError(f"補助ファイルのパスが重複しています: {path}")
        if not isinstance(raw_content, str):
            raise SkillValidationError(f"補助ファイルはテキストのみ対応しています: {path}")
        if "\x00" in raw_content:
            raise SkillValidationError(f"補助ファイルに NUL 文字は使えません: {path}")
        content = raw_content.replace("\r\n", "\n").replace("\r", "\n")
        size = len(content.encode("utf-8"))
        if size > MAX_FILE_BYTES:
            raise SkillValidationError(
                f"補助ファイルは 1 個 {MAX_FILE_BYTES // 1024} KiB 以内にしてください: {path}"
            )
        total += size
        if total > MAX_TOTAL_FILE_BYTES:
            raise SkillValidationError(
                f"補助ファイルの合計は {MAX_TOTAL_FILE_BYTES // 1024} KiB 以内にしてください"
            )
        cleaned[path] = content
    # A path cannot be both a file and a parent directory of another file.
    for path in cleaned:
        parts = path.split("/")
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index])
            if prefix in cleaned:
                raise SkillValidationError(
                    f"補助ファイルのパスがファイルとディレクトリで競合しています: {prefix}"
                )
    return cleaned


def _yaml_quote(value: str) -> str:
    # JSON double-quoted strings are valid YAML double-quoted scalars.
    return json.dumps(value, ensure_ascii=False)


def render_skill_md(name: str, description: str, body: str) -> str:
    """Build the exact SKILL.md OpenCode reads for one shared skill."""
    name, description = validate_metadata(name, description)
    body = validate_body(body)
    return (
        "---\n"
        f"name: {_yaml_quote(name)}\n"
        f"description: {_yaml_quote(description)}\n"
        "---\n\n"
        f"{body}\n"
    )


def _parse_scalar(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            parsed = json.loads(value)
            if isinstance(parsed, str):
                return parsed
        except json.JSONDecodeError:
            pass
        return value[1:-1]
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def _parse_block(lines: list[str], style: str) -> str:
    nonblank = [line for line in lines if line.strip()]
    indent = min(
        (len(line) - len(line.lstrip(" ")) for line in nonblank), default=0
    )
    stripped = [line[indent:] if line.strip() else "" for line in lines]
    if style.startswith(">"):
        return " ".join(part.strip() for part in stripped if part.strip())
    return "\n".join(stripped).strip()


def parse_skill_md(text: str) -> dict[str, str]:
    """Parse a portable SKILL.md frontmatter into name/description/body.

    Only the fields DevHub needs are interpreted; extra frontmatter is ignored.
    """
    if not isinstance(text, str):
        raise SkillValidationError("SKILL.md はテキストである必要があります")
    raw = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = raw.split("\n")
    if not lines or lines[0].strip() != "---":
        raise SkillValidationError("SKILL.md の先頭に YAML frontmatter (---) が必要です")
    closing = None
    for index in range(1, len(lines)):
        if lines[index].strip() in {"---", "..."}:
            closing = index
            break
    if closing is None:
        raise SkillValidationError("SKILL.md の frontmatter が閉じられていません")
    front = lines[1:closing]
    body = "\n".join(lines[closing + 1 :]).strip()

    fields: dict[str, str] = {}
    index = 0
    while index < len(front):
        line = front[index]
        index += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith((" ", "\t")) or ":" not in line:
            continue
        key, raw_value = line.split(":", 1)
        key = key.strip()
        if key not in {"name", "description"}:
            continue
        raw_value = raw_value.strip()
        if raw_value in {"|", "|-", "|+", ">", ">-", ">+"}:
            block: list[str] = []
            while index < len(front) and (
                front[index].startswith((" ", "\t")) or not front[index].strip()
            ):
                block.append(front[index])
                index += 1
            fields[key] = _parse_block(block, raw_value)
        else:
            fields[key] = _parse_scalar(raw_value)

    return {
        "name": fields.get("name", ""),
        "description": fields.get("description", ""),
        "body": body,
    }


def _safe_zip_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if not isinstance(name, str) or "\x00" in name:
        raise SkillValidationError("ZIP に不正なファイル名が含まれています")
    if "\\" in name:
        raise SkillValidationError(f"ZIP のファイル名にバックスラッシュは使えません: {name[:120]}")
    path = name.rstrip("/") if info.is_dir() else name
    if not path:
        return ""
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise SkillValidationError(f"ZIP に絶対パスが含まれています: {name[:120]}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise SkillValidationError(f"ZIP に不正なパスが含まれています: {name[:120]}")
    mode = (info.external_attr >> 16) & 0xFFFF
    if stat.S_ISLNK(mode):
        raise SkillValidationError(f"ZIP にシンボリックリンクが含まれています: {name[:120]}")
    return path


def parse_skill_archive(data: bytes) -> dict:
    """Read a ZIP containing one skill directory (SKILL.md + optional files)."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise SkillValidationError("ZIP ファイルが空です")
    if len(data) > MAX_ARCHIVE_BYTES:
        raise SkillValidationError(
            f"ZIP は {MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB 以内にしてください"
        )
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise SkillValidationError("ZIP ファイルを読み込めませんでした") from None

    contents: dict[str, bytes] = {}
    declared_total = 0
    try:
        with archive:
            infos = archive.infolist()
            if len(infos) > MAX_FILES + 8:
                raise SkillValidationError(f"ZIP のファイル数が多すぎます (最大 {MAX_FILES + 1})")
            for info in infos:
                if info.flag_bits & 0x1:
                    raise SkillValidationError("暗号化された ZIP は読み込めません")
                path = _safe_zip_name(info)
                if not path or info.is_dir():
                    continue
                parts = path.split("/")
                if parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
                    continue
                if any(part.startswith(".") for part in parts):
                    continue
                if info.file_size > MAX_ARCHIVE_UNCOMPRESSED:
                    raise SkillValidationError("ZIP の展開後のサイズが大きすぎます")
                declared_total += int(info.file_size)
                if declared_total > MAX_ARCHIVE_UNCOMPRESSED:
                    raise SkillValidationError("ZIP の展開後のサイズが大きすぎます")
                try:
                    with archive.open(info) as handle:
                        payload = handle.read(MAX_ARCHIVE_UNCOMPRESSED + 1)
                except (RuntimeError, zipfile.BadZipFile, OSError):
                    raise SkillValidationError("ZIP の内容を読み込めませんでした") from None
                if len(payload) > MAX_ARCHIVE_UNCOMPRESSED:
                    raise SkillValidationError("ZIP の展開後のサイズが大きすぎます")
                if path in contents:
                    raise SkillValidationError(f"ZIP に同じパスが複数あります: {path}")
                contents[path] = payload
    except SkillValidationError:
        raise
    except (zipfile.BadZipFile, OSError):
        raise SkillValidationError("ZIP の内容を読み込めませんでした") from None

    skill_candidates = [
        path
        for path in contents
        if path == "SKILL.md" or path.endswith("/SKILL.md")
    ]
    if not skill_candidates:
        raise SkillValidationError("ZIP に SKILL.md が含まれていません")
    if len(skill_candidates) != 1:
        raise SkillValidationError("ZIP には SKILL.md を 1 つだけ含めてください")
    entry = skill_candidates[0]
    root = entry.rsplit("/", 1)[0] if "/" in entry else ""
    try:
        main_text = contents[entry].decode("utf-8")
    except UnicodeDecodeError:
        raise SkillValidationError("SKILL.md は UTF-8 テキストである必要があります") from None
    parsed = parse_skill_md(main_text)
    name, description = validate_metadata(parsed["name"], parsed["description"])
    body = validate_body(parsed["body"])

    supporting: dict[str, str] = {}
    prefix = f"{root}/" if root else ""
    for path, raw in contents.items():
        if path == entry:
            continue
        if root and not path.startswith(prefix):
            continue
        relative = path[len(prefix) :] if root else path
        if relative == "SKILL.md" or PurePosixPath(relative).name == "SKILL.md":
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise SkillValidationError(
                f"補助ファイルは UTF-8 テキストのみ対応しています: {relative[:120]}"
            ) from None
        supporting[relative] = text
    supporting = validate_supporting_files(supporting)

    slug_hint = ""
    if root:
        candidate = root.rsplit("/", 1)[-1].strip().lower()
        if candidate and len(candidate) <= MAX_SKILL_ID and SKILL_ID_RE.fullmatch(candidate):
            slug_hint = candidate
    return {
        "slug_hint": slug_hint,
        "name": name,
        "description": description,
        "body": body,
        "files": supporting,
    }


def build_sync_payload(entries: list[dict]) -> list[dict]:
    """Turn DB rows into the payload understood by devhub-skills-sync.py."""
    result: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        slug = validate_skill_id(str(entry.get("slug", "")))
        if slug in seen:
            raise SkillValidationError(f"スキル ID が重複しています: {slug}")
        seen.add(slug)
        files = {"SKILL.md": render_skill_md(entry["name"], entry["description"], entry["body"])}
        raw_files = entry.get("files") or []
        pairs: list[tuple[str, str]] = []
        for item in raw_files:
            if isinstance(item, dict) or hasattr(item, "keys"):
                pairs.append((item["path"], item["content"]))
            else:
                pairs.append((item[0], item[1]))
        files.update(validate_supporting_files(pairs))
        result.append({"slug": slug, "files": files})
    return result
