"""Universal Windows App Discovery & UI Automation Control for J.A.R.V.I.S.

Provides:
- App index from Start Menu Programs (.lnk) and UWP/Store AppsFolder (AUMID)
- Strict blocklist, elevation check, foreground verification, and Chrome exclusion
- Windows UIA inspection & control (get_ui_state, ui_click, ui_type, ui_select,
  ui_scroll, ui_hotkey, read_window_text, screenshot_window, close_window_guarded)
- Tier 0/1/3 risk gating with single-use 60s HUD WebSocket approvals
- Per-turn rate limits (25 actions, 120s, >=150ms spacing, 3-failure stop)
- JSONL audit logging with redaction and <app_data> untrusted-data wrapping
"""

from __future__ import annotations

import ctypes
from datetime import datetime
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time
from typing import Any, Callable, Optional

import psutil

import config

_STATE_LOCK = threading.RLock()
_INDEX_LOCK = threading.Lock()
_APP_INDEX_CACHE: Optional[list[dict[str, str]]] = None
_APP_INDEX_FILE = config.DATA_DIR / "app_index.json"

# ---------------------------------------------------------------------------
# Blocklists & Safety Rules
# ---------------------------------------------------------------------------
BLOCKED_PROCESSES = {
    "cmd.exe",
    "cmd",
    "powershell.exe",
    "powershell",
    "pwsh.exe",
    "pwsh",
    "windowsterminal.exe",
    "windowsterminal",
    "wt.exe",
    "wt",
    "conhost.exe",
    "conhost",
    "wsl.exe",
    "wsl",
    "bash.exe",
    "bash",
    "regedit.exe",
    "regedit",
    "mmc.exe",
    "mmc",
    "gpedit.msc",
    "taskschd.msc",
    "services.msc",
    "services.exe",
    "sechealthui.exe",
    "securityhealthsystray.exe",
    "consent.exe",
    "1password.exe",
    "1password",
    "bitwarden.exe",
    "bitwarden",
    "keepass.exe",
    "keepass",
    "keepassxc.exe",
    "keepassxc",
    "lastpass.exe",
    "lastpass",
    "dashlane.exe",
    "dashlane",
    "chrome.exe",
    "chrome",
    "agy.exe",
    "agy",
}

BLOCKED_NAME_KEYWORDS = (
    "command prompt",
    "powershell",
    "windows terminal",
    "registry editor",
    "group policy",
    "task scheduler",
    "windows security",
    "user account control",
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "google chrome",
    "j.a.r.v.i.s. // hud",
    "antigravity",
)

BLOCKED_WINDOW_CLASSES = {
    "consolewindowclass",
    "cascadia_hosting_window_class",
    "regedit_regedit",
    "mmcmainframe",
    "credential dialog xaml host",
}

ADAPTER_MANAGED_PROCESSES = {
    "code.exe",
    "code",
    "spotify.exe",
    "rockstargameslauncher.exe",
    "launcher.exe",
    "discord.exe",
}

ADAPTER_MANAGED_KEYWORDS = (
    "visual studio code",
    "spotify",
    "rockstar games launcher",
)

SENSITIVE_TITLE_KEYWORDS = (
    "user account control",
    "windows security",
    "credential",
    "sign in",
    "sign-in",
    "log in",
    "login",
    "password",
    "enter pin",
    "unlock",
    "2fa",
    "one-time",
)

TIER3_CLICK_KEYWORDS = (
    "delete",
    "remove",
    "erase",
    "format",
    "uninstall",
    "install",
    "send",
    "submit",
    "post",
    "pay",
    "purchase",
    "buy",
    "confirm",
    "reset",
    "sign out",
    "empty",
)

SAFE_HOTKEYS: dict[str, tuple[str, ...]] = {
    "ctrl+c": ("^c",),
    "ctrl+v": ("^v",),
    "ctrl+x": ("^x",),
    "ctrl+z": ("^z",),
    "ctrl+y": ("^y",),
    "ctrl+a": ("^a",),
    "ctrl+s": ("^s",),
    "ctrl+f": ("^f",),
    "ctrl+n": ("^n",),
    "ctrl+o": ("^o",),
    "ctrl+p": ("^p",),
    "ctrl+t": ("^t",),
    "ctrl+w": ("^w",),
    "enter": ("{ENTER}",),
    "return": ("{ENTER}",),
    "esc": ("{ESC}",),
    "escape": ("{ESC}",),
    "tab": ("{TAB}",),
    "shift+tab": ("+{TAB}",),
    "up": ("{UP}",),
    "down": ("{DOWN}",),
    "left": ("{LEFT}",),
    "right": ("{RIGHT}",),
    "home": ("{HOME}",),
    "end": ("{END}",),
    "pageup": ("{PGUP}",),
    "page_up": ("{PGUP}",),
    "pagedown": ("{PGDN}",),
    "page_down": ("{PGDN}",),
    "media_play_pause": ("{VK_MEDIA_PLAY_PAUSE}",),
    "media_next": ("{VK_MEDIA_NEXT_TRACK}",),
    "media_previous": ("{VK_MEDIA_PREV_TRACK}",),
    "media_stop": ("{VK_MEDIA_STOP}",),
    "alt+f4": ("%{F4}",),  # Always Tier 3!
}

ELECTRON_NON_UIA_NOTES = {
    "discord": "Electron: limited UIA tree; use keyboard shortcuts or screenshot_window.",
    "spotify": "CEF/Electron: media keys (media_control) work best; UIA exposes partial controls.",
    "code": "VS Code Electron: limited UIA unless accessibility mode is enabled; shortcuts work best.",
}


def _wrap_untrusted(text: str) -> str:
    cleaned = (text or "").replace("</app_data>", "&lt;/app_data&gt;")
    return f"<app_data>\n{cleaned}\n</app_data>"


# ---------------------------------------------------------------------------
# Shared Cross-Process State & JSONL Audit Log
# ---------------------------------------------------------------------------
def _default_state() -> dict[str, Any]:
    return {
        "disabled": False,
        "turn_id": "",
        "turn_started_at": 0.0,
        "turn_actions": 0,
        "last_action_at": 0.0,
        "consecutive_failures": 0,
        "last_failed_step": "",
        "pending_approvals": {},
    }


