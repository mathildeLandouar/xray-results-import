#!/usr/bin/env python3
"""Interactive test runner that prompts for manual tests, runs auto tests via
Python check functions, and emits a single XRay JSON file ready to import via
Jira/XRay UI.

New catalog format (JSON):
    {
      "summary": "Campaign name",
      "project": "TOTEX",
      "devices": {
        "axio4_demo": {
          "label": "Axio4 (test bench)",
          "type": "android",
          "model": "axio4",
          "host": "10.42.0.118",
          "adb_port": 5555,
          "api_port": 8200
        }
      },
      "tests": [
        {"key": "TOTEX-2587", "name": "Device boot", "tags": ["manual"],
         "type": "manual", "applies_to": ["axio4_demo"],
         "instructions": "1. ...\n2. ..."},
        {"key": "TOTEX-2880", "name": "Kernel", "tags": ["non-reg"],
         "type": "auto", "applies_to": ["axio4_demo"],
         "check": "check_kernel_version"}
      ]
    }

The `check` field on auto tests references a function in `device_checks.py`.

Usage:
    python3 run_tests.py --catalog examples/catalog.json --device axio2 --filter TOTEX-2880
        -> writes reports/<timestamp>_<device>/report.html (+ .md, results.json, results.csv)
    python3 run_tests.py --catalog examples/catalog.json --device axio4_demo --out xray.json
        -> additionally writes an XRay JSON (optional, only when --out is given)
    python3 run_tests.py --catalog ... --filter TOTEX-2587,TOTEX-2880
    python3 run_tests.py --catalog ... --test-execution-key TOTEX-36145 --out xray.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from device import Device, device_from_catalog_entry
from device_checks import CHECKS, run_check, test_supports
from merge_results import build_xray_json, now_iso, read_junit
from report import write_reports


def prompt_human(message: str) -> bool:
    """Prompter for hybrid checks: Enter = action done, s = decline (also on EOF)."""
    print(f"\n  >> ACTION: {message}")
    try:
        return input("  [Enter] done / [s]kip: ").strip().lower() not in ("s", "skip")
    except EOFError:
        return False


def prompt_manual(test: dict) -> tuple[str, str] | None:
    instructions = test.get("instructions", "(no instructions)")
    print("\n  Instructions:")
    for line in instructions.splitlines():
        print(f"    {line}")
    valid = {"p": "PASSED", "pass": "PASSED", "f": "FAILED", "fail": "FAILED",
             "t": "TODO", "todo": "TODO", "s": "SKIP", "skip": "SKIP"}
    while True:
        try:
            choice = input("\n  Result? [p]ass / [f]ail / [t]odo / [s]kip: ").strip().lower()
        except EOFError:
            return None
        if choice in valid:
            status = valid[choice]
            break
        print("  Invalid. Use p, f, t, or s.")
    if status == "SKIP":
        return None
    try:
        comment = input("  Comment (optional, Enter to skip): ").strip()
    except EOFError:
        comment = ""
    return status, comment


def pick_device(devices_map: dict, requested: str | None) -> tuple[str, Device]:
    if not devices_map:
        sys.exit("catalog has no `devices` block — fill one in (see templates/catalog.json)")
    if requested:
        if requested not in devices_map:
            sys.exit(
                f"unknown device {requested!r}; catalog declares: {sorted(devices_map.keys())}"
            )
        key = requested
    elif len(devices_map) == 1:
        key = next(iter(devices_map))
    else:
        sys.exit(
            f"catalog has multiple devices, pick one with --device <key>: {sorted(devices_map.keys())}"
        )
    return key, device_from_catalog_entry(key, devices_map[key])


def main() -> int:
    p = argparse.ArgumentParser(
        description="Interactive XRay test runner. Prompts manual tests, runs Python check functions for auto tests, emits XRay JSON."
    )
    p.add_argument("--catalog", type=Path, required=True, help="JSON catalog of tests")
    p.add_argument(
        "--device",
        help="Device key from catalog.devices (required if catalog has >1 device)",
    )
    p.add_argument(
        "--junit",
        type=Path,
        help="Optional JUnit XML; matching test keys won't be prompted or re-run",
    )
    p.add_argument("--out", type=Path, help="Also write an XRay JSON to this file (optional; nothing is printed without it)")
    p.add_argument(
        "--report-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "reports",
        help="Where own reports are written (default: ./reports/<timestamp>_<device>/)",
    )
    p.add_argument("--no-report", action="store_true", help="Do not write the HTML/Markdown/JSON/CSV report")
    p.add_argument(
        "--filter",
        help="Comma-separated test keys to include (default: all matching the device)",
    )
    p.add_argument(
        "--test-execution-key",
        help="Update an existing Test Execution (e.g. TOTEX-36145) instead of creating one",
    )
    p.add_argument(
        "--no-connection-check",
        action="store_true",
        help="Skip the pre-flight ping + adb check at startup",
    )
    args = p.parse_args()

    catalog = json.loads(args.catalog.read_text(encoding="utf-8"))
    if catalog.get("runnable") is False:
        sys.exit(f"{args.catalog} is not runnable: {catalog.get('note', 'its tests need a human')}")
    tests = catalog.get("tests", [])
    devices_map = catalog.get("devices", {})

    device_key, device = pick_device(devices_map, args.device)
    device.prompter = prompt_human
    print(f"Selected device: {device.label} ({device_key}) — {device.host}")

    if not args.no_connection_check:
        print("Pre-flight: checking connection…", file=sys.stderr)
        ok, msg = device.ensure_connected()
        if not ok:
            sys.exit(f"connection check failed: {msg}\n(use --no-connection-check to bypass)")
        print(f"  {msg}", file=sys.stderr)

    # Filter tests by device + by --filter
    tests = [t for t in tests if "applies_to" not in t or device_key in t["applies_to"]]
    tests = [t for t in tests if test_supports(t, device.kind)]
    if args.filter:
        wanted = {k.strip() for k in args.filter.split(",") if k.strip()}
        tests = [t for t in tests if t["key"] in wanted]
    if not tests:
        sys.exit("no tests selected")

    auto_from_junit = read_junit(args.junit) if args.junit else {}

    summary = catalog.get("summary", "Test Execution")
    summary = f"{summary} — {device.label}"

    results: dict[str, dict] = {}
    total = len(tests)
    print(f"Running {total} test(s) for: {summary}\n")
    try:
        for i, test in enumerate(tests, 1):
            key = test["key"]
            name = test.get("name", "")
            t_type = test.get("type", "manual")
            print(f"[{i}/{total}] {key} — {name} ({t_type})")

            if key in auto_from_junit:
                r = auto_from_junit[key]
                print(f"  <- from JUnit: {r['status']}")
                results[key] = r
                continue

            start = now_iso()
            if t_type == "auto":
                check_name = test.get("check")
                if not check_name:
                    print("  ! no 'check' defined, treating as TODO")
                    status, comment = "TODO", "auto test has no 'check' field"
                elif check_name not in CHECKS:
                    print(f"  ! unknown check {check_name!r}")
                    status = "FAILED"
                    comment = f"unknown check {check_name!r} (available: {sorted(CHECKS)})"
                else:
                    print(f"  → {check_name}({device.host})")
                    status, comment = run_check(check_name, device, test.get("params"))
                    print(f"  -> {status}")
                    if comment:
                        snippet = comment.splitlines()[0][:160]
                        print(f"  | {snippet}")
            elif t_type == "manual":
                outcome = prompt_manual(test)
                if outcome is None:
                    print("  skipped")
                    continue
                status, comment = outcome
            else:
                print(f"  ! unknown type {t_type!r}, skipping")
                continue

            results[key] = {
                "status": status,
                "comment": comment,
                "start": start,
                "finish": now_iso(),
            }
    except KeyboardInterrupt:
        print("\n\ninterrupted - emitting partial results", file=sys.stderr)

    # Fold in any JUnit-only keys (not in catalog).
    for k, v in auto_from_junit.items():
        if k not in results:
            results[k] = v

    if not args.no_report and results:
        folder = write_reports(
            results, catalog.get("tests", []), args.report_dir,
            campaign=summary, device=device, device_key=device_key,
        )
        main_report = folder / "report.pdf"
        if not main_report.exists():
            print("\nwarning: no PDF (Chrome/Chromium not found) — falling back to HTML", file=sys.stderr)
            main_report = folder / "report.html"
        print(f"\nReport: {main_report}", file=sys.stderr)
    counts = {s: sum(1 for r in results.values() if r["status"] == s) for s in ("PASSED", "FAILED", "TODO")}
    print(f"Result: {counts['PASSED']} passed, {counts['FAILED']} failed, {counts['TODO']} todo", file=sys.stderr)

    if args.out:
        te_key = args.test_execution_key
        payload = build_xray_json(
            results, None if te_key else summary, now_iso(), catalog.get("project"), te_key,
        )
        args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        target = f"updating {te_key}" if te_key else "creating new Test Execution"
        print(f"Wrote {len(results)} result(s) to {args.out} ({target})", file=sys.stderr)
    return 1 if counts["FAILED"] else 0


if __name__ == "__main__":
    sys.exit(main())
