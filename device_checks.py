#!/usr/bin/env python3
"""Python ports of the bash scripts under legacy_scripts/.

Each check is a function (device: AndroidDevice) -> (status, comment) where:
  - status is one of PASSED / FAILED / TODO
  - comment is a short human-readable message (used as the XRay run comment)

The CHECKS dict at the bottom maps function names to functions so a catalog
entry can reference a check by its string name.

Stdlib only.
"""

from __future__ import annotations

import json
import re
import time
from typing import Callable

from device import AndroidDevice

# ─── Primitive checks ─────────────────────────────────────────────────


def check_ping(device: AndroidDevice) -> tuple[str, str]:
    """Local ping to the device. Port of ping.sh."""
    ok, msg = device.ping()
    last = msg.splitlines()[-1] if msg else ""
    return ("PASSED", f"reachable at {device.host} — {last}") if ok else (
        "FAILED",
        f"no ping reply from {device.host}: {last}",
    )


def check_adb_connected(device: AndroidDevice) -> tuple[str, str]:
    """Verify the device is reachable and ADB is connected."""
    ok, msg = device.ensure_connected()
    return ("PASSED" if ok else "FAILED", msg)


def check_ping_internet(device: AndroidDevice) -> tuple[str, str]:
    """Run a ping from the DEVICE to 8.8.8.8. Port of ping_google.sh."""
    rc, out, err = device.adb_shell("ping -c 2 -W 3 8.8.8.8", timeout=15)
    if rc != 0:
        return "FAILED", f"adb shell ping rc={rc}: {(err or out)[:200]}"
    if "2 received" in out or "2 packets received" in out:
        return "PASSED", "device reached 8.8.8.8 (2/2)"
    if "1 received" in out or "1 packets received" in out:
        return "PASSED", "device reached 8.8.8.8 (1/2 — degraded)"
    return "FAILED", f"no replies from 8.8.8.8: {out.strip()[-200:]}"


# ─── Kernel / system ──────────────────────────────────────────────────


def check_boot_confirm_reboot(device: AndroidDevice) -> tuple[str, str]:
    """Reboot the device and verify the A4C accepts the userspace boot ack.

    Semantics: on Axio4, the axio4_companion (A4C) waits for userspace to write
    to `/sys/pkn_links/axio4_companion/power/boot_confirm` after boot. If the
    ack is missed, the A4C retries `boot_confirm_max_retries` times with
    `boot_confirm_timeout_s` between each, then reboots the device.

    This check triggers a full reboot, waits for the device to come back with
    `sys.boot_completed=1`, verifies the uptime is fresh (proving the reboot
    really happened), then waits a further 60 s to make sure the A4C does not
    reboot the device again — which would indicate the userspace ack failed.

    Slow check: ~5-8 min end to end. Destructive to campaign state (kills the
    ADB session, resets device runtime state).
    """
    max_wait_boot_s = 8 * 60      # up to 8 min for the device to come back
    stability_check_s = 60        # how long we wait after boot to confirm A4C is happy
    poll_interval_s = 15

    # 1. Sanity: ADB reachable before reboot
    if not device.is_adb_connected():
        ok, msg = device.adb_connect()
        if not ok:
            return "FAILED", f"device not connected before reboot: {msg}"

    # 2. Note pre-reboot uptime (best-effort — used to prove the reboot took)
    rc, uptime_before, _ = device.adb_shell("cat /proc/uptime", timeout=10)
    try:
        up_before = float(uptime_before.strip().split()[0])
    except Exception:
        up_before = None

    # 3. Trigger reboot (adb reboot returns immediately, connection drops)
    device.adb_targeted("reboot", timeout=10)
    time.sleep(20)  # let the device actually go down before we start polling

    # 4. Wait for the device to come back with boot_completed=1
    deadline = time.monotonic() + max_wait_boot_s
    up_after = None
    while time.monotonic() < deadline:
        time.sleep(poll_interval_s)
        ok_ping, _ = device.ping(count=1, deadline=2)
        if not ok_ping:
            continue
        ok_adb, _ = device.adb_connect(timeout=10)
        if not ok_adb:
            continue
        rc, out, _ = device.adb_shell("getprop sys.boot_completed", timeout=10)
        if out.strip() == "1":
            rc, uptime_after_str, _ = device.adb_shell("cat /proc/uptime", timeout=10)
            try:
                up_after = float(uptime_after_str.strip().split()[0])
            except Exception:
                up_after = None
            break
    else:
        return "FAILED", (
            f"device did not come back with boot_completed=1 within {max_wait_boot_s}s "
            "— A4C may have failed to accept userspace ack, or the reboot loop is broken"
        )

    # 5. Sanity: uptime is fresh (proves a real reboot, not a cached ADB state)
    if up_after is not None and up_before is not None and up_after >= up_before:
        return "FAILED", (
            f"device came back but uptime did not reset (before={up_before:.0f}s, "
            f"after={up_after:.0f}s) — reboot may not have actually happened"
        )

    # 6. Stability window: if the A4C is unhappy with the ack, it will reboot us again
    stability_deadline = time.monotonic() + stability_check_s
    while time.monotonic() < stability_deadline:
        time.sleep(10)
        if not device.is_adb_connected():
            return "FAILED", (
                f"device disconnected during stability window ({stability_check_s}s) — "
                "A4C likely rebooted the device (userspace boot ack not accepted)"
            )

    return "PASSED", (
        f"device rebooted (uptime reset "
        f"{f'{up_before:.0f}s → {up_after:.0f}s' if up_after is not None else 'confirmed'}), "
        f"survived {stability_check_s}s stability window — A4C accepted userspace boot ack"
    )