def _read_state() -> dict[str, Any]:
    with _STATE_LOCK:
        if not config.UI_STATE_FILE.exists():
            return _default_state()
        try:
            data = json.loads(config.UI_STATE_FILE.read_text(encoding="utf-8"))
            base = _default_state()
            if isinstance(data, dict):
                base.update(data)
            return base
        except Exception:
            return _default_state()


def _write_state(state: dict[str, Any]) -> None:
    with _STATE_LOCK:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = config.UI_STATE_FILE.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        for _ in range(5):
            try:
                os.replace(tmp, config.UI_STATE_FILE)
                return
            except PermissionError:
                time.sleep(0.02)
        config.UI_STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def _append_log(
    tool: str,
    window: str,
    element: str,
    tier: int,
    status: str,
    detail: str = "",
) -> dict[str, Any]:
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "tool": tool,
        "window": window[:80],
        "element": element[:80],
        "tier": tier,
        "status": status,
        "detail": detail[:180],
    }
    try:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        if config.UI_ACTION_LOG_FILE.exists() and config.UI_ACTION_LOG_FILE.stat().st_size > 1_048_576:
            lines = config.UI_ACTION_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            config.UI_ACTION_LOG_FILE.write_text("\n".join(lines[-1000:]) + "\n", encoding="utf-8")
        with config.UI_ACTION_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return entry


def begin_user_turn() -> None:
    """Reset per-turn UI action counters at the start of a user command."""
    with _STATE_LOCK:
        st = _read_state()
        st["turn_id"] = secrets.token_hex(6)
        st["turn_started_at"] = time.time()
        st["turn_actions"] = 0
        st["consecutive_failures"] = 0
        st["last_failed_step"] = ""
        _write_state(st)


_EXPLICIT_KILL_REASONS = {"HUD kill button", "Global Ctrl+Shift+Pause hotkey"}


def set_kill_switch(disabled: bool, reason: str = "") -> dict[str, Any]:
    """Engage or re-arm the global UI control kill switch (explicit HUD kill button / hotkey only)."""
    with _STATE_LOCK:
        st = _read_state()
        st["disabled"] = bool(disabled)
        st["disabled_reason"] = reason if disabled else ""
        if disabled:
            # Deny all pending approvals immediately on kill-switch
            for ap in st.get("pending_approvals", {}).values():
                if ap.get("status") == "pending":
                    ap["status"] = "denied"
        _write_state(st)
    _append_log("kill_switch", "-", "-", 0, "blocked" if disabled else "allowed", reason or ("disabled" if disabled else "re-armed"))
    return {"ok": True, "disabled": bool(disabled), "reason": reason if disabled else ""}


def clear_stale_stop_latch() -> bool:
    """Clear legacy/Stop-button kill-switch latches on startup while preserving explicit kill latches."""
    with _STATE_LOCK:
        st = _read_state()
        if not st.get("disabled"):
            return False
        reason = str(st.get("disabled_reason") or "")
        if reason in _EXPLICIT_KILL_REASONS:
            return False
        st["disabled"] = False
        st["disabled_reason"] = ""
        _write_state(st)
    _append_log("kill_switch", "-", "-", 0, "allowed", f"Cleared stale non-explicit latch ({reason or 'legacy'})")
    return True


def auto_clear_non_explicit_latch() -> bool:
    """For typed HUD Execute: auto-clear any latch not caused by the explicit HUD kill button or hotkey."""
    return clear_stale_stop_latch()


def is_ui_disabled() -> bool:
    return bool(_read_state().get("disabled"))


def resolve_approval(action_id: str, approved: bool) -> dict[str, Any]:
    """Called ONLY by authenticated HUD WebSocket to approve or deny a Tier 3 action."""
    with _STATE_LOCK:
        st = _read_state()
        pending = st.get("pending_approvals") or {}
        entry = pending.get(action_id)
        if not entry:
            return {"ok": False, "error": "Unknown action_id"}
        now = time.time()
        if now > float(entry.get("expires_at") or 0):
            entry["status"] = "expired"
            _write_state(st)
            return {"ok": False, "error": "Approval expired"}
        if entry.get("status") != "pending":
            return {"ok": False, "error": f"Approval already {entry.get('status')}"}
        entry["status"] = "approved" if approved else "denied"
        _write_state(st)
    _append_log(entry.get("tool", "tier3"), entry.get("window", ""), entry.get("element", ""), 3, "allowed" if approved else "blocked", f"HUD {'approved' if approved else 'denied'} {action_id}")
    return {"ok": True, "action_id": action_id, "status": entry["status"], "entry": entry}


