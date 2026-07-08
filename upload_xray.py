#!/usr/bin/env python3
"""Upload an XRay JSON file to XRay Cloud via the import API.

Reads credentials from a `.env` file next to this script (or from the
environment, which takes precedence). Expected variables:

    XRAY_CLIENT_ID
    XRAY_CLIENT_SECRET

Stdlib only — no external dependencies.

Usage:
    python3 upload_xray.py xray.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

XRAY_BASE_URL = "https://xray.cloud.getxray.app/api/v2"


def load_dotenv(path: Path) -> None:
    """Minimal .env reader: KEY=VALUE lines, '#' comments, optional quotes."""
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
        # Shell env wins over .env.
        os.environ.setdefault(key, value)


def http_post_json(url: str, payload: dict, headers: dict | None = None) -> tuple[int, bytes]:
    body = json.dumps(payload).encode("utf-8")
    base_headers = {"Content-Type": "application/json"}
    if headers:
        base_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=base_headers, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        sys.exit(f"error: network failure contacting {url}: {e.reason}")


def authenticate(client_id: str, client_secret: str) -> str:
    status, body = http_post_json(
        f"{XRAY_BASE_URL}/authenticate",
        {"client_id": client_id, "client_secret": client_secret},
    )
    text = body.decode("utf-8", "replace")
    if status != 200:
        sys.exit(
            f"error: XRay auth failed (HTTP {status}): {text}\n"
            f"check XRAY_CLIENT_ID / XRAY_CLIENT_SECRET in .env"
        )
    token = json.loads(text)
    if not isinstance(token, str) or not token:
        sys.exit(f"error: unexpected auth response: {text!r}")
    return token


def import_execution(token: str, payload: dict) -> dict:
    status, body = http_post_json(
        f"{XRAY_BASE_URL}/import/execution",
        payload,
        headers={"Authorization": f"Bearer {token}"},
    )
    text = body.decode("utf-8", "replace")
    if status not in (200, 201):
        sys.exit(f"error: XRay import failed (HTTP {status}): {text}")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        sys.exit(f"error: import returned non-JSON response: {text}")


def main() -> int:
    p = argparse.ArgumentParser(
        description="Upload an XRay JSON file to XRay Cloud via the import API."
    )
    p.add_argument(
        "json_file",
        type=Path,
        help="XRay JSON produced by merge_results.py or run_tests.py",
    )
    args = p.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env")

    client_id = os.environ.get("XRAY_CLIENT_ID", "").strip()
    client_secret = os.environ.get("XRAY_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        sys.exit(
            "error: missing XRAY_CLIENT_ID or XRAY_CLIENT_SECRET\n"
            "fill them in .env or export them in your shell"
        )

    payload = json.loads(args.json_file.read_text(encoding="utf-8"))
    n_tests = len(payload.get("tests", []))

    print(f"Authenticating to {XRAY_BASE_URL}", file=sys.stderr)
    token = authenticate(client_id, client_secret)
    print(f"Uploading {n_tests} result(s)", file=sys.stderr)
    result = import_execution(token, payload)

    key = result.get("key") or "(no key returned)"
    self_url = result.get("self") or ""
    print(f"Test Execution: {key}")
    if self_url:
        print(f"  {self_url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
