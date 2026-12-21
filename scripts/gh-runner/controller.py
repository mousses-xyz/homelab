#!/usr/bin/env python3
"""Host-side controller for the ephemeral gh-runner-1 VM on Proxmox (kitty).

One cycle:
  1. require the clean snapshot, stop/rollback the VM;
  2. remove stale runners from previous cycles and mint a one-job JIT config
     through the GitHub App installation;
  3. start the VM, wait for qemu-guest-agent, write the JIT config into the
     guest and start gh-runner.service;
  4. wait for the guest to power itself off after its single job, then repeat.

The GitHub App private key never enters the guest. The guest only receives the
single-use JIT config, which is removed when the runner starts.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime as dt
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
USER_AGENT = "homelab-gh-runner-controller/1"

log = logging.getLogger("gh-runner-controller")


class ControllerError(RuntimeError):
    """Raised when a controller cycle cannot continue."""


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
    runner_group_id: int
    vm_id: int
    node: str
    snapshot: str
    runner_name_prefix: str
    labels: list[str]
    work_folder: str = "_work"
    installation_id: Optional[int] = None
    api_url: str = GITHUB_API_URL
    poll_interval_seconds: float = 5.0
    agent_timeout_seconds: float = 120.0
    min_cycle_seconds: float = 15.0
    error_backoff_seconds: float = 30.0

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        required = [
            "org",
            "app_id",
            "private_key_path",
            "runner_group_id",
            "vm_id",
            "node",
            "snapshot",
            "runner_name_prefix",
            "labels",
        ]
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
    """Minimal GitHub App API client for org self-hosted runners."""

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

    def _installation_token(self, force_refresh: bool = False) -> str:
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

    def api(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, str]:
        if not path.startswith("/"):
            path = "/" + path
        url = f"{self.config.api_url}{path}"
        try:
            return self._request(method, url, token=self._installation_token(), body=body)
        except GitHubError as error:
            if error.status == 401:
                return self._request(
                    method, url, token=self._installation_token(force_refresh=True), body=body
                )
            raise

    def list_org_runners(self) -> list[dict[str, Any]]:
        runners: list[dict[str, Any]] = []
        page = 1
        while True:
            status, text = self.api(
                "GET", f"/orgs/{self.config.org}/actions/runners?per_page=100&page={page}"
            )
            if status != 200:
                raise GitHubError(f"list runners returned {status}", status=status)
            payload = json.loads(text)
            batch = payload.get("runners", [])
            runners.extend(batch)
            if not batch or len(runners) >= int(payload.get("total_count", len(runners))):
                return runners
            page += 1

    def delete_runner(self, runner_id: int) -> None:
        status, _ = self.api("DELETE", f"/orgs/{self.config.org}/actions/runners/{runner_id}")
        if status not in (204, 404):
            raise GitHubError(f"delete runner {runner_id} returned {status}", status=status)

    def cleanup_stale_runners(self, prefix: str) -> list[int]:
        """Delete stale runner records whose names start with prefix."""
        removed: list[int] = []
        for runner in self.list_org_runners():
            name = str(runner.get("name", ""))
            if not name.startswith(prefix):
                continue
            runner_id = runner.get("id")
            if not isinstance(runner_id, int):
                continue
            log.info("deleting stale runner %s (id=%s, status=%s)", name, runner_id, runner.get("status"))
            try:
                self.delete_runner(runner_id)
                removed.append(runner_id)
            except GitHubError as error:
                log.warning("could not delete stale runner %s: %s", runner_id, error)
        return removed

    def generate_jitconfig(self, *, name: str, labels: list[str], work_folder: str = "_work") -> tuple[int, str]:
        status, text = self.api(
            "POST",
            f"/orgs/{self.config.org}/actions/runners/generate-jitconfig",
            {
                "name": name,
                "runner_group_id": self.config.runner_group_id,
                "labels": labels,
                "work_folder": work_folder,
            },
        )
        if status != 201:
            raise GitHubError(f"generate-jitconfig returned {status}: {text[:300]}", status=status)
        payload = json.loads(text)
        jit = payload.get("encoded_jit_config")
        runner = payload.get("runner", {})
        if not jit:
            raise GitHubError("generate-jitconfig response missing encoded_jit_config")
        runner_id = runner.get("id")
        if not isinstance(runner_id, int):
            runner_id = -1
        return runner_id, str(jit)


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
        log.info("stopping VM %s", self.vm_id)
        self._run(["qm", "stop", str(self.vm_id)], timeout=60.0)
        self._wait_for(lambda: self.status() == "stopped", timeout, "VM did not stop")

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
    ) -> tuple[int, str]:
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
                return int(payload.get("exitcode", 1)), str(payload.get("err-data", ""))
            if self._clock() >= deadline:
                raise ProxmoxError(f"guest command did not finish within {timeout:.0f}s")
            self._sleeper(1.0)

    def _wait_for(self, predicate: Callable[[], bool], timeout: float, message: str) -> None:
        deadline = self._clock() + timeout
        while not predicate():
            if self._clock() >= deadline:
                raise ProxmoxError(message)
            self._sleeper(1.0)


class RunnerController:
    def __init__(
        self,
        config: Config,
        proxmox: ProxmoxClient,
        github: GitHubAppClient,
        *,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.proxmox = proxmox
        self.github = github
        self._sleeper = sleeper
        self._clock = clock

    def _new_runner_name(self) -> str:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return f"{self.config.runner_name_prefix}-{stamp}"

    def run_cycle(self) -> None:
        if self.config.snapshot not in self.proxmox.snapshot_names():
            raise ControllerError(
                f"snapshot {self.config.snapshot!r} is missing on VM {self.config.vm_id}; "
                "restore the provisioned clean snapshot before starting the controller"
            )

        if self.proxmox.status() != "stopped":
            self.proxmox.stop()
        self.proxmox.rollback()

        self.github.cleanup_stale_runners(self.config.runner_name_prefix)
        name = self._new_runner_name()
        runner_id, jit = self.github.generate_jitconfig(
            name=name,
            labels=self.config.labels,
            work_folder=self.config.work_folder,
        )
        log.info("minted JIT config for runner %s (id=%s)", name, runner_id)

        self.proxmox.start()
        self.proxmox.wait_agent(self.config.agent_timeout_seconds)
        started_at = self._clock()
        exit_code, stderr = self.proxmox.guest_exec(
            ["/usr/local/sbin/gh-runner-start"], input_data=jit
        )
        if exit_code != 0:
            raise ControllerError(f"guest runner launcher failed (rc={exit_code}): {stderr[:300]}")

        log.info("runner %s is live; waiting for one job and guest poweroff", name)
        self._wait_for_stopped()
        elapsed = self._clock() - started_at
        log.info("VM powered off after %.1fs; cleaning up for the next job", elapsed)
        if elapsed < self.config.min_cycle_seconds:
            log.warning(
                "runner exited after only %.1fs; backing off %.0fs before retrying",
                elapsed,
                self.config.error_backoff_seconds,
            )
            self._sleeper(self.config.error_backoff_seconds)

    def _wait_for_stopped(self) -> None:
        while self.proxmox.status() != "stopped":
            self._sleeper(self.config.poll_interval_seconds)

    def run_forever(self) -> None:
        while True:
            try:
                self.run_cycle()
            except KeyboardInterrupt:
                raise
            except Exception:
                log.exception("controller cycle failed; retrying in %.0fs", self.config.error_backoff_seconds)
                try:
                    self.proxmox.stop()
                except Exception:
                    log.exception("failed to stop VM after error")
                self._sleeper(self.config.error_backoff_seconds)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="path to controller JSON config")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--debug", action="store_true", help="enable debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        config = Config.load(args.config)
        github = GitHubAppClient(config)
        proxmox = ProxmoxClient(config.node, config.vm_id, config.snapshot)
        controller = RunnerController(config, proxmox, github)
        if args.once:
            controller.run_cycle()
        else:
            controller.run_forever()
    except KeyboardInterrupt:
        log.info("interrupted")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
