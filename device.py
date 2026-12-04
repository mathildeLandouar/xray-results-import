#!/usr/bin/env python3
"""Device abstraction for Parkeon Axio (Android) and Linux equipment.

Both device kinds share the `Device` base (label, host, ping) and the same
transport-neutral surface: `shell(cmd)`, `push(local, remote)`,
`pull(remote, local)`, `ensure_connected()`. Checks that only use that surface
work on either kind; transport-specific checks use `adb_*`/`api_*` (Android)
or `ssh_*` (Linux) directly.

An `AndroidDevice` knows how to:
  - speak ADB to a host:port (after `adb connect`)
  - call the Parkeon HTTP API on port 8200
  - ping itself from the local machine

A `LinuxDevice` speaks SSH/SCP by shelling out to the system `ssh`/`scp`
binaries (key-based auth only — BatchMode, no password prompt).

All methods are non-raising: they return tuples (success, output) or
(returncode, stdout, stderr) so callers can compose verdicts.

Stdlib only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, ClassVar, NamedTuple


class ConnCheck(NamedTuple):
    """Outcome of a pre-flight connection check.

    code: "ok", or a short failure category the GUI can react to
          (Linux: unreachable, ssh_missing, key_missing, auth, hostkey, refused,
           timeout, noroute, resolve, error; Android: error).
    hint: how to fix it, in plain language ("" when there is nothing to add).
    """
    ok: bool
    code: str
    message: str
    hint: str = ""


def classify_ssh_failure(rc: int, err: str) -> str:
    """Map an ssh failure (exit code + stderr) to a ConnCheck code."""
    e = err.lower()
    if rc == 127:
        return "ssh_missing"
    if "host key verification failed" in e or "identification has changed" in e:
        return "hostkey"
    if "permission denied" in e or "too many authentication failures" in e:
        return "auth"
    if "connection refused" in e:
        return "refused"
    if rc == 124 or "timed out" in e:
        return "timeout"
    if "no route to host" in e or "network is unreachable" in e:
        return "noroute"
    if "could not resolve hostname" in e:
        return "resolve"
    return "error"


@dataclass
class Device:
    """Common base: identity + reachability. Subclasses add a transport."""
    label: str
    host: str

    # Device kind, matches the catalog `type` field. Checks declare which kinds
    # they support (see device_checks.CHECK_KINDS).
    kind: ClassVar[str] = ""

    # UI hook for hybrid checks (a tester performs a physical action mid-check).
    # Set by the GUI / CLI: prompter(message) -> True (done) / False (declined).
    prompter = None

    def ask_human(self, message: str) -> bool | None:
        """Ask the tester to do something. True: done, False: declined,
        None: nobody is available to ask (no prompter installed)."""
        if self.prompter is None:
            return None
        return bool(self.prompter(message))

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

    # Transport-neutral surface — implemented by subclasses.
    def shell(self, cmd: str, timeout: int = 30) -> tuple[int, str, str]:
        raise NotImplementedError

    def push(self, local: str, remote: str, timeout: int = 60) -> tuple[int, str, str]:
        raise NotImplementedError

    def pull(self, remote: str, local: str, timeout: int = 60) -> tuple[int, str, str]:
        raise NotImplementedError

    def ensure_connected(self) -> tuple[bool, str]:
        raise NotImplementedError

    def check_connection(self) -> ConnCheck:
        """Structured variant of ensure_connected (subclasses may add hints)."""
        ok, msg = self.ensure_connected()
        return ConnCheck(ok, "ok" if ok else "error", msg)


@dataclass
class AndroidDevice(Device):
    kind: ClassVar[str] = "android"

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

    # Transport-neutral aliases (see Device)
    def shell(self, cmd: str, timeout: int = 30) -> tuple[int, str, str]:
        return self.adb_shell(cmd, timeout=timeout)

    def push(self, local: str, remote: str, timeout: int = 60) -> tuple[int, str, str]:
        return self.adb_push(local, remote, timeout=timeout)

    def pull(self, remote: str, local: str, timeout: int = 60) -> tuple[int, str, str]:
        return self.adb_pull(remote, local, timeout=timeout)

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


@dataclass
class LinuxDevice(Device):
    """Linux equipment reached over SSH (key auth, non-interactive)."""
    kind: ClassVar[str] = "linux"

    model: str = "generic"
    ssh_port: int = 22
    ssh_user: str = "root"
    ssh_key: str = ""              # path to a private key; empty = ssh defaults/agent

    ssh_bin: str = field(default="ssh", repr=False)
    scp_bin: str = field(default="scp", repr=False)

    @property
    def ssh_target(self) -> str:
        return f"{self.ssh_user}@{self.host}"

    def _opts(self, port_flag: str) -> list[str]:
        opts = [
            port_flag, str(self.ssh_port),
            "-o", "BatchMode=yes",              # never prompt for a password
            "-o", "ConnectTimeout=5",
            "-o", "StrictHostKeyChecking=accept-new",
        ]
        if self.ssh_key:
            opts += ["-i", self.ssh_key, "-o", "IdentitiesOnly=yes"]
        return opts

    def is_ssh_available(self) -> bool:
        return shutil.which(self.ssh_bin) is not None and shutil.which(self.scp_bin) is not None

    def _run(self, argv: list[str], timeout: int) -> tuple[int, str, str]:
        if not self.is_ssh_available():
            return 127, "", f"ssh/scp not in PATH (looked for {self.ssh_bin!r}, {self.scp_bin!r})"
        try:
            # errors="replace": device output may hold binary (eeprom dumps, logs).
            r = subprocess.run(
                argv, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout
            )
        except subprocess.TimeoutExpired:
            return 124, "", f"{argv[0]}: timeout after {timeout}s"
        except Exception as e:
            return 1, "", f"{argv[0]}: {e}"
        return r.returncode, r.stdout, r.stderr

    # ─── SSH ───

    def ssh_shell(self, cmd: str, timeout: int = 30) -> tuple[int, str, str]:
        """Run a command on the device. Returns (rc, stdout, stderr).

        rc is the remote command's exit status; 255 means ssh itself failed
        (connection refused, auth rejected, host key problem...).
        """
        return self._run(
            [self.ssh_bin, *self._opts("-p"), self.ssh_target, cmd], timeout
        )

    def ssh_push(self, local: str, remote: str, timeout: int = 60) -> tuple[int, str, str]:
        return self._run(
            [self.scp_bin, *self._opts("-P"), local, f"{self.ssh_target}:{remote}"], timeout
        )

    def ssh_pull(self, remote: str, local: str, timeout: int = 60) -> tuple[int, str, str]:
        return self._run(
            [self.scp_bin, *self._opts("-P"), f"{self.ssh_target}:{remote}", local], timeout
        )

    # Transport-neutral aliases (see Device)
    def shell(self, cmd: str, timeout: int = 30) -> tuple[int, str, str]:
        return self.ssh_shell(cmd, timeout=timeout)

    def push(self, local: str, remote: str, timeout: int = 60) -> tuple[int, str, str]:
        return self.ssh_push(local, remote, timeout=timeout)

    def pull(self, remote: str, local: str, timeout: int = 60) -> tuple[int, str, str]:
        return self.ssh_pull(remote, local, timeout=timeout)

    def is_ssh_connected(self, timeout: int = 8) -> tuple[bool, str]:
        rc, _out, err = self.ssh_shell("true", timeout=timeout)
        return rc == 0, err.strip()

    def _has_default_key(self) -> bool:
        ssh_dir = os.path.expanduser("~/.ssh")
        try:
            return any(n.startswith("id_") and n.endswith(".pub") for n in os.listdir(ssh_dir))
        except OSError:
            return False

    def _copy_id_command(self) -> str:
        cmd = "ssh-copy-id"
        if self.ssh_key:
            cmd += f" -i {self.ssh_key}.pub"
        if self.ssh_port != 22:
            cmd += f" -p {self.ssh_port}"
        return f"{cmd} {self.ssh_target}"

    def _hint_for(self, code: str) -> str:
        t, port = self.ssh_target, self.ssh_port
        if code == "auth":
            steps = ""
            if not self.ssh_key and not self._has_default_key():
                steps = "1. Crée une clé (une seule fois) :  ssh-keygen -t ed25519\n2. "
            return (
                "Le device demande un mot de passe et aucune de tes clés SSH n'y est autorisée. "
                "L'outil ne saisit jamais de mot de passe : il faut installer ta clé sur le device "
                "(une seule fois, dans un terminal) :\n\n"
                f"{steps}  {self._copy_id_command()}\n\n"
                "Le mot de passe sera demandé cette fois-là uniquement. "
                "Si le device a été reflashé, la clé a pu être perdue : relance la commande."
            )
        if code == "hostkey":
            return (
                "La clé d'hôte SSH de ce device a changé (device reflashé ou IP réattribuée ?). "
                f"Supprime l'ancienne entrée puis réessaie :\n\n  ssh-keygen -R {self.host}"
            )
        if code == "refused":
            return (
                f"Le port {port} refuse la connexion : le serveur SSH n'est pas démarré sur le "
                "device, ou le port n'est pas le bon (Options SSH)."
            )
        if code == "timeout":
            return f"Aucune réponse du port {port} dans le délai imparti. Vérifie l'IP, le câble et le réseau."
        if code == "noroute":
            return "Pas de route vers le device : vérifie l'IP, le câble et que tu es sur le même réseau."
        if code == "resolve":
            if not self.host:
                return "Aucune IP saisie : renseigne l'adresse du device."
            return f"Adresse invalide ou introuvable : {self.host!r}."
        if code == "ssh_missing":
            return "Installe le client SSH :  sudo apt install openssh-client"
        if code == "key_missing":
            return f"Le fichier de clé indiqué n'existe pas : {self.ssh_key}. Corrige-le dans Options SSH."
        return ""

    def check_connection(self) -> ConnCheck:
        """Ping + a no-op SSH command, with a diagnosis when it fails."""
        if not self.host:
            return ConnCheck(False, "resolve", "no IP address set", self._hint_for("resolve"))
        if not self.is_ssh_available():
            return ConnCheck(False, "ssh_missing", "ssh/scp not found in PATH", self._hint_for("ssh_missing"))
        if self.ssh_key and not os.path.exists(self.ssh_key):
            return ConnCheck(False, "key_missing", f"ssh key not found: {self.ssh_key}", self._hint_for("key_missing"))
        ping_ok, ping_msg = self.ping()
        if not ping_ok:
            last = ping_msg.splitlines()[-1] if ping_msg else ""
            return ConnCheck(
                False, "unreachable", f"device not pingable at {self.host}: {last}",
                "Le device ne répond pas au ping : vérifie l'IP, l'alimentation et le réseau.",
            )
        rc, _out, err = self.ssh_shell("true", timeout=8)
        if rc == 0:
            return ConnCheck(True, "ok", f"ssh connected: {self.ssh_target}:{self.ssh_port}")
        code = classify_ssh_failure(rc, err)
        detail = next(
            (l for l in reversed(err.strip().splitlines()) if l and not l.startswith("Warning:")), ""
        )
        return ConnCheck(
            False, code, f"ssh to {self.ssh_target}:{self.ssh_port} failed: {detail or 'no output'}",
            self._hint_for(code),
        )

    def ensure_connected(self) -> tuple[bool, str]:
        """Ping + a no-op SSH command. Returns (ok, message incl. hint)."""
        r = self.check_connection()
        return r.ok, r.message + (f"\n{r.hint}" if r.hint and not r.ok else "")


# ─── Factory ────────────────────────────────────────────────────────────


def device_from_catalog_entry(key: str, entry: dict) -> Device:
    """Build the right Device subclass from a catalog `devices[<key>]` entry."""
    dtype = entry.get("type", "android")
    if dtype == "android":
        return AndroidDevice(
            label=entry.get("label", key),
            host=entry["host"],
            model=entry.get("model", "generic"),
            adb_port=int(entry.get("adb_port", 5555)),
            api_port=int(entry.get("api_port", 8200)),
        )
    if dtype == "linux":
        return LinuxDevice(
            label=entry.get("label", key),
            host=entry["host"],
            model=entry.get("model", "generic"),
            ssh_port=int(entry.get("ssh_port", 22)),
            ssh_user=entry.get("ssh_user", "root"),
            ssh_key=os.path.expanduser(entry.get("ssh_key", "")),
        )
    raise ValueError(f"unknown device type {dtype!r} (expected 'android' or 'linux')")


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
