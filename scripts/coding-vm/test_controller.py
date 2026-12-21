#!/usr/bin/env python3
"""Unit tests for the coding-1 host controller and auth service."""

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
        "private_key_path": "/etc/coding-vm/github-app.pem",
        "vm_id": 117,
        "node": "kitty",
        "snapshot": "clean",
        "refresh_interval_seconds": 2700.0,
        "poll_interval_seconds": 15.0,
        "agent_timeout_seconds": 30.0,
        "shutdown_timeout_seconds": 60.0,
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
        self.state_reads = []
        self.guest_exit = 0
        self.guest_stderr = ""

    def snapshot_names(self):
        self.calls.append(("snapshots",))
        return self.snapshots

    def status(self):
        self.calls.append(("status",))
        return self._status

    def status_info(self):
        self.calls.append(("status_info",))
        info = {"status": self._status}
        if self._status == "running":
            info["uptime"] = 42
        return info

    def stop(self, timeout=60.0):
        self.calls.append(("stop", timeout))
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
        if command and command[0] == "/bin/sh":
            if not self.state_reads:
                raise AssertionError("unexpected guest state read")
            boot_id, present = self.state_reads.pop(0)
            stdout = f"{boot_id}\n{'present' if present else 'missing'}\n"
            return 0, stdout, ""
        if self.guest_exit != 0:
            return self.guest_exit, "", self.guest_stderr
        return 0, "", ""


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.counter = 0

    def installation_token(self, force_refresh=False):
        self.counter += 1
        self.calls.append(("mint", force_refresh, self.counter))
        return f"ghs_token_{self.counter}"


class FakeAuth:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def sync_once(self):
        self.calls.append("sync")
        if self.fail:
            raise controller.ControllerError("inject failed")
        return True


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
            self.assertEqual(loaded.vm_id, 117)
            self.assertEqual(loaded.guest_token_path, "/run/peter/github-token")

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
    def test_discovers_installation_and_mints_token(self):
        cfg = make_config()
        opener = FakeOpener(
            {
                ("GET", "https://api.github.com/orgs/mousses-xyz/installation"): [
                    (200, json.dumps({"id": 77})),
                ],
                ("POST", "https://api.github.com/app/installations/77/access_tokens"): [
                    (201, json.dumps({"token": "ghs_install", "expires_at": "1970-01-01T01:00:00Z"})),
                    (201, json.dumps({"token": "ghs_install_2", "expires_at": "1970-01-01T01:00:00Z"})),
                ],
            }
        )
        clock = {"now": 0.0}
        with mock.patch.object(controller, "sign_app_jwt", return_value="app-jwt"):
            client = controller.GitHubAppClient(cfg, opener=opener, now=lambda: clock["now"])
            self.assertEqual(client.installation_token(), "ghs_install")
            self.assertEqual(client.installation_token(), "ghs_install")
            self.assertEqual(client.installation_token(force_refresh=True), "ghs_install_2")
        self.assertEqual(len(opener.requests), 3)
        self.assertEqual(opener.requests[0][3]["Authorization"], "Bearer app-jwt")
        self.assertEqual(opener.requests[1][3]["Authorization"], "Bearer app-jwt")


class ProxmoxParsingTests(unittest.TestCase):
    def test_status_parse(self):
        client = controller.ProxmoxClient("kitty", 117, "clean")
        result = mock.Mock(returncode=0, stdout="status: running\n", stderr="")
        with mock.patch.object(client, "_run", return_value=result):
            self.assertEqual(client.status(), "running")

    def test_snapshot_names_exclude_current(self):
        client = controller.ProxmoxClient("kitty", 117, "clean")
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

    def test_guest_exec_returns_output(self):
        client = controller.ProxmoxClient("kitty", 117, "clean")
        create = mock.Mock(returncode=0, stdout='{"pid": 5}', stderr="")
        status = mock.Mock(
            returncode=0,
            stdout=json.dumps({"exited": 1, "exitcode": 0, "out-data": "ok\n"}),
            stderr="",
        )
        with mock.patch.object(client, "_run", side_effect=[create, status]) as run:
            self.assertEqual(client.guest_exec(["/bin/echo", "ok"]), (0, "ok\n", ""))
        argv = run.call_args_list[0].args[0]
        self.assertIn("--command", argv)
        self.assertIn("/bin/echo", argv)
        self.assertIn("ok", argv)


