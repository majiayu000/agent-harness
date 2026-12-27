#!/usr/bin/env python3
"""Local unit checks for author-scoped workpad selection."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import sys
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from workpad import MARKER, find_workpad  # noqa: E402


def comment(login: str, created_at: str, *, with_marker: bool = True, cid: int = 1) -> dict:
    body = f"{MARKER}\nstatus" if with_marker else "unrelated"
    return {
        "id": cid,
        "body": body,
        "created_at": created_at,
        "user": {"login": login},
    }


def test_cli_workpad_reuse() -> None:
    """Use the real CLI with synthetic gh/git commands; no network or writes."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        fake = r"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
name = Path(sys.argv[0]).name
with open(os.environ["CALL_LOG"], "a") as f:
    print(json.dumps([name, *args]), file=f)
if name == "git":
    print("topic" if args[0] == "branch" else "abc123")
elif args[:2] == ["issue", "view"]:
    if os.environ.get("ISSUE_ERROR") == "1":
        sys.exit("synthetic issue view failure")
    print(json.dumps({"url":"https://github.com/owner/repo/issues/8",
                      "number":8,"title":"Synthetic","state":"OPEN"}))
elif args[:2] == ["api", "user"]:
    print("operator")
elif args == ["api", "repos/owner/repo/issues/8/comments", "--paginate", "--slurp"]:
    print(os.environ["COMMENTS"])
elif (args[:4] == ["api", "-X", "PATCH", "repos/owner/repo/issues/comments/2"]
      or args[:4] == ["api", "-X", "POST", "repos/owner/repo/issues/8/comments"]
      or args[:2] == ["api", "repos/owner/repo/issues/8/comments"]):
    if "--input" in args:
        assert args[-2:] == ["--input", "-"]
        payload = json.load(sys.stdin)
        assert set(payload) == {"body"} and isinstance(payload["body"], str)
        body = payload["body"]
    else:
        # Old argv write path only to make the test reproduce the original defect.
        body = args[args.index("-f") + 1][len("body="):]
    Path(os.environ["BODY_LOG"]).write_text(body, encoding="utf-8")
    if os.environ.get("WRITE_ERROR") == "1":
        sys.exit("synthetic API refusal")
    print(json.dumps({"html_url":"updated" if "PATCH" in args else "created"}))
else:
    sys.exit("unexpected fake command")
