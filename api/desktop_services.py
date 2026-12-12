"""Windows process and SQLite access for the desktop launcher."""

from __future__ import annotations

import codecs
import ctypes
import json
import os
import queue
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import closing
from pathlib import Path


def console_python() -> str:
    executable = Path(sys.executable)
    console = executable.with_name("python.exe")
    return str(console if console.is_file() else executable)


def find_ngrok(root: Path) -> str | None:
    executable = shutil.which("ngrok.exe")
    if executable:
        return executable
    bundled = root / "ngrok.exe"
    return str(bundled) if bundled.is_file() else None


def ngrok_configured(executable: str, root: Path) -> bool:
    try:
        result = subprocess.run(
            [executable, "config", "check"], cwd=root, timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def port_available() -> bool:
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 8000))
        except OSError:
            return False
    return True


def api_health() -> dict:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:8000/health", timeout=0.5) as response:
            data = json.load(response)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_queue_tables(path: Path) -> dict[str, list[dict]]:
    """Read only order and run metadata from a consistent SQLite snapshot."""
    snapshot: dict[str, list[dict]] = {"Orders": [], "Runs": []}
    if not path.is_file():
        return snapshot
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(automation_runs)")}
        if not columns:
            return snapshot
        optional = (
            name if name in columns else f"NULL AS {name}"
            for name in ("order_id", "save_started_at", "save_confirmed_at")
        )
        fields = f"run_id, status, updated_at, message, {', '.join(optional)}"
        snapshot["Runs"] = [
            dict(row) for row in db.execute(
                f"SELECT {fields} FROM automation_runs ORDER BY created_at DESC, run_id DESC LIMIT 150"
            )
        ]
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_orders'").fetchone():
            snapshot["Orders"] = [
                dict(row) for row in db.execute(
                    """SELECT orders.order_id, run.run_id, run.status, run.updated_at, run.message,
                              run.save_started_at, run.save_confirmed_at
                       FROM sales_orders AS orders
                       JOIN automation_runs AS run ON run.run_id = orders.latest_run_id
                       ORDER BY run.updated_at DESC, orders.order_id LIMIT 150"""
                )
            ]
    return snapshot


def keep_awake(enabled: bool) -> None:
    flags = 0x80000000 | (0x00000003 if enabled else 0)
    if not ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint32(flags)):
        raise OSError("Windows could not change the dashboard's wake state.")


def interrupt_console(pid: int) -> bool:
    """Run in a helper process so the dashboard never joins a service's console."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FreeConsole()
    if not kernel.AttachConsole(pid):
        return False
    try:
        handler = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint32)(lambda _event: 1)
        if not kernel.SetConsoleCtrlHandler(handler, True):
            return False
        sent = bool(kernel.GenerateConsoleCtrlEvent(1, 0))  # CTRL_BREAK_EVENT
        if sent:
            time.sleep(0.2)
        return sent
    finally:
        kernel.FreeConsole()


class ServiceConsole:
    """A hidden service with line input, streamed output and console interrupt."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.process: subprocess.Popen[bytes] | None = None
        self.events: queue.SimpleQueue[tuple[str, str | int]] = queue.SimpleQueue()
        self._input: queue.Queue[bytes | None] | None = None
        self.stopping = False

    @property
    def active(self) -> bool:
        return self.process is not None

    def start(self, command: list[str]) -> None:
        if self.active:
            return
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        process = subprocess.Popen(
            command,
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            startupinfo=startup,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        self.process = process
        self.stopping = False
        self._input = queue.Queue(maxsize=32)
        threading.Thread(target=self._write_input, args=(process, self._input), daemon=True).start()
        threading.Thread(target=self._read_output, args=(process, self._input), daemon=True).start()

    def _read_output(
        self, process: subprocess.Popen[bytes], input_queue: queue.Queue[bytes | None]
    ) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        assert process.stdout is not None
        try:
            with process.stdout:
                while chunk := process.stdout.read(4096):
                    self.events.put(("output", decoder.decode(chunk)))
        except OSError as exc:
            self.events.put(("output", f"\nConsole output stopped ({type(exc).__name__}).\n"))
        finally:
            tail = decoder.decode(b"", final=True)
            if tail:
                self.events.put(("output", tail))
            self.events.put(("exit", process.wait()))
            try:
                input_queue.put_nowait(None)
            except queue.Full:
                pass

    @staticmethod
    def _write_input(
        process: subprocess.Popen[bytes], input_queue: queue.Queue[bytes | None]
    ) -> None:
        assert process.stdin is not None
        with process.stdin:
            while (data := input_queue.get()) is not None:
                try:
                    process.stdin.write(data)
                except OSError:
                    break

    def send(self, line: str) -> bool:
        if not self.active or self.stopping or self._input is None:
            return False
        try:
            self._input.put_nowait((line + "\n").encode("utf-8"))
        except queue.Full:
            return False
        return True

    def stop(self) -> None:
        process = self.process
        if process is None or self.stopping:
            return
        self.stopping = True
        if self._input is not None:
            try:
                self._input.put_nowait(None)
            except queue.Full:
                pass
        threading.Thread(target=self._interrupt, args=(process,), daemon=True).start()

    def _interrupt(self, process: subprocess.Popen[bytes]) -> None:
        try:
            if process.poll() is not None:
                return
            result = subprocess.run(
                [console_python(), "-m", "api.desktop_services", str(process.pid)],
                cwd=self.root,
                creationflags=subprocess.CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            if result.returncode and process.poll() is None:
                self.events.put(("stop_error", "Windows could not interrupt the service. Try Stop again."))
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.events.put(("stop_error", f"Could not stop the service ({type(exc).__name__})."))

    def finished(self) -> None:
        self.process = None
        self.stopping = False
        self._input = None


if __name__ == "__main__":
    raise SystemExit(0 if len(sys.argv) == 2 and interrupt_console(int(sys.argv[1])) else 1)
