"""Small, explicit confirmation dialogs for safety-sensitive recovery."""

from __future__ import annotations

import logging
from contextlib import nullcontext

from core.safety.controller import SafetyController

logger = logging.getLogger(__name__)


def confirm_timeout_restart_dialog(
    automation: str, *, controller: SafetyController | None = None
) -> bool:
    """Ask whether to discard local progress and restart after FACT times out.

    A missing or unavailable GUI is a No: this function never authorizes a
    restart unless the user explicitly clicks Yes.
    """
    root = None
    dialog = None
    answer = False
    try:
        import tkinter as tk
        from tkinter import ttk

        from desktop.windows.topmost import keep_above_topmost
    except ImportError:
        logger.exception("timeout restart confirmation dialog unavailable")
        return False

    try:
        root = tk.Tk()
        root.withdraw()
        dialog = tk.Toplevel(root)
        dialog.title("FACT session expired")
        dialog.resizable(False, False)
        dialog.attributes("-topmost", True)

        content = ttk.Frame(dialog, padding=(20, 16))
        content.pack(fill="both", expand=True)
        ttk.Label(
            content,
            text=f"Automation: {automation}",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 10))
        ttk.Label(
            content,
            text=(
                "FACT logged out after 10 minutes. This run has recorded steps, "
                "but we cannot tell whether the order was saved.\n\n"
                "Yes: acknowledge the timeout, clear this automation's local "
                "progress, and start again from login. This may create a duplicate "
                "if the previous order was already saved.\n\n"
                "No: leave FACT and the saved progress unchanged, and stop.\n\n"
                "Start a fresh run?"
            ),
            wraplength=520,
            justify="left",
        ).pack(anchor="w")

        buttons = ttk.Frame(content)
        buttons.pack(fill="x", pady=(18, 0))

        def choose(value: bool) -> None:
            nonlocal answer
            answer = value
            if dialog is not None and dialog.winfo_exists():
                try:
                    dialog.grab_release()
                except tk.TclError:
                    pass
                dialog.destroy()

        no_button = ttk.Button(buttons, text="No", command=lambda: choose(False))
        no_button.pack(side="right", padx=(8, 0))
        yes_button = ttk.Button(buttons, text="Yes", command=lambda: choose(True))
        yes_button.pack(side="right")

        dialog.protocol("WM_DELETE_WINDOW", lambda: choose(False))
        dialog.bind("<Escape>", lambda _event: choose(False))
        dialog.update_idletasks()
        width = max(560, dialog.winfo_reqwidth())
        height = max(290, dialog.winfo_reqheight())
        x = max(0, (dialog.winfo_screenwidth() - width) // 2)
        y = max(0, (dialog.winfo_screenheight() - height) // 2)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        keep_above_topmost(dialog)
        dialog.lift()
        dialog.focus_force()
        dialog.grab_set()
        no_button.focus_set()
        interaction = (
            controller.allow_dialog_input(int(dialog.winfo_id()))
            if controller is not None
            else nullcontext()
        )
        with interaction:
            root.wait_window(dialog)
        return answer
    except tk.TclError:
        logger.exception("timeout restart confirmation dialog unavailable")
        return False
    finally:
        if root is not None:
            try:
                root.destroy()
            except tk.TclError:
                logger.debug("confirmation dialog root was already destroyed")
