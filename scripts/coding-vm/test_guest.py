#!/usr/bin/env python3
"""Unit tests for the coding-1 guest token/credential helper scripts."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

GUEST = Path(__file__).resolve().parent / "guest"


class GuestHelperTests(unittest.TestCase):
    def test_coding_vm_token_strips_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "github-token"
            token_file.write_text("ghs_abc123\n")
            env = os.environ.copy()
            env.update(
                CODING_VM_GITHUB_TOKEN_FILE=str(token_file),
                CODING_VM_GITHUB_TOKEN_WAIT="0",
            )
            result = subprocess.run(
                [str(GUEST / "coding-vm-token")],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "ghs_abc123\n")

    def test_coding_vm_token_times_out_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env.update(
                CODING_VM_GITHUB_TOKEN_FILE=str(Path(tmp) / "missing"),
                CODING_VM_GITHUB_TOKEN_WAIT="0",
            )
            result = subprocess.run(
                [str(GUEST / "coding-vm-token")],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not available", result.stderr)

    def test_git_credential_helper_only_answers_https_github(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "github-token"
            token_file.write_text("ghs_git_token\n")
            env = os.environ.copy()
            env.update(
                CODING_VM_GITHUB_TOKEN_FILE=str(token_file),
                CODING_VM_GITHUB_TOKEN_WAIT="0",
                CODING_VM_TOKEN_HELPER=str(GUEST / "coding-vm-token"),
            )
            result = subprocess.run(
                [str(GUEST / "git-credential-github-app"), "get"],
                input="protocol=https\nhost=github.com\n\n",
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "username=x-access-token\npassword=ghs_git_token\n")

            other = subprocess.run(
                [str(GUEST / "git-credential-github-app"), "get"],
                input="protocol=https\nhost=example.com\n\n",
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(other.returncode, 0)
            self.assertEqual(other.stdout, "")

            erase = subprocess.run(
                [str(GUEST / "git-credential-github-app"), "erase"],
                input="protocol=https\nhost=github.com\n\n",
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(erase.returncode, 0)
            self.assertEqual(erase.stdout, "")

    def test_gh_wrapper_injects_token_except_for_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "github-token"
            token_file.write_text("ghs_gh_token\n")
            env = os.environ.copy()
            env.update(
                CODING_VM_GITHUB_TOKEN_FILE=str(token_file),
                CODING_VM_GITHUB_TOKEN_WAIT="0",
                CODING_VM_TOKEN_HELPER=str(GUEST / "coding-vm-token"),
                CODING_VM_REAL_GH="/bin/echo",
            )
            env.pop("GH_TOKEN", None)
            env.pop("GITHUB_TOKEN", None)
            # /bin/echo does not print env; use sh to inspect exported GH_TOKEN instead.
            env["CODING_VM_REAL_GH"] = "/bin/sh"
            inspect = subprocess.run(
                [str(GUEST / "gh"), "-c", "printf '%s' \"$GH_TOKEN\""],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(inspect.returncode, 0)
            self.assertEqual(inspect.stdout, "ghs_gh_token")

            version_env = env.copy()
            version_env["CODING_VM_REAL_GH"] = "/bin/echo"
            version = subprocess.run(
                [str(GUEST / "gh"), "--version"],
                env=version_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(version.returncode, 0)
            self.assertEqual(version.stdout.strip(), "--version")


if __name__ == "__main__":
    unittest.main()
