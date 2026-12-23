"""Shared OpenCode skills: validation, ZIP import, DB, UI and sync tests."""

from __future__ import annotations

import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import urllib.parse
import zipfile
from pathlib import Path

import pytest

from app import db, skills

from conftest import ROOT, create_user, current_csrf, login_ok

SYNC_SCRIPT = ROOT / "base" / "devhub-skills-sync.py"


def _skill_md(name: str = "Release Helper", description: str = "Helps release") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n# Steps\n\n1. Run tests\n"


def _zip_bytes(entries: dict[str, str | bytes], *, symlink: str | None = None) -> bytes:
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in entries.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o644 << 16
            if isinstance(value, bytes):
                archive.writestr(info, value)
            else:
                archive.writestr(info, value.encode("utf-8"))
        if symlink is not None:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "target")
    return bio.getvalue()


def _add_skill(slug: str = "git-release", **kwargs) -> int:
    return db.create_skill(
        slug,
        kwargs.get("name", "Release Helper"),
        kwargs.get("description", "Helps release"),
        kwargs.get("body", "# Steps\n\n1. Run tests"),
        kwargs.get("files"),
    )


# ------------------------------------------------------------------ validation


def test_skill_id_metadata_and_body_validation():
    assert skills.validate_skill_id(" git-release ") == "git-release"
    for bad in ("", "  ", "-leading", "trailing-", "under_score", "../evil", "a/b", "x" * 65):
        with pytest.raises(skills.SkillValidationError):
            skills.validate_skill_id(bad)
    # Single-character slug is allowed by the pattern used in the model.
    assert skills.validate_skill_id("x") == "x"

    assert skills.validate_metadata(" My Skill ", " Does things ") == ("My Skill", "Does things")
    with pytest.raises(skills.SkillValidationError):
        skills.validate_metadata("", "desc")
    with pytest.raises(skills.SkillValidationError):
        skills.validate_metadata("line\nbreak", "desc")
    with pytest.raises(skills.SkillValidationError):
        skills.validate_metadata("name", "x" * (skills.MAX_DESCRIPTION + 1))
    with pytest.raises(skills.SkillValidationError):
        skills.validate_metadata("x" * (skills.MAX_NAME + 1), "desc")

    assert skills.validate_body(" a\r\nb ") == "a\nb"
    for bad in ("", "  ", "bad\x00body"):
        with pytest.raises(skills.SkillValidationError):
            skills.validate_body(bad)
    with pytest.raises(skills.SkillValidationError):
        skills.validate_body("x" * (skills.MAX_BODY_BYTES + 1))


def test_supporting_file_path_validation():
    cleaned = skills.validate_supporting_files(
        {"scripts/run.sh": "#!/bin/sh\necho hi\n", "references\\guide.md": "guide"}
    )
    assert cleaned == {"scripts/run.sh": "#!/bin/sh\necho hi\n", "references/guide.md": "guide"}

    for bad in (
        "",
        "../escape.txt",
        "scripts/../../escape.txt",
        "/etc/passwd",
        "C:/windows/system32",
        "scripts//run.sh",
        "scripts/./run.sh",
        "scripts/bad\nname.txt",
        ".hidden",
        "scripts/.env",
        "SKILL.md",
        "nested/SKILL.md",
    ):
        with pytest.raises(skills.SkillValidationError):
            skills.validate_supporting_files({bad: "x"})

    with pytest.raises(skills.SkillValidationError):
        skills.validate_supporting_files({"scripts": "file", "scripts/run.sh": "x"})
    with pytest.raises(skills.SkillValidationError):
        skills.validate_supporting_files([("a.txt", "x"), ("a.txt", "y")])
    with pytest.raises(skills.SkillValidationError):
        skills.validate_supporting_files({"a.txt": "bad\x00"})
    with pytest.raises(skills.SkillValidationError):
        skills.validate_supporting_files({"a.txt": "x" * (skills.MAX_FILE_BYTES + 1)})
    too_many = {f"f{i}.txt": "x" for i in range(skills.MAX_FILES + 1)}
    with pytest.raises(skills.SkillValidationError):
        skills.validate_supporting_files(too_many)
    too_big = {f"f{i}.txt": "x" * skills.MAX_FILE_BYTES for i in range(6)}
    with pytest.raises(skills.SkillValidationError):
        skills.validate_supporting_files(too_big)


