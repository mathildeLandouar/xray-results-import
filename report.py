#!/usr/bin/env python3
"""Standalone test reports (no Jira / XRay needed).

`write_reports()` turns the results of a campaign into a self-contained report
folder:

    reports/<UTC timestamp>_<device>/
        report.html   readable report (open it in a browser, no network needed)
        report.md     the same in Markdown (paste into a ticket / wiki / PR)
        results.json  full machine-readable record (device info + every verdict)
        results.csv   one line per test (spreadsheet friendly)
        report.pdf    same as report.html, ready to e-mail (needs Chrome/Chromium)

`results` is the dict the runner already produces:
    {test_key: {"status": PASSED|FAILED|TODO, "comment": str, "start": iso, "finish": iso}}

Stdlib only.
"""

from __future__ import annotations

import csv
import html
import json
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

STATUS_ORDER = ("FAILED", "TODO", "PASSED")
_COLORS = {"PASSED": "#1a7f37", "FAILED": "#cf222e", "TODO": "#9a6700", "SKIP": "#6e7781"}


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


def duration_s(result: dict) -> float | None:
    """Seconds between start and finish, None when either is missing/unparsable."""
    a, b = _parse_iso(result.get("start")), _parse_iso(result.get("finish"))
    return (b - a).total_seconds() if a and b else None


def collect_device_info(device) -> dict:
    """Best-effort identity of the device under test (never raises)."""
    info: dict = {"label": getattr(device, "label", ""), "host": getattr(device, "host", ""),
                  "kind": getattr(device, "kind", ""), "model": getattr(device, "model", "")}
    cmds = {
        "kernel": "uname -r",
        "android": "getprop ro.build.version.release",
        "product": "getprop ro.product.model",
        "build": "getprop ro.build.display.id",
        "serial": "getprop ro.serialno",
        "uptime_s": "cut -d' ' -f1 /proc/uptime",
    }
    for key, cmd in cmds.items():
        try:
            rc, out, _ = device.shell(cmd, timeout=10)
        except Exception:  # transport down: report what we have
            break
        if rc == 0 and out.strip():
            info[key] = out.strip().splitlines()[0]
    return info


def _summary(rows: list[dict]) -> dict:
    counts = {s: 0 for s in ("PASSED", "FAILED", "TODO")}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    ran = counts["PASSED"] + counts["FAILED"]
    return {
        "total": len(rows),
        **counts,
        "pass_rate": round(100 * counts["PASSED"] / ran, 1) if ran else None,
        "verdict": "FAILED" if counts["FAILED"] else ("PASSED" if counts["PASSED"] else "TODO"),
    }


def build_rows(results: dict, tests: list[dict]) -> list[dict]:
    """Join verdicts with catalog metadata, in catalog order (unknown keys last)."""
    meta = {t["key"]: t for t in tests}
    order = {t["key"]: i for i, t in enumerate(tests)}
    rows = []
    for key, res in results.items():
        t = meta.get(key, {})
        rows.append({
            "key": key,
            "name": t.get("name", ""),
            "tags": t.get("tags", []),
            "type": t.get("type", ""),
            "check": t.get("check", ""),
            "description": t.get("description", ""),
            "xray_ref": t.get("xray_ref", []),
            "status": res.get("status", "TODO"),
            "comment": res.get("comment", "") or "",
            "start": res.get("start", ""),
            "finish": res.get("finish", ""),
            "duration_s": duration_s(res),
            "_order": order.get(key, len(order)),
        })
    rows.sort(key=lambda r: r["_order"])
    for r in rows:
        del r["_order"]
    return rows


def _fmt_dur(d: float | None) -> str:
    return "" if d is None else (f"{d:.1f}s" if d < 90 else f"{d / 60:.1f}min")


