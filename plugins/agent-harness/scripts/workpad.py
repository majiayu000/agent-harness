#!/usr/bin/env python3
"""Create or update an Agent Harness workpad comment on a GitHub issue."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

MARKER = "## Agent Harness Workpad"


def run(args: list[str], *, check: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    # gh colorizes `--json` on a pipe when CLICOLOR_FORCE is set. Child only.
    env = os.environ.copy()
    env["CLICOLOR_FORCE"] = "0"
    # gh uses UTF-8 JSON regardless of the process locale.
    result = subprocess.run(args, text=True, encoding="utf-8", capture_output=True, env=env, input=input_text)
    if check and result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "command failed"
        raise SystemExit(f"{' '.join(args)}\n{message}")
    return result


def gh_json(args: list[str], *, check: bool = True, input_text: str | None = None) -> Any:
    result = run(["gh", *args], check=check, input_text=input_text)
    if result.returncode != 0 or result.stdout.strip() == "":
        return None
    return json.loads(result.stdout)


def current_repo() -> str:
    repo = run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
    return repo.stdout.strip()


def parse_issue(target: str, repo: str | None) -> tuple[str, int]:
    target = target.strip()

    # Match the complete reference: an embedded/foreign URL or a partial issue
    # number must not be interpreted as a target for a GitHub comment write.
    url_match = re.fullmatch(
        r"(?i:(?:https?://)?(?:www\.)?github\.com)/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)"
        r"/(?:issues/([0-9]+)|pull/([0-9]+)"
        r"(?:/(?:files|commits)(?:/[0-9a-fA-F]{4,64})?|/(?:checks|changes|conflicts))?)"
        r"/?(?:[?#][^\s]*)?",
        target,
    )
    if url_match:
        owner, name, issue_number, pr_number = url_match.groups()
        return f"{owner}/{name}", int(issue_number or pr_number)

    shorthand_match = re.fullmatch(r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)#(\d+)", target)
    if shorthand_match:
        parsed_repo, number = shorthand_match.groups()
        return parsed_repo, int(number)

    if re.fullmatch(r"\d+", target):
        return repo or current_repo(), int(target)

    raise SystemExit(
        "Issue target must be a GitHub issue URL, owner/repo#number, or issue number with --repo."
    )


def flatten_pages(payload: Any) -> list[dict[str, Any]]:
    # A successful subprocess is not proof that we have a complete comment
    # collection. Never mistake an unexpected response for an empty issue.
    if not isinstance(payload, list):
        raise SystemExit("issue comments unavailable: expected a JSON list")
    if payload and all(isinstance(page, list) for page in payload):
        comments = [item for page in payload for item in page]
    else:
        comments = payload
    if not all(isinstance(comment, dict) for comment in comments):
        raise SystemExit("issue comments unavailable: expected comment objects")
    return comments


def issue_comments(repo: str, number: int) -> list[dict[str, Any]]:
    try:
        payload = gh_json(
            [
                "api",
                f"repos/{repo}/issues/{number}/comments",
                "--paginate",
                "--slurp",
            ]
        )
    except json.JSONDecodeError:
        raise SystemExit("issue comments unavailable: invalid JSON") from None
    return flatten_pages(payload)


def gh_viewer_login() -> str:
    """Return the authenticated GitHub login used by `gh`."""
    result = run(["gh", "api", "user", "-q", ".login"])
    login = result.stdout.strip()
    if not login:
        raise SystemExit("unable to resolve authenticated gh viewer login")
    return login


def comment_author_login(comment: dict[str, Any]) -> str | None:
    user = comment.get("user")
    if not isinstance(user, dict):
        return None
    login = user.get("login")
    return str(login) if login else None


def find_workpad(
    comments: list[dict[str, Any]],
    *,
    author_login: str,
) -> dict[str, Any] | None:
    """Return the newest workpad comment authored by `author_login`, if any.

    Foreign marker comments are ignored so upsert creates an operator-owned workpad
    instead of reusing attacker-controlled text.
    """
    author = author_login.casefold()
    candidates = (
        comment
        for comment in comments
        if MARKER in str(comment.get("body", ""))
        and (comment_author_login(comment) or "").casefold() == author
    )
    # max retains the first item on equal keys, like the previous stable sort.
    return max(candidates, key=lambda comment: str(comment.get("created_at", "")), default=None)


def git_value(args: list[str], fallback: str = "unknown") -> str:
    result = subprocess.run(["git", *args], text=True, capture_output=True)
    if result.returncode != 0:
        return fallback
    value = result.stdout.strip()
    return value or fallback


def build_default_body(repo: str, number: int, status: str | None) -> str:
    issue = gh_json(
        [
            "issue",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "number,title,state,url,labels,assignees",
        ]
    )

    labels = ", ".join(label["name"] for label in issue.get("labels", [])) or "None"
    assignees = ", ".join(user["login"] for user in issue.get("assignees", [])) or "None"
    branch = git_value(["branch", "--show-current"], "detached")
    head = git_value(["rev-parse", "--short", "HEAD"])
    workdir = os.getcwd()
    generated = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
    status_line = status or "Initialized"

    return f"""\
{MARKER}

