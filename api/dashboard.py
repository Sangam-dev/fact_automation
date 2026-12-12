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


BACKGROUND = "#071320"
PANEL = "#0c2134"
CONSOLE = "#081927"
BORDER = "#254a64"
TEXT = "#e5f6ff"
MUTED = "#9ab9cd"
ACCENT = "#57d9ff"
AMBER = "#f2c376"
RED = "#fb9a9a"


class ServicePanel(tk.Frame):
    def __init__(self, parent, name, process, start, on_url=None):
        super().__init__(parent, background=PANEL, highlightbackground=BORDER, highlightthickness=1)
        self.process = process
        self.on_url = on_url
        self._line = ""
        self.stop_at = 0.0

        header = ttk.Frame(self, style="Panel.TFrame", padding=(13, 11))
        header.pack(fill="x")
        ttk.Label(header, text=name, style="PanelTitle.TLabel").pack(side="left")
        self.state = ttk.Label(header, text="Stopped", style="Panel.TLabel")
        self.state.pack(side="left", padx=11)
        self.stop_button = ttk.Button(header, text="Stop", command=self.stop, width=7)
        self.stop_button.pack(side="right")
        self.start_button = ttk.Button(header, text="Start", command=start, width=7)
        self.start_button.pack(side="right", padx=(0, 6))

        frame = tk.Frame(self, background=CONSOLE)
        frame.pack(fill="both", expand=True, padx=12)
        self.output = tk.Text(
            frame, bg=CONSOLE, fg=TEXT, font=("Cascadia Mono", 10),
            selectbackground="#24506d", borderwidth=0, highlightthickness=0,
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
        self.input = ttk.Entry(controls, font=("Cascadia Mono", 10))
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
        self.state.configure(text=label, foreground=color)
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


class QueuePanel(tk.Frame):
    def __init__(self, parent):
        super().__init__(parent, background=PANEL, highlightbackground=BORDER, highlightthickness=1)
        self.tables = {"Orders": [], "Runs": []}
        self.rows = {}
        self.selected = {}

        header = ttk.Frame(self, style="Panel.TFrame", padding=(13, 11))
        header.pack(fill="x")
        ttk.Label(header, text="Database", style="PanelTitle.TLabel").pack(side="left")
        self.label = ttk.Label(header, style="Panel.TLabel")
        self.label.pack(side="left", padx=11)
        self.tab = tk.StringVar(value="Orders")
        for name in ("Runs", "Orders"):
            ttk.Radiobutton(
                header, text=name, value=name, variable=self.tab, style="Tab.TRadiobutton",
                command=self.show,
            ).pack(side="right", padx=(4, 0))

        frame = ttk.Frame(self, style="Panel.TFrame")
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
        for run_id, record in self.rows.items():
            timestamp = record["updated_at"]
            try:
                updated = datetime.fromisoformat(timestamp).astimezone().strftime("%b %d %H:%M")
            except (ValueError, TypeError):
                updated = timestamp or ""
            status = record["status"]
            self.tree.insert(
                "", "end", iid=run_id, tags=(status,),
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
        self.awake = tk.BooleanVar()
        self._configure_style()

        window.title("FACT Automation")
        window.configure(background=BACKGROUND)
        width = min(1320, max(900, window.winfo_screenwidth() - 120))
        height = min(850, max(660, window.winfo_screenheight() - 110))
        window.geometry(f"{width}x{height}")
        window.minsize(860, 620)
        window.protocol("WM_DELETE_WINDOW", self.close)
        header = ttk.Frame(window, padding=(21, 15, 21, 10))
        header.pack(fill="x")
        ttk.Label(header, text="FACT Automation", style="Title.TLabel").pack(side="left")
        ttk.Button(header, text="Stop all", command=self.stop_all).pack(side="right")
        ttk.Button(header, text="Start all", command=self.start_all, style="Primary.TButton").pack(
            side="right", padx=8
        )
        ttk.Checkbutton(header, text="Keep awake", variable=self.awake, command=self._set_awake).pack(
            side="right", padx=12
        )

        status = ttk.Frame(window, padding=(22, 0, 22, 12))
        status.pack(fill="x")
        self.queue_status = ttk.Label(status, text="Queue offline", style="Muted.TLabel")
        self.queue_status.pack(side="left")
        self.tunnel_url = ttk.Entry(status, textvariable=self.url, state="readonly", width=42)
        self.tunnel_url.pack(side="right", padx=(8, 0))
        self.copy_url = ttk.Button(status, text="Copy tunnel URL", command=self._copy_url, state="disabled")
        self.copy_url.pack(side="right")

        grid = ttk.Frame(window, padding=(18, 0, 18, 13))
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
            )
            panel.grid(row=row, column=column, sticky="nsew", padx=5, pady=5)
            self.controls[name] = panel
        self.database = QueuePanel(grid)
        self.database.grid(row=1, column=1, sticky="nsew", padx=5, pady=5)

        self.refresh()
        self.tick()
        if autostart:
            window.after(80, self.start_all)

    def _configure_style(self):
        style = ttk.Style(self.window)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background=BACKGROUND, foreground=TEXT)
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 24))
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Panel.TLabel", background=PANEL, foreground=MUTED)
        style.configure("PanelTitle.TLabel", background=PANEL, font=("Segoe UI Semibold", 13))
        style.configure("TButton", background=PANEL, bordercolor=BORDER, padding=(9, 5))
        style.map("TButton", background=[("active", "#173954")], foreground=[("disabled", "#7395ab")])
        style.configure("Primary.TButton", background=ACCENT, foreground=BACKGROUND, bordercolor=ACCENT)
        style.map("Primary.TButton", background=[("active", "#92e9ff")])
        style.configure("TEntry", fieldbackground=CONSOLE, bordercolor=BORDER, padding=5)
        style.map("TEntry", fieldbackground=[("readonly", CONSOLE), ("disabled", CONSOLE)])
        style.configure(
            "Tab.TRadiobutton", background=CONSOLE, bordercolor=BORDER, padding=(9, 5),
            indicatorrelief="flat", indicatormargin=0,
        )
        style.map("Tab.TRadiobutton", foreground=[("selected", ACCENT)])
        style.configure(
            "Queue.Treeview", background=CONSOLE, fieldbackground=CONSOLE,
            borderwidth=0, rowheight=27,
        )
        style.configure("Queue.Treeview.Heading", background="#15344b", foreground=TEXT, padding=6)
        style.map("Queue.Treeview", background=[("selected", "#1c435a")], foreground=[("selected", TEXT)])
        style.configure("Vertical.TScrollbar", background=BORDER, troughcolor=CONSOLE, bordercolor=CONSOLE)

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
            self.queue_status.configure(text=text, foreground=color)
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
    Dashboard(window, autostart=not args.idle)
    window.mainloop()


if __name__ == "__main__":
    main()
