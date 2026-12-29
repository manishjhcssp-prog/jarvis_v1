"""FastAPI + WebSocket server for the J.A.R.V.I.S. sci-fi HUD."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import secrets
import threading
from typing import Any, Callable, Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
import uvicorn

import config
import system_actions
import ui_control


class HudBridge:
    """Thread-safe state + event broadcaster shared between Jarvis loop and WebSocket HUD."""

    def __init__(self) -> None:
        self.state: str = "IDLE"
        self.status_detail: str = "Wake word active — say 'Hey Jarvis'"
        self.wake_enabled: bool = True
        self.model: str = config.DEFAULT_MODEL
        self.voice: str = config.DEFAULT_VOICE
        self.voice_mode: str = config.load_voice_mode()
        self.live_voice: str = config.load_live_voice()
        self.live_audio_output: str = config.load_live_audio_output()
        self.live_active: bool = False
        self.live_muted: bool = False
        self.live_detail: str = ""
        self.audio_level: float = 0.0
        self.messages: list[dict[str, Any]] = []
        self._msg_seq: int = 0
        self.launch_key: Optional[str] = secrets.token_urlsafe(24)
        self.session_cookie: str = secrets.token_urlsafe(24)
        self._clients: set[WebSocket] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._send_lock: Optional[asyncio.Lock] = None
        self._check_inflight: bool = False

        # Callbacks wired by jarvis.py
        self.on_text_command: Optional[Callable[[str], None]] = None
        self.on_trigger_mic: Optional[Callable[[], None]] = None
        self.on_stop_speaking: Optional[Callable[[], None]] = None
        self.on_stop_task: Optional[Callable[[], None]] = None
        self.on_rearm_ui: Optional[Callable[[], None]] = None
        self.on_toggle_wake: Optional[Callable[[bool], None]] = None
        self.on_change_model: Optional[Callable[[str], None]] = None
        self.on_change_voice: Optional[Callable[[str], None]] = None
        self.on_change_voice_mode: Optional[Callable[[str], None]] = None
        self.on_end_live: Optional[Callable[[], None]] = None
        self.on_toggle_live_mute: Optional[Callable[[bool], None]] = None
        self.on_change_live_voice: Optional[Callable[[str], None]] = None
        self.on_change_live_audio_output: Optional[Callable[[str], None]] = None
        self.on_reset_session: Optional[Callable[[], None]] = None
        self.on_check_connection: Optional[Callable[[], dict[str, Any]]] = None

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._send_lock = asyncio.Lock()

    def detach_loop(self) -> None:
        self._loop = None
        self._send_lock = None

    def _emit(self, payload: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or not self._clients:
            return
        msg = json.dumps(payload)
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast(msg), loop)
        except RuntimeError:
            # Loop shutting down
            pass

    async def _broadcast(self, text: str) -> None:
        if not self._clients:
            return
        lock = self._send_lock
        if lock is not None:
            async with lock:
                await self._broadcast_unlocked(text)
        else:
            await self._broadcast_unlocked(text)

    async def _broadcast_unlocked(self, text: str) -> None:
        dead = []
        for ws in list(self._clients):
            try:
                await ws.send_text(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)

    async def close_all_clients(self, code: int = 1001) -> None:
        clients = list(self._clients)
        self._clients.clear()
        for ws in clients:
            try:
                await ws.close(code=code)
            except Exception:
                pass

    def set_state(self, state: str, detail: str = "") -> None:
        self.state = state
        if detail:
            self.status_detail = detail
        self._emit({"type": "state", "state": self.state, "detail": self.status_detail})

    def set_level(self, level: float) -> None:
        self.audio_level = level
        self._emit({"type": "level", "level": round(level, 3)})

    def set_spectrum(self, bands: list[float]) -> None:
        self._emit({"type": "spectrum", "bands": bands})

    def add_message(self, role: str, text: str, meta: str = "") -> None:
        self._msg_seq += 1
        entry = {"id": self._msg_seq, "role": role, "text": text, "meta": meta}
        self.messages.append(entry)
        if len(self.messages) > 60:
            self.messages = self.messages[-60:]
        self._emit({"type": "message", **entry})

    def stream_token(self, delta: str) -> None:
        self._emit({"type": "token", "delta": delta})

    def set_model(self, model_id: str) -> None:
        self.model = model_id
        self._emit({"type": "config", "model": self.model, "voice": self.voice, "voice_mode": self.voice_mode, "wake_enabled": self.wake_enabled})

    def set_voice(self, voice_id: str) -> None:
        self.voice = voice_id
        self._emit({"type": "config", "model": self.model, "voice": self.voice, "voice_mode": self.voice_mode, "wake_enabled": self.wake_enabled})

    def set_voice_mode(self, mode: str) -> None:
        self.voice_mode = "api" if str(mode).strip().lower() == "api" else "agy"
        self._emit({"type": "config", "model": self.model, "voice": self.voice, "voice_mode": self.voice_mode, "live_voice": self.live_voice, "wake_enabled": self.wake_enabled})

    def set_live_voice(self, voice_name: str) -> None:
        self.live_voice = voice_name
        self._emit({"type": "config", "model": self.model, "voice": self.voice, "voice_mode": self.voice_mode, "live_voice": self.live_voice, "live_audio_output": self.live_audio_output, "wake_enabled": self.wake_enabled})

    def set_live_audio_output(self, mode: str) -> None:
        self.live_audio_output = "headphones" if str(mode).strip().lower() == "headphones" else "speakers"
        self._emit({"type": "config", "model": self.model, "voice": self.voice, "voice_mode": self.voice_mode, "live_voice": self.live_voice, "live_audio_output": self.live_audio_output, "wake_enabled": self.wake_enabled})

    def set_live_status(self, active: bool, muted: bool, detail: str = "") -> None:
        self.live_active = bool(active)
        self.live_muted = bool(muted)
        self.live_detail = detail
        self._emit({"type": "live_status", "active": self.live_active, "muted": self.live_muted, "detail": self.live_detail})

    def emit_live_caption(self, role: str, text: str, final: bool = False) -> None:
        self._emit({"type": "live_caption", "role": role, "text": text, "final": bool(final)})

    def snapshot(self) -> dict[str, Any]:
        stats = {}
        try:
            stats = system_actions.get_system_status()
        except Exception:
            pass
        return {
            "type": "init",
            "state": self.state,
            "detail": self.status_detail,
            "wake_enabled": self.wake_enabled,
            "model": self.model,
            "models": [{"id": m[0], "label": m[1]} for m in config.AVAILABLE_MODELS],
            "voice": self.voice,
            "voice_mode": self.voice_mode,
            "live_voice": self.live_voice,
            "live_audio_output": self.live_audio_output,
            "live_voices": [{"id": v[0], "label": v[1]} for v in config.AVAILABLE_LIVE_VOICES],
            "live_active": self.live_active,
            "live_muted": self.live_muted,
            "live_detail": self.live_detail,
            "voices": [{"id": v[0], "label": v[1]} for v in config.AVAILABLE_VOICES],
            "messages": self.messages,
            "stats": stats,
            "ui_disabled": ui_control.is_ui_disabled(),
        }


def create_app(bridge: HudBridge) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        bridge.attach_loop(asyncio.get_running_loop())

        async def telemetry_loop() -> None:
            log_offset = config.UI_ACTION_LOG_FILE.stat().st_size if config.UI_ACTION_LOG_FILE.exists() else 0
            seen_approvals: set[str] = set()
            tick = 0
            while True:
                if not bridge._clients:
                    await asyncio.sleep(1.0)
                    continue
                await asyncio.sleep(0.5)
                tick += 1
                if tick % 4 == 0:
                    try:
                        stats = await asyncio.to_thread(system_actions.get_system_status)
                        await bridge._broadcast(json.dumps({"type": "stats", "stats": stats}))
                    except Exception:
                        pass
                try:
                    if config.UI_ACTION_LOG_FILE.exists():
                        size = config.UI_ACTION_LOG_FILE.stat().st_size
                        if size < log_offset:
                            log_offset = 0
                        if size > log_offset:
                            with config.UI_ACTION_LOG_FILE.open("r", encoding="utf-8", errors="replace") as f:
                                f.seek(log_offset)
                                new_lines = f.read().splitlines()
                                log_offset = f.tell()
                            for ln in new_lines[-12:]:
                                try:
                                    ev = json.loads(ln)
                                    await bridge._broadcast(json.dumps({"type": "ui_action", **ev}))
                                    ev_status = str(ev.get("status") or "allowed")
                                    mapped_status = "success" if ev_status == "allowed" else "failed" if ev_status in {"blocked", "error"} else ev_status
                                    await bridge._broadcast(
                                        json.dumps(
                                            {
                                                "type": "tool_event",
                                                "id": f"ui_{ev.get('ts', '')}_{ev.get('tool', '')}",
                                                "name": str(ev.get("tool") or "tool"),
                                                "args_summary": f"{ev.get('window') or '-'} / {ev.get('element') or '-'}",
                                                "detail": str(ev.get("detail") or ""),
                                                "status": mapped_status,
                                                "started_at": str(ev.get("ts") or ""),
                                                "duration_ms": ev.get("duration_ms"),
                                            }
                                        )
                                    )
                                except Exception:
                                    pass
                    st = ui_control._read_state()
                    pending = st.get("pending_approvals") or {}
                    # Prune resolved/expired IDs so seen_approvals stays bounded
                    active_pending_ids = {
                        aid for aid, ap in pending.items() if ap.get("status") == "pending"
                    }
                    seen_approvals.intersection_update(active_pending_ids)
                    for aid in active_pending_ids:
                        if aid not in seen_approvals:
                            ap = pending[aid]
                            seen_approvals.add(aid)
                            await bridge._broadcast(
                                json.dumps(
                                    {
                                        "type": "approval_request",
                                        "action_id": aid,
                                        "summary": ap.get("summary", ""),
                                        "tool": ap.get("tool", ""),
                                        "window": ap.get("window", ""),
                                        "expires_at": ap.get("expires_at", 0),
                                    }
                                )
                            )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass

        task = asyncio.create_task(telemetry_loop())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await bridge.close_all_clients(code=1001)
            bridge.detach_loop()

    app = FastAPI(title="J.A.R.V.I.S. HUD", lifespan=lifespan)

    expected_host = f"{config.HUD_HOST}:{config.HUD_PORT}"
    expected_origin = f"http://{expected_host}"

    @app.get("/")
    async def index(request: Request) -> Response:
        if request.headers.get("host") != expected_host:
            return Response(status_code=403, content="Forbidden host")

        k = request.query_params.get("k", "")
        if k and bridge.launch_key and secrets.compare_digest(k, bridge.launch_key):
            bridge.launch_key = None  # single-use
            resp = RedirectResponse(url="/", status_code=303)
            resp.set_cookie(
                key="jarvis_hud",
                value=bridge.session_cookie,
                httponly=True,
                samesite="strict",
                path="/",
            )
            return resp

        cookie_val = request.cookies.get("jarvis_hud", "")
        if not cookie_val or not secrets.compare_digest(cookie_val, bridge.session_cookie):
            return Response(status_code=403, content="Unauthorized HUD access")

        html = (config.STATIC_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(content=html)

    def _is_authorized_hud_request(request: Request) -> bool:
        if request.headers.get("host") != expected_host:
            return False
        cookie_val = request.cookies.get("jarvis_hud", "")
        return bool(cookie_val and secrets.compare_digest(cookie_val, bridge.session_cookie))

    def _serve_restricted_file(request: Request, allowed_root, rel_path: str) -> Response:
        if not _is_authorized_hud_request(request):
            return Response(status_code=403, content="Unauthorized static access")
        root = allowed_root.resolve()
        target = (root / rel_path).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return Response(status_code=403, content="Forbidden path")
        if not target.is_file():
            return Response(status_code=404, content="Not found")
        media_type = None
        suffix = target.suffix.lower()
        if suffix in (".js", ".mjs"):
            media_type = "application/javascript"
        elif suffix == ".vrm":
            media_type = "application/octet-stream"
        elif suffix == ".json":
            media_type = "application/json"
        return FileResponse(path=target, media_type=media_type)

    @app.get("/static/avatar.js")
    async def static_avatar_js(request: Request) -> Response:
        return _serve_restricted_file(request, config.STATIC_DIR, "avatar.js")

    @app.get("/static/vendor/{file_path:path}")
    async def static_vendor(request: Request, file_path: str) -> Response:
        return _serve_restricted_file(request, config.STATIC_DIR / "vendor", file_path)

    @app.get("/static/avatars/{file_path:path}")
    async def static_avatars(request: Request, file_path: str) -> Response:
        return _serve_restricted_file(request, config.STATIC_DIR / "avatars", file_path)

    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket) -> None:
        host = websocket.headers.get("host")
        origin = websocket.headers.get("origin")
        cookie_val = websocket.cookies.get("jarvis_hud", "")
        if (
            host != expected_host
            or origin != expected_origin
            or not cookie_val
            or not secrets.compare_digest(cookie_val, bridge.session_cookie)
        ):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        bridge._clients.add(websocket)
        try:
            snap = await asyncio.to_thread(bridge.snapshot)
            await websocket.send_text(json.dumps(snap))
            while True:
                raw = await websocket.receive_text()
                try:
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        continue
                    action = data.get("action")
                    if action == "command" and data.get("text") and bridge.on_text_command:
                        threading.Thread(target=bridge.on_text_command, args=(data["text"],), daemon=True).start()
                    elif action == "mic" and bridge.on_trigger_mic:
                        bridge.on_trigger_mic()
                    elif action == "stop_speaking" and bridge.on_stop_speaking:
                        bridge.on_stop_speaking()
                    elif action == "stop_task":
                        if bridge.on_stop_task:
                            bridge.on_stop_task()
                    elif action == "ping":
                        await websocket.send_text(json.dumps({"type": "pong", "ts": data.get("ts")}))
                    elif action == "kill_ui":
                        ui_control.set_kill_switch(True, "HUD kill button")
                        if bridge.on_stop_task:
                            bridge.on_stop_task()
                        bridge._emit({"type": "ui_status", "disabled": True})
                        bridge.set_state("KILLED", "UI disarmed by KILL UI")
                    elif action == "rearm_ui":
                        ui_control.set_kill_switch(False, "Re-armed from HUD")
                        if bridge.on_rearm_ui:
                            bridge.on_rearm_ui()
                        bridge._emit({"type": "ui_status", "disabled": False})
                        bridge.set_state("IDLE", "PC control re-armed")
                    elif data.get("type") in ("approve", "deny") and data.get("action_id"):
                        res = ui_control.resolve_approval(str(data["action_id"]), approved=(data.get("type") == "approve"))
                        bridge._emit({"type": "approval_resolved", **res})
                    elif action == "toggle_wake" and bridge.on_toggle_wake:
                        enabled = bool(data.get("enabled", True))
                        bridge.wake_enabled = enabled
                        bridge.on_toggle_wake(enabled)
                        bridge._emit({"type": "config", "model": bridge.model, "voice": bridge.voice, "voice_mode": bridge.voice_mode, "wake_enabled": bridge.wake_enabled})
                    elif action == "set_voice_mode" and data.get("mode") and bridge.on_change_voice_mode:
                        threading.Thread(target=bridge.on_change_voice_mode, args=(str(data["mode"]),), daemon=True).start()
                    elif action == "end_live" and bridge.on_end_live:
                        threading.Thread(target=bridge.on_end_live, daemon=True).start()
                    elif action == "toggle_live_mute" and bridge.on_toggle_live_mute:
                        bridge.on_toggle_live_mute(bool(data.get("muted", False)))
                    elif action == "set_live_voice" and data.get("voice") and bridge.on_change_live_voice:
                        threading.Thread(target=bridge.on_change_live_voice, args=(str(data["voice"]),), daemon=True).start()
                    elif action == "set_live_audio_output" and data.get("mode") and bridge.on_change_live_audio_output:
                        bridge.on_change_live_audio_output(str(data["mode"]))
                    elif action == "set_model" and data.get("model") and bridge.on_change_model:
                        bridge.on_change_model(str(data["model"]))
                    elif action == "set_voice" and data.get("voice") and bridge.on_change_voice:
                        threading.Thread(target=bridge.on_change_voice, args=(str(data["voice"]),), daemon=True).start()
                    elif action == "reset" and bridge.on_reset_session:
                        bridge.on_reset_session()
                    elif action == "check_connection" and bridge.on_check_connection:
                        if not bridge._check_inflight:
                            bridge._check_inflight = True

                            def _run_check() -> None:
                                try:
                                    res = bridge.on_check_connection()  # type: ignore[misc]
                                    bridge._emit({"type": "connection_status", **res})
                                finally:
                                    bridge._check_inflight = False

                            threading.Thread(target=_run_check, daemon=True).start()
                except WebSocketDisconnect:
                    raise
                except Exception:
                    continue  # skip one bad message, keep the connection
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            bridge._clients.discard(websocket)

    return app


def start_hud_thread(bridge: HudBridge) -> tuple[threading.Thread, uvicorn.Server]:
    app = create_app(bridge)
    server_config = uvicorn.Config(
        app,
        host=config.HUD_HOST,
        port=config.HUD_PORT,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(server_config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return thread, server
