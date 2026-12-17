"""Git credential encryption, validation, DB, UI and sync script tests (plan 09/16)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from app import db, git_auth, secrets

from conftest import ROOT, create_user, current_csrf, login_ok

SCRIPT = ROOT / "base" / "devhub-git-sync.py"


def _generate_ssh_key(encrypted: bool = False) -> str:
    key = ed25519.Ed25519PrivateKey.generate()
    encryption = (
        serialization.BestAvailableEncryption(b"passphrase") if encrypted else serialization.NoEncryption()
    )
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=encryption,
    ).decode("ascii")


def test_secrets_roundtrip_and_key_file(cfg):
    token = secrets.encrypt("my-secret-token")
    assert "my-secret-token" not in token
    assert secrets.decrypt(token) == "my-secret-token"
    key_file = secrets.key_path()
    assert key_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    # Repeated calls reuse the same key.
    token2 = secrets.encrypt("my-secret-token")
    assert secrets.decrypt(token2) == "my-secret-token"
    # Invalid key content is reported as SecretsError.
    key_file.write_text("not-a-valid-key", encoding="ascii")
    with pytest.raises(secrets.SecretsError):
        secrets.encrypt("x")


def test_host_validation():
    assert git_auth.normalize_host("GitHub.com.") == "github.com"
    assert git_auth.normalize_host("  git.example.test  ") == "git.example.test"
    assert git_auth.normalize_host("a-b.c-d.example") == "a-b.c-d.example"
    for bad in (
        "",
        "https://github.com",
        "github.com/path",
        "github.com:22",
        "user@github.com",
        "git hub.com",
        "github.com?x=1",
        "github.com#frag",
        ".github.com",
        "github..com",
        "github.com.",
        "a" * 64 + ".com",
    ):
        if bad == "github.com.":
            continue
        with pytest.raises(git_auth.ValidationError, match=r".+"):
            git_auth.normalize_host(bad)


def test_pat_username_and_label_validation():
    assert git_auth.validate_pat("  ghp_abc123  ") == "ghp_abc123"
    for bad in ("", "   ", "has space", "line\nbreak", "x" * 1025):
        with pytest.raises(git_auth.ValidationError):
            git_auth.validate_pat(bad)
    assert git_auth.normalize_username("") == git_auth.DEFAULT_PAT_USERNAME
    assert git_auth.normalize_username(" alice ") == "alice"
    with pytest.raises(git_auth.ValidationError):
        git_auth.normalize_username("bad user")
    with pytest.raises(git_auth.ValidationError):
        git_auth.normalize_username("x" * 129)
    assert git_auth.validate_label(" work ") == "work"
    assert git_auth.validate_label("") == ""
    with pytest.raises(git_auth.ValidationError):
        git_auth.validate_label("x" * 81)
    with pytest.raises(git_auth.ValidationError):
        git_auth.validate_label("bad\x00label")


def test_ssh_key_parsing_and_fingerprint():
    private_key = _generate_ssh_key()
    normalized, public_key, fingerprint = git_auth.parse_ssh_private_key(private_key)
    assert "PRIVATE KEY" in normalized
    assert public_key.startswith("ssh-ed25519 ")
    assert fingerprint.startswith("SHA256:")
    assert git_auth.ssh_fingerprint(public_key) == fingerprint

    try:
        encrypted = _generate_ssh_key(encrypted=True)
    except Exception:
        # bcrypt is optional; still exercise rejection of an encrypted-looking key.
        encrypted = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "b3BlbnNzaC1rZXktdjEAAAAA\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
        )
    with pytest.raises(git_auth.ValidationError):
        git_auth.parse_ssh_private_key(encrypted)
    with pytest.raises(git_auth.ValidationError):
        git_auth.parse_ssh_private_key("")
    with pytest.raises(git_auth.ValidationError):
        git_auth.parse_ssh_private_key("not a key at all")
    assert git_auth.ssh_fingerprint("garbage") == ""


def test_validate_credential_inputs_pat_and_ssh():
    pat = git_auth.validate_credential_inputs("GitHub.com", "pat", "", " laptop ", " ghp_token ")
    assert pat == {
        "host": "github.com",
        "kind": "pat",
        "username": "x-access-token",
        "label": "laptop",
        "secret": "ghp_token",
        "public_key": "",
    }
    private_key = _generate_ssh_key()
    ssh = git_auth.validate_credential_inputs("git.example.test", "ssh", "ignored", "", private_key)
    assert ssh["username"] == ""
    assert ssh["public_key"].startswith("ssh-ed25519 ")
    assert "PRIVATE KEY" in ssh["secret"]
    with pytest.raises(git_auth.ValidationError):
        git_auth.validate_credential_inputs("github.com", "token", "", "", "x")


def test_git_credential_db_upsert_ownership_and_cascade(cfg):
    uid = db.create_user("gitowner", "Git Owner", "password-1234", False, "nextjs", port_count=2)
    other_id = db.create_user("gitother", "Other", "password-1234", False, "nextjs", port_count=2)
    encrypted = secrets.encrypt("ghp_secret_token")
    cred_id = db.upsert_git_credential(uid, "github.com", "pat", "alice", "home", encrypted, "")
    assert db.git_credential_count(uid) == 1

    # Same (user, host, kind) updates in place.
    encrypted2 = secrets.encrypt("ghp_rotated_token")
    same_id = db.upsert_git_credential(uid, "github.com", "pat", "bob", "work", encrypted2, "")
    assert same_id == cred_id
    assert db.git_credential_count(uid) == 1
    row = db.get_git_credential(uid, cred_id)
    assert row["username"] == "bob"
    assert row["label"] == "work"
    assert "secret_enc" not in row.keys()
    assert "secret_enc" not in db.list_git_credentials(uid)[0].keys()
    full = db.get_git_credential_secret(uid, cred_id)
    assert secrets.decrypt(full["secret_enc"]) == "ghp_rotated_token"

    # Different kind or host adds a new row.
    ssh_pub = git_auth.parse_ssh_private_key(_generate_ssh_key())[1]
    ssh_id = db.upsert_git_credential(
        uid, "github.com", "ssh", "", "", secrets.encrypt(_generate_ssh_key()), ssh_pub
    )
    assert ssh_id != cred_id
    assert db.git_credential_count(uid) == 2

    # Ownership checks return nothing for other users.
    assert db.get_git_credential(other_id, cred_id) is None
    assert db.get_git_credential_secret(other_id, cred_id) is None
    assert db.delete_git_credential(other_id, cred_id) is False
    assert db.get_git_credential(uid, cred_id) is not None

    # Deleting the user cascades credentials.
    db.delete_user(uid)
    assert db.git_credential_count(uid) == 0


def test_build_sync_payload_skips_undecryptable_rows():
    rows = [
        {"id": 1, "host": "github.com", "kind": "pat", "username": "alice", "secret_enc": "good", "public_key": ""},
        {"id": 2, "host": "git.example.test", "kind": "ssh", "username": "", "secret_enc": "bad", "public_key": "ssh-ed25519 x"},
    ]

    def decrypt(value):
        if value == "good":
            return "plain-secret"
        raise ValueError("bad token")

    payload = git_auth.build_sync_payload(rows, decrypt)
    assert payload == [
        {
            "id": 1,
            "host": "github.com",
            "kind": "pat",
            "username": "alice",
            "secret": "plain-secret",
            "public_key": "",
        }
    ]


def test_account_git_routes_save_hide_secret_and_owner_404(cfg, client_factory):
    create_user("gitui", "user-password-123")
    create_user("gitui2", "user-password-123")
    client = client_factory()
    login_ok(client, "gitui", "user-password-123")

    page = client.get("/account/git")
    assert page.status_code == 200
    token = current_csrf(client, "/account/git")

    saved = client.post(
        "/account/git",
        data={
            "csrf": token,
            "credential_id": "",
            "host": "github.com",
            "kind": "pat",
            "username": "alice",
            "label": "Laptop",
            "secret": "ghp_route_secret_987",
            "action": "save",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"].startswith("/account/git?msg=")
    rows = db.list_git_credentials(db.get_user_by_name("gitui")["id"])
    assert len(rows) == 1
    assert rows[0]["host"] == "github.com" and rows[0]["label"] == "Laptop"

    page = client.get("/account/git")
    assert page.status_code == 200
    assert "github.com" in page.text
    assert "Laptop" in page.text
    assert "ghp_route_secret_987" not in page.text
    audit_text = " ".join(row["detail"] for row in db.list_audit())
    assert "ghp_route_secret_987" not in audit_text
    assert "git_credential_save" in [row["action"] for row in db.list_audit()]

    # Edit page does not reveal the stored secret.
    edit = client.get(f"/account/git?edit={rows[0]['id']}")
    assert edit.status_code == 200
    assert "ghp_route_secret_987" not in edit.text

    # Validation failure never echoes the submitted secret.
    failed = client.post(
        "/account/git",
        data={
            "csrf": token,
            "credential_id": "",
            "host": "https://github.com/path",
            "kind": "pat",
            "username": "alice",
            "label": "",
            "secret": "ghp_should_not_be_echoed",
            "action": "save",
        },
        follow_redirects=False,
    )
    assert failed.status_code == 200
    assert "認証情報" in failed.text or "ホスト名" in failed.text
    assert "ghp_should_not_be_echoed" not in failed.text

    # Another user cannot edit or delete this credential (404).
    other = client_factory()
    login_ok(other, "gitui2", "user-password-123")
    assert other.get(f"/account/git?edit={rows[0]['id']}").status_code == 404
    other_token = current_csrf(other, "/account/git")
    denied = other.post(
        f"/account/git/{rows[0]['id']}/delete",
        data={"csrf": other_token},
        follow_redirects=False,
    )
    assert denied.status_code == 404
    assert len(db.list_git_credentials(db.get_user_by_name("gitui")["id"])) == 1

    # Owner can delete.
    delete = client.post(
        f"/account/git/{rows[0]['id']}/delete",
        data={"csrf": token},
        follow_redirects=False,
    )
    assert delete.status_code == 303
    assert db.list_git_credentials(db.get_user_by_name("gitui")["id"]) == []


def _run_sync(home: Path, payload: dict) -> tuple[int, str, str]:
    payload_path = home.parent / "payload.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["GIT_CONFIG_GLOBAL"] = str(home / ".gitconfig")
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(payload_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode, result.stdout, result.stderr


@pytest.mark.skipif(SCRIPT.exists() is False, reason="git sync script missing")
def test_git_sync_script_files_replacement_and_removal(tmp_path, cfg):
    home = tmp_path / "home"
    home.mkdir()
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700)
    ssh_config = ssh_dir / "config"
    ssh_config.write_text("Host keep-me\n  HostName keep.example.test\n", encoding="utf-8")
    private_key = _generate_ssh_key()

    payload = {
        "credentials": [
            {
                "id": 11,
                "host": "git.example.test",
                "kind": "pat",
                "username": "alice",
                "secret": "pat-secret-123",
                "public_key": "",
            },
            {
                "id": 22,
                "host": "git.example.test",
                "kind": "ssh",
                "username": "",
                "secret": private_key,
                "public_key": "ssh-ed25519 AAAA",
            },
        ]
    }
    code, stdout, stderr = _run_sync(home, payload)
    assert code == 0, (stdout, stderr)
    assert "pat-secret-123" not in stdout and "PRIVATE KEY" not in stdout
    assert "pat-secret-123" not in stderr and "PRIVATE KEY" not in stderr

    cred_file = home / ".config" / "git" / "devhub-credentials"
    assert cred_file.is_file()
    content = cred_file.read_text(encoding="utf-8")
    assert "https://alice:pat-secret-123@git.example.test" in content
    if os.name != "nt":
        assert stat.S_IMODE(cred_file.stat().st_mode) == 0o600
        assert stat.S_IMODE((home / ".ssh" / "devhub_22_git.example.test").stat().st_mode) == 0o600

    key_file = ssh_dir / "devhub_22_git.example.test"
    assert key_file.is_file()
    assert "PRIVATE KEY" in key_file.read_text(encoding="utf-8")
    config_text = ssh_config.read_text(encoding="utf-8")
    assert "Host keep-me" in config_text
    assert "# >>> devhub managed >>>" in config_text
    assert "Host git.example.test" in config_text
    assert "IdentityFile ~/.ssh/devhub_22_git.example.test" in config_text
    assert "IdentitiesOnly yes" in config_text
    assert "StrictHostKeyChecking accept-new" in config_text

    state = json.loads((home / ".config" / "devhub" / "git" / "state.json").read_text(encoding="utf-8"))
    assert state["format"] == 1
    assert {c["host"] for c in state["credentials"]} == {"git.example.test"}
    assert "pat-secret-123" not in json.dumps(state)
    assert "PRIVATE KEY" not in json.dumps(state)

    # Second run replaces the managed SSH key and keeps one managed block.
    new_key = _generate_ssh_key()
    replacement = {
        "credentials": [
            {
                "id": 33,
                "host": "git.example.test",
                "kind": "ssh",
                "username": "",
                "secret": new_key,
                "public_key": "ssh-ed25519 BBBB",
            }
        ]
    }
    code, stdout, stderr = _run_sync(home, replacement)
    assert code == 0, (stdout, stderr)
    assert not key_file.exists()
    assert (ssh_dir / "devhub_33_git.example.test").is_file()
    assert not cred_file.exists()
    config_text = ssh_config.read_text(encoding="utf-8")
    assert config_text.count("# >>> devhub managed >>>") == 1
    assert "devhub_22_git.example.test" not in config_text
    assert "devhub_33_git.example.test" in config_text
    assert "Host keep-me" in config_text

    # Empty payload removes managed files and the managed block only.
    code, stdout, stderr = _run_sync(home, {"credentials": []})
    assert code == 0, (stdout, stderr)
    assert list(ssh_dir.glob("devhub_*")) == []
    config_text = ssh_config.read_text(encoding="utf-8")
    assert "Host keep-me" in config_text
    assert "# >>> devhub managed >>>" not in config_text
    assert "devhub_33_git.example.test" not in config_text
