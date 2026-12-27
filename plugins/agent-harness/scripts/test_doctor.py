#!/usr/bin/env python3
"""Exercise doctor readiness using a restricted PATH and synthetic GitHub data."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DOCTOR = Path(__file__).with_name("doctor.sh")


class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.repo = root / "repo"
        self.repo.mkdir()
        for name in ("git", "dirname", "basename", "grep", "wc", "tr"):
            executable = shutil.which(name)
            self.assertIsNotNone(executable, name)
            (self.bin / name).symlink_to(executable)
        fake_gh = self.bin / "gh"
        fake_gh.write_text(
            "#!/bin/sh\n"
            "case \"$1 $2\" in\n"
            "'auth status') exit \"${GH_AUTH_EXIT:-0}\";;\n"
            "'repo view') [ \"${GH_REPO_EXIT:-0}\" -eq 0 ] || exit 1; printf '%s\\n' '{\"nameWithOwner\":\"owner/repo\"}';;\n"
            "*) exit 1;;\n"
            "esac\n",
            encoding="utf-8",
        )
        fake_gh.chmod(0o755)

    def doctor(
        self, *, python: bool, enforce: bool = False, root_exists: bool = True,
        auth_ok: bool = True, repo_ok: bool = True,
    ) -> str:
        interpreter = self.bin / "python3"
        if python:
            if not interpreter.is_symlink():
                interpreter.symlink_to(sys.executable)
        elif interpreter.is_symlink():
            interpreter.unlink()
        result = subprocess.run(
            ["/bin/sh", str(DOCTOR)],
            cwd=self.repo,
            env={
                "PATH": str(self.bin),
                "AGENT_HARNESS_REPO_ROOT": str(self.repo if root_exists else self.repo / "missing"),
                "GH_AUTH_EXIT": "0" if auth_ok else "1",
                "GH_REPO_EXIT": "0" if repo_ok else "1",
                "AGENT_HARNESS_ENFORCE": "1" if enforce else "0",
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_missing_python_is_not_ready(self) -> None:
        report = self.doctor(python=False)
        self.assertIn("- python3: missing", report)
        self.assertTrue(report.endswith("## Result\nNeeds setup\n"), report)

    def test_current_python_version_is_reported(self) -> None:
        report = self.doctor(python=True)
        if sys.version_info >= (3, 11):
            self.assertIn("- python3: ok (3.11+)", report)
            self.assertTrue(report.endswith("## Result\nReady\n"), report)
        else:
            self.assertIn("- python3: requires 3.11+", report)
            self.assertTrue(report.endswith("## Result\nNeeds setup\n"), report)
        self.assertIn("- repo: owner/repo", report)

    def test_missing_root_stays_blocked_even_with_other_setup_failures(self) -> None:
        for python in (False, True):
            for auth_ok in (False, True):
                for repo_ok in (False, True):
                    with self.subTest(python=python, auth_ok=auth_ok, repo_ok=repo_ok):
                        report = self.doctor(
                            python=python, root_exists=False, auth_ok=auth_ok, repo_ok=repo_ok,
                        )
                        self.assertIn("- git repository: missing", report)
                        self.assertTrue(report.endswith("## Result\nBlocked\n"), report)

    def test_resolved_root_setup_failures_are_not_blocked(self) -> None:
        for auth_ok, repo_ok in ((False, True), (True, False), (False, False)):
            with self.subTest(auth_ok=auth_ok, repo_ok=repo_ok):
                report = self.doctor(python=True, auth_ok=auth_ok, repo_ok=repo_ok)
                self.assertTrue(report.endswith("## Result\nNeeds setup\n"), report)

    def test_missing_required_checks_still_blocks(self) -> None:
        report = self.doctor(python=False, enforce=True)
        self.assertTrue(report.endswith("## Result\nBlocked\n"), report)


if __name__ == "__main__":
    unittest.main()
