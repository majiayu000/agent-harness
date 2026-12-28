#!/usr/bin/env python3
"""Exercise PR check lookup failures and gate exit codes with a fake gh."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path

SWEEP = Path(__file__).with_name("pr_feedback_sweep.py")

FAKE_GH = """
import json
import os
import sys

if sys.argv[1:3] == ["pr", "view"]:
    print(os.environ.get("GH_VIEW_PAYLOAD", json.dumps({
        "number": 8,
        "state": "OPEN",
        "isDraft": False,
        "mergeable": os.environ.get("GH_MERGEABLE", "MERGEABLE"),
        "reviewDecision": "APPROVED",
        "comments": [],
        "reviews": [],
        "statusCheckRollup": [],
    })))
elif sys.argv[1] == "api":
    print(os.environ.get("GH_INLINE_PAGES", "[]"))
elif sys.argv[1:3] == ["pr", "checks"]:
    sys.stdout.write(os.environ["GH_CHECKS_PAYLOAD"])
    sys.stderr.write(os.environ.get("GH_CHECKS_ERROR", ""))
    sys.exit(int(os.environ["GH_CHECKS_EXIT"]))
else:
    sys.exit("unexpected gh command")
"""


class CheckLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        fake_gh = Path(self.temp.name) / "gh"
        fake_gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        fake_gh.chmod(0o755)
        self.env = os.environ.copy()
        self.env["PATH"] = f"{self.temp.name}{os.pathsep}{self.env.get('PATH', '')}"

    def sweep(
        self, payload: str, exit_code: int = 0, *flags: str, error: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SWEEP), "8", "--repo", "owner/repo", "--format", "json", *flags],
            env={
                **self.env,
                "GH_CHECKS_PAYLOAD": payload,
                "GH_CHECKS_EXIT": str(exit_code),
                "GH_CHECKS_ERROR": error,
            },
            capture_output=True,
            text=True,
        )

    def test_pending_mergeability_is_not_a_conflict_or_a_clean_gate(self) -> None:
        self.env["GH_MERGEABLE"] = "UNKNOWN"
        for flags, expected in [
            ((), 0),
            (("--fail-on-blocking",), 0),
            (("--fail-on-pending",), 2),
            (("--fail-on-pending", "--fail-on-blocking"), 2),
        ]:
            with self.subTest(flags=flags):
                result = self.sweep("[]", 0, *flags)
                self.assertEqual(result.returncode, expected, result.stderr)
                status = json.loads(result.stdout)["classification"]
                self.assertEqual(status["blocking"], [])
                self.assertEqual(status["pending"], ["PR mergeability is still being calculated"])

        self.env["GH_MERGEABLE"] = "CONFLICTING"
        conflict = self.sweep("[]", 0, "--fail-on-blocking")
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("PR has merge conflicts", json.loads(conflict.stdout)["classification"]["blocking"])

    def test_lookup_failure_never_succeeds(self) -> None:
        for error in ["network down", "no checks reported on the 'topic' branch"]:
            for flags in [(), ("--fail-on-blocking",), ("--fail-on-pending",)]:
                with self.subTest(error=error, flags=flags):
                    result = self.sweep("", 1, *flags, error=error)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(error, result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_missing_or_invalid_check_array_never_succeeds(self) -> None:
        for payload in ["", "null", "{}", '"unavailable"', "not json"]:
            for exit_code in [0, 1, 8]:
                with self.subTest(payload=payload, exit_code=exit_code):
                    result = self.sweep(payload, exit_code, "--fail-on-pending")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("check status unavailable", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_invalid_check_entries_never_produce_a_clean_report(self) -> None:
        for item in [
            None, False, 7, "pending", [], {}, {"bucket": None},
            {"bucket": []}, {"bucket": {}}, {"bucket": "unknown"},
        ]:
            with self.subTest(item=item):
                payload = json.dumps([{"name": "healthy", "bucket": "pass"}, item])
                result = self.sweep(payload, 0, "--fail-on-pending")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("invalid check entry at index 1", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)

    def test_view_root_must_be_an_object(self) -> None:
        for payload in ["", "null", "[]", "false", '"unknown"', "not JSON"]:
            with self.subTest(payload=payload):
                self.env["GH_VIEW_PAYLOAD"] = payload
                result = self.sweep("[]", 0, "--fail-on-pending")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("PR view unavailable", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)

    def test_view_gate_requires_pr_identity_and_status(self) -> None:
        healthy = {
            "number": 8, "state": "OPEN", "isDraft": False,
            "mergeable": "MERGEABLE", "reviewDecision": "APPROVED",
            "comments": [], "reviews": [],
        }
        for field, values in [
            ("number", [None, False, True, 0, -8, 9, "8", 8.0]),
            ("state", [None, "", "INVALID", [], {}]),
            ("isDraft", [None, "", 0, [], {}]),
            ("mergeable", [None, "", "INVALID", [], {}]),
            ("reviewDecision", [False, 0, "INVALID", [], {}]),
        ]:
            cases = [{**healthy, field: value} for value in values]
            cases.append({k: v for k, v in healthy.items() if k != field})
            for malformed in cases:
                with self.subTest(field=field, malformed=malformed):
                    self.env["GH_VIEW_PAYLOAD"] = json.dumps(malformed)
                    result = self.sweep("[]", 0, "--fail-on-pending")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"PR {field} unavailable", result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn("Traceback", result.stderr)

        for decision, pending in [("APPROVED", False), ("", True), (None, True),
                                  ("REVIEW_REQUIRED", True)]:
            with self.subTest(decision=decision):
                valid = {**healthy, "reviewDecision": decision}
                self.env["GH_VIEW_PAYLOAD"] = json.dumps(valid)
                result = self.sweep("[]", 0, "--fail-on-pending")
                self.assertEqual(result.returncode, 2 if pending else 0)
                self.assertEqual(json.loads(result.stdout)["pr"], valid)

    def test_view_feedback_collections_require_object_arrays(self) -> None:
        healthy = {
            "number": 8, "state": "OPEN", "isDraft": False,
            "mergeable": "MERGEABLE", "reviewDecision": "APPROVED",
            "comments": [], "reviews": [],
        }
        for field in ("comments", "reviews"):
            for value in (None, False, 0, "", {}, "unavailable", [None], [7]):
                with self.subTest(field=field, value=value):
                    malformed = {**healthy, field: value}
                    self.env["GH_VIEW_PAYLOAD"] = json.dumps(malformed)
                    result = self.sweep("[]", 0, "--fail-on-pending")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(f"PR {field} unavailable", result.stderr)
            with self.subTest(missing=field):
                self.env["GH_VIEW_PAYLOAD"] = json.dumps(
                    {k: v for k, v in healthy.items() if k != field}
                )
                result = self.sweep("[]", 0, "--fail-on-pending")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"PR {field} unavailable", result.stderr)

        for comments, reviews in [([], []), ([{"body": "hello"}], []),
                                  ([], [{"state": "APPROVED"}])]:
            with self.subTest(comments=comments, reviews=reviews):
                valid = {**healthy, "comments": comments, "reviews": reviews}
                self.env["GH_VIEW_PAYLOAD"] = json.dumps(valid)
                result = self.sweep("[]", 0, "--fail-on-pending")
                self.assertEqual(result.returncode, 0, result.stderr)
                summary = json.loads(result.stdout)
                self.assertEqual(summary["pr"], valid)
                self.assertEqual(summary["top_level_comments"], comments)
                self.assertEqual(summary["reviews"], reviews)

    def test_command_errors_preserve_stderr(self) -> None:
        result = self.sweep("[]", 2, "--fail-on-blocking", error="authentication failed")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("authentication failed", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_valid_check_arrays_keep_gate_behavior(self) -> None:
        for exit_code in [0, 1, 8]:
            for bucket, flag, expected in [
                ("pass", "--fail-on-pending", 0),
                ("skipping", "--fail-on-pending", 0),
                ("fail", "--fail-on-blocking", 2),
                ("cancel", "--fail-on-blocking", 2),
                ("pending", "--fail-on-pending", 2),
                ("pending", "--fail-on-blocking", 0),
            ]:
                with self.subTest(exit_code=exit_code, bucket=bucket, flag=flag):
                    checks = [{"name": "validate", "bucket": bucket}]
                    result = self.sweep(json.dumps(checks), exit_code, flag)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["checks"], checks)

    def inline_sweep(self, payload: str, format_name: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SWEEP), "8", "--repo", "owner/repo",
             "--format", format_name, "--fail-on-pending"],
            env={
                **self.env,
                "GH_INLINE_PAGES": payload,
                "GH_CHECKS_PAYLOAD": "[]",
                "GH_CHECKS_EXIT": "0",
            },
            capture_output=True,
            text=True,
        )

    def test_unusable_inline_collection_never_reports_a_clean_sweep(self) -> None:
        comment = {"path": "a.py", "line": 7, "body": "Review required"}
        for payload in [
            "", "null", "{}", '"unavailable"', "false", "17", "not json",
            json.dumps([comment, None]),
            json.dumps([[comment], [False]]),
            json.dumps([[comment], comment]),
            json.dumps([[comment], [[[comment]]]]),
        ]:
            for format_name in ["json", "markdown"]:
                with self.subTest(payload=payload, format=format_name):
                    result = self.inline_sweep(payload, format_name)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("inline comments unavailable", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_inline_collection_preserves_flat_paged_and_empty_controls(self) -> None:
        comments = [
            {"path": "a.py", "line": 7, "body": "First", "user": None},
            {"path": "b.py", "original_line": 5, "body": "Second", "user": {"login": "sam"}},
        ]
        for payload, expected in [
            ([], []), ([[]], []), ([[], []], []), (comments, comments),
            ([[comments[0]], [], [comments[1]]], comments),
        ]:
            for format_name in ["json", "markdown"]:
                with self.subTest(payload=payload, format=format_name):
                    result = self.inline_sweep(json.dumps(payload), format_name)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    if format_name == "json":
                        summary = json.loads(result.stdout)
                        self.assertEqual(summary["inline_comments"], expected)
                        self.assertEqual(summary["inline_comments_count"], len(expected))
                        self.assertEqual(summary["classification"]["pending"], [])
                        self.assertEqual(summary["classification"]["blocking"], [])
                    else:
                        self.assertIn(f"- Inline comments: {len(expected)}", result.stdout)
                        if expected:
                            self.assertLess(result.stdout.index("a.py:7 unknown: First"),
                                            result.stdout.index("b.py:5 sam: Second"))
                        else:
                            self.assertNotIn("## Inline Comment Excerpts", result.stdout)

    def test_markdown_keeps_inline_comments_without_a_user(self) -> None:
        comments = [
            {"path": "a.py", "line": 7, "user": None, "body": "Keep both cases"},
            {"path": "b.py", "line": 8, "user": {"login": "sam"}, "body": "Looks good"},
        ]
        result = subprocess.run(
            [sys.executable, str(SWEEP), "8", "--repo", "owner/repo"],
            env={
                **self.env,
                "GH_INLINE_PAGES": json.dumps([comments]),
                "GH_CHECKS_PAYLOAD": "[]",
                "GH_CHECKS_EXIT": "0",
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("- Inline comments: 2", result.stdout)
        self.assertIn("- a.py:7 unknown: Keep both cases", result.stdout)
        self.assertIn("- b.py:8 sam: Looks good", result.stdout)

    def test_excerpt_does_not_materialize_every_comment_line(self) -> None:
        from pr_feedback_sweep import comment_excerpt

        # Match Python splitlines semantics, including the less common
        # Unicode and control-character separators, after CR removal.
        for sep in ["\n", "\r\n", "\r", "\v", "\f", "\x1c",
                    "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]:
            for first in ["hello", "A" * 140, "λ" * 141]:
                body = f"  {first}{sep}remaining  "
                normalized = body.strip().replace("\r", "")
                expected = normalized.splitlines()[0]
                if len(expected) > 140:
                    expected = expected[:137] + "..."
                self.assertEqual(comment_excerpt({"body": body}), f"unknown: {expected}")

        body = "first\n" + "synthetic review line\n" * 100_000 + "last"
        tracemalloc.start()
        try:
            self.assertEqual(comment_excerpt({"body": body}), "unknown: first")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        print(f"excerpt peak bytes={peak}")
        self.assertLess(peak, 64 * 1024)

    def test_excerpt_bounds_normalization_of_large_crlf_bodies(self) -> None:
        from pr_feedback_sweep import comment_excerpt

        def expected(body: str) -> str:
            lines = body.strip().replace("\r", "").splitlines()
            first = lines[0] if lines else ""
            return "unknown: " + (first[:137] + "..." if len(first) > 140 else first or "(empty comment)")

        # Normalization order matters: trailing whitespace is trimmed before
        # CR deletion; all Python splitlines separators still terminate a line.
        for body in [
            "", " \r\n", " a \r\n ", " a \r\n b ", "x" + "\r" * 5000 + "y",
            "\t" * 5000 + "λ" * 141 + "\r\n" + "z", "a" + " " * 5000,
            "a" + " " * 5000 + "\r\nZ", "a\r\u2028b", "a\r\u0085b",
        ]:
            with self.subTest(length=len(body)):
                self.assertEqual(comment_excerpt({"body": body}), expected(body))

        body = " " * 100_000 + "first\r\n" + "synthetic review line\r\n" * 100_000 + " " * 100_000
        tracemalloc.start()
        try:
            self.assertEqual(comment_excerpt({"body": body}), "unknown: first")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        print(f"CRLF excerpt peak bytes={peak}")
        self.assertLess(peak, 64 * 1024)

    def test_gh_json_is_utf8_independent_of_locale(self) -> None:
        # gh emits UTF-8 JSON even when Python's locale encoding is not UTF-8.
        # Return the fixture's exact bytes, rather than letting the fake gh's
        # own locale encode them. Exercise each subprocess call independently.
        fixture = Path(self.temp.name)
        gh = fixture / "gh"
        gh.write_text(f"#!{sys.executable}\n" + """