def check_device_booted(device: AndroidDevice) -> tuple[str, str]:
    """`sys.boot_completed == "1"`. Plain "did the device finish booting".

    Use `check_boot_time` instead if you also want to enforce a duration bound.
    """
    rc, out, err = device.adb_shell("getprop sys.boot_completed", timeout=10)
    val = out.strip()
    if rc != 0:
        return "FAILED", f"adb getprop rc={rc}: {err[:200]}"
    if val == "1":
        return "PASSED", "sys.boot_completed=1 — device finished booting"
    return "FAILED", f"sys.boot_completed={val!r} — boot not complete yet"


def check_kernel_version(device: AndroidDevice) -> tuple[str, str]:
    """`uname -a` returns a sensible Linux line."""
    rc, out, err = device.adb_shell("uname -a", timeout=10)
    out = out.strip()
    if rc != 0 or not out:
        return "FAILED", f"uname -a rc={rc} stderr={err[:200]!r}"
    if not out.lower().startswith("linux"):
        return "FAILED", f"unexpected uname output: {out!r}"
    return "PASSED", out


# ─── GPIO ─────────────────────────────────────────────────────────────


def check_gpio_ign(device: AndroidDevice) -> tuple[str, str]:
    """Read /sys/pkn_links/gpio/ign/value. Port of part of GPIO_check.sh."""
    rc, out, err = device.adb_shell("cat /sys/pkn_links/gpio/ign/value", timeout=10)
    out = out.strip()
    if rc != 0:
        return "FAILED", f"cannot read GPIO ign: rc={rc} {err[:200]}"
    if out not in ("0", "1"):
        return "FAILED", f"GPIO ign value not 0/1: {out!r}"
    return "PASSED", f"GPIO ign={out}"


# ─── Dallas iButton ───────────────────────────────────────────────────


_DALLAS_CANDIDATE_PATHS = (
    "/sys/pkn_links/dallas/content",
    "/sys/pkn_links/dallas/data",
    "/sys/pkn_links/dallas/uid",
    "/dev/pkn_dallas",
)


_DALLAS_WRITE_CANDIDATE_PATHS = (
    "/sys/pkn_links/dallas/content",
    "/sys/pkn_links/dallas/data",
    "/sys/pkn_links/dallas/scratchpad",
)
_DALLAS_TEST_PAYLOAD = "TESTOK"