def _args_digest(tool: str, window: str, element: str, extra: dict[str, Any]) -> str:
    payload = json.dumps({"tool": tool, "window": window, "element": element, "extra": extra}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _check_or_create_tier3(
    tool: str,
    window: str,
    element: str,
    extra: dict[str, Any],
    summary: str,
    approval_id: str = "",
) -> Optional[dict[str, Any]]:
    """Return None if approved & consumed, or return confirmation_required/error dict."""
    digest = _args_digest(tool, window, element, extra)
    now = time.time()
    with _STATE_LOCK:
        st = _read_state()
        pending = st.setdefault("pending_approvals", {})
        # Prune expired entries older than 5 minutes
        for k in [k for k, v in pending.items() if now - float(v.get("created_at", 0)) > 300]:
            pending.pop(k, None)

        if approval_id:
            entry = pending.get(approval_id)
            if not entry:
                _append_log(tool, window, element, 3, "blocked", "Unknown or replayed approval_id")
                return {"ok": False, "status": "error", "error": "Invalid or unknown approval_id."}
            if now > float(entry.get("expires_at", 0)):
                entry["status"] = "expired"
                _write_state(st)
                _append_log(tool, window, element, 3, "blocked", "Approval expired")
                return {"ok": False, "status": "error", "error": "Approval expired (60s limit)."}
            if entry.get("status") != "approved":
                _append_log(tool, window, element, 3, "blocked", f"Approval status={entry.get('status')}")
                return {"ok": False, "status": "error", "error": f"Approval is {entry.get('status')}, not approved."}
            if entry.get("args_hash") != digest:
                _append_log(tool, window, element, 3, "blocked", "Approval arguments mismatch")
                return {"ok": False, "status": "error", "error": "Approval does not match these exact arguments."}
            # Consume single-use approval
            entry["status"] = "consumed"
            _write_state(st)
            return None

        # Create a new Tier 3 confirmation request
        aid = secrets.token_urlsafe(8)
        pending[aid] = {
            "action_id": aid,
            "tool": tool,
            "window": window,
            "element": element,
            "args_hash": digest,
            "summary": summary,
            "created_at": now,
            "expires_at": now + 60.0,
            "status": "pending",
        }
        _write_state(st)
    _append_log(tool, window, element, 3, "confirmation_required", summary)
    return {
        "ok": False,
        "status": "confirmation_required",
        "action_id": aid,
        "summary": summary,
        "expires_in_seconds": 60,
    }


def _gate_and_pace(tool: str, window: str, element: str, mutating: bool = True) -> Optional[dict[str, Any]]:
    """Enforce config toggle, kill switch, per-turn limits (25 actions, 120s), and 150ms spacing."""
    if not config.UI_CONTROL_ENABLED:
        return {"ok": False, "error": "UI control is disabled by config.UI_CONTROL_ENABLED."}
    with _STATE_LOCK:
        st = _read_state()
        if st.get("disabled"):
            _append_log(tool, window, element, 1, "blocked", "Kill switch engaged")
            return {"ok": False, "error": "UI control is disabled by the kill switch. Re-arm it from the HUD."}

        now = time.time()
        if not st.get("turn_started_at") or (now - float(st.get("turn_started_at", 0))) > 600:
            st["turn_started_at"] = now
            st["turn_actions"] = 0
            st["consecutive_failures"] = 0

        if mutating:
            if int(st.get("turn_actions", 0)) >= config.UI_MAX_ACTIONS_PER_TURN:
                _append_log(tool, window, element, 1, "blocked", "Max 25 UI actions per turn reached")
                return {"ok": False, "error": f"Rate limit reached: max {config.UI_MAX_ACTIONS_PER_TURN} UI actions per turn."}
            if (now - float(st.get("turn_started_at", now))) > config.UI_MAX_SECONDS_PER_TURN:
                _append_log(tool, window, element, 1, "blocked", "Max 120s UI work per turn reached")
                return {"ok": False, "error": f"Time limit reached: max {int(config.UI_MAX_SECONDS_PER_TURN)}s of UI work per turn."}
            if int(st.get("consecutive_failures", 0)) >= 3:
                _append_log(tool, window, element, 1, "blocked", "3 consecutive failures on step")
                return {"ok": False, "error": "Stopped after 3 consecutive failures on the same step."}

            elapsed_since = now - float(st.get("last_action_at", 0.0))
            if elapsed_since < config.UI_MIN_ACTION_INTERVAL:
                time.sleep(config.UI_MIN_ACTION_INTERVAL - elapsed_since)

            st["turn_actions"] = int(st.get("turn_actions", 0)) + 1
            st["last_action_at"] = time.time()
            _write_state(st)
    return None


def _record_step_outcome(step_key: str, ok: bool) -> None:
    with _STATE_LOCK:
        st = _read_state()
        if ok:
            st["consecutive_failures"] = 0
            st["last_failed_step"] = ""
        else:
            if st.get("last_failed_step") == step_key:
                st["consecutive_failures"] = int(st.get("consecutive_failures", 0)) + 1
            else:
                st["last_failed_step"] = step_key
                st["consecutive_failures"] = 1
        _write_state(st)


# ---------------------------------------------------------------------------
# Process / Window Security Checks
# ---------------------------------------------------------------------------
def _is_process_elevated(pid: int) -> bool:
    """Return True if target PID runs with higher/elevated privileges than Jarvis."""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TOKEN_QUERY = 0x0008
    TokenElevation = 20
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32

    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h_proc:
        # Cannot open process -> treat as higher-privilege / protected
        return True
    try:
        h_tok = ctypes.c_void_p()
        if not advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_tok)):
            return True
        try:
            elev = ctypes.c_uint32(0)
            ret_len = ctypes.c_uint32(0)
            ok = advapi32.GetTokenInformation(
                h_tok, TokenElevation, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)
            )
            if not ok:
                return True
            target_elev = bool(elev.value)
        finally:
            kernel32.CloseHandle(h_tok)
    finally:
        kernel32.CloseHandle(h_proc)

    if not target_elev:
        return False
    # Check if Jarvis itself is elevated
    try:
        return not bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return True


def _is_jarvis_or_mcp_pid(pid: int) -> bool:
    if pid == os.getpid():
        return True
    try:
        proc = psutil.Process(pid)
        name = (proc.name() or "").lower()
        cmdline = " ".join(proc.cmdline() or []).lower()
        if name.startswith("python") and ("jarvis.py" in cmdline or "jarvis_mcp.py" in cmdline):
            return True
        if name.startswith("node") and ("browsentic" in cmdline or "mcp" in cmdline):
            return True
    except Exception:
        pass
    return False


def _is_blocked_target(proc_name: str = "", win_class: str = "", win_title: str = "", pid: Optional[int] = None) -> Optional[str]:
    p_low = (proc_name or "").strip().lower()
    c_low = (win_class or "").strip().lower()
    t_low = (win_title or "").strip().lower()

    if p_low in BLOCKED_PROCESSES or Path(p_low).name in BLOCKED_PROCESSES:
        return f"Process '{proc_name}' is blocklisted for security."
    if c_low in BLOCKED_WINDOW_CLASSES:
        return f"Window class '{win_class}' is blocklisted for security."
    for kw in BLOCKED_NAME_KEYWORDS:
        if kw in t_low or kw in p_low:
            return f"Target matching '{kw}' is blocklisted for security."
    if pid is not None and _is_jarvis_or_mcp_pid(pid):
        return "Controlling Jarvis or its MCP server processes is blocked."
    return None


