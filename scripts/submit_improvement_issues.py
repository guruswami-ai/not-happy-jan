#!/usr/bin/env python3
"""Submit the drafted improvement issues to GitHub.

Usage:
    GITHUB_TOKEN=ghp_... python3 scripts/submit_improvement_issues.py [--dry-run]

Parses docs/proposals/improvement-issues.md and creates one issue per section,
applying the suggested labels (creating missing labels is skipped silently).
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

REPO = "guruswami-ai/not-happy-jan"
DOC = os.path.join(os.path.dirname(__file__), "..", "docs", "proposals", "improvement-issues.md")


def parse(path):
    text = open(path).read()
    issues = []
    for section in re.split(r"\n---\n", text):
        m = re.search(r"\*\*Suggested title:\*\*\s*`([^`]+)`\s*\n\*\*Labels:\*\*\s*(.+)", section)
        if not m:
            continue
        title = m.group(1).strip()
        labels = [l.strip() for l in m.group(2).splitlines()[0].split(",")]
        body = section[m.end():].strip()
        issues.append({"title": title, "labels": labels, "body": body})
    return issues


def api(method, path, payload=None, token=None):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        data=json.dumps(payload).encode() if payload is not None else None,
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, json.load(r)


def main():
    dry = "--dry-run" in sys.argv
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token and not dry:
        sys.exit("error: set GITHUB_TOKEN (or GH_TOKEN) with repo scope, or pass --dry-run")

    issues = parse(DOC)
    print(f"parsed {len(issues)} issues from {os.path.relpath(DOC)}")
    for i in issues:
        print(f"  - {i['title']}  labels={i['labels']}")
    if dry:
        print("dry run: nothing submitted")
        return

    for i in issues:
        status, resp = api("POST", f"/repos/{REPO}/issues", i, token)
        print(f"{status} -> {resp.get('html_url', resp)}")


if __name__ == "__main__":
    main()