def test_render_and_parse_skill_md_roundtrip():
    rendered = skills.render_skill_md("Release Helper", "Helps \"release\"", "# Steps\n\nRun tests")
    assert rendered.startswith("---\nname: \"Release Helper\"\n")
    assert rendered.endswith("# Steps\n\nRun tests\n")
    parsed = skills.parse_skill_md(rendered)
    assert parsed == {
        "name": "Release Helper",
        "description": 'Helps "release"',
        "body": "# Steps\n\nRun tests",
    }

    folded = (
        "---\n"
        "name: 'Folded skill'\n"
        "description: >-\n"
        "  first line\n"
        "  second line\n"
        "license: MIT\n"
        "---\n"
        "Body text\n"
    )
    parsed = skills.parse_skill_md(folded)
    assert parsed["name"] == "Folded skill"
    assert parsed["description"] == "first line second line"
    assert parsed["body"] == "Body text"

    for bad in ("no frontmatter\nbody", "---\nname: x\nbody without close"):
        with pytest.raises(skills.SkillValidationError):
            skills.parse_skill_md(bad)


def test_parse_skill_archive_success_and_rejections():
    archive = _zip_bytes(
        {
            "skill-pack/SKILL.md": _skill_md(),
            "skill-pack/scripts/run.sh": "#!/bin/sh\necho ok\n",
            "skill-pack/references/guide.md": "guide",
            "__MACOSX/skill-pack/._SKILL.md": b"junk",
            "skill-pack/.DS_Store": b"junk",
            "other/unrelated.txt": "ignored",
        }
    )
    parsed = skills.parse_skill_archive(archive)
    assert parsed["slug_hint"] == "skill-pack"
    assert parsed["name"] == "Release Helper"
    assert parsed["description"] == "Helps release"
    assert parsed["body"] == "# Steps\n\n1. Run tests"
    assert parsed["files"] == {
        "scripts/run.sh": "#!/bin/sh\necho ok\n",
        "references/guide.md": "guide",
    }

    # SKILL.md at the ZIP root has no slug hint and accepts supporting files.
    root_archive = _zip_bytes({"SKILL.md": _skill_md(), "notes.txt": "hello"})
    parsed = skills.parse_skill_archive(root_archive)
    assert parsed["slug_hint"] == ""
    assert parsed["files"] == {"notes.txt": "hello"}

    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(b"")
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(b"not a zip")
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(_zip_bytes({"readme.txt": "no skill"}))
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(
            _zip_bytes({"a/SKILL.md": _skill_md(), "b/SKILL.md": _skill_md()})
        )
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(_zip_bytes({"../evil/SKILL.md": _skill_md()}))
    # zipfile normalizes backslashes on write, so exercise the guard directly.
    backslash_info = zipfile.ZipInfo("pack")
    backslash_info.filename = "pack\\SKILL.md"
    with pytest.raises(skills.SkillValidationError):
        skills._safe_zip_name(backslash_info)
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(_zip_bytes({"pack/SKILL.md": _skill_md()}, symlink="pack/link"))
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(
            _zip_bytes({"pack/SKILL.md": _skill_md(), "pack/scripts/run.bin": b"\xff\xfe\x00"})
        )
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(
            _zip_bytes({"pack/SKILL.md": _skill_md(), "pack/nested/SKILL.md": _skill_md()})
        )
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(_zip_bytes({"pack/SKILL.md": "---\nname: x\n---\n"}))
    with pytest.raises(skills.SkillValidationError):
        skills.parse_skill_archive(b"PK" + b"0" * (skills.MAX_ARCHIVE_BYTES + 1))


