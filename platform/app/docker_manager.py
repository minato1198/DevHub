"""Docker operations for user workspaces.

The portal is the only component that talks to the Docker socket. User
containers never receive the socket.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
import shlex
import shutil
import socket
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import docker
from docker.errors import APIError, DockerException, NotFound

from . import db, llm_config
from .templates_repo import OPENCODE_PORT

log = logging.getLogger("devhub.docker")

PAIR_RE = re.compile(r"https?://\S+/auth/connect/\S+")
PAIR_FRAGMENT_RE = re.compile(r"^#(pair|token)=([A-Za-z0-9._~-]{1,512})$")
COOKIE_VALUE_RE = re.compile(r"[A-Za-z0-9._-]{1,512}")
TITLE_RE = re.compile(r"<title[^>]*>([^<]{1,160})", re.IGNORECASE)
MANAGED_LABEL = "devhub.managed"
# OpenCode 2.6+ web UI deep links are /?session=<session id>; pairing links
# redirect to /#pair=<code> and the SPA stores its sign-in token in localStorage.
WORKSPACE_DIR = "/home/dev/workspace"
# Extra projects of the same user live here, sharing the one container (spec 13.1).
PROJECTS_DIR = "/home/dev/projects"
# Common image holding every starter with pre-installed dependencies (spec 13.6).
WORKSPACE_IMAGE = "devhub/workspace:latest"
# OpenCode mints its session cookie with a 30 day lifetime.
SESSION_COOKIE_MAX_AGE = 30 * 24 * 3600
SESSION_TITLE = "DevHub"
# Fingerprint of the container spec the portal would create today. A container
# carrying a different (or missing) value is stale: it was built from an older
# template image or older LLM settings, so it is recreated on the next start.
CONFIG_LABEL = "devhub.config"
# Project export/import (spec 01): upload cap and the scratch dir the payload
# is staged in inside the container.
IMPORT_MAX_BYTES = 200 * 1024 * 1024
IMPORT_TMP = "/tmp/devhub-import"


class WorkspaceError(RuntimeError):
    pass


def _read_bundle_archive(payload: bytes, expected_name: str) -> bytes:
    """Read the single expected bundle member returned by Docker get_archive."""
    try:
        with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
            members = tar.getmembers()
            if (
                len(members) != 1
                or not members[0].isfile()
                or members[0].name != expected_name
            ):
                raise WorkspaceError("could not read the bundle file: unexpected archive layout")
            handle = tar.extractfile(members[0])
            return handle.read() if handle is not None else b""
    except (tarfile.TarError, OSError) as exc:
        raise WorkspaceError(f"could not read the bundle file: {exc}") from exc


class DockerManager:
    def __init__(self, cfg, templates: dict[str, dict]):
        self.cfg = cfg
        self.templates = templates
        self._client: docker.DockerClient | None = None
        self._idle: dict[str, dict] = {}

    # ------------------------------------------------------------------ helpers

    @property
    def client(self) -> docker.DockerClient:
        if self._client is None:
            self._client = docker.from_env()
        return self._client

    def template(self, template_id: str) -> dict:
        template = self.templates.get(template_id)
        if not template:
            raise WorkspaceError(f"unknown template: {template_id}")
        return template

    def _labels(self, ws) -> dict[str, str]:
        return {
            MANAGED_LABEL: "true",
            "devhub.username": ws["container_name"].removeprefix("devhub-ws-"),
            "devhub.workspace": ws["container_name"],
            "devhub.template": ws["template_id"],
        }

    def _ensure_image(self, image: str) -> None:
        try:
            self.client.images.get(image)
        except NotFound:
            log.info("pulling image %s", image)
            self.client.images.pull(image)

    def _ensure_network(self, ws):
        try:
            return self.client.networks.get(ws["network"])
        except NotFound:
            return self.client.networks.create(
                ws["network"], driver="bridge", labels=self._labels(ws)
            )

    def _ensure_volume(self, name: str, ws):
        try:
            return self.client.volumes.get(name)
        except NotFound:
            return self.client.volumes.create(name, labels=self._labels(ws))

    def _workspace_env(self, ws, template: dict, settings: dict, public_host: str = "") -> dict[str, str]:
        env = {str(k): str(v) for k, v in template.get("env", {}).items()}
        host = (public_host or settings.get("public_host") or "localhost").strip().lower()
        models, default_id = llm_config.resolve_models(settings)
        default_model = next(model for model in models if model["id"] == default_id)
        # Legacy single-model variables mirror the default model so older
        # configure.py copies and sidecars keep working; LLM_MODELS carries all.
        env.update(
            {
                "LLM_BASE_URL": settings.get("llm_base_url", ""),
                "LLM_MODELS": llm_config.models_env_json(models),
                "LLM_MODEL_DISCOVERY": llm_config.resolve_discovery(settings),
                "LLM_MODEL_ID": default_id,
                "LLM_MODEL_NAME": default_model["name"],
                "LLM_API_KEY": settings.get("llm_api_key", ""),
                "LLM_CONTEXT": str(default_model["context"]),
                "LLM_OUTPUT": str(default_model["output"]),
                "LLM_PROVIDER_NAME": settings.get("llm_provider_name", "Local LLM"),
                "LLM_TOOLS": "true" if default_model["tools"] else "false",
                "LLM_REASONING": "true" if default_model["reasoning"] else "false",
                "LLM_REASONING_EFFORTS": (
                    ",".join(default_model["reasoning_efforts"])
                    if default_model["reasoning"]
                    else ""
                ),
                "LLM_VISION": "true" if default_model["vision"] else "false",
                "LLM_LOCAL_ONLY": settings.get("llm_local_only", "true"),
            }
        )
        # Project env (spec 06): one container per user, so every project's
        # vars land in the same environment; naming conventions keep them apart.
        env.update(db.project_env_map(int(ws["user_id"])))
        env.update(
            {
                "OPENCODE_PASSWORD": ws["opencode_password"],
                # What the workspace tells its own agent about how it is reached.
                # Display-only: kept out of the config fingerprint so reaching the
                # portal through another host does not recreate a running stack.
                "DEVHUB_CONTAINER": ws["container_name"],
                "DEVHUB_USERNAME": ws["container_name"].removeprefix("devhub-ws-"),
                "DEVHUB_TEMPLATE_ID": ws["template_id"],
                "DEVHUB_BASE_PORT": str(ws["base_port"]),
                "DEVHUB_PUBLIC_HOST": host,
                "DEVHUB_PORTS": "|".join(
                    f"{port['name']}:{ws['base_port'] + port['offset'] if port['offset'] else port['container']}:{ws['base_port'] + port['offset']}"
                    for port in template["ports"]
                ),
            }
        )
        return {k: v for k, v in env.items() if v != ""}

    def _image_id(self, image: str) -> str:
        try:
            return self.client.images.get(image).id
        except (NotFound, DockerException):
            return image

    def _selected_image(self, template: dict) -> str:
        """Prefer the common workspace image; fall back to the template image.

        devhub/workspace:latest carries every starter (spec 13.6), so one
        image serves any template choice. Template images stay usable when it
        has not been built.
        """
        try:
            self.client.images.get(WORKSPACE_IMAGE)
            return WORKSPACE_IMAGE
        except (NotFound, DockerException):
            return template["image"]

    def _sidecar_env(self, spec: dict, env: dict) -> dict[str, str]:
        merged = {str(k): str(v) for k, v in spec.get("env", {}).items()}
        merged.update({k: v for k, v in env.items() if k.startswith("LLM_")})
        return merged

    def _published_ports(self, ws) -> dict[str, int]:
        """Container port -> host port for this workspace.

        Spec 13.3: every preview port is published with the same number on
        both sides. Starters listen via `devhub-port <name>`, which returns
        the host number from `.devhub.json`, so the agent's `curl
        127.0.0.1:<port>` and the user's URL are the same port. Only offset 0
        (OpenCode) keeps its fixed container port.
        """
        ports: dict[str, int] = {f"{OPENCODE_PORT}/tcp": ws["base_port"]}
        for offset in range(1, self.cfg.WORKSPACE_SLOT_STRIDE):
            host_port = ws["base_port"] + offset
            ports[f"{host_port}/tcp"] = host_port
        return ports

    def _resolve_limits(self, ws, settings: dict) -> dict[str, object]:
        """Per-user overrides (spec 07) win over the global settings, which
        fall back to the Config defaults."""
        mem, cpus, pids = db.user_limits(int(ws["user_id"]))
        memory = mem or settings.get("workspace_memory") or self.cfg.WORKSPACE_MEMORY
        try:
            cpu_value = float(cpus if cpus is not None else settings.get("workspace_cpus", self.cfg.WORKSPACE_CPUS))
        except (TypeError, ValueError):
            cpu_value = float(self.cfg.WORKSPACE_CPUS)
        try:
            pids_value = int(pids if pids is not None else settings.get("workspace_pids", self.cfg.WORKSPACE_PIDS))
        except (TypeError, ValueError):
            pids_value = int(self.cfg.WORKSPACE_PIDS)
        return {"memory": str(memory), "cpus": cpu_value, "pids": pids_value}

    def _config_fingerprint(self, ws, template: dict, env: dict, limits: dict | None = None) -> str:
        """Hash everything that decides the container spec, image IDs included."""
        if limits is None:
            limits = self._resolve_limits(ws, db.get_settings())
        ports = self._published_ports(ws)
        sidecars = [
            {
                "name": spec.get("name"),
                "image": self._image_id(spec["image"]),
                "env": self._sidecar_env(spec, env),
                "command": spec.get("command"),
                "volumes": [
                    f"{ws['volume']}-{spec.get('name')}-{mount.get('name', 'data')}:{mount['target']}"
                    for mount in spec.get("volumes", [])
                ],
                "memory": spec.get("memory", "512m"),
                "cpus": str(spec.get("cpus", 0.5)),
                "pids": int(spec.get("pids", 256)),
            }
            for spec in template.get("sidecars", [])
            if spec.get("name")
        ]
        payload = {
            "image": self._image_id(self._selected_image(template)),
            "ports": ports,
            "env": {k: v for k, v in env.items() if not k.startswith("DEVHUB_")},
            "memory": limits["memory"],
            "cpus": limits["cpus"],
            "pids": limits["pids"],
            "sidecars": sidecars,
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]

    # ------------------------------------------------------------------ lifecycle

    def start(self, ws, settings: dict, public_host: str = "") -> None:
        template = self.template(ws["template_id"])
        image = self._selected_image(template)
        self._ensure_image(image)
        network = self._ensure_network(ws)
        self._ensure_volume(ws["volume"], ws)

        env = self._workspace_env(ws, template, settings, public_host)
        limits = self._resolve_limits(ws, settings)
        fingerprint = self._config_fingerprint(ws, template, env, limits)

        container = None
        try:
            container = self.client.containers.get(ws["container_name"])
        except NotFound:
            pass
        if container is not None and container.labels.get(CONFIG_LABEL) != fingerprint:
            log.info(
                "recreating %s: template image or workspace settings changed",
                ws["container_name"],
            )
            self._remove_stack_containers(ws)
            container = None

        self._start_sidecars(ws, template, network, env, fingerprint)

        if container is not None:
            if container.status != "running":
                container.start()
            return

        ports = self._published_ports(ws)
        self._run_main(image, ws, env, limits, network, ports, fingerprint)

    def _run_main(self, image, ws, env, limits, network, ports, fingerprint) -> None:
        """Create+start the main container, retrying a dockerd race.

        A just-removed container can hold its host port bindings for a moment
        after removal, so a restart that immediately starts the replacement
        can fail with "port is already allocated". Retrying with the leftover
        container removed each round keeps the operation atomic enough and
        never leaves a half-created container behind.
        """
        last: APIError | None = None
        for attempt in range(15):
            self.remove_main(ws)
            container = self.client.containers.create(
                image,
                name=ws["container_name"],
                detach=True,
                environment=env,
                volumes={ws["volume"]: {"bind": "/home/dev", "mode": "rw"}},
                ports=ports,
                network=network.name,
                mem_limit=limits["memory"],
                nano_cpus=int(limits["cpus"] * 1_000_000_000),
                pids_limit=limits["pids"],
                restart_policy={"Name": "unless-stopped"},
                labels={**self._labels(ws), CONFIG_LABEL: fingerprint},
            )
            try:
                container.start()
                return
            except APIError as exc:
                last = exc
                if "port is already allocated" not in str(exc):
                    self.remove_main(ws)
                    raise
                log.info("host ports not released yet; retry %d for %s", attempt + 1, ws["container_name"])
                time.sleep(1.0)
        self.remove_main(ws)
        assert last is not None
        raise last

    def _start_sidecars(self, ws, template: dict, network, env: dict, fingerprint: str) -> None:
        for spec in template.get("sidecars", []):
            name = spec.get("name")
            if not name:
                continue
            container_name = f"{ws['container_name']}-{name}"
            try:
                self._ensure_image(spec["image"])
                container = self.client.containers.get(container_name)
                if container.labels.get(CONFIG_LABEL) != fingerprint:
                    log.info("recreating sidecar %s: workspace config changed", container_name)
                    container.remove(force=True)
                else:
                    if container.status != "running":
                        container.start()
                    continue
            except NotFound:
                pass

            binds = []
            for mount in spec.get("volumes", []):
                volume_name = f"{ws['volume']}-{name}-{mount.get('name', 'data')}"
                self._ensure_volume(volume_name, ws)
                binds.append(f"{volume_name}:{mount['target']}")

            env_for_sidecar = self._sidecar_env(spec, env)
            host_config = self.client.api.create_host_config(
                binds=binds,
                restart_policy={"Name": "unless-stopped"},
                mem_limit=spec.get("memory", "512m"),
                nano_cpus=int(float(spec.get("cpus", 0.5)) * 1_000_000_000),
                pids_limit=int(spec.get("pids", 256)),
            )
            networking_config = self.client.api.create_networking_config(
                {network.name: self.client.api.create_endpoint_config(aliases=[name])}
            )
            created = self.client.api.create_container(
                image=spec["image"],
                name=container_name,
                environment=env_for_sidecar,
                command=spec.get("command") or None,
                host_config=host_config,
                networking_config=networking_config,
                labels={**self._labels(ws), CONFIG_LABEL: fingerprint},
            )
            self.client.api.start(created["Id"])

    def stop(self, ws) -> None:
        for name in self._stack_names(ws):
            try:
                container = self.client.containers.get(name)
                if container.status == "running":
                    container.stop(timeout=20)
            except NotFound:
                continue

    def restart(self, ws, settings: dict, public_host: str = "") -> None:
        self.remove_main(ws)
        self.start(ws, settings, public_host)

    def remove_main(self, ws) -> None:
        try:
            self.client.containers.get(ws["container_name"]).remove(force=True)
        except NotFound:
            pass

    def _remove_stack_containers(self, ws) -> None:
        for name in self._stack_names(ws):
            try:
                self.client.containers.get(name).remove(force=True)
            except NotFound:
                pass

    def destroy_stack(self, ws, keep_volume: bool = True) -> None:
        self.stop(ws)
        self._remove_stack_containers(ws)
        try:
            self.client.networks.get(ws["network"]).remove()
        except NotFound:
            pass
        if not keep_volume:
            try:
                for volume in self.client.volumes.list(
                    filters={"label": f"devhub.workspace={ws['container_name']}"}
                ):
                    volume.remove(force=True)
            except (NotFound, APIError):
                pass

    def _stack_names(self, ws) -> list[str]:
        names = [ws["container_name"]]
        try:
            for container in self.client.containers.list(
                all=True, filters={"label": f"devhub.workspace={ws['container_name']}"}
            ):
                if container.name not in names:
                    names.append(container.name)
        except DockerException:
            pass
        return names

    # -------------------------------------------------------------------- status

    def running_workspaces(self) -> list[str]:
        """Workspace container names that are running. Sidecars collapse into their stack."""
        try:
            containers = self.client.containers.list(
                filters={"label": f"{MANAGED_LABEL}=true", "status": "running"}
            )
        except DockerException as exc:
            log.warning("could not list running workspaces: %s", exc)
            return []
        names = {c.labels.get("devhub.workspace") or c.name for c in containers}
        return sorted(names)

    def status(self, ws) -> str:
        try:
            container = self.client.containers.get(ws["container_name"])
            return container.status
        except NotFound:
            return "missing"
        except DockerException as exc:
            log.warning("status check failed for %s: %s", ws["container_name"], exc)
            return "unknown"

    def opencode_port(self, ws) -> tuple[str, int] | None:
        template = self.templates.get(ws["template_id"])
        if not template:
            return None
        for port in template["ports"]:
            if port["offset"] == 0:
                return "4096/tcp", ws["base_port"] + port["offset"]
        return None

    def is_ready(self, ws) -> bool:
        target = self.opencode_port(ws)
        if not target:
            return False
        _, host_port = target
        try:
            with socket.create_connection(("127.0.0.1", host_port), timeout=1.5):
                pass
        except OSError:
            return False
        request = urllib.request.Request(
            f"http://127.0.0.1:{host_port}/", headers={"Accept": "text/html"}
        )
        try:
            with urllib.request.urlopen(request, timeout=2.5) as response:
                return response.status < 500
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def wait_ready(self, ws, timeout: int | None = None) -> bool:
        deadline = time.time() + (timeout or self.cfg.WORKSPACE_START_TIMEOUT)
        while time.time() < deadline:
            if self.is_ready(ws):
                return True
            time.sleep(1.5)
        return False

    # ------------------------------------------------------------- project dirs

    def project_directory(self, project) -> str:
        """Container path of a project (spec 13.1): default keeps /home/dev/workspace."""
        if project["slug"] == "default":
            return WORKSPACE_DIR
        return f"{PROJECTS_DIR}/{project['slug']}"

    def preview_ports(self, project) -> list[dict]:
        """Preview ports of a project as [{name, port}]; container port == host port."""
        template = self.template(project["template_id"])
        return [
            {"name": port["name"], "port": int(project["port_start"]) + int(port["offset"]) - 1}
            for port in template["ports"]
            if int(port["offset"]) > 0
        ]

    def provision_project(self, ws, project) -> None:
        """Create the project directory with starter, .devhub.json (spec 13.5).

        Idempotent — safe on every start and right after a project is created
        while the container is running. Files land owned by `dev`.
        """
        directory = shlex.quote(self.project_directory(project))
        starter = shlex.quote(f"/opt/starters/{project['template_id']}")
        container = self.client.containers.get(ws["container_name"])
        # Copy the starter unless it was already copied (.devhub-provisioned).
        # Portal-written files (.devhub.json, AGENTS.md) do not count as user
        # content, so a project created while an old image lacked the starter
        # still gets seeded after the container is recreated.
        result = container.exec_run(
            [
                "bash", "-lc",
                f"mkdir -p {directory} && "
                f"if [ -d {starter} ] && [ ! -e {directory}/.devhub-provisioned ] "
                f"&& [ -z \"$(ls -A {directory} -I .devhub.json -I AGENTS.md -I .git)\" ]; then "
                f"cp -a {starter}/. {directory}/ && touch {directory}/.devhub-provisioned; fi",
            ],
            user="dev",
            demux=False,
        )
        if result.exit_code != 0:
            raise WorkspaceError(
                f"could not provision {self.project_directory(project)}: "
                f"{(result.output or b'').decode('utf-8', 'replace')[:200]}"
            )
        payload = {
            "slug": project["slug"],
            "name": project["name"],
            "template": project["template_id"],
            "opencode": {"container": OPENCODE_PORT, "host": int(ws["base_port"])},
            "ports": {p["name"]: p["port"] for p in self.preview_ports(project)},
            # Names only (spec 06): the values stay out of the container's
            # world-readable metadata; AGENTS.md points at them.
            "env_keys": [row["key"] for row in db.list_project_env(int(project["id"]))],
        }
        blob = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
        result = container.exec_run(
            ["bash", "-lc", f"echo {blob} | base64 -d > {directory}/.devhub.json"],
            user="dev",
            demux=False,
        )
        if result.exit_code != 0:
            raise WorkspaceError(
                f"could not write {self.project_directory(project)}/.devhub.json: "
                f"{(result.output or b'').decode('utf-8', 'replace')[:200]}"
            )

    def run_configure(self, ws) -> None:
        """Refresh AGENTS.md (and git repos) for every provisioned project."""
        container = self.client.containers.get(ws["container_name"])
        result = container.exec_run(
            ["python3", "/usr/local/lib/devhub/configure.py"],
            user="dev",
            demux=False,
        )
        if result.exit_code != 0:
            log.warning(
                "configure.py failed in %s: %s",
                ws["container_name"],
                (result.output or b"").decode("utf-8", "replace")[:200],
            )

    def remove_project_directory(self, ws, project) -> None:
        """Delete a project's directory when the project is deleted (volume kept otherwise)."""
        if project["slug"] == "default":
            return
        directory = shlex.quote(self.project_directory(project))
        try:
            self.client.containers.get(ws["container_name"]).exec_run(
                ["bash", "-lc", f"rm -rf {directory}"], user="dev", demux=False
            )
        except (NotFound, APIError, DockerException) as exc:
            log.warning("could not remove %s: %s", directory, exc)

    # ------------------------------------------- git credentials (plan 09)

    def sync_git_credentials(self, ws, credentials: list[dict]) -> bool:
        """Push the user's decrypted credentials into a running container.

        The payload is staged as a 0600 file via put_archive; it never appears
        in argv or environment variables. Returns False on failure (logged
        without the payload or secret values) so the caller can tell the user.
        """
        payload = json.dumps({"credentials": credentials}, ensure_ascii=False).encode("utf-8")
        try:
            container = self.client.containers.get(ws["container_name"])
        except (NotFound, APIError, DockerException):
            log.warning("git sync skipped: container unavailable for %s", ws["container_name"])
            return False
        tmpdir = tempfile.mkdtemp(prefix="devhub-gitsync-")
        tar_path = Path(tmpdir) / "payload.tar"
        try:
            mkdir = container.exec_run(
                [
                    "bash", "-lc",
                    "mkdir -p /tmp/devhub-git-sync && chmod 700 /tmp/devhub-git-sync",
                ],
                user="dev",
                demux=False,
            )
            if mkdir.exit_code != 0:
                log.warning("git sync failed: could not prepare scratch dir")
                return False
            with tarfile.open(tar_path, "w") as archive:
                info = tarfile.TarInfo("payload.json")
                info.size = len(payload)
                info.mode = 0o600
                info.uid = 1000
                info.gid = 1000
                info.uname = "dev"
                info.gname = "dev"
                archive.addfile(info, io.BytesIO(payload))
            with open(tar_path, "rb") as handle:
                self.client.api.put_archive(container.id, "/tmp/devhub-git-sync", handle)
            result = container.exec_run(
                ["python3", "/usr/local/lib/devhub/git_sync.py", "/tmp/devhub-git-sync/payload.json"],
                user="dev",
                environment={"HOME": "/home/dev"},
                demux=False,
            )
            if result.exit_code != 0:
                output = (result.output or b"").decode("utf-8", "replace").strip()
                log.warning(
                    "git credential sync failed for %s: %s",
                    ws["container_name"],
                    output[:200] or f"exit {result.exit_code}",
                )
                return False
            return True
        except (NotFound, APIError, DockerException, OSError, tarfile.TarError) as exc:
            log.warning("git credential sync failed for %s: %s", ws["container_name"], exc)
            return False
        finally:
            try:
                container.exec_run(
                    ["bash", "-lc", "rm -rf /tmp/devhub-git-sync"], user="dev", demux=False
                )
            except (NotFound, APIError, DockerException):
                pass
            shutil.rmtree(tmpdir, ignore_errors=True)

    # ------------------------------------------- shared skills

    def sync_skills(self, ws, skills_payload: list[dict]) -> bool:
        """Push a user's enabled shared skills into ~/.config/opencode/skills.

        Like Git credential sync, the JSON payload is staged as a 0600 file via
        put_archive and consumed by a container-side helper. Skill contents are
        not secret, but the same path avoids argv/shell size limits.
        """
        payload = json.dumps({"skills": skills_payload}, ensure_ascii=False).encode("utf-8")
        try:
            container = self.client.containers.get(ws["container_name"])
        except (NotFound, APIError, DockerException):
            log.warning("skills sync skipped: container unavailable for %s", ws["container_name"])
            return False
        tmpdir = tempfile.mkdtemp(prefix="devhub-skillsync-")
        tar_path = Path(tmpdir) / "payload.tar"
        try:
            mkdir = container.exec_run(
                [
                    "bash", "-lc",
                    "mkdir -p /tmp/devhub-skills-sync && chmod 700 /tmp/devhub-skills-sync",
                ],
                user="dev",
                demux=False,
            )
            if mkdir.exit_code != 0:
                log.warning("skills sync failed: could not prepare scratch dir")
                return False
            with tarfile.open(tar_path, "w") as archive:
                info = tarfile.TarInfo("payload.json")
                info.size = len(payload)
                info.mode = 0o600
                info.uid = 1000
                info.gid = 1000
                info.uname = "dev"
                info.gname = "dev"
                archive.addfile(info, io.BytesIO(payload))
            with open(tar_path, "rb") as handle:
                self.client.api.put_archive(container.id, "/tmp/devhub-skills-sync", handle)
            result = container.exec_run(
                ["python3", "/usr/local/lib/devhub/skills_sync.py", "/tmp/devhub-skills-sync/payload.json"],
                user="dev",
                environment={"HOME": "/home/dev"},
                demux=False,
            )
            if result.exit_code != 0:
                output = (result.output or b"").decode("utf-8", "replace").strip()
                log.warning(
                    "skills sync failed for %s: %s",
                    ws["container_name"],
                    output[:200] or f"exit {result.exit_code}",
                )
                return False
            return True
        except (NotFound, APIError, DockerException, OSError, tarfile.TarError) as exc:
            log.warning("skills sync failed for %s: %s", ws["container_name"], exc)
            return False
        finally:
            try:
                container.exec_run(
                    ["bash", "-lc", "rm -rf /tmp/devhub-skills-sync"], user="dev", demux=False
                )
            except (NotFound, APIError, DockerException):
                pass
            shutil.rmtree(tmpdir, ignore_errors=True)

    def move_project_directory(self, ws, project, new_slug: str) -> None:
        """Move /home/dev/projects/<old slug> to the new slug inside a running container (plan 15)."""
        old_dir = f"{PROJECTS_DIR}/{project['slug']}"
        new_dir = f"{PROJECTS_DIR}/{new_slug}"
        old_q = shlex.quote(old_dir)
        new_q = shlex.quote(new_dir)
        script = (
            f"if [ -e {new_q} ]; then exit 17; fi\n"
            f"if [ -d {old_q} ]; then mv -- {old_q} {new_q} || exit 18; fi\n"
            "exit 0"
        )
        try:
            container = self.client.containers.get(ws["container_name"])
            result = container.exec_run(
                ["bash", "-lc", script], user="dev", demux=False
            )
        except (NotFound, APIError, DockerException) as exc:
            raise WorkspaceError(f"プロジェクトのディレクトリを移動できませんでした: {exc}") from exc
        if result.exit_code == 17:
            raise WorkspaceError(f"移動先のディレクトリが既に存在します: {new_dir}")
        if result.exit_code == 18:
            raise WorkspaceError(f"プロジェクトのディレクトリを移動できませんでした: {old_dir}")
        if result.exit_code != 0:
            output = (result.output or b"").decode("utf-8", "replace").strip()
            raise WorkspaceError(f"プロジェクトのディレクトリを移動できませんでした: {output[:200]}")

    # ------------------------------------------------------------- git (spec 03)

    def git_status(self, ws, project) -> dict | None:
        """Branch, last commit and dirty flag of a project repo in one exec.

        None when the directory has no usable git repo (or git hangs: the
        in-container `timeout` cuts it off and the cache stays shown).
        """
        directory = shlex.quote(self.project_directory(project))
        script = (
            f"cd {directory} && if [ -d .git ]; then"
            " timeout 10 git symbolic-ref --short -q HEAD 2>/dev/null || timeout 10 git rev-parse --abbrev-ref HEAD 2>/dev/null; echo ---;"
            " timeout 10 git log -1 --format='%h %ct' 2>/dev/null; echo ---;"
            " timeout 10 git status --porcelain=v1 2>/dev/null | head -n 1; fi"
        )
        try:
            container = self.client.containers.get(ws["container_name"])
            result = container.exec_run(["bash", "-lc", script], user="dev", demux=False)
        except (NotFound, APIError, DockerException) as exc:
            log.warning("git_status for %s failed: %s", project["slug"], exc)
            return None
        lines = (result.output or b"").decode("utf-8", "replace").split("---")
        if result.exit_code != 0 or not lines or not lines[0].strip():
            return None
        branch = lines[0].strip()
        commit_hash: str | None = None
        committed_at: str | None = None
        if len(lines) > 1 and lines[1].strip():
            parts = lines[1].strip().split()
            commit_hash = parts[0]
            if len(parts) > 1:
                try:
                    committed_at = datetime.fromtimestamp(
                        int(parts[1]), tz=timezone.utc
                    ).replace(microsecond=0).isoformat()
                except ValueError:
                    committed_at = None
        dirty = len(lines) > 2 and bool(lines[2].strip())
        return {"branch": branch, "hash": commit_hash, "committed_at": committed_at, "dirty": dirty}

    def create_bundle(self, ws, project) -> bytes:
        """`git bundle --all` of the project repo, returned as bytes (spec 03)."""
        directory = shlex.quote(self.project_directory(project))
        tmp = shlex.quote(f"/tmp/devhub-bundle-{project['slug']}.bundle")
        container = self.client.containers.get(ws["container_name"])
        result = container.exec_run(
            ["bash", "-lc", f"timeout 60 git -C {directory} bundle create {tmp} --all"],
            user="dev",
            demux=True,
        )
        if result.exit_code != 0:
            stderr = result.output[1] if isinstance(result.output, tuple) and len(result.output) > 1 else b""
            raise WorkspaceError(
                f"git bundle failed: {(stderr or b'').decode('utf-8', 'replace')[:300]}"
            )
        try:
            stream, _stat = self.client.api.get_archive(container.id, f"/tmp/devhub-bundle-{project['slug']}.bundle")
            payload = b"".join(stream)
        except (NotFound, APIError, DockerException) as exc:
            raise WorkspaceError(f"could not fetch the bundle: {exc}") from exc
        finally:
            try:
                container.exec_run(["bash", "-lc", f"rm -f {tmp}"], user="dev", demux=False)
            except (NotFound, APIError, DockerException):
                pass
        expected_name = f"devhub-bundle-{project['slug']}.bundle"
        data = _read_bundle_archive(payload, expected_name)
        if not data.startswith(b"# v2 git bundle"):
            raise WorkspaceError("bundle file is not a git bundle")
        if len(data) > IMPORT_MAX_BYTES:
            raise WorkspaceError(f"bundle is larger than {IMPORT_MAX_BYTES // (1024 * 1024)} MiB")
        return data

    # ------------------------------------------------------- export / import

    def export_archive(self, ws, project):
        """Return a generator of `tar czf -` bytes for the project directory (spec 01).

        The container lookup and exec creation happen eagerly so a stopped
        container or bad path fails before the portal starts streaming a reply.
        demux keeps stderr warnings out of the archive.
        """
        directory = shlex.quote(self.project_directory(project))
        container = self.client.containers.get(ws["container_name"])
        try:
            exec_id = self.client.api.exec_create(
                container.id, ["bash", "-lc", f"tar czf - -C {directory} ."], user="dev"
            )["Id"]
        except (APIError, DockerException) as exc:
            raise WorkspaceError(f"could not start export: {exc}") from exc
        return self._stream_export(exec_id, project)

    def _stream_export(self, exec_id: str, project):
        try:
            for stdout, _stderr in self.client.api.exec_start(exec_id, stream=True, demux=True):
                if stdout:
                    yield stdout
        except (APIError, DockerException) as exc:
            log.warning("export stream for %s failed: %s", project["slug"], exc)
            raise
        info = self.client.api.exec_inspect(exec_id)
        if info.get("ExitCode"):
            log.warning(
                "export tar for %s exited %s", project["slug"], info.get("ExitCode")
            )

    def _stage_upload(self, container, host_path, payload_name: str) -> None:
        """Put the spooled upload at IMPORT_TMP/<payload_name> inside the container.

        The upload is wrapped in a single-member tar so the daemon can only
        ever create the payload file itself.
        """
        mkdir = container.exec_run(
            ["bash", "-lc", f"mkdir -p {shlex.quote(IMPORT_TMP)}"], user="dev", demux=False
        )
        if mkdir.exit_code != 0:
            raise WorkspaceError("could not prepare the import scratch directory")
        wrapper_path = f"{host_path}.wrapper.tar"
        with tarfile.open(wrapper_path, "w") as wrapper:
            wrapper.add(str(host_path), arcname=payload_name)
        try:
            with open(wrapper_path, "rb") as handle:
                self.client.api.put_archive(container.id, IMPORT_TMP, handle)
        except (APIError, DockerException) as exc:
            raise WorkspaceError(f"could not stage the upload: {exc}") from exc

    def import_archive(self, ws, project, host_path) -> None:
        """Validate and extract an uploaded tar.gz into the project directory (spec 01).

        The archive's own entries are listed and rejected if unsafe before
        anything is extracted.
        """
        container = self.client.containers.get(ws["container_name"])
        payload_name = "payload.tar.gz"
        payload = f"{IMPORT_TMP}/{payload_name}"
        try:
            self._stage_upload(container, host_path, payload_name)

            listing = self._exec_text(container, ["bash", "-lc", f"tar tzvf {payload}"])
            self._validate_tar_listing(listing)

            directory = shlex.quote(self.project_directory(project))
            result = container.exec_run(
                ["bash", "-lc", f"tar xzf {payload} -C {directory}"],
                user="dev",
                demux=True,
            )
            if result.exit_code != 0:
                stderr = result.output[1] if isinstance(result.output, tuple) and len(result.output) > 1 else b""
                raise WorkspaceError(
                    f"could not extract the archive: {(stderr or b'').decode('utf-8', 'replace')[:300]}"
                )
        finally:
            try:
                container.exec_run(
                    ["bash", "-lc", f"rm -rf {shlex.quote(IMPORT_TMP)}"], user="dev", demux=False
                )
            except (NotFound, APIError, DockerException):
                pass
            Path(f"{host_path}.wrapper.tar").unlink(missing_ok=True)

    def import_bundle(self, ws, project, host_path) -> None:
        """Restore a project directory from an uploaded git bundle (spec 03).

        `git clone` creates the target directory itself, so the caller must
        have removed the provisioned starter first.
        """
        container = self.client.containers.get(ws["container_name"])
        payload = f"{IMPORT_TMP}/payload.bundle"
        try:
            self._stage_upload(container, host_path, "payload.bundle")
            head = self._exec_text(container, ["bash", "-lc", f"head -c 15 {payload}"])
            if not head.startswith("# v2 git bundle"):
                raise WorkspaceError("アップロードされたファイルは git バンドルではありません。")
            directory = shlex.quote(self.project_directory(project))
            parent = shlex.quote(str(PurePosixPath(self.project_directory(project)).parent))
            result = container.exec_run(
                ["bash", "-lc", f"mkdir -p {parent} && timeout 60 git clone --quiet {payload} {directory}"],
                user="dev",
                demux=True,
            )
            if result.exit_code != 0:
                stderr = result.output[1] if isinstance(result.output, tuple) and len(result.output) > 1 else b""
                raise WorkspaceError(
                    f"バンドルの復元に失敗しました: {(stderr or b'').decode('utf-8', 'replace')[:300]}"
                )
        finally:
            try:
                container.exec_run(
                    ["bash", "-lc", f"rm -rf {shlex.quote(IMPORT_TMP)}"], user="dev", demux=False
                )
            except (NotFound, APIError, DockerException):
                pass
            Path(f"{host_path}.wrapper.tar").unlink(missing_ok=True)

    def _exec_text(self, container, command: list[str]) -> str:
        result = container.exec_run(command, user="dev", demux=False)
        output = (result.output or b"").decode("utf-8", "replace")
        if result.exit_code != 0:
            raise WorkspaceError(
                f"archive is not a readable tar.gz: {output.strip()[:300] or f'exit {result.exit_code}'}"
            )
        return output

    def _validate_tar_listing(self, listing: str) -> None:
        """Reject archives that could escape the project directory.

        `tar tzvf` lines are `mode owner/size date time name...`; only plain
        files and directories are accepted — no symlinks, hardlinks, devices,
        absolute paths or `..` segments.
        """
        lines = [line for line in listing.splitlines() if line.strip()]
        if not lines:
            raise WorkspaceError("the archive is empty")
        if len(lines) > 20000:
            raise WorkspaceError(f"too many entries in the archive ({len(lines)})")
        for line in lines:
            fields = line.split()
            if len(fields) < 6:
                raise WorkspaceError(f"unreadable tar listing: {line[:100]}")
            mode, name = fields[0], " ".join(fields[5:])
            if not mode or mode[0] not in "-d":
                raise WorkspaceError(f"unsupported entry type in the archive: {line[:100]}")
            if name.startswith("/") or ".." in PurePosixPath(name).parts:
                raise WorkspaceError(f"unsafe path in the archive: {name[:120]}")

    # ------------------------------------------------------------------ probes

    def probe_preview(self, host_port: int) -> tuple[bool, int | None, str | None]:
        """GET http://127.0.0.1:<port>/ and report (listening, status, page title).

        Any HTTP answer — even a 404 — proves something is listening on the
        published port; a connection failure means the app is not up.
        """
        request = urllib.request.Request(
            f"http://127.0.0.1:{host_port}/", headers={"Accept": "text/html"}
        )
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                body = response.read(32768).decode("utf-8", "replace")
                match = TITLE_RE.search(body)
                return True, response.status, (match.group(1).strip() if match else None)
        except urllib.error.HTTPError as exc:
            return True, exc.code, None
        except (urllib.error.URLError, OSError, ValueError):
            return False, None, None

    def pairing_link(self, ws, public_host: str) -> str:
        template = self.template(ws["template_id"])
        opencode = next((p for p in template["ports"] if p["offset"] == 0), None)
        if opencode is None:
            raise WorkspaceError("template has no OpenCode port")
        url = f"http://{public_host}:{ws['base_port'] + opencode['offset']}"
        last_error = ""
        for _ in range(5):
            try:
                container = self.client.containers.get(ws["container_name"])
                result = container.exec_run(
                    ["opencode", "pair", "--url", url],
                    user="dev",
                    environment={
                        "HOME": "/home/dev",
                        "OPENCODE_PASSWORD": ws["opencode_password"],
                    },
                    demux=False,
                )
                output = (result.output or b"").decode("utf-8", "replace")
                match = PAIR_RE.search(output)
                if match:
                    return match.group(0)
                last_error = output.strip() or f"exit {result.exit_code}"
            except (NotFound, APIError, DockerException) as exc:
                last_error = str(exc)
            time.sleep(2)
        raise WorkspaceError(f"could not create pairing link: {last_error[:400]}")

    def browser_pair_fragment(self, ws, public_host: str) -> str | None:
        """Return the "#pair=<code>" / "#token=<code>" fragment for a fresh pairing link.

        OpenCode 2.6 replaced the session cookie with a single-use browser code:
        GET /auth/connect/<code> answers 302 with Location "/#pair=<code>" and the
        SPA exchanges it for a localStorage sign-in token. Returns None for older
        servers that answer with Set-Cookie instead.
        """
        link = self.pairing_link(ws, public_host)
        container = self.client.containers.get(ws["container_name"])
        result = container.exec_run(
            [
                "curl", "-s", "-o", "/dev/null", "-D", "-", "-m", "10",
                "-H", "Accept: text/html", "-A", "Mozilla/5.0", link,
            ],
            user="dev",
            demux=False,
        )
        output = (result.output or b"").decode("utf-8", "replace")
        if result.exit_code != 0:
            raise WorkspaceError(
                f"could not resolve pairing link: exit {result.exit_code} {output.strip()[:200]}"
            )
        for line in output.splitlines():
            if not line.lower().startswith("location:"):
                continue
            location = line.split(":", 1)[1].strip()
            fragment = location.split("#", 1)[1] if "#" in location else ""
            if PAIR_FRAGMENT_RE.match(f"#{fragment}"):
                return f"#{fragment}"
        return None

    def pair_cookie(self, ws, public_host: str) -> tuple[str, str]:
        """Apply a pairing link from inside the container and return the session cookie it mints.

        The portal hands that cookie to the browser directly, so the browser never
        loads an OpenCode page before it is authenticated. OpenCode answers such a
        request set with 401 + WWW-Authenticate: Basic, which makes the browser show
        a sign-in dialog until the app retries.
        """
        link = self.pairing_link(ws, public_host)
        template = self.template(ws["template_id"])
        opencode = next((p for p in template["ports"] if p["offset"] == 0), None)
        if opencode is None:
            raise WorkspaceError("template has no OpenCode port")
        # OpenCode names the cookie after the published port. Only that cookie may be
        # forwarded: a container answering with `session=...` would otherwise overwrite
        # the portal's own session cookie in the user's browser.
        expected_name = f"opencode_session_{ws['base_port'] + opencode['offset']}"
        container = self.client.containers.get(ws["container_name"])
        result = container.exec_run(
            [
                "curl", "-s", "-o", "/dev/null", "-D", "-", "-m", "10",
                "-H", "Accept: text/html", "-A", "Mozilla/5.0", link,
            ],
            user="dev",
            demux=False,
        )
        output = (result.output or b"").decode("utf-8", "replace")
        if result.exit_code != 0:
            raise WorkspaceError(
                f"could not apply pairing link: exit {result.exit_code} {output.strip()[:200]}"
            )
        for line in output.splitlines():
            if not line.lower().startswith("set-cookie:"):
                continue
            name, _, value = line.split(":", 1)[1].strip().partition("=")
            if name != expected_name:
                # Only the expected OpenCode cookie is ever returned to the
                # browser, so unrelated Set-Cookie headers are harmless.
                continue
            value = value.split(";")[0].strip()
            if not value or not COOKIE_VALUE_RE.fullmatch(value):
                raise WorkspaceError("session cookie value was not usable")
            return name, value
        raise WorkspaceError("pairing link did not mint a session cookie")

    def _opencode_api(self, ws, method: str, path: str, payload: dict | None = None):
        container = self.client.containers.get(ws["container_name"])
        command = ["opencode", "api", method, path]
        if payload is not None:
            command += ["-d", json.dumps(payload)]
        result = container.exec_run(
            command,
            user="dev",
            environment={
                "HOME": "/home/dev",
                "OPENCODE_PASSWORD": ws["opencode_password"],
            },
            demux=False,
        )
        output = (result.output or b"").decode("utf-8", "replace")
        if result.exit_code != 0:
            raise WorkspaceError(f"opencode api failed: {output.strip()[:400]}")
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise WorkspaceError(
                f"opencode api returned unexpected output: {output.strip()[:400]}"
            ) from exc

    def open_session(self, ws, directory: str = WORKSPACE_DIR, title: str = SESSION_TITLE) -> str:
        """Return a session id rooted at the project directory, reusing an unused one."""
        listed = self._opencode_api(ws, "GET", "/api/session")
        for session in listed.get("data", []):
            location = session.get("location") or {}
            stamp = session.get("time") or {}
            created_at = stamp.get("created")
            if (
                session.get("id")
                and location.get("directory") == directory
                and created_at
                and created_at == stamp.get("updated")
            ):
                return session["id"]
        response = self._opencode_api(
            ws,
            "POST",
            "/api/session",
            {"location": {"directory": directory}, "title": title},
        )
        session_id = (response.get("data") or {}).get("id")
        if not session_id:
            raise WorkspaceError("opencode did not return a session id")
        return session_id

    def session_link(self, ws, public_host: str, session_id: str) -> str:
        target = self.opencode_port(ws)
        if target is None:
            raise WorkspaceError("template has no OpenCode port")
        origin = f"http://{public_host}:{target[1]}"
        quoted = urllib.parse.quote(str(session_id), safe="")
        return f"{origin}/?session={quoted}"

    # --------------------------------------------------------------------- idle

    def activity(self, ws) -> tuple[float, int]:
        """Return (cpu percent, total network bytes) for a running container."""
        container = self.client.containers.get(ws["container_name"])
        stats = container.stats(stream=False)
        cpu_percent = 0.0
        try:
            cpu = stats["cpu_stats"]
            pre = stats["precpu_stats"]
            cpu_delta = cpu["cpu_usage"]["total_usage"] - pre["cpu_usage"]["total_usage"]
            system_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
            online = cpu.get("online_cpus") or len(cpu["cpu_usage"].get("percpu_usage") or [1])
            if cpu_delta > 0 and system_delta > 0:
                cpu_percent = (cpu_delta / system_delta) * online * 100.0
        except (KeyError, TypeError, ZeroDivisionError):
            cpu_percent = 0.0
        net_bytes = 0
        for iface in (stats.get("networks") or {}).values():
            net_bytes += int(iface.get("rx_bytes", 0)) + int(iface.get("tx_bytes", 0))
        return cpu_percent, net_bytes

    def container_stats(self) -> list[dict]:
        """One usage sample per managed container (main + sidecars, spec 07)."""
        sampled_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        samples: list[dict] = []
        for container in self.client.containers.list(filters={"label": f"{MANAGED_LABEL}=true"}):
            try:
                stats = container.stats(stream=False, decode=True)
            except (DockerException, APIError):
                continue
            cpu_percent = 0.0
            try:
                cpu = stats["cpu_stats"]
                pre = stats["precpu_stats"]
                cpu_delta = cpu["cpu_usage"]["total_usage"] - pre["cpu_usage"]["total_usage"]
                system_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
                online = cpu.get("online_cpus") or len(cpu["cpu_usage"].get("percpu_usage") or [1])
                if cpu_delta > 0 and system_delta > 0:
                    cpu_percent = (cpu_delta / system_delta) * online * 100.0
            except (KeyError, TypeError, ZeroDivisionError):
                cpu_percent = 0.0
            mem = stats.get("memory_stats") or {}
            pids = (stats.get("pids_stats") or {}).get("current")
            samples.append(
                {
                    "container": container.name,
                    "sampled_at": sampled_at,
                    "cpu_percent": round(cpu_percent, 2),
                    "mem_used": int(mem.get("usage") or 0),
                    "mem_limit": int(mem.get("limit") or 0),
                    "pids": int(pids or 0),
                    "started_at": (container.attrs.get("State") or {}).get("StartedAt") or "",
                }
            )
        return samples

    def track_idle(self, ws, cpu_percent: float, net_bytes: int) -> int:
        """Update and return the number of consecutive idle observations.

        The portal's own per-cycle polling (OpenCode session list + preview
        probes) moves ~10-40 KB through the container, so the traffic guard
        sits above that baseline: real browsing or LLM traffic is far larger,
        and a live preview already touches last_active via the probe itself.
        """
        state = self._idle.setdefault(ws["container_name"], {"count": 0, "net": None})
        previous = state["net"]
        state["net"] = net_bytes
        net_delta = 0 if previous is None else max(0, net_bytes - previous)
        if cpu_percent < 2.0 and net_delta < 65536:
            state["count"] += 1
        else:
            state["count"] = 0
        return state["count"]

    def reset_idle(self, ws) -> None:
        self._idle.pop(ws["container_name"], None)