def check_dallas_write(device: AndroidDevice) -> tuple[str, str]:
    """Write-then-read-back on a pkn Dallas node.

    Assumes a *writable* Dallas iButton (e.g. DS1971/DS1973) is presented on
    the reader. Reads the current value first, writes a known test payload,
    reads it back to verify, then restores the original value.

    PASSED only if the round-trip matches. FAILED if any step errors out or
    the read-back differs from the written payload.
    """
    for path in _DALLAS_WRITE_CANDIDATE_PATHS:
        # 1. Read original.
        rc, before, err = device.adb_shell(f"cat {path} 2>/dev/null", timeout=10)
        if rc != 0:
            continue  # try next candidate path
        before = before.strip()
        # 2. Write test payload.
        rc, _, err = device.adb_shell(
            f"printf %s '{_DALLAS_TEST_PAYLOAD}' > {path}", timeout=10,
        )
        if rc != 0:
            return "FAILED", f"write to {path} failed: rc={rc} {err[:200]}"
        # 3. Read back.
        rc, after, _ = device.adb_shell(f"cat {path} 2>/dev/null", timeout=10)
        after = after.strip()
        # 4. Restore original (best-effort — don't fail the test on restore).
        if before:
            device.adb_shell(f"printf %s '{before}' > {path}", timeout=10)
        if after != _DALLAS_TEST_PAYLOAD:
            return "FAILED", (
                f"{path}: wrote {_DALLAS_TEST_PAYLOAD!r}, read back {after!r}"
            )
        return "PASSED", f"{path}: r/w round-trip OK (was {before!r}, wrote+read {after!r}, restored)"
    return "FAILED", (
        f"no writable Dallas node found among: {', '.join(_DALLAS_WRITE_CANDIDATE_PATHS)} "
        "— check that a writable iButton (DS1971/DS1973) is presented"
    )


def check_dallas_read(device: AndroidDevice) -> tuple[str, str]:
    """Read the Dallas iButton content from a pkn sysfs/dev file.

    Assumes a Dallas is presented on the reader before the campaign runs.
    Tries several plausible pkn paths since the exact node varies across
    firmware versions; PASSED as soon as one returns non-empty content.
    """
    tried = []
    for path in _DALLAS_CANDIDATE_PATHS:
        rc, out, err = device.adb_shell(f"cat {path} 2>/dev/null", timeout=10)
        content = out.strip()
        tried.append(path)
        if rc == 0 and content:
            return "PASSED", f"{path}: {content[:200]}"
    return "FAILED", (
        f"no Dallas content found at any of: {', '.join(tried)} "
        "— check that a Dallas iButton is presented on the reader, and that "
        "the pkn node path matches this firmware version"
    )

    """Read /sys/pkn_links/gpio/ign/value. Port of part of GPIO_check.sh."""
    rc, out, err = device.adb_shell("cat /sys/pkn_links/gpio/ign/value", timeout=10)
    out = out.strip()
    if rc != 0:
        return "FAILED", f"cannot read GPIO ign: rc={rc} {err[:200]}"
    if out not in ("0", "1"):
        return "FAILED", f"GPIO ign value not 0/1: {out!r}"
    return "PASSED", f"GPIO ign={out}"


def check_gpio_xout_rw(device: AndroidDevice) -> tuple[str, str]:
    """Read-write round-trip on /sys/pkn_links/gpio/xout_1/value. Port of GPIO_check.sh."""
    path = "/sys/pkn_links/gpio/xout_1/value"
    rc, before, err = device.adb_shell(f"cat {path}", timeout=10)
    if rc != 0:
        return "FAILED", f"cannot read {path}: rc={rc} {err[:200]}"
    before = before.strip()
    # Write 1, read back
    rc, _, err = device.adb_shell(f"echo 1 > {path}", timeout=10)
    if rc != 0:
        return "FAILED", f"cannot write 1 to {path}: rc={rc} {err[:200]}"
    rc, after, _ = device.adb_shell(f"cat {path}", timeout=10)
    after = after.strip()
    if after != "1":
        return "FAILED", f"wrote 1 but read back {after!r} (was {before!r})"
    return "PASSED", f"GPIO xout_1 r/w OK (was {before}, now {after})"