def test_build_sync_payload_renders_skill_and_files():
    rows = [
        {
            "slug": "git-release",
            "name": "Release Helper",
            "description": "Helps release",
            "body": "# Steps\n\nRun tests",
            "files": [{"path": "scripts/run.sh", "content": "#!/bin/sh\n"}],
        }
    ]
    payload = skills.build_sync_payload(rows)
    assert len(payload) == 1
    assert payload[0]["slug"] == "git-release"
    assert set(payload[0]["files"]) == {"SKILL.md", "scripts/run.sh"}
    assert "name: \"Release Helper\"" in payload[0]["files"]["SKILL.md"]
    assert payload[0]["files"]["scripts/run.sh"] == "#!/bin/sh\n"

    with pytest.raises(skills.SkillValidationError):
        skills.build_sync_payload([rows[0], rows[0]])
    with pytest.raises(skills.SkillValidationError):
        skills.build_sync_payload([{**rows[0], "slug": "../bad"}])


# -------------------------------------------------------------------------- DB


def test_db_skill_crud_user_selection_and_cascades(cfg):
    admin_id = db.get_user_by_name("admin")["id"]
    uid = create_user("skilluser", "user-password-123")
    other_uid = create_user("skillother", "user-password-123")

    skill_id = _add_skill(files={"scripts/run.sh": "#!/bin/sh\n"})
    second_id = _add_skill("docs-writer", name="Docs Writer")
    with pytest.raises(Exception):
        _add_skill()

    rows = db.list_skills()
    assert [row["slug"] for row in rows] == ["docs-writer", "git-release"]
    assert [row["file_count"] for row in rows] == [0, 1]
    first = db.get_skill_by_slug("git-release")
    assert first["id"] == skill_id
    assert [row["path"] for row in db.list_skill_files(skill_id)] == ["scripts/run.sh"]

    # Default enabled for every user; selections are per-user.
    assert [row["enabled"] for row in db.list_skills_for_user(uid)] == [1, 1]
    assert db.set_user_skills(uid, []) == 0
    assert [int(row["enabled"]) for row in db.list_skills_for_user(uid)] == [0, 0]
    assert db.list_enabled_skills_for_sync(uid) == []
    assert db.list_skills_for_user(other_uid)[0]["enabled"] == 1
    assert uid not in db.list_users_for_skill(skill_id)
    assert other_uid in db.list_users_for_skill(skill_id)
    assert admin_id in db.list_users_for_skill(skill_id)

    assert db.set_user_skills(uid, ["git-release"]) == 1
    enabled = db.list_enabled_skills_for_sync(uid)
    assert [entry["slug"] for entry in enabled] == ["git-release"]
    assert enabled[0]["files"] == [{"path": "scripts/run.sh", "content": "#!/bin/sh\n"}]
    assert uid in db.list_users_for_skill(skill_id)
    assert uid not in db.list_users_for_skill(second_id)

    # Metadata update preserves supporting files unless replace_files is set.
    assert db.update_skill(skill_id, "New Name", "New desc", "New body") is True
    assert [row["path"] for row in db.list_skill_files(skill_id)] == ["scripts/run.sh"]
    assert db.update_skill(
        skill_id, "New Name", "New desc", "New body", files={"README.md": "hi"}, replace_files=True
    )
    assert [row["path"] for row in db.list_skill_files(skill_id)] == ["README.md"]
    assert db.update_skill(999999, "x", "y", "z") is False

    # Deleting a skill cascades files and selections; deleting a user cascades selections.
    assert db.delete_skill(skill_id) is True
    assert db.get_skill(skill_id) is None
    assert db.list_skill_files(skill_id) == []
    with db.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM user_skills WHERE skill_id = ?", (skill_id,)
        ).fetchone()[0] == 0
    assert db.delete_skill(skill_id) is False

    db.set_user_skills(uid, ["docs-writer"])
    db.delete_user(uid)
    with db.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM user_skills WHERE user_id = ?", (uid,)
        ).fetchone()[0] == 0
    assert [row["slug"] for row in db.list_skills()] == ["docs-writer"]


