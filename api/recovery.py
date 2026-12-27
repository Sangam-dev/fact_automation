"""Operator gate for resuming the API queue after an interrupted run."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from desktop.state.recognizer import (
    GENERIC_STATES,
    IGNORED_CLASSES,
    Observation,
    StateMatch,
    WindowView,
    match,
)
from desktop.state.states import StateTable, load_state_table


SAFE_RECOVERY_STATES = frozenset({"01_login", "02_welcome", "03_entry"})
FACT_PROCESS = "FACTERPNG.exe"
_SAFE_TITLE_HINTS = (
    "welcome to fact erp.ng",
    "fact erp.ng - company open",
    "fact erp.ng",
)


@dataclass(frozen=True)
class RecoveryWindow:
    handle: int
    title: str
    class_name: str
    auto_id: str
    visible: bool
    minimized: bool


def check_recovery_snapshot(
    active: StateMatch,
    windows: Sequence[RecoveryWindow],
    *,
    table: StateTable | None = None,
) -> tuple[bool, str]:
    """Allow queue resume only from a safe screen with no other live FACT state."""
    if active.state_id not in SAFE_RECOVERY_STATES:
        return False, (
            f"FACT is showing {active.state_id or 'an unknown screen'}; return to "
            "the 03_entry menu (or an earlier clean screen)."
        )
    if active.window is None or not active.window.handle:
        return False, "The active FACT window could not be verified."

    table = table if table is not None else load_state_table()
    observed_active = False
    for candidate in windows:
        if candidate.class_name in IGNORED_CLASSES:
            continue
        if not candidate.visible and not candidate.minimized:
            continue
        if not candidate.title.strip():
            return False, "An untitled FACT window is open; close it and retry."

        view = WindowView(
            title=candidate.title,
            class_name=candidate.class_name,
            auto_id=candidate.auto_id,
            z_order=0,
            is_foreground=candidate.handle == int(active.window.handle),
            handle=candidate.handle,
        )
        state = match(Observation(process=FACT_PROCESS, windows=(view,)), table)
        if candidate.handle == int(active.window.handle):
            observed_active = state.state_id == active.state_id
            if not observed_active:
                return False, "The active FACT window changed during the check; retry."
        if state.state_id not in SAFE_RECOVERY_STATES:
            label = candidate.title.strip() or candidate.class_name or "unknown window"
            minimized_note = " (minimized)" if candidate.minimized else ""
            state_label = (
                "unknown" if state.state_id in GENERIC_STATES else state.state_id
            )
            return (
                False,
                (
                    f"FACT window {label!r}{minimized_note} is not a safe recovery "
                    f"state ({state_label}). Close or resolve it, then retry."
                ),
            )

    if not observed_active:
        return False, "The active FACT window was not found in the window scan."
    return True, "FACT is at a clean recovery screen; the queue may resume."


def enumerate_fact_windows() -> list[RecoveryWindow]:
    """Enumerate visible and minimized top-level FACT windows, not just z-order leaders."""
    if os.name != "nt":
        raise RuntimeError("FACT queue recovery checks are Windows-only")

    import pythoncom
    import win32gui
    import win32process
    from pywinauto.uia_element_info import UIAElementInfo

    from desktop.windows.window import process_path

    candidates: list[RecoveryWindow] = []
    scan_errors: list[Exception] = []
    pythoncom.CoInitialize()
    try:
        def visit(hwnd: int, _extra: object) -> bool:
            try:
                _thread_id, process_id = win32process.GetWindowThreadProcessId(hwnd)
                executable = os.path.basename(process_path(process_id)).casefold()
                if executable != FACT_PROCESS.casefold():
                    return True

                visible = bool(win32gui.IsWindowVisible(hwnd))
                minimized = bool(win32gui.IsIconic(hwnd))
                if not visible and not minimized:
                    return True

                title = win32gui.GetWindowText(hwnd).strip()
                class_name = win32gui.GetClassName(hwnd)
                auto_id = ""
                folded_title = title.casefold()
                if any(hint in folded_title for hint in _SAFE_TITLE_HINTS):
                    try:
                        auto_id = str(
                            getattr(
                                UIAElementInfo(handle_or_elem=hwnd),
                                "automation_id",
                                "",
                            )
                            or ""
                        )
                    except Exception as exc:
                        raise RuntimeError(
                            "could not identify a candidate safe FACT window"
                        ) from exc
                candidates.append(
                    RecoveryWindow(
                        handle=int(hwnd),
                        title=title,
                        class_name=class_name or "",
                        auto_id=auto_id,
                        visible=visible,
                        minimized=minimized,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - fail closed on scan errors
                # Never treat a partial enumeration as clearance.
                scan_errors.append(exc)
                return False
            return True

        win32gui.EnumWindows(visit, None)
        if scan_errors:
            raise RuntimeError(
                f"could not inspect every FACT window ({type(scan_errors[0]).__name__})"
            )
    finally:
        pythoncom.CoUninitialize()
    return candidates


def check_live_recovery_state(
    *,
    detector: Callable[[], StateMatch] | None = None,
    window_enumerator: Callable[[], list[RecoveryWindow]] = enumerate_fact_windows,
) -> tuple[bool, str]:
    """Check the recognized active state and every visible/minimized FACT window."""
    if detector is None:
        from desktop.state.fact import detect_state

        detector = detect_state
    try:
        active = detector()
        windows = window_enumerator()
    except Exception as exc:  # noqa: BLE001 - fail closed on inspection errors
        return False, f"Could not verify FACT windows ({type(exc).__name__}); retry."
    return check_recovery_snapshot(active, windows)


__all__ = [
    "check_live_recovery_state",
    "check_recovery_snapshot",
    "enumerate_fact_windows",
    "RecoveryWindow",
    "SAFE_RECOVERY_STATES",
]