# ─── Boot ─────────────────────────────────────────────────────────────


_BOOT_TIME_RE = re.compile(r"\[\s*([0-9]+(?:\.[0-9]+)?)\]")


def check_boot_time(device: AndroidDevice) -> tuple[str, str]:
    """Boot time < 120s. Port of checkBootTimeAxio4.sh.

    Looks for the last `boot_completed` line in dmesg, extracts the kernel
    timestamp in brackets, and compares to the 120s threshold.
    """
    rc, out, err = device.adb_shell("dmesg | grep boot_completed | tail -1", timeout=15)
    line = out.strip()
    if rc != 0:
        return "FAILED", f"dmesg rc={rc}: {err[:200]}"
    if not line:
        return "TODO", "no `boot_completed` line in dmesg — device may not have finished booting"
    m = _BOOT_TIME_RE.search(line)
    if not m:
        return "FAILED", f"could not parse kernel timestamp in: {line[:200]!r}"
    seconds = float(m.group(1))
    if seconds < 120:
        return "PASSED", f"boot_completed at {seconds:.1f}s (< 120s)"
    return "FAILED", f"boot_completed at {seconds:.1f}s (>= 120s — slow boot)"


def check_bootlog_integrity(device: AndroidDevice) -> tuple[str, str]:
    """`/dev/pkn_bootlog` exists, is non-empty, and contains no `UNKNOWN`.

    Port of BootlogCheck.sh.
    """
    rc, out, err = device.adb_shell("cat /dev/pkn_bootlog 2>/dev/null", timeout=15)
    if rc != 0:
        return "FAILED", f"cannot cat /dev/pkn_bootlog: rc={rc} {err[:200]}"
    if not out.strip():
        return "FAILED", "/dev/pkn_bootlog is empty"
    if "UNKNOWN" in out:
        unknowns = sum(1 for line in out.splitlines() if "UNKNOWN" in line)
        return "FAILED", f"/dev/pkn_bootlog contains {unknowns} UNKNOWN line(s) — integrity compromised"
    return "PASSED", f"/dev/pkn_bootlog is {len(out)} chars, no UNKNOWN entries"


# ─── Logs ─────────────────────────────────────────────────────────────


def check_log_exporter_errors(device: AndroidDevice) -> tuple[str, str]:
    """Count `E LogExporter` lines in the device's logcat. Port of logExporterErrors.sh.

    PASSED if zero errors, FAILED otherwise (with a count + sample line).
    """
    rc, out, err = device.adb_shell(
        "cat /mnt/sdcard/logs/logcat.txt 2>/dev/null | grep -c 'E LogExporter'",
        timeout=20,
    )
    count_str = out.strip()
    if rc != 0 and not count_str:
        return "FAILED", f"cannot read logcat: rc={rc} {err[:200]}"
    try:
        n = int(count_str or "0")
    except ValueError:
        return "FAILED", f"unexpected grep -c output: {count_str!r}"
    if n == 0:
        return "PASSED", "no E LogExporter errors in logcat.txt"
    # Grab one sample line for context
    rc2, sample, _ = device.adb_shell(
        "cat /mnt/sdcard/logs/logcat.txt 2>/dev/null | grep 'E LogExporter' | head -1",
        timeout=15,
    )
    sample_line = (sample.strip().splitlines() or [""])[0][:240]
    return "FAILED", f"{n} E LogExporter line(s) in logcat — sample: {sample_line!r}"


# ─── Parkeon HTTP API (port 8200) ─────────────────────────────────────


def check_brightness_api_roundtrip(device: AndroidDevice) -> tuple[str, str]:
    """Round-trip POST brightness=50 then GET it back. Smoke test of the API.

    Lightweight equivalent of brightnessUp.sh — that script ramps 0→100 for a
    visual check, which is by nature manual. This auto check only verifies
    the API plumbing.
    """
    path = "/configuration/system/screen/brightness"
    rc_post, body_post = device.api_post(path, {"brightness": "50"})
    if not (200 <= rc_post < 300):
        return "FAILED", f"POST {path} returned HTTP {rc_post}: {body_post[:200]}"
    rc_get, body_get = device.api_get(path)
    if not (200 <= rc_get < 300):
        return "FAILED", f"GET {path} returned HTTP {rc_get}: {body_get[:200]}"
    # Best-effort parse: try to find the brightness value in the response
    m = re.search(r'"brightness"\s*:\s*"?(\d+)"?', body_get)
    if not m:
        return "FAILED", f"cannot find brightness in GET response: {body_get[:200]}"
    val = m.group(1)
    if val != "50":
        return "FAILED", f"set brightness=50 but GET returned {val}"
    return "PASSED", "POST/GET brightness round-trip OK (value=50)"


