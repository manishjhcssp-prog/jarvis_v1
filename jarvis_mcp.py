"""Standalone stdio MCP server exposing Windows PC control tools to Antigravity CLI."""

from __future__ import annotations

import json
import sys
from typing import Any, Callable

import config
import system_actions
import ui_control
from adapters import games as games_adapter
from adapters import spotify as spotify_adapter
from adapters import vscode as vscode_adapter
import desktop_control

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_system_status",
        "description": "Get CPU, RAM, disk, battery, uptime, active window, and time.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "control_volume",
        "description": "Control Windows master volume.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["up", "down", "mute", "unmute", "set"]},
                "level": {"type": "integer", "minimum": 0, "maximum": 100},
                "steps": {"type": "integer", "minimum": 1, "maximum": 25, "default": 5},
            },
            "required": ["action"],
        },
    },
    {
        "name": "media_control",
        "description": "Control media playback.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["play_pause", "next", "previous", "stop"]},
            },
            "required": ["action"],
        },
    },
    {
        "name": "open_application",
        "description": "Launch a Windows app by name or path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name_or_path": {"type": "string"},
            },
            "required": ["name_or_path"],
        },
    },
    {
        "name": "open_url",
        "description": "Open a URL in the default browser.",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "play_youtube",
        "description": "Search YouTube and immediately open & auto-play the top matching video/song.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "manage_window",
        "description": "List, focus, minimize, maximize, or close windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "focus", "minimize", "maximize", "close"]},
                "title_query": {"type": "string", "default": ""},
            },
            "required": ["action"],
        },
    },
    {
        "name": "clipboard",
        "description": "Read or set clipboard text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set"]},
                "text": {"type": "string", "default": ""},
            },
            "required": ["action"],
        },
    },
    {
        "name": "take_screenshot",
        "description": "Capture desktop screenshot to PNG.",
        "inputSchema": {
            "type": "object",
            "properties": {"filename": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "lock_screen",
        "description": "Lock the Windows PC.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "remember_fact",
        "description": "Save a persistent fact or preference.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "recall_facts",
        "description": "Retrieve saved facts or preferences.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "forget_fact",
        "description": "Delete a saved fact by key (or '*' to clear all).",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "set_timer",
        "description": "Set a local timer or reminder in seconds.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "seconds": {"type": "integer", "minimum": 1, "maximum": 86400},
                "label": {"type": "string", "default": ""},
            },
            "required": ["seconds"],
        },
    },
    {
        "name": "list_timers",
        "description": "List active timers and remaining seconds.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "cancel_timer",
        "description": "Cancel matching or all active timers.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "list_installed_apps",
        "description": "Search installed Windows apps (max 10 fuzzy matches).",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "launch_app",
        "description": "Launch or focus an installed non-blocklisted Windows app by name.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "get_ui_state",
        "description": "Inspect visible UIA controls of a named target window (passwords redacted).",
        "inputSchema": {
            "type": "object",
            "properties": {"window": {"type": "string"}},
            "required": ["window"],
        },
    },
    {
        "name": "ui_click",
        "description": "Click a named UIA control in a target window (Tier 3 requires approval_id).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "string"},
                "element": {"type": "string"},
                "approval_id": {"type": "string", "default": ""},
            },
            "required": ["window", "element"],
        },
    },
    {
        "name": "ui_type",
        "description": "Type text into a non-password UIA control in a target foreground window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "string"},
                "element": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["window", "element", "text"],
        },
    },
    {
        "name": "ui_select",
        "description": "Select an option in a ComboBox, List, or Tab in a target window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "string"},
                "element": {"type": "string"},
                "value": {"type": "string"},
            },
            "required": ["window", "element", "value"],
        },
    },
    {
        "name": "ui_scroll",
        "description": "Scroll up or down inside a target window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "string"},
                "direction": {"type": "string", "enum": ["up", "down"], "default": "down"},
                "amount": {"type": "integer", "minimum": 1, "maximum": 15, "default": 3},
            },
            "required": ["window"],
        },
    },
    {
        "name": "ui_hotkey",
        "description": "Send an allow-listed hotkey to a target window (Alt+F4 requires approval_id).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "string"},
                "keys": {"type": "string"},
                "approval_id": {"type": "string", "default": ""},
            },
            "required": ["window", "keys"],
        },
    },
    {
        "name": "read_window_text",
        "description": "Read visible text from a target window wrapped in <app_data>.",
        "inputSchema": {
            "type": "object",
            "properties": {"window": {"type": "string"}},
            "required": ["window"],
        },
    },
    {
        "name": "screenshot_window",
        "description": "Capture a screenshot of a named target window.",
        "inputSchema": {
            "type": "object",
            "properties": {"window": {"type": "string"}},
            "required": ["window"],
        },
    },
    {
        "name": "close_window_guarded",
        "description": "Close a window; requires approval_id if unsaved changes exist.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "string"},
                "approval_id": {"type": "string", "default": ""},
            },
            "required": ["window"],
        },
    },
    {
        "name": "spotify_search_play",
        "description": "Search and play a track on Spotify.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
    {
        "name": "spotify_pause",
        "description": "Pause Spotify playback.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "spotify_resume",
        "description": "Resume Spotify playback.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "spotify_next",
        "description": "Skip to next Spotify track.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "spotify_previous",
        "description": "Return to previous Spotify track.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "spotify_queue",
        "description": "Queue a track on Spotify.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
    {
        "name": "spotify_volume",
        "description": "Set Spotify playback volume (0-100).",
        "inputSchema": {"type": "object", "properties": {"level": {"type": "integer", "minimum": 0, "maximum": 100}}, "required": ["level"]},
    },
    {
        "name": "spotify_now_playing",
        "description": "Get currently playing Spotify track.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "spotify_devices",
        "description": "List available Spotify playback devices.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "vscode_open",
        "description": "Open an allowed file or folder in VS Code.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    },
    {
        "name": "vscode_goto",
        "description": "Open an allowed file at a line number in VS Code.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "line": {"type": "integer", "minimum": 1, "default": 1}},
            "required": ["path"],
        },
    },
    {
        "name": "launch_game_launcher",
        "description": "Open Rockstar Games Launcher.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "launch_game",
        "description": "Launch an installed game by name from Start Menu index.",
        "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    },
    {
        "name": "close_game_launcher",
        "description": "Close Rockstar Games Launcher (checks unsaved state).",
        "inputSchema": {"type": "object", "properties": {"approval_id": {"type": "string", "default": ""}}},
    },
]

DISPATCH: dict[str, Callable[..., dict[str, Any]]] = {
    "get_system_status": lambda **kw: system_actions.get_system_status(),
    "control_volume": system_actions.control_volume,
    "media_control": system_actions.media_control,
    "open_application": system_actions.open_application,
    "open_url": system_actions.open_url,
    "play_youtube": system_actions.play_youtube,
    "manage_window": system_actions.manage_window,
    "clipboard": system_actions.clipboard,
    "take_screenshot": system_actions.take_screenshot,
    "lock_screen": lambda **kw: system_actions.lock_screen(),
    "remember_fact": system_actions.remember_fact,
    "recall_facts": system_actions.recall_facts,
    "forget_fact": system_actions.forget_fact,
    "set_timer": system_actions.set_timer,
    "list_timers": lambda **kw: system_actions.list_timers(),
    "cancel_timer": system_actions.cancel_timer,
    "list_installed_apps": ui_control.list_installed_apps,
    "launch_app": lambda **kw: ui_control.launch_app(kw["name"] if "name" in kw else kw["app"]),
    "get_ui_state": ui_control.get_ui_state,
    "ui_click": ui_control.ui_click,
    "ui_type": ui_control.ui_type,
    "ui_select": ui_control.ui_select,
    "ui_scroll": ui_control.ui_scroll,
    "ui_hotkey": ui_control.ui_hotkey,
    "read_window_text": ui_control.read_window_text,
    "screenshot_window": ui_control.screenshot_window,
    "close_window_guarded": ui_control.close_window_guarded,
    "spotify_search_play": spotify_adapter.spotify_search_play,
    "spotify_pause": lambda **kw: spotify_adapter.spotify_pause(),
    "spotify_resume": lambda **kw: spotify_adapter.spotify_resume(),
    "spotify_next": lambda **kw: spotify_adapter.spotify_next(),
    "spotify_previous": lambda **kw: spotify_adapter.spotify_previous(),
    "spotify_queue": spotify_adapter.spotify_queue,
    "spotify_volume": spotify_adapter.spotify_volume,
    "spotify_now_playing": lambda **kw: spotify_adapter.spotify_now_playing(),
    "spotify_devices": lambda **kw: spotify_adapter.spotify_devices(),
    "vscode_open": vscode_adapter.vscode_open,
    "vscode_goto": vscode_adapter.vscode_goto,
    "launch_game_launcher": lambda **kw: games_adapter.launch_game_launcher(),
    "launch_game": games_adapter.launch_game,
    "close_game_launcher": games_adapter.close_game_launcher,
}

TOOLS.extend(desktop_control.TOOLS)
DISPATCH.update(desktop_control.DISPATCH)


def _send(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _handle_request(req: dict[str, Any]) -> None:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "initialize":
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "jarvis_pc", "version": "1.0.0"},
                },
            }
        )
        return

    if method in ("notifications/initialized", "notifications/cancelled"):
        return

    if method == "ping":
        if req_id is not None:
            _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        return

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        fn = DISPATCH.get(name)
        if fn is None:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": json.dumps({"error": f"Unknown tool: {name}"})}],
                    },
                }
            )
            return

        try:
            call_args = dict(args) if isinstance(args, dict) else {}
            result = fn(**call_args)
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": False,
                        "content": [{"type": "text", "text": json.dumps(result)}],
                    },
                }
            )
        except Exception as exc:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    },
                }
            )
        return

    if req_id is not None:
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )


def main() -> None:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"Invalid JSON: {exc}\n")
            continue
        _handle_request(req)


if __name__ == "__main__":
    main()
