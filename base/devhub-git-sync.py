#!/usr/bin/env python3
"""Apply portal-managed Git credentials inside a DevHub workspace.

The portal writes a JSON payload to a private temporary file and runs this
script as the workspace user. Only portal-managed files under $HOME are
rewritten; secrets are never printed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

SSH_BEGIN = "# >>> devhub managed >>>"
SSH_END = "# <<< devhub managed <<<"


def home_dir() -> Path:
    return Path(os.environ.get("HOME", "/home/dev"))


def ensure_dir(path: Path, mode: int = 0o700) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    ensure_dir(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.devhub-tmp-{os.getpid()}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(tmp), flags, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def sanitize_host(host: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in host)


def credential_file_line(host: str, username: str, secret: str) -> str:
    user = urllib.parse.quote(username or "x-access-token", safe="")
    token = urllib.parse.quote(secret, safe="")
    return f"https://{user}:{token}@{host}"


def write_pat_credentials(home: Path, pats: list[dict]) -> None:
    config_dir = home / ".config" / "git"
    ensure_dir(config_dir, 0o700)
    cred_path = config_dir / "devhub-credentials"
    env = {**os.environ, "HOME": str(home)}
    if pats:
        lines = [credential_file_line(c["host"], c.get("username", ""), c["secret"]) for c in pats]
        atomic_write(cred_path, "\n".join(lines) + "\n", 0o600)
        subprocess.run(
            [
                "git", "config", "--global", "--replace-all",
                "credential.helper", f"store --file={cred_path}",
            ],
            env=env,
            capture_output=True,
            check=False,
        )
    else:
        try:
            cred_path.unlink(missing_ok=True)
        except OSError:
            pass
        subprocess.run(
            ["git", "config", "--global", "--unset-all", "credential.helper"],
            env=env,
            capture_output=True,
            check=False,
        )


def write_ssh_credentials(home: Path, ssh_rows: list[dict]) -> None:
    ssh_dir = home / ".ssh"
    ensure_dir(ssh_dir, 0o700)
    desired: dict[str, dict] = {}
    for row in ssh_rows:
        cid = int(row.get("id") or 0)
        filename = f"devhub_{cid}_{sanitize_host(row['host'])}"
        desired[filename] = row
    # Remove stale managed key files.
    for existing in ssh_dir.glob("devhub_*"):
        if existing.is_file() and existing.name not in desired:
            try:
                existing.unlink()
            except OSError:
                pass
    for filename, row in desired.items():
        text = row["secret"].rstrip("\n") + "\n"
        atomic_write(ssh_dir / filename, text, 0o600)

    config_path = ssh_dir / "config"
    existing = ""
    if config_path.exists():
        try:
            existing = config_path.read_text(encoding="utf-8")
        except OSError:
            existing = ""
    rest = existing
    if SSH_BEGIN in existing:
        head, _, tail = existing.partition(SSH_BEGIN)
        _, closed, after = tail.partition(SSH_END)
        rest = (head + after) if closed else head
        rest = rest.strip("\n")
    blocks: list[str] = []
    for filename, row in desired.items():
        key_path = f"~/.ssh/{filename}"
        block = (
            f"Host {row['host']}\n"
            f"  IdentityFile {key_path}\n"
            "  IdentitiesOnly yes\n"
            "  StrictHostKeyChecking accept-new\n"
            "  UserKnownHostsFile ~/.ssh/known_hosts"
        )
        blocks.append(block)
    parts: list[str] = []
    if rest.strip():
        parts.append(rest.strip("\n"))
    if blocks:
        parts.append(SSH_BEGIN + "\n" + "\n\n".join(blocks) + "\n" + SSH_END)
    if parts:
        atomic_write(config_path, "\n".join(parts) + "\n", 0o600)
    elif config_path.exists():
        try:
            config_path.unlink()
        except OSError:
            pass


def sync_gh(home: Path, pats: list[dict], state: dict) -> list[str]:
    gh_hosts = sorted({c["host"] for c in pats if c["host"] == "github.com" or c["host"].endswith(".github.com")})
    previous = sorted(set(state.get("gh_hosts") or []))
    gh = shutil.which("gh")
    if not gh:
        if gh_hosts or previous:
            print("warning: gh CLI not found; GitHub CLI auth was not updated", file=sys.stderr)
        return gh_hosts
    env = {**os.environ, "HOME": str(home)}
    for host in gh_hosts:
        row = next(c for c in pats if c["host"] == host)
        result = subprocess.run(
            [gh, "auth", "login", "--hostname", host, "--with-token"],
            input=row["secret"],
            text=True,
            env=env,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            print(f"warning: gh auth login failed for {host}", file=sys.stderr)
    for host in previous:
        if host in gh_hosts:
            continue
        subprocess.run(
            [gh, "auth", "logout", "--hostname", host],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    return gh_hosts


def main(argv: list[str]) -> int:
    os.umask(0o077)
    if len(argv) != 2:
        print("usage: git_sync.py <payload.json>", file=sys.stderr)
        return 2
    payload_path = Path(argv[1])
    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print("error: invalid payload", file=sys.stderr)
        return 1
    credentials = payload.get("credentials") or []
    home = home_dir()
    pats = [c for c in credentials if c.get("kind") == "pat" and c.get("host") and c.get("secret")]
    ssh_rows = [c for c in credentials if c.get("kind") == "ssh" and c.get("host") and c.get("secret")]

    write_pat_credentials(home, pats)
    write_ssh_credentials(home, ssh_rows)

    state_path = home / ".config" / "devhub" / "git" / "state.json"
    state: dict = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = {}
    gh_hosts = sync_gh(home, pats, state)
    public_state = {
        "format": 1,
        "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "credentials": [
            {
                "id": int(c.get("id") or 0),
                "host": c["host"],
                "kind": c["kind"],
                "username": c.get("username") or "",
            }
            for c in credentials
            if c.get("host") and c.get("kind") in {"pat", "ssh"}
        ],
        "gh_hosts": gh_hosts,
    }
    atomic_write(state_path, json.dumps(public_state, ensure_ascii=False, indent=2) + "\n", 0o600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
