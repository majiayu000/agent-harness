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

    def gate(self, content: bytes, *, enforce: bool = True,
             root_override: Path | None = None) -> subprocess.CompletedProcess[bytes]:
        self.checks.write_bytes(content)
        return subprocess.run(
            ["/bin/sh", str(GATE)],
            cwd=self.root,
            env={
                "PATH": "/usr/bin:/bin",
                "AGENT_HARNESS_REPO_ROOT": str(root_override or self.root),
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

    def test_outside_executable_links_are_not_run(self) -> None:
        # A harmless local probe in a sibling, including a shared root-name
        # prefix to ensure containment is checked on path components.
        with tempfile.TemporaryDirectory(prefix=self.root.name + "-outside-",
                                         dir=self.root.parent) as outside:
            outside_root = Path(outside)
            outside_probe = outside_root / "probe"
            outside_probe.write_text("#!/bin/sh\nprintf 'outside\\n'\n", encoding="utf-8")
            outside_probe.chmod(0o755)
            (self.root / "leaf").symlink_to(outside_probe)
            (self.root / "leaf-relative").symlink_to(
                os.path.relpath(outside_probe, self.root))
            (self.root / "directory").symlink_to(outside_root, target_is_directory=True)
            (self.root / "chain").symlink_to("leaf")
            for command in (b"leaf", b"leaf-relative", b"directory/probe", b"chain"):
                with self.subTest(command=command):
                    result = self.gate(command + b"\nprobe after\n")
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, b"<after>\n")
                    self.assertIn(b"outside repository root", result.stderr)
                    self.assertIn(b"blocked task completion", result.stderr)

    def test_in_root_executable_links_keep_existing_invocation(self) -> None:
        nested = self.root / "nested"
        nested.mkdir()
        nested_probe = nested / "probe"
        nested_probe.write_text(
            '#!/bin/sh\nprintf "%s:<%s>\\n" "${0##*/}" "$1"\n', encoding="utf-8")
        nested_probe.chmod(0o755)
        (self.root / "alias").symlink_to("nested/probe")
        (self.root / "absolute-alias").symlink_to(nested_probe)
        (self.root / "directory").symlink_to(nested, target_is_directory=True)
        (nested / "chain").symlink_to("../alias")
        result = self.gate(b"alias a\nabsolute-alias b\ndirectory/probe c\nnested/chain d\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"alias:<a>\nabsolute-alias:<b>\nprobe:<c>\nchain:<d>\n")

    def test_symlink_root_override_resolves_to_physical_root(self) -> None:
        with tempfile.TemporaryDirectory() as wrapper:
            root_alias = Path(wrapper) / "checkout"
            root_alias.symlink_to(self.root, target_is_directory=True)
            (self.root / "alias").symlink_to(self.script)
            result = self.gate(b"alias ok\n", root_override=root_alias)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, b"<ok>\n")

    def test_leaf_target_with_trailing_newline_keeps_exact_path(self) -> None:
        target = self.root / "ending\n"
        target.write_bytes(self.script.read_bytes())
        target.chmod(0o755)
        (self.root / "alias").symlink_to(target.name)
        result = self.gate(b"alias ok\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"<ok>\n")

    def test_missing_or_cyclic_links_remain_blocked(self) -> None:
        (self.root / "dangling").symlink_to("missing")
        (self.root / "cycle").symlink_to("cycle")
        result = self.gate(b"dangling\ncycle\nprobe after\n")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, b"<after>\n")

    def test_disabled_gate_does_not_follow_links(self) -> None:
        (self.root / "cycle").symlink_to("cycle")
        result = self.gate(b"cycle\n", enforce=False)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))


if __name__ == "__main__":
    unittest.main()
