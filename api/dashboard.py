"""Single-window FACT service consoles and read-only order/run browser."""

from __future__ import annotations

import argparse
import json
import os
import queue
import sqlite3
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from core.config import load_env, project_root

from .desktop_services import (
    ServiceConsole,
    api_health,
    console_python,
    find_ngrok,
    keep_awake,
    ngrok_configured,
    port_available,
    read_queue_tables,
)


BACKGROUND = "#060e19"
HEADER = "#0a1625"
PANEL = "#0f2033"
CONSOLE = "#07121f"
BORDER = "#294b65"
TRACE = "#479cbb"
TEXT = "#e6f5ff"
MUTED = "#94b2c8"
ACCENT = "#7be5ff"
ACTIVE_SURFACE = "#173b53"
AMBER = "#f2c376"
RED = "#fb9a9a"

MONO_FONT = ("Cascadia Mono", 10)
WINDOW_OPACITY = 0.99


def apply_native_titlebar(window: tk.Tk) -> None:
    """Set the dashboard's Windows caption colors before the window is shown."""
    if os.name != "nt":
        return

    import ctypes
    from ctypes import wintypes

    try:
        set_attribute = ctypes.WinDLL("dwmapi").DwmSetWindowAttribute
    except (OSError, AttributeError):
        return
    set_attribute.argtypes = (
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    )
    set_attribute.restype = wintypes.LONG

    def colorref(color: str) -> wintypes.DWORD:
        red, green, blue = (channel >> 8 for channel in window.winfo_rgb(color))
        return wintypes.DWORD(red | (green << 8) | (blue << 16))

    window.update_idletasks()
    frame = int(window.wm_frame(), 0)
    attributes = (
        (20, wintypes.BOOL(True)),  # DWMWA_USE_IMMERSIVE_DARK_MODE
        (35, colorref(HEADER)),     # DWMWA_CAPTION_COLOR
        (36, colorref(TEXT)),       # DWMWA_TEXT_COLOR
    )
    for attribute, value in attributes:
        set_attribute(frame, attribute, ctypes.byref(value), ctypes.sizeof(value))


def panel_icon(parent, kind):
    icon = tk.Canvas(
        parent, width=34, height=34, bg=PANEL, highlightthickness=0, borderwidth=0,
    )
    icon.create_polygon(
        0, 0, 26, 0, 33, 7, 33, 33, 7, 33, 0, 26,
        fill="#102c40", outline=TRACE,
    )
    strokes = {
        "api": ((8, 12, 14, 17, 8, 22), (17, 22, 26, 22)),
        "worker": ((8, 10, 26, 10, 26, 21, 8, 21, 8, 10), (17, 21, 17, 26), (12, 26, 22, 26)),
        "ngrok": ((7, 19, 14, 12, 20, 12), (14, 22, 20, 22, 27, 15), (13, 20, 21, 14)),
        "database": ((8, 14, 8, 24, 17, 27, 26, 24, 26, 14), (8, 19, 17, 22, 26, 19)),
    }
    for points in strokes[kind]:
        icon.create_line(*points, fill=ACCENT, width=2, joinstyle=tk.ROUND)
    if kind == "database":
        icon.create_oval(8, 8, 26, 16, outline=ACCENT, width=2)
    return icon


class StatusBadge(tk.Frame):
    def __init__(self, parent, text, *, pady=4):
        super().__init__(parent, bg=CONSOLE, highlightbackground=BORDER, highlightthickness=1)
        self.indicator = tk.Canvas(
            self, width=12, height=12, bg=CONSOLE, highlightthickness=0, borderwidth=0,
        )
        self.indicator.pack(side="left", padx=(7, 4))
        self.light = self.indicator.create_polygon(6, 1, 11, 6, 6, 11, 1, 6, fill=MUTED)
        self.label = ttk.Label(self, text=text, style="Badge.TLabel")
        self.label.pack(side="left", padx=(0, 8), pady=pady)

    def set_status(self, text, color):
        self.indicator.itemconfigure(self.light, fill=color)
        self.label.configure(text=text, foreground=color)


class DashboardPanel(tk.Frame):
    def __init__(self, parent):
        super().__init__(parent, background=PANEL, highlightbackground=BORDER, highlightthickness=1)
        trim = tk.Canvas(self, height=6, bg=PANEL, borderwidth=0, highlightthickness=0)
        trim.pack(fill="x")
        trim.bind("<Configure>", self._draw_trim)

    @staticmethod
    def _draw_trim(event):
        canvas = event.widget
        width = event.width
        if width < 95:
            return
        canvas.delete("all")
        canvas.create_line(0, 1, 34, 1, 39, 5, 59, 5, fill=ACCENT, width=2)
        canvas.create_line(width - 47, 5, width - 22, 5, width - 17, 1, width, 1, fill=TRACE)