def render_markdown(meta: dict, rows: list[dict]) -> str:
    s, dev = meta["summary"], meta["device"]
    lines = [
        f"# {meta['campaign']}",
        "",
        f"- **Verdict**: {s['verdict']}  ({s['PASSED']} passed, {s['FAILED']} failed, {s['TODO']} todo — {s['total']} tests"
        + (f", {s['pass_rate']}% of executed tests pass)" if s["pass_rate"] is not None else ")"),
        f"- **Date**: {meta['generated_at']}",
        f"- **Device**: {dev.get('label', '')} ({dev.get('host', '')})",
    ]
    for k, label in (("product", "Model"), ("android", "Android"), ("kernel", "Kernel"),
                     ("build", "Build"), ("serial", "Serial")):
        if dev.get(k):
            lines.append(f"- **{label}**: {dev[k]}")
    failed = [r for r in rows if r["status"] == "FAILED"]
    if failed:
        lines += ["", "## Failures", ""]
        for r in failed:
            first = r["comment"].splitlines()[0][:300] if r["comment"] else ""
            lines.append(f"- **{r['key']}** {r['name']} — {first}")
    lines += ["", "## All tests", "", "| Status | Key | Test | Duration | Detail |", "|---|---|---|---|---|"]
    last_campaign = None
    for r in rows:
        if r.get("campaign") and r["campaign"] != last_campaign:
            last_campaign = r["campaign"]
            lines.append(f"| | | **{last_campaign}** | | |")
        detail = (r["comment"].splitlines() or [""])[0][:200].replace("|", "\\|")
        name = r["name"].replace("|", "\\|")
        lines.append(f"| {r['status']} | {r['key']} | {name} | {_fmt_dur(r['duration_s'])} | {detail} |")
    return "\n".join(lines) + "\n"


def render_html(meta: dict, rows: list[dict]) -> str:
    e = html.escape
    s, dev = meta["summary"], meta["device"]
    badge = lambda st: f'<span class="b" style="background:{_COLORS.get(st, "#6e7781")}">{e(st)}</span>'  # noqa: E731
    dev_items = "".join(
        f"<li><b>{e(label)}</b>: {e(str(dev[k]))}</li>"
        for k, label in (("label", "Device"), ("host", "Host"), ("product", "Model"), ("android", "Android"),
                         ("kernel", "Kernel"), ("build", "Build"), ("serial", "Serial"))
        if dev.get(k)
    )
    body = []
    last_campaign = None
    for r in rows:
        if r.get("campaign") and r["campaign"] != last_campaign:
            last_campaign = r["campaign"]
            body.append(f'<tr class="sec"><td colspan="5"><b>{e(last_campaign)}</b></td></tr>')
        refs = f' <small>(XRay {e(", ".join(r["xray_ref"]))})</small>' if r["xray_ref"] else ""
        tip = e(r["description"]) if r["description"] else ""
        comment = e(r["comment"])
        body.append(
            f'<tr class="{r["status"].lower()}"><td>{badge(r["status"])}</td><td><code>{e(r["key"])}</code></td>'
            f'<td title="{tip}">{e(r["name"])}{refs}<div class="tags">{e(" ".join(r["tags"]))}</div></td>'
            f'<td class="num">{e(_fmt_dur(r["duration_s"]))}</td><td class="c">{comment}</td></tr>'
        )
    rate = f'{s["pass_rate"]}%' if s["pass_rate"] is not None else "n/a"
    return f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(meta['campaign'])}</title>
