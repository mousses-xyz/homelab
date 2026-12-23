#!/usr/bin/env python3
"""Lifecycle controller and GitHub App auth service for coding-1.

The VM's disk is a normal persistent working disk:
  start  -> start the VM from its current disk state (no rollback)
  stop   -> graceful shutdown, preserving current disk state
  reset  -> explicit rollback to the clean snapshot (stop, rollback, start)
  status -> power state, snapshot presence, and uptime

A separate `auth-daemon` mode runs on kitty as coding-vm-auth.service. It
mints a fresh GitHub App installation token on boot/reset/reboot and refreshes
it about every 45 minutes, injecting it through the QEMU guest agent into
/run/peter/github-token (tmpfs, 0600, owned by peter). The App private key
never enters the guest or the clean snapshot.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime as dt
import fcntl
import json
import logging
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

GITHUB_API_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
USER_AGENT = "homelab-coding-vm-controller/1"
DEFAULT_GUEST_TOKEN_PATH = "/run/peter/github-token"
DEFAULT_GUEST_INJECT_COMMAND = "/usr/local/sbin/coding-vm-inject-token"

log = logging.getLogger("coding-vm-controller")


class ControllerError(RuntimeError):
    """Raised when a controller action cannot continue."""


class GitHubError(ControllerError):
    def __init__(self, message: str, status: Optional[int] = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class ProxmoxError(ControllerError):
    pass


@dataclasses.dataclass(frozen=True)
class Config:
    org: str
    app_id: int
    private_key_path: str
    vm_id: int
    node: str
    snapshot: str
    guest_token_path: str = DEFAULT_GUEST_TOKEN_PATH
    guest_inject_command: str = DEFAULT_GUEST_INJECT_COMMAND
    installation_id: Optional[int] = None
    api_url: str = GITHUB_API_URL
    refresh_interval_seconds: float = 2700.0
    poll_interval_seconds: float = 15.0
    agent_timeout_seconds: float = 120.0
    shutdown_timeout_seconds: float = 60.0

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        required = ["org", "app_id", "private_key_path", "vm_id", "node", "snapshot"]
        missing = [key for key in required if key not in raw]
        if missing:
            raise ControllerError(f"config is missing keys: {', '.join(missing)}")
        return cls(**raw)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_json(value: dict[str, Any]) -> str:
    return b64url(json.dumps(value, separators=(",", ":")).encode("utf-8"))


def sign_app_jwt(app_id: int, private_key_path: str | Path, now: Optional[float] = None) -> str:
    """Sign a short-lived GitHub App JWT with the App private key."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    current = time.time() if now is None else now
    header = _b64url_json({"alg": "RS256", "typ": "JWT"})
    payload = _b64url_json({"iat": int(current) - 60, "exp": int(current) + 540, "iss": app_id})
    signing_input = f"{header}.{payload}".encode("ascii")
    key = serialization.load_pem_private_key(Path(private_key_path).read_bytes(), password=None)
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{b64url(signature)}"


def parse_expiry(value: str, now: Optional[float] = None) -> float:
    """Parse an ISO-8601 GitHub expiry timestamp into epoch seconds."""
    current = time.time() if now is None else now
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


