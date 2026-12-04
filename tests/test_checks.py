"""Offline tests for device.py / device_checks.py — no real device needed.

Devices are simulated by overriding `shell()` (checks only use that surface),
so the verdict logic and the catalog wiring can be verified without hardware.

Run:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import http.server
import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import device_checks as dc  # noqa: E402
from device import (  # noqa: E402
    AndroidDevice,
    LinuxDevice,
    classify_ssh_failure,
    device_from_catalog_entry,
)


class FakeLinux(LinuxDevice):
    """LinuxDevice whose shell() answers from a {command-prefix: reply} table.

    A reply is a string (rc 0, that stdout) or an (rc, stdout, stderr) tuple.
    Longer prefixes win; unmatched commands fail with rc 1.
    """

    def __init__(self, table: dict | None = None, host: str = "127.0.0.1"):
        super().__init__(label="fake", host=host)
        self.table = table or {}
        self.calls: list[str] = []

    def shell(self, cmd, timeout=30):
        self.calls.append(cmd)
        for prefix in sorted(self.table, key=len, reverse=True):
            if cmd.startswith(prefix):
                r = self.table[prefix]
                return r if isinstance(r, tuple) else (0, r, "")
        return 1, "", f"unmatched: {cmd}"


class KernelTests(unittest.TestCase):
    OK = {
        "uname -a": "Linux arrive-device 5.15.71 #1 SMP aarch64 GNU/Linux\n",
        "uname -r": "5.15.71-arrive\n",
    }

    def test_plain(self):
        self.assertEqual(dc.run_check("check_kernel_version", FakeLinux(self.OK))[0], "PASSED")

    def test_expected_match_and_mismatch(self):
        d = FakeLinux(self.OK)
        self.assertEqual(dc.run_check("check_kernel_version", d, {"expected_kernel": "5.15.71"})[0], "PASSED")
        self.assertEqual(dc.run_check("check_kernel_version", d, {"expected_kernel": "6.1"})[0], "FAILED")

    def test_not_linux(self):
        self.assertEqual(dc.run_check("check_kernel_version", FakeLinux({"uname -a": "Darwin x\n"}))[0], "FAILED")

    def test_still_works_on_android(self):
        class A(AndroidDevice):
            def adb_shell(self, cmd, timeout=30):
                return 0, "Linux localhost 4.9 #1 aarch64\n", ""
        self.assertEqual(dc.run_check("check_kernel_version", A(label="a", host="x"))[0], "PASSED")


class GpioDevice(LinuxDevice):
    """Stateful xout_1; stuck=True ignores writes (broken GPIO)."""

    def __init__(self, stuck=False):
        super().__init__(label="g", host="127.0.0.1")
        self.value, self.stuck, self.writes = "0", stuck, []

    def shell(self, cmd, timeout=30):
        if cmd == "cat /sys/pkn_links/gpio/ign/value":
            return 0, "1\n", ""
        if cmd == "cat /sys/pkn_links/gpio/xout_1/value":
            return 0, self.value + "\n", ""
        if cmd.startswith("echo "):
            v = cmd.split()[1]
            self.writes.append(v)
            if not self.stuck:
                self.value = v
            return 0, "", ""
        return 1, "", cmd


class GpioTests(unittest.TestCase):
    def test_roundtrip_passes_and_restores(self):
        d = GpioDevice()
        self.assertEqual(dc.run_check("check_gpio_read_write", d)[0], "PASSED")
        self.assertEqual(d.writes, ["1", "0"])  # wrote 1, then restored the original 0
        self.assertEqual(d.value, "0")

    def test_stuck_gpio_fails(self):
        self.assertEqual(dc.run_check("check_gpio_read_write", GpioDevice(stuck=True))[0], "FAILED")

    def test_xin_exposed(self):
        ok = FakeLinux({"cat /sys/pkn_links/gpio/xin_1/value": "0\n"})
        self.assertEqual(dc.run_check("check_gpio_xin_exposed", ok)[0], "PASSED")

    def test_xin_missing_lists_directory(self):
        d = FakeLinux({
            "cat /sys/pkn_links/gpio/xin_1/value": (1, "", "No such file"),
            "ls /sys/pkn_links/gpio": "ign\nxout_1\n",
        })
        status, comment = dc.run_check("check_gpio_xin_exposed", d)
        self.assertEqual(status, "FAILED")
        self.assertIn("ign xout_1", comment)

    def test_xin_gpio_param(self):
        d = FakeLinux({"cat /sys/pkn_links/gpio/ign/value": "1\n"})
        self.assertEqual(dc.run_check("check_gpio_xin_exposed", d, {"gpio": "ign"})[0], "PASSED")


class BootlogAndSymlinkTests(unittest.TestCase):
    def test_bootlog(self):
        good = FakeLinux({"cat /dev/pkn_bootlog": "".join(f"[ {i}.0] x\n" for i in range(20))})
        self.assertEqual(dc.run_check("check_bootlog_present", good)[0], "PASSED")
        self.assertEqual(dc.run_check("check_bootlog_present", FakeLinux({"cat /dev/pkn_bootlog": "\n"}))[0], "FAILED")
        self.assertEqual(
            dc.run_check("check_bootlog_present", FakeLinux({"cat /dev/pkn_bootlog": (1, "", "No such device")}))[0],
            "FAILED",
        )

    def test_symlinks(self):
        base = {"ls /dev/pkn_links/serial": "console\ngps\nmodem_at\n", "for f in": ""}
        self.assertEqual(dc.run_check("check_serial_symlinks", FakeLinux(base))[0], "PASSED")
        status, comment = dc.run_check("check_serial_symlinks", FakeLinux(base), {"expected": ["console", "barcode"]})
        self.assertEqual(status, "FAILED")
        self.assertIn("missing: barcode", comment)
        status, comment = dc.run_check(
            "check_serial_symlinks", FakeLinux({**base, "for f in": "/dev/pkn_links/serial/gps\n"})
        )
        self.assertEqual(status, "FAILED")
        self.assertIn("dangling", comment)
        self.assertEqual(
            dc.run_check("check_serial_symlinks", FakeLinux({"ls /dev/pkn_links/serial": (2, "", "nope")}))[0],
            "FAILED",
        )


class _Maintenance(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/maintenance/login" else 404)
        self.end_headers()

    def log_message(self, *a):
        pass


class NetworkTests(unittest.TestCase):
    LINE = "2: eth0    inet 10.42.0.118/24 brd 10.42.0.255 scope global eth0\n"

    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), _Maintenance)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def dev(self, ip=LINE, ping=(0, "", "")):
        return FakeLinux({"ip -o -4 addr show": ip, "ping -c 2": ping})

    def run_net(self, dev, **params):
        return dc.run_check("check_network_interfaces", dev, {"maintenance_port": self.port, **params})

    def test_all_good(self):
        self.assertEqual(self.run_net(self.dev())[0], "PASSED")

    def test_no_ip(self):
        status, comment = self.run_net(self.dev(ip=""))
        self.assertEqual(status, "FAILED")
        self.assertIn("no global IPv4", comment)

    def test_no_internet(self):
        status, comment = self.run_net(self.dev(ping=(1, "", "")))
        self.assertEqual(status, "FAILED")
        self.assertIn("cannot ping", comment)

    def test_maintenance_unreachable(self):
        status, comment = dc.run_check("check_network_interfaces", self.dev(), {"maintenance_port": 1})
        self.assertEqual(status, "FAILED")
        self.assertIn("unreachable", comment)


class DallasTests(unittest.TestCase):
    def test_read(self):
        ok = FakeLinux({"ls -d /sys/bus/w1": "/sys/bus/w1/devices/23-0000abc/eeprom\n", "od -An": " 41 42 43\n"})
        self.assertEqual(dc.run_check("check_dallas_eeprom_read", ok)[0], "PASSED")
        self.assertEqual(dc.run_check("check_dallas_eeprom_read", FakeLinux({"ls -d /sys/bus/w1": ""}))[0], "FAILED")


class UsbDevice(LinuxDevice):
    """lsusb/lsblk answers change once the 'tester' has plugged something in."""

    def __init__(self, plug_adds_usb=True, plug_adds_disk=False, prompter=None):
        super().__init__(label="u", host="127.0.0.1")
        self.plugged = False
        self.usb, self.disk = plug_adds_usb, plug_adds_disk
        if prompter == "ok":
            self.prompter = self._ok
        elif prompter == "decline":
            self.prompter = lambda m: False

    def _ok(self, message):
        self.plugged = True
        return True

    def shell(self, cmd, timeout=30):
        if cmd == "lsusb":
            out = "Bus 002 Device 001: ID 1d6b:0002 hub\n"
            if self.plugged and self.usb:
                out += "Bus 001 Device 004: ID 0951:1666 Kingston DataTraveler\n"
            return 0, out, ""
        if cmd.startswith("lsblk"):
            return 0, "mmcblk1\n" + ("sda\n" if self.plugged and self.disk else ""), ""
        return 1, "", cmd


class UsbTests(unittest.TestCase):
    P = {"settle_s": 0}

    def test_detected(self):
        status, comment = dc.run_check("check_usb_plugin", UsbDevice(prompter="ok"), self.P)
        self.assertEqual(status, "PASSED")
        self.assertIn("Kingston", comment)

    def test_disk_only(self):
        d = UsbDevice(plug_adds_usb=False, plug_adds_disk=True, prompter="ok")
        status, comment = dc.run_check("check_usb_plugin", d, self.P)
        self.assertEqual((status, "sda" in comment), ("PASSED", True))

    def test_plugged_but_nothing_new(self):
        d = UsbDevice(plug_adds_usb=False, prompter="ok")
        self.assertEqual(dc.run_check("check_usb_plugin", d, self.P)[0], "FAILED")

    def test_no_prompter_is_todo_not_failed(self):
        self.assertEqual(dc.run_check("check_usb_plugin", UsbDevice(), self.P)[0], "TODO")

    def test_declined_is_todo(self):
        self.assertEqual(dc.run_check("check_usb_plugin", UsbDevice(prompter="decline"), self.P)[0], "TODO")


class KindMarkingTests(unittest.TestCase):
    def test_android_only_by_default(self):
        self.assertEqual(dc.check_kinds("check_gpio_ign"), ("android", "linux"))
        self.assertEqual(dc.check_kinds("check_boot_time"), ("android",))

    def test_guard_refuses_wrong_kind(self):
        status, comment = dc.run_check("check_boot_time", FakeLinux())
        self.assertEqual(status, "TODO")
        self.assertIn("does not support linux", comment)
        self.assertEqual(dc.run_check("check_bootlog_present", AndroidDevice(label="a", host="x"))[0], "TODO")

    def test_test_supports(self):
        self.assertTrue(dc.test_supports({"type": "manual"}, "linux"))
        self.assertTrue(dc.test_supports({"type": "auto", "check": "check_ping"}, "linux"))
        self.assertFalse(dc.test_supports({"type": "auto", "check": "check_gpio_xin_exposed"}, "android"))
        self.assertTrue(dc.test_supports({"type": "auto", "check": "does_not_exist"}, "linux"))


class SshDiagnosisTests(unittest.TestCase):
    def test_classification(self):
        cases = [
            (255, "root@h: Permission denied (publickey,password).", "auth"),
            (255, "@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@\nHost key verification failed.", "hostkey"),
            (255, "ssh: connect to host h port 22: Connection refused", "refused"),
            (255, "ssh: connect to host h port 22: Connection timed out", "timeout"),
            (124, "", "timeout"),
            (255, "ssh: connect to host h port 22: No route to host", "noroute"),
            (255, "ssh: Could not resolve hostname zz", "resolve"),
            (127, "", "ssh_missing"),
            (255, "something odd", "error"),
        ]
        for rc, err, code in cases:
            with self.subTest(code=code):
                self.assertEqual(classify_ssh_failure(rc, err), code)

    def test_missing_ip_and_key(self):
        self.assertEqual(LinuxDevice(label="x", host="").check_connection().code, "resolve")
        r = LinuxDevice(label="x", host="127.0.0.1", ssh_key="/nonexistent/key").check_connection()
        self.assertEqual(r.code, "key_missing")

    def test_copy_id_command(self):
        d = LinuxDevice(label="x", host="1.2.3.4", ssh_port=2200, ssh_user="me", ssh_key="/k")
        self.assertEqual(d._copy_id_command(), "ssh-copy-id -i /k.pub -p 2200 me@1.2.3.4")
        self.assertEqual(LinuxDevice(label="x", host="1.2.3.4")._copy_id_command(), "ssh-copy-id root@1.2.3.4")


class Axio2KernelTests(unittest.TestCase):
    """Android 5 / Axio2 variants of the kernel checks (catalog tests/kernel54_axio2.json)."""

    def test_soc_health_pmic_sensors(self):
        d = FakeLinux({
            "grep -E 'MemTotal": "953812\n660204\n0\n",
            "cat /sys/pkn_links/sensors/cpu_pmic/temp3_input": "26411\n",
            "cat /sys/pkn_links/sensors/cpu_pmic/temp11_input": "39058\n",
        })
        params = {"temp_paths": ["/sys/pkn_links/sensors/cpu_pmic/temp3_input",
                                 "/sys/pkn_links/sensors/cpu_pmic/temp11_input"]}
        self.assertEqual(dc.check_soc_health(d, params)[0], "PASSED")
        self.assertEqual(dc.check_soc_health(d, {**params, "max_c": 30})[0], "FAILED")

    def test_soc_health_missing_sensor_fails_and_empty_list_skips(self):
        d = FakeLinux({"grep -E 'MemTotal": "953812\n660204\n0\n"})
        self.assertEqual(dc.check_soc_health(d)[0], "FAILED")  # default thermal_zone0 absent
        self.assertEqual(dc.check_soc_health(d, {"temp_paths": []})[0], "PASSED")

    def test_soc_health_low_memory(self):
        d = FakeLinux({"grep -E 'MemTotal": "1000000\n100000\n0\n"})
        self.assertEqual(dc.check_soc_health(d, {"temp_paths": []})[0], "FAILED")

    MOUNTS = "/dev/b/p7 /system ext4 ro 0 0\n/dev/b/p5 /cache ext4 rw 0 0\n/dev/b/p8 /data ext4 rw 0 0\n"

    def test_storage_mounts_param(self):
        table = {"mount": self.MOUNTS, "dd if=": "abc\nabc\n"}
        self.assertEqual(dc.check_storage_rw(FakeLinux(table))[0], "FAILED")  # /vendor missing
        ok = dc.check_storage_rw(FakeLinux(table), {"mounts": ["/system", "/cache", "/data"]})
        self.assertEqual(ok[0], "PASSED")

    def test_touchscreen_registered(self):
        base = "cat /sys/pkn_links/main_touchscreen/name"
        d = FakeLinux({base: "CABB8F\n2.0.AA\n130.36\n", "getevent -p": "1\n"})
        self.assertEqual(dc.check_touchscreen_registered(d)[0], "PASSED")
        self.assertEqual(dc.check_touchscreen_registered(FakeLinux({base: "CABB8F\n2.0.AA\n130.36\n", "getevent -p": "0\n"}))[0], "FAILED")
        self.assertEqual(dc.check_touchscreen_registered(FakeLinux())[0], "FAILED")

    def test_gpio_inputs_readable(self):
        d = FakeLinux({"cat /sys/pkn_links/gpio/tray_in_1/value": "1\n",
                       "cat /sys/pkn_links/gpio/tray_in_2/value": "0\n"})
        self.assertEqual(dc.check_gpio_inputs_readable(d)[0], "PASSED")
        d = FakeLinux({"cat /sys/pkn_links/gpio/tray_in_1/value": "1\n", "ls /sys/pkn_links/gpio": "tray_in_1\n"})
        status, comment = dc.check_gpio_inputs_readable(d)
        self.assertEqual(status, "FAILED")
        self.assertIn("tray_in_2", comment)

    def test_dallas_eeprom_runs_on_android(self):
        self.assertIn("android", dc.check_kinds("check_dallas_eeprom_read"))


class NewHardwareChecksTests(unittest.TestCase):
    def test_audio(self):
        cards = "0 [SGTL5000Card]: simple-card\n  SGTL5000-Card\n==\ncontrolC0\npcmC0D0c\npcmC0D0p\ntimer\n"
        self.assertEqual(dc.check_audio_devices(FakeLinux({"cat /proc/asound/cards": cards}))[0], "PASSED")
        no_play = "0 [X]: y\n==\ncontrolC0\npcmC0D0c\n"
        self.assertEqual(dc.check_audio_devices(FakeLinux({"cat /proc/asound/cards": no_play}))[0], "FAILED")
        self.assertEqual(dc.check_audio_devices(FakeLinux({"cat /proc/asound/cards": "==\n"}))[0], "FAILED")

    def test_backlight_restores_original(self):
        class D(FakeLinux):
            def __init__(self):
                super().__init__({"ls /sys/class/backlight": "main_backlight\n"})
                self.value = "63"
            def shell(self, cmd, timeout=30):
                self.calls.append(cmd)
                if cmd.startswith("ls /sys/class/backlight"):
                    return 0, "main_backlight\n", ""
                if cmd.startswith("echo"):
                    self.value = cmd.split()[1]
                    return 0, "", ""
                if cmd.endswith("/brightness"):
                    return 0, self.value + "\n", ""
                return 0, f"{self.value}\n127\n", ""
        d = D()
        self.assertEqual(dc.check_backlight_sysfs(d)[0], "PASSED")
        self.assertEqual(d.value, "63")

    def test_rtc_write_readback(self):
        ok = FakeLinux({"busybox hwclock -w -u": "rc=0\n", "cat /sys/class/rtc/rtc0/since_epoch": "1000\n1001\n"})
        self.assertEqual(dc.check_rtc_write_readback(ok)[0], "PASSED")
        off = FakeLinux({"busybox hwclock -w -u": "rc=0\n", "cat /sys/class/rtc/rtc0/since_epoch": "1000\n4600\n"})
        self.assertEqual(dc.check_rtc_write_readback(off)[0], "FAILED")
        bad = FakeLinux({"busybox hwclock -w -u": "rc=1\n"})
        self.assertEqual(dc.check_rtc_write_readback(bad)[0], "FAILED")

    def test_power_supply(self):
        d = FakeLinux({"cat /sys/class/power_supply/battery/type": "Battery\n",
                       "cat /sys/class/power_supply/battery/capacity": "50\nCharging\n"})
        self.assertEqual(dc.check_power_supply(d)[0], "PASSED")
        d = FakeLinux({"cat /sys/class/power_supply/battery/type": "Battery\n",
                       "cat /sys/class/power_supply/battery/capacity": "150\nFull\n"})
        self.assertEqual(dc.check_power_supply(d)[0], "FAILED")
        self.assertEqual(dc.check_power_supply(FakeLinux())[0], "FAILED")

    def test_processes_and_alarms(self):
        d = FakeLinux({"ps": "root 1 /system/xbin/pkn_command_server\nu0 2 com.parkeon.base\n"})
        self.assertEqual(dc.check_processes_running(d, {"processes": ["pkn_command_server", "com.parkeon.base"]})[0], "PASSED")
        status, comment = dc.check_processes_running(d, {"processes": ["com.parkeon.card"]})
        self.assertEqual(status, "FAILED")
        self.assertIn("com.parkeon.card", comment)

    def test_dmesg_contains(self):
        d = FakeLinux({"(dmesg; cat /dev/pkn_bootlog": "atmel_mxt_ts 0-004a: Using DT\n"})
        self.assertEqual(dc.check_dmesg_contains(d, {"patterns": ["atmel_mxt_ts"]})[0], "PASSED")
        self.assertEqual(dc.check_dmesg_contains(FakeLinux({"(dmesg;": ""}), {"patterns": ["clrc663"]})[0], "FAILED")

    def test_storage_partitions(self):
        out = 'mtd0: 00008000 00001000 "module-fram-user"\n==\nmajor minor #blocks name\n 179 0 3918848 mmcblk0\n 179 8 2386944 mmcblk0p8\n'
        d = FakeLinux({"cat /proc/mtd": out})
        self.assertEqual(dc.check_storage_partitions(d, {"mtd": ["module-fram-user"], "block": ["mmcblk0p8"]})[0], "PASSED")
        self.assertEqual(dc.check_storage_partitions(d, {"mtd": ["nope"]})[0], "FAILED")

    def test_leds(self):
        d = FakeLinux({"ls /sys/class/leds": "a\nb\n", "for l in /sys/class/leds": ""})
        self.assertEqual(dc.check_leds_sysfs(d, {"min_count": 2})[0], "PASSED")
        self.assertEqual(dc.check_leds_sysfs(d, {"min_count": 5})[0], "FAILED")
        self.assertEqual(dc.check_leds_sysfs(d, {"required": ["zzz"]})[0], "FAILED")


class ReportTests(unittest.TestCase):
    TESTS = [{"key": "A-1", "name": "First | test", "tags": ["x"], "description": "d <b>"},
             {"key": "A-2", "name": "Second", "tags": ["y"]}]
    RESULTS = {
        "A-2": {"status": "FAILED", "comment": "boom <script>", "start": "2026-12-04T10:00:00+0000", "finish": "2026-12-04T10:00:30+0000"},
        "A-1": {"status": "PASSED", "comment": "ok", "start": "2026-12-04T10:00:30+0000", "finish": "2026-12-04T10:00:31+0000"},
    }

    def test_rows_follow_catalog_order_and_durations(self):
        import report
        rows = report.build_rows(self.RESULTS, self.TESTS)
        self.assertEqual([r["key"] for r in rows], ["A-1", "A-2"])
        self.assertEqual(rows[1]["duration_s"], 30.0)

    def test_write_reports(self):
        import tempfile, report
        with tempfile.TemporaryDirectory() as tmp:
            folder = report.write_reports(self.RESULTS, self.TESTS, Path(tmp), campaign="C", device_key="axio 2",
                                          device_info={"label": "Axio2", "host": "1.2.3.4", "kernel": "5.4"})
            names = {p.name for p in folder.iterdir()}
            self.assertEqual(names - {"report.pdf"}, {"report.html", "report.md", "results.json", "results.csv"})  # pdf only if Chrome is installed
            page = (folder / "report.html").read_text(encoding="utf-8")
            self.assertNotIn("<script>", page)          # comments are escaped
            self.assertIn("&lt;script&gt;", page)
            data = json.loads((folder / "results.json").read_text(encoding="utf-8"))
            self.assertEqual(data["summary"]["verdict"], "FAILED")
            self.assertEqual(data["summary"]["pass_rate"], 50.0)
            md = (folder / "report.md").read_text(encoding="utf-8")
            self.assertIn("## Failures", md)
            self.assertIn("First \\| test", md)

    def test_collect_device_info_never_raises(self):
        import report
        class Down(FakeLinux):
            def shell(self, cmd, timeout=30):
                raise OSError("link down")
        self.assertEqual(report.collect_device_info(Down())["host"], "127.0.0.1")


class ManualCatalogTests(unittest.TestCase):
    def test_manual_catalog_is_not_runnable_and_complete(self):
        man = json.loads((ROOT / "manual_tests" / "catalog_manual.json").read_text(encoding="utf-8"))
        auto = json.loads((ROOT / "examples" / "catalog.json").read_text(encoding="utf-8"))
        self.assertIs(man["runnable"], False)
        self.assertTrue(man["tests"])
        auto_keys = {t["key"] for t in auto["tests"]}
        for t in man["tests"]:
            self.assertEqual(t["type"], "manual")
            self.assertTrue(t["why_manual"])
            for k in t["automated_partially_by"]:
                self.assertIn(k, auto_keys, f"{t['key']} points to unknown automatic test {k}")
        self.assertFalse([t for t in auto["tests"] if t["type"] == "manual"], "manual tests must live in manual_tests/")

    def test_runner_refuses_manual_catalog(self):
        import subprocess
        r = subprocess.run([sys.executable, str(ROOT / "run_tests.py"), "--catalog",
                            str(ROOT / "manual_tests" / "catalog_manual.json"), "--device", "axio2"],
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not runnable", r.stderr)


class FactoryAndCatalogTests(unittest.TestCase):
    def test_factory(self):
        self.assertIsInstance(device_from_catalog_entry("a", {"host": "h"}), AndroidDevice)
        lin = device_from_catalog_entry("l", {"type": "linux", "host": "h", "ssh_key": "~/k"})
        self.assertIsInstance(lin, LinuxDevice)
        self.assertNotIn("~", lin.ssh_key)
        with self.assertRaises(ValueError):
            device_from_catalog_entry("x", {"type": "bsd", "host": "h"})

    def test_prompter_is_per_device(self):
        a, b = FakeLinux(), FakeLinux()
        a.prompter = lambda m: True
        self.assertTrue(a.ask_human("x"))
        self.assertIsNone(b.ask_human("x"))

    def test_catalog_is_consistent(self):
        for name in ("examples/catalog.json", "templates/catalog.json",
                     "tests/kernel66_axio4.json", "tests/kernel54_axio2.json"):
            with self.subTest(catalog=name):
                cat = json.loads((ROOT / name).read_text(encoding="utf-8"))
                devices, keys = cat["devices"], set()
                for t in cat["tests"]:
                    self.assertNotIn(t["key"], keys, f"duplicate key {t['key']}")
                    keys.add(t["key"])
                    for dev in t.get("applies_to", []):
                        self.assertIn(dev, devices, f"{t['key']}: unknown device {dev!r}")
                    if t["type"] == "auto":
                        self.assertIn(t.get("check"), dc.CHECKS, f"{t['key']}: unknown check")
                        for dev in t.get("applies_to", []):
                            kind = devices[dev].get("type", "android")
                            self.assertIn(kind, dc.check_kinds(t["check"]),
                                          f"{t['key']}: {t['check']} does not support {kind} device {dev!r}")
                    if "slow" not in t.get("tags", []):
                        self.assertNotIn("reboot", t.get("tags", []), f"{t['key']}: reboot implies slow")


if __name__ == "__main__":
    unittest.main()
