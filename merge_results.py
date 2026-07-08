#!/usr/bin/env python3
"""Merge manual CSV results and JUnit XML results into a single XRay JSON file
for manual upload via Jira/XRay UI on a Test Execution.

Stdlib only — no external dependencies.

Usage:
    python3 merge_results.py --csv manual.csv --junit auto.xml \
        --summary "Keolis Amiens - 2026-05-20" --out xray.json

CSV columns: Test Key,Status,Comment,Started,Finished
JUnit: <testcase name="TOTEX-NNNN" .../>  (name attribute must be the Jira key)
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

JIRA_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")
# XRay Cloud uses PASSED/FAILED. XRay Server uses PASS/FAIL — accept both
# as input aliases and normalize to the Cloud form on the way in.
VALID_STATUSES = {"PASSED", "FAILED", "TODO", "EXECUTING", "ABORTED"}
STATUS_ALIASES = {"PASS": "PASSED", "FAIL": "FAILED"}
# Worst status wins when merging duplicates from the same source.
STATUS_SEVERITY = {"TODO": 0, "EXECUTING": 1, "PASSED": 2, "ABORTED": 3, "FAILED": 4}


def normalize_status(s: str) -> str:
    s = s.strip().upper()
    return STATUS_ALIASES.get(s, s)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def merge_entries(a: dict, b: dict) -> dict:
    """Merge two same-source results: worst status wins, comments concatenated."""
    status = b["status"] if STATUS_SEVERITY[b["status"]] > STATUS_SEVERITY[a["status"]] else a["status"]
    comments = [c for c in (a.get("comment", ""), b.get("comment", "")) if c]
    return {
        "status": status,
        "comment": "\n".join(comments),
        "start": a.get("start") or b.get("start", ""),
        "finish": b.get("finish") or a.get("finish", ""),
    }


def read_csv(path: Path) -> dict[str, dict]:
    results: dict[str, dict] = {}
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        missing = {"Test Key", "Status"} - set(reader.fieldnames or [])
        if missing:
            sys.exit(f"error: CSV missing required columns: {sorted(missing)}")
        for i, row in enumerate(reader, start=2):
            key = (row.get("Test Key") or "").strip()
            if not key:
                continue
            if not JIRA_KEY_RE.match(key):
                sys.exit(f"error: CSV line {i}: invalid Test Key {key!r}")
            status = normalize_status(row.get("Status") or "")
            if status not in VALID_STATUSES:
                sys.exit(
                    f"error: CSV line {i}: invalid Status {status!r} "
                    f"(expected one of {sorted(VALID_STATUSES)})"
                )
            entry = {
                "status": status,
                "comment": (row.get("Comment") or "").strip(),
                "start": (row.get("Started") or "").strip(),
                "finish": (row.get("Finished") or "").strip(),
            }
            results[key] = merge_entries(results[key], entry) if key in results else entry
    return results


def read_junit(path: Path) -> dict[str, dict]:
    root = ET.parse(path).getroot()
    results: dict[str, dict] = {}
    for tc in root.iter("testcase"):
        name = (tc.get("name") or "").strip()
        if not name:
            continue
        if not JIRA_KEY_RE.match(name):
            sys.exit(
                f"error: JUnit <testcase name={name!r}> is not a valid Jira key "
                f"(expected like TOTEX-1234)"
            )
        failure = tc.find("failure")
        error = tc.find("error")
        skipped = tc.find("skipped")
        if failure is not None or error is not None:
            status = "FAILED"
            node = failure if failure is not None else error
            parts = []
            msg = node.get("message")
            if msg:
                parts.append(msg.strip())
            text = (node.text or "").strip()
            if text:
                parts.append(text)
            comment = "\n".join(parts)
        elif skipped is not None:
            status = "TODO"
            comment = (skipped.get("message") or "").strip()
        else:
            status = "PASSED"
            comment = ""
        entry = {"status": status, "comment": comment, "start": "", "finish": ""}
        results[name] = merge_entries(results[name], entry) if name in results else entry
    return results


def merge_sources(manual: dict, auto: dict) -> dict:
    """Manual overrides auto on collision (human intervention wins)."""
    merged = dict(auto)
    for key, m_entry in manual.items():
        if key in merged:
            warn(
                f"{key}: collision between manual ({m_entry['status']}) "
                f"and auto ({merged[key]['status']}); keeping manual"
            )
        merged[key] = m_entry
    return merged


def build_xray_json(
    results: dict,
    summary: str | None,
    ts: str,
    project: str | None,
    test_execution_key: str | None = None,
) -> dict:
    payload: dict = {}
    if test_execution_key:
        payload["testExecutionKey"] = test_execution_key
    info: dict = {"startDate": ts, "finishDate": ts}
    if summary:
        info["summary"] = summary
    if project:
        info["project"] = project
    # When updating an existing Test Execution, `info` is optional; skip it if empty
    # apart from the auto-added timestamps.
    if summary or project or not test_execution_key:
        payload["info"] = info
    tests = []
    for key in sorted(results):
        r = results[key]
        t: dict = {"testKey": key, "status": r["status"]}
        if r.get("comment"):
            t["comment"] = r["comment"]
        if r.get("start"):
            t["start"] = r["start"]
        if r.get("finish"):
            t["finish"] = r["finish"]
        tests.append(t)
    payload["tests"] = tests
    return payload


def main() -> int:
    p = argparse.ArgumentParser(
        description=(
            "Merge manual CSV + JUnit XML into a single XRay JSON for import "
            "via Jira/XRay UI on a Test Execution."
        )
    )
    p.add_argument("--csv", type=Path, help="Path to manual results CSV")
    p.add_argument("--junit", type=Path, help="Path to JUnit XML auto results")
    p.add_argument(
        "--summary",
        help="Test Execution summary (info.summary). Required when creating a new "
        "Test Execution; ignored when --test-execution-key is given.",
    )
    p.add_argument("--project", help="Jira project key (info.project, e.g. TOTEX)")
    p.add_argument(
        "--test-execution-key",
        help="Update an existing Test Execution (e.g. TOTEX-36145) instead of creating a new one",
    )
    p.add_argument("--out", type=Path, help="Output JSON file (default: stdout)")
    p.add_argument(
        "--now-iso",
        help="Override 'now' timestamp for reproducible runs, e.g. 2026-05-20T10:00:00+0000",
    )
    args = p.parse_args()

    if not args.csv and not args.junit:
        p.error("at least one of --csv or --junit is required")
    if not args.test_execution_key and not args.summary:
        p.error("--summary is required when --test-execution-key is not provided")

    manual = read_csv(args.csv) if args.csv else {}
    auto = read_junit(args.junit) if args.junit else {}
    results = merge_sources(manual, auto)

    ts = args.now_iso or now_iso()
    payload = build_xray_json(
        results, args.summary, ts, args.project, args.test_execution_key
    )
    output = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    if args.out:
        args.out.write_text(output, encoding="utf-8")
    else:
        sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