class ServicePanel(DashboardPanel):
    def __init__(self, parent, name, process, start, on_url=None, *, icon="api"):
        super().__init__(parent)
        self.process = process
        self.on_url = on_url
        self._line = ""
        self.stop_at = 0.0

        header = ttk.Frame(self, style="Panel.TFrame", padding=(13, 8, 13, 11))
        header.pack(fill="x")
        panel_icon(header, icon).pack(side="left", padx=(0, 9))
        identity = ttk.Frame(header, style="Panel.TFrame")
        identity.pack(side="left")
        ttk.Label(identity, text=name, style="PanelTitle.TLabel").pack(anchor="w")
        self.state = StatusBadge(identity, "Stopped", pady=1)
        self.state.pack(anchor="w", pady=(2, 0))
        self.stop_button = ttk.Button(
            header, text="Stop", command=self.stop, width=5, style="Compact.TButton",
        )
        self.stop_button.pack(side="right")
        self.start_button = ttk.Button(
            header, text="Start", command=start, width=5, style="Compact.TButton",
        )
        self.start_button.pack(side="right", padx=(0, 6))

        frame = tk.Frame(self, background=CONSOLE, highlightbackground=BORDER, highlightthickness=1)
        frame.pack(fill="both", expand=True, padx=12)
        tk.Frame(frame, bg=TRACE, width=2).pack(side="left", fill="y")
        self.output = tk.Text(
            frame, bg=CONSOLE, fg=TEXT, font=MONO_FONT,
            selectbackground=ACTIVE_SURFACE, selectforeground=TEXT,
            borderwidth=0, highlightthickness=0,
            padx=10, pady=8, wrap="word", height=6, width=30, state="disabled",
        )
        scrollbar = ttk.Scrollbar(frame, command=self.output.yview)
        self.output.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.output.pack(side="left", fill="both", expand=True)
        self.output.tag_configure("notice", foreground=ACCENT)
        self.output.tag_configure("error", foreground=RED)
        self.output.bind("<Control-a>", self._select_output)

        controls = ttk.Frame(self, style="Panel.TFrame", padding=(12, 9))
        controls.pack(fill="x")
        ttk.Label(controls, text="›", style="Prompt.TLabel").pack(side="left", padx=(0, 7))
        self.input = ttk.Entry(controls, font=MONO_FONT)
        self.input.pack(side="left", fill="x", expand=True)
        self.input.bind("<Return>", self.send)
        self.send_button = ttk.Button(controls, text="Send", command=self.send, width=7)
        self.send_button.pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Clear", command=self.clear, width=7).pack(side="right", padx=(6, 0))
        self.set_state("Stopped")

    def _select_output(self, _event):
        self.output.tag_add("sel", "1.0", "end-1c")
        return "break"

    def set_state(self, label, color=MUTED):
        self.state.set_status(label, color)
        self.start_button.configure(state="disabled" if self.process.active else "normal")
        self.stop_button.configure(
            state="normal" if self.process.active and not self.process.stopping else "disabled"
        )
        input_state = "normal" if self.process.active and not self.process.stopping else "disabled"
        self.send_button.configure(state=input_state)
        self.input.configure(state=input_state)

    def write(self, text, tag=None):
        follow = self.output.yview()[1] >= 0.995
        self.output.configure(state="normal")
        self.output.insert("end", text, tag)
        lines = int(self.output.index("end-1c").split(".")[0])
        if lines > 4000:
            self.output.delete("1.0", f"{lines - 3500}.0")
        if follow:
            self.output.see("end")
        self.output.configure(state="disabled")

    def clear(self):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.configure(state="disabled")

    def send(self, _event=None):
        line = self.input.get()
        if self.process.send(line):
            self.input.delete(0, "end")
            self.write(line + "\n", "notice")
        return "break"

    def start(self, command):
        self._line = ""
        try:
            self.process.start(command)
        except OSError as exc:
            self.write(f"\nCould not start the service: {exc}\n", "error")
            self.set_state("Start failed", RED)
        else:
            self.write("\nService started.\n", "notice")
            self.set_state("Running", ACCENT)

    def stop(self):
        if self.process.active and not self.process.stopping:
            self.process.stop()
            self.stop_at = time.monotonic()
            self.set_state("Stopping", AMBER)

    def _write_tunnel_output(self, chunk):
        lines = (self._line + chunk).splitlines(keepends=True)
        self._line = lines.pop() if lines and not lines[-1].endswith("\n") else ""
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                self.write(line)
                continue
            if not isinstance(record, dict):
                self.write(line)
                continue
            url = record.get("url")
            if isinstance(url, str) and url.startswith("https://"):
                self.on_url(url)
            level = str(record.get("lvl", "info"))
            message = record.get("msg", "")
            extra = record.get("err") or url or ""
            detail = f"  {extra}" if extra else ""
            self.write(f"{level.upper():<5} {message}{detail}\n", "error" if level == "eror" else None)

    def drain(self):
        for _ in range(100):
            try:
                kind, value = self.process.events.get_nowait()
            except queue.Empty:
                break
            if kind == "output":
                chunk = str(value).replace("\r", "")
                if self.on_url is not None:
                    self._write_tunnel_output(chunk)
                else:
                    self.write(chunk)
            elif kind == "exit":
                if self._line:
                    self.write(self._line + "\n")
                    self._line = ""
                requested = self.process.stopping
                self.process.finished()
                stopped = requested or value == 0
                self.write(f"\nService exited ({value}).\n", "notice" if stopped else "error")
                self.set_state("Stopped" if stopped else "Exited", MUTED if stopped else RED)
                if self.on_url is not None:
                    self.on_url("")
            elif kind == "stop_error" and self.process.active:
                self.process.stopping = False
                self.write(f"\n{value}\n", "error")
                self.set_state("Still running", AMBER)
        if self.process.stopping and time.monotonic() - self.stop_at > 10:
            self.process.stopping = False
            self.write("\nThe service is still stopping. You can try Stop again.\n", "notice")
            self.set_state("Still running", AMBER)


