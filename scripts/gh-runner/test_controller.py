#!/usr/bin/env python3
"""Unit tests for the gh-runner host controller."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controller  # noqa: E402


def make_config(**overrides):
    values = {
        "org": "mousses-xyz",
        "app_id": 12345,
        "private_key_path": "/etc/gh-runner-controller/github-app.pem",
        "runner_group_id": 2,
        "vm_id": 116,
        "node": "kitty",
        "snapshot": "clean",
        "runner_name_prefix": "gh-runner-1",
        "labels": ["self-hosted", "Linux", "X64", "proxmox", "ephemeral"],
        "poll_interval_seconds": 5.0,
        "agent_timeout_seconds": 30.0,
        "min_cycle_seconds": 15.0,
        "error_backoff_seconds": 30.0,
    }
    values.update(overrides)
    return controller.Config(**values)


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body.encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def __call__(self, request, timeout=30.0):
        body = request.data.decode() if request.data else ""
        self.requests.append((request.method, request.full_url, body, request.headers))
        key = (request.method, request.full_url)
        if key not in self.routes:
            raise AssertionError(f"unexpected request {key}")
        response = self.routes[key]
        if isinstance(response, list):
            response = response.pop(0)
        return FakeResponse(*response)


class FakeProxmox:
    def __init__(self, status="stopped", snapshots=None):
        self._status = status
        self.snapshots = set(snapshots if snapshots is not None else {"clean"})
        self.calls = []
        self.guest_exit = 0
        self.guest_stderr = ""

    def snapshot_names(self):
        self.calls.append(("snapshots",))
        return self.snapshots

    def status(self):
        self.calls.append(("status",))
        return self._status

    def stop(self):
        self.calls.append(("stop",))
        self._status = "stopped"

    def rollback(self):
        self.calls.append(("rollback",))

    def start(self):
        self.calls.append(("start",))
        self._status = "running"

    def wait_agent(self, timeout):
        self.calls.append(("wait_agent", timeout))

    def guest_exec(self, command, *, input_data=None, timeout=60.0):
        self.calls.append(("guest_exec", tuple(command), input_data))
        if self.guest_exit == 0:
            # Simulate the guest running one job then powering off.
            self._status = "stopped"
        return self.guest_exit, self.guest_stderr


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.jit = "encoded-jit-config"
        self.stale = [{"id": 9, "name": "gh-runner-1-old", "status": "offline"}]

    def cleanup_stale_runners(self, prefix):
        self.calls.append(("cleanup", prefix))
        return [r["id"] for r in self.stale]

    def generate_jitconfig(self, *, name, labels, work_folder="_work"):
        self.calls.append(("mint", name, tuple(labels), work_folder))
        return 42, self.jit


class ConfigTests(unittest.TestCase):
    def test_load_requires_required_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"org": "mousses-xyz"}))
            with self.assertRaises(controller.ControllerError):
                controller.Config.load(path)

    def test_load_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = make_config()
            path.write_text(json.dumps(cfg.__dict__))
            loaded = controller.Config.load(path)
            self.assertEqual(loaded.org, "mousses-xyz")
            self.assertEqual(loaded.vm_id, 116)
            self.assertEqual(loaded.labels, ["self-hosted", "Linux", "X64", "proxmox", "ephemeral"])

    def test_parse_expiry(self):
        self.assertEqual(controller.parse_expiry("1970-01-01T00:01:00Z", now=0), 60.0)


class JwtTests(unittest.TestCase):
    def test_sign_app_jwt_has_expected_claims_and_signature(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "app.pem"
            key_path.write_bytes(pem)
            token = controller.sign_app_jwt(12345, key_path, now=1000)
        header_b64, payload_b64, sig_b64 = token.split(".")
        header = json.loads(base64.urlsafe_b64decode(header_b64 + "=="))
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=="))
        self.assertEqual(header, {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(payload["iss"], 12345)
        self.assertEqual(payload["iat"], 940)
        self.assertEqual(payload["exp"], 1540)
        signature = base64.urlsafe_b64decode(sig_b64 + "==")
        key.public_key().verify(
            signature,
            f"{header_b64}.{payload_b64}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )


class GitHubClientTests(unittest.TestCase):
    def test_discovers_installation_and_caches_token(self):
        cfg = make_config()
        opener = FakeOpener(
            {
                ("GET", "https://api.github.com/orgs/mousses-xyz/installation"): [
                    (200, json.dumps({"id": 77})),
                ],
                ("POST", "https://api.github.com/app/installations/77/access_tokens"): [
                    (201, json.dumps({"token": "ghs_install", "expires_at": "1970-01-01T01:00:00Z"})),
                ],
            }
        )
        clock = {"now": 0.0}
        with mock.patch.object(controller, "sign_app_jwt", return_value="app-jwt"):
            client = controller.GitHubAppClient(cfg, opener=opener, now=lambda: clock["now"])
            self.assertEqual(client._installation_token(), "ghs_install")
            self.assertEqual(client._installation_token(), "ghs_install")
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(opener.requests[0][3]["Authorization"], "Bearer app-jwt")
        self.assertEqual(opener.requests[1][3]["Authorization"], "Bearer app-jwt")

    def test_generate_jitconfig_posts_expected_body(self):
        cfg = make_config()
        opener = FakeOpener(
            {
                ("POST", "https://api.github.com/orgs/mousses-xyz/actions/runners/generate-jitconfig"): [
                    (201, json.dumps({"runner": {"id": 55}, "encoded_jit_config": "JIT"})),
                ]
            }
        )
        client = controller.GitHubAppClient(cfg, opener=opener, now=lambda: 0.0)
        client._installation_id = 77
        client._token = "ghs_install"
        client._token_expires_at = 1000.0
        runner_id, jit = client.generate_jitconfig(
            name="gh-runner-1-test",
            labels=cfg.labels,
            work_folder="_work",
        )
        self.assertEqual((runner_id, jit), (55, "JIT"))
        method, url, body, headers = opener.requests[0]
        self.assertEqual(method, "POST")
        self.assertIn("generate-jitconfig", url)
        payload = json.loads(body)
        self.assertEqual(payload["name"], "gh-runner-1-test")
        self.assertEqual(payload["runner_group_id"], 2)
        self.assertEqual(payload["labels"], cfg.labels)
        self.assertEqual(headers["Authorization"], "Bearer ghs_install")

    def test_cleanup_only_deletes_own_prefix(self):
        cfg = make_config()
        opener = FakeOpener(
            {
                ("GET", "https://api.github.com/orgs/mousses-xyz/actions/runners?per_page=100&page=1"): [
                    (
                        200,
                        json.dumps(
                            {
                                "total_count": 2,
                                "runners": [
                                    {"id": 1, "name": "gh-runner-1-old", "status": "offline"},
                                    {"id": 2, "name": "other-runner", "status": "offline"},
                                ],
                            }
                        ),
                    )
                ],
                ("DELETE", "https://api.github.com/orgs/mousses-xyz/actions/runners/1"): [
                    (204, ""),
                ],
            }
        )
        client = controller.GitHubAppClient(cfg, opener=opener, now=lambda: 0.0)
        client._installation_id = 77
        client._token = "ghs_install"
        client._token_expires_at = 1000.0
        self.assertEqual(client.cleanup_stale_runners("gh-runner-1"), [1])
        self.assertNotIn(
            ("DELETE", "https://api.github.com/orgs/mousses-xyz/actions/runners/2"),
            [(r[0], r[1]) for r in opener.requests],
        )


class ProxmoxParsingTests(unittest.TestCase):
    def test_status_parse(self):
        client = controller.ProxmoxClient("kitty", 116, "clean")
        result = mock.Mock(returncode=0, stdout="status: running\n", stderr="")
        with mock.patch.object(client, "_run", return_value=result):
            self.assertEqual(client.status(), "running")

    def test_snapshot_names_exclude_current(self):
        client = controller.ProxmoxClient("kitty", 116, "clean")
        body = json.dumps(
            [
                {"name": "current", "running": 1},
                {"name": "clean", "description": "pristine"},
                {"name": "older"},
            ]
        )
        result = mock.Mock(returncode=0, stdout=body, stderr="")
        with mock.patch.object(client, "_run", return_value=result):
            self.assertEqual(client.snapshot_names(), {"clean", "older"})


class ControllerCycleTests(unittest.TestCase):
    def test_cycle_order_and_jit_injection(self):
        cfg = make_config()
        proxmox = FakeProxmox(status="stopped")
        github = FakeGitHub()
        sleeps = []
        clock_values = iter([0.0, 20.0])
        ctrl = controller.RunnerController(
            cfg,
            proxmox,
            github,
            sleeper=sleeps.append,
            clock=lambda: next(clock_values),
        )
        ctrl.run_cycle()

        names = [c[0] for c in proxmox.calls]
        self.assertEqual(
            names,
            [
                "snapshots",
                "status",
                "rollback",
                "start",
                "wait_agent",
                "guest_exec",
                "status",
            ],
        )
        guest_call = [c for c in proxmox.calls if c[0] == "guest_exec"][0]
        self.assertEqual(guest_call[1], ("/usr/local/sbin/gh-runner-start",))
        self.assertEqual(guest_call[2], "encoded-jit-config")
        self.assertEqual(github.calls[0], ("cleanup", "gh-runner-1"))
        self.assertEqual(github.calls[1][0], "mint")
        self.assertTrue(github.calls[1][1].startswith("gh-runner-1-"))
        self.assertEqual(github.calls[1][2], tuple(cfg.labels))
        self.assertEqual(sleeps, [])

    def test_missing_snapshot_aborts_before_stopping_vm(self):
        cfg = make_config()
        proxmox = FakeProxmox(status="running", snapshots=set())
        github = FakeGitHub()
        ctrl = controller.RunnerController(cfg, proxmox, github, sleeper=lambda _: None)
        with self.assertRaises(controller.ControllerError):
            ctrl.run_cycle()
        self.assertEqual(proxmox.calls, [("snapshots",)])
        self.assertEqual(github.calls, [])

    def test_running_vm_is_stopped_before_rollback(self):
        cfg = make_config()
        proxmox = FakeProxmox(status="running")
        github = FakeGitHub()
        ctrl = controller.RunnerController(
            cfg, proxmox, github, sleeper=lambda _: None, clock=lambda: 0.0
        )
        ctrl.run_cycle()
        self.assertEqual(proxmox.calls[1], ("status",))
        self.assertEqual(proxmox.calls[2], ("stop",))
        self.assertEqual(proxmox.calls[3], ("rollback",))

    def test_guest_launcher_failure_raises(self):
        cfg = make_config()
        proxmox = FakeProxmox()
        proxmox.guest_exit = 2
        proxmox.guest_stderr = "boom"
        github = FakeGitHub()
        ctrl = controller.RunnerController(
            cfg, proxmox, github, sleeper=lambda _: None, clock=lambda: 0.0
        )
        with self.assertRaises(controller.ControllerError):
            ctrl.run_cycle()

    def test_fast_exit_backs_off(self):
        cfg = make_config(min_cycle_seconds=15.0, error_backoff_seconds=30.0)
        proxmox = FakeProxmox()
        github = FakeGitHub()
        sleeps = []
        clock_values = iter([0.0, 2.0])
        ctrl = controller.RunnerController(
            cfg,
            proxmox,
            github,
            sleeper=sleeps.append,
            clock=lambda: next(clock_values),
        )
        ctrl.run_cycle()
        self.assertEqual(sleeps, [30.0])


if __name__ == "__main__":
    unittest.main()
