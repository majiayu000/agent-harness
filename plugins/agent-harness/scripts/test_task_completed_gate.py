#!/usr/bin/env python3
"""Exercise required-check files through the actual hook with synthetic tools."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

GATE = Path(__file__).with_name("task_completed_gate.sh")


class RequiredChecksLineEndingTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / ".agent-harness"
        self.config.mkdir()
        self.checks = self.config / "required-checks.txt"
        self.script = self.root / "probe"
        self.script.write_text(
            '#!/bin/sh\n'
            'printf "<%s>\\n" "$@"\n'
            '[ "${1:-}" != fail ]\n',
            encoding="utf-8",
        )
        self.script.chmod(0o755)

    def gate(self, content: bytes, *, enforce: bool = True) -> subprocess.CompletedProcess[bytes]:
        self.checks.write_bytes(content)
        return subprocess.run(
            ["/bin/sh", str(GATE)],
            cwd=self.root,
            env={
                "PATH": "/usr/bin:/bin",
                "AGENT_HARNESS_REPO_ROOT": str(self.root),
                "AGENT_HARNESS_ENFORCE": "1" if enforce else "0",
            },
            input=b"{}",
            capture_output=True,
        )

    def test_windows_and_mixed_line_endings_match_lf(self) -> None:
        lines = [b"   # comment", b"", b"probe alpha beta", b"probe",
                 b"  probe gamma", b"probe omega"]
        expected = self.gate(b"\n".join(lines) + b"\n")
        self.assertEqual(expected.returncode, 0, expected.stderr)
        self.assertEqual(expected.stdout, b"<alpha>\n<beta>\n<>\n<gamma>\n<omega>\n")
        for content in [
            b"\r\n".join(lines) + b"\r\n",
            b"\r\n".join(lines),
            b"\r\n".join(lines) + b"\r",
            b"\n".join(lines),
            b"\n".join(lines[:3]) + b"\r\n" + b"\r\n".join(lines[3:]) + b"\n",
        ]:
            with self.subTest(content=content):
                result = self.gate(content)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (expected.returncode, expected.stdout, expected.stderr))

    def test_failed_check_remains_failed_for_crlf(self) -> None:
        lines = b"probe fail\nprobe after\n"
        expected = self.gate(lines)
        self.assertEqual(expected.returncode, 2)
        self.assertEqual(expected.stdout, b"<fail>\n<after>\n")
        result = self.gate(lines.replace(b"\n", b"\r\n"))
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (expected.returncode, expected.stdout, expected.stderr))

    def test_no_enforcement_and_internal_cr_are_unchanged(self) -> None:
        disabled = self.gate(b"probe fail\r\n", enforce=False)
        self.assertEqual((disabled.returncode, disabled.stdout, disabled.stderr), (0, b"", b""))
        internal = self.gate(b"probe a\rb\n")
        self.assertEqual((internal.returncode, internal.stdout), (0, b"<a\rb>\n"))


if __name__ == "__main__":
    unittest.main()
