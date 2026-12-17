"""Project display name and slug rename routes (plan 15/16)."""

from __future__ import annotations

import sqlite3

import pytest

from app import db
from app.docker_manager import WorkspaceError

from conftest import create_user, current_csrf, login_ok


@pytest.fixture
def owner(cfg, fake_manager):
    uid = create_user("renameowner", "user-password-123")
    api_id = db.create_project(uid, "api", "API Project", "nextjs", port_count=1)
    existing_id = db.create_project(uid, "existing", "Existing", "nextjs", port_count=1)
    default = db.get_default_project(uid)
    return {
        "user_id": uid,
        "default_id": int(default["id"]),
        "api_id": api_id,
        "existing_id": existing_id,
    }


def _client_for(client_factory, username="renameowner", password="user-password-123"):
    client = client_factory()
    login_ok(client, username, password)
    return client


def _rename(client, project_id, name, slug, csrf):
    return client.post(
        f"/projects/{project_id}/rename",
        data={"csrf": csrf, "name": name, "slug": slug},
        follow_redirects=False,
    )


def test_name_only_change_while_stopped(cfg, fake_manager, owner, client_factory):
    client = _client_for(client_factory)
    token = current_csrf(client, "/")
    fake_manager.status_value = "stopped"
    response = _rename(client, owner["api_id"], "  New Name  ", "", token)
    assert response.status_code == 303
    project = db.get_project(owner["api_id"])
    assert project["name"] == "New Name"
    assert project["slug"] == "api"
    # No move was attempted and no provisioning happened while stopped.
    move_calls = [c for c in fake_manager.calls if c[0] == "move_project_directory"]
    assert move_calls == []
    assert not [c for c in fake_manager.calls if c[0] == "provision_project"]
    audits = db.list_audit(action="rename_project")
    assert audits and "api->api" in audits[0]["detail"] and "name=New Name" in audits[0]["detail"]

    # Default project can also be renamed while keeping the slug.
    response = _rename(client, owner["default_id"], "My Workspace", "default", token)
    assert response.status_code == 303
    default = db.get_project(owner["default_id"])
    assert default["name"] == "My Workspace"
    assert default["slug"] == "default"


def test_name_validation(owner, client_factory):
    client = _client_for(client_factory)
    token = current_csrf(client, "/")
    for name in ("", "   ", "x" * 81, "bad\x00name"):
        response = _rename(client, owner["api_id"], name, "api", token)
        assert response.status_code == 200, name
        assert "表示名" in response.text
    assert db.get_project(owner["api_id"])["name"] == "API Project"


def test_slug_validation_reserved_default_and_duplicate(owner, client_factory):
    client = _client_for(client_factory)
    token = current_csrf(client, "/")

    # The default project's slug is fixed.
    response = _rename(client, owner["default_id"], "Default", "other", token)
    assert response.status_code == 200
    assert "default のスラッグは変更できません" in response.text
    assert db.get_project(owner["default_id"])["slug"] == "default"

    # Extra projects cannot take the reserved slug.
    response = _rename(client, owner["api_id"], "API", "default", token)
    assert response.status_code == 200
    assert "予約済み" in response.text

    # Invalid format.
    for bad in ("Bad_Slug", "-api", "api-", "a" * 33):
        response = _rename(client, owner["api_id"], "API", bad, token)
        assert response.status_code == 200, bad
        assert "スラッグ" in response.text

    # Duplicate of another project's slug.
    response = _rename(client, owner["api_id"], "API", "existing", token)
    assert response.status_code == 200
    assert "既に使われています" in response.text
    assert db.get_project(owner["api_id"])["slug"] == "api"


def test_slug_change_rejected_when_stopped_or_archived(cfg, fake_manager, owner, client_factory):
    client = _client_for(client_factory)
    token = current_csrf(client, "/")

    fake_manager.status_value = "stopped"
    response = _rename(client, owner["api_id"], "API", "renamed", token)
    assert response.status_code == 200
    assert "コンテナ起動中のみ" in response.text
    assert db.get_project(owner["api_id"])["slug"] == "api"
    assert not [c for c in fake_manager.calls if c[0] == "move_project_directory"]

    db.archive_project(owner["api_id"])
    fake_manager.status_value = "running"
    response = _rename(client, owner["api_id"], "API", "renamed", token)
    assert response.status_code == 200
    assert "アーカイブ済み" in response.text
    assert db.get_project(owner["api_id"])["slug"] == "api"
    assert not [c for c in fake_manager.calls if c[0] == "move_project_directory"]