class AuthServiceTests(unittest.TestCase):
    def make_service(self, proxmox, github, clock=None):
        return controller.AuthService(
            make_config(),
            proxmox,
            github,
            clock=clock or (lambda: 0.0),
            sleeper=lambda _: None,
            lock_path=None,
        )

    def test_stopped_vm_does_nothing(self):
        proxmox = FakeProxmox(status="stopped")
        github = FakeGitHub()
        service = self.make_service(proxmox, github)
        self.assertFalse(service.sync_once())
        self.assertEqual(github.calls, [])
        self.assertEqual(proxmox.calls, [("status",)])
        self.assertEqual(service._boot_id, None)

    def test_new_boot_mints_and_injects_once(self):
        proxmox = FakeProxmox(status="running")
        proxmox.state_reads = [("boot-a", False)]
        github = FakeGitHub()
        service = self.make_service(proxmox, github, clock=lambda: 100.0)
        self.assertTrue(service.sync_once())
        self.assertEqual(github.calls, [("mint", True, 1)])
        guest_calls = [c for c in proxmox.calls if c[0] == "guest_exec"]
        self.assertEqual(guest_calls[-1], (
            "guest_exec",
            ("/usr/local/sbin/coding-vm-inject-token",),
            "ghs_token_1",
        ))
        self.assertEqual(service._boot_id, "boot-a")

    def test_same_boot_with_token_is_noop(self):
        proxmox = FakeProxmox(status="running")
        github = FakeGitHub()
        service = self.make_service(proxmox, github, clock=lambda: 100.0)
        proxmox.state_reads = [("boot-a", False), ("boot-a", True)]
        self.assertTrue(service.sync_once())
        self.assertFalse(service.sync_once())
        self.assertEqual(len(github.calls), 1)

    def test_missing_token_during_same_boot_reinjects_fresh_token(self):
        proxmox = FakeProxmox(status="running")
        github = FakeGitHub()
        service = self.make_service(proxmox, github, clock=lambda: 100.0)
        proxmox.state_reads = [("boot-a", True), ("boot-a", False)]
        self.assertTrue(service.sync_once())
        self.assertTrue(service.sync_once())
        self.assertEqual([c[2] for c in github.calls], [1, 2])
        injects = [c[2] for c in proxmox.calls if c[0] == "guest_exec" and c[1][0].endswith("inject-token")]
        self.assertEqual(injects, ["ghs_token_1", "ghs_token_2"])

    def test_boot_id_change_forces_fresh_token(self):
        proxmox = FakeProxmox(status="running")
        github = FakeGitHub()
        service = self.make_service(proxmox, github, clock=lambda: 100.0)
        proxmox.state_reads = [("boot-a", True), ("boot-b", True)]
        self.assertTrue(service.sync_once())
        self.assertTrue(service.sync_once())
        self.assertEqual([c[2] for c in github.calls], [1, 2])

    def test_refresh_interval_mints_and_injects(self):
        proxmox = FakeProxmox(status="running")
        github = FakeGitHub()
        now = {"value": 100.0}
        service = self.make_service(proxmox, github, clock=lambda: now["value"])
        proxmox.state_reads = [("boot-a", True), ("boot-a", True), ("boot-a", True)]
        self.assertTrue(service.sync_once())
        now["value"] = 100.0 + 2699.0
        self.assertFalse(service.sync_once())
        now["value"] = 100.0 + 2700.0
        self.assertTrue(service.sync_once())
        self.assertEqual([c[2] for c in github.calls], [1, 2])

    def test_stop_then_start_forces_fresh_token(self):
        proxmox = FakeProxmox(status="running")
        github = FakeGitHub()
        service = self.make_service(proxmox, github, clock=lambda: 100.0)
        proxmox.state_reads = [("boot-a", True), ("boot-b", True)]
        service.sync_once()
        proxmox._status = "stopped"
        self.assertFalse(service.sync_once())
        self.assertIsNone(service._boot_id)
        proxmox._status = "running"
        self.assertTrue(service.sync_once())
        self.assertEqual([c[2] for c in github.calls], [1, 2])

    def test_injection_failure_raises(self):
        proxmox = FakeProxmox(status="running")
        proxmox.state_reads = [("boot-a", False)]
        proxmox.guest_exit = 3
        proxmox.guest_stderr = "boom"
        service = self.make_service(proxmox, FakeGitHub())
        with self.assertRaises(controller.ControllerError):
            service.sync_once()


