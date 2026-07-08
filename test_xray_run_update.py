#!/usr/bin/env python3
"""Investigate and attempt to update XRay test runs in a Test Execution.

Goal: find every test run in TOTEX-36145 whose status is 'TODO' and try to
flip it to PASSED/FAILED with a comment, using only the Atlassian API token
in `.env`. Probes multiple endpoints to determine what is actually possible
without XRay-issued credentials.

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

XRAY_BASE = "https://xray.cloud.getxray.app/api/v2"


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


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


def section(title: str) -> None:
    print(f"\n{'=' * 4} {title} {'=' * 4}")


def show_short(status: int, body: bytes, limit: int = 400) -> str:
    text = body.decode("utf-8", "replace")
    return text[:limit] + ("..." if len(text) > limit else "")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--exec", default="TOTEX-36145", help="Test Execution issue key")
    args = p.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env")
    base = os.environ.get("JIRA_BASE_URL", "").rstrip("/")
    email = os.environ.get("ATLASSIAN_EMAIL", "").strip()
    token = os.environ.get("ATLASSIAN_API_TOKEN", "").strip()
    if not (base and email and token):
        sys.exit("missing JIRA_BASE_URL / ATLASSIAN_EMAIL / ATLASSIAN_API_TOKEN")

    auth = basic_auth(email, token)
    jira_h = {"Authorization": auth, "Accept": "application/json"}

    exec_key = args.exec
    print(f"Target Test Execution: {exec_key}")

    # 1) Fetch the issue with field names expanded.
    section(f"1. GET /rest/api/3/issue/{exec_key} (with names)")
    st, body = http("GET", f"{base}/rest/api/3/issue/{exec_key}?expand=names,schema", jira_h)
    print(f"HTTP {st}")
    if st != 200:
        print(show_short(st, body))
        return 1
    issue = json.loads(body)
    fields = issue.get("fields", {})
    names = issue.get("names", {})
    print(f"  summary: {fields.get('summary')}")
    print(f"  type:    {(fields.get('issuetype') or {}).get('name')}")
    print(f"  status:  {(fields.get('status') or {}).get('name')}")
    print(f"  project: {(fields.get('project') or {}).get('key')}")

    # 2) Find XRay-y custom fields.
    section("2. XRay-y custom fields on the issue")
    interesting = []
    for fid, val in fields.items():
        if not fid.startswith("customfield_"):
            continue
        name = names.get(fid) or ""
        nl = name.lower()
        if not any(k in nl for k in ("test", "xray", "execution", "plan", "run", "environment")):
            continue
        interesting.append((fid, name, val))
    if not interesting:
        print("  (no XRay-y custom field names found)")
    for fid, name, val in interesting:
        print(f"  {fid}  [{name}]")
        if val is None:
            print(f"    (empty)")
        elif isinstance(val, (str, int, float, bool)):
            print(f"    {val}")
        elif isinstance(val, list):
            print(f"    list[{len(val)}]: {json.dumps(val)[:200]}")
        elif isinstance(val, dict):
            print(f"    dict: {json.dumps(val)[:200]}")

    # 3) Look at issue properties (sometimes used by add-ons).
    section(f"3. GET /rest/api/3/issue/{exec_key}/properties")
    st, body = http("GET", f"{base}/rest/api/3/issue/{exec_key}/properties", jira_h)
    print(f"HTTP {st}: {show_short(st, body, 300)}")

    # 4) Try a legacy XRay Server path through Jira host (likely 404 on Cloud).
    section(f"4. GET /rest/raven/2.0/api/testruns?testExecKey={exec_key}  (XRay Server style)")
    st, body = http("GET", f"{base}/rest/raven/2.0/api/testruns?testExecKey={exec_key}", jira_h)
    print(f"HTTP {st}: {show_short(st, body, 200)}")

    # 5) Try XRay Cloud REST with the Atlassian token as bearer (expected to fail auth).
    section(f"5. GET {XRAY_BASE}/testexecutions/{exec_key}/tests  (XRay Cloud REST, Atlassian bearer)")
    st, body = http(
        "GET",
        f"{XRAY_BASE}/testexecutions/{exec_key}/tests",
        {"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    print(f"HTTP {st}: {show_short(st, body, 200)}")

    # 6) Try XRay Cloud GraphQL with the Atlassian token (expected to fail auth).
    section(f"6. POST {XRAY_BASE}/graphql  (XRay Cloud GraphQL, Atlassian bearer)")
    gql = json.dumps(
        {
            "query": 'query($k:String!){ getTestExecution(issueId:$k){ tests(limit:100){ results{ issueId } } } }',
            "variables": {"k": exec_key},
        }
    ).encode()
    st, body = http(
        "POST",
        f"{XRAY_BASE}/graphql",
        {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=gql,
    )
    print(f"HTTP {st}: {show_short(st, body, 300)}")

    # 7) Search for issues linked to the execution (sometimes test runs aren't separate issues,
    #    but it's worth checking).
    section(f"7. JQL: issues linked to {exec_key}")
    jql = f'issue in linkedIssues("{exec_key}")'
    st, body = http(
        "GET",
        f"{base}/rest/api/3/search?jql={urllib.request.quote(jql)}&fields=summary,status,issuetype&maxResults=50",
        jira_h,
    )
    if st == 200:
        data = json.loads(body)
        total = data.get("total", 0)
        print(f"  total: {total}")
        for it in data.get("issues", [])[:10]:
            f = it.get("fields", {})
            print(
                f"    {it['key']:<14} {(f.get('issuetype') or {}).get('name','?'):<15} "
                f"{(f.get('status') or {}).get('name','?'):<15} {f.get('summary','')}"
            )
    else:
        print(f"HTTP {st}: {show_short(st, body, 200)}")

    print("\n--- summary ---")
    print("If section 5 or 6 returned 200, we have a path to update test runs without XRay-issued creds.")
    print("Otherwise: updating test run statuses requires XRay Client ID/Secret (generated in XRay > API Keys).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
