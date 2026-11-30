"""Standalone stdio MCP server exposing Windows PC control tools to Antigravity CLI."""

from __future__ import annotations

import json
import sys
from typing import Any, Callable

import system_actions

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
        "name": "power_control",
        "description": "Shutdown, restart, sleep, or cancel shutdown.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["shutdown", "restart", "sleep", "cancel"]},
                "delay_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "default": 3},
            },
            "required": ["action"],
        },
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
    "power_control": system_actions.power_control,
    "remember_fact": system_actions.remember_fact,
    "recall_facts": system_actions.recall_facts,
    "forget_fact": system_actions.forget_fact,
    "set_timer": system_actions.set_timer,
    "list_timers": lambda **kw: system_actions.list_timers(),
    "cancel_timer": system_actions.cancel_timer,
}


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
            result = fn(**args)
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
