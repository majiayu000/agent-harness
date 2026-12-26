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
elif args[:4] == ["api", "-X", "PATCH", "repos/owner/repo/issues/comments/2"]:
    print(json.dumps({"html_url":"updated"}))
elif args[:2] == ["api", "repos/owner/repo/issues/8/comments"]:
    print(json.dumps({"html_url":"created"}))
else:
    sys.exit("unexpected fake command")
"""
        for name in ("gh", "git"):
            cmd = root / name
            cmd.write_text(f"#!{sys.executable}\n{fake}")
            cmd.chmod(0o755)
        log = root / "log"
        body_file = root / "body.md"
        body_file.write_text("custom")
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
        ]:
            log.write_text("")
            env = {**os.environ, "PATH": str(root), "CALL_LOG": str(log),
                   "COMMENTS": json.dumps([comments]), "ISSUE_ERROR": str(int(error))}
            result = subprocess.run([sys.executable, str(script), "owner/repo#8", *flags],
                                    env=env, capture_output=True, text=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            if expected == "error":
                assert result.returncode != 0 and not result.stdout, result
                assert "synthetic issue view failure" in result.stderr, result.stderr
                assert len(calls) == count and not any("-f" in c for c in calls), calls
                continue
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
                writes = [c for c in calls if "-f" in c]
                assert len(writes) == 1, calls
                assert writes[0][-1].startswith("body=" + MARKER), writes
                if "--body-file" in flags:
                    assert writes[0][-1] == "body=" + MARKER + "\n\ncustom\n"
                if expected == "updated":
                    assert writes[0][1:5] == ["api","-X","PATCH","repos/owner/repo/issues/comments/2"]
            print(f"workpad CLI {expected} error={error} commands={len(calls)}")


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
    print("test_workpad_find: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