import sys
from pathlib import Path

kind = (
    "view" if sys.argv[1:3] == ["pr", "view"]
    else "inline" if sys.argv[1] == "api"
    else "checks" if sys.argv[1:3] == ["pr", "checks"]
    else None
)
if kind is None:
    sys.exit("unexpected gh command")
sys.stdout.buffer.write(Path(__file__).with_name(kind + ".json").read_bytes())
""")
        base_view = {
            "number": 8, "state": "OPEN", "isDraft": False,
            "mergeable": "MERGEABLE", "reviewDecision": "APPROVED",
            "comments": [{"body": "plain"}],
            "reviews": [{"body": "plain"}],
        }
        base_inline = [[{"body": "plain", "path": "a.py"}]]
        base_checks = [{"name": "validate", "bucket": "pass", "description": "plain"}]
        text = "审查结果 café 日本語 🚀"
        for source in ["view", "inline", "checks", "all"]:
            with self.subTest(source=source):
                view = {
                    **base_view,
                    "title": text if source in {"view", "all"} else "plain",
                    "comments": [{"body": text if source in {"view", "all"} else "plain"}],
                    "reviews": [{"body": text if source in {"view", "all"} else "plain"}],
                }
                inline = [[{
                    **base_inline[0][0],
                    "body": text if source in {"inline", "all"} else "plain",
                }]]
                checks = [{
                    **base_checks[0],
                    "description": text if source in {"checks", "all"} else "plain",
                }]
                for kind, payload in [("view", view), ("inline", inline), ("checks", checks)]:
                    (fixture / f"{kind}.json").write_bytes(
                        json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    )
                result = subprocess.run(
                    [sys.executable, str(SWEEP), "8", "--repo", "owner/repo",
                     "--format", "json", "--fail-on-pending"],
                    env={
                        **self.env, "LC_ALL": "C", "PYTHONUTF8": "0",
                        "PYTHONCOERCECLOCALE": "0",
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                summary = json.loads(result.stdout)
                self.assertEqual(summary["pr"], view)
                self.assertEqual(summary["reviews"], view["reviews"])
                self.assertEqual(summary["top_level_comments"], view["comments"])
                self.assertEqual(summary["inline_comments"], inline[0])
                self.assertEqual(summary["checks"], checks)

    def test_successful_empty_array_is_valid(self) -> None:
        result = self.sweep("[]", 0, "--fail-on-blocking", "--fail-on-pending")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["checks"], [])
        self.assertEqual(summary["classification"]["blocking"], [])
        self.assertEqual(summary["classification"]["pending"], [])


class MarkdownStorageTests(unittest.TestCase):
    @staticmethod
    def summary(reviews=(), comments=(), inline=()):
        return {
            "repo": "owner/repo", "pr": {"number": 8, "title": "fixture"},
            "checks": [], "reviews_count": len(reviews),
            "top_level_comments_count": len(comments), "inline_comments_count": len(inline),
            "classification": {"blocking": [], "pending": [], "informational": []},
            "reviews": reviews, "top_level_comments": comments, "inline_comments": inline,
        }

    def test_large_render_avoids_copying_the_complete_document(self):
        from pr_feedback_sweep import render_markdown
        author = "a" * 300
        count = 20000
        reviews = [{"state": "APPROVED", "author": {"login": author}}] * count
        summary = self.summary(reviews)
        expected = render_markdown(self.summary()).replace("- Reviews: 0", f"- Reviews: {count}")
        expected += "\n## Review Summaries\n" + f"- APPROVED by {author}\n" * count
        tracemalloc.start()
        try:
            actual = render_markdown(summary)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(actual, expected)
        print(f"markdown render peak={peak}")
        self.assertLess(peak, 18_000_000)

    def test_trailing_whitespace_and_comment_output(self):
        from pr_feedback_sweep import render_markdown
        summary = self.summary(
            [{"state": "APPROVED", "author": {"login": "审查"}, "submittedAt": "now   "}],
            [{"body": "first\nsecond", "author": {"login": "a"}}],
            [{"body": "last\u2003", "path": "file.py", "line": 4}])
        self.assertTrue(render_markdown(summary).endswith(
            "## Review Summaries\n- APPROVED by 审查 now\n\n"
            "## Top-Level Comment Excerpts\n- a: first\n\n"
            "## Inline Comment Excerpts\n- file.py:4 unknown: last\n"))


if __name__ == "__main__":
    unittest.main()