def _find_window(window_query: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Find a visible non-minimized/restorable window matching title or process name."""
    try:
        import win32gui
        import win32process
    except ImportError:
        return None, "pywin32 is required for window inspection."

    q = (window_query or "").strip().lower()
    if not q:
        return None, "A target window name is required."

    matches: list[dict[str, Any]] = []
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            t_len = user32.GetWindowTextLengthW(hwnd)
            if t_len <= 0:
                return True
            t_buf = ctypes.create_unicode_buffer(t_len + 1)
            user32.GetWindowTextW(hwnd, t_buf, t_len + 1)
            title = t_buf.value or ""
            if not title.strip():
                return True
            c_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, c_buf, 256)
            cls = c_buf.value or ""
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = ""
            try:
                proc_name = psutil.Process(pid).name() or ""
            except Exception:
                proc_name = ""

            if q in title.lower() or q in proc_name.lower() or q in Path(proc_name).stem.lower():
                matches.append(
                    {
                        "hwnd": hwnd,
                        "title": title,
                        "class": cls,
                        "pid": pid,
                        "process": proc_name,
                    }
                )
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
    if not matches:
        return None, f"No open window matching '{window_query}'."

    # Prefer exact process stem or foreground match
    fg = win32gui.GetForegroundWindow()
    matches.sort(key=lambda m: (m["hwnd"] != fg, q != Path(m["process"]).stem.lower(), len(m["title"])))
    win = matches[0]

    blocked = _is_blocked_target(win["process"], win["class"], win["title"], win["pid"])
    if blocked:
        return None, blocked
    p_low = win["process"].lower()
    t_low = win["title"].lower()
    if p_low in ADAPTER_MANAGED_PROCESSES or any(kw in t_low for kw in ADAPTER_MANAGED_KEYWORDS):
        return None, f"'{win['process'] or win['title']}' is managed by a dedicated adapter; generic ui_* tools are refused."
    if _is_process_elevated(win["pid"]):
        return None, f"Target window '{win['title']}' runs elevated above Jarvis and cannot be controlled."
    return win, None


def _foreground_matches(hwnd: int, expected_process: str) -> bool:
    """Verify GetForegroundWindow() (resolved to root owner) matches hwnd and its process is safe."""
    import win32process

    user32 = ctypes.windll.user32
    GA_ROOTOWNER = 3
    fg = user32.GetForegroundWindow()
    if not fg:
        return False
    fg_root = user32.GetAncestor(fg, GA_ROOTOWNER) or fg
    target_root = user32.GetAncestor(hwnd, GA_ROOTOWNER) or hwnd
    if fg != hwnd and fg_root != hwnd and fg_root != target_root:
        return False

    _, fg_pid = win32process.GetWindowThreadProcessId(fg)
    fg_proc = ""
    try:
        fg_proc = psutil.Process(fg_pid).name() or ""
    except Exception:
        fg_proc = ""
    if _is_blocked_target(proc_name=fg_proc, pid=fg_pid):
        return False
    if expected_process and fg_proc.lower() != expected_process.lower() and fg_root != target_root:
        return False
    return True


def _bring_to_foreground(hwnd: int, expected_process: str = "") -> tuple[bool, str]:
    """Safely restore and bring hwnd to foreground with Alt+AttachThreadInput fallback, polling up to 1.5s."""
    import win32process

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    SW_RESTORE = 9
    VK_MENU = 0x12
    KEYEVENTF_KEYUP = 0x0002

    # 1. Restore if minimized
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
    except Exception:
        pass

    # 2. Try pywinauto's set_focus()
    try:
        _connect_uia_window(hwnd).set_focus()
    except Exception:
        pass

    # 3. Alt press/release + AttachThreadInput + BringWindowToTop + SetForegroundWindow
    if not _foreground_matches(hwnd, expected_process):
        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = win32process.GetWindowThreadProcessId(fg_hwnd)[0] if fg_hwnd else 0
        tgt_tid = win32process.GetWindowThreadProcessId(hwnd)[0]

        attached_fg = False
        attached_tgt = False
        try:
            user32.keybd_event(VK_MENU, 0, 0, 0)
            user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and tgt_tid != cur_tid:
                attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

    # 4. Poll up to 1.5s verifying root-owner foreground & process
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if _foreground_matches(hwnd, expected_process):
            return True, "ok"
        time.sleep(0.05)

    return False, "Target window could not be brought to the foreground (or foreground process mismatch)."


def _ensure_foreground(win: dict[str, Any], allow_focus: bool = True) -> Optional[str]:
    """Verify target window is foreground (bringing it forward via _bring_to_foreground if allow_focus=True)."""
    hwnd = win["hwnd"]
    proc = win.get("process", "")
    if _foreground_matches(hwnd, proc):
        return None
    if not allow_focus:
        return f"Target window '{win['title']}' is not the foreground window."
    ok, reason = _bring_to_foreground(hwnd, expected_process=proc)
    if not ok:
        return f"Refused action on '{win['title']}': {reason}"
    return None


# ---------------------------------------------------------------------------
# Part 1: App Discovery & Launch
# ---------------------------------------------------------------------------
def _scan_installed_apps() -> list[dict[str, str]]:
    """Build index from Start Menu Programs (.lnk) and UWP/Store shell:AppsFolder."""
    entries: list[dict[str, str]] = []
    seen_names: set[str] = set()

    # 1. Start Menu Programs (.lnk)
    try:
        import win32com.client

        wshell = win32com.client.Dispatch("WScript.Shell")
        dirs = [
            Path(os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs")),
            Path(os.path.expandvars(r"%AppData%\Microsoft\Windows\Start Menu\Programs")),
        ]
        for root in dirs:
            if not root.exists():
                continue
            for lnk in root.rglob("*.lnk"):
                name = lnk.stem.strip()
                if not name or name.lower() in seen_names:
                    continue
                if "uninstall" in name.lower():
                    continue
                target = ""
                try:
                    sc = wshell.CreateShortcut(str(lnk))
                    target = sc.Targetpath or ""
                except Exception:
                    target = ""
                seen_names.add(name.lower())
                entries.append(
                    {
                        "name": name,
                        "id": str(lnk),
                        "target": target,
                        "kind": "shortcut",
                    }
                )
    except Exception:
        pass

    # 2. UWP / Store Apps via COM Shell.Application (shell:AppsFolder)
    try:
        import win32com.client

        shell_app = win32com.client.Dispatch("Shell.Application")
        folder = shell_app.NameSpace("shell:AppsFolder")
        if folder is not None:
            for item in folder.Items():
                name = (item.Name or "").strip()
                path_id = (item.Path or "").strip()
                if not name or not path_id or name.lower() in seen_names:
                    continue
                if "uninstall" in name.lower():
                    continue
                seen_names.add(name.lower())
                entries.append(
                    {
                        "name": name,
                        "id": path_id,
                        "target": path_id,
                        "kind": "uwp" if "!" in path_id or not path_id.endswith(".exe") else "app",
                    }
                )
    except Exception:
        pass

    return entries


def get_app_index(refresh: bool = False) -> list[dict[str, str]]:
    global _APP_INDEX_CACHE
    with _INDEX_LOCK:
        if not refresh and _APP_INDEX_CACHE is not None:
            return _APP_INDEX_CACHE
        if not refresh and _APP_INDEX_FILE.exists():
            try:
                cached = json.loads(_APP_INDEX_FILE.read_text(encoding="utf-8"))
                if isinstance(cached, list) and cached:
                    _APP_INDEX_CACHE = cached
                    return _APP_INDEX_CACHE
            except Exception:
                pass
        _APP_INDEX_CACHE = _scan_installed_apps()
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            _APP_INDEX_FILE.write_text(json.dumps(_APP_INDEX_CACHE, indent=2), encoding="utf-8")
        except Exception:
            pass
        return _APP_INDEX_CACHE


def _score_app(query: str, entry: dict[str, str]) -> float:
    q = query.strip().lower()
    name = entry["name"].lower()
    if q == name:
        return 1.0
    if name.startswith(q):
        return 0.92
    if q in name:
        return 0.82
    return difflib.SequenceMatcher(None, q, name).ratio()


def list_installed_apps(query: str = "") -> dict[str, Any]:
    """Return at most 10 fuzzy matches (name, id) from the installed apps index."""
    if not config.UI_CONTROL_ENABLED:
        return {"ok": False, "error": "UI control is disabled."}
    idx = get_app_index(refresh=False)
    q = (query or "").strip()
    if not q:
        sample = [{"name": e["name"], "id": e["id"]} for e in idx[:10]]
        _append_log("list_installed_apps", "-", q, 0, "allowed", f"{len(sample)} apps")
        return {"ok": True, "apps": sample}

    scored = sorted(
        ((_score_app(q, e), e) for e in idx),
        key=lambda x: x[0],
        reverse=True,
    )
    top = [{"name": e["name"], "id": e["id"], "score": round(s, 2)} for s, e in scored[:10] if s >= 0.35]
    _append_log("list_installed_apps", "-", q, 0, "allowed", f"{len(top)} matches")
    return {"ok": True, "apps": top}


def launch_app(name: str) -> dict[str, Any]:
    """Resolve an app name from the installed index and launch or focus it."""
    gate = _gate_and_pace("launch_app", name, "-", mutating=True)
    if gate:
        return gate

    q = (name or "").strip()
    if not q:
        return {"ok": False, "error": "Application name is required."}

    # Blocklist check on requested name immediately
    blocked = _is_blocked_target(proc_name=q, win_title=q)
    if blocked:
        _append_log("launch_app", q, "-", 1, "blocked", blocked)
        return {"ok": False, "error": blocked}

    # If an existing safe window already matches, focus it instead of launching a second copy
    existing_win, win_err = _find_window(q)
    if existing_win is not None:
        fg_err = _ensure_foreground(existing_win, allow_focus=True)
        if fg_err is None:
            _append_log("launch_app", existing_win["title"], "-", 1, "allowed", "Focused existing window")
            _record_step_outcome("launch_app:" + q, True)
            return {"ok": True, "action": "focused", "window": existing_win["title"], "process": existing_win["process"]}
    elif win_err and "blocklisted" in win_err.lower():
        _append_log("launch_app", q, "-", 1, "blocked", win_err)
        return {"ok": False, "error": win_err}

    idx = get_app_index(refresh=False)
    scored = sorted(((_score_app(q, e), e) for e in idx), key=lambda x: x[0], reverse=True)
    if not scored or scored[0][0] < 0.55:
        idx = get_app_index(refresh=True)
        scored = sorted(((_score_app(q, e), e) for e in idx), key=lambda x: x[0], reverse=True)

    if not scored or scored[0][0] < 0.55:
        _record_step_outcome("launch_app:" + q, False)
        return {"ok": False, "status": "not_found", "error": f"Could not find an installed app matching '{name}'."}

    best_score, best = scored[0]
    if best_score < 0.90 and len(scored) > 1 and (best_score - scored[1][0]) < 0.05:
        candidates = [e["name"] for _, e in scored[:4]]
        return {
            "ok": False,
            "status": "ambiguous",
            "error": f"Multiple apps matched '{name}'. Ask the user which one they mean.",
            "candidates": candidates,
        }

    # Verify resolved target is not blocklisted
    target_exe = Path(best.get("target") or best["id"]).name
    blocked_resolved = _is_blocked_target(proc_name=target_exe, win_title=best["name"])
    if blocked_resolved:
        _append_log("launch_app", best["name"], "-", 1, "blocked", blocked_resolved)
        return {"ok": False, "error": blocked_resolved}

    try:
        app_id = best["id"]
        if best["kind"] == "shortcut" or os.path.exists(app_id):
            os.startfile(app_id)  # type: ignore[attr-defined]
        else:
            os.startfile(f"shell:AppsFolder\\{app_id}")  # type: ignore[attr-defined]
        time.sleep(0.55)
        _record_step_outcome("launch_app:" + q, True)
        _append_log("launch_app", best["name"], "-", 1, "allowed", f"Launched {best['kind']}")
        return {"ok": True, "action": "launched", "app": best["name"], "kind": best["kind"]}
    except Exception as exc:
        _record_step_outcome("launch_app:" + q, False)
        _append_log("launch_app", best["name"], "-", 1, "error", str(exc))
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Part 2: Windows UI Automation Helpers & Tools
# ---------------------------------------------------------------------------
def _connect_uia_window(hwnd: int):
    from pywinauto import Desktop

    return Desktop(backend="uia").window(handle=hwnd)


def _is_password_ctrl(ctrl) -> bool:
    try:
        return bool(ctrl.element_info.element.CurrentIsPassword)
    except Exception:
        return False


def _ctrl_value(ctrl) -> str:
    if _is_password_ctrl(ctrl):
        return "***REDACTED***"
    try:
        iface = ctrl.iface_value
        if iface is not None:
            return str(iface.CurrentValue or "")
    except Exception:
        pass
    try:
        return str(ctrl.window_text() or "")
    except Exception:
        return ""


def get_ui_state(window: str) -> dict[str, Any]:
    """Return a capped, structured UIA summary of the target window (up to 60 controls)."""
    gate = _gate_and_pace("get_ui_state", window, "-", mutating=False)
    if gate:
        return gate

    win, err = _find_window(window)
    if err or win is None:
        _append_log("get_ui_state", window, "-", 0, "blocked", err or "Window not found")
        return {"ok": False, "error": err}

    try:
        uia_win = _connect_uia_window(win["hwnd"])
        controls: list[dict[str, Any]] = []
        for ctrl in uia_win.descendants():
            if len(controls) >= 60:
                break
            try:
                if not ctrl.is_visible():
                    continue
                ei = ctrl.element_info
                ctype = str(ei.control_type or "")
                name = str(ei.name or "").strip()
                auto_id = str(ei.automation_id or "").strip()
                if not name and not auto_id and ctype not in {"Edit", "Document", "ComboBox"}:
                    continue
                val = _ctrl_value(ctrl)
                if len(val) > 120:
                    val = val[:120] + "..."
                controls.append(
                    {
                        "name": name[:80],
                        "automation_id": auto_id[:60],
                        "type": ctype,
                        "enabled": bool(ctrl.is_enabled()),
                        "value": val,
                    }
                )
            except Exception:
                continue

        stem = Path(win["process"]).stem.lower()
        note = ELECTRON_NON_UIA_NOTES.get(stem, "")
        payload = {
            "title": win["title"],
            "process": win["process"],
            "controls_count": len(controls),
            "controls": controls,
            "note": note,
        }
        _append_log("get_ui_state", win["title"], "-", 0, "allowed", f"{len(controls)} controls")
        return {"ok": True, "ui_state": _wrap_untrusted(json.dumps(payload, ensure_ascii=False))}
    except Exception as exc:
        _append_log("get_ui_state", win["title"], "-", 0, "error", str(exc))
        return {"ok": False, "error": str(exc)}


def _find_uia_element(uia_win, element: str):
    q = (element or "").strip().lower()
    if not q:
        return None
    exact_match = None
    partial_match = None
    type_match = None
    for ctrl in uia_win.descendants():
        try:
            if not ctrl.is_visible():
                continue
            ei = ctrl.element_info
            name = str(ei.name or "").strip().lower()
            auto_id = str(ei.automation_id or "").strip().lower()
            ctype = str(ei.control_type or "").strip().lower()
            if q == name or q == auto_id:
                exact_match = ctrl
                break
            if partial_match is None and (q in name or q in auto_id):
                partial_match = ctrl
            if type_match is None and q == ctype:
                type_match = ctrl
        except Exception:
            continue
    return exact_match or partial_match or type_match


def _requires_tier3_click(win_title: str, element_name: str) -> Optional[str]:
    el_low = (element_name or "").lower()
    t_low = (win_title or "").lower()
    for kw in TIER3_CLICK_KEYWORDS:
        if re.search(rf"\b{re.escape(kw)}\b", el_low):
            return f"Click '{element_name}' in '{win_title}' (matches sensitive action '{kw}')"
    if any(d in t_low for d in ("save as", "confirm", "replace", "overwrite", "delete")) and el_low in {"yes", "save", "ok", "replace"}:
        return f"Confirm file/dialog action '{element_name}' in '{win_title}'"
    return None


def ui_click(
    window: str,
    element: str,
    approval_id: str = "",
    allow_focus: bool = True,
) -> dict[str, Any]:
    """Click a UIA control inside the target window (Tier 3 gated for destructive/send/buy actions)."""
    gate = _gate_and_pace("ui_click", window, element, mutating=True)
    if gate:
        return gate

    win, err = _find_window(window)
    if err or win is None:
        _append_log("ui_click", window, element, 1, "blocked", err or "Window not found")
        return {"ok": False, "error": err}

    fg_err = _ensure_foreground(win, allow_focus=allow_focus)
    if fg_err:
        _append_log("ui_click", win["title"], element, 1, "blocked", fg_err)
        return {"ok": False, "error": fg_err}

    reason = _requires_tier3_click(win["title"], element)
    if reason:
        gate3 = _check_or_create_tier3("ui_click", win["title"], element, {}, reason, approval_id=approval_id)
        if gate3 is not None:
            return gate3

    try:
        uia_win = _connect_uia_window(win["hwnd"])
        ctrl = _find_uia_element(uia_win, element)
        if ctrl is None:
            _record_step_outcome(f"ui_click:{window}:{element}", False)
            _append_log("ui_click", win["title"], element, 1, "error", "Element not found")
            return {"ok": False, "error": f"Element '{element}' not found in '{win['title']}'."}

        ctrl_name = str(ctrl.element_info.name or element)
        reason_resolved = _requires_tier3_click(win["title"], ctrl_name)
        if reason_resolved and not reason:
            gate3 = _check_or_create_tier3("ui_click", win["title"], ctrl_name, {}, reason_resolved, approval_id=approval_id)
            if gate3 is not None:
                return gate3

        try:
            ctrl.invoke()
        except Exception:
            ctrl.click_input()
        _record_step_outcome(f"ui_click:{window}:{element}", True)
        _append_log("ui_click", win["title"], ctrl_name, 3 if (reason or reason_resolved) else 1, "allowed", "Clicked")
        return {"ok": True, "window": win["title"], "clicked": ctrl_name}
    except Exception as exc:
        _record_step_outcome(f"ui_click:{window}:{element}", False)
        _append_log("ui_click", win["title"], element, 1, "error", str(exc))
        return {"ok": False, "error": str(exc)}


def ui_type(
    window: str,
    element: str,
    text: str,
    allow_focus: bool = True,
) -> dict[str, Any]:
    """Type text into a non-password UIA control inside the target foreground window."""
    gate = _gate_and_pace("ui_type", window, element, mutating=True)
    if gate:
        return gate

    win, err = _find_window(window)
    if err or win is None:
        _append_log("ui_type", window, element, 1, "blocked", err or "Window not found")
        return {"ok": False, "error": err}

    t_low = win["title"].lower()
    if any(k in t_low for k in SENSITIVE_TITLE_KEYWORDS):
        msg = f"Refusing to type into credential/login/UAC window '{win['title']}'."
        _append_log("ui_type", win["title"], element, 1, "blocked", msg)
        return {"ok": False, "error": msg}

    fg_err = _ensure_foreground(win, allow_focus=allow_focus)
    if fg_err:
        _append_log("ui_type", win["title"], element, 1, "blocked", fg_err)
        return {"ok": False, "error": fg_err}

    redacted = f"<redacted {len(text)} chars>" if len(text) > 40 else text
    try:
        uia_win = _connect_uia_window(win["hwnd"])
        ctrl = _find_uia_element(uia_win, element)
        if ctrl is None:
            _record_step_outcome(f"ui_type:{window}:{element}", False)
            _append_log("ui_type", win["title"], element, 1, "error", "Element not found")
            return {"ok": False, "error": f"Element '{element}' not found in '{win['title']}'."}

        if _is_password_ctrl(ctrl) or "password" in str(ctrl.element_info.name or "").lower():
            msg = "Refusing to type into a password field."
            _append_log("ui_type", win["title"], element, 1, "blocked", msg)
            return {"ok": False, "error": msg}

        try:
            ctrl.set_focus()
        except Exception:
            pass
        try:
            ctrl.set_edit_text(text)
        except Exception:
            ctrl.type_keys(text, with_spaces=True, with_newlines=True)

        _record_step_outcome(f"ui_type:{window}:{element}", True)
        _append_log("ui_type", win["title"], element, 1, "allowed", f"Typed {redacted!r}")
        return {"ok": True, "window": win["title"], "element": element, "length": len(text)}
    except Exception as exc:
        _record_step_outcome(f"ui_type:{window}:{element}", False)
        _append_log("ui_type", win["title"], element, 1, "error", str(exc))
        return {"ok": False, "error": str(exc)}


def ui_select(window: str, element: str, value: str, allow_focus: bool = True) -> dict[str, Any]:
    """Select an option inside a ComboBox, ListBox, or Tab control."""
    gate = _gate_and_pace("ui_select", window, element, mutating=True)
    if gate:
        return gate

    win, err = _find_window(window)
    if err or win is None:
        return {"ok": False, "error": err}
    fg_err = _ensure_foreground(win, allow_focus=allow_focus)
    if fg_err:
        return {"ok": False, "error": fg_err}

    try:
        uia_win = _connect_uia_window(win["hwnd"])
        ctrl = _find_uia_element(uia_win, element)
        if ctrl is None:
            _record_step_outcome(f"ui_select:{window}:{element}", False)
            return {"ok": False, "error": f"Element '{element}' not found in '{win['title']}'."}
        ctrl.select(value)
        _record_step_outcome(f"ui_select:{window}:{element}", True)
        _append_log("ui_select", win["title"], element, 1, "allowed", f"Selected {value}")
        return {"ok": True, "window": win["title"], "element": element, "selected": value}
    except Exception as exc:
        _record_step_outcome(f"ui_select:{window}:{element}", False)
        _append_log("ui_select", win["title"], element, 1, "error", str(exc))
        return {"ok": False, "error": str(exc)}


def ui_scroll(window: str, direction: str = "down", amount: int = 3, allow_focus: bool = True) -> dict[str, Any]:
    """Scroll inside the target foreground window."""
    gate = _gate_and_pace("ui_scroll", window, direction, mutating=True)
    if gate:
        return gate

    win, err = _find_window(window)
    if err or win is None:
        return {"ok": False, "error": err}
    fg_err = _ensure_foreground(win, allow_focus=allow_focus)
    if fg_err:
        return {"ok": False, "error": fg_err}

    d = direction.strip().lower()
    if d not in {"up", "down"}:
        return {"ok": False, "error": "Direction must be 'up' or 'down'."}
    dist = max(1, min(15, int(amount))) * (1 if d == "up" else -1)
    try:
        import win32gui
        from pywinauto import mouse

        l, t, r, b = win32gui.GetWindowRect(win["hwnd"])
        mouse.scroll(coords=((l + r) // 2, (t + b) // 2), wheel_dist=dist)
        _record_step_outcome(f"ui_scroll:{window}", True)
        _append_log("ui_scroll", win["title"], d, 1, "allowed", f"amount={amount}")
        return {"ok": True, "window": win["title"], "direction": d, "amount": amount}
    except Exception as exc:
        _record_step_outcome(f"ui_scroll:{window}", False)
        return {"ok": False, "error": str(exc)}


def ui_hotkey(
    window: str,
    keys: str,
    approval_id: str = "",
    allow_focus: bool = True,
) -> dict[str, Any]:
    """Send an allow-listed hotkey to the target foreground window (Alt+F4 requires Tier 3)."""
    gate = _gate_and_pace("ui_hotkey", window, keys, mutating=True)
    if gate:
        return gate

    norm = "+".join(p.strip().lower() for p in (keys or "").split("+") if p.strip())
    if norm not in SAFE_HOTKEYS:
        msg = f"Hotkey '{keys}' is not in the allow-list."
        _append_log("ui_hotkey", window, keys, 1, "blocked", msg)
        return {"ok": False, "error": msg}

    win, err = _find_window(window)
    if err or win is None:
        _append_log("ui_hotkey", window, keys, 1, "blocked", err or "Window not found")
        return {"ok": False, "error": err}

    fg_err = _ensure_foreground(win, allow_focus=allow_focus)
    if fg_err:
        _append_log("ui_hotkey", win["title"], keys, 1, "blocked", fg_err)
        return {"ok": False, "error": fg_err}

    if norm == "alt+f4":
        gate3 = _check_or_create_tier3(
            "ui_hotkey",
            win["title"],
            "Alt+F4",
            {"keys": norm},
            f"Close '{win['title']}' via Alt+F4",
            approval_id=approval_id,
        )
        if gate3 is not None:
            return gate3

    try:
        from pywinauto.keyboard import send_keys

        for seq in SAFE_HOTKEYS[norm]:
            send_keys(seq, pause=0.02)
        _record_step_outcome(f"ui_hotkey:{window}:{norm}", True)
        _append_log("ui_hotkey", win["title"], norm, 3 if norm == "alt+f4" else 1, "allowed", "Sent hotkey")
        return {"ok": True, "window": win["title"], "keys": norm}
    except Exception as exc:
        _record_step_outcome(f"ui_hotkey:{window}:{norm}", False)
        return {"ok": False, "error": str(exc)}


def read_window_text(window: str) -> dict[str, Any]:
    """Read visible text from the target window (redacting password fields, wrapped in <app_data>)."""
    gate = _gate_and_pace("read_window_text", window, "-", mutating=False)
    if gate:
        return gate

    win, err = _find_window(window)
    if err or win is None:
        return {"ok": False, "error": err}

    try:
        uia_win = _connect_uia_window(win["hwnd"])
        chunks: list[str] = []
        seen: set[str] = set()
        for ctrl in uia_win.descendants():
            if len(chunks) >= 80:
                break
            try:
                if not ctrl.is_visible():
                    continue
                val = _ctrl_value(ctrl).strip()
                if val and val not in seen:
                    seen.add(val)
                    chunks.append(val)
            except Exception:
                continue
        joined = "\n".join(chunks)[:4000]
        _append_log("read_window_text", win["title"], "-", 0, "allowed", f"{len(joined)} chars")
        return {"ok": True, "window": win["title"], "text": _wrap_untrusted(joined)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def screenshot_window(window: str) -> dict[str, Any]:
    """Capture only the target window's bounding box to captures/."""
    gate = _gate_and_pace("screenshot_window", window, "-", mutating=False)
    if gate:
        return gate

    win, err = _find_window(window)
    if err or win is None:
        return {"ok": False, "error": err}

    try:
        import mss
        import mss.tools
        import win32gui

        l, t, r, b = win32gui.GetWindowRect(win["hwnd"])
        w, h = max(1, r - l), max(1, b - t)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = config.CAPTURES_DIR / f"win_{stamp}.png"
        with mss.mss() as sct:
            shot = sct.grab({"left": l, "top": t, "width": w, "height": h})
            mss.tools.to_png(shot.rgb, shot.size, output=str(out_path))
        _append_log("screenshot_window", win["title"], "-", 0, "allowed", out_path.name)
        return {"ok": True, "window": win["title"], "path": str(out_path), "width": w, "height": h}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _has_unsaved_changes(win: dict[str, Any]) -> bool:
    """Detect unsaved changes (e.g. '*' prefix/suffix in title or non-empty Notepad document)."""
    title = win["title"]
    if title.startswith("*") or title.endswith("*") or "unsaved" in title.lower():
        return True
    if "notepad" in win["process"].lower():
        try:
            uia_win = _connect_uia_window(win["hwnd"])
            for ctrl in uia_win.descendants():
                try:
                    ctype = str(ctrl.element_info.control_type or "")
                    if ctype in {"Document", "Edit"}:
                        if _ctrl_value(ctrl).strip():
                            return True
                except Exception:
                    continue
        except Exception:
            pass
    return False


def close_window_guarded(window: str, approval_id: str = "") -> dict[str, Any]:
    """Close a window safely, requiring Tier 3 HUD approval if unsaved changes are detected."""
    gate = _gate_and_pace("close_window_guarded", window, "-", mutating=True)
    if gate:
        return gate

    win, err = _find_window(window)
    if err or win is None:
        _append_log("close_window_guarded", window, "-", 1, "blocked", err or "Window not found")
        return {"ok": False, "error": err}

    if _has_unsaved_changes(win):
        gate3 = _check_or_create_tier3(
            "close_window_guarded",
            win["title"],
            "Close",
            {"title": win["title"]},
            f"Close '{win['title']}' (unsaved changes detected)",
            approval_id=approval_id,
        )
        if gate3 is not None:
            return gate3

    try:
        import win32con
        import win32gui

        win32gui.PostMessage(win["hwnd"], win32con.WM_CLOSE, 0, 0)
        _append_log("close_window_guarded", win["title"], "Close", 1, "allowed", "Posted WM_CLOSE")
        return {"ok": True, "closed": win["title"]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Global Kill-Switch Hotkey (Ctrl+Shift+Pause)
# ---------------------------------------------------------------------------
_HOTKEY_LOCK = threading.Lock()
_HOTKEY_LISTENER: Optional[Any] = None
_HOTKEY_CALLBACK: Optional[Callable[[], None]] = None


def start_kill_switch_hotkey(on_trigger: Optional[Callable[[], None]] = None) -> Optional[Any]:
    """Register the global Ctrl+Shift+Pause kill switch once (singleton); repeat calls reuse the listener."""
    global _HOTKEY_LISTENER, _HOTKEY_CALLBACK
    with _HOTKEY_LOCK:
        if on_trigger is not None:
            _HOTKEY_CALLBACK = on_trigger
        existing = _HOTKEY_LISTENER
        if existing is not None and existing.is_alive():
            return existing
        try:
            from pynput import keyboard

            def _fire() -> None:
                set_kill_switch(True, reason="Global Ctrl+Shift+Pause hotkey")
                cb = _HOTKEY_CALLBACK
                if cb is not None:
                    try:
                        cb()
                    except Exception:
                        pass

            hotkeys = keyboard.GlobalHotKeys({"<ctrl>+<shift>+<pause>": _fire})
            hotkeys.daemon = True
            hotkeys.start()
            _HOTKEY_LISTENER = hotkeys
            return hotkeys
        except Exception:
            return None


def stop_kill_switch_hotkey() -> None:
    """Cleanly stop the global kill-switch listener thread on shutdown."""
    global _HOTKEY_LISTENER
    with _HOTKEY_LOCK:
        listener = _HOTKEY_LISTENER
        _HOTKEY_LISTENER = None
    if listener is not None:
        try:
            listener.stop()
        except Exception:
            pass
