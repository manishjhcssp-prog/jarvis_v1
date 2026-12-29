"""Deterministic unit & WebSocket tests for Phase 8 AGY / API (Gemini Live) mode."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import hud_server
import jarvis
import live_voice


def test_mode_persistence_and_default() -> None:
    orig = config.VOICE_MODE_FILE
    with tempfile.TemporaryDirectory() as td:
        config.VOICE_MODE_FILE = Path(td) / "voice_mode.json"
        assert config.load_voice_mode() == "agy"
        config.save_voice_mode("api")
        assert config.load_voice_mode() == "api"
        config.save_voice_mode("bogus")
        assert config.load_voice_mode() == "agy"
    config.VOICE_MODE_FILE = orig
    print("MODE_PERSISTENCE: PASS")


def test_single_tool_only_and_idempotency() -> None:
    decl = live_voice._LIVE_TOOL_DECLARATION
    assert decl["name"] == "run_jarvis_task"
    calls = {"n": 0}
    interrupted = {"n": 0}

    sess = live_voice.GeminiLiveSession(
        run_task=lambda instr: (calls.__setitem__("n", calls["n"] + 1), f"ok:{instr}")[1],
        on_state=lambda s, d: None,
        on_level=lambda v: None,
        on_transcript=lambda r, t: None,
        on_fallback_to_agy=lambda reason: None,
        on_interrupt=lambda: interrupted.__setitem__("n", interrupted["n"] + 1),
    )
    r1 = sess._execute_tool_once("call_1", "what time is it")
    r2 = sess._execute_tool_once("call_1", "what time is it")
    assert r1 == "[STATUS: DONE] ok:what time is it"
    assert "duplicate" in r2.lower()
    assert calls["n"] == 1
    sess.stop()
    assert interrupted["n"] == 1
    print("SINGLE_TOOL_IDEMPOTENCY_AND_INTERRUPT: PASS")


def test_error_classification_and_redaction() -> None:
    fake_key = "AIza" + "Z" * 25
    assert live_voice.classify_live_error(Exception("429 RESOURCE_EXHAUSTED quota"))[0] == "quota"
    assert live_voice.classify_live_error(Exception("401 unauthenticated"))[0] == "auth"
    assert live_voice.classify_live_error(Exception("model gemini-4-live not found"))[0] == "model"
    assert live_voice.classify_live_error(Exception("connection refused dial tcp"))[0] == "network"
    _, msg = live_voice.classify_live_error(Exception(f"failed with {fake_key}"))
    assert fake_key not in msg
    print("ERROR_CLASSIFICATION_AND_REDACTION: PASS")


def test_missing_key_fallback_and_stop_on_switch() -> None:
    orig_env = os.environ.pop("GEMINI_API_KEY", None)
    orig_kf = config.GEMINI_API_KEY_FILE
    orig_vm = config.VOICE_MODE_FILE
    with tempfile.TemporaryDirectory() as td:
        config.GEMINI_API_KEY_FILE = Path(td) / "missing_key.txt"
        config.VOICE_MODE_FILE = Path(td) / "voice_mode.json"
        app = jarvis.JarvisApp(enable_voice=False, enable_hud=False)
        stopped = {"n": 0}
        orig_stop = app._stop_all
        app._stop_all = lambda: (stopped.__setitem__("n", stopped["n"] + 1), orig_stop())[1]

        # Attempt switch to API without key -> must stop & return to AGY with clear message
        app._set_voice_mode("api")
        assert stopped["n"] == 1
        assert app._voice_mode == "agy"
        assert app.hud.voice_mode == "agy"
        assert any("api key not found" in m["text"].lower() for m in app.hud.messages)

        # Local fast-path works in AGY mode
        r_agy = app.handle_command("what time is it", speak_reply=False)
        assert r_agy

        # Local fast-path works when switched to API mode (with dummy key file)
        config.GEMINI_API_KEY_FILE.write_text("dummy-test-key", encoding="utf-8")
        app._set_voice_mode("api")
        assert app._voice_mode == "api"
        assert app.hud.voice_mode == "api"
        r_api = app.brain.try_local_command("what time is it", origin="typed")
        assert r_api is not None and r_api.source == "local"

        # Switching back to AGY stops everything cleanly
        app._set_voice_mode("agy")
        assert app._voice_mode == "agy"
        app.shutdown()
    config.GEMINI_API_KEY_FILE = orig_kf
    config.VOICE_MODE_FILE = orig_vm
    if orig_env is not None:
        os.environ["GEMINI_API_KEY"] = orig_env
    print("MISSING_KEY_FALLBACK_AND_MODE_SWITCH: PASS")


def test_ws_voice_mode_toggle() -> None:
    import socket
    import websockets

    # Pick a free ephemeral port so the test never collides with a running JARVIS instance
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        test_port = s.getsockname()[1]

    orig_port = config.HUD_PORT
    config.HUD_PORT = test_port
    try:
        async def _run() -> None:
            bridge = hud_server.HudBridge()
            got: list[str] = []
            bridge.on_change_voice_mode = lambda m: (got.append(m), bridge.set_voice_mode(m))
            th, srv = hud_server.start_hud_thread(bridge)
            await asyncio.sleep(0.4)
            url = f"ws://{config.HUD_HOST}:{config.HUD_PORT}/ws"
            headers = {
                "Origin": f"http://{config.HUD_HOST}:{config.HUD_PORT}",
                "Cookie": f"jarvis_hud={bridge.session_cookie}",
            }
            try:
                async with websockets.connect(url, additional_headers=headers) as ws:
                    init_msg = json.loads(await ws.recv())
                    assert init_msg["type"] == "init" and "voice_mode" in init_msg
                    await ws.send(json.dumps({"action": "set_voice_mode", "mode": "api"}))
                    cfg_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    assert cfg_msg["type"] == "config" and cfg_msg["voice_mode"] == "api"
                    assert got == ["api"]
            finally:
                srv.should_exit = True
                th.join(timeout=3.0)

        asyncio.run(_run())
    finally:
        config.HUD_PORT = orig_port
    print("WS_VOICE_MODE_TOGGLE: PASS")


def test_live_ux_controls_echo_and_config() -> None:
    assert config.GEMINI_LIVE_IDLE_TIMEOUT == 300.0
    orig = config.VOICE_MODE_FILE
    with tempfile.TemporaryDirectory() as td:
        config.VOICE_MODE_FILE = Path(td) / "voice_mode.json"
        assert config.load_live_voice() == config.DEFAULT_LIVE_VOICE
        config.save_live_voice("Puck")
        assert config.load_live_voice() == "Puck"
        config.save_live_voice("InvalidVoice")
        assert config.load_live_voice() == config.DEFAULT_LIVE_VOICE
    config.VOICE_MODE_FILE = orig

    statuses: list[tuple[bool, bool, str]] = []
    sess = live_voice.GeminiLiveSession(
        run_task=lambda instr: "ok",
        on_state=lambda s, d: None,
        on_level=lambda v: None,
        on_transcript=lambda r, t: None,
        on_fallback_to_agy=lambda reason: None,
        on_status_change=lambda a, m, d: statuses.append((a, m, d)),
    )
    sess.set_muted(True)
    assert sess.is_muted is True and statuses[-1][1] is True
    sess.set_muted(False)
    assert sess.is_muted is False and statuses[-1][1] is False
    # Echo guard in speakers mode (default): active while speaking and during tail cooldown
    assert sess.audio_output == "speakers"
    sess._model_speaking = True
    assert sess._in_echo_guard() is True
    sess._model_speaking = False
    sess._last_playback_end = time.monotonic()
    assert sess._in_echo_guard() is True
    sess._last_playback_end = time.monotonic() - 1.0
    assert sess._in_echo_guard() is False

    # In headphones mode: mic stays OPEN while JARVIS speaks (native voice interruption)
    sess.set_audio_output("headphones")
    assert sess.audio_output == "headphones"
    sess._model_speaking = True
    assert sess._in_echo_guard() is False
    sess._model_speaking = False

    # Audio output persistence
    with tempfile.TemporaryDirectory() as td:
        config.VOICE_MODE_FILE = Path(td) / "voice_mode.json"
        assert config.load_live_audio_output() == "speakers"
        config.save_live_audio_output("headphones")
        assert config.load_live_audio_output() == "headphones"
    config.VOICE_MODE_FILE = orig

    # Verify SDK config builder works cleanly with installed google-genai
    from google.genai import types
    cfg = sess._build_live_config(types, resume_handle="test-handle")
    assert cfg is not None
    print("LIVE_UX_CONTROLS_ECHO_AND_CONFIG: PASS")


def test_real_speech_input_and_live_startup_error() -> None:
    import audio

    # 1. Use the REAL SpeechInput class (not a mock!) — fails on old _device_idx bug
    real_si = audio.SpeechInput()
    assert hasattr(real_si, "device_idx") and hasattr(real_si, "_mic_lock")

    app = jarvis.JarvisApp(enable_voice=False, enable_hud=False)
    app.speech_in = real_si
    captured = {}

    orig_run_blocking = live_voice.GeminiLiveSession.run_blocking

    def _fake_run_blocking(self, initial_text: str = "") -> str:
        captured["input_device"] = self._input_device
        captured["mic_lock"] = self._mic_lock
        return "stopped"

    live_voice.GeminiLiveSession.run_blocking = _fake_run_blocking  # type: ignore[method-assign]
    try:
        res = app._run_live_session()
        assert res == "stopped", res
        assert captured["input_device"] == real_si.device_idx
        assert captured["mic_lock"] is real_si._mic_lock
    finally:
        live_voice.GeminiLiveSession.run_blocking = orig_run_blocking  # type: ignore[method-assign]

    # 2. Single-flight guard: second concurrent start is ignored
    app._live_starting = True
    assert app._run_live_session() == "already_active"
    app._live_starting = False

    # 3. Voice loop / app survives a Live startup error and returns to AGY
    orig_cls = live_voice.GeminiLiveSession

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated Live init crash")

    live_voice.GeminiLiveSession = _boom  # type: ignore[assignment]
    try:
        app._voice_mode = "api"
        res_err = app._run_live_session()
        assert res_err == "fallback", res_err
        assert app._voice_mode == "agy"
        assert app.hud.voice_mode == "agy"
        assert app._live_starting is False and app._live_session is None
        assert any("simulated live init crash" in m["text"].lower() for m in app.hud.messages)
    finally:
        live_voice.GeminiLiveSession = orig_cls  # type: ignore[assignment]
        app.shutdown()

    print("REAL_SPEECH_INPUT_AND_LIVE_ERROR_SURVIVAL: PASS")


if __name__ == "__main__":
    test_mode_persistence_and_default()
    test_single_tool_only_and_idempotency()
    test_error_classification_and_redaction()
    test_missing_key_fallback_and_stop_on_switch()
    test_ws_voice_mode_toggle()
    test_live_ux_controls_echo_and_config()
    test_real_speech_input_and_live_startup_error()
    print("ALL_PHASE8_UNIT_TESTS: PASS")
