"""Unit tests for keeping our own windows above other always-on-top windows."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import win32con
import win32gui

from desktop.windows.topmost import (
    _covered_by_topmost,
    _rects_overlap,
    forget_window,
    keep_above_topmost,
    raise_above_topmost,
    raise_our_windows,
)


@pytest.fixture(autouse=True)
def _start_with_no_windows_of_ours():
    import desktop.windows.topmost as topmost

    topmost._ours.clear()
    yield
    topmost._ours.clear()


def test_the_window_is_pushed_into_the_topmost_band_without_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(win32gui, "GetAncestor", lambda handle, _flag: handle + 1)
    monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args: calls.append(args))
    widget = MagicMock()
    widget.winfo_id.return_value = 0x1234

    assert raise_above_topmost(widget) is True

    handle, insert_after, _x, _y, _width, _height, flags = calls[0]
    # The toplevel, not the client window tkinter hands out.
    assert handle == 0x1235
    assert insert_after == win32con.HWND_TOPMOST
    # Re-raising must not take the focus away from the app being automated.
    assert flags & win32con.SWP_NOACTIVATE
    assert flags & win32con.SWP_NOMOVE
    assert flags & win32con.SWP_NOSIZE


def test_a_widget_that_cannot_report_its_handle_is_left_alone() -> None:
    assert raise_above_topmost(object()) is False


def test_our_window_is_lifted_again_after_the_target_took_the_front(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(win32gui, "GetAncestor", lambda handle, _flag: handle)
    monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args: calls.append(args))
    widget = MagicMock()
    widget.winfo_id.return_value = 0x77

    assert raise_above_topmost(widget) is True
    calls.clear()

    # This is what the input layer does after every click and keystroke: the
    # activation raised the target app, so our window has to come back up.
    assert raise_our_windows() == 1

    handle, insert_after, _x, _y, _width, _height, flags = calls[0]
    assert handle == 0x77
    assert insert_after == win32con.HWND_TOPMOST
    assert flags & win32con.SWP_NOACTIVATE


def test_a_closed_window_is_no_longer_lifted(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(win32gui, "GetAncestor", lambda handle, _flag: handle)
    monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args: calls.append(args))
    widget = MagicMock()
    widget.winfo_id.return_value = 0x88

    assert raise_above_topmost(widget) is True
    forget_window(widget)
    calls.clear()

    assert raise_our_windows() == 0
    assert not calls


def test_the_window_kept_on_top_is_also_lifted_again_on_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(win32gui, "GetAncestor", lambda handle, _flag: handle)
    monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args: None)
    widget = MagicMock()
    widget.winfo_id.return_value = 0x99
    widget.after.side_effect = lambda interval, callback: None

    assert keep_above_topmost(widget) is True

    assert raise_our_windows() == 1


def test_the_topmost_place_is_re_asserted_while_the_window_lives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raised: list[object] = []
    scheduled: list[tuple[int, object]] = []
    widget = MagicMock()
    widget.after.side_effect = lambda interval, callback: scheduled.append(
        (interval, callback)
    )
    monkeypatch.setattr(
        "desktop.windows.topmost.raise_above_topmost",
        lambda target: raised.append(target) or True,
    )

    assert keep_above_topmost(widget, interval_ms=250) is True
    assert raised == [widget]
    assert scheduled[0][0] == 250

    scheduled.pop(0)[1]()
    assert raised == [widget, widget]
    assert len(scheduled) == 1


def test_no_tick_is_scheduled_when_the_window_cannot_be_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "desktop.windows.topmost.raise_above_topmost", lambda _target: False
    )
    widget = MagicMock()

    assert keep_above_topmost(widget) is False
    assert not widget.after.called


def _fake_stack(
    monkeypatch: pytest.MonkeyPatch,
    *,
    above: list[tuple[bool, bool, tuple[int, int, int, int]]],
    ours: tuple[int, int, int, int] = (1100, 12, 1500, 52),
) -> None:
    """Install a fake win32 z-order chain: ``(topmost, visible, rect)`` each."""
    handles = [101 + index for index in range(len(above))]
    by_handle = dict(zip(handles, above))
    ours_handle = 100

    def styles(handle):
        if handle == ours_handle:
            return win32con.WS_EX_TOPMOST
        topmost, _visible, _rect = by_handle[handle]
        return win32con.WS_EX_TOPMOST if topmost else 0

    def visible(handle):
        return by_handle[handle][1]

    def rect(handle):
        if handle == ours_handle:
            return ours
        return by_handle[handle][2]

    def previous(handle):
        if handle == ours_handle:
            return handles[0] if handles else 0
        index = handles.index(handle)
        return handles[index + 1] if index + 1 < len(handles) else 0

    monkeypatch.setattr(win32gui, "GetWindowLong", lambda handle, _flag: styles(handle))
    monkeypatch.setattr(win32gui, "IsWindowVisible", visible)
    monkeypatch.setattr(win32gui, "GetWindowRect", rect)
    monkeypatch.setattr(win32gui, "GetWindow", lambda handle, _flag: previous(handle))


def test_hidden_shell_helpers_above_do_not_make_a_visible_pill_re_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows keeps invisible IMEs and 1x1 helpers in the topmost band.

    They are above every app but cover nothing, so treating them as "covered"
    made the keeper re-order the pill every 400ms and flicker.
    """
    _fake_stack(
        monkeypatch,
        above=[
            (True, False, (0, 0, 0, 0)),  # hidden IME
            (True, True, (0, 0, 1, 1)),  # 1x1 taskbar thumbnail helper
            (False, True, (0, 0, 1920, 1080)),  # first non-topmost window
        ],
    )

    assert _covered_by_topmost(100) is False


def test_a_visible_overlapping_topmost_window_still_forces_a_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_stack(
        monkeypatch,
        above=[(True, True, (0, 0, 1920, 1080))],
    )

    assert _covered_by_topmost(100) is True


def test_a_window_that_is_not_topmost_always_needs_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(win32gui, "GetWindowLong", lambda _handle, _flag: 0)

    assert _covered_by_topmost(100) is True


def test_rectangles_must_share_pixels() -> None:
    assert _rects_overlap((0, 0, 10, 10), (5, 5, 15, 15)) is True
    assert _rects_overlap((0, 0, 10, 10), (10, 0, 20, 10)) is False
    assert _rects_overlap((0, 0, 1, 1), (1100, 12, 1500, 52)) is False


def test_a_visible_pill_that_is_already_on_top_is_not_moved_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(win32gui, "GetAncestor", lambda handle, _flag: handle)
    monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args: calls.append(args))
    monkeypatch.setattr(
        "desktop.windows.topmost._covered_by_topmost", lambda _handle: False
    )
    widget = MagicMock()
    widget.winfo_id.return_value = 0xAA

    assert raise_above_topmost(widget) is True
    assert calls == []