### Environment
- Repo: {repo}
- Branch: {branch}
- HEAD: {head}
- Workdir: {workdir}
- Generated: {generated}

### Issue
- Link: {issue["url"]}
- Number: #{issue["number"]}
- State: {issue["state"]}
- Labels: {labels}
- Assignees: {assignees}
- Summary: {issue["title"]}

### Status
- {status_line}

### Acceptance Criteria
- [ ] Confirm scope from the issue.
- [ ] Capture reproduction or current-behavior evidence before editing.
- [ ] Complete the focused implementation.
- [ ] Run validation that proves the changed behavior.

### Plan
- [ ] Inspect issue and repository state.
- [ ] Sync from the expected base branch.
- [ ] Implement the smallest scoped change.
- [ ] Open or update the pull request.
- [ ] Sweep PR feedback and checks.

### Evidence
- Pending.

### Validation
- [ ] Pending.

### PR
- Link: Pending.
- Status: Pending.

### Blockers
- None.
"""


def upsert_comment(repo: str, number: int, body: str | Callable[[], str], *, replace: bool) -> tuple[str, dict[str, Any]]:
    viewer = gh_viewer_login()
    comments = issue_comments(repo, number)
    existing = find_workpad(comments, author_login=viewer)

    if existing and not replace:
        return "reused", existing

    if existing and replace:
        # Defense in depth: never PATCH a workpad that is not owned by the viewer.
        if (comment_author_login(existing) or "").casefold() != viewer.casefold():
            raise SystemExit(
                f"refusing to replace workpad comment {existing.get('id')} "
                f"authored by {comment_author_login(existing)!r}; expected viewer {viewer!r}"
            )
    # Construct the default body only when it will actually be written.
    if callable(body):
        body = body()
    # Keep the workpad text out of process argv (and command error diagnostics).
    # gh sends the complete JSON request body from stdin without an argv limit.
    payload = json.dumps({"body": body})

    if existing and replace:
        return "updated", gh_json(
            [
                "api",
                "-X",
                "PATCH",
                f"repos/{repo}/issues/comments/{existing['id']}",
                "--input",
                "-",
            ],
            input_text=payload,
        )

    return "created", gh_json(
        [
            "api",
            "-X",
            "POST",
            f"repos/{repo}/issues/{number}/comments",
            "--input",
            "-",
        ],
        input_text=payload,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("issue", help="GitHub issue URL, owner/repo#number, or issue number")
    parser.add_argument("--repo", help="Repository in owner/name form")
    parser.add_argument("--body-file", type=Path, help="Markdown file to use as the complete workpad body")
    parser.add_argument("--replace", action="store_true", help="Replace the existing workpad comment")
    parser.add_argument("--status", help="Status line for the generated default body")
    parser.add_argument("--print-url", action="store_true", help="Print only the comment URL")
    args = parser.parse_args()

    repo, number = parse_issue(args.issue, args.repo)

    body: str | Callable[[], str]
    if args.body_file:
        body = args.body_file.read_text(encoding="utf-8")
        if MARKER not in body:
            body = f"{MARKER}\n\n{body.strip()}\n"
    else:
        body = lambda: build_default_body(repo, number, args.status)

    action, comment = upsert_comment(repo, number, body, replace=args.replace or bool(args.body_file))
    url = comment.get("html_url") or comment.get("url")

    if args.print_url:
        print(url or "")
    else:
        print(json.dumps({"repo": repo, "issue": number, "action": action, "comment_url": url}, indent=2))

    return 0


if __name__ == "__main__":
    sys.exit(main())