"""
        for name in ("gh", "git"):
            cmd = root / name
            cmd.write_text(f"#!{sys.executable}\n{fake}")
            cmd.chmod(0o755)
        log = root / "log"
        body_file = root / "body.md"
        body_file.write_text("SYNTHETIC_EVIDENCE_ONLY \n@- {owner} true λ 😀\n", encoding="utf-8")
        large_body_file = root / "large.md"
        large_body_file.write_text(MARKER + "\n" + "😀" * 65490 + "\n", encoding="utf-8")
        body_log = root / "body-log"
        script = Path(__file__).with_name("workpad.py")
        owned = {**comment("OPERATOR", "2026-01-01", cid=2), "html_url":"reused"}
        foreign = comment("other", "2026-02-01", cid=3)
        for flags, comments, error, expected, count in [
            ([], [owned, foreign], False, "reused", 2),
            (["--status", "ignored"], [owned], False, "reused", 2),
            ([], [owned], True, "reused", 2),
            ([], [foreign], False, "created", 6),
            (["--replace"], [owned], False, "updated", 6),
            (["--replace"], [], False, "created", 6),
            ([], [], True, "error", 3),
            (["--replace"], [owned], True, "error", 3),
            (["--body-file", str(body_file)], [owned], False, "updated", 3),
            (["--body-file", str(body_file)], [foreign], False, "created", 3),
            (["--body-file", str(large_body_file)], [owned], False, "updated", 3),
            (["--body-file", str(large_body_file)], [], False, "created", 3),
            (["--body-file", str(body_file)], [owned], False, "write-error", 3),
            (["--body-file", str(body_file)], [], False, "write-error", 3),
        ]:
            log.write_text("")
            body_log.unlink(missing_ok=True)
            env = {**os.environ, "PATH": str(root), "CALL_LOG": str(log),
                   "COMMENTS": json.dumps([comments]), "ISSUE_ERROR": str(int(error)),
                   "BODY_LOG": str(body_log), "WRITE_ERROR": str(int(expected == "write-error"))}
            result = subprocess.run([sys.executable, str(script), "owner/repo#8", *flags],
                                    env=env, capture_output=True, text=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            if expected == "error":
                assert result.returncode != 0 and not result.stdout, result
                assert "synthetic issue view failure" in result.stderr, result.stderr
                assert len(calls) == count and not body_log.exists(), calls
                continue
            if expected == "write-error":
                assert result.returncode != 0 and not result.stdout, result
                assert "synthetic API refusal" in result.stderr, result.stderr
                assert "SYNTHETIC_EVIDENCE_ONLY" not in result.stderr, result.stderr
            else:
                assert result.returncode == 0, (flags, error, result.stderr)
                output = json.loads(result.stdout)
                assert output == {"repo":"owner/repo","issue":8,"action":expected,
                                  "comment_url":expected}, output
            assert len(calls) == count, (flags, expected, calls)
            if expected == "reused":
                assert calls == [
                    ["gh","api","user","-q",".login"],
                    ["gh","api","repos/owner/repo/issues/8/comments","--paginate","--slurp"],
                ], calls
            else:
                writes = [c for c in calls if "--input" in c]
                assert len(writes) == 1, calls
                write = writes[0]
                update = expected == "updated" or (expected == "write-error" and owned in comments)
                endpoint = "repos/owner/repo/issues/comments/2" if update else "repos/owner/repo/issues/8/comments"
                assert write == ["gh", "api", "-X", "PATCH" if update else "POST", endpoint, "--input", "-"], write
                body = body_log.read_text(encoding="utf-8")
                assert body.startswith(MARKER), body[:100]
                if "--body-file" in flags:
                    original = Path(flags[flags.index("--body-file") + 1]).read_text(encoding="utf-8")
                    expected_body = original if MARKER in original else f"{MARKER}\n\n{original.strip()}\n"
                    assert body == expected_body
                assert not any(arg.startswith("body=") for c in calls for arg in c), calls
            print(f"workpad CLI {expected} error={error} commands={len(calls)}")

        # A pasted URL must identify the exact GitHub issue, not merely contain
        # a matching substring. Exercise the real CLI through the fake gh.
        env = {**os.environ, "PATH": str(root), "CALL_LOG": str(log),
               "COMMENTS": "[]", "BODY_LOG": str(body_log), "WRITE_ERROR": "0"}
        valid_targets = [
            "https://github.com/owner/repo/issues/8",
            "https://github.com/owner/repo/issues/8/",
            "https://github.com/owner/repo/issues/8?notification_referrer_id=1#issuecomment-4",
            "https://github.com/owner/repo/pull/8/files#diff-123",
            "https://github.com/owner/repo/pull/8/commits/abc1234",
            "https://github.com/owner/repo/pull/8/files/abc1234",
            "https://github.com/owner/repo/pull/8/checks?check_run_id=42",
            "https://github.com/owner/repo/pull/8/",
            "https://github.com/owner/repo/pull/8/conflicts",
            "http://github.com/owner/repo/issues/8",
            "GITHUB.COM/owner/repo/issues/8",
            "https://www.github.com/owner/repo/issues/8",
            "owner/repo#8",
            "8",
        ]
        invalid_targets = [
            "https://notgithub.com/owner/repo/issues/8",
            "https://example.invalid/github.com/owner/repo/issues/8",
            "https://github.com/owner/repo/issues/8typo",
            "https://github.com/owner/repo/pull/8.5",
            "prefix github.com/owner/repo/issues/8",
            "https://example.invalid/?next=github.com/owner/repo/issues/8",
            "https://github.com@external.invalid/github.com/owner/repo/issues/8",
            "https://github.com/owner/repo/issues/8 trailing",
            "https://example.invalid/path#8",
            "owner/repo/other#8",
            "https://github.com/owner/repo/issues/8/../9",
            "https://github.com/owner/repo/issues/8/%2e%2e/9",
            "https://github.com/owner/repo/pull/8/files/../../9",
            "https://github.com/owner/repo/issues/8/9",
            "https://github.com/owner/repo/pull/8//files",
        ]
        rejected = []
        for target in invalid_targets:
            log.write_text("")
            body_log.unlink(missing_ok=True)
            result = subprocess.run([sys.executable, str(script), target, "--repo", "owner/repo",
                                     "--body-file", str(body_file)],
                                    env=env, capture_output=True, text=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            rejected.append((target, result.returncode != 0 and not result.stdout
                             and "Issue target must be a GitHub issue URL" in result.stderr
                             and not calls and not body_log.exists()))
        assert all(ok for _, ok in rejected), rejected
        for target in valid_targets:
            log.write_text("")
            body_log.unlink(missing_ok=True)
            result = subprocess.run([sys.executable, str(script), target, "--repo", "owner/repo",
                                     "--body-file", str(body_file)],
                                    env=env, capture_output=True, text=True)
            assert result.returncode == 0, (target, result.stderr)
            assert json.loads(result.stdout) == {"repo": "owner/repo", "issue": 8,
                                                 "action": "created", "comment_url": "created"}
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            assert calls[-1] == ["gh", "api", "-X", "POST", "repos/owner/repo/issues/8/comments",
                                 "--input", "-"], (target, calls)
        print(f"workpad CLI exact target: {len(rejected)} rejected without commands; {len(valid_targets)} accepted")


def test_cli_comment_collection_shape() -> None:
    """Unusable comment reads must stop before a workpad POST or PATCH."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        fake = root / "gh"
        fake.write_text(f"#!{sys.executable}\n" + r"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["CALL_LOG"], "a") as f:
    print(json.dumps(args), file=f)
if args == ["api", "user", "-q", ".login"]:
    print("operator")
elif args == ["api", "repos/owner/repo/issues/8/comments", "--paginate", "--slurp"]:
    sys.stdout.write(os.environ["COMMENTS"])
elif args[:2] == ["api", "-X"]:
    assert args[-2:] == ["--input", "-"]
    body = json.load(sys.stdin)["body"]
    assert body.startswith("## Agent Harness Workpad")
    print(json.dumps({"html_url": "updated" if "PATCH" in args else "created"}))
else:
    sys.exit("unexpected fake command")
""")
        fake.chmod(0o755)
        log = root / "log"
        body_file = root / "body.md"
        body_file.write_text(MARKER + "\nSynthetic status\n", encoding="utf-8")
        script = Path(__file__).with_name("workpad.py")
        owned = {**comment("operator", "2026-01-01", cid=2), "html_url": "reused"}
        foreign = comment("other", "2026-01-02", cid=3)
        deleted = {"id": 4, "body": MARKER, "user": None}
        malformed = [
            ("empty stdout", ""),
            ("whitespace stdout", " \n"),
            ("malformed JSON", "{"),
            ("null", "null"),
            ("object", '{"comments": []}'),
            ("string", '"unexpected"'),
            ("number", "12"),
            ("boolean", "false"),
            ("mixed pages", json.dumps([[owned], foreign])),
            ("mixed objects", json.dumps([owned, [foreign]])),
            ("flat null", "[null]"),
            ("flat scalar", "[42]"),
            ("page null", "[[null]]"),
            ("page nested list", "[[[]]]"),
        ]
        valid = [
            ("empty flat", [], "created"),
            ("empty page", [[]], "created"),
            ("empty pages", [[], []], "created"),
            ("foreign flat", [foreign, deleted], "created"),
            ("foreign pages", [[foreign], [], [deleted]], "created"),
            ("owned flat", [owned, foreign, deleted], "updated"),
            ("owned pages", [[], [foreign], [owned, deleted]], "updated"),
        ]
        calls_before_write = [
            ["api", "user", "-q", ".login"],
            ["api", "repos/owner/repo/issues/8/comments", "--paginate", "--slurp"],
        ]
        failures = []
        for name, payload in malformed:
            log.write_text("")
            env = {**os.environ, "PATH": str(root), "CALL_LOG": str(log), "COMMENTS": payload}
            result = subprocess.run([sys.executable, str(script), "owner/repo#8",
                                     "--body-file", str(body_file)], env=env,
                                    capture_output=True, text=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            if not (result.returncode != 0 and not result.stdout
                    and "issue comments unavailable" in result.stderr
                    and "Traceback" not in result.stderr
                    and calls == calls_before_write):
                failures.append((name, result.returncode, calls, result.stderr.splitlines()[-1:]))

        for name, payload, action in valid:
            log.write_text("")
            env = {**os.environ, "PATH": str(root), "CALL_LOG": str(log),
                   "COMMENTS": json.dumps(payload)}
            result = subprocess.run([sys.executable, str(script), "owner/repo#8",
                                     "--body-file", str(body_file)], env=env,
                                    capture_output=True, text=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            assert result.returncode == 0, (name, result.stderr)
            assert json.loads(result.stdout) == {"repo": "owner/repo", "issue": 8,
                                                 "action": action, "comment_url": action}
            assert calls[:2] == calls_before_write, calls
            assert calls[2:] == [
                ["api", "-X", "PATCH", "repos/owner/repo/issues/comments/2", "--input", "-"]
                if action == "updated" else
                ["api", "-X", "POST", "repos/owner/repo/issues/8/comments", "--input", "-"]
            ], calls

        print(f"workpad CLI comment collection: {len(malformed) - len(failures)}/{len(malformed)} malformed rejected before writes; {len(valid)} valid controls")
        assert not failures, failures


def test_cli_gh_utf8_wire_locale() -> None:
    """GitHub's JSON is UTF-8 regardless of the process locale."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        fake = r"""
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
args = sys.argv[1:]
with (root / "calls").open("a", encoding="ascii") as f:
    print(json.dumps([Path(sys.argv[0]).name, *args]), file=f)
if Path(sys.argv[0]).name == "git":
    print("topic" if args[0] == "branch" else "abc123")
elif args == ["api", "user", "-q", ".login"]:
    print("operator")
elif args == ["api", "repos/owner/repo/issues/8/comments", "--paginate", "--slurp"]:
    sys.stdout.buffer.write((root / "comments.json").read_bytes())
elif args[:2] == ["issue", "view"]:
    sys.stdout.buffer.write((root / "issue.json").read_bytes())
elif args[:2] == ["api", "-X"]:
    assert args[-2:] == ["--input", "-"]
    (root / "written.json").write_bytes(sys.stdin.buffer.read())
    sys.stdout.buffer.write((root / "response.json").read_bytes())
else:
    sys.exit("unexpected synthetic command")
"""
        for name in ("gh", "git"):
            path = root / name
            path.write_text(f"#!{sys.executable}\n{fake}", encoding="utf-8")
            path.chmod(0o755)
        script = Path(__file__).with_name("workpad.py")
        text = "状态 café 日本語 🚀"
        failures = []
        passed = 0
        for source in ("comments", "issue", "response", "all", "ascii"):
            for action in ("reused", "created", "updated"):
                phrase = lambda key: text if source in (key, "all") else "plain"
                owned = {
                    **comment("operator", "2026-01-01", cid=2),
                    "body": f"{MARKER}\n{phrase('comments')}",
                    "html_url": "reused",
                }
                foreign = {
                    **comment("other", "2026-01-02", cid=3),
                    "body": f"{MARKER}\n{phrase('comments')}",
                }
                comments = [[foreign], [owned]] if action != "created" else [[foreign]]
                issue = {
                    "url": "https://github.com/owner/repo/issues/8",
                    "number": 8, "title": phrase("issue"), "state": "OPEN",
                    "labels": [{"name": phrase("issue")}],
                    "assignees": [{"login": "operator"}],
                }
                response = {"html_url": action, "body": phrase("response")}
                for name, payload in (("comments", comments), ("issue", issue), ("response", response)):
                    (root / f"{name}.json").write_bytes(
                        json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    )
                (root / "calls").write_text("", encoding="ascii")
                (root / "written.json").unlink(missing_ok=True)
                env = {
                    **os.environ, "PATH": str(root), "LC_ALL": "C",
                    "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0",
                }
                args = [sys.executable, str(script), "owner/repo#8"]
                if action == "updated":
                    args.append("--replace")
                result = subprocess.run(args, env=env, capture_output=True, text=True, encoding="utf-8")
                calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
                try:
                    assert result.returncode == 0, result.stderr
                    assert json.loads(result.stdout) == {
                        "repo": "owner/repo", "issue": 8, "action": action,
                        "comment_url": action,
                    }
                    if action == "reused":
                        assert len(calls) == 2 and not (root / "written.json").exists(), calls
                    else:
                        assert len(calls) == 6, calls
                        assert calls[-1] == [
                            "gh", "api", "-X", "PATCH" if action == "updated" else "POST",
                            "repos/owner/repo/issues/comments/2" if action == "updated"
                            else "repos/owner/repo/issues/8/comments", "--input", "-",
                        ], calls
                        body = json.loads((root / "written.json").read_bytes())["body"]
                        assert f"- Summary: {phrase('issue')}\n" in body, body
                        assert f"- Labels: {phrase('issue')}\n" in body, body
                    passed += 1
                except AssertionError as err:
                    failures.append((source, action, str(err)))
        print(f"workpad UTF-8 wire: {passed}/15 cases passed")
        assert not failures, failures


def main() -> int:
    foreign_only = [comment("attacker", "2026-09-13T10:00:00Z", cid=1)]
    assert find_workpad(foreign_only, author_login="operator") is None

    mixed = [
        comment("attacker", "2026-09-13T12:00:00Z", cid=2),
        comment("operator", "2026-09-13T11:00:00Z", cid=3),
    ]
    owned = find_workpad(mixed, author_login="operator")
    assert owned is not None and owned["id"] == 3

    owned_many = [
        comment("operator", "2026-09-13T09:00:00Z", cid=4),
        comment("operator", "2026-09-13T10:00:00Z", cid=5),
        comment("attacker", "2026-09-13T11:00:00Z", cid=6),
    ]
    newest = find_workpad(owned_many, author_login="Operator")
    assert newest is not None and newest["id"] == 5

    ties = [
        comment("operator", "2026-09-13T12:00:00Z", cid=7),
        comment("OPERATOR", "2026-09-13T12:00:00Z", cid=8),
        comment("operator", "2026-09-13T13:00:00Z", with_marker=False, cid=9),
        {"id": 10, "body": MARKER, "created_at": "2026-09-13T14:00:00Z", "user": None},
    ]
    assert find_workpad(ties, author_login="operator") is ties[0]
    assert find_workpad(ties[::-1], author_login="operator") is ties[1]
    assert find_workpad([], author_login="operator") is None

    # Build the fixture before tracing: this measures selection's temporary storage,
    # not the already-loaded comments. Sorting a candidate list scales with its size.
    large = [
        comment("operator", f"{i % 1000:04d}", cid=i)
        for i in range(32768)
    ]
    tracemalloc.start()
    try:
        selected = find_workpad(large, author_login="operator")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(f"workpad selection peak bytes: {peak}")
    assert selected is large[999]
    assert peak < 65536, f"selection used {peak} bytes of temporary storage"

    test_cli_workpad_reuse()
    test_cli_comment_collection_shape()
    test_cli_gh_utf8_wire_locale()
    print("test_workpad_find: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
