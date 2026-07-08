#!/usr/bin/env python3
"""Device abstraction for Parkeon Axio (Android) and future Linux equipment.

An `AndroidDevice` knows how to:
  - speak ADB to a host:port (after `adb connect`)
  - call the Parkeon HTTP API on port 8200
  - ping itself from the local machine

All methods are non-raising: they return tuples (success, output) or
(returncode, stdout, stderr) so callers can compose verdicts.

Stdlib only.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any


@dataclass
class AndroidDevice:
    label: str
    host: str
    model: str = "generic"        # "axio4", "axio2", or "generic"
    adb_port: int = 5555
    api_port: int = 8200

    # Optional override of the adb binary path (defaults to "adb" in PATH).
    adb_bin: str = field(default="adb", repr=False)

    # ─── Properties ───

    @property
    def adb_target(self) -> str:
        return f"{self.host}:{self.adb_port}"

    @property
    def api_base(self) -> str:
        return f"http://{self.host}:{self.api_port}"

    # ─── Reachability ───

    def ping(self, count: int = 2, deadline: int = 3) -> tuple[bool, str]:
        """Ping the device from this machine. Returns (ok, raw output)."""
        try:
            r = subprocess.run(
                ["ping", "-c", str(count), "-w", str(deadline), self.host],
                capture_output=True, text=True, timeout=deadline + 2,
            )
        except subprocess.TimeoutExpired:
            return False, f"ping timeout after {deadline + 2}s"
        except FileNotFoundError:
            return False, "ping binary not found"
        return r.returncode == 0, (r.stdout + r.stderr).strip()

    def is_adb_available(self) -> bool:
        return shutil.which(self.adb_bin) is not None

    # ─── ADB ───

    def adb(self, *args: str, timeout: int = 30) -> tuple[int, str, str]:
        """Run `adb <args>` (no -s prefix). Returns (rc, stdout, stderr)."""
        if not self.is_adb_available():
            return 127, "", f"adb not in PATH (looked for {self.adb_bin!r})"
        try:
            r = subprocess.run(
                [self.adb_bin, *args],
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return 124, "", f"adb {' '.join(args)}: timeout after {timeout}s"
        except Exception as e:
            return 1, "", f"adb {' '.join(args)}: {e}"
        return r.returncode, r.stdout, r.stderr

    def adb_targeted(self, *args: str, timeout: int = 30) -> tuple[int, str, str]:
        """Run `adb -s host:port <args>`. Equivalent for a specific device."""
        return self.adb("-s", self.adb_target, *args, timeout=timeout)

    def adb_connect(self, timeout: int = 10) -> tuple[bool, str]:
        """Connect over the network. Idempotent. Returns (ok, message)."""
        rc, out, err = self.adb("connect", self.adb_target, timeout=timeout)
        msg = (out + err).strip()
        # `adb connect` returns 0 even on failure in some adb versions; check
        # the message for "connected" or "already connected".
        ok = rc == 0 and ("connected to" in msg.lower() or "already connected" in msg.lower())
        return ok, msg

    def adb_disconnect(self, timeout: int = 5) -> tuple[bool, str]:
        rc, out, err = self.adb("disconnect", self.adb_target, timeout=timeout)
        return rc == 0, (out + err).strip()

    def is_adb_connected(self, timeout: int = 5) -> bool:
        rc, out, _ = self.adb("devices", timeout=timeout)
        if rc != 0:
            return False
        for line in out.splitlines():
            line = line.strip()
            if line.startswith(self.adb_target) and "device" in line.split()[-1:]:
                return True
        return False

    def adb_shell(self, cmd: str, timeout: int = 30) -> tuple[int, str, str]:
        """Run a shell command on the device. Returns (rc, stdout, stderr)."""
        return self.adb_targeted("shell", cmd, timeout=timeout)

    def adb_pull(self, remote: str, local: str, timeout: int = 60) -> tuple[int, str, str]:
        return self.adb_targeted("pull", remote, local, timeout=timeout)

    def adb_push(self, local: str, remote: str, timeout: int = 60) -> tuple[int, str, str]:
        return self.adb_targeted("push", local, remote, timeout=timeout)

    # ─── HTTP API (port 8200 on Parkeon devices) ───

    def _http(
        self, method: str, path: str, body: bytes | None = None, timeout: int = 10
    ) -> tuple[int, str]:
        url = f"{self.api_base}{path if path.startswith('/') else '/' + path}"
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except urllib.error.URLError as e:
            return 0, f"network: {e.reason}"
        except Exception as e:
            return 0, f"error: {e}"

    def api_get(self, path: str, timeout: int = 10) -> tuple[int, str]:
        return self._http("GET", path, timeout=timeout)

    def api_post(self, path: str, json_body: Any, timeout: int = 10) -> tuple[int, str]:
        body = json.dumps(json_body).encode("utf-8")
        return self._http("POST", path, body=body, timeout=timeout)

    # ─── Composite helpers ───

    def ensure_connected(self) -> tuple[bool, str]:
        """Run a ping check + ensure ADB is connected. Returns (ok, message)."""
        ping_ok, ping_msg = self.ping()
        if not ping_ok:
            return False, f"device not pingable at {self.host}: {ping_msg.splitlines()[-1] if ping_msg else ''}"
        if self.is_adb_connected():
            return True, f"already connected to {self.adb_target}"
        ok, msg = self.adb_connect()
        if not ok:
            return False, f"adb connect failed: {msg}"
        return True, f"adb connected: {msg}"


# ─── Factory ────────────────────────────────────────────────────────────


def device_from_catalog_entry(key: str, entry: dict) -> AndroidDevice:
    """Build an AndroidDevice from a catalog `devices[<key>]` entry."""
    dtype = entry.get("type", "android")
    if dtype != "android":
        raise NotImplementedError(
            f"device type {dtype!r} not yet supported (only 'android' for now)"
        )
    return AndroidDevice(
        label=entry.get("label", key),
        host=entry["host"],
        model=entry.get("model", "generic"),
        adb_port=int(entry.get("adb_port", 5555)),
        api_port=int(entry.get("api_port", 8200)),
    )


if __name__ == "__main__":
    # Quick smoke test if invoked directly: dev = device.py <ip>
    import sys
    if len(sys.argv) != 2:
        sys.exit("usage: python3 device.py <ip>")
    d = AndroidDevice(label="cli-test", host=sys.argv[1])
    print(f"Device: {d.label} @ {d.host}")
    ok, msg = d.ping()
    print(f"  ping: {'OK' if ok else 'FAIL'} — {msg.splitlines()[-1] if msg else ''}")
    ok, msg = d.adb_connect()
    print(f"  adb connect: {'OK' if ok else 'FAIL'} — {msg}")
    rc, out, err = d.adb_shell("getprop ro.build.product")
    print(f"  ro.build.product: rc={rc} out={out.strip()!r}")
