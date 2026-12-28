#!/usr/bin/env python3
"""Collect PR reviews, comments, inline comments, and check status with gh."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any


def run(args: list[str], *, allowed: set[int] | None = None) -> subprocess.CompletedProcess[str]:
    allowed = allowed or {0}
    # gh colorizes `--json` on a pipe when CLICOLOR_FORCE is set. Child only.
    env = os.environ.copy()
    env["CLICOLOR_FORCE"] = "0"
    # gh outputs UTF-8 regardless of the Python process locale.
    result = subprocess.run(args, text=True, encoding="utf-8", capture_output=True, env=env)
    if result.returncode not in allowed:
        message = result.stderr.strip() or result.stdout.strip() or "command failed"
        raise SystemExit(f"{' '.join(args)}\n{message}")
    return result


def gh_json(args: list[str], *, allowed: set[int] | None = None) -> Any:
    result = run(["gh", *args], allowed=allowed)
    if result.stdout.strip() == "":
        return None
    return json.loads(result.stdout)


def current_repo() -> str:
    return run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]).stdout.strip()


def parse_pr(target: str, repo: str | None) -> tuple[str, str, int]:
    target = target.strip()

    url_match = re.search(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)", target)
    if url_match:
        owner, name, number = url_match.groups()
        return f"{owner}/{name}", target, int(number)

    shorthand_match = re.fullmatch(r"([^/\s]+/[^#\s]+)#(\d+)", target)
    if shorthand_match:
        parsed_repo, number = shorthand_match.groups()
        return parsed_repo, number, int(number)

    if re.fullmatch(r"\d+", target):
        resolved_repo = repo or current_repo()
        return resolved_repo, target, int(target)

    return repo or current_repo(), target, -1


def flatten_pages(payload: Any) -> list[dict[str, Any]]:
    # An unusable API response cannot establish that a PR has no feedback.
    if not isinstance(payload, list):
        raise SystemExit("inline comments unavailable: expected a JSON list")
    if payload and all(isinstance(page, list) for page in payload):
        payload = [item for page in payload for item in page]
    if not all(isinstance(item, dict) for item in payload):
        raise SystemExit("inline comments unavailable: expected comment objects")
    return payload


def pr_view(repo: str, target: str) -> dict[str, Any]:
    return gh_json(
        [
            "pr",
            "view",
            target,
            "--repo",
            repo,
            "--json",
            "number,title,state,url,isDraft,mergeable,reviewDecision,reviews,comments,statusCheckRollup,headRefName,baseRefName",
        ]
    )


def inline_comments(repo: str, number: int) -> list[dict[str, Any]]:
    try:
        payload = gh_json(
            [
                "api",
                f"repos/{repo}/pulls/{number}/comments",
                "--paginate",
                "--slurp",
            ]
        )
    except json.JSONDecodeError:
        raise SystemExit("inline comments unavailable: invalid JSON") from None
    return flatten_pages(payload)


def check_runs(repo: str, target: str) -> list[dict[str, Any]]:
    args = [
        "gh",
        "pr",
        "checks",
        target,
        "--repo",
        repo,
        "--json",
        "name,state,bucket,link,workflow,description,startedAt,completedAt",
    ]
    result = run(args, allowed={0, 1, 8})
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, list):
        message = result.stderr.strip() or "check status unavailable: expected a JSON list"
        raise SystemExit(f"{' '.join(args)}\n{message}")
    # The CLI contract defines five buckets. Incomplete or unrecognized
    # entries cannot reliably establish a clean check status.
    for index, check in enumerate(payload):
        bucket = check.get("bucket") if isinstance(check, dict) else None
        if not isinstance(bucket, str) or bucket not in {"pass", "fail", "pending", "skipping", "cancel"}:
            raise SystemExit(
                f"{' '.join(args)}\ncheck status unavailable: invalid check entry at index {index}"
            )
    return payload


def classify(summary: dict[str, Any]) -> dict[str, list[str]]:
    blocking: list[str] = []
    pending: list[str] = []
    informational: list[str] = []

    pr = summary["pr"]
    review_decision = pr.get("reviewDecision") or None
    if pr.get("state") != "OPEN":
        blocking.append(f"PR is not open: {pr.get('state')}")
    if pr.get("isDraft"):
        pending.append("PR is still draft")
    if pr.get("mergeable") == "CONFLICTING":
        blocking.append("PR has merge conflicts")
    elif pr.get("state") == "OPEN" and pr.get("mergeable") == "UNKNOWN":
        pending.append("PR mergeability is still being calculated")
    if review_decision == "CHANGES_REQUESTED":
        blocking.append("Review decision is CHANGES_REQUESTED")
    if pr.get("state") == "OPEN" and review_decision in {"REVIEW_REQUIRED", None}:
        pending.append(f"Review decision is {review_decision or 'unset'}")

    for check in summary["checks"]:
        bucket = check.get("bucket")
        name = check.get("name") or "unnamed check"
        if bucket in {"fail", "cancel"}:
            blocking.append(f"Check {name} is {bucket}")
        elif bucket == "pending":
            pending.append(f"Check {name} is pending")

    if summary["inline_comments_count"]:
        informational.append(
            f"{summary['inline_comments_count']} inline review comments need human/model classification"
        )
    if summary["top_level_comments_count"]:
        informational.append(
            f"{summary['top_level_comments_count']} top-level comments need human/model classification"
        )

    return {"blocking": blocking, "pending": pending, "informational": informational}


def build_summary(repo: str, target: str, number_hint: int) -> dict[str, Any]:
    try:
        pr = pr_view(repo, target)
    except json.JSONDecodeError:
        raise SystemExit("PR view unavailable: invalid JSON") from None
    if not isinstance(pr, dict):
        raise SystemExit("PR view unavailable: expected a JSON object")
    # Gate decisions and follow-up requests must describe the selected PR.
    # Missing or unknown status fields cannot establish readiness.
    number = pr.get("number")
    if type(number) is not int or number <= 0 or (number_hint > 0 and number != number_hint):
        raise SystemExit("PR number unavailable: expected the selected positive PR number")
    for field, allowed_values in (
        ("state", ("OPEN", "CLOSED", "MERGED")),
        ("mergeable", ("MERGEABLE", "CONFLICTING", "UNKNOWN")),
        ("reviewDecision", ("APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED", "", None)),
    ):
        value = pr.get(field)
        if field not in pr or (value is not None and not isinstance(value, str)) or value not in allowed_values:
            raise SystemExit(f"PR {field} unavailable: unexpected status")
    if not isinstance(pr.get("isDraft"), bool):
        raise SystemExit("PR isDraft unavailable: expected a boolean")
    # A missing or unusable feedback collection is not an empty collection.
    # Validate before reporting counts or classifying review status.
    for field in ("comments", "reviews"):
        items = pr.get(field)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise SystemExit(f"PR {field} unavailable: expected a JSON list of objects")
    comments = pr["comments"]
    reviews = pr["reviews"]
    inline = inline_comments(repo, number)
    checks = check_runs(repo, str(number))

    summary = {
        "repo": repo,
        "pr": pr,
        "reviews_count": len(reviews),
        "top_level_comments_count": len(comments),
        "inline_comments_count": len(inline),
        "checks": checks,
        "reviews": reviews,
        "top_level_comments": comments,
        "inline_comments": inline,
    }
    summary["classification"] = classify(summary)
    return summary


def comment_excerpt(comment: dict[str, Any]) -> str:
    body = str(comment.get("body") or "")
    # Ordinary short comments keep the original direct normalization.
    # Limit this path by characters so even wide strings remain small.
    if len(body) <= 1024:
        body = body.strip().replace("\r", "")
        boundary = re.search(r"[\n\v\f\x1c-\x1e\x85\u2028\u2029]", body)
        prefix = body[:boundary.start()] if boundary else body
    else:
        # Trim in bounded chunks, preserving str.strip's Unicode whitespace
        # semantics before removing CR. Only retain enough of the first line
        # to decide whether the 140-character excerpt needs an ellipsis.
        start, end = 0, len(body)
        while start < end and body[start].isspace():
            chunk = body[start:min(start + 4096, end)]
            start += len(chunk) - len(chunk.lstrip())
        while start < end and body[end - 1].isspace():
            chunk = body[max(start, end - 4096):end]
            end -= len(chunk) - len(chunk.rstrip())
        prefix = ""
        while start < end and len(prefix) <= 140:
            stop = min(start + 1024, end)
            chunk = body[start:stop].replace("\r", "")
            boundary = re.search(r"[\n\v\f\x1c-\x1e\x85\u2028\u2029]", chunk)
            prefix += chunk[:min(boundary.start() if boundary else len(chunk), 141 - len(prefix))]
            if boundary:
                break
            start = stop
    first_line = prefix[:137] + "..." if len(prefix) > 140 else prefix
    author = (comment.get("author") or {}).get("login") or (comment.get("user") or {}).get("login") or "unknown"
    return f"{author}: {first_line or '(empty comment)'}"


def render_markdown(summary: dict[str, Any]) -> str:
    pr = summary["pr"]
    lines = [
        "# Agent Harness PR Feedback Sweep",
        "",
        f"- Repo: {summary['repo']}",
        f"- PR: #{pr.get('number')} {pr.get('title')}",
        f"- URL: {pr.get('url')}",
        f"- State: {pr.get('state')}",
        f"- Review decision: {pr.get('reviewDecision') or 'unset'}",
        f"- Mergeable: {pr.get('mergeable') or 'unknown'}",
        f"- Checks: {len(summary['checks'])}",
        f"- Reviews: {summary['reviews_count']}",
        f"- Top-level comments: {summary['top_level_comments_count']}",
        f"- Inline comments: {summary['inline_comments_count']}",
        "",
    ]

    for title, key in [
        ("Blocking", "blocking"),
        ("Pending", "pending"),
        ("Needs Classification", "informational"),
    ]:
        lines.append(f"## {title}")
        items = summary["classification"][key]
        lines.extend([f"- {item}" for item in items] or ["- None"])
        lines.append("")

    if summary["reviews"]:
        lines.append("## Review Summaries")
        for review in summary["reviews"]:
            author = (review.get("author") or {}).get("login") or "unknown"
            state = review.get("state") or "UNKNOWN"
            submitted = review.get("submittedAt") or review.get("submitted_at") or ""
            lines.append(f"- {state} by {author} {submitted}".rstrip())
        lines.append("")

    if summary["top_level_comments"]:
        lines.append("## Top-Level Comment Excerpts")
        for comment in summary["top_level_comments"][:20]:
            lines.append(f"- {comment_excerpt(comment)}")
        lines.append("")

    if summary["inline_comments"]:
        lines.append("## Inline Comment Excerpts")
        for comment in summary["inline_comments"][:20]:
            path = comment.get("path") or "unknown path"
            line = comment.get("line") or comment.get("original_line") or "?"
            lines.append(f"- {path}:{line} {comment_excerpt(comment)}")
        lines.append("")

    # Trim the final line before joining instead of copying the entire report.
    while not lines[-1].strip():
        lines.pop()
    lines[-1] = lines[-1].rstrip()
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", help="PR URL, number, branch, or owner/repo#number")
    parser.add_argument("--repo", help="Repository in owner/name form")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown")
    parser.add_argument("--fail-on-blocking", action="store_true")
    parser.add_argument("--fail-on-pending", action="store_true")
    args = parser.parse_args()

    repo, target, number_hint = parse_pr(args.pr, args.repo)
    summary = build_summary(repo, target, number_hint)

    if args.format == "json":
        print(json.dumps(summary, indent=2))
    else:
        print(render_markdown(summary), end="")

    blocking = bool(summary["classification"]["blocking"])
    pending = bool(summary["classification"]["pending"])
    if args.fail_on_blocking and blocking:
        return 2
    if args.fail_on_pending and (blocking or pending):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
