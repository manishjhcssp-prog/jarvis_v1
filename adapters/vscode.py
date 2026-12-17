"""VS Code adapter with strict path allow-listing and no terminal/command-palette access."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
from typing import Any

import config
import ui_control

_BLOCKED_NAMES = {".env", ".ssh", "id_rsa", "id_ed25519", "credentials.json", "local state", "login data"}
_BLOCKED_DIR_PARTS = {".ssh", "user data", "windows", "system32", "program files", "program files (x86)"}


def _validate_vscode_path(raw_path: str) -> tuple[bool, Path | str]:
    raw = (raw_path or "").strip()
    if not raw or raw.startswith("-"):
        return False, "Invalid path."
    try:
        resolved = Path(raw).expanduser().resolve()
    except Exception as exc:
        return False, f"Invalid path: {exc}"

    parts_low = {p.lower() for p in resolved.parts}
    name_low = resolved.name.lower()
    if name_low in _BLOCKED_NAMES or name_low.startswith(".env") or parts_low & _BLOCKED_DIR_PARTS:
        return False, f"Access to '{resolved}' is blocked by security policy."

    allowed = False
    for root in config.VSCODE_ALLOWED_ROOTS:
        try:
            root_res = root.resolve()
            if resolved == root_res or resolved.is_relative_to(root_res):
                allowed = True
                break
        except Exception:
            continue
    if not allowed:
        return False, f"Path '{resolved}' is outside allowed VS Code roots (project, Documents, Desktop)."
    if not resolved.exists():
        return False, f"Path '{resolved}' does not exist."
    return True, resolved


def _find_code_bin() -> str | None:
    return shutil.which("code.cmd") or shutil.which("code")


def vscode_open(path: str) -> dict[str, Any]:
    """Open an allowed file or folder in VS Code (shell=False, fixed argv)."""
    gate = ui_control._gate_and_pace("vscode_open", "VS Code", path, mutating=True)
    if gate:
        return gate

    ok, res_or_err = _validate_vscode_path(path)
    if not ok:
        ui_control._append_log("vscode_open", "VS Code", path, 1, "blocked", str(res_or_err))
        return {"ok": False, "error": str(res_or_err)}

    code_bin = _find_code_bin()
    if not code_bin:
        return {"ok": False, "error": "VS Code CLI ('code') was not found on PATH."}

    try:
        subprocess.Popen(
            [code_bin, "--", str(res_or_err)],
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ui_control._append_log("vscode_open", "VS Code", str(res_or_err), 1, "allowed", "Opened")
        return {"ok": True, "opened": str(res_or_err)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def vscode_goto(path: str, line: int = 1) -> dict[str, Any]:
    """Open an allowed file at a specific line in VS Code (shell=False, fixed argv)."""
    gate = ui_control._gate_and_pace("vscode_goto", "VS Code", f"{path}:{line}", mutating=True)
    if gate:
        return gate

    ok, res_or_err = _validate_vscode_path(path)
    if not ok:
        ui_control._append_log("vscode_goto", "VS Code", path, 1, "blocked", str(res_or_err))
        return {"ok": False, "error": str(res_or_err)}

    line_num = max(1, int(line))
    code_bin = _find_code_bin()
    if not code_bin:
        return {"ok": False, "error": "VS Code CLI ('code') was not found on PATH."}

    try:
        subprocess.Popen(
            [code_bin, "--goto", f"{res_or_err}:{line_num}"],
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ui_control._append_log("vscode_goto", "VS Code", f"{res_or_err}:{line_num}", 1, "allowed", "Opened at line")
        return {"ok": True, "opened": str(res_or_err), "line": line_num}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