class QueuePanel(DashboardPanel):
    def __init__(self, parent):
        super().__init__(parent)
        self.tables = {"Orders": [], "Runs": []}
        self.rows = {}
        self.selected = {}

        header = ttk.Frame(self, style="Panel.TFrame", padding=(13, 8, 13, 11))
        header.pack(fill="x")
        panel_icon(header, "database").pack(side="left", padx=(0, 9))
        identity = ttk.Frame(header, style="Panel.TFrame")
        identity.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Label(identity, text="Database", style="PanelTitle.TLabel").pack(anchor="w")
        self.label = ttk.Label(identity, style="Panel.TLabel")
        self.label.pack(anchor="w", pady=(4, 2))
        self.tab = tk.StringVar(value="Orders")
        tabs = tk.Frame(header, bg=BORDER, padx=1, pady=1)
        tabs.pack(side="right")
        for name in ("Orders", "Runs"):
            ttk.Radiobutton(
                tabs, text=name, value=name, variable=self.tab, style="Tab.TRadiobutton", width=7,
                command=self.show,
            ).pack(side="left")

        frame = tk.Frame(self, bg=CONSOLE, highlightbackground=BORDER, highlightthickness=1)
        frame.pack(fill="both", expand=True, padx=12)
        self.tree = ttk.Treeview(
            frame, columns=("order", "state", "run", "updated"), show="headings",
            style="Queue.Treeview", selectmode="browse", height=5,
        )
        for key, title, width in (
            ("order", "Order ID", 86), ("state", "Status", 100),
            ("run", "Run ID", 114), ("updated", "Updated", 81),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=50)
        scrollbar = ttk.Scrollbar(frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        for tag, color in (
            ("succeeded", ACCENT), ("running", "#b0eeff"), ("queued", MUTED),
            ("needs_review", AMBER), ("stopped", AMBER), ("blocked", AMBER), ("failed", RED),
        ):
            self.tree.tag_configure(tag, foreground=color)
        self.tree.tag_configure("alternate", background="#0c1a29")
        self.tree.bind("<<TreeviewSelect>>", self._selection)

        details = ttk.Frame(self, style="Panel.TFrame", padding=(12, 8))
        details.pack(fill="x")
        self.copy = ttk.Button(details, text="Copy run ID", command=self.copy_run, state="disabled")
        self.copy.pack(side="right")
        self.detail = ttk.Label(details, style="Panel.TLabel", wraplength=360)
        self.detail.pack(side="left", fill="x", expand=True, padx=(0, 6))
        details.bind("<Configure>", lambda event: self.detail.configure(wraplength=max(90, event.width - 145)))
        self.show()

    def update_tables(self, tables, error=""):
        changed = tables != self.tables
        if not error:
            self.tables = tables
            if changed:
                self.show()
        else:
            self.label.configure(text=error)
        if not error:
            self.label.configure(text=f"{len(self.tables[self.tab.get()])} shown")

    def show(self):
        state = self.tab.get()
        self.tree.heading("run", text="Latest run" if state == "Orders" else "Run ID")
        self.rows = {record["run_id"]: record for record in self.tables[state]}
        current = self.tree.get_children()
        if current:
            self.tree.delete(*current)
        for index, (run_id, record) in enumerate(self.rows.items()):
            timestamp = record["updated_at"]
            try:
                updated = datetime.fromisoformat(timestamp).astimezone().strftime("%b %d %H:%M")
            except (ValueError, TypeError):
                updated = timestamp or ""
            status = record["status"]
            tags = (status, "alternate") if index % 2 else (status,)
            self.tree.insert(
                "", "end", iid=run_id, tags=tags,
                values=(record["order_id"] or "—", status.replace("_", " "), run_id[:12], updated),
            )
        selected = self.selected.get(state)
        if selected in self.rows:
            self.tree.selection_set(selected)
        self.label.configure(text=f"{len(self.rows)} shown")
        self._selection()

    def _selection(self, _event=None):
        selection = self.tree.selection()
        record = self.rows.get(selection[0]) if selection else None
        if record:
            self.selected[self.tab.get()] = record["run_id"]
        self.copy.configure(state="normal" if record else "disabled")
        self.detail.configure(text=record["message"] if record else "")

    def copy_run(self):
        selection = self.tree.selection()
        if selection:
            self.clipboard_clear()
            self.clipboard_append(selection[0])


class Dashboard:
    def __init__(self, window, *, autostart=True):
        self.window = window
        self.root = project_root()
        self.db_path = self.root / "data" / "api_runs.sqlite3"
        self.ready = {}
        self.results = queue.SimpleQueue()
        self.tunnel_deadline = None
        self.closing = None
        self.controls = {}
        self.url = tk.StringVar()
        self.awake = tk.BooleanVar(value=True)
        self._configure_style()

        window.title("FACT Automation")
        window.configure(background=BACKGROUND)
        window.attributes("-alpha", WINDOW_OPACITY)
        width = min(1320, max(900, window.winfo_screenwidth() - 120))
        height = min(850, max(660, window.winfo_screenheight() - 110))
        window.geometry(f"{width}x{height}")
        window.minsize(860, 620)
        window.protocol("WM_DELETE_WINDOW", self.close)

        tk.Frame(window, bg=TRACE, height=2).pack(fill="x")
        header = ttk.Frame(window, style="Header.TFrame", padding=(23, 13, 23, 9))
        header.pack(fill="x")
        mark = tk.Canvas(header, width=46, height=46, bg=HEADER, highlightthickness=0, borderwidth=0)
        mark.pack(side="left", padx=(0, 13))
        mark.create_polygon(
            23, 2, 42, 12, 42, 34, 23, 44, 4, 34, 4, 12,
            fill=ACTIVE_SURFACE, outline=ACCENT, width=2,
        )
        mark.create_oval(14, 14, 32, 32, outline=TRACE, width=2)
        mark.create_polygon(23, 17, 29, 23, 23, 29, 17, 23, fill=ACCENT)
        ttk.Label(header, text="FACT Automation", style="Title.TLabel").pack(side="left")
        ttk.Button(header, text="Stop all", command=self.stop_all).pack(side="right")
        ttk.Button(header, text="Start all", command=self.start_all, style="Primary.TButton").pack(
            side="right", padx=8
        )
        ttk.Checkbutton(header, text="Keep awake", variable=self.awake, command=self._set_awake).pack(
            side="right", padx=12
        )

        status = ttk.Frame(window, style="Header.TFrame", padding=(23, 0, 23, 12))
        status.pack(fill="x")
        self.queue_status = StatusBadge(status, "Queue offline")
        self.queue_status.pack(side="left")
        self.tunnel_url = ttk.Entry(
            status, textvariable=self.url, state="readonly", width=42, font=MONO_FONT,
        )
        self.tunnel_url.pack(side="right", padx=(8, 0))
        self.copy_url = ttk.Button(status, text="Copy tunnel URL", command=self._copy_url, state="disabled")
        self.copy_url.pack(side="right")

        tk.Frame(window, bg=BORDER, height=1).pack(fill="x")
        grid = ttk.Frame(window, padding=(17, 10, 17, 12))
        grid.pack(fill="both", expand=True)
        for index in (0, 1):
            grid.columnconfigure(index, weight=1, uniform="columns")
            grid.rowconfigure(index, weight=1, uniform="rows")
        for name, title, row, column in (
            ("api", "API", 0, 0), ("worker", "Desktop worker", 0, 1), ("ngrok", "ngrok tunnel", 1, 0),
        ):
            panel = ServicePanel(
                grid, title, ServiceConsole(self.root), lambda key=name: self.start_service(key),
                on_url=self._set_url if name == "ngrok" else None,
                icon=name,
            )
            panel.grid(row=row, column=column, sticky="nsew", padx=6, pady=6)
            self.controls[name] = panel
        self.database = QueuePanel(grid)
        self.database.grid(row=1, column=1, sticky="nsew", padx=6, pady=6)

        self._set_awake()
        apply_native_titlebar(window)
        self.refresh()
        self.tick()
        if autostart:
            window.after(80, self.start_all)

    def _configure_style(self):
        style = ttk.Style(self.window)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background=BACKGROUND, foreground=TEXT)
        style.configure("Header.TFrame", background=HEADER)
        style.configure("Title.TLabel", background=HEADER, font=("Segoe UI Semibold", 24))
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Panel.TLabel", background=PANEL, foreground=MUTED)
        style.configure("PanelTitle.TLabel", background=PANEL, font=("Segoe UI Semibold", 13))
        style.configure("Badge.TLabel", background=CONSOLE, foreground=MUTED, font=MONO_FONT)
        style.configure("Prompt.TLabel", background=PANEL, foreground=ACCENT, font=("Cascadia Mono", 14))
        style.configure(
            "TButton", background=PANEL, bordercolor=BORDER, lightcolor=PANEL,
            darkcolor=PANEL, focuscolor=ACCENT, padding=(10, 5),
        )
        style.map(
            "TButton", background=[("pressed", "#1c4a63"), ("active", ACTIVE_SURFACE)],
            foreground=[("disabled", "#68869e")],
            bordercolor=[("focus", ACCENT), ("active", TRACE)],
        )
        style.configure("Compact.TButton", padding=(6, 4))
        style.configure(
            "Primary.TButton", background=ACCENT, foreground=BACKGROUND, bordercolor=ACCENT,
            lightcolor=ACCENT, darkcolor=ACCENT, focuscolor=BACKGROUND, padding=(14, 6),
        )
        style.map(
            "Primary.TButton",
            background=[("pressed", "#55c6e4"), ("active", "#b2efff")],
            bordercolor=[("focus", "#b2efff"), ("active", "#b2efff")],
        )
        style.configure("TCheckbutton", background=HEADER, foreground=MUTED, focuscolor=ACCENT)
        style.map("TCheckbutton", background=[("active", HEADER)], foreground=[("active", TEXT)])
        style.configure(
            "TEntry", fieldbackground=CONSOLE, bordercolor=BORDER, lightcolor=CONSOLE,
            darkcolor=CONSOLE, insertcolor=ACCENT, padding=6,
        )
        style.map("TEntry", fieldbackground=[("readonly", CONSOLE), ("disabled", CONSOLE)])
        style.layout("Tab.TRadiobutton", style.layout("TButton"))
        style.configure(
            "Tab.TRadiobutton", background=CONSOLE, bordercolor=CONSOLE, lightcolor=CONSOLE,
            darkcolor=CONSOLE, focuscolor=ACCENT, padding=(6, 5),
        )
        style.map(
            "Tab.TRadiobutton", background=[("selected", ACTIVE_SURFACE), ("active", PANEL)],
            foreground=[("selected", ACCENT), ("active", TEXT)],
            bordercolor=[("focus", ACCENT), ("selected", TRACE)],
        )
        style.configure(
            "Queue.Treeview", background=CONSOLE, fieldbackground=CONSOLE,
            borderwidth=0, rowheight=29, font=MONO_FONT,
        )
        style.configure(
            "Queue.Treeview.Heading", background="#10293c", foreground=TEXT, bordercolor=BORDER,
            lightcolor="#10293c", darkcolor="#10293c", font=("Segoe UI Semibold", 10), padding=6,
        )
        style.map("Queue.Treeview", background=[("selected", ACTIVE_SURFACE)], foreground=[("selected", TEXT)])
        style.configure(
            "Vertical.TScrollbar", background=BORDER, troughcolor=CONSOLE, bordercolor=CONSOLE,
            lightcolor=BORDER, darkcolor=BORDER, arrowcolor=MUTED,
        )
        style.map("Vertical.TScrollbar", background=[("active", TRACE)])

    def _set_awake(self):
        try:
            keep_awake(self.awake.get())
        except OSError as exc:
            self.awake.set(False)
            self.controls["worker"].write(f"\n{exc}\n", "error")

    def _set_url(self, url):
        self.url.set(url)
        self.copy_url.configure(state="normal" if url else "disabled")

    def _copy_url(self):
        self.window.clipboard_clear()
        self.window.clipboard_append(self.url.get())

    def start_service(self, name):
        panel = self.controls[name]
        if panel.process.active or self.closing is not None:
            return
        python = console_python()
        if name == "api":
            if not os.getenv("FACT_API_KEY", "").strip():
                panel.write("Set FACT_API_KEY in the project .env before starting the API.\n", "error")
                return
            if not port_available():
                panel.write("Port 8000 is in use. Stop the other API instance first.\n", "error")
                return
            command = [python, "-u", "-m", "uvicorn", "api.api:app", "--host", "127.0.0.1", "--port", "8000"]
        elif name == "worker":
            command = [python, "-u", "-m", "api.workers"]
        else:
            ngrok = find_ngrok(self.root)
            if not ngrok:
                panel.write("Install ngrok or put ngrok.exe in the project folder or on PATH.\n", "error")
                return
            if not self.ready.get("desktop_worker_online") or not all(
                self.controls[key].process.active for key in ("api", "worker")
            ):
                panel.write("Start the API and worker before opening the tunnel.\n", "error")
                return
            command = [ngrok, "http", "8000", "--log=stdout", "--log-format=json"]
        panel.start(command)

    def start_all(self):
        tunnel = self.controls["ngrok"]
        if not tunnel.process.active:
            ngrok = find_ngrok(self.root)
            if not ngrok or not ngrok_configured(ngrok, self.root):
                tunnel.write(
                    "Install ngrok and configure it for this Windows account, then use Start all.\n",
                    "error",
                )
                return
        self.start_service("api")
        if not self.controls["api"].process.active:
            return
        self.start_service("worker")
        if self.controls["worker"].process.active and not self.controls["ngrok"].process.active:
            self.tunnel_deadline = time.monotonic() + 60

    def stop_all(self):
        self.tunnel_deadline = None
        for name in ("ngrok", "worker", "api"):
            self.controls[name].stop()

    def close(self):
        self.closing = time.monotonic()
        self.stop_all()

    def refresh(self):
        def collect():
            health = api_health()
            try:
                tables = read_queue_tables(self.db_path)
                error = ""
            except sqlite3.Error:
                tables = {}
                error = "Database temporarily unavailable"
            self.results.put((health, tables, error))
        threading.Thread(target=collect, daemon=True).start()

    def tick(self):
        for panel in self.controls.values():
            panel.drain()
        try:
            health, tables, error = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.ready = health
            self.database.update_tables(tables, error)
            if health.get("queue_paused"):
                text, color = "Queue paused · use worker Option 3", AMBER
            elif health.get("desktop_worker_online"):
                text, color = "Queue ready", ACCENT
            elif health:
                text, color = "Worker offline", AMBER
            else:
                text, color = "Queue offline", MUTED
            self.queue_status.set_status(text, color)
            self.window.after(1000, self.refresh)

        if self.tunnel_deadline is not None:
            if self.ready.get("desktop_worker_online"):
                self.tunnel_deadline = None
                self.start_service("ngrok")
            elif time.monotonic() >= self.tunnel_deadline:
                self.tunnel_deadline = None
                self.controls["ngrok"].write("API and worker readiness timed out.\n", "error")

        if self.closing is not None:
            if not any(panel.process.active for panel in self.controls.values()):
                if self.awake.get():
                    keep_awake(False)
                self.window.destroy()
                return
            if time.monotonic() - self.closing > 11:
                self.closing = None
                self.controls["worker"].write("\nClose is waiting for services to stop.\n", "notice")
        self.window.after(80, self.tick)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--idle", action="store_true", help="open the dashboard without starting services")
    args = parser.parse_args()
    load_env()
    window = tk.Tk()
    window.withdraw()
    Dashboard(window, autostart=not args.idle)
    window.deiconify()
    window.mainloop()


if __name__ == "__main__":
    main()