class ControllerTests(unittest.TestCase):
    def make_controller(self, proxmox, auth=None):
        return controller.CodingVMController(make_config(), proxmox, auth or FakeAuth())

    def test_start_starts_without_rollback_and_syncs(self):
        proxmox = FakeProxmox(status="stopped")
        auth = FakeAuth()
        ctrl = self.make_controller(proxmox, auth)
        self.assertTrue(ctrl.start())
        names = [c[0] for c in proxmox.calls]
        self.assertEqual(names, ["status", "start"])
        self.assertEqual(auth.calls, ["sync"])

    def test_start_when_running_does_nothing(self):
        proxmox = FakeProxmox(status="running")
        auth = FakeAuth()
        ctrl = self.make_controller(proxmox, auth)
        self.assertFalse(ctrl.start())
        self.assertEqual(proxmox.calls, [("status",)])
        self.assertEqual(auth.calls, [])

    def test_start_sync_failure_warns_but_start_succeeds(self):
        proxmox = FakeProxmox(status="stopped")
        auth = FakeAuth(fail=True)
        ctrl = self.make_controller(proxmox, auth)
        self.assertTrue(ctrl.start())
        self.assertEqual([c[0] for c in proxmox.calls], ["status", "start"])

    def test_stop_preserves_disk_state(self):
        proxmox = FakeProxmox(status="running")
        auth = FakeAuth()
        ctrl = self.make_controller(proxmox, auth)
        self.assertTrue(ctrl.stop())
        self.assertEqual(proxmox.calls, [("status",), ("stop", 60.0)])
        self.assertNotIn("rollback", [c[0] for c in proxmox.calls])
        self.assertEqual(auth.calls, [])

    def test_stop_when_stopped_does_nothing(self):
        proxmox = FakeProxmox(status="stopped")
        ctrl = self.make_controller(proxmox)
        self.assertFalse(ctrl.stop())
        self.assertEqual(proxmox.calls, [("status",)])

    def test_reset_stops_rolls_back_starts_and_syncs(self):
        proxmox = FakeProxmox(status="running")
        auth = FakeAuth()
        ctrl = self.make_controller(proxmox, auth)
        ctrl.reset()
        self.assertEqual(
            proxmox.calls,
            [("snapshots",), ("status",), ("stop", 60.0), ("rollback",), ("start",)],
        )
        self.assertEqual(auth.calls, ["sync"])

    def test_reset_no_start_leaves_vm_stopped(self):
        proxmox = FakeProxmox(status="running")
        auth = FakeAuth()
        ctrl = self.make_controller(proxmox, auth)
        ctrl.reset(start=False)
        self.assertEqual(
            proxmox.calls,
            [("snapshots",), ("status",), ("stop", 60.0), ("rollback",)],
        )
        self.assertEqual(proxmox._status, "stopped")
        self.assertEqual(auth.calls, [])

    def test_reset_missing_snapshot_aborts_before_stopping(self):
        proxmox = FakeProxmox(status="running", snapshots=set())
        auth = FakeAuth()
        ctrl = self.make_controller(proxmox, auth)
        with self.assertRaises(controller.ControllerError):
            ctrl.reset()
        self.assertEqual(proxmox.calls, [("snapshots",)])
        self.assertEqual(auth.calls, [])

    def test_status_reports_power_snapshot_and_uptime(self):
        proxmox = FakeProxmox(status="running")
        ctrl = self.make_controller(proxmox)
        result = ctrl.status()
        self.assertEqual(result["status"], "running")
        self.assertTrue(result["snapshot_present"])
        self.assertEqual(result["uptime_seconds"], 42)


if __name__ == "__main__":
    unittest.main()
