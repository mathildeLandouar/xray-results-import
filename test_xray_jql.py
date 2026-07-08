#!/usr/bin/env python3
"""Enumerate tests inside a Test Execution using XRay's JQL extensions.

Read-only: tries several known XRay JQL functions to list the Tests linked
to a given Test Execution issue. Does not write anything.

Stdlib only.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        os.environ.setdefault(k, v)


def http(method: str, url: str, headers: dict, body: bytes | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        return 0, f"net error: {e.reason}".encode()


def basic_auth(email: str, token: str) -> str:
    return "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()


def search_jql(base: str, headers: dict, jql: str, fields: list[str]) -> tuple[int, dict | str]:
    body = json.dumps({"jql": jql, "fields": fields, "maxResults": 100}).encode()
    h = dict(headers)
    h["Content-Type"] = "application/json"
    st, raw = http("POST", f"{base}/rest/api/3/search/jql", h, body)
    try:
        return st, json.loads(raw)
    except json.JSONDecodeError:
        return st, raw.decode("utf-8", "replace")[:300]


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--exec", default="TOTEX-36145")
    args = p.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env")
    base = os.environ["JIRA_BASE_URL"].rstrip("/")
    email = os.environ["ATLASSIAN_EMAIL"]
    token = os.environ["ATLASSIAN_API_TOKEN"]
    headers = {"Authorization": basic_auth(email, token), "Accept": "application/json"}

    exec_key = args.exec
    fields = ["summary", "status", "issuetype"]

    # Candidate XRay JQL functions to enumerate tests in a Test Execution.
    candidates = [
        f'issue in testExecutionTests("{exec_key}")',
        f'issue in testsInTestExecution("{exec_key}")',
        f'issue in tests("{exec_key}")',
        # Fallback: look for issues linked to the execution via issuelinks
        f'issueFunction in linkedIssuesOf("key = {exec_key}")',
    ]

    found_query = None
    found_issues = []
    for jql in candidates:
        print(f"\n--- Trying: {jql}")
        st, data = search_jql(base, headers, jql, fields)
        print(f"HTTP {st}")
        if st == 200 and isinstance(data, dict):
            issues = data.get("issues", [])
            print(f"  issues returned: {len(issues)}")
            if issues:
                found_query = jql
                found_issues = issues
                break
            # 200 with 0 issues might still be the right query if exec is empty;
            # remember it but keep trying for richer results.
            if found_query is None:
                found_query = jql
        elif isinstance(data, dict):
            msgs = data.get("errorMessages") or [data.get("message", "")]
            for m in msgs:
                if m:
                    print(f"  error: {m}")
        else:
            print(f"  body: {data}")

    if not found_issues:
        print("\nNo XRay JQL function returned tests for this execution.")
        print(f"Last successful query (if any): {found_query}")
        return 1

    print(f"\n=== {len(found_issues)} test(s) in {exec_key} (via: {found_query}) ===")
    for it in found_issues:
        f = it.get("fields", {})
        print(
            f"  {it['key']:<14} "
            f"{(f.get('issuetype') or {}).get('name','?'):<12} "
            f"{(f.get('status') or {}).get('name','?'):<18} "
            f"{f.get('summary','')}"
        )

    print("\n(read-only — no modifications made)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
