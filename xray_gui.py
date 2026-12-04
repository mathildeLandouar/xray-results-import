#!/usr/bin/env python3
"""Tkinter GUI for the xray-results-import pipeline.

Workflow aligned with specs.odt:
  1. Paste a Test Run key (TOTEX-XXXXX) → tests in the catalog matching the
     TestRun's tests get auto-selected.
  2. Pick / edit the device (Android or Linux, IP / ports / SSH user+key editable).
  3. "Valider sélection" runs the pre-flight checks.
  4. "Run tests" launches the campaign (only once validation passed).
  5. Results appear in the Status/Result columns of the test table.
  6. Generate the XRay JSON for manual upload.

Reads credentials from `.env` (next to this script). Stdlib only.

Usage:
    python3 xray_gui.py
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import sys
import threading
import tkinter as tk
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from device import ConnCheck, Device, device_from_catalog_entry  # noqa: E402
import device_checks  # noqa: E402
from device_checks import CHECKS, run_check  # noqa: E402
from merge_results import build_xray_json, now_iso  # noqa: E402
from report import write_reports  # noqa: E402


# ─── Config & HTTP helpers ────────────────────────────────────────────────


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        os.environ.setdefault(k, v)


def basic_auth(email: str, token: str) -> str:
    return "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()


def http_request(
    method: str, url: str, headers: dict, body: bytes | None = None, timeout: int = 30
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        return 0, f"network: {e.reason}".encode()


# ─── Jira client ──────────────────────────────────────────────────────────


class JiraClient:
    def __init__(self, base_url: str, email: str, token: str):
        self.base = base_url.rstrip("/")
        self.auth_headers = {
            "Authorization": basic_auth(email, token),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _search(self, jql: str, fields: list[str], max_results: int = 100) -> list[dict]:
        body = json.dumps({"jql": jql, "fields": fields, "maxResults": max_results}).encode()
        status, raw = http_request(
            "POST", f"{self.base}/rest/api/3/search/jql", self.auth_headers, body
        )
        if status != 200:
            raise RuntimeError(
                f"Jira search HTTP {status}: {raw[:200].decode('utf-8', 'replace')}"
            )
        return json.loads(raw).get("issues", [])

    def tests_in_execution(self, te_key: str) -> list[str]:
        """Return the list of Test keys inside the given Test Execution.

        Uses the XRay JQL extension `testExecutionTests(...)`. Note: that
        function is asynchronously indexed by XRay, so very recent changes
        may not be reflected immediately.
        """
        jql = f'issue in testExecutionTests("{te_key}")'
        issues = self._search(jql, fields=["summary"], max_results=500)
        return [it["key"] for it in issues]

    def issue_url(self, key: str) -> str:
        return f"{self.base}/browse/{key}"


# ─── Interactive test runner (modal) ──────────────────────────────────────


KIND_FILTER_ALL = "Tous"
KIND_LABELS = {"android": "Android", "linux": "Linux"}  # catalog `type` → display


class CampaignRunner(tk.Toplevel):
    """Modal that walks through each selected test. Calls per_test_cb after each
    test so the main GUI can update its Status/Result columns live."""

    def __init__(
        self,
        parent: tk.Tk,
        tests: list[dict],
        device: Device,
        per_test_cb=None,
        on_done=None,
    ):
        super().__init__(parent)
        self.title(f"Run campaign — {device.label} ({device.host})")
        self.geometry("680x520")
        self.configure(bg=THEME["bg"])
        self.transient(parent)
        self.grab_set()
        self.tests = tests
        self.device = device
        self.per_test_cb = per_test_cb
        self.on_done = on_done
        self.results: dict[str, dict] = {}
        self.idx = 0

        mono = getattr(parent, "mono_family", "TkFixedFont")
        header_font = (mono, 11, "bold")
        body_font = (mono, 10)

        self.header_lbl = ttk.Label(self, text="", font=header_font)
        self.header_lbl.pack(padx=12, pady=(12, 4), anchor="w")
        self.progress = ttk.Progressbar(self, mode="determinate", maximum=len(tests))
        self.progress.pack(fill="x", padx=12)

        self.body = scrolledtext.ScrolledText(
            self, height=14, wrap="word",
            bg=THEME["bg_input"], fg=THEME["fg"], insertbackground=THEME["fg"],
            selectbackground=THEME["bg_select"], selectforeground=THEME["fg"],
            font=body_font, relief="flat", borderwidth=0,
        )
        self.body.pack(fill="both", expand=True, padx=12, pady=8)
        self.body.configure(state="disabled")

        ttk.Label(self, text="Comment (optional):").pack(anchor="w", padx=12)
        self.comment_var = tk.StringVar()
        ttk.Entry(self, textvariable=self.comment_var).pack(fill="x", padx=12)

        self.btn_frame = ttk.Frame(self)
        self.btn_frame.pack(fill="x", padx=12, pady=10)
        self._build_manual_buttons()

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        device.prompter = self._prompt_human  # hybrid checks ask the tester via this window
        self._show_current()

    def _build_manual_buttons(self) -> None:
        for child in self.btn_frame.winfo_children():
            child.destroy()
        ttk.Button(self.btn_frame, text="PASSED", command=lambda: self._record_manual("PASSED")).pack(side="left", padx=4)
        ttk.Button(self.btn_frame, text="FAILED", command=lambda: self._record_manual("FAILED")).pack(side="left", padx=4)
        ttk.Button(self.btn_frame, text="TODO",   command=lambda: self._record_manual("TODO")).pack(side="left", padx=4)
        ttk.Button(self.btn_frame, text="Skip",   command=self._skip).pack(side="left", padx=4)
        ttk.Button(self.btn_frame, text="Cancel campaign", command=self._cancel).pack(side="right", padx=4)

    def _set_body(self, text: str) -> None:
        self.body.configure(state="normal")
        self.body.delete("1.0", "end")
        self.body.insert("1.0", text)
        self.body.configure(state="disabled")

    def _show_current(self) -> None:
        if self.idx >= len(self.tests):
            self._finish()
            return
        t = self.tests[self.idx]
        self.progress["value"] = self.idx
        self.header_lbl.config(
            text=f"[{self.idx + 1}/{len(self.tests)}] {t['key']} — {t.get('name', '')} ({t.get('type', 'manual')})"
        )
        self.comment_var.set("")
        if t.get("type") == "auto":
            check_name = t.get("check", "(no check)")
            self._set_body(f"⚙ {check_name}({self.device.host})\n\nRunning…")
            for child in self.btn_frame.winfo_children():
                child.destroy()
            ttk.Label(self.btn_frame, text="(auto test running…)").pack(side="left")
            ttk.Button(self.btn_frame, text="Cancel campaign", command=self._cancel).pack(side="right", padx=4)
            self.after(50, lambda: self._run_auto(t))
        else:
            self._set_body(t.get("instructions", "(no instructions)"))
            self._build_manual_buttons()

    def _prompt_human(self, message: str) -> bool:
        """Called from inside a hybrid check: OK = action done, Cancel = decline."""
        return messagebox.askokcancel("Action requise", message, parent=self)

    def _run_auto(self, test: dict) -> None:
        start = now_iso()
        check_name = test.get("check")
        if not check_name:
            status, comment = "TODO", "auto test has no 'check' field"
        elif check_name not in CHECKS:
            status = "FAILED"
            comment = f"unknown check {check_name!r} (available: {sorted(CHECKS)})"
        else:
            status, comment = run_check(check_name, self.device, test.get("params"))
        self._set_body(
            f"⚙ {check_name}({self.device.host})\n\n→ {status}\n\n{comment}"
        )
        self._record(test["key"], status, comment, start)
        self.after(1500, self._advance)

    def _record_manual(self, status: str) -> None:
        t = self.tests[self.idx]
        self._record(t["key"], status, self.comment_var.get().strip(), now_iso())
        self._advance()

    def _record(self, key: str, status: str, comment: str, start: str) -> None:
        self.results[key] = {"status": status, "comment": comment, "start": start, "finish": now_iso()}
        if self.per_test_cb:
            try:
                self.per_test_cb(key, status, comment)
            except Exception:
                pass

    def _skip(self) -> None:
        self._advance()

    def _advance(self) -> None:
        self.idx += 1
        self._show_current()

    def _finish(self) -> None:
        self.progress["value"] = len(self.tests)
        self.device.prompter = None
        self.grab_release()
        if self.on_done:
            self.on_done(self.results)
        self.destroy()

    def _cancel(self) -> None:
        if self.results and not messagebox.askyesno("Cancel", "Discard partial results and close?"):
            return
        self.device.prompter = None
        self.grab_release()
        if self.on_done:
            self.on_done(None)
        self.destroy()


# ─── Main window ──────────────────────────────────────────────────────────


# ─── Theme (Tokyo Night-ish dark, terminal-feel monospace) ────────────────

THEME = {
    "bg":        "#1a1b26",
    "bg_alt":    "#24283b",
    "bg_input":  "#1f2335",
    "bg_select": "#364a82",
    "fg":        "#c0caf5",
    "fg_dim":    "#565f89",
    "accent":    "#7aa2f7",
    "ok":        "#9ece6a",
    "err":       "#f7768e",
    "warn":      "#e0af68",
    "border":    "#414868",
}

STATUS_TAGS = {
    "PASSED":  {"background": "#1e3a2a", "foreground": "#9ece6a"},
    "FAILED":  {"background": "#3a1e2a", "foreground": "#f7768e"},
    "BLOCKED": {"background": "#3a2e1e", "foreground": "#e0af68"},
    "ABORTED": {"background": "#3a2e1e", "foreground": "#e0af68"},
    "TODO":    {"background": "#24283b", "foreground": "#565f89"},
}


def _pick_mono_font() -> str:
    """Return the first available monospace family from a preferred list."""
    import tkinter.font as tkfont
    avail = set(tkfont.families())
    for fam in (
        "JetBrains Mono", "Fira Code", "Source Code Pro", "Cascadia Code",
        "DejaVu Sans Mono", "Ubuntu Mono", "Liberation Mono", "Noto Mono",
        "Monospace",
    ):
        if fam in avail:
            return fam
    return "TkFixedFont"


class XRayGUI(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("XRay Results Importer")
        self.geometry("980x800")
        load_dotenv(HERE / ".env")

        self.base_url = os.environ.get("JIRA_BASE_URL", "").rstrip("/")
        self.email = os.environ.get("ATLASSIAN_EMAIL", "")
        self.token = os.environ.get("ATLASSIAN_API_TOKEN", "")
        self.jira: JiraClient | None = None
        if self.base_url and self.email and self.token:
            self.jira = JiraClient(self.base_url, self.email, self.token)

        # State
        self.te_link_var = tk.StringVar()
        self.catalog: dict | None = None
        self.catalog_path = tk.StringVar()
        self.device_key_var = tk.StringVar()
        self.host_var = tk.StringVar()
        self.adb_port_var = tk.StringVar()
        self.api_port_var = tk.StringVar()
        self.ssh_port_var = tk.StringVar()
        self.ssh_user_var = tk.StringVar()
        self.ssh_key_var = tk.StringVar()
        self.kind_filter_var = tk.StringVar(value=KIND_FILTER_ALL)
        self._devices_meta: dict = {}
        self._tests_in_view: list[dict] = []
        self._test_check_states: dict[str, bool] = {}
        self._test_results: dict[str, dict] = {}
        self._validated = False
        self._validated_device: Device | None = None
        self.project_var = tk.StringVar(value="TOTEX")
        self.out_path = tk.StringVar(value=str(HERE / "results.real.json"))

        self._setup_theme()
        self._build_ui()
        self._log(
            f"Loaded .env from {HERE / '.env'}"
            if (HERE / ".env").exists()
            else "No .env found — Jira features disabled"
        )
        if self.jira:
            self._log(f"Connected to {self.base_url} as {self.email}")
        else:
            self._log("Jira credentials missing — Test Run auto-select disabled.")

        # Auto-load the example catalog so the dropdown is populated on startup.
        # User can still Browse to swap to their own catalog at any time.
        default_cat = HERE / "examples" / "catalog.json"
        if default_cat.exists():
            self._load_catalog(default_cat)

    # ─── Theme ───

    def _setup_theme(self) -> None:
        self.mono_family = _pick_mono_font()
        self.font_normal = (self.mono_family, 10)
        self.font_bold = (self.mono_family, 10, "bold")

        self.configure(bg=THEME["bg"])
        self.option_add("*Font", self.font_normal)

        style = ttk.Style(self)
        # 'clam' is the most color-customizable built-in theme.
        style.theme_use("clam")
        bg, bg_alt, bg_input, bg_select = THEME["bg"], THEME["bg_alt"], THEME["bg_input"], THEME["bg_select"]
        fg, fg_dim, accent = THEME["fg"], THEME["fg_dim"], THEME["accent"]

        style.configure(".",
            background=bg, foreground=fg, fieldbackground=bg_input,
            font=self.font_normal, borderwidth=1,
        )
        style.configure("TFrame", background=bg)
        style.configure("TLabel", background=bg, foreground=fg)
        style.configure("TLabelframe", background=bg, foreground=fg,
                        bordercolor=THEME["border"], lightcolor=bg, darkcolor=bg)
        style.configure("TLabelframe.Label", background=bg, foreground=accent, font=self.font_bold)
        style.configure("TButton",
            background=bg_alt, foreground=fg, bordercolor=THEME["border"],
            lightcolor=bg_alt, darkcolor=bg_alt, focusthickness=0, padding=4,
        )
        style.map("TButton",
            background=[("active", bg_select), ("pressed", bg_select), ("disabled", bg_alt)],
            foreground=[("disabled", fg_dim)],
        )
        style.configure("TEntry",
            fieldbackground=bg_input, foreground=fg,
            insertcolor=fg, bordercolor=THEME["border"], lightcolor=bg_input, darkcolor=bg_input,
        )
        style.configure("TCombobox",
            fieldbackground=bg_input, foreground=fg,
            background=bg_alt, arrowcolor=fg, bordercolor=THEME["border"],
        )
        style.map("TCombobox",
            fieldbackground=[("readonly", bg_input)],
            foreground=[("readonly", fg)],
        )
        # Combobox dropdown listbox uses Tk option DB.
        self.option_add("*TCombobox*Listbox.background", bg_input)
        self.option_add("*TCombobox*Listbox.foreground", fg)
        self.option_add("*TCombobox*Listbox.selectBackground", bg_select)
        self.option_add("*TCombobox*Listbox.selectForeground", fg)
        self.option_add("*TCombobox*Listbox.font", self.font_normal)

        style.configure("Treeview",
            background=bg_input, fieldbackground=bg_input, foreground=fg,
            rowheight=22, borderwidth=0, font=self.font_normal,
        )
        style.configure("Treeview.Heading",
            background=bg_alt, foreground=accent,
            relief="flat", borderwidth=1, font=self.font_bold,
        )
        style.map("Treeview",
            background=[("selected", bg_select)],
            foreground=[("selected", fg)],
        )
        style.map("Treeview.Heading", background=[("active", THEME["border"])])

        style.configure("Vertical.TScrollbar",
            background=bg_alt, troughcolor=bg, bordercolor=bg,
            arrowcolor=fg, gripcount=0,
        )
        style.configure("Horizontal.TScrollbar",
            background=bg_alt, troughcolor=bg, bordercolor=bg,
            arrowcolor=fg, gripcount=0,
        )
        style.configure("TProgressbar",
            background=accent, troughcolor=bg_alt, bordercolor=bg,
            lightcolor=accent, darkcolor=accent,
        )

    # ─── UI construction ───

    def _build_ui(self) -> None:
        status_txt = (
            f"Jira: {self.base_url}  ·  user: {self.email}"
            if self.jira else "Jira: (not configured — fill .env)"
        )
        ttk.Label(self, text=status_txt, padding=6, relief="sunken").pack(fill="x")

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        # Top: TE Run link
        top = ttk.LabelFrame(outer, text="Lien TestRun XRay", padding=8)
        top.pack(fill="x", pady=(0, 6))
        ttk.Label(top, text="Clé / lien:").pack(side="left")
        ttk.Entry(top, textvariable=self.te_link_var, width=24).pack(side="left", padx=4)
        ttk.Button(top, text="Load → auto-cocher", command=self._load_te_link_async).pack(side="left", padx=4)
        ttk.Label(top, text="(ex: TOTEX-36145 ou URL Jira complète)").pack(side="left", padx=8)

        # Catalogue
        cat = ttk.LabelFrame(outer, text="Catalogue", padding=8)
        cat.pack(fill="x", pady=(0, 6))
        ttk.Entry(cat, textvariable=self.catalog_path).pack(side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(cat, text="Browse…", command=self._pick_catalog).pack(side="left")

        # Main 2-column area
        main = ttk.Frame(outer)
        main.pack(fill="both", expand=True, pady=(0, 6))
        main.columnconfigure(0, weight=3)
        main.columnconfigure(1, weight=1)
        main.rowconfigure(0, weight=1)

        # Left: test selection
        left = ttk.LabelFrame(main, text="Sélection des tests", padding=8)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        sel_bar = ttk.Frame(left)
        sel_bar.pack(fill="x", pady=(0, 4))
        ttk.Button(sel_bar, text="Select all",   command=self._select_all_tests).pack(side="left", padx=2)
        ttk.Button(sel_bar, text="Deselect all", command=self._deselect_all_tests).pack(side="left", padx=2)
        ttk.Button(sel_bar, text="Only auto",    command=lambda: self._select_by_type("auto")).pack(side="left", padx=2)
        ttk.Button(sel_bar, text="Only manual",  command=lambda: self._select_by_type("manual")).pack(side="left", padx=2)
        self.sel_count_lbl = ttk.Label(sel_bar, text="0 selected / 0 total")
        self.sel_count_lbl.pack(side="right", padx=4)

        tree_frame = ttk.Frame(left)
        tree_frame.pack(fill="both", expand=True)
        self.test_tree = ttk.Treeview(
            tree_frame, columns=("name", "type", "status", "result"),
            height=14, show="tree headings",
        )
        self.test_tree.heading("#0", text="Test")
        self.test_tree.heading("name", text="Name")
        self.test_tree.heading("type", text="Type")
        self.test_tree.heading("status", text="Status")
        self.test_tree.heading("result", text="Result")
        self.test_tree.column("#0", width=170, stretch=False)
        self.test_tree.column("name", width=240, stretch=True)
        self.test_tree.column("type", width=60, stretch=False, anchor="center")
        self.test_tree.column("status", width=80, stretch=False, anchor="center")
        self.test_tree.column("result", width=200, stretch=True)
        for status, style in STATUS_TAGS.items():
            self.test_tree.tag_configure(status, **style)
        self.test_tree.pack(side="left", fill="both", expand=True)
        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.test_tree.yview)
        vsb.pack(side="right", fill="y")
        self.test_tree.configure(yscrollcommand=vsb.set)
        self.test_tree.bind("<Button-1>", self._on_test_tree_click)

        # Right: device + buttons
        right = ttk.Frame(main)
        right.grid(row=0, column=1, sticky="nsew")
        dev = ttk.LabelFrame(right, text="Device", padding=8)
        dev.pack(fill="x", pady=(0, 6))
        # Kind filter — only shown when the catalog mixes several device kinds.
        self.kind_row = ttk.Frame(dev)
        self.kind_row.grid(row=0, column=0, columnspan=2, sticky="we", pady=(0, 4))
        ttk.Label(self.kind_row, text="Filtre:").pack(side="left")
        self.kind_combo = ttk.Combobox(
            self.kind_row, textvariable=self.kind_filter_var, state="readonly", width=10
        )
        self.kind_combo.pack(side="left", padx=4)
        self.kind_combo.bind("<<ComboboxSelected>>", self._on_kind_filter)

        ttk.Label(dev, text="Device:").grid(row=1, column=0, sticky="w")
        self.device_combo = ttk.Combobox(dev, state="readonly", width=24)
        self.device_combo.grid(row=1, column=1, sticky="we", padx=4, pady=2)
        self.device_combo.bind("<<ComboboxSelected>>", self._on_device_select)
        ttk.Label(dev, text="IP:").grid(row=2, column=0, sticky="w")
        ttk.Entry(dev, textvariable=self.host_var, width=18).grid(row=2, column=1, sticky="we", padx=4, pady=2)

        # Transport-specific fields, one frame per kind; only the active one is shown.
        self.kind_frames: dict[str, ttk.Frame] = {}
        android_f = ttk.Frame(dev)
        ttk.Label(android_f, text="ADB:").grid(row=0, column=0, sticky="w")
        ttk.Entry(android_f, textvariable=self.adb_port_var, width=8).grid(row=0, column=1, sticky="w", padx=4, pady=2)
        ttk.Label(android_f, text="API:").grid(row=1, column=0, sticky="w")
        ttk.Entry(android_f, textvariable=self.api_port_var, width=8).grid(row=1, column=1, sticky="w", padx=4, pady=2)
        self.kind_frames["android"] = android_f
        linux_f = ttk.Frame(dev)
        self.ssh_adv_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            linux_f, text="Options SSH (port, user, clé)",
            variable=self.ssh_adv_var, command=self._toggle_ssh_options,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        self.ssh_opts_frame = ttk.Frame(linux_f)
        self.ssh_opts_frame.grid(row=1, column=0, columnspan=2, sticky="we")
        ttk.Label(self.ssh_opts_frame, text="SSH:").grid(row=0, column=0, sticky="w")
        ttk.Entry(self.ssh_opts_frame, textvariable=self.ssh_port_var, width=8).grid(row=0, column=1, sticky="w", padx=4, pady=2)
        ttk.Label(self.ssh_opts_frame, text="User:").grid(row=1, column=0, sticky="w")
        ttk.Entry(self.ssh_opts_frame, textvariable=self.ssh_user_var, width=18).grid(row=1, column=1, sticky="we", padx=4, pady=2)
        ttk.Label(self.ssh_opts_frame, text="Clé:").grid(row=2, column=0, sticky="w")
        ttk.Entry(self.ssh_opts_frame, textvariable=self.ssh_key_var, width=18).grid(row=2, column=1, sticky="we", padx=4, pady=2)
        self.ssh_opts_frame.columnconfigure(1, weight=1)
        self.ssh_opts_frame.grid_remove()
        linux_f.columnconfigure(0, weight=1)
        self.kind_frames["linux"] = linux_f
        for f in self.kind_frames.values():
            f.grid(row=3, column=0, columnspan=2, sticky="we")
            f.grid_remove()
        dev.columnconfigure(1, weight=1)

        actions = ttk.LabelFrame(right, text="Actions", padding=8)
        actions.pack(fill="x")
        self.validate_btn = ttk.Button(actions, text="Valider sélection", command=self._validate_selection_async)
        self.validate_btn.pack(fill="x", pady=2)
        self.run_btn = ttk.Button(actions, text="Run tests", command=self._run_tests, state="disabled")
        self.run_btn.pack(fill="x", pady=2)
        ttk.Button(actions, text="Reload checks", command=self._reload_checks).pack(fill="x", pady=2)
        self.validate_status_lbl = ttk.Label(actions, text="(non validé)", foreground=THEME["fg_dim"])
        self.validate_status_lbl.pack(fill="x", pady=(4, 0))

        # Output section
        out_frame = ttk.LabelFrame(outer, text="Génération du JSON XRay", padding=8)
        out_frame.pack(fill="x", pady=(0, 6))
        ttk.Label(out_frame, text="Output:").grid(row=0, column=0, sticky="w")
        ttk.Entry(out_frame, textvariable=self.out_path).grid(row=0, column=1, sticky="we", padx=4)
        ttk.Button(out_frame, text="…", width=3, command=self._pick_out).grid(row=0, column=2)
        out_frame.columnconfigure(1, weight=1)
        btns = ttk.Frame(out_frame)
        btns.grid(row=1, column=0, columnspan=3, sticky="we", pady=(6, 0))
        ttk.Button(btns, text="Generate JSON", command=self._generate_json).pack(side="left", padx=4)
        ttk.Button(btns, text="Open TestRun in browser", command=self._open_in_jira).pack(side="left", padx=4)

        # Log
        log_frame = ttk.LabelFrame(outer, text="Log", padding=6)
        log_frame.pack(fill="both", expand=False)
        self.log_widget = scrolledtext.ScrolledText(
            log_frame, height=10, wrap="word",
            bg=THEME["bg_input"], fg=THEME["fg"], insertbackground=THEME["fg"],
            selectbackground=THEME["bg_select"], selectforeground=THEME["fg"],
            font=self.font_normal, relief="flat", borderwidth=0,
        )
        self.log_widget.tag_configure("passed", foreground=THEME["ok"])
        self.log_widget.tag_configure("failed", foreground=THEME["err"], font=self.font_bold)
        self.log_widget.tag_configure("todo",   foreground=THEME["fg_dim"])
        self.log_widget.tag_configure("dim",    foreground=THEME["fg_dim"])
        self.log_widget.tag_configure("accent", foreground=THEME["accent"])
        self.log_widget.pack(fill="both", expand=True)
        self._make_log_readonly(self.log_widget)

    # ─── Logging ───

    def _make_log_readonly(self, widget: tk.Text) -> None:
        """Read-only *and* copyable: block edits with bindings (not state='disabled',
        which would also kill selection & Ctrl+C), keep mouse selection, Ctrl+C,
        Ctrl+A and a right-click Copy / Copy all menu."""
        widget.configure(insertwidth=0)  # hide caret: it's not editable

        def _block_edit(event):
            if (event.state & 0x4) and event.keysym.lower() in ("c", "a"):
                return None  # allow Ctrl+C / Ctrl+A
            if event.keysym in (
                "Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next",
                "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
            ):
                return None  # allow navigation / modifiers
            return "break"   # swallow anything that would edit the buffer

        widget.bind("<Key>", _block_edit)
        widget.bind("<<Paste>>", lambda e: "break")
        widget.bind("<<Cut>>", lambda e: "break")
        widget.bind("<Button-2>", lambda e: "break")  # X11 middle-click paste

        menu = tk.Menu(widget, tearoff=0)
        menu.add_command(label="Copy", command=lambda: self._copy_selection(widget))
        menu.add_command(label="Copy all", command=lambda: self._copy_all(widget))
        menu.add_separator()
        menu.add_command(label="Select all",
                         command=lambda: widget.tag_add("sel", "1.0", "end-1c"))

        def _popup(event):
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        widget.bind("<Button-3>", _popup)

    def _copy_selection(self, widget: tk.Text) -> None:
        try:
            text = widget.get("sel.first", "sel.last")
        except tk.TclError:
            return
        self.clipboard_clear()
        self.clipboard_append(text)

    def _copy_all(self, widget: tk.Text) -> None:
        self.clipboard_clear()
        self.clipboard_append(widget.get("1.0", "end-1c"))

    def _reload_checks(self) -> None:
        """Hot-reload device_checks.py so edits take effect without restarting the GUI.

        Checks run in-process, so after reloading the module we must rebind the
        CHECKS / run_check names this module imported by value.
        """
        try:
            importlib.reload(device_checks)
            globals()["CHECKS"] = device_checks.CHECKS
            globals()["run_check"] = device_checks.run_check
        except Exception as e:  # e.g. a syntax error in device_checks.py
            import traceback
            self._log(f"Reload checks FAILED: {e}", "failed")
            self._log(traceback.format_exc().strip(), "dim")
            return
        names = ", ".join(sorted(device_checks.CHECKS))
        self._log(f"Checks reloaded — {len(device_checks.CHECKS)} available: {names}", "accent")

    def _log(self, msg: str, tag: str | None = None) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_widget.insert("end", f"[{ts}] ", "dim")
        if tag:
            self.log_widget.insert("end", f"{msg}\n", tag)
        else:
            self.log_widget.insert("end", f"{msg}\n")
        self.log_widget.see("end")

    def _log_test_result(self, key: str, status: str, comment: str) -> None:
        """Pretty log for a test outcome — brief on PASSED/TODO, detailed on FAILED."""
        # Look up the test in the current view to get its check name (for context)
        check_name = None
        for t in self._tests_in_view:
            if t["key"] == key:
                check_name = t.get("check")
                break

        status_tag = {
            "PASSED": "passed", "FAILED": "failed",
            "TODO":   "todo",   "BLOCKED": "failed", "ABORTED": "failed",
        }.get(status, "dim")

        # Header line — always the same short form, status coloured
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_widget.insert("end", f"[{ts}] ", "dim")
        self.log_widget.insert("end", f"{key}: ", "accent")
        self.log_widget.insert("end", status, status_tag)

        if status in ("PASSED", "TODO"):
            # brief: append first line of comment truncated
            first = (comment.splitlines() or [""])[0][:160]
            if first:
                self.log_widget.insert("end", f" — {first}\n", "dim")
            else:
                self.log_widget.insert("end", "\n")
        else:
            # FAILED / BLOCKED / ABORTED — dump full comment across indented lines
            self.log_widget.insert("end", "\n")
            if check_name:
                self.log_widget.insert("end", "         check:  ", "dim")
                self.log_widget.insert("end", f"{check_name}\n")
            # Wrap the cause across lines
            self.log_widget.insert("end", "         cause:  ", "dim")
            if comment:
                lines = comment.splitlines() or [comment]
                self.log_widget.insert("end", f"{lines[0]}\n")
                for extra in lines[1:]:
                    self.log_widget.insert("end", "                 ", "dim")
                    self.log_widget.insert("end", f"{extra}\n")
            else:
                self.log_widget.insert("end", "(no message)\n", "dim")

        self.log_widget.see("end")

    # ─── File pickers ───

    def _pick_catalog(self) -> None:
        path = filedialog.askopenfilename(
            title="Select catalog JSON",
            initialdir=str(HERE / "examples"),
            filetypes=[("JSON", "*.json"), ("All", "*")],
        )
        if not path:
            return
        self._load_catalog(Path(path))

    def _load_catalog(self, path: Path) -> None:
        self.catalog_path.set(str(path))
        try:
            self.catalog = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            messagebox.showerror("Catalog", f"Cannot read catalog: {e}")
            return
        if self.catalog.get("runnable") is False:
            messagebox.showinfo(
                "Catalog",
                "Ce catalogue n'est pas exécutable pour l'instant :\n"
                f"{self.catalog.get('note', 'ses tests nécessitent un humain')}",
            )
            self.catalog = None
            return
        devices = self.catalog.get("devices", {})
        if devices and not all(isinstance(v, dict) for v in devices.values()):
            messagebox.showerror(
                "Catalog",
                "This catalog uses the legacy device format (string labels).\n"
                "Migrate `devices` to the new dict schema (see templates/catalog.json).",
            )
            return
        self._devices_meta = devices
        kinds = sorted({self._kind_of(v) for v in devices.values()})
        self.kind_combo["values"] = [KIND_FILTER_ALL] + [KIND_LABELS.get(k, k) for k in kinds]
        self.kind_filter_var.set(KIND_FILTER_ALL)
        if len(kinds) > 1:
            self.kind_row.grid()
        else:
            self.kind_row.grid_remove()
        values = sorted(devices.keys())
        self._populate_device_combo(prefer="axio4")  # the only one with a default IP
        self._test_check_states = {}
        self._test_results = {}
        self._invalidate()
        self._refresh_test_list()
        n = len(self.catalog.get("tests", []))
        self._log(f"Catalog loaded: {n} test(s), devices: {values or '—'}")

    def _pick_out(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Save JSON as",
            defaultextension=".real.json",
            initialdir=str(HERE),
            filetypes=[("JSON", "*.json"), ("All", "*")],
        )
        if path:
            self.out_path.set(path)

    # ─── Device handling ───

    @staticmethod
    def _kind_of(entry: dict) -> str:
        return entry.get("type", "android")

    def _display_name(self, key: str) -> str:
        entry = self._devices_meta[key]
        kind = KIND_LABELS.get(self._kind_of(entry), self._kind_of(entry))
        return f"{kind} · {entry.get('label', key)}"

    def _populate_device_combo(self, prefer: str | None = None) -> None:
        """Fill the device combo with the devices passing the kind filter."""
        wanted = self.kind_filter_var.get()
        keys = sorted(
            (k for k, v in self._devices_meta.items()
             if wanted == KIND_FILTER_ALL or KIND_LABELS.get(self._kind_of(v), self._kind_of(v)) == wanted),
            key=self._display_name,  # grouped by kind, then label
        )
        self._display_to_key = {self._display_name(k): k for k in keys}
        self.device_combo["values"] = list(self._display_to_key)
        current = self.device_key_var.get()
        pick = current if current in keys else (prefer if prefer in keys else (keys[0] if keys else None))
        if pick is None:
            self.device_key_var.set("")
            self.device_combo.set("")
            self._show_kind_fields(None)
            for var in (self.host_var, self.adb_port_var, self.api_port_var,
                        self.ssh_port_var, self.ssh_user_var, self.ssh_key_var):
                var.set("")
            return
        self.device_combo.set(self._display_name(pick))
        self._on_device_select()

    def _on_kind_filter(self, *args) -> None:
        self._populate_device_combo()

    def _toggle_ssh_options(self) -> None:
        if self.ssh_adv_var.get():
            self.ssh_opts_frame.grid()
        else:
            self.ssh_opts_frame.grid_remove()

    def _show_kind_fields(self, kind: str | None) -> None:
        for k, frame in self.kind_frames.items():
            if k == kind:
                frame.grid()
            else:
                frame.grid_remove()

    def _on_device_select(self, *args) -> None:
        key = getattr(self, "_display_to_key", {}).get(self.device_combo.get())
        if not key or key not in self._devices_meta:
            return
        self.device_key_var.set(key)
        entry = self._devices_meta[key]
        self.host_var.set(entry.get("host", ""))
        self.adb_port_var.set(str(entry.get("adb_port", 5555)))
        self.api_port_var.set(str(entry.get("api_port", 8200)))
        self.ssh_port_var.set(str(entry.get("ssh_port", 22)))
        self.ssh_user_var.set(entry.get("ssh_user", "root"))
        self.ssh_key_var.set(entry.get("ssh_key", ""))
        self._show_kind_fields(self._kind_of(entry))
        self._invalidate()
        self._refresh_test_list()

    def _build_device_from_ui(self) -> Device | None:
        dev_key = self.device_key_var.get()
        if not dev_key or dev_key not in self._devices_meta:
            return None
        entry = dict(self._devices_meta[dev_key])
        host = self.host_var.get().strip()
        if host:
            entry["host"] = host
        # Session-only overrides of the fields shown for this device's kind.
        try:
            if self._kind_of(entry) == "linux":
                if self.ssh_port_var.get().strip():
                    entry["ssh_port"] = int(self.ssh_port_var.get().strip())
                if self.ssh_user_var.get().strip():
                    entry["ssh_user"] = self.ssh_user_var.get().strip()
                entry["ssh_key"] = self.ssh_key_var.get().strip()
            else:
                if self.adb_port_var.get().strip():
                    entry["adb_port"] = int(self.adb_port_var.get().strip())
                if self.api_port_var.get().strip():
                    entry["api_port"] = int(self.api_port_var.get().strip())
        except ValueError:
            return None
        try:
            return device_from_catalog_entry(dev_key, entry)
        except Exception:
            return None

    # ─── Test selection ───

    @staticmethod
    def _checkbox_label(checked: bool) -> str:
        return "[✓] " if checked else "[  ] "

    def _refresh_test_list(self) -> None:
        """Rebuild the test tree for the currently-selected device. Default unchecked."""
        self.test_tree.delete(*self.test_tree.get_children())
        if not self.catalog:
            self._tests_in_view = []
            self._test_check_states = {}
            self._update_sel_count()
            return
        dev_key = self.device_key_var.get()
        kind = self._kind_of(self._devices_meta.get(dev_key, {}))
        tests = [
            t for t in self.catalog.get("tests", [])
            if ("applies_to" not in t or (dev_key and dev_key in t["applies_to"]))
            # via the module so a "Reload checks" is picked up
            and device_checks.test_supports(t, kind)
        ]
        self._tests_in_view = tests
        new_states = {}
        for t in tests:
            new_states[t["key"]] = self._test_check_states.get(t["key"], False)
        self._test_check_states = new_states

        # Group by primary tag.
        groups: dict[str, list[dict]] = {}
        for t in tests:
            primary = (t.get("tags") or ["untagged"])[0]
            groups.setdefault(primary, []).append(t)

        for tag in sorted(groups):
            group_iid = f"group:{tag}"
            children = groups[tag]
            n_checked = sum(1 for c in children if self._test_check_states[c["key"]])
            self.test_tree.insert(
                "", "end", iid=group_iid,
                text=f"{tag}  ({n_checked}/{len(children)})",
                values=("", "", "", ""), open=True,
            )
            for t in children:
                self._insert_leaf(group_iid, t)
        self._update_sel_count()

    def _insert_leaf(self, group_iid: str, test: dict) -> None:
        key = test["key"]
        leaf_iid = f"leaf:{key}"
        check = self._checkbox_label(self._test_check_states[key])
        r = self._test_results.get(key)
        status = r["status"] if r else "-"
        result = (r["comment"].splitlines() or [""])[0][:200] if r else "-"
        tag = status if status in STATUS_TAGS else ""
        self.test_tree.insert(
            group_iid, "end", iid=leaf_iid,
            text=f"{check}{key}",
            values=(test.get("name", ""), test.get("type", "manual"), status, result),
            tags=(tag,) if tag else (),
        )

    def _redraw_leaf(self, key: str) -> None:
        leaf_iid = f"leaf:{key}"
        if not self.test_tree.exists(leaf_iid):
            return
        check = self._checkbox_label(self._test_check_states.get(key, False))
        self.test_tree.item(leaf_iid, text=f"{check}{key}")
        r = self._test_results.get(key)
        if r:
            status = r["status"]
            result = (r["comment"].splitlines() or [""])[0][:200] if r["comment"] else ""
            current_vals = list(self.test_tree.item(leaf_iid, "values"))
            current_vals[2] = status
            current_vals[3] = result
            self.test_tree.item(leaf_iid, values=current_vals,
                                tags=(status,) if status in STATUS_TAGS else ())

    def _redraw_group_count(self, tag: str) -> None:
        group_iid = f"group:{tag}"
        if not self.test_tree.exists(group_iid):
            return
        children_keys = [iid.split(":", 1)[1] for iid in self.test_tree.get_children(group_iid)]
        n_checked = sum(1 for k in children_keys if self._test_check_states.get(k))
        self.test_tree.item(group_iid, text=f"{tag}  ({n_checked}/{len(children_keys)})")

    def _update_sel_count(self) -> None:
        total = len(self._tests_in_view)
        sel = sum(1 for v in self._test_check_states.values() if v)
        self.sel_count_lbl.config(text=f"{sel} selected / {total} total")

    def _toggle_test(self, key: str) -> None:
        self._test_check_states[key] = not self._test_check_states.get(key, False)
        self._redraw_leaf(key)
        for t in self._tests_in_view:
            if t["key"] == key:
                self._redraw_group_count((t.get("tags") or ["untagged"])[0])
                break
        self._update_sel_count()
        self._invalidate()

    def _toggle_group(self, tag: str) -> None:
        group_iid = f"group:{tag}"
        children_keys = [iid.split(":", 1)[1] for iid in self.test_tree.get_children(group_iid)]
        if not children_keys:
            return
        any_unchecked = any(not self._test_check_states.get(k) for k in children_keys)
        target = any_unchecked
        for k in children_keys:
            self._test_check_states[k] = target
            self._redraw_leaf(k)
        self._redraw_group_count(tag)
        self._update_sel_count()
        self._invalidate()

    def _on_test_tree_click(self, event) -> None:
        iid = self.test_tree.identify_row(event.y)
        if not iid:
            return
        if iid.startswith("leaf:"):
            self._toggle_test(iid.split(":", 1)[1])
        elif iid.startswith("group:"):
            elem = self.test_tree.identify_element(event.x, event.y)
            if elem and "indicator" in elem:
                return
            self._toggle_group(iid.split(":", 1)[1])

    def _select_all_tests(self) -> None:
        for k in self._test_check_states:
            self._test_check_states[k] = True
        self._refresh_state_only()

    def _deselect_all_tests(self) -> None:
        for k in self._test_check_states:
            self._test_check_states[k] = False
        self._refresh_state_only()

    def _select_by_type(self, t_type: str) -> None:
        for t in self._tests_in_view:
            self._test_check_states[t["key"]] = (t.get("type", "manual") == t_type)
        self._refresh_state_only()

    def _refresh_state_only(self) -> None:
        for t in self._tests_in_view:
            self._redraw_leaf(t["key"])
        for tag in set((t.get("tags") or ["untagged"])[0] for t in self._tests_in_view):
            self._redraw_group_count(tag)
        self._update_sel_count()
        self._invalidate()

    # ─── Test Run link → auto-select ───

    @staticmethod
    def _extract_te_key(text: str) -> str | None:
        text = text.strip()
        if not text:
            return None
        # If it's an URL like https://.../browse/TOTEX-36145, extract the last segment.
        if "/" in text:
            text = text.rstrip("/").rsplit("/", 1)[-1]
        # Sanity: must look like a Jira key
        if "-" in text and text.split("-")[-1].isdigit():
            return text
        return None

    def _load_te_link_async(self) -> None:
        if not self.jira:
            messagebox.showinfo("TestRun", "Jira not configured — cannot fetch the TestRun list.")
            return
        if not self.catalog:
            messagebox.showinfo("TestRun", "Load a catalog first.")
            return
        te_key = self._extract_te_key(self.te_link_var.get())
        if not te_key:
            messagebox.showerror("TestRun", "Invalid Test Run key/URL.")
            return
        self._log(f"Querying TestRun {te_key}…")

        def worker() -> None:
            try:
                keys = self.jira.tests_in_execution(te_key)
            except Exception as e:
                self.after(0, lambda: self._log(f"TestRun fetch failed: {e}"))
                return
            self.after(0, lambda: self._apply_te_selection(te_key, keys))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_te_selection(self, te_key: str, keys_in_te: list[str]) -> None:
        keys_set = set(keys_in_te)
        catalog_keys = {t["key"] for t in self._tests_in_view}
        # Auto-check tests in catalog AND in TestRun; uncheck others.
        checked = 0
        for k in self._test_check_states:
            in_te = k in keys_set
            self._test_check_states[k] = in_te
            if in_te:
                checked += 1
        self._refresh_state_only()
        only_in_te = keys_set - catalog_keys
        self._log(
            f"TestRun {te_key}: {len(keys_in_te)} test(s), "
            f"{checked} matched & auto-checked in the catalog"
        )
        if only_in_te:
            self._log(
                f"  ⚠ {len(only_in_te)} test(s) in TestRun but not in catalog: "
                f"{sorted(only_in_te)[:8]}{'…' if len(only_in_te) > 8 else ''}"
            )

    # ─── Validation & Run ───

    def _set_validated(self, ok: bool, msg: str) -> None:
        self._validated = ok
        if ok:
            self.run_btn.configure(state="normal")
            self.validate_status_lbl.configure(text=f"✓ Validé — {msg}", foreground=THEME["ok"])
        else:
            self.run_btn.configure(state="disabled")
            self.validate_status_lbl.configure(text=f"✗ {msg}", foreground=THEME["err"])

    def _invalidate(self) -> None:
        if self._validated:
            self._set_validated(False, "Sélection / device modifiés — revalider.")
        else:
            self.validate_status_lbl.configure(text="(non validé)", foreground=THEME["fg_dim"])
            self.run_btn.configure(state="disabled")
        self._validated_device = None

    def _validate_selection_async(self) -> None:
        if not self.catalog or not self._devices_meta:
            self._set_validated(False, "Charge un catalogue d'abord.")
            return
        selected = [t for t in self._tests_in_view if self._test_check_states.get(t["key"])]
        if not selected:
            self._set_validated(False, "Aucun test coché.")
            return
        device = self._build_device_from_ui()
        if device is None:
            self._set_validated(False, "Device / IP / ports invalides.")
            return
        # Pre-flight: ping + transport connect (adb connect / ssh).
        self.validate_btn.configure(state="disabled")
        self.validate_status_lbl.configure(text="… vérification connexion en cours …", foreground=THEME["fg_dim"])
        self._log(f"Validation: {len(selected)} test(s) sélectionnés, device {device.label} @ {device.host}")

        def worker() -> None:
            res = device.check_connection()
            self.after(0, lambda: self._on_validation_done(device, selected, res))

        threading.Thread(target=worker, daemon=True).start()

    def _on_validation_done(self, device: Device, selected: list[dict], res: ConnCheck) -> None:
        self.validate_btn.configure(state="normal")
        self._log(f"  {res.message}")
        if res.ok:
            self._validated_device = device
            self._set_validated(True, f"{len(selected)} test(s) prêts sur {device.host}")
            return
        self._set_validated(False, f"Connexion KO: {res.message[:60]}")
        if res.hint:
            self._log(res.hint, "dim")
        body = res.message
        if res.hint:
            body += f"\n\n{res.hint}"
        title = "Connexion refusée (authentification SSH)" if res.code == "auth" else "Connexion KO"
        if res.code == "auth":
            # Put the fix on the clipboard so it can be pasted straight into a terminal.
            cmd = getattr(device, "_copy_id_command", lambda: "")()
            if cmd:
                self.clipboard_clear()
                self.clipboard_append(cmd)
                body += f"\n\n(Commande copiée dans le presse-papiers : {cmd})"
        if messagebox.askyesno(
            title,
            f"{body}\n\nMarquer la sélection comme validée quand même ? "
            "(Les tests auto échoueront sans device, les manuels resteront possibles.)",
        ):
            self._validated_device = device
            self._set_validated(True, "validé manuellement (device unreachable)")

    def _run_tests(self) -> None:
        if not self._validated or self._validated_device is None:
            messagebox.showinfo("Run", "Valide la sélection d'abord.")
            return
        selected = [t for t in self._tests_in_view if self._test_check_states.get(t["key"])]
        if not selected:
            messagebox.showinfo("Run", "Aucun test coché.")
            return
        # Confirmation for tests tagged 'slow' (long-running, destructive) — e.g. reboot-based checks.
        slow_tests = [t for t in selected if "slow" in (t.get("tags") or [])]
        if slow_tests:
            slow_keys = ", ".join(t["key"] for t in slow_tests)
            proceed = messagebox.askyesno(
                "Tests longs sélectionnés",
                f"La sélection contient {len(slow_tests)} test(s) tagué(s) `slow` "
                f"(ex: reboot du device, peuvent prendre plusieurs minutes chacun) :\n\n"
                f"  {slow_keys}\n\n"
                "Ils vont :\n"
                "  • couper la connexion au device (ADB/SSH) temporairement\n"
                "  • réinitialiser l'état du device (logcat, brightness, etc.)\n"
                "  • ralentir la campagne d'environ 5-10 min par test slow\n\n"
                "Continuer ?",
            )
            if not proceed:
                self._log("Campagne annulée (tests `slow` refusés par l'utilisateur)")
                return
        self._log(f"Démarrage campagne: {len(selected)} test(s) sur {self._validated_device.host}")
        CampaignRunner(
            self, selected, self._validated_device,
            per_test_cb=self._on_test_done_live,
            on_done=self._on_campaign_done,
        )

    def _on_test_done_live(self, key: str, status: str, comment: str) -> None:
        """Called by CampaignRunner after each test — update the tree in real time."""
        self._test_results[key] = {
            "status": status, "comment": comment,
            "start": now_iso(), "finish": now_iso(),
        }
        # Marshal back to UI thread — redraw the row + log the outcome
        self.after(0, lambda: (self._redraw_leaf(key), self._log_test_result(key, status, comment)))

    def _on_campaign_done(self, results: dict[str, dict] | None) -> None:
        if results is None:
            self._log("Campagne annulée.", tag="dim")
            return
        # Already filled live via per_test_cb; just final counts.
        n_pass = sum(1 for r in self._test_results.values() if r["status"] == "PASSED")
        n_fail = sum(1 for r in self._test_results.values() if r["status"] == "FAILED")
        n_todo = sum(1 for r in self._test_results.values() if r["status"] == "TODO")
        overall_tag = "failed" if n_fail else ("passed" if n_pass else "todo")
        self._log(
            f"Campagne terminée — PASSED={n_pass} FAILED={n_fail} TODO={n_todo}",
            tag=overall_tag,
        )
        # Own report (HTML / Markdown / JSON / CSV) — no Jira or XRay involved.
        try:
            device = self._build_device_from_ui()
            key = self.device_key_var.get() or "device"
            campaign = f"{(self.catalog or {}).get('summary', 'Campaign')} — {datetime.now().strftime('%Y-%m-%d %H:%M')}"
            folder = write_reports(
                self._test_results, (self.catalog or {}).get("tests", []),
                Path(__file__).resolve().parent / "reports",
                campaign=campaign, device=device, device_key=key,
            )
            main_report = folder / "report.pdf"
            if not main_report.exists():  # no Chrome/Chromium: fall back to the HTML report
                main_report = folder / "report.html"
            self._log(f"Rapport écrit : {main_report}")
            if messagebox.askyesno("Rapport", f"Rapport généré :\n{main_report}\n\nL'ouvrir ?"):
                webbrowser.open(main_report.as_uri())
        except Exception as e:  # never lose the campaign because of the report
            self._log(f"Rapport non généré : {e}", tag="failed")

    # ─── JSON generation ───

    def _generate_json(self) -> None:
        if not self._test_results:
            messagebox.showinfo("Generate", "Aucun résultat à exporter. Lance une campagne d'abord.")
            return
        ts = now_iso()
        te_key = self._extract_te_key(self.te_link_var.get())
        project = (self.catalog or {}).get("project") if self.catalog else None
        summary = None if te_key else f"Campaign — {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        payload = build_xray_json(self._test_results, summary, ts, project, te_key)
        out_p = Path(self.out_path.get().strip())
        try:
            out_p.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception as e:
            messagebox.showerror("Generate", f"Write failed: {e}")
            return
        target = f"updating {te_key}" if te_key else "creating a new Test Execution"
        self._log(f"JSON écrit dans {out_p} ({len(self._test_results)} test(s), {target})")
        messagebox.showinfo("Generated", f"JSON saved:\n{out_p}\n\nMode: {target}")

    def _open_in_jira(self) -> None:
        if not self.jira:
            messagebox.showinfo("Open", "Jira base URL not configured (.env).")
            return
        te_key = self._extract_te_key(self.te_link_var.get())
        if not te_key:
            messagebox.showinfo("Open", "Renseigne d'abord un lien TestRun en haut.")
            return
        url = self.jira.issue_url(te_key)
        self._log(f"Opening {url}")
        webbrowser.open(url)


if __name__ == "__main__":
    XRayGUI().mainloop()
