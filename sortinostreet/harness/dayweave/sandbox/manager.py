"""Manage the per-run container used for local code execution.

An isolated sandbox without allowed hosts uses Docker's ``none`` network and
does not allocate a bridge subnet. An allowlist uses an internal network and a
separate proxy with egress. Open mode uses the default bridge.

Resources carry an instance ownership label. Failed starts and stop() remove
only resources owned by this instance, including partially created resources.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import shlex
import subprocess
import threading
import uuid


@dataclass
class ExecResult:
    stdout: str
    stderr: str
    return_code: int

    @property
    def ok(self) -> bool:
        return self.return_code == 0


def _run(cmd: str, timeout: int) -> ExecResult:
    try:
        # Avoid leaving an intermediate shell alive when the Docker client times out.
        p = subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return ExecResult(stdout="", stderr=f"timeout after {timeout}s", return_code=-1)
    return ExecResult(stdout=p.stdout, stderr=p.stderr, return_code=p.returncode)


_PROXY_IMAGE = "node:20-bookworm-slim"
_OWNER_LABEL = "io.sortinostreet.sandbox.owner"
_RUN_LABEL = "io.sortinostreet.sandbox.run"


class SandboxManager:
    def __init__(self, run_id: str, *, image: str, network_mode: str = "open",
                 llm_allowlist: list[str] | None = None,
                 host_gateway: str = "172.17.0.1") -> None:
        if network_mode not in {"open", "isolated"}:
            raise ValueError(f"Unsupported sandbox network mode: {network_mode!r}")
        self.run_id = _safe(run_id)
        self.image = image
        self.network_mode = network_mode
        self.llm_allowlist = list(llm_allowlist or [])
        self.host_gateway = host_gateway
        self._started = False
        self._owner = uuid.uuid4().hex
        self._lock = threading.RLock()
        # Record attempts before invoking Docker: a failed run can leave a container.
        self._resources: list[tuple[str, str]] = []

    @property
    def agent(self) -> str:
        return f"lb-{self.run_id}-sandbox"

    @property
    def proxy(self) -> str:
        return f"lb-{self.run_id}-proxy"

    @property
    def _net_int(self) -> str:
        return f"lb-{self.run_id}-int"

    @property
    def _net_egress(self) -> str:
        return f"lb-{self.run_id}-egress"

    @property
    def _agent_network(self) -> str:
        if self.network_mode == "open":
            return "bridge"
        return self._net_int if self.llm_allowlist else "none"

    def _labels(self) -> str:
        return (f"--label {shlex.quote(_OWNER_LABEL + '=' + self._owner)} "
                f"--label {shlex.quote(_RUN_LABEL + '=' + self.run_id)}")

    def _planned_resources(self) -> list[tuple[str, str]]:
        resources = []
        if self.network_mode == "isolated" and self.llm_allowlist:
            resources += [("network", self._net_int), ("network", self._net_egress),
                          ("container", self.proxy)]
        return resources + [("container", self.agent)]

    def _inspect(self, kind: str, name: str, timeout: int) -> dict | None:
        # Inspect only lifecycle metadata; container environment values are not read.
        if kind == "container":
            template = ('{"id":{{json .Id}},"labels":{{json .Config.Labels}},'
                        '"running":{{json .State.Running}},'
                        '"network_mode":{{json .HostConfig.NetworkMode}}}')
        else:
            template = '{"id":{{json .Id}},"labels":{{json .Labels}}}'
        result = _run(f"docker {kind} inspect --format {shlex.quote(template)} "
                      f"{shlex.quote(name)}", timeout=timeout)
        if not result.ok:
            if any(text in result.stderr.lower() for text in
                   ("no such container", "no such network", "no such object")):
                return None
            raise RuntimeError(f"sandbox {kind} inspect failed: {result.stderr.strip()[:600]}")
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or not data.get("id"):
            raise RuntimeError(f"Invalid Docker {kind} metadata for {name}")
        return data

    def _owned(self, resource: dict) -> bool:
        return (resource.get("labels") or {}).get(_OWNER_LABEL) == self._owner

    def _require_success(self, command: str, *, timeout: int, operation: str) -> ExecResult:
        result = _run(command, timeout=timeout)
        if not result.ok:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.return_code}"
            raise RuntimeError(f"{operation} failed: {detail[:600]}")
        return result

    def _create(self, kind: str, name: str, command: str, *, timeout: int, operation: str) -> None:
        existing = self._inspect(kind, name, timeout)
        if existing is not None:
            raise RuntimeError(f"Refusing to replace existing sandbox {kind}: {name}")
        if (kind, name) not in self._resources:
            self._resources.append((kind, name))
        self._require_success(command, timeout=timeout, operation=operation)

    def _cleanup(self, timeout: int) -> None:
        errors = []
        for kind, name in reversed(self._resources):
            try:
                resource = self._inspect(kind, name, timeout)
                if resource is None:
                    continue
                if not self._owned(resource):
                    raise RuntimeError(f"Refusing to remove unowned sandbox {kind}: {name}")
                # Remove the inspected ID, so a same-name replacement cannot be deleted.
                verb = "container rm -f" if kind == "container" else "network rm"
                result = _run(f"docker {verb} {shlex.quote(resource['id'])}", timeout=timeout)
                if not result.ok and self._inspect(kind, name, timeout) is not None:
                    raise RuntimeError(f"sandbox {kind} removal failed: {result.stderr.strip()[:600]}")
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError("; ".join(errors))

    def ensure_started(self, *, timeout: int = 300) -> None:
        with self._lock:
            if self._started:
                current = self._inspect("container", self.agent, min(timeout, 60))
                if (current and self._owned(current) and current.get("running")
                        and current.get("network_mode") == self._agent_network):
                    return
                self._started = False
            # Never reclaim a foreign container/network that happens to have our name.
            for kind, name in self._planned_resources():
                current = self._inspect(kind, name, min(timeout, 60))
                if current is not None and not self._owned(current):
                    raise RuntimeError(f"Sandbox {kind} name is already in use by another owner: {name}")
            self._cleanup(min(timeout, 60))
            try:
                if self.network_mode == "isolated" and self.llm_allowlist:
                    self._start_isolated(timeout)
                else:
                    self._start_agent(self._agent_network, timeout)
                self._started = True
            except BaseException as exc:
                self._started = False
                try:
                    self._cleanup(min(timeout, 60))
                except Exception as cleanup_error:
                    exc.add_note(f"Partial sandbox cleanup failed: {cleanup_error}")
                raise

    def _start_agent(self, network: str, timeout: int) -> None:
        self._create("container", self.agent,
                     f"docker run -d --name {shlex.quote(self.agent)} {self._labels()} "
                     f"--network {shlex.quote(network)} {shlex.quote(self.image)} sleep infinity",
                     timeout=timeout, operation=f"sandbox start ({self.network_mode})")

    def _start_isolated(self, timeout: int) -> None:
        for name, extra in [(self._net_int, "--internal"), (self._net_egress, "")]:
            self._create("network", name,
                         f"docker network create {extra} {self._labels()} {shlex.quote(name)}",
                         timeout=min(timeout, 60), operation=f"sandbox network create ({name})")
        self._create("container", self.proxy,
                     f"docker run -d --name {shlex.quote(self.proxy)} {self._labels()} "
                     f"--network {shlex.quote(self._net_int)} {_PROXY_IMAGE} sleep infinity",
                     timeout=timeout, operation="sandbox proxy start")
        self._require_success(f"docker network connect {shlex.quote(self._net_egress)} "
                              f"{shlex.quote(self.proxy)}",
                              timeout=min(timeout, 60), operation="sandbox proxy egress connect")
        self._configure_proxy(timeout)
        self._start_agent(self._net_int, timeout)

    def _configure_proxy(self, timeout: int) -> None:
        import base64
        from sortinostreet.isolation.network import tinyproxy_allowlist, tinyproxy_conf

        install = "apt-get update -qq && apt-get install -y -qq tinyproxy >/dev/null 2>&1"
        self._require_success(f"docker exec {shlex.quote(self.proxy)} bash -lc {shlex.quote(install)}",
                              timeout=timeout, operation="tinyproxy install")
        for content, path in [(tinyproxy_conf(self.llm_allowlist), "/etc/tinyproxy/tinyproxy.conf"),
                              (tinyproxy_allowlist(self.llm_allowlist), "/etc/tinyproxy/allow.txt")]:
            b64 = base64.b64encode(content.encode()).decode()
            command = f"echo {shlex.quote(b64)} | base64 -d > {shlex.quote(path)}"
            self._require_success(f"docker exec {shlex.quote(self.proxy)} bash -lc {shlex.quote(command)}",
                                  timeout=min(timeout, 30), operation=f"tinyproxy write {path}")
        command = "tinyproxy -c /etc/tinyproxy/tinyproxy.conf"
        self._require_success(f"docker exec {shlex.quote(self.proxy)} bash -lc {shlex.quote(command)}",
                              timeout=min(timeout, 30), operation="tinyproxy start")

    def proxy_ip(self) -> str | None:
        if self.network_mode != "isolated" or not self.llm_allowlist:
            return None
        result = _run(f"docker inspect -f "
                      f"'{{{{(index .NetworkSettings.Networks \"{self._net_int}\").IPAddress}}}}' "
                      f"{shlex.quote(self.proxy)}", timeout=30)
        return (result.stdout.strip() or None) if result.ok else None

    def stop(self, *, timeout: int = 60) -> None:
        with self._lock:
            self._started = False
            self._cleanup(timeout)

    def exec(self, command: str, *, timeout: int = 600,
             env: dict[str, str] | None = None) -> ExecResult:
        env_flags = ""
        if env:
            env_flags = " ".join(f"-e {shlex.quote(k + '=' + v)}" for k, v in env.items()) + " "
        return _run(f"docker exec {env_flags}{shlex.quote(self.agent)} bash -lc {shlex.quote(command)}",
                    timeout=timeout)

    def write_file(self, content: str, remote_path: str, *, timeout: int = 60) -> ExecResult:
        import base64
        b64 = base64.b64encode(content.encode()).decode()
        return self.exec(f"echo {shlex.quote(b64)} | base64 -d > {shlex.quote(remote_path)}",
                         timeout=timeout)


def _safe(name: str) -> str:
    out = "".join(c if (c.isalnum() or c in "-_") else "-" for c in name.lower())
    return out.strip("-_") or "run"
