"""Rockstar Games Launcher & game launch adapter (launch/close only; no UI/gameplay injection)."""

from __future__ import annotations

from typing import Any

import ui_control


def launch_game_launcher() -> dict[str, Any]:
    """Launch or focus Rockstar Games Launcher via the Start Menu/Apps index."""
    return ui_control.launch_app("Rockstar Games Launcher")


def launch_game(name: str) -> dict[str, Any]:
    """Launch a game resolved strictly from the installed Start Menu / Apps index."""
    q = (name or "").strip()
    if not q:
        return {"ok": False, "error": "Game name is required."}
    # Refuse gameplay automation keywords
    if any(k in q.lower() for k in ("macro", "aimbot", "auto play", "autoplay", "bot", "farm")):
        return {"ok": False, "error": "Gameplay automation is not permitted."}
    return ui_control.launch_app(q)


def close_game_launcher(approval_id: str = "") -> dict[str, Any]:
    """Close Rockstar Games Launcher with the guarded unsaved-state check."""
    gate = ui_control._gate_and_pace("close_game_launcher", "Rockstar Games Launcher", "-", mutating=True)
    if gate:
        return gate

    # Use raw window lookup directly since Rockstar is adapter-managed
    import ctypes
    import psutil
    import win32con
    import win32process

    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    found: list[tuple[int, str]] = []

    def _cb(hwnd: int, _e: Any) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            t_len = user32.GetWindowTextLengthW(hwnd)
            t_buf = ctypes.create_unicode_buffer(max(1, t_len + 1))
            if t_len > 0:
                user32.GetWindowTextW(hwnd, t_buf, t_len + 1)
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            pname = psutil.Process(pid).name().lower()
            if "rockstar" in t_buf.value.lower() or "rockstargameslauncher" in pname:
                found.append((hwnd, t_buf.value or pname))
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not found:
        return {"ok": False, "error": "Rockstar Games Launcher is not currently open."}

    hwnd, title = found[0]
    if title.startswith("*") or title.endswith("*"):
        gate3 = ui_control._check_or_create_tier3(
            "close_game_launcher",
            title,
            "Close",
            {"title": title},
            f"Close '{title}' (unsaved state detected)",
            approval_id=approval_id,
        )
        if gate3 is not None:
            return gate3

    user32.PostMessageW(hwnd, win32con.WM_CLOSE, 0, 0)
    ui_control._append_log("close_game_launcher", title, "Close", 1, "allowed", "Posted WM_CLOSE")
    return {"ok": True, "closed": title}