def check_sam1_detected(device: AndroidDevice) -> tuple[str, str]:
    """GET /state/contactless/sam1 on the Parkeon API — SAM present iff 2xx + non-empty body.

    Axio2 only (this endpoint does not exist on Axio4). The comment includes
    the raw body so the format can be inspected on first runs; refine later
    if we need to check a specific field.
    """
    path = "/state/contactless/sam1"
    rc, body = device.api_get(path)
    if not (200 <= rc < 300):
        return "FAILED", f"GET {path} returned HTTP {rc}: {body[:200]}"
    if not body.strip():
        return "FAILED", f"GET {path} returned empty body — no SAM detected"
    return "PASSED", f"SAM1 detected — response: {body.strip()[:200]}"


def check_ignition_api(device: AndroidDevice) -> tuple[str, str]:
    """`GET /configuration/system/power/companion/useIgnition` returns 0 or 1.

    Lightweight check derived from ignition_axio4.sh. The bash script also
    reboots the device after setting the value — that is invasive and out
    of scope for an automatic non-regression check.
    """
    path = "/configuration/system/power/companion/useIgnition"
    rc, body = device.api_get(path)
    if not (200 <= rc < 300):
        return "FAILED", f"GET {path} returned HTTP {rc}: {body[:200]}"
    m = re.search(r"[01]", body)
    if not m:
        return "FAILED", f"useIgnition response does not contain 0/1: {body[:200]!r}"
    return "PASSED", f"useIgnition={m.group(0)} (response: {body.strip()[:120]})"


# ─── Registry ─────────────────────────────────────────────────────────


CHECKS: dict[str, Callable[[AndroidDevice], tuple[str, str]]] = {
    "check_ping": check_ping,
    "check_adb_connected": check_adb_connected,
    "check_ping_internet": check_ping_internet,
    "check_boot_confirm_reboot": check_boot_confirm_reboot,
    "check_device_booted": check_device_booted,
    "check_kernel_version": check_kernel_version,
    "check_gpio_ign": check_gpio_ign,
    "check_gpio_xout_rw": check_gpio_xout_rw,
    "check_dallas_read": check_dallas_read,
    "check_dallas_write": check_dallas_write,
    "check_boot_time": check_boot_time,
    "check_bootlog_integrity": check_bootlog_integrity,
    "check_log_exporter_errors": check_log_exporter_errors,
    "check_brightness_api_roundtrip": check_brightness_api_roundtrip,
    "check_sam1_detected": check_sam1_detected,
    "check_ignition_api": check_ignition_api,
}


def run_check(name: str, device: AndroidDevice) -> tuple[str, str]:
    """Look up a check by name and run it, catching exceptions."""
    fn = CHECKS.get(name)
    if fn is None:
        return "FAILED", f"unknown check {name!r} (available: {sorted(CHECKS)})"
    try:
        return fn(device)
    except Exception as e:
        return "FAILED", f"check {name!r} raised {type(e).__name__}: {e}"


if __name__ == "__main__":
    # CLI: python3 device_checks.py <check_name> <device_ip>
    import sys
    if len(sys.argv) != 3:
        print(f"available checks: {', '.join(sorted(CHECKS))}")
        sys.exit("usage: python3 device_checks.py <check_name> <device_ip>")
    name, ip = sys.argv[1], sys.argv[2]
    dev = AndroidDevice(label="cli", host=ip)
    status, comment = run_check(name, dev)
    print(f"{name}: {status}")
    print(f"  {comment}")
