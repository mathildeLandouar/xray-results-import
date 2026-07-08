#!/usr/bin/env python3
"""Smoke-test API calls for Jira Cloud + an experimental XRay Cloud probe.

Reads credentials from `.env` (or shell env, which wins). Required:

    JIRA_BASE_URL          e.g. https://flowbird.atlassian.net
    ATLASSIAN_EMAIL        Atlassian account email
    ATLASSIAN_API_TOKEN    Atlassian API token (id.atlassian.com -> API tokens)

Stdlib only.

Usage:
    python3 test_jira_api.py
    python3 test_jira_api.py --issue TOTEX-2587
    python3 test_jira_api.py --skip xray   # skip the XRay probe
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

XRAY_BASE_URL = "https://xray.cloud.getxray.app/api/v2"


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


def http_request(
    method: str, url: str, headers: dict, body: bytes | None = None
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        return 0, f"network error: {e.reason}".encode()


def basic_auth_header(email: str, token: str) -> str:
    raw = f"{email}:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def show_result(status: int, body: bytes, sample_keys: list[str] | None = None) -> dict | list | None:
    text = body.decode("utf-8", "replace")
    if status == 0:
        print(f"  FAIL — {text}")
        return None
    ok = 200 <= status < 300
    print(f"  HTTP {status} {'OK' if ok else 'FAIL'}")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        snippet = text[:300].replace("\n", " ")
        print(f"  body: {snippet}{'...' if len(text) > 300 else ''}")
        return None
    if ok and sample_keys and isinstance(parsed, dict):
        for k in sample_keys:
            if k in parsed:
                v = parsed[k]
                if isinstance(v, (dict, list)):
                    v = json.dumps(v)[:160]
                print(f"  {k}: {v}")
    elif not ok:
        msgs = parsed.get("errorMessages") if isinstance(parsed, dict) else None
        if msgs:
            for m in msgs:
                print(f"  error: {m}")
        else:
            print(f"  body: {json.dumps(parsed)[:300]}")
    return parsed


def test_list_projects(base_url: str, auth: str) -> None:
    section("Jira: list accessible projects (GET /rest/api/3/project/search)")
    status, body = http_request(
        "GET",
        f"{base_url}/rest/api/3/project/search?maxResults=20",
        headers={"Authorization": auth, "Accept": "application/json"},
    )
    parsed = show_result(status, body, sample_keys=["total", "isLast"])
    if isinstance(parsed, dict):
        values = parsed.get("values", [])
        print(f"  returned: {len(values)} project(s)")
        for proj in values[:10]:
            print(f"    - {proj.get('key'):<10} {proj.get('name','')}")


def test_read_issue(base_url: str, auth: str, key: str) -> None:
    section(f"Jira: read issue (GET /rest/api/3/issue/{key})")
    status, body = http_request(
        "GET",
        f"{base_url}/rest/api/3/issue/{key}?fields=summary,status,issuetype,project",
        headers={"Authorization": auth, "Accept": "application/json"},
    )
    parsed = show_result(status, body)
    if isinstance(parsed, dict) and 200 <= status < 300:
        f = parsed.get("fields", {})
        print(f"  key:       {parsed.get('key')}")
        print(f"  summary:   {f.get('summary')}")
        print(f"  status:    {(f.get('status') or {}).get('name')}")
        print(f"  type:      {(f.get('issuetype') or {}).get('name')}")
        print(f"  project:   {(f.get('project') or {}).get('key')}")


def test_xray_probe(email: str, token: str) -> None:
    section("XRay Cloud: probe — does Atlassian token work on /api/v2/authenticate?")
    print("  (expected: no — XRay Cloud uses its own Client ID/Secret)")
    payload = json.dumps({"client_id": email, "client_secret": token}).encode("utf-8")
    status, body = http_request(
        "POST",
        f"{XRAY_BASE_URL}/authenticate",
        headers={"Content-Type": "application/json"},
        body=payload,
    )
    show_result(status, body)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--issue", default="TOTEX-2587", help="Issue key to read (default: TOTEX-2587)")
    p.add_argument(
        "--skip",
        action="append",
        default=[],
        choices=["projects", "issue", "xray"],
        help="Skip a section (repeatable)",
    )
    args = p.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env")

    base_url = os.environ.get("JIRA_BASE_URL", "").rstrip("/")
    email = os.environ.get("ATLASSIAN_EMAIL", "").strip()
    token = os.environ.get("ATLASSIAN_API_TOKEN", "").strip()

    missing = [n for n, v in [("JIRA_BASE_URL", base_url), ("ATLASSIAN_EMAIL", email), ("ATLASSIAN_API_TOKEN", token)] if not v]
    if missing:
        sys.exit(f"error: missing in .env or env: {', '.join(missing)}")

    auth = basic_auth_header(email, token)
    print(f"Base URL: {base_url}")
    print(f"Email:    {email}")
    print(f"Token:    {'*' * 4}{token[-4:] if len(token) >= 4 else '****'} (last 4 chars)")

    if "projects" not in args.skip:
        test_list_projects(base_url, auth)
    if "issue" not in args.skip:
        test_read_issue(base_url, auth, args.issue)
    if "xray" not in args.skip:
        test_xray_probe(email, token)

    return 0


if __name__ == "__main__":
    sys.exit(main())