# ----------------------------------------------------------------------- routes


def test_admin_skills_crud_import_validation_and_sync(cfg, client, fake_manager):
    create_user("skillalice", "user-password-123")
    login_ok(client)
    assert client.get("/admin/skills").status_code == 200
    token = current_csrf(client, "/admin/skills")

    # CSRF is required.
    missing = client.post(
        "/admin/skills",
        data={"slug": "git-release", "name": "N", "description": "D", "body": "B"},
        follow_redirects=False,
    )
    assert missing.status_code == 400

    # Validation error re-renders without creating a row.
    bad = client.post(
        "/admin/skills",
        data={
            "csrf": token,
            "skill_id": "",
            "slug": "Bad Slug",
            "name": "N",
            "description": "D",
            "body": "B",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 200
    assert "スキル ID" in bad.text
    assert db.list_skills() == []

    fake_manager.status_value = "running"
    created = client.post(
        "/admin/skills",
        data={
            "csrf": token,
            "skill_id": "",
            "slug": "git-release",
            "name": "Release Helper",
            "description": "Helps release",
            "body": "# Steps\n\nRun tests",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert created.headers["location"].startswith("/admin/skills?msg=")
    row = db.get_skill_by_slug("git-release")
    assert row is not None and row["name"] == "Release Helper"
    assert "skill_create" in [a["action"] for a in db.list_audit()]
    sync_calls = [c for c in fake_manager.calls if c[0] == "sync_skills"]
    assert sync_calls, "skill changes should push to running workspaces"
    assert any(
        payload[0]["slug"] == "git-release"
        for _, args, _ in sync_calls
        if (payload := args[1])
    )

    dup = client.post(
        "/admin/skills",
        data={
            "csrf": token,
            "skill_id": "",
            "slug": "git-release",
            "name": "Other",
            "description": "D",
            "body": "B",
        },
        follow_redirects=False,
    )
    assert dup.status_code == 200
    assert "既に使われています" in dup.text
    assert db.get_skill_by_slug("git-release")["name"] == "Release Helper"

    # ZIP import creates skill + supporting files, using the folder name as slug.
    archive = _zip_bytes(
        {
            "skill-pack/SKILL.md": _skill_md("Packed Skill", "From ZIP"),
            "skill-pack/scripts/run.sh": "#!/bin/sh\necho ok\n",
            "skill-pack/references/guide.md": "guide",
        }
    )
    imported = client.post(
        "/admin/skills/import",
        data={"csrf": token, "slug": ""},
        files={"file": ("skill.zip", archive, "application/zip")},
        follow_redirects=False,
    )
    assert imported.status_code == 303
    packed = db.get_skill_by_slug("skill-pack")
    assert packed is not None and packed["name"] == "Packed Skill"
    assert [f["path"] for f in db.list_skill_files(packed["id"])] == [
        "references/guide.md",
        "scripts/run.sh",
    ]

    # Re-importing replaces metadata and supporting files.
    replacement = _zip_bytes(
        {
            "skill-pack/SKILL.md": _skill_md("Packed v2", "Updated zip"),
            "skill-pack/references/new.md": "new",
        }
    )
    replaced = client.post(
        "/admin/skills/import",
        data={"csrf": token, "slug": "skill-pack"},
        files={"file": ("skill2.zip", replacement, "application/zip")},
        follow_redirects=False,
    )
    assert replaced.status_code == 303
    packed = db.get_skill_by_slug("skill-pack")
    assert packed["name"] == "Packed v2"
    assert [f["path"] for f in db.list_skill_files(packed["id"])] == ["references/new.md"]
    audit_actions = [a["action"] for a in db.list_audit()]
    assert "skill_import_create" in audit_actions
    assert "skill_import_update" in audit_actions

    # Unsafe ZIP is rejected without changing anything.
    unsafe = client.post(
        "/admin/skills/import",
        data={"csrf": token, "slug": "evil"},
        files={"file": ("evil.zip", _zip_bytes({"../evil/SKILL.md": _skill_md()}), "application/zip")},
        follow_redirects=False,
    )
    assert unsafe.status_code == 200
    assert "不正" in unsafe.text
    assert db.get_skill_by_slug("evil") is None

    # Edit page and metadata save keep supporting files.
    edit_page = client.get(f"/admin/skills?editing={packed['id']}")
    assert edit_page.status_code == 200
    assert "Packed v2" in edit_page.text
    assert "references/new.md" in edit_page.text
    saved = client.post(
        "/admin/skills",
        data={
            "csrf": token,
            "skill_id": str(packed["id"]),
            "slug": "attempted-rename",
            "name": "Packed v3",
            "description": "Edited",
            "body": "New body",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    packed = db.get_skill_by_slug("skill-pack")
    assert packed["name"] == "Packed v3" and packed["body"] == "New body"
    assert db.get_skill_by_slug("attempted-rename") is None
    assert [f["path"] for f in db.list_skill_files(packed["id"])] == ["references/new.md"]

    # Deleting pushes an empty skill list so containers remove managed directories.
    fake_manager.calls.clear()
    deleted = client.post(
        f"/admin/skills/{packed['id']}/delete",
        data={"csrf": token},
        follow_redirects=False,
    )
    assert deleted.status_code == 303
    assert db.get_skill(packed["id"]) is None
    delete_sync = [c for c in fake_manager.calls if c[0] == "sync_skills"]
    assert delete_sync
    assert all(
        entry["slug"] != "skill-pack"
        for _, args, _ in delete_sync
        for entry in args[1]
    )
    assert any(
        [entry["slug"] for entry in args[1]] == ["git-release"]
        for _, args, _ in delete_sync
    )
    assert "skill_delete" in [a["action"] for a in db.list_audit()]

    # Missing rows 404.
    assert client.get("/admin/skills?editing=999999").status_code == 404
    assert client.get("/admin/skills?editing=nope").status_code == 404
    assert (
        client.post("/admin/skills/999999/delete", data={"csrf": token}, follow_redirects=False).status_code
        == 404
    )


def test_admin_skills_require_admin(cfg, client_factory, fake_manager):
    create_user("normaluser", "user-password-123")
    client = client_factory()
    login_ok(client, "normaluser", "user-password-123")
    assert client.get("/admin/skills").status_code == 403
    token = current_csrf(client, "/")
    denied = client.post(
        "/admin/skills",
        data={
            "csrf": token,
            "slug": "x",
            "name": "N",
            "description": "D",
            "body": "B",
        },
        follow_redirects=False,
    )
    assert denied.status_code == 403
    assert db.list_skills() == []
    assert not [c for c in fake_manager.calls if c[0] == "sync_skills"]


def test_account_skill_selection_sync_and_messages(cfg, client_factory, fake_manager):
    _add_skill("git-release")
    _add_skill("docs-writer", name="Docs Writer")
    create_user("skillalice", "user-password-123")
    create_user("skillbob", "user-password-123")
    alice = client_factory()
    login_ok(alice, "skillalice", "user-password-123")
    bob = client_factory()
    login_ok(bob, "skillbob", "user-password-123")

    page = alice.get("/account/skills")
    assert page.status_code == 200
    assert "git-release" in page.text and "docs-writer" in page.text
    assert "2 / 2 有効" in page.text
    assert re.search(r'<input[^>]*value="git-release"[^>]*checked', page.text)
    assert re.search(r'<input[^>]*value="docs-writer"[^>]*checked', page.text)
    token = current_csrf(alice, "/account/skills")

    # Stopped workspace: selection saves, no sync call, message says next start.
    stopped = alice.post(
        "/account/skills",
        data={"csrf": token, "enabled": ["docs-writer"]},
        follow_redirects=False,
    )
    assert stopped.status_code == 303
    assert "次回起動時" in urllib.parse.unquote(stopped.headers["location"])
    assert not [c for c in fake_manager.calls if c[0] == "sync_skills"]
    alice_id = db.get_user_by_name("skillalice")["id"]
    bob_id = db.get_user_by_name("skillbob")["id"]
    assert [int(r["enabled"]) for r in db.list_skills_for_user(alice_id)] == [1, 0]
    # Bob's defaults are untouched.
    assert [int(r["enabled"]) for r in db.list_skills_for_user(bob_id)] == [1, 1]

    # Running workspace: selection syncs only the enabled skill.
    fake_manager.status_value = "running"
    fake_manager.calls.clear()
    running = alice.post(
        "/account/skills",
        data={"csrf": token, "enabled": ["docs-writer", "unknown-slug"]},
        follow_redirects=False,
    )
    assert running.status_code == 303
    assert "反映しました" in urllib.parse.unquote(running.headers["location"])
    sync_calls = [c for c in fake_manager.calls if c[0] == "sync_skills"]
    assert len(sync_calls) == 1
    assert sync_calls[0][1][0]["container_name"] == "devhub-ws-skillalice"
    payload = sync_calls[0][1][1]
    assert [s["slug"] for s in payload] == ["docs-writer"]
    assert "SKILL.md" in payload[0]["files"]
    last_audit = db.list_audit()[0]
    assert last_audit["action"] == "skills_update"
    assert "docs-writer" in last_audit["detail"]
    # Unknown slugs are ignored rather than persisted.
    assert [int(r["enabled"]) for r in db.list_skills_for_user(alice_id)] == [1, 0]

    # Sync failure is reported as deferred to next start.
    fake_manager.status_value = "running"
    fake_manager.sync_error = RuntimeError("boom")
    failed = alice.post(
        "/account/skills",
        data={"csrf": token, "enabled": ["git-release", "docs-writer"]},
        follow_redirects=False,
    )
    assert failed.status_code == 303
    assert "次回起動時" in urllib.parse.unquote(failed.headers["location"])
    assert [int(r["enabled"]) for r in db.list_skills_for_user(alice_id)] == [1, 1]
    fake_manager.sync_error = None

    # CSRF still enforced.
    no_csrf = alice.post("/account/skills", data={"enabled": []}, follow_redirects=False)
    assert no_csrf.status_code == 400

    # Bob sees his own default enabled state.
    bob_page = bob.get("/account/skills")
    assert bob_page.status_code == 200
    assert "2 / 2 有効" in bob_page.text
    assert re.search(r'<input[^>]*value="git-release"[^>]*checked', bob_page.text)
    assert re.search(r'<input[^>]*value="docs-writer"[^>]*checked', bob_page.text)


def test_provision_projects_syncs_enabled_skills(cfg, client, fake_manager):
    from app import main

    _add_skill("git-release")
    _add_skill("docs-writer", name="Docs Writer")
    uid = db.get_user_by_name("admin")["id"]
    db.set_user_skills(uid, ["docs-writer"])
    workspace = db.get_default_project(uid)
    fake_manager.status_value = "running"

    main.provision_projects_no_request(client.app, workspace)

    sync_calls = [c for c in fake_manager.calls if c[0] == "sync_skills"]
    assert len(sync_calls) == 1
    payload = sync_calls[0][1][1]
    assert [s["slug"] for s in payload] == ["docs-writer"]
    assert "name: \"Docs Writer\"" in payload[0]["files"]["SKILL.md"]
    assert [c for c in fake_manager.calls if c[0] == "run_configure"]


# ------------------------------------------------------------------- containers


def test_docker_manager_sync_skills_stages_payload_and_runs_helper(cfg, monkeypatch):
    from app.docker_manager import DockerManager

    container_state = {"exec": [], "payload": None, "archive_path": None, "tar_mode": None}

    class Result:
        exit_code = 0
        output = b""

    class Container:
        id = "container-1"

        def exec_run(self, command, user=None, demux=False, environment=None):
            container_state["exec"].append(
                {"command": list(command), "user": user, "environment": environment}
            )
            return Result()

    class Api:
        def put_archive(self, container_id, path, handle):
            container_state["archive_path"] = path
            with tarfile.open(fileobj=handle, mode="r") as archive:
                member = archive.getmember("payload.json")
                container_state["tar_mode"] = member.mode
                container_state["payload"] = json.loads(archive.extractfile(member).read().decode("utf-8"))

    class Containers:
        def get(self, name):
            assert name == "devhub-ws-alice"
            return Container()

    class Client:
        api = Api()
        containers = Containers()

    manager = DockerManager(cfg, {})
    monkeypatch.setattr(manager, "_client", Client())
    payload = [
        {
            "slug": "git-release",
            "files": {"SKILL.md": "---\nname: \"Release\"\ndescription: \"Desc\"\n---\n\nBody\n"},
        }
    ]
    assert manager.sync_skills({"container_name": "devhub-ws-alice"}, payload) is True
    assert container_state["archive_path"] == "/tmp/devhub-skills-sync"
    assert container_state["tar_mode"] == 0o600
    assert container_state["payload"] == {"skills": payload}
    exec_commands = [call["command"][-1] for call in container_state["exec"]]
    assert any("mkdir -p /tmp/devhub-skills-sync" in cmd for cmd in exec_commands)
    helper = [call for call in container_state["exec"] if "skills_sync.py" in call["command"][1]]
    assert helper and helper[0]["command"] == [
        "python3",
        "/usr/local/lib/devhub/skills_sync.py",
        "/tmp/devhub-skills-sync/payload.json",
    ]
    assert helper[0]["user"] == "dev"
    assert helper[0]["environment"] == {"HOME": "/home/dev"}
    assert any("rm -rf /tmp/devhub-skills-sync" in cmd for cmd in exec_commands)

    class FailingContainer(Container):
        def exec_run(self, command, user=None, demux=False, environment=None):
            if "skills_sync.py" in command[1]:
                result = Result()
                result.exit_code = 1
                result.output = b"unmanaged skill directory already exists"
                return result
            return super().exec_run(command, user, demux, environment)

    class FailingContainers:
        def get(self, name):
            return FailingContainer()

    class FailingClient(Client):
        containers = FailingContainers()

    monkeypatch.setattr(manager, "_client", FailingClient())
    assert manager.sync_skills({"container_name": "devhub-ws-alice"}, payload) is False


def _run_skill_sync(home: Path, payload: dict) -> tuple[int, str, str]:
    payload_path = home.parent / "skills-payload.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    env = dict(os.environ)
    env["HOME"] = str(home)
    result = subprocess.run(
        [sys.executable, str(SYNC_SCRIPT), str(payload_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode, result.stdout, result.stderr


def test_skills_sync_script_install_replace_remove_and_preserve_manual(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    skills_dir = home / ".config" / "opencode" / "skills"
    manual = skills_dir / "manual-skill"
    manual.mkdir(parents=True)
    (manual / "SKILL.md").write_text("manual", encoding="utf-8")
    (skills_dir / "loose.txt").write_text("keep", encoding="utf-8")

    payload = {
        "skills": [
            {
                "slug": "git-release",
                "files": {
                    "SKILL.md": _skill_md(),
                    "scripts/run.sh": "#!/bin/sh\necho ok\n",
                    "references/guide.md": "guide",
                },
            }
        ]
    }
    code, stdout, stderr = _run_skill_sync(home, payload)
    assert code == 0, (stdout, stderr)
    skill_dir = skills_dir / "git-release"
    assert (skill_dir / "SKILL.md").read_text(encoding="utf-8").startswith("---\n")
    assert (skill_dir / "scripts" / "run.sh").read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"
    assert (skill_dir / ".devhub-managed").is_file()
    if os.name != "nt":
        assert stat.S_IMODE((skill_dir / "scripts" / "run.sh").stat().st_mode) == 0o755
        assert stat.S_IMODE((skill_dir / "references" / "guide.md").stat().st_mode) == 0o644
    # User-created entries are preserved.
    assert (manual / "SKILL.md").read_text(encoding="utf-8") == "manual"
    assert (skills_dir / "loose.txt").read_text(encoding="utf-8") == "keep"

    # Updating a managed skill replaces its contents; removing drops only managed dirs.
    payload2 = {
        "skills": [
            {
                "slug": "git-release",
                "files": {"SKILL.md": _skill_md("Release v2", "Updated")},
            }
        ]
    }
    code, stdout, stderr = _run_skill_sync(home, payload2)
    assert code == 0, (stdout, stderr)
    assert not (skill_dir / "scripts").exists()
    assert "Release v2" in (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert (manual / "SKILL.md").is_file()

    code, stdout, stderr = _run_skill_sync(home, {"skills": []})
    assert code == 0, (stdout, stderr)
    assert not skill_dir.exists()
    assert (manual / "SKILL.md").is_file()
    assert (skills_dir / "loose.txt").is_file()

    # A colliding unmanaged directory is never overwritten or deleted.
    code, stdout, stderr = _run_skill_sync(
        home,
        {
            "skills": [
                {"slug": "manual-skill", "files": {"SKILL.md": _skill_md()}},
            ]
        },
    )
    assert code == 1
    assert "skill" in stderr.lower() or "unmanaged" in stderr.lower()
    assert (manual / "SKILL.md").read_text(encoding="utf-8") == "manual"

    # The backend allows SKILL.md plus 64 supporting files; make sure that
    # maximum-size skill still syncs.
    many_files = {"SKILL.md": _skill_md()}
    many_files.update({f"references/note-{i}.txt": "x" for i in range(64)})
    code, stdout, stderr = _run_skill_sync(
        home, {"skills": [{"slug": "many-files", "files": many_files}]}
    )
    assert code == 0, (stdout, stderr)
    assert (skills_dir / "many-files" / ".devhub-managed").is_file()
    assert len(list((skills_dir / "many-files" / "references").iterdir())) == 64
    assert (manual / "SKILL.md").read_text(encoding="utf-8") == "manual"


@pytest.mark.parametrize(
    "payload",
    [
        {"skills": [{"slug": "../evil", "files": {"SKILL.md": "x"}}]},
        {"skills": [{"slug": "bad_slug", "files": {"SKILL.md": "x"}}]},
        {"skills": [{"slug": "ok", "files": {"../evil.txt": "x"}}]},
        {"skills": [{"slug": "ok", "files": {"SKILL.md": "x", "/abs.txt": "x"}}]},
        {"skills": [{"slug": "ok", "files": {"SKILL.md": "x", ".hidden": "x"}}]},
        {"skills": [{"slug": "ok", "files": {"SKILL.md": "x", "nested/SKILL.md": "y"}}]},
        {"skills": [{"slug": "ok", "files": {"SKILL.md": "x", "scripts": "file", "scripts/run.sh": "y"}}]},
        {"skills": [{"slug": "ok", "files": {"SKILL.md": "x", "bad\nname.txt": "y"}}]},
        {"skills": [{"slug": "ok", "files": {"SKILL.md": None}}]},
        {"skills": [{"slug": "dup", "files": {"SKILL.md": "x"}}, {"slug": "dup", "files": {"SKILL.md": "y"}}]},
        {"skills": "not-a-list"},
        [],
    ],
)
def test_skills_sync_script_rejects_invalid_payloads(tmp_path, payload):
    home = tmp_path / "home"
    home.mkdir()
    code, stdout, stderr = _run_skill_sync(home, payload)
    assert code == 1
    skills_dir = home / ".config" / "opencode" / "skills"
    # No partial skill directories are left behind.
    if skills_dir.exists():
        assert [p.name for p in skills_dir.iterdir()] == []