<style>
:root{{--bg:#fff;--fg:#1f2328;--mut:#656d76;--line:#d0d7de;--card:#f6f8fa}}
@media print{{:root{{--bg:#fff;--fg:#1f2328;--mut:#656d76;--line:#d0d7de;--card:#f6f8fa}} body{{padding:0;font-size:12px}} tr{{break-inside:avoid}}}}
@media screen and (prefers-color-scheme:dark){{:root{{--bg:#0d1117;--fg:#e6edf3;--mut:#8b949e;--line:#30363d;--card:#161b22}}}}
body{{font:14px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--fg);margin:0;padding:24px 16px}}
main{{max-width:1100px;margin:auto}} h1{{margin:0 0 4px;font-size:22px}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 16px;min-width:90px}}
.card b{{display:block;font-size:24px}} ul{{margin:8px 0;padding-left:18px;color:var(--mut)}}
table{{width:100%;border-collapse:collapse;margin-top:8px}} th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{color:var(--mut);font-weight:600}} .b{{color:#fff;border-radius:4px;padding:1px 7px;font-size:12px;font-weight:600}}
.tags,small{{color:var(--mut);font-size:12px}} .c{{font-size:12px;word-break:break-word;max-width:420px}} .num{{white-space:nowrap}}
code{{font-size:12px}} tr.sec td{{background:var(--card);padding-top:14px}}
</style></head><body><main>
<h1>{e(meta['campaign'])}</h1>
<div style="color:var(--mut)">{e(meta['generated_at'])}</div>
<div class="cards">
 <div class="card">{badge(s['verdict'])}<br><span style="color:var(--mut)">verdict</span></div>
 <div class="card"><b>{s['total']}</b>tests</div>
 <div class="card"><b style="color:{_COLORS['PASSED']}">{s['PASSED']}</b>passed</div>
 <div class="card"><b style="color:{_COLORS['FAILED']}">{s['FAILED']}</b>failed</div>
 <div class="card"><b style="color:{_COLORS['TODO']}">{s['TODO']}</b>todo</div>
 <div class="card"><b>{e(rate)}</b>pass rate</div>
</div>
<ul>{dev_items}</ul>
<table><thead><tr><th>Status</th><th>Key</th><th>Test</th><th>Time</th><th>Detail</th></tr></thead>
<tbody>{''.join(body)}</tbody></table>
</main></body></html>
"""


def render_pdf(html_path: Path) -> Path | None:
    """report.html -> report.pdf with headless Chrome/Chromium (None when unavailable).

    The HTML itself is already self-contained; the PDF is the easy one to e-mail.
    """
    browser = next((b for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)), None)
    if not browser:
        return None
    pdf = html_path.with_suffix(".pdf")
    try:
        with tempfile.TemporaryDirectory() as profile:
            subprocess.run(
                [browser, "--headless", "--disable-gpu", "--no-sandbox", f"--user-data-dir={profile}",
                 "--no-pdf-header-footer", f"--print-to-pdf={pdf}", html_path.resolve().as_uri()],
                capture_output=True, timeout=60, check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    return pdf if pdf.exists() and pdf.stat().st_size > 0 else None


def combine_reports(folders: list[Path], out_root: Path, *, title: str, device_key: str = "device") -> Path:
    """Merge several report folders (results.json) of the same device into one report.

    Each source campaign becomes a titled section; the summary is recomputed over all rows.
    """
    rows: list[dict] = []
    device: dict = {}
    for folder in folders:
        data = json.loads((Path(folder) / "results.json").read_text(encoding="utf-8"))
        device = device or data.get("device", {})
        for r in data["results"]:
            rows.append({**r, "campaign": data["campaign"]})
    now = datetime.now(timezone.utc)
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", device_key).strip("-") or "device"
    out = Path(out_root) / f"{now.strftime('%Y%m%dT%H%M%SZ')}_{slug}_combined"
    out.mkdir(parents=True, exist_ok=True)
    meta = {"campaign": title, "generated_at": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "device": device, "summary": _summary(rows)}
    (out / "report.html").write_text(render_html(meta, rows), encoding="utf-8")
    (out / "report.md").write_text(render_markdown(meta, rows), encoding="utf-8")
    (out / "results.json").write_text(json.dumps({**meta, "results": rows}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    render_pdf(out / "report.html")
    return out


def write_reports(
    results: dict,
    tests: list[dict],
    out_root: Path,
    *,
    campaign: str,
    device=None,
    device_key: str = "device",
    device_info: dict | None = None,
) -> Path:
    """Write report.html/.md, results.json and results.csv; return the folder."""
    now = datetime.now(timezone.utc)
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", device_key).strip("-") or "device"
    folder = Path(out_root) / f"{now.strftime('%Y%m%dT%H%M%SZ')}_{slug}"
    folder.mkdir(parents=True, exist_ok=True)

    rows = build_rows(results, tests)
    meta = {
        "campaign": campaign,
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "device": device_info if device_info is not None else (collect_device_info(device) if device else {}),
        "summary": _summary(rows),
    }
    (folder / "report.html").write_text(render_html(meta, rows), encoding="utf-8")
    (folder / "report.md").write_text(render_markdown(meta, rows), encoding="utf-8")
    (folder / "results.json").write_text(
        json.dumps({**meta, "results": rows}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with (folder / "results.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["key", "name", "status", "duration_s", "start", "finish", "tags", "comment"])
        for r in rows:
            w.writerow([r["key"], r["name"], r["status"],
                        "" if r["duration_s"] is None else r["duration_s"],
                        r["start"], r["finish"], " ".join(r["tags"]), r["comment"].replace("\n", " ")])
    render_pdf(folder / "report.html")
    return folder


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Merge several campaign report folders into one combined report.")
    ap.add_argument("folders", nargs="+", type=Path, help="report folders (each containing results.json)")
    ap.add_argument("--title", required=True)
    ap.add_argument("--device-key", default="device")
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent / "reports")
    a = ap.parse_args()
    print(combine_reports(a.folders, a.out, title=a.title, device_key=a.device_key))
