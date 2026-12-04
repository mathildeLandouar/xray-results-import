#!/usr/bin/env python3
"""Python ports of the bash scripts under legacy_scripts/.

Each check is a function (device) -> (status, comment) where:
  - status is one of PASSED / FAILED / TODO
  - comment is a short human-readable message (used as the XRay run comment)

The CHECKS dict at the bottom maps function names to functions so a catalog
entry can reference a check by its string name. CHECK_KINDS declares which
device kinds ("android" / "linux") each check supports; a check not listed
there is Android-only (fail-safe: it uses adb_*/api_* primitives).

Stdlib only.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Callable

from device import AndroidDevice, Device

HERE = Path(__file__).resolve().parent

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


def check_kernel_version(device: Device, params: dict | None = None) -> tuple[str, str]:
    """`uname -a` returns a sensible Linux line (Android or Linux device).

    params.expected_kernel (optional): substring that `uname -r` must contain,
    e.g. "5.15.71", to check the kernel that was just installed.
    """
    rc, out, err = device.shell("uname -a", timeout=10)
    out = out.strip()
    if rc != 0 or not out:
        return "FAILED", f"uname -a rc={rc} stderr={err[:200]!r}"
    if not out.lower().startswith("linux"):
        return "FAILED", f"unexpected uname output: {out!r}"
    expected = (params or {}).get("expected_kernel")
    if expected:
        rc, release, _ = device.shell("uname -r", timeout=10)
        release = release.strip()
        if expected not in release:
            return "FAILED", f"kernel {release!r} does not match expected {expected!r} ({out})"
        return "PASSED", f"kernel {release} matches expected {expected!r} ({out})"
    return "PASSED", out


# ─── GPIO ─────────────────────────────────────────────────────────────


def check_gpio_ign(device: Device) -> tuple[str, str]:
    """Read /sys/pkn_links/gpio/ign/value. Port of part of GPIO_check.sh."""
    rc, out, err = device.shell("cat /sys/pkn_links/gpio/ign/value", timeout=10)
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


def check_gpio_xout_rw(device: Device) -> tuple[str, str]:
    """Read-write round-trip on /sys/pkn_links/gpio/xout_1/value. Port of GPIO_check.sh.

    The original value is restored afterwards (best effort).
    """
    path = "/sys/pkn_links/gpio/xout_1/value"
    rc, before, err = device.shell(f"cat {path}", timeout=10)
    if rc != 0:
        return "FAILED", f"cannot read {path}: rc={rc} {err[:200]}"
    before = before.strip()
    # Write 1, read back
    rc, _, err = device.shell(f"echo 1 > {path}", timeout=10)
    if rc != 0:
        return "FAILED", f"cannot write 1 to {path}: rc={rc} {err[:200]}"
    rc, after, _ = device.shell(f"cat {path}", timeout=10)
    after = after.strip()
    if before in ("0", "1") and before != "1":
        device.shell(f"echo {before} > {path}", timeout=10)
    if after != "1":
        return "FAILED", f"wrote 1 but read back {after!r} (was {before!r})"
    return "PASSED", f"GPIO xout_1 r/w OK (was {before}, now {after})"


def check_gpio_read_write(device: Device) -> tuple[str, str]:
    """TOTEX-35146: ign readable AND xout_1 write/read round-trip."""
    s_ign, c_ign = check_gpio_ign(device)
    s_rw, c_rw = check_gpio_xout_rw(device)
    status = "PASSED" if (s_ign, s_rw) == ("PASSED", "PASSED") else "FAILED"
    return status, f"ign: {s_ign} — {c_ign}; xout_1: {s_rw} — {c_rw}"


def check_gpio_xin_exposed(device: Device, params: dict | None = None) -> tuple[str, str]:
    """TOTEX-37318: the ignition input GPIO is exposed under /sys/pkn_links/gpio.

    params.gpio (default "xin_1"): name of the GPIO to look for. On failure the
    comment lists what the directory actually contains, to spot a renamed node.
    """
    name = (params or {}).get("gpio", "xin_1")
    path = f"/sys/pkn_links/gpio/{name}/value"
    rc, out, err = device.shell(f"cat {path}", timeout=10)
    out = out.strip()
    if rc == 0 and out in ("0", "1"):
        return "PASSED", f"{name} exposed and readable ({path} = {out})"
    _rc, listing, _e = device.shell("ls /sys/pkn_links/gpio 2>&1", timeout=10)
    detail = f"value {out!r}" if rc == 0 else f"rc={rc} {err.strip()[:120]}"
    return "FAILED", (
        f"{path} not usable ({detail}); /sys/pkn_links/gpio contains: "
        f"{' '.join(listing.split()) or '(nothing)'}"
    )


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
        # Android 5 (Axio2) never logs boot_completed in dmesg: use the framework's
        # own boot marker instead (event log, milliseconds since boot).
        rc, out, _ = device.adb_shell(
            "logcat -d -b events | grep boot_progress_enable_screen | tail -1", timeout=20
        )
        m = re.search(r"boot_progress_enable_screen\([^)]*\):\s*(\d+)", out)
        if m:
            seconds = int(m.group(1)) / 1000
            if seconds < 120:
                return "PASSED", f"boot_progress_enable_screen at {seconds:.1f}s (< 120s, event log)"
            return "FAILED", f"boot_progress_enable_screen at {seconds:.1f}s (>= 120s — slow boot)"
        return "TODO", "no `boot_completed` line in dmesg nor boot_progress_enable_screen in the event log — device may not have finished booting (or logs rotated)"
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


# ─── SoftwareUpdater ──────────────────────────────────────────────────


_SW_ZIP_PATH_BY_MODEL = {
    "axio4": "/mnt/sdcard/pkn_sw.zip",
    "axio2": "/storage/sdcard0/pkn_sw.zip",
}


# System-state versions are exposed by the Parkeon platform as a ContentProvider.
# The HTTP endpoint /state/system/versions is just a façade over the same tree.
_STATE_VERSIONS_AUTHORITY = "com.parkeon.data.state"
_STATE_VERSION_KEYS = ("kernel", "os", "application", "sdk")


def _parse_content_query_value(out: str) -> str | None:
    """Extract the value from `adb shell content query` output.

    Typical shapes (column name is not documented, so we stay tolerant):
        Row: 0 value=3.3.0-37854
        Row: 0 _id=1, value=3.3.0-37854
        Row: 0 data=3.3.0-37854
    Returns the best-guess value, or None (no row / "No result found." / empty).
    """
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("Row:"):
            continue
        parts = line.split(" ", 2)
        payload = parts[2] if len(parts) == 3 else ""
        pairs: dict[str, str] = {}
        for chunk in payload.split(", "):
            k, sep, v = chunk.partition("=")
            if sep:
                pairs[k.strip()] = v.strip()
        for col in ("value", "data", "version", "val"):
            if pairs.get(col) not in (None, "", "NULL"):
                return pairs[col]
        if pairs:  # fall back to the last column if none matched by name
            last = list(pairs.values())[-1]
            if last not in ("", "NULL"):
                return last
    return None


def _fetch_versions_via_content(device: AndroidDevice) -> tuple[dict[str, str] | None, str]:
    """Read system-state versions via the ContentProvider (adb `content query`).

    Preferred path: it hits the platform's source of truth directly and does not
    depend on the customer app's HTTP server being up. Returns (versions, err);
    versions is None if the provider could not be read at all (Permission Denial,
    provider absent, no rows) so the caller can fall back to HTTP.
    """
    versions: dict[str, str] = {}
    errors: list[str] = []
    denied = False
    for key in _STATE_VERSION_KEYS:
        uri = f"content://{_STATE_VERSIONS_AUTHORITY}/system/versions/{key}"
        rc, out, err = device.adb_shell(f"content query --uri {uri}", timeout=15)
        blob = out + err
        if "Permission Denial" in blob or "SecurityException" in blob:
            denied = True
            errors.append(f"{key}: permission denied")
            continue
        if rc != 0:
            errors.append(f"{key}: rc={rc} {err.strip()[:80]}")
            continue
        val = _parse_content_query_value(out)
        if val is not None:
            versions[key] = val
        # "No result found." → node empty, skip silently
    if versions:
        return versions, ""
    reason = "permission denied" if denied else ("; ".join(errors) or "no rows")
    return None, f"content provider unreadable ({reason})"


def _fetch_versions_via_http(device: AndroidDevice) -> tuple[dict[str, str] | None, str]:
    """GET /state/system/versions on the Parkeon API → dict {name: version}.

    Fallback for when the ContentProvider can't be read from the shell. The
    parser is tolerant to several plausible JSON shapes since we have no
    documented schema:
      - flat dict:            {"com.parkeon.foo": "1.2.3", ...}
      - array of objects:     [{"name": "...", "version": "..."}, ...]
      - wrapped:              {"packages": [...]}, {"items": [...]}, {"versions": [...]}
    """
    rc, body = device.api_get("/state/system/versions", timeout=15)
    if not (200 <= rc < 300):
        return None, f"HTTP {rc}: {body[:200]}"
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None, f"non-JSON body: {body[:200]}"

    versions: dict[str, str] = {}

    def _extract_from_item(item: dict) -> None:
        name = item.get("name") or item.get("package") or item.get("packageName")
        ver = item.get("version") or item.get("v") or item.get("ver")
        if name and ver is not None:
            versions[str(name)] = str(ver)

    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                _extract_from_item(item)
    elif isinstance(data, dict):
        for arr_key in ("packages", "items", "versions", "list"):
            if arr_key in data and isinstance(data[arr_key], list):
                for item in data[arr_key]:
                    if isinstance(item, dict):
                        _extract_from_item(item)
        # Also accept a flat {name: version} dict
        for k, v in data.items():
            if isinstance(v, (str, int, float)) and k not in ("packages", "items", "versions", "list"):
                versions[str(k)] = str(v)

    if not versions:
        return None, f"could not extract versions from response: {body[:200]}"
    return versions, ""


def _fetch_parkeon_versions(device: AndroidDevice) -> tuple[dict[str, str] | None, str]:
    """Read {name: version} of the device's system-state versions.

    Strategy:
      1. ContentProvider via adb `content query` on
         content://com.parkeon.data.state/system/versions/* — the platform's
         source of truth, available before the customer app HTTP server and
         consistent with the rest of these adb-based checks.
      2. Fallback: HTTP GET /state/system/versions (a façade over the same tree),
         used when the provider can't be read from the shell (e.g. permission).

    Returns (versions, error_message). versions is None only if BOTH paths fail.
    """
    versions, content_err = _fetch_versions_via_content(device)
    if versions:
        return versions, ""
    http_versions, http_err = _fetch_versions_via_http(device)
    if http_versions:
        return http_versions, ""
    return None, f"content: {content_err} | http: {http_err}"


# SoftwareUpdater evidence in logcat that the distribution actually installed.
_INSTALL_OF_RE = re.compile(r"InstallDistributionTask: Install of '([^']+)' -> (-?\d+)")
_INSTALL_DONE_RE = re.compile(
    r"Distribution installation success!|Artifacts installation successful", re.IGNORECASE
)


def _fetch_apk_versions(
    device: AndroidDevice, name_filter: str = "com.parkeon"
) -> tuple[dict[str, str], str]:
    """{package: versionName} for installed com.parkeon.* APKs, via PackageManager.

    This is the granularity a distribution upgrade actually changes (individual
    APKs), unlike the coarse platform nodes kernel/os/sdk. Returns ({}, err) on
    failure so the caller can react.
    """
    rc, out, err = device.adb_shell(f"pm list packages {name_filter}", timeout=20)
    if rc != 0:
        return {}, f"pm list failed: rc={rc} {err.strip()[:80]}"
    pkgs = [
        ln.split(":", 1)[1].strip()
        for ln in out.splitlines()
        if ln.strip().startswith("package:")
    ]
    versions: dict[str, str] = {}
    for pkg in pkgs:
        _rc, o, _e = device.adb_shell(f"dumpsys package {pkg} | grep versionName", timeout=15)
        m = re.search(r"versionName=(\S+)", o)
        if m:
            versions[pkg] = m.group(1)
    if not versions:
        return {}, f"no versionName parsed for {len(pkgs)} package(s)"
    return versions, ""


def _wait_upgrade_settled(
    device: AndroidDevice, zip_path: str, timeout_s: int = 900, interval_s: int = 10
) -> tuple[bool, str]:
    """Block until the SoftwareUpdater has finished processing the pushed zip.

    boot_completed=1 fires long before the distribution is installed, so we must
    wait for a real completion signal before comparing versions. Completion
    evidence (any of): logcat 'Distribution installation success!' / 'Artifacts
    installation successful', or the zip consumed (GONE).
    """
    deadline = time.monotonic() + timeout_s
    while True:
        _rc, out, _e = device.adb_shell(
            "logcat -d | grep -iE 'Distribution installation success!|"
            "Artifacts installation successful' | tail -1",
            timeout=25,
        )
        if out.strip():
            return True, f"install completed ({out.strip().splitlines()[-1][:120]})"
        _rc, z, _e = device.adb_shell(
            f"test -e {zip_path} && echo STILL_THERE || echo GONE", timeout=10
        )
        if z.strip() == "GONE":
            return True, "install completed (zip consumed)"
        if time.monotonic() >= deadline:
            return False, f"no install-completion evidence within {timeout_s}s"
        time.sleep(interval_s)


def check_software_update(device: AndroidDevice, params: dict | None = None) -> tuple[str, str]:
    """Push a firmware zip → reboot → verify the upgrade completed.

    Mechanism (documented by Flowbird):
      - Push the artifact to a fixed path on the device:
          Axio4 (Android 8+): /mnt/sdcard/pkn_sw.zip
          Axio2 (Android 5):  /storage/sdcard0/pkn_sw.zip
      - Reboot the device: the SoftwareUpdater processes the zip at boot.
      - After boot, verify the upgrade by comparing package versions between
        BEFORE and AFTER via the Parkeon system-state versions (ContentProvider
        content://com.parkeon.data.state/system/versions/*, HTTP fallback).

    Two signals contribute to the PASS/FAIL verdict:
      (1) Version diff via system-state versions — at least one package must
          have changed. The list of impacted packages is logged in the comment.
      (2) Optional logcat grep for the upgrade-request intent (e.g. proof that
          the SoftwareUpdater actually received the request).

    Additional informational signals (logged but NOT affecting the verdict):
      - zip state after upgrade (present/removed) — SoftwareUpdater behaviour
        w.r.t. the zip may vary; only reported for diagnostic purposes.

    Catalog params (all optional except `apk`):
      - apk               : local filename under test_artifacts/  (required)
      - logcat_grep       : regex to grep in `logcat -d` for the intent line
                            (e.g. "SoftwareUpdater.*update requested")
      - log_path          : file on the device to grep for SUCCESS  (deprecated,
                            kept for backward compat; usually redundant with logcat)
      - max_wait_boot_s   : max seconds to wait for boot_completed after reboot (default 1800 = 30 min)
      - stability_check_s : seconds to verify device stays up after boot (default 30)
      - success_mode      : "all" (default — every configured signal must OK, no fails)
                            "any" (at least one signal OK is enough — softer verdict)
      - version_getprop   : (deprecated) — ignored, kept so old catalogs don't error

    Slow check: variable duration, dominated by device boot time after the update
    (typically 10-30 min end to end).
    """
    params = params or {}
    apk = params.get("apk")
    if not apk:
        return "FAILED", "params.apk missing — specify the local artifact filename in test_artifacts/"

    local_path = HERE / "test_artifacts" / apk
    if not local_path.exists():
        return "FAILED", f"artifact not found: {local_path} — drop the zip in test_artifacts/ before running"

    device_zip_path = _SW_ZIP_PATH_BY_MODEL.get(device.model)
    if device_zip_path is None:
        return "FAILED", (
            f"unknown device model {device.model!r} for SoftwareUpdater "
            f"(known: {sorted(_SW_ZIP_PATH_BY_MODEL)})"
        )

    max_wait_boot_s = int(params.get("max_wait_boot_s", 30 * 60))
    stability_check_s = int(params.get("stability_check_s", 30))
    success_mode = params.get("success_mode", "all")
    poll_interval_s = 15
    install_timeout_s = int(params.get("install_timeout_s", 15 * 60))

    # 0. Pre-flight: ADB reachable
    if not device.is_adb_connected():
        ok, msg = device.adb_connect()
        if not ok:
            return "FAILED", f"device not connected before update: {msg}"

    # 1. Snapshot versions BEFORE — APK versions (upgrade granularity) + platform state (info)
    apk_before, apk_before_err = _fetch_apk_versions(device)
    versions_before, versions_before_err = _fetch_parkeon_versions(device)

    # 2. Push the zip to the device
    rc, out, err = device.adb_push(str(local_path), device_zip_path, timeout=300)
    if rc != 0:
        return "FAILED", f"adb push failed: rc={rc} {err[:200]}"
    rc, out, _ = device.adb_shell(f"test -f {device_zip_path} && echo OK", timeout=10)
    if out.strip() != "OK":
        return "FAILED", f"push seemed OK but file not found at {device_zip_path}"

    # 3. Reboot to trigger SoftwareUpdater
    device.adb_targeted("reboot", timeout=10)
    time.sleep(30)  # let the device actually go down + start processing the zip

    # 4. Wait for device to come back
    deadline = time.monotonic() + max_wait_boot_s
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
            break
    else:
        return "FAILED", (
            f"device did not come back with boot_completed=1 within {max_wait_boot_s}s "
            "— update may have bricked the device, be corrupt, or take longer than expected"
        )

    # 5. Short stability window (make sure the device stays up)
    stability_deadline = time.monotonic() + stability_check_s
    while time.monotonic() < stability_deadline:
        time.sleep(5)
        if not device.is_adb_connected():
            return "FAILED", (
                f"device disconnected during stability window ({stability_check_s}s) — "
                "probably rebooting again (SoftwareUpdater failure loop?)"
            )

    # 5b. Wait for the SoftwareUpdater to actually FINISH installing. boot_completed=1
    #     fires minutes before the distribution is installed — reading versions now
    #     would race the install and yield a false "no change".
    settled, settle_msg = _wait_upgrade_settled(device, device_zip_path, install_timeout_s)

    # 6. Collect signals
    signals_ok: list[str] = []
    signals_fail: list[str] = []
    info: list[str] = []  # informational, does not affect verdict
    info.append(settle_msg)

    # Signal (1): SoftwareUpdater install evidence in logcat (the real proof it ran)
    _rc, out, _e = device.adb_shell(
        "logcat -d | grep -iE \"InstallDistributionTask: Install of|"
        "Distribution installation success!|Artifacts installation successful\" | tail -40",
        timeout=25,
    )
    codes = [(n, int(c)) for n, c in _INSTALL_OF_RE.findall(out)]
    installed_ok = [nc for nc in codes if nc[1] == 1]
    installed_ko = [nc for nc in codes if nc[1] != 1]
    dist_done = bool(_INSTALL_DONE_RE.search(out))
    if installed_ko:
        signals_fail.append(
            f"{len(installed_ko)} package(s) failed to install: "
            + "; ".join(f"{n}->{c}" for n, c in installed_ko[:6])
        )
    if installed_ok or dist_done:
        detail = []
        if installed_ok:
            detail.append(f"{len(installed_ok)} package(s) installed")
        if dist_done:
            detail.append("distribution/artifacts install reported success")
        signals_ok.append("SoftwareUpdater: " + ", ".join(detail))
    elif not installed_ko:
        signals_fail.append(
            "no SoftwareUpdater install evidence in logcat — "
            + ("install may still be running (timeout reached)" if not settled
               else "upgrade likely did not run (version not newer? zip not detected?)")
        )

    # Signal (2): APK version diff via PackageManager (com.parkeon.*) — upgrade granularity
    if not apk_before:
        signals_fail.append(f"could not read APK versions BEFORE upgrade: {apk_before_err}")
    else:
        apk_after, apk_after_err = _fetch_apk_versions(device)
        if not apk_after:
            signals_fail.append(f"could not read APK versions AFTER upgrade: {apk_after_err}")
        else:
            names = set(apk_before) | set(apk_after)
            changed = [
                (n, apk_before.get(n), apk_after.get(n))
                for n in sorted(names)
                if apk_before.get(n) != apk_after.get(n)
            ]
            if changed:
                sample = "; ".join(f"{n}: {b!r}→{a!r}" for n, b, a in changed[:8])
                more = "" if len(changed) <= 8 else f" (+{len(changed)-8} more)"
                signals_ok.append(f"{len(changed)} APK(s) changed — {sample}{more}")
            else:
                signals_fail.append(
                    f"no APK version changed ({len(apk_before)} com.parkeon.* compared)"
                )

    # Signal (3, optional): logcat grep for a caller-provided intent line
    logcat_grep = params.get("logcat_grep")
    if logcat_grep:
        rc, out, _ = device.adb_shell(
            f"logcat -d | grep -iE '{logcat_grep}' | head -3", timeout=15,
        )
        m = out.strip()
        if m:
            signals_ok.append(f"logcat intent matched: {m.splitlines()[0][:150]}")
        else:
            signals_fail.append(f"logcat grep {logcat_grep!r} returned no match")

    # Informational: platform state versions (coarse — kernel/os/… rarely move on an app upgrade)
    state_after, _state_err = _fetch_parkeon_versions(device)
    if versions_before and state_after:
        st_changed = sorted(
            n for n in (set(versions_before) | set(state_after))
            if versions_before.get(n) != state_after.get(n)
        )
        info.append(f"platform versions changed: {st_changed or 'none'}")

    # Deprecated signal (log_path): kept for backward compat
    log_path = params.get("log_path")
    if log_path:
        rc, out, _ = device.adb_shell(f"cat {log_path} 2>/dev/null | tail -30", timeout=15)
        log_content = out.strip()
        if not log_content:
            signals_fail.append(f"log {log_path} empty or absent")
        elif re.search(r"success|complete|ok\b", log_content, re.IGNORECASE):
            first_hit = re.search(r".*?(success|complete|ok\b).*", log_content, re.IGNORECASE)
            signals_ok.append(f"log {log_path}: {first_hit.group(0)[:150]}")
        else:
            signals_fail.append(f"log {log_path} has no SUCCESS pattern (last 30 lines): {log_content[-200:]}")

    # Informational: zip state after upgrade (SoftwareUpdater may or may not consume it)
    rc, out, _ = device.adb_shell(
        f"test -e {device_zip_path} && echo STILL_THERE || echo GONE", timeout=10,
    )
    zip_state = out.strip()
    info.append(f"zip state after: {zip_state} at {device_zip_path}")

    # Suffix for informational content in the comment
    info_suffix = f" [info: {'; '.join(info)}]" if info else ""

    # Verdict
    if not signals_ok and not signals_fail:
        return "FAILED", (
            "no upgrade signals detected — device rebooted but no evidence of an update. "
            "Configure at least the /state/system/versions endpoint (auto-used) or logcat_grep."
            + info_suffix
        )
    if success_mode == "any":
        # "any" mode: PASSED as soon as at least one signal succeeded
        if signals_ok:
            return "PASSED", (
                f"upgrade OK (any-mode) — OK: [{'; '.join(signals_ok)}]"
                + (f" ; FAIL: [{'; '.join(signals_fail)}]" if signals_fail else "")
                + info_suffix
            )
        return "FAILED", (
            f"upgrade KO (any-mode) — no signal OK ; FAIL: [{'; '.join(signals_fail)}]"
            + info_suffix
        )
    # "all" (default): all configured signals must be OK, no failures allowed
    if signals_fail:
        return "FAILED", (
            f"upgrade signals mixed — OK: [{'; '.join(signals_ok) or 'none'}] ; "
            f"FAIL: [{'; '.join(signals_fail)}]"
            + info_suffix
        )
    return "PASSED", f"upgrade OK — {'; '.join(signals_ok)}{info_suffix}"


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


# ─── Linux (BSP) checks ───────────────────────────────────────────────


def check_bootlog_present(device: Device) -> tuple[str, str]:
    """TOTEX-35150: /dev/pkn_bootlog is filled (bootlog + kernel logs)."""
    rc, out, err = device.shell("cat /dev/pkn_bootlog", timeout=15)
    lines = [l for l in out.splitlines() if l.strip()]
    if rc != 0:
        return "FAILED", f"cannot read /dev/pkn_bootlog: rc={rc} {err.strip()[:200]}"
    if len(lines) < 5:
        return "FAILED", f"bootlog nearly empty ({len(lines)} non-blank line(s)): {out.strip()[:200]!r}"
    return "PASSED", f"bootlog has {len(lines)} lines (first: {lines[0][:100]!r})"


def check_serial_symlinks(device: Device, params: dict | None = None) -> tuple[str, str]:
    """TOTEX-35149: symlinks exist under /dev/pkn_links/serial and none is dangling.

    params.expected (optional list): names that must all be present. The list
    varies per device model, so without it only existence/integrity is checked.
    """
    base = "/dev/pkn_links/serial"
    rc, out, err = device.shell(f"ls {base}", timeout=10)
    names = [n.strip() for n in out.splitlines() if n.strip()]
    if rc != 0 or not names:
        return "FAILED", f"cannot list {base}: rc={rc} {err.strip()[:200]}"
    _rc, dangling, _e = device.shell(
        f'for f in {base}/*; do [ -e "$f" ] || echo "$f"; done', timeout=10
    )
    broken = [d.strip() for d in dangling.splitlines() if d.strip()]
    missing = [n for n in (params or {}).get("expected", []) if n not in names]
    if missing or broken:
        parts = []
        if missing:
            parts.append(f"missing: {', '.join(missing)}")
        if broken:
            parts.append(f"dangling: {', '.join(broken)}")
        return "FAILED", f"{base}: {'; '.join(parts)} (found {len(names)}: {' '.join(names)})"
    return "PASSED", f"{len(names)} symlinks, none dangling: {' '.join(names)}"


def check_network_interfaces(device: Device, params: dict | None = None) -> tuple[str, str]:
    """TOTEX-35137: IP address, internet from the device, remote maintenance page.

    params.ping_target (default 8.8.8.8), params.maintenance_port (default 8443).
    """
    import urllib.error
    import urllib.request

    p = params or {}
    target = p.get("ping_target", "8.8.8.8")
    port = int(p.get("maintenance_port", 8443))
    problems: list[str] = []
    notes: list[str] = []

    # 1. a global IPv4 address on a non-loopback interface
    rc, out, err = device.shell("ip -o -4 addr show scope global", timeout=10)
    addrs = []
    for line in out.splitlines():
        f = line.split()
        if len(f) >= 4:
            addrs.append(f"{f[1]}={f[3]}")
    if rc != 0:
        problems.append(f"`ip addr` failed rc={rc} {err.strip()[:100]}")
    elif not addrs:
        problems.append("no global IPv4 address on any interface")
    else:
        notes.append("addr " + ", ".join(addrs))

    # 2. internet access from the device
    rc, out, err = device.shell(f"ping -c 2 -W 3 {target}", timeout=20)
    if rc == 0:
        notes.append(f"ping {target} OK")
    else:
        problems.append(f"device cannot ping {target} (rc={rc})")

    # 3. remote maintenance login page, fetched from this machine
    url = f"http://{device.host}:{port}/maintenance/login"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            status = resp.status
    except urllib.error.HTTPError as e:
        status = e.code
    except Exception as e:
        status = 0
        problems.append(f"{url} unreachable: {getattr(e, 'reason', e)}")
    if status:
        if 200 <= status < 400:
            notes.append(f"maintenance page HTTP {status}")
        else:
            problems.append(f"{url} returned HTTP {status}")

    if problems:
        return "FAILED", "; ".join(problems) + (f" [ok: {'; '.join(notes)}]" if notes else "")
    return "PASSED", "; ".join(notes)


def check_usb_plugin(device: Device, params: dict | None = None) -> tuple[str, str]:
    """TOTEX-35145 (hybrid): a USB device plugged in during the check is detected.

    Snapshots lsusb + block devices, asks the tester to plug a USB key or
    keyboard in the back of the device, then waits for something new to appear.
    TODO when nobody can be asked or the tester declines (never a false FAILED).

    params.settle_s (default 10): how long to wait for the new device.
    """
    settle = float((params or {}).get("settle_s", 10))

    def snapshot() -> tuple[set[str], set[str]]:
        _r, usb, _e = device.shell("lsusb", timeout=10)
        _r, blk, _e = device.shell("lsblk -dn -o NAME", timeout=10)
        return (
            {l.strip() for l in usb.splitlines() if l.strip()},
            {l.strip() for l in blk.splitlines() if l.strip()},
        )

    usb_before, blk_before = snapshot()
    done = device.ask_human(
        "Branche une clé USB (ou un clavier) sur le port USB à l'arrière du device, "
        "puis clique OK."
    )
    if done is None:
        return "TODO", "needs a tester to plug a USB device (no prompt available)"
    if not done:
        return "TODO", "tester declined to plug a USB device"

    deadline = time.monotonic() + settle
    while True:
        usb_after, blk_after = snapshot()
        new_usb, new_blk = usb_after - usb_before, blk_after - blk_before
        if new_usb or new_blk:
            parts = []
            if new_usb:
                parts.append("lsusb: " + " | ".join(sorted(new_usb)))
            if new_blk:
                parts.append("block: " + ", ".join(sorted(new_blk)))
            return "PASSED", "new USB device detected — " + "; ".join(parts)
        if time.monotonic() >= deadline:
            return "FAILED", f"nothing new in lsusb/lsblk within {settle:g}s after plugging"
        time.sleep(1)


def check_dallas_eeprom_read(device: Device) -> tuple[str, str]:
    """Read part of TOTEX-35144: the Dallas eeprom (1-wire family 0x23) is readable.

    The write half of that XRay test goes through pap-device-demo-minimals and
    stays manual, so this check is not wired to the catalog test on its own.
    """
    _rc, found, _e = device.shell(
        "ls -d /sys/bus/w1/devices/23*/eeprom /sys/bus/w1/23*/eeprom 2>/dev/null | head -1",
        timeout=10,
    )
    path = found.strip()
    if not path:
        return "FAILED", "no 1-wire family 23 eeprom found under /sys/bus/w1 — Dallas not detected"
    rc, out, err = device.shell(f"od -An -tx1 -N64 {path}", timeout=10)
    if rc != 0 or not out.strip():
        return "FAILED", f"cannot read {path}: rc={rc} {err.strip()[:200]}"
    return "PASSED", f"{path}: {' '.join(out.split())[:120]}"


# ─── Kernel non-regression checks (Axio4, Android) ────────────────────

# Kernel-level failure signatures. Deliberately narrow: userspace noise such as
# `audit: avc`, `init:` or `ueventd:` lines and the "WARNING: memory leak will
# occur if overlay removed" notices are known and not matched here.
_KERNEL_FATAL_RE = (
    r"Kernel panic|Oops[: ]|BUG:|Call trace:|Unable to handle kernel|Internal error|"
    r"WARNING: CPU|soft lockup|hard LOCKUP|rcu.*stall|blocked for more than|"
    r"Out of memory|oom-kill|page allocation failure|Bad mode|"
    r"EXT4-fs error|I/O error|mmc[0-9]+:.*(error|timeout)"
)


def _num(text: str) -> int | None:
    try:
        return int(text.strip(), 0)
    except ValueError:
        return None


def check_dmesg_kernel_health(device: Device, params: dict | None = None) -> tuple[str, str]:
    """No kernel oops/panic/lockup/OOM/storage error in dmesg since boot."""
    rc, out, err = device.shell(
        f"dmesg | grep -E '{_KERNEL_FATAL_RE}' | grep -vE 'audit:|init:|ueventd:' | head -10",
        timeout=30,
    )
    if rc != 0:
        return "FAILED", f"dmesg rc={rc}: {err[:200]}"
    hits = [l for l in out.splitlines() if l.strip()]
    rc, total, _ = device.shell("dmesg | wc -l", timeout=15)
    if hits:
        return "FAILED", f"{len(hits)} kernel error line(s) in {total.strip()} dmesg lines: " + " | ".join(h[:150] for h in hits[:3])
    return "PASSED", f"no kernel fatal/error signature in {total.strip()} dmesg lines"


def check_rtc_system_clock(device: Device, params: dict | None = None) -> tuple[str, str]:
    """RTC (rtc0) is readable and within `tolerance_s` (default 120) of system time."""
    tol = int((params or {}).get("tolerance_s", 120))
    rc, out, _ = device.shell("cat /sys/class/rtc/rtc0/since_epoch; date +%s", timeout=10)
    vals = [_num(x) for x in out.split()]
    if rc != 0 or len(vals) < 2 or None in vals[:2]:
        return "FAILED", f"cannot read RTC / system time: rc={rc} out={out.strip()[:120]!r}"
    delta = abs(vals[0] - vals[1])
    if delta > tol:
        return "FAILED", f"RTC differs from system clock by {delta}s (> {tol}s)"
    return "PASSED", f"RTC and system clock within {delta}s (tolerance {tol}s)"


def check_emmc_health(device: Device) -> tuple[str, str]:
    """eMMC wear (life_time A/B <= 0x05, i.e. <= 50% used) and pre-EOL normal (0x01)."""
    rc, out, _ = device.shell(
        "cat /sys/pkn_links/emmc/life_time /sys/pkn_links/emmc/pre_eol_info /sys/pkn_links/emmc/name",
        timeout=10,
    )
    parts = out.split()
    if rc != 0 or len(parts) < 4:
        return "FAILED", f"cannot read eMMC health: rc={rc} out={out.strip()[:120]!r}"
    a, b, eol, name = _num(parts[0]), _num(parts[1]), _num(parts[2]), parts[3]
    if None in (a, b, eol):
        return "FAILED", f"unparsable eMMC values: {parts}"
    if a > 5 or b > 5 or eol != 1:
        return "FAILED", f"eMMC {name}: life_time={parts[0]}/{parts[1]} pre_eol={parts[2]}"
    return "PASSED", f"eMMC {name}: life_time={parts[0]}/{parts[1]} pre_eol={parts[2]}"


def check_storage_rw(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Mounts present (/system /vendor /cache /data) and /data write/read-back integrity.

    params.size_mb (default 8): size of the test file written then verified by md5.
    params.mounts (default /system /vendor /cache /data): mount points that must be
    mounted — Android 5 devices (Axio2) have no /vendor partition.
    """
    size = int((params or {}).get("size_mb", 8))
    mounts = (params or {}).get("mounts") or ("/system", "/vendor", "/cache", "/data")
    rc, out, _ = device.shell("mount", timeout=10)
    missing = [m for m in mounts if f" {m} " not in out]
    if missing:
        return "FAILED", f"not mounted: {', '.join(missing)}"
    f = "/data/local/tmp/kernel_rw_test.bin"
    rc, out, err = device.shell(
        f"dd if=/dev/urandom of={f} bs=1048576 count={size} 2>/dev/null && sync && "
        f"md5sum {f} | cut -d' ' -f1 && echo 3 > /proc/sys/vm/drop_caches && md5sum {f} | cut -d' ' -f1; rm -f {f}",
        timeout=120,
    )
    sums = out.split()
    if rc != 0 or len(sums) != 2:
        return "FAILED", f"write/read-back failed: rc={rc} out={out.strip()[:120]!r} {err[:120]}"
    if sums[0] != sums[1]:
        return "FAILED", f"md5 mismatch after cache drop: {sums[0]} != {sums[1]}"
    return "PASSED", f"{len(mounts)} mounts OK, {size} MB written to /data and read back with identical md5"


def check_ethernet_link(device: Device, params: dict | None = None) -> tuple[str, str]:
    """eth0 is up with an IPv4 address and no rx/tx errors.

    params.min_speed_mbps (optional): fail if the negotiated speed is lower.
    The negotiated speed/duplex is always reported in the comment.
    """
    rc, out, _ = device.shell(
        "cat /sys/class/net/eth0/operstate /sys/class/net/eth0/speed /sys/class/net/eth0/duplex "
        "/sys/class/net/eth0/statistics/rx_errors /sys/class/net/eth0/statistics/tx_errors; "
        "ip -4 addr show eth0 | grep -c inet",
        timeout=10,
    )
    p = out.split()
    if rc != 0 or len(p) < 6:
        return "FAILED", f"cannot read eth0 state: {out.strip()[:150]!r}"
    state, speed, duplex, rxe, txe, has_ip = p[:6]
    if state != "up" or has_ip == "0":
        return "FAILED", f"eth0 state={state} ipv4={has_ip}"
    if _num(rxe) or _num(txe):
        return "FAILED", f"eth0 errors rx={rxe} tx={txe}"
    minimum = (params or {}).get("min_speed_mbps")
    if minimum and (_num(speed) or 0) < int(minimum):
        return "FAILED", f"eth0 negotiated {speed}Mbps/{duplex} (< {minimum}Mbps)"
    return "PASSED", f"eth0 up, {speed}Mbps/{duplex}, no rx/tx errors"


def check_usb_enumeration(device: Device, params: dict | None = None) -> tuple[str, str]:
    """All expected USB devices enumerate (params.expected: list of "vid:pid")."""
    expected = (params or {}).get("expected") or []
    rc, out, _ = device.shell(
        "for d in /sys/bus/usb/devices/*; do [ -f $d/idVendor ] && "
        "echo $(cat $d/idVendor):$(cat $d/idProduct); done",
        timeout=15,
    )
    seen = set(out.split())
    if rc != 0 or not seen:
        return "FAILED", f"no USB device enumerated (rc={rc})"
    missing = sorted(set(expected) - seen)
    if missing:
        return "FAILED", f"missing USB device(s): {', '.join(missing)} (seen: {', '.join(sorted(seen))})"
    return "PASSED", f"{len(seen)} USB device(s) enumerated: {', '.join(sorted(seen))}"


def check_serial_nodes(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Expected tty/i2c/rtc nodes exist (params.nodes, default Axio4 set)."""
    nodes = (params or {}).get("nodes") or [
        "ttymxc0", "ttymxc1", "ttymxc2", "ttymxc3", "ttyACM0", "ttyUSB0", "cdc-wdm0",
        "i2c-1", "i2c-2", "rtc0", "mmcblk0", "mmcblk1", "watchdog0",
    ]
    rc, out, _ = device.shell("ls /dev", timeout=10)
    have = set(out.split())
    missing = [n for n in nodes if n not in have]
    if missing:
        return "FAILED", f"missing /dev node(s): {', '.join(missing)}"
    return "PASSED", f"{len(nodes)} expected /dev nodes present"


def check_touchscreen_firmware(device: Device) -> tuple[str, str]:
    """Touchscreen input device registered and firmware state is `uptodate`."""
    rc, out, _ = device.shell(
        "cat /sys/pkn_links/touchscreen/fw_state; cat /sys/pkn_links/touchscreen/model; "
        "getevent -p 2>/dev/null | grep -ci touch",
        timeout=15,
    )
    p = out.split()
    if rc != 0 or len(p) < 3:
        return "FAILED", f"cannot read touchscreen state: {out.strip()[:150]!r}"
    state, model, n_input = p[0], p[1], p[-1]
    if state != "uptodate" or n_input == "0":
        return "FAILED", f"touchscreen {model}: fw_state={state}, touch input devices={n_input}"
    return "PASSED", f"touchscreen {model}: fw_state={state}, {n_input} touch input device(s)"


def check_soc_health(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Temperature sane (< params.max_c, default 85) and enough free memory (>= 15%).

    params.temp_paths (default ["/sys/class/thermal/thermal_zone0/temp"]): sysfs files
    holding a temperature in millidegrees C; every one must be below max_c. Use
    another list where the SoC has no thermal zone (Axio2: PMIC hwmon sensors),
    or [] to check memory/CPUs only.
    """
    p = params or {}
    max_c = int(p.get("max_c", 85))
    paths = p.get("temp_paths")
    if paths is None:
        paths = ["/sys/class/thermal/thermal_zone0/temp"]
    rc, out, _ = device.shell(
        "grep -E 'MemTotal|MemAvailable' /proc/meminfo | tr -s ' ' | cut -d' ' -f2; "
        "cat /sys/devices/system/cpu/online",
        timeout=10,
    )
    f = out.split()
    if rc != 0 or len(f) < 3:
        return "FAILED", f"cannot read memory/CPU state: {out.strip()[:150]!r}"
    total, avail, online = _num(f[0]), _num(f[1]), f[2]
    if None in (total, avail) or not total:
        return "FAILED", f"unparsable memory values: {f}"
    pct = 100 * avail // total
    temps: list[float] = []
    for path in paths:
        rc, tout, _ = device.shell(f"cat {path}", timeout=10)
        t = _num(tout) if rc == 0 else None
        if t is None:
            return "FAILED", f"cannot read temperature from {path}: rc={rc} {tout.strip()[:100]!r}"
        temps.append(t / 1000)
    hot = [t for t in temps if t >= max_c]
    temp_txt = ", ".join(f"{t:.1f}C" for t in temps) or "no sensor configured"
    if hot or pct < 15:
        return "FAILED", f"temp={temp_txt} (max {max_c}), MemAvailable={pct}%"
    return "PASSED", f"temp={temp_txt}, MemAvailable={pct}%, CPUs online={online}"


def check_soak_stability(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Run under load for params.duration_s (default 300) with no reboot or kernel error.

    Starts params.stress_workers (default 2) busy loops, samples uptime/dmesg
    every 30s, then always kills the workers. Fails if the device reboots
    (uptime goes backwards), stops answering, or a kernel error signature appears.
    """
    duration = int((params or {}).get("duration_s", 300))
    workers = int((params or {}).get("stress_workers", 2))
    rc, out, _ = device.shell("cut -d' ' -f1 /proc/uptime", timeout=10)
    try:
        last_up = float(out.strip())
    except ValueError:
        return "FAILED", f"cannot read initial uptime: {out.strip()[:80]!r}"
    marker = "/data/local/tmp/soak_pids"
    device.shell(
        f"rm -f {marker}; for i in $(seq {workers}); do "
        f"(while :; do :; done) >/dev/null 2>&1 & echo $! >> {marker}; done",
        timeout=15,
    )
    try:
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            time.sleep(min(30, max(1, deadline - time.monotonic())))
            rc, out, _ = device.shell("cut -d' ' -f1 /proc/uptime", timeout=20)
            try:
                up = float(out.strip())
            except ValueError:
                return "FAILED", f"device stopped answering during soak (rc={rc}, out={out.strip()[:80]!r})"
            if up < last_up:
                return "FAILED", f"uptime went backwards ({last_up:.0f}s -> {up:.0f}s): device rebooted"
            last_up = up
    finally:
        device.shell(f"kill $(cat {marker}) 2>/dev/null; rm -f {marker}", timeout=15)
    status, comment = check_dmesg_kernel_health(device)
    if status != "PASSED":
        return "FAILED", f"after {duration}s soak: {comment}"
    return "PASSED", f"{duration}s soak with {workers} CPU worker(s): no reboot, {comment}"


def check_touchscreen_registered(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Touchscreen controller bound and registered as an input device (Axio2 layout).

    Unlike check_touchscreen_firmware (Axio4: fw_state under /sys/pkn_links/touchscreen),
    the Axio2 exposes /sys/pkn_links/main_touchscreen with name/fw_version/hw_version
    and no fw_state: pass when the node is readable with a firmware version and at
    least one touch input device is registered.

    params.sysfs (default /sys/pkn_links/main_touchscreen).
    """
    base = (params or {}).get("sysfs", "/sys/pkn_links/main_touchscreen")
    rc, out, _ = device.shell(f"cat {base}/name; cat {base}/fw_version; cat {base}/hw_version", timeout=15)
    p = out.split()
    if rc != 0 or len(p) < 3:
        return "FAILED", f"cannot read {base}: rc={rc} {out.strip()[:150]!r}"
    name, fw, hw = p[0], p[1], p[2]
    rc, n_input, _ = device.shell("getevent -p 2>/dev/null | grep -ci touch", timeout=15)
    n = _num(n_input)
    if not n:
        return "FAILED", f"touchscreen {name} (fw {fw}, hw {hw}) bound but no touch input device registered"
    return "PASSED", f"touchscreen {name}: fw {fw}, hw {hw}, {n} touch input device(s)"


def check_gpio_inputs_readable(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Every GPIO in params.gpios is exposed under /sys/pkn_links/gpio and reads 0 or 1.

    Read-only: nothing is written, so it is safe on a device wired to real
    peripherals. Default list is the Axio2 tray inputs.
    """
    gpios = (params or {}).get("gpios") or ["tray_in_1", "tray_in_2"]
    values, bad = [], []
    for name in gpios:
        rc, out, err = device.shell(f"cat /sys/pkn_links/gpio/{name}/value", timeout=10)
        v = out.strip()
        if rc == 0 and v in ("0", "1"):
            values.append(f"{name}={v}")
        else:
            bad.append(f"{name} (rc={rc} {v or err.strip()[:60]!r})")
    if bad:
        _rc, listing, _e = device.shell("ls /sys/pkn_links/gpio 2>&1", timeout=10)
        return "FAILED", (
            f"not readable as 0/1: {', '.join(bad)}; /sys/pkn_links/gpio contains: "
            f"{' '.join(listing.split()) or '(nothing)'}"
        )
    return "PASSED", "GPIO inputs readable: " + ", ".join(values)


# ─── Hardware / platform checks (ex-manual tests that need no human) ──


def check_audio_devices(device: Device, params: dict | None = None) -> tuple[str, str]:
    """An ALSA sound card is registered with a playback and a capture PCM.

    Covers the detection half of the manual "Sound" tests (the audible part needs
    a human). params.min_cards (default 1).
    """
    minimum = int((params or {}).get("min_cards", 1))
    rc, out, _ = device.shell("cat /proc/asound/cards; echo ==; ls /dev/snd", timeout=10)
    cards_txt, _, nodes_txt = out.partition("==")
    cards = [l.strip() for l in cards_txt.splitlines() if l.strip() and l.strip()[0].isdigit()]
    nodes = nodes_txt.split()
    playback = [n for n in nodes if n.startswith("pcm") and n.endswith("p")]
    capture = [n for n in nodes if n.startswith("pcm") and n.endswith("c")]
    if rc != 0 or len(cards) < minimum:
        return "FAILED", f"{len(cards)} ALSA card(s) (< {minimum}): {cards_txt.strip()[:120]!r}"
    if not playback:
        return "FAILED", f"card {cards[0]} registered but no PCM playback node in /dev/snd ({' '.join(nodes)})"
    if not capture:
        return "FAILED", f"card {cards[0]} registered but no PCM capture node in /dev/snd ({' '.join(nodes)})"
    return "PASSED", f"{len(cards)} sound card(s): {cards[0]}; playback {' '.join(playback)}, capture {' '.join(capture)}"


def check_backlight_sysfs(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Backlight sysfs node accepts a value and reads it back; the original is restored.

    params.node (default: first entry of /sys/class/backlight).
    """
    node = (params or {}).get("node")
    if not node:
        _rc, out, _ = device.shell("ls /sys/class/backlight", timeout=10)
        names = out.split()
        if not names:
            return "FAILED", "no backlight device under /sys/class/backlight"
        node = f"/sys/class/backlight/{names[0]}"
    rc, out, _ = device.shell(f"cat {node}/brightness; cat {node}/max_brightness", timeout=10)
    vals = [_num(x) for x in out.split()]
    if rc != 0 or len(vals) < 2 or None in vals[:2]:
        return "FAILED", f"cannot read {node}: rc={rc} {out.strip()[:100]!r}"
    before, maximum = vals[0], vals[1]
    target = maximum // 2 if before != maximum // 2 else maximum // 2 + 1
    device.shell(f"echo {target} > {node}/brightness", timeout=10)
    _rc, back, _ = device.shell(f"cat {node}/brightness", timeout=10)
    device.shell(f"echo {before} > {node}/brightness", timeout=10)
    got = _num(back)
    if got != target:
        return "FAILED", f"{node}: wrote {target} (max {maximum}), read back {back.strip()!r}"
    return "PASSED", f"{node}: write/read-back OK ({target}/{maximum}), restored {before}"


def check_rtc_write_readback(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Write the system time to the RTC (hwclock -w -u, UTC) and read it back from rtc0.

    Automatable half of the "Date & Time restoration" test (surviving a power
    cycle still needs a human). params.tolerance_s (default 2).
    """
    tol = int((params or {}).get("tolerance_s", 2))
    rc, out, err = device.shell("busybox hwclock -w -u; echo rc=$?", timeout=15)
    if "rc=0" not in out:
        return "FAILED", f"hwclock -w failed: {(out + err).strip()[:150]!r}"
    rc, out, _ = device.shell("cat /sys/class/rtc/rtc0/since_epoch; date +%s", timeout=10)
    vals = [_num(x) for x in out.split()]
    if rc != 0 or len(vals) < 2 or None in vals[:2]:
        return "FAILED", f"cannot read RTC after write: {out.strip()[:100]!r}"
    delta = abs(vals[0] - vals[1])
    if delta > tol:
        return "FAILED", f"RTC differs from system clock by {delta}s right after hwclock -w (> {tol}s)"
    return "PASSED", f"RTC written from system clock and read back within {delta}s"


def check_power_supply(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Every expected power_supply node is readable; battery capacity is 0-100.

    Read-only (a real power-failure test stays manual). params.expected
    (default ["battery"]).
    """
    expected = (params or {}).get("expected") or ["battery"]
    problems, notes = [], []
    for name in expected:
        base = f"/sys/class/power_supply/{name}"
        rc, out, _ = device.shell(f"cat {base}/type", timeout=10)
        if rc != 0 or not out.strip():
            problems.append(f"{name}: not exposed")
            continue
        kind = out.strip()
        if kind == "Battery":
            _rc, cap, _e = device.shell(f"cat {base}/capacity; cat {base}/status", timeout=10)
            parts = cap.split()
            c = _num(parts[0]) if parts else None
            if c is None or not 0 <= c <= 100:
                problems.append(f"{name}: capacity {cap.strip()[:40]!r} not in 0-100")
                continue
            notes.append(f"{name}: {c}% {parts[1] if len(parts) > 1 else ''}".strip())
        else:
            notes.append(f"{name}: {kind}")
    if problems:
        return "FAILED", "; ".join(problems)
    return "PASSED", "; ".join(notes)


def check_leds_sysfs(device: Device, params: dict | None = None) -> tuple[str, str]:
    """LED class devices are exposed and each brightness/max_brightness is readable.

    Read-only: colors and blinking still need an observer. params.min_count (default 1)
    and params.required (optional list of LED names that must exist).
    """
    p = params or {}
    rc, out, _ = device.shell("ls /sys/class/leds", timeout=10)
    leds = out.split()
    if rc != 0 or len(leds) < int(p.get("min_count", 1)):
        return "FAILED", f"{len(leds)} LED(s) under /sys/class/leds (< {p.get('min_count', 1)})"
    missing = [n for n in p.get("required", []) if n not in leds]
    if missing:
        return "FAILED", f"missing LED(s): {', '.join(missing)}"
    _rc, bad, _e = device.shell(
        'for l in /sys/class/leds/*; do cat "$l/brightness" "$l/max_brightness" >/dev/null 2>&1 || echo "$l"; done',
        timeout=20,
    )
    unreadable = [b.strip() for b in bad.splitlines() if b.strip()]
    if unreadable:
        return "FAILED", f"{len(unreadable)} LED(s) unreadable: {', '.join(unreadable[:5])}"
    return "PASSED", f"{len(leds)} LED(s) exposed and readable"


def check_processes_running(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Every process in params.processes appears in `ps` (substring match)."""
    wanted = (params or {}).get("processes") or []
    rc, out, _ = device.shell("ps", timeout=20)
    if rc != 0 or not out.strip():
        return "FAILED", f"`ps` failed: rc={rc}"
    missing = [w for w in wanted if w not in out]
    if missing:
        return "FAILED", f"not running: {', '.join(missing)}"
    return "PASSED", f"{len(wanted)} expected process(es) running"


def check_dmesg_contains(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Each string in params.patterns appears in dmesg or /dev/pkn_bootlog (driver probed).

    Patterns are plain strings (grep -F). Used to prove a driver bound to its hardware.
    """
    patterns = (params or {}).get("patterns") or []
    missing = []
    for pat in patterns:
        quoted = pat.replace("'", "'\\''")
        _rc, out, _ = device.shell(
            f"(dmesg; cat /dev/pkn_bootlog 2>/dev/null) | grep -F -m1 '{quoted}'", timeout=20
        )
        if not out.strip():
            missing.append(pat)
    if missing:
        return "FAILED", f"not found in dmesg/bootlog: {', '.join(missing)}"
    return "PASSED", f"{len(patterns)} driver probe line(s) found: {', '.join(patterns)}"


def check_contactless_reader(device: AndroidDevice, params: dict | None = None) -> tuple[str, str]:
    """Contactless reader driver probed (params.probe, default "Found clrc663") and the
    Parkeon API reports the contactless stack (GET /state/contactless)."""
    probe = (params or {}).get("probe", "Found clrc663")
    status, comment = check_dmesg_contains(device, {"patterns": [probe]})
    if status != "PASSED":
        return status, comment
    rc, body = device.api_get("/state/contactless")
    if not (200 <= rc < 300):
        return "FAILED", f"GET /state/contactless returned HTTP {rc}: {body[:150]}"
    try:
        stack = json.loads(body).get("contactless", {}).get("versions", {}).get("tpl")
    except ValueError:
        return "FAILED", f"/state/contactless is not JSON: {body[:150]!r}"
    if not stack:
        return "FAILED", f"/state/contactless has no contactless.versions.tpl: {body[:150]!r}"
    return "PASSED", f"reader probed ({probe!r}), contactless stack {stack}"


def check_api_alarms(device: AndroidDevice, params: dict | None = None) -> tuple[str, str]:
    """GET /state: no active alarm under the `alarms` tree (empty objects = healthy)."""
    rc, body = device.api_get("/state")
    if not (200 <= rc < 300):
        return "FAILED", f"GET /state returned HTTP {rc}: {body[:150]}"
    try:
        alarms = json.loads(body).get("alarms")
    except ValueError:
        return "FAILED", f"/state is not JSON: {body[:150]!r}"
    if alarms is None:
        return "FAILED", "/state has no `alarms` tree"
    active: list[str] = []

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else k)
        else:
            active.append(f"{path}={node}")

    walk(alarms, "")
    if active:
        return "FAILED", f"{len(active)} active alarm(s): {'; '.join(active[:5])}"
    return "PASSED", "no active alarm in /state"


def check_storage_partitions(device: Device, params: dict | None = None) -> tuple[str, str]:
    """Expected flash partitions exist: params.mtd (names in /proc/mtd) and
    params.block (names in /proc/partitions)."""
    p = params or {}
    rc, out, _ = device.shell("cat /proc/mtd; echo ==; cat /proc/partitions", timeout=10)
    mtd_txt, _, blk_txt = out.partition("==")
    missing = [f'mtd "{n}"' for n in p.get("mtd", []) if f'"{n}"' not in mtd_txt]
    blocks = {l.split()[-1] for l in blk_txt.splitlines() if l.split()}
    missing += [f"block {n}" for n in p.get("block", []) if n not in blocks]
    if rc != 0 or missing:
        return "FAILED", f"missing: {', '.join(missing) or 'cannot read /proc'}"
    return "PASSED", f"{len(p.get('mtd', []))} MTD and {len(p.get('block', []))} block partition(s) present"


# ─── Registry ─────────────────────────────────────────────────────────


CHECKS: dict[str, Callable[..., tuple[str, str]]] = {
    "check_dmesg_kernel_health": check_dmesg_kernel_health,
    "check_rtc_system_clock": check_rtc_system_clock,
    "check_emmc_health": check_emmc_health,
    "check_storage_rw": check_storage_rw,
    "check_ethernet_link": check_ethernet_link,
    "check_usb_enumeration": check_usb_enumeration,
    "check_serial_nodes": check_serial_nodes,
    "check_touchscreen_firmware": check_touchscreen_firmware,
    "check_touchscreen_registered": check_touchscreen_registered,
    "check_audio_devices": check_audio_devices,
    "check_backlight_sysfs": check_backlight_sysfs,
    "check_rtc_write_readback": check_rtc_write_readback,
    "check_power_supply": check_power_supply,
    "check_leds_sysfs": check_leds_sysfs,
    "check_processes_running": check_processes_running,
    "check_dmesg_contains": check_dmesg_contains,
    "check_contactless_reader": check_contactless_reader,
    "check_api_alarms": check_api_alarms,
    "check_storage_partitions": check_storage_partitions,
    "check_gpio_inputs_readable": check_gpio_inputs_readable,
    "check_soc_health": check_soc_health,
    "check_soak_stability": check_soak_stability,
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
    "check_software_update": check_software_update,
    "check_gpio_read_write": check_gpio_read_write,
    "check_gpio_xin_exposed": check_gpio_xin_exposed,
    "check_bootlog_present": check_bootlog_present,
    "check_serial_symlinks": check_serial_symlinks,
    "check_network_interfaces": check_network_interfaces,
    "check_dallas_eeprom_read": check_dallas_eeprom_read,
    "check_usb_plugin": check_usb_plugin,
}


# Checks that work on more than the default ("android",). Only list a check here
# if it sticks to the transport-neutral Device surface (ping/shell/push/pull).
CHECK_KINDS: dict[str, tuple[str, ...]] = {
    "check_ping": ("android", "linux"),
    # Portable: only use device.shell() on paths shared by both OSes.
    "check_kernel_version": ("android", "linux"),
    "check_gpio_ign": ("android", "linux"),
    "check_gpio_xout_rw": ("android", "linux"),
    # Linux BSP checks (TOTEX-35xxx / 37318)
    "check_gpio_read_write": ("linux",),
    "check_gpio_xin_exposed": ("linux",),
    "check_bootlog_present": ("linux",),
    "check_serial_symlinks": ("android", "linux"),
    "check_network_interfaces": ("linux",),
    "check_dallas_eeprom_read": ("android", "linux"),
    "check_usb_plugin": ("linux",),
}


def check_kinds(name: str) -> tuple[str, ...]:
    """Device kinds a check supports (Android-only unless declared otherwise)."""
    return CHECK_KINDS.get(name, ("android",))


def test_supports(test: dict, kind: str) -> bool:
    """Can this catalog test run on a device of this kind?

    Manual tests are kind-agnostic (a human performs them). Auto tests depend on
    the kinds their check supports. An unknown check name stays visible so the
    runner can report it instead of silently hiding the test.
    """
    if test.get("type") != "auto":
        return True
    name = test.get("check")
    if name not in CHECKS:
        return True
    return kind in check_kinds(name)


def run_check(name: str, device: Device, params: dict | None = None) -> tuple[str, str]:
    """Look up a check by name and run it, catching exceptions.

    Params (optional) is a dict from the catalog entry — passed to checks that
    accept a second argument. Checks that only take `device` ignore params.
    """
    import inspect
    fn = CHECKS.get(name)
    if fn is None:
        return "FAILED", f"unknown check {name!r} (available: {sorted(CHECKS)})"
    if device.kind not in check_kinds(name):
        return "TODO", (
            f"check {name!r} does not support {device.kind or 'this'} devices "
            f"(supports: {', '.join(check_kinds(name))})"
        )
    try:
        n_params = len(inspect.signature(fn).parameters)
        if n_params > 1:
            return fn(device, params)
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