class GitHubAppClient:
    """Minimal GitHub App API client that mints installation tokens."""

    def __init__(
        self,
        config: Config,
        opener: Callable[..., Any] = urllib.request.urlopen,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._opener = opener
        self._now = now
        self._installation_id: Optional[int] = config.installation_id
        self._token: Optional[str] = None
        self._token_expires_at = 0.0

    def _request(
        self,
        method: str,
        url: str,
        *,
        token: str,
        body: Optional[dict[str, Any]] = None,
        timeout: float = 30.0,
    ) -> tuple[int, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener(request, timeout=timeout) as response:
                return response.status, response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            body_text = error.read().decode("utf-8", errors="replace")
            raise GitHubError(
                f"GitHub API {method} {url} failed: HTTP {error.code}: {body_text[:300]}",
                status=error.code,
                body=body_text,
            ) from error
        except urllib.error.URLError as error:
            raise GitHubError(f"GitHub API {method} {url} failed: {error.reason}") from error

    def _app_jwt(self) -> str:
        return sign_app_jwt(self.config.app_id, self.config.private_key_path, self._now())

    def _discover_installation_id(self) -> int:
        status, text = self._request(
            "GET",
            f"{self.config.api_url}/orgs/{self.config.org}/installation",
            token=self._app_jwt(),
        )
        if status != 200:
            raise GitHubError(f"unexpected installation lookup status {status}", status=status)
        payload = json.loads(text)
        installation_id = payload.get("id")
        if not isinstance(installation_id, int):
            raise GitHubError("installation lookup did not return an id")
        return installation_id

    def installation_token(self, force_refresh: bool = False) -> str:
        now = self._now()
        if self._token and not force_refresh and now < self._token_expires_at - 300:
            return self._token
        if self._installation_id is None:
            self._installation_id = self._discover_installation_id()
        status, text = self._request(
            "POST",
            f"{self.config.api_url}/app/installations/{self._installation_id}/access_tokens",
            token=self._app_jwt(),
            body={},
        )
        if status != 201:
            raise GitHubError(f"installation token request returned {status}", status=status)
        payload = json.loads(text)
        token = payload.get("token")
        expires_at = payload.get("expires_at")
        if not token or not expires_at:
            raise GitHubError("installation token response missing token or expires_at")
        self._token = token
        self._token_expires_at = parse_expiry(expires_at, now)
        return token


class ProxmoxClient:
    """Thin wrapper around qm/pvesh on the Proxmox host."""

    def __init__(
        self,
        node: str,
        vm_id: int,
        snapshot: str,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.node = node
        self.vm_id = vm_id
        self.snapshot = snapshot
        self._sleeper = sleeper
        self._clock = clock

    def _run(
        self, argv: list[str], *, timeout: float = 120.0, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        log.debug("running %s", " ".join(argv[:6]) + (" ..." if len(argv) > 6 else ""))
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as error:
            raise ProxmoxError(f"command timed out: {argv[0]} {argv[1] if len(argv) > 1 else ''}") from error
        if check and result.returncode != 0:
            raise ProxmoxError(
                f"{' '.join(argv[:4])} failed (rc={result.returncode}): "
                f"{(result.stderr or result.stdout).strip()[:300]}"
            )
        return result

    def status(self) -> str:
        result = self._run(["qm", "status", str(self.vm_id)], timeout=30.0)
        match = re.search(r"status:\s*(\S+)", result.stdout)
        if not match:
            raise ProxmoxError(f"unexpected qm status output: {result.stdout[:200]}")
        return match.group(1)

    def status_info(self) -> dict[str, Any]:
        result = self._run(
            [
                "pvesh",
                "get",
                f"/nodes/{self.node}/qemu/{self.vm_id}/status/current",
                "--output-format",
                "json",
            ],
            timeout=30.0,
        )
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise ProxmoxError(f"could not parse VM status: {result.stdout[:200]}") from error

    def snapshot_names(self) -> set[str]:
        result = self._run(
            [
                "pvesh",
                "get",
                f"/nodes/{self.node}/qemu/{self.vm_id}/snapshot",
                "--output-format",
                "json",
            ],
            timeout=30.0,
        )
        try:
            items = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise ProxmoxError(f"could not parse snapshot list: {result.stdout[:200]}") from error
        return {
            item["name"]
            for item in items
            if isinstance(item, dict) and item.get("name") and item.get("name") != "current"
        }

    def stop(self, timeout: float = 60.0) -> None:
        if self.status() == "stopped":
            return
        log.info("stopping VM %s gracefully (timeout %.0fs)", self.vm_id, timeout)
        try:
            self._run(
                ["qm", "shutdown", str(self.vm_id), "--timeout", str(int(timeout))],
                timeout=timeout + 30.0,
            )
        except ProxmoxError as error:
            log.warning("graceful shutdown failed (%s); forcing stop", error)
            self._run(["qm", "stop", str(self.vm_id)], timeout=60.0)
        self._wait_for(lambda: self.status() == "stopped", timeout + 15.0, "VM did not stop")

    def rollback(self) -> None:
        log.info("rolling back VM %s to snapshot %s", self.vm_id, self.snapshot)
        self._run(["qm", "rollback", str(self.vm_id), self.snapshot], timeout=300.0)

    def start(self) -> None:
        log.info("starting VM %s", self.vm_id)
        self._run(["qm", "start", str(self.vm_id)], timeout=120.0)

    def wait_agent(self, timeout: float) -> None:
        deadline = self._clock() + timeout

        def pinged() -> bool:
            result = self._run(["qm", "agent", str(self.vm_id), "ping"], timeout=15.0, check=False)
            return result.returncode == 0

        while not pinged():
            if self._clock() >= deadline:
                raise ProxmoxError(f"qemu-guest-agent did not answer within {timeout:.0f}s")
            self._sleeper(2.0)

    def guest_exec(
        self, command: list[str], *, input_data: Optional[str] = None, timeout: float = 60.0
    ) -> tuple[int, str, str]:
        argv = [
            "pvesh",
            "create",
            f"/nodes/{self.node}/qemu/{self.vm_id}/agent/exec",
            "--output-format",
            "json",
        ]
        for part in command:
            argv.extend(["--command", part])
        if input_data is not None:
            argv.extend(["--input-data", input_data])
        result = self._run(argv, timeout=timeout)
        try:
            pid = json.loads(result.stdout)["pid"]
        except (json.JSONDecodeError, KeyError) as error:
            raise ProxmoxError(f"could not parse guest exec pid: {result.stdout[:200]}") from error
        deadline = self._clock() + timeout
        while True:
            status = self._run(["qm", "guest", "exec-status", str(self.vm_id), str(pid)], timeout=15.0)
            try:
                payload = json.loads(status.stdout)
            except json.JSONDecodeError as error:
                raise ProxmoxError(f"could not parse guest exec status: {status.stdout[:200]}") from error
            if payload.get("exited"):
                return (
                    int(payload.get("exitcode", 1)),
                    str(payload.get("out-data", "")),
                    str(payload.get("err-data", "")),
                )
            if self._clock() >= deadline:
                raise ProxmoxError(f"guest command did not finish within {timeout:.0f}s")
            self._sleeper(1.0)

    def _wait_for(self, predicate: Callable[[], bool], timeout: float, message: str) -> None:
        deadline = self._clock() + timeout
        while not predicate():
            if self._clock() >= deadline:
                raise ProxmoxError(message)
            self._sleeper(1.0)


class AuthService:
    """Mints and injects GitHub App tokens into the running guest."""

    def __init__(
        self,
        config: Config,
        proxmox: ProxmoxClient,
        github: GitHubAppClient,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        lock_path: Optional[str] = "/run/coding-vm-auth.lock",
    ) -> None:
        self.config = config
        self.proxmox = proxmox
        self.github = github
        self._clock = clock
        self._sleeper = sleeper
        self._lock_path = lock_path
        self._boot_id: Optional[str] = None
        self._last_mint_at: Optional[float] = None

    def _guest_state(self) -> tuple[str, bool]:
        command = [
            "/bin/sh",
            "-c",
            (
                "cat /proc/sys/kernel/random/boot_id; "
                f"test -s {self.config.guest_token_path} && echo present || echo missing"
            ),
        ]
        exit_code, stdout, stderr = self.proxmox.guest_exec(command)
        if exit_code != 0:
            raise ControllerError(f"could not inspect guest token state (rc={exit_code}): {stderr[:300]}")
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if len(lines) < 2:
            raise ControllerError(f"unexpected guest state output: {stdout[:200]!r}")
        return lines[0], lines[-1] == "present"

    def _inject(self, token: str) -> None:
        exit_code, stdout, stderr = self.proxmox.guest_exec(
            [self.config.guest_inject_command], input_data=token
        )
        if exit_code != 0:
            raise ControllerError(
                f"guest token injection failed (rc={exit_code}): {(stderr or stdout)[:300]}"
            )

    def _sync_once_locked(self) -> bool:
        if self.proxmox.status() != "running":
            if self._boot_id is not None:
                log.info("VM %s is stopped; clearing in-memory token state", self.config.vm_id)
            self._boot_id = None
            self._last_mint_at = None
            return False

        self.proxmox.wait_agent(self.config.agent_timeout_seconds)
        boot_id, token_present = self._guest_state()
        now = self._clock()
        need_inject = boot_id != self._boot_id or not token_present
        need_refresh = (
            self._last_mint_at is None
            or now - self._last_mint_at >= self.config.refresh_interval_seconds
        )
        if not need_inject and not need_refresh:
            return False

        token = self.github.installation_token(force_refresh=True)
        self._inject(token)
        if boot_id != self._boot_id:
            log.info("injected fresh GitHub App token for VM %s boot %s", self.config.vm_id, boot_id)
        else:
            log.info("refreshed GitHub App token for VM %s", self.config.vm_id)
        self._boot_id = boot_id
        self._last_mint_at = now
        return True

    def sync_once(self) -> bool:
        if self._lock_path:
            Path(self._lock_path).parent.mkdir(parents=True, exist_ok=True)
            with open(self._lock_path, "w", encoding="utf-8") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    return self._sync_once_locked()
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
        return self._sync_once_locked()

    def run_forever(self) -> None:
        while True:
            try:
                self.sync_once()
            except KeyboardInterrupt:
                raise
            except Exception:
                log.exception(
                    "token sync failed; retrying in %.0fs", self.config.poll_interval_seconds
                )
            self._sleeper(self.config.poll_interval_seconds)


class CodingVMController:
    def __init__(
        self,
        config: Config,
        proxmox: ProxmoxClient,
        auth: AuthService,
    ) -> None:
        self.config = config
        self.proxmox = proxmox
        self.auth = auth

    def _require_snapshot(self) -> None:
        if self.config.snapshot not in self.proxmox.snapshot_names():
            raise ControllerError(
                f"snapshot {self.config.snapshot!r} is missing on VM {self.config.vm_id}; "
                "restore or recreate the clean snapshot before resetting"
            )

    def _start_and_sync(self) -> None:
        self.proxmox.start()
        try:
            self.auth.sync_once()
        except Exception as error:
            log.warning(
                "VM %s started, but GitHub App token injection will be retried by "
                "coding-vm-auth: %s",
                self.config.vm_id,
                error,
            )

    def start(self) -> bool:
        if self.proxmox.status() == "running":
            log.info("VM %s is already running; current disk state preserved", self.config.vm_id)
            return False
        self._start_and_sync()
        return True

    def stop(self) -> bool:
        if self.proxmox.status() == "stopped":
            log.info("VM %s is already stopped", self.config.vm_id)
            return False
        self.proxmox.stop(timeout=self.config.shutdown_timeout_seconds)
        return True

    def reset(self, *, start: bool = True) -> None:
        self._require_snapshot()
        if self.proxmox.status() != "stopped":
            self.proxmox.stop(timeout=self.config.shutdown_timeout_seconds)
        self.proxmox.rollback()
        if start:
            self._start_and_sync()
        else:
            log.info("VM %s rolled back to %s and left stopped", self.config.vm_id, self.config.snapshot)

    def status(self) -> dict[str, Any]:
        snapshot_names = self.proxmox.snapshot_names()
        info = self.proxmox.status_info()
        result: dict[str, Any] = {
            "vm_id": self.config.vm_id,
            "node": self.config.node,
            "status": info.get("status", self.proxmox.status()),
            "snapshot": self.config.snapshot,
            "snapshot_present": self.config.snapshot in snapshot_names,
            "uptime_seconds": info.get("uptime"),
        }
        return result


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="path to controller JSON config")
    parser.add_argument("--debug", action="store_true", help="enable debug logging")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("start", help="start the VM from its current disk state")
    subparsers.add_parser("stop", help="gracefully stop the VM, preserving disk state")
    reset_parser = subparsers.add_parser("reset", help="explicitly roll back to the clean snapshot")
    reset_parser.add_argument(
        "--no-start", action="store_true", help="leave the VM stopped after rolling back"
    )
    subparsers.add_parser("status", help="show VM state, snapshot presence, and uptime")
    subparsers.add_parser("auth-daemon", help="run the GitHub App token injection daemon")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        config = Config.load(args.config)
        proxmox = ProxmoxClient(config.node, config.vm_id, config.snapshot)
        github = GitHubAppClient(config)
        auth = AuthService(config, proxmox, github)
        if args.command == "auth-daemon":
            auth.run_forever()
            return 0
        controller = CodingVMController(config, proxmox, auth)
        if args.command == "start":
            controller.start()
        elif args.command == "stop":
            controller.stop()
        elif args.command == "reset":
            controller.reset(start=not args.no_start)
        elif args.command == "status":
            result = controller.status()
            print(f"vm: coding-1 (id={result['vm_id']}, node={result['node']})")
            print(f"state: {result['status']}")
            presence = "present" if result["snapshot_present"] else "missing"
            print(f"snapshot {result['snapshot']}: {presence}")
            if result["status"] == "running" and result["uptime_seconds"] is not None:
                print(f"uptime: {int(result['uptime_seconds'])}s")
    except KeyboardInterrupt:
        log.info("interrupted")
        return 130
    except ControllerError as error:
        log.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