def test_slug_change_success_moves_directory_and_provisions(cfg, fake_manager, owner, client_factory):
    client = _client_for(client_factory)
    token = current_csrf(client, "/")
    fake_manager.status_value = "running"
    fake_manager.calls.clear()
    response = _rename(client, owner["api_id"], "Renamed API", "renamed-api", token)
    assert response.status_code == 303
    project = db.get_project(owner["api_id"])
    assert project["name"] == "Renamed API"
    assert project["slug"] == "renamed-api"

    move_calls = [c for c in fake_manager.calls if c[0] == "move_project_directory"]
    assert len(move_calls) == 1
    _name, args, kwargs = move_calls[0]
    assert args[0]["slug"] == "api"
    assert args[1] == "renamed-api"

    # Running container provisions all projects and runs configure.
    provisioned = [c[1][1]["slug"] for c in fake_manager.calls if c[0] == "provision_project"]
    assert "default" in provisioned and "renamed-api" in provisioned
    assert [c for c in fake_manager.calls if c[0] == "run_configure"]
    audit = db.list_audit(action="rename_project")[0]["detail"]
    assert "api->renamed-api" in audit
    assert "name=Renamed API" in audit


def test_move_error_leaves_db_unchanged(cfg, fake_manager, owner, client_factory):
    client = _client_for(client_factory)
    token = current_csrf(client, "/")
    fake_manager.status_value = "running"
    fake_manager.move_error = WorkspaceError("移動先のディレクトリが既に存在します: /home/dev/projects/renamed")
    response = _rename(client, owner["api_id"], "API", "renamed", token)
    assert response.status_code == 200
    assert "移動先のディレクトリが既に存在します" in response.text
    project = db.get_project(owner["api_id"])
    assert project["slug"] == "api"
    assert project["name"] == "API Project"
    assert not [c for c in fake_manager.calls if c[0] == "provision_project"]


def test_db_failure_triggers_reverse_move_compensation(
    cfg, fake_manager, owner, client_factory, monkeypatch
):
    client = _client_for(client_factory)
    token = current_csrf(client, "/")
    fake_manager.status_value = "running"
    fake_manager.calls.clear()

    def broken_rename(project_id, name, slug):
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(db, "rename_project", broken_rename)
    response = _rename(client, owner["api_id"], "API New", "renamed", token)
    assert response.status_code == 200
    assert "プロジェクトを更新できません" in response.text
    assert db.get_project(owner["api_id"])["slug"] == "api"

    move_calls = [c for c in fake_manager.calls if c[0] == "move_project_directory"]
    assert len(move_calls) == 2
    first_args = move_calls[0][1]
    second_args = move_calls[1][1]
    assert first_args[0]["slug"] == "api" and first_args[1] == "renamed"
    assert second_args[0]["slug"] == "renamed" and second_args[1] == "api"


def test_integrity_error_triggers_reverse_move_compensation(
    cfg, fake_manager, owner, client_factory, monkeypatch
):
    client = _client_for(client_factory)
    token = current_csrf(client, "/")
    fake_manager.status_value = "running"
    fake_manager.calls.clear()

    def duplicate_rename(project_id, name, slug):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: projects.user_id, projects.slug")

    monkeypatch.setattr(db, "rename_project", duplicate_rename)
    response = _rename(client, owner["api_id"], "API", "renamed", token)
    assert response.status_code == 200
    assert "既に使われています" in response.text
    move_calls = [c for c in fake_manager.calls if c[0] == "move_project_directory"]
    assert len(move_calls) == 2
    assert move_calls[1][1][0]["slug"] == "renamed"
    assert move_calls[1][1][1] == "api"


def test_other_user_gets_404_and_csrf_is_checked(cfg, fake_manager, owner, client_factory):
    create_user("otheruser", "user-password-123")
    other_client = _client_for(client_factory, "otheruser", "user-password-123")
    other_token = current_csrf(other_client, "/")
    assert _rename(other_client, owner["api_id"], "Hijack", "hijack", other_token).status_code == 404
    assert db.get_project(owner["api_id"])["slug"] == "api"

    owner_client = _client_for(client_factory)
    owner_token = current_csrf(owner_client, "/")
    assert _rename(owner_client, owner["api_id"], "No CSRF", "api", "").status_code == 400
    assert _rename(owner_client, owner["api_id"], "Bad CSRF", "api", "wrong").status_code == 400
    assert db.get_project(owner["api_id"])["name"] == "API Project"
