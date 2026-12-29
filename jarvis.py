"""Main entrypoint and orchestrator for the local J.A.R.V.I.S. assistant."""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import shutil
import sys
import threading
import time
import webbrowser

from rich.console import Console
from rich.panel import Panel

import audio
from brain import JarvisBrain
import config
from hud_server import HudBridge, start_hud_thread
import live_voice
import system_actions
import ui_control

_MUTEX_HANDLE = None
_LOG = logging.getLogger("jarvis")


class _LogStream:
    """File-like wrapper redirecting stdout/stderr into rotating log when console is absent."""

    def __init__(self, logger: logging.Logger, level: int) -> None:
        self._logger = logger
        self._level = level
        self._buf = ""

    def write(self, data: str) -> int:
        if not data:
            return 0
        self._buf += str(data)
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            s = line.strip()
            if s:
                self._logger.log(self._level, s)
        return len(data)

    def flush(self) -> None:
        s = self._buf.strip()
        if s:
            self._logger.log(self._level, s)
            self._buf = ""

    def isatty(self) -> bool:
        return False


def _configure_logging() -> None:
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    if not _LOG.handlers:
        handler = RotatingFileHandler(
            config.LOG_FILE,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        _LOG.addHandler(handler)
        _LOG.setLevel(logging.INFO)
    if sys.stdout is None:
        sys.stdout = _LogStream(_LOG, logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _LogStream(_LOG, logging.ERROR)  # type: ignore[assignment]


def _acquire_single_instance_mutex() -> bool:
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\JARVIS_SingleInstance")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


_configure_logging()
console = Console(force_terminal=False) if config.IS_FROZEN else Console()


class JarvisApp:
    """Coordinates voice input, Antigravity brain, TTS output, terminal CLI, and Web HUD."""

    def __init__(self, enable_voice: bool = True, enable_hud: bool = True) -> None:
        self.enable_voice = enable_voice
        self.enable_hud = enable_hud
        self.stop_event = threading.Event()
        self.trigger_mic_event = threading.Event()
        self.pause_wake_event = threading.Event()
        self._cmd_lock = threading.Lock()
        self._last_cmd_text: str = ""
        self._last_cmd_at: float = 0.0
        self._ui_initialized: bool = False
        self._hud_server = None
        self._hud_thread: Optional[threading.Thread] = None
        self._voice_thread: Optional[threading.Thread] = None
        self._shutdown_done: bool = False

        self.brain = JarvisBrain()
        self.voice_out = audio.VoiceOutput(voice=self.brain.voice)
        self.speech_in = audio.SpeechInput() if enable_voice else None
        self.hud = HudBridge()
        self.hud.model = self.brain.model
        self.hud.voice = self.brain.voice
        self.hud.wake_enabled = enable_voice
        self._voice_mode: str = config.load_voice_mode()
        self.hud.voice_mode = self._voice_mode
        self._live_session: Optional[live_voice.GeminiLiveSession] = None
        self._live_starting: bool = False
        self._live_lock = threading.Lock()

        self._wire_hud()
        system_actions.register_timer_callback(self._on_timer_alert)

    def _ensure_ui_control_started(self) -> None:
        if self._ui_initialized or not config.UI_CONTROL_ENABLED:
            return
        self._ui_initialized = True
        ui_control.clear_stale_stop_latch()
        threading.Thread(target=ui_control.get_app_index, daemon=True).start()
        ui_control.start_kill_switch_hotkey(on_trigger=self._stop_all)

    def _on_timer_alert(self, label: str, duration_seconds: int) -> None:
        if self.stop_event.is_set():
            return
        spoken_dur = system_actions.format_duration(duration_seconds)
        msg = f"Reminder, sir: {label}." if label else f"Your {spoken_dur} timer is up, sir."
        console.print(f"\n[bold yellow]Jarvis (Timer):[/bold yellow] {msg}")
        self.hud.add_message("jarvis", msg, meta="timer")

        if self.enable_voice:
            audio.play_chime("done", blocking=False)
            with self._cmd_lock:
                self.pause_wake_event.set()
                try:
                    self.hud.set_state("SPEAKING", "Timer alert...")
                    self.voice_out.speak(msg, on_level=self.hud.set_level)
                    detail = (
                        "Wake word active — say 'Hey Jarvis'"
                        if self.hud.wake_enabled
                        else "Wake word paused — click orb or type"
                    )
                    self.hud.set_state("IDLE", detail)
                finally:
                    if self.hud.wake_enabled:
                        self.pause_wake_event.clear()

    def _wire_hud(self) -> None:
        self.hud.on_text_command = lambda text: self.handle_command(text, speak_reply=True, origin="typed")
        self.hud.on_trigger_mic = self._trigger_mic
        self.hud.on_stop_speaking = self.voice_out.stop
        self.hud.on_stop_task = self._stop_all
        self.hud.on_toggle_wake = self._set_wake_enabled
        self.hud.on_change_model = self._set_model
        self.hud.on_change_voice = self._set_voice
        self.hud.on_change_voice_mode = self._set_voice_mode
        self.hud.on_end_live = self._end_live_session
        self.hud.on_toggle_live_mute = self._set_live_muted
        self.hud.on_change_live_voice = self._set_live_voice
        self.hud.on_change_live_audio_output = self._set_live_audio_output
        self.hud.on_reset_session = self._reset_session
        self.hud.on_check_connection = self.brain.check_cli_connection

    def _stop_live_session(self) -> None:
        with self._live_lock:
            sess = self._live_session
            self._live_session = None
        if sess is not None:
            sess.stop()

    def _stop_all(self) -> None:
        self._stop_live_session()
        self.voice_out.stop()
        self.brain.cancel_current()
        self.hud.set_state("IDLE", "Task stopped")

    def _set_voice_mode(self, mode: str) -> None:
        target = "api" if str(mode).strip().lower() == "api" else "agy"
        self._stop_all()
        if target == "api" and not config.load_gemini_api_key():
            self._voice_mode = "agy"
            config.save_voice_mode("agy")
            self.hud.set_voice_mode("agy")
            self.hud.set_live_status(False, False, "")
            msg = (
                "Cannot switch to API mode: Gemini API key not found. "
                f"Set GEMINI_API_KEY or create {config.GEMINI_API_KEY_FILE}."
            )
            self.hud.add_message("jarvis", msg, meta="mode")
            self.hud.set_state("IDLE", "Mode: AGY (API key missing)")
            return
        self._voice_mode = target
        config.save_voice_mode(target)
        self.hud.set_voice_mode(target)
        if target == "api":
            self.hud.add_message("jarvis", "Starting Gemini Live session, sir.", meta="mode")
            if self.enable_voice:
                threading.Thread(target=self._run_live_session, daemon=True).start()
            else:
                self.hud.set_state("IDLE", "Mode: API (voice disabled)")
        else:
            self.hud.set_live_status(False, False, "")
            self.hud.add_message("jarvis", "Switched back to AGY (Whisper + CLI + TTS), sir.", meta="mode")
            self.hud.set_state("IDLE", "Mode: AGY — say 'Hey Jarvis'")

    def _end_live_session(self) -> None:
        self._stop_live_session()
        self.hud.set_live_status(False, False, "Session ended")
        self.hud.set_state("IDLE", "Live ended — click Mic or API to restart")

    def _set_live_muted(self, muted: bool) -> None:
        with self._live_lock:
            sess = self._live_session
        if sess is not None:
            sess.set_muted(muted)
        else:
            self.hud.set_live_status(False, muted, "Muted" if muted else "Ready")

    def _set_live_voice(self, voice_name: str) -> None:
        config.save_live_voice(voice_name)
        self.hud.set_live_voice(voice_name)
        with self._live_lock:
            was_active = self._live_session is not None and self._live_session.is_active
        if was_active and self._voice_mode == "api" and self.enable_voice:
            self._stop_live_session()
            threading.Thread(target=self._run_live_session, daemon=True).start()

    def _fallback_to_agy(self, reason: str) -> None:
        self._stop_live_session()
        self._voice_mode = "agy"
        config.save_voice_mode("agy")
        self.hud.set_voice_mode("agy")
        self.hud.set_live_status(False, False, "")
        self.hud.add_message("jarvis", reason, meta="mode-fallback")
        self.hud.set_state("IDLE", "Switched back to AGY mode")

    def _set_live_audio_output(self, mode: str) -> None:
        clean = "headphones" if str(mode).strip().lower() == "headphones" else "speakers"
        config.save_live_audio_output(clean)
        self.hud.set_live_audio_output(clean)
        with self._live_lock:
            sess = self._live_session
        if sess is not None:
            sess.set_audio_output(clean)

    def _run_live_session(self, initial_text: str = "") -> str:
        # Enforce strictly one Live session starting or running at a time
        with self._live_lock:
            if self._live_starting or (self._live_session is not None and self._live_session.is_active):
                _LOG.info("Live session already active/starting; ignoring duplicate start.")
                return "already_active"
            self._live_starting = True

        def _run_live_task(instr: str) -> str:
            # Always start a fresh UI turn budget so actions aren't blocked by a stale 120s timer
            ui_control.begin_user_turn()
            reply = self.brain.ask(instr, origin="voice")
            return reply.text

        def _on_live_task_event(task_id: str, label: str, status: str, detail: str, duration_ms: Optional[float]) -> None:
            hud_status = "running" if status == "running" else "success" if status == "done" else "failed"
            _LOG.info("Live task [%s] %s: %s", status.upper(), label, detail[:160])
            self.hud._emit(
                {
                    "type": "tool_event",
                    "id": task_id,
                    "name": "run_jarvis_task",
                    "args_summary": f"{label} ({status})",
                    "detail": detail,
                    "status": hud_status,
                    "started_at": time.strftime("%H:%M:%S"),
                    "duration_ms": duration_ms,
                }
            )

        sess: Optional[live_voice.GeminiLiveSession] = None
        try:
            self.voice_out.stop()
            sess = live_voice.GeminiLiveSession(
                run_task=_run_live_task,
                on_state=self.hud.set_state,
                on_level=self.hud.set_level,
                on_transcript=lambda role, text: self.hud.add_message(role, text, meta="live") if text else None,
                on_caption=self.hud.emit_live_caption,
                on_status_change=lambda active, muted, detail: (
                    _LOG.info("Live status: active=%s muted=%s %s", active, muted, detail),
                    self.hud.set_live_status(active, muted, detail),
                ),
                on_task_event=_on_live_task_event,
                on_fallback_to_agy=self._fallback_to_agy,
                on_interrupt=self.brain.cancel_current,
                mic_lock=self.speech_in._mic_lock if self.speech_in is not None else None,
                input_device=self.speech_in.device_idx if self.speech_in is not None else None,
                input_sample_rate=self.speech_in.native_sr if self.speech_in is not None else 16000,
                input_channels=self.speech_in.native_ch if self.speech_in is not None else 1,
                voice_name=config.load_live_voice(),
                audio_output=config.load_live_audio_output(),
            )
            with self._live_lock:
                self._live_session = sess
                self._live_starting = False
            self.pause_wake_event.set()
            return sess.run_blocking(initial_text=initial_text)
        except Exception as exc:
            _LOG.error("Live session crashed: %s", exc)
            self._fallback_to_agy(f"Gemini Live failed to start ({exc}) — returning to AGY mode.")
            return "fallback"
        finally:
            with self._live_lock:
                self._live_starting = False
                if sess is not None and self._live_session is sess:
                    self._live_session = None
            if self.hud.wake_enabled and self._voice_mode == "agy":
                self.pause_wake_event.clear()
            if self._voice_mode == "api":
                self.hud.set_state("IDLE", "Live ended — click Mic or switch mode")

    def _trigger_mic(self) -> None:
        self.voice_out.stop()
        self.trigger_mic_event.set()

    def _set_wake_enabled(self, enabled: bool) -> None:
        if enabled:
            self.pause_wake_event.clear()
            self.hud.set_state("IDLE", "Wake word active — say 'Hey Jarvis'")
        else:
            self.pause_wake_event.set()
            self.hud.set_state("IDLE", "Wake word paused — click orb or type to command")

    def _set_model(self, model_id: str) -> None:
        self.brain.set_model(model_id)
        self.hud.set_model(model_id)
        self.hud.add_message("jarvis", f"Switched model to {model_id}, sir.", meta="config")

    def _set_voice(self, voice_id: str) -> None:
        self.brain.set_voice(voice_id)
        self.voice_out.set_voice(voice_id)
        self.hud.set_voice(voice_id)
        msg = f"Voice calibrated to {voice_id}, sir."
        self.hud.add_message("jarvis", msg, meta="voice")

        if self.enable_voice:
            self.hud.set_state("SPEAKING", "Previewing voice...")
            self.voice_out.speak(msg, on_level=self.hud.set_level)
            self.hud.set_state("IDLE", "Wake word active — say 'Hey Jarvis'")

    def _reset_session(self) -> None:
        self.brain.reset_session()
        self.hud.add_message("jarvis", "Started a fresh conversation session, sir.", meta="session")

    @staticmethod
    def _is_whisper_loop_or_noise(text: str) -> bool:
        t = (text or "").strip()
        if not t or len(t) > 250:
            return True
        words = [w.lower().strip(".,!?") for w in t.split() if w.strip(".,!?")]
        if len(words) > 40:
            return True
        if len(words) >= 6:
            for n in (1, 2, 3):
                ngrams = [tuple(words[i : i + n]) for i in range(0, len(words) - n + 1, n)]
                if len(ngrams) >= 3 and len(set(ngrams)) == 1:
                    return True
            from collections import Counter
            counts = Counter(words)
            if counts.most_common(1)[0][1] >= max(4, len(words) // 2 + 1) and len(set(words)) <= 3:
                return True
        return False

    def handle_command(self, text: str, speak_reply: bool = True, origin: str = "typed") -> str:
        clean = text.strip()
        if not clean:
            return ""

        # Deduplicate accidental double-submissions within 1.5s
        now_m = time.monotonic()
        if clean == self._last_cmd_text and (now_m - self._last_cmd_at) < 1.5:
            return ""
        self._last_cmd_text = clean
        self._last_cmd_at = now_m

        # Instant interrupt commands
        low_cmd = clean.lower().rstrip("!.?")
        if low_cmd in {"stop", "jarvis stop"}:
            self._stop_live_session()
            self.voice_out.stop()
            self.brain.cancel_current()
            ui_control.set_kill_switch(True, reason="HUD kill button")
            self.hud._emit({"type": "ui_status", "disabled": True})
            self.hud.set_state("IDLE", "UI disarmed by stop command")
            return "Stopped and UI control disarmed."
        if low_cmd in {"quiet", "shut up", "stop speaking", "silence"}:
            self._stop_live_session()
            self.voice_out.stop()
            self.hud.set_state("IDLE", "Speech silenced")
            return "Silenced."

        # In API (Gemini Live) mode, keep local fast-paths instant and route voice/typed chat through Live
        if self._voice_mode == "api" and self.enable_voice:
            local_fast = self.brain.try_local_command(clean, origin=origin)
            if local_fast is not None:
                self.hud.add_message("user", clean)
                self.hud.add_message("jarvis", local_fast.text, meta="local")
                if speak_reply:
                    self.hud.set_state("SPEAKING", "Responding aloud...")
                    self.voice_out.speak(local_fast.text, on_level=self.hud.set_level)
                    self.hud.set_state("IDLE", "Mode: API — say 'Hey Jarvis'")
                return local_fast.text
            self._run_live_session(initial_text=clean)
            return ""

        with self._cmd_lock:
            if origin == "typed":
                ui_control.auto_clear_non_explicit_latch()
            self.pause_wake_event.set()
            ui_control.begin_user_turn()
            # Created before the try so the finally block can always reference them
            barge_stop = threading.Event()
            barge_thread: Optional[threading.Thread] = None
            try:
                self.voice_out.stop()
                self.hud.add_message("user", clean)
                console.print(f"\n[bold cyan]You:[/bold cyan] {clean}")
                self.hud.set_state("THINKING", "Processing via Antigravity CLI...")

                def on_status(status_text: str) -> None:
                    hud_state = "EXECUTING" if status_text.startswith("Running ") else "THINKING"
                    self.hud.set_state(hud_state, status_text)
                    console.print(f"[dim]  · {status_text}[/dim]")
                    if speak_reply and self.enable_voice and status_text.startswith("Sending '"):
                        threading.Thread(target=self.voice_out.speak, args=(status_text,), daemon=True).start()

                t_ask = time.perf_counter()
                first_token_s: Optional[float] = None
                first_audio_s: Optional[float] = None
                speech_stream = None

                def _barge_worker() -> None:
                    assert self.speech_in is not None
                    action = self.speech_in.wait_for_barge_in(
                        is_active=lambda: not barge_stop.is_set() and not self.stop_event.is_set() and self.voice_out.is_speaking
                    )
                    if action in ("wake", "stop"):
                        console.print(f"[dim]  · Voice barge-in ({action})[/dim]")
                        self.voice_out.stop()
                        if action == "wake":
                            self.trigger_mic_event.set()

                if speak_reply and self.enable_voice:
                    def on_audio_start() -> None:
                        nonlocal first_audio_s, barge_thread
                        first_audio_s = time.perf_counter() - t_ask
                        self.hud.set_state("SPEAKING", "Responding aloud...")
                        if self.speech_in is not None and self.hud.wake_enabled and barge_thread is None:
                            barge_thread = threading.Thread(target=_barge_worker, daemon=True)
                            barge_thread.start()

                    speech_stream = self.voice_out.start_stream(
                        on_level=self.hud.set_level,
                        on_start=on_audio_start,
                        on_spectrum=self.hud.set_spectrum,
                    )

                def on_token(delta: str) -> None:
                    nonlocal first_token_s
                    if first_token_s is None:
                        first_token_s = time.perf_counter() - t_ask
                    self.hud.stream_token(delta)
                    if speech_stream is not None:
                        speech_stream.feed(delta)

                try:
                    reply = self.brain.ask(
                        clean,
                        on_status=on_status,
                        on_token=on_token,
                        origin=origin,
                    )
                except Exception:
                    if speech_stream is not None:
                        self.voice_out.stop()
                        speech_stream.finish()
                    raise

                meta_parts = [reply.source]
                if reply.duration_seconds:
                    meta_parts.append(f"{reply.duration_seconds:.1f}s")
                if reply.tokens:
                    ctx_k = reply.tokens / 1000.0
                    delta_k = self.brain.last_token_delta / 1000.0
                    tok_label = f"ctx {ctx_k:.1f}k (+{delta_k:.1f}k)" if delta_k > 0 else f"ctx {ctx_k:.1f}k"
                    meta_parts.append(tok_label)
                meta = " · ".join(meta_parts)

                self.hud.add_message("jarvis", reply.text, meta=meta)
                console.print(f"[bold green]Jarvis:[/bold green] {reply.text} [dim]({meta})[/dim]")

                if reply.source == "error":
                    self.hud.set_state("ERROR", "Uplink error — see HUD")

                if speech_stream is not None:
                    speech_stream.finish(fallback_text=reply.text)
                    barge_stop.set()
                    if barge_thread is not None:
                        barge_thread.join(timeout=1.5)
                    if first_audio_s is not None:
                        ttft = f"first-token={first_token_s:.2f}s, " if first_token_s is not None else ""
                        console.print(f"[dim]  · Audio latency: {ttft}first-audio={first_audio_s:.2f}s[/dim]")
                elif reply.source == "error":
                    time.sleep(2.0)

                detail = (
                    "Wake word active — say 'Hey Jarvis'"
                    if self.hud.wake_enabled
                    else "Wake word paused — click orb or type"
                )
                self.hud.set_state("IDLE", detail)
                return reply.text
            finally:
                barge_stop.set()
                if barge_thread is not None and barge_thread.is_alive():
                    barge_thread.join(timeout=1.0)
                if self.hud.wake_enabled:
                    self.pause_wake_event.clear()

    def _voice_loop(self) -> None:
        assert self.speech_in is not None
        self.hud.set_state("THINKING", "Loading Whisper, Kokoro voice & Hey Jarvis...")
        console.print(
            f"[yellow]Loading Whisper ({config.WHISPER_MODEL}), voice ({self.voice_out.voice}) & 'Hey Jarvis' "
            f"on [cyan]{self.speech_in.device_label}[/cyan]...[/yellow]"
        )
        self.speech_in.ensure_loaded()
        self.voice_out.ensure_loaded()
        self.hud.set_state("IDLE", "Wake word active — say 'Hey Jarvis'")
        console.print("[bold green]Voice pipeline ready.[/bold green] Say [bold cyan]'Hey Jarvis'[/bold cyan] or press [bold]Enter[/bold] to speak.")

        if self.enable_voice:
            self.voice_out.speak("Jarvis systems are online, sir.")

        while not self.stop_event.is_set():
            reason, inline_cmd = self.speech_in.wait_for_wakeword(
                stop_event=self.stop_event,
                trigger_event=self.trigger_mic_event,
                pause_event=self.pause_wake_event,
                on_level=self.hud.set_level,
                on_debug=lambda msg: console.print(f"[dim]  · {msg}[/dim]"),
            )
            if reason == "stop" or self.stop_event.is_set():
                break

            if reason == "command" and inline_cmd:
                if self.voice_out.is_speaking or self._is_whisper_loop_or_noise(inline_cmd):
                    continue
                audio.play_chime("done", blocking=False)
                if self._voice_mode == "api":
                    local_fast = self.brain.try_local_command(inline_cmd, origin="voice")
                    if local_fast is not None:
                        self.hud.add_message("user", inline_cmd)
                        self.hud.add_message("jarvis", local_fast.text, meta="local")
                        self.voice_out.speak(local_fast.text, on_level=self.hud.set_level)
                    else:
                        self._run_live_session(initial_text=inline_cmd)
                else:
                    self.handle_command(inline_cmd, speak_reply=True, origin="voice")
                time.sleep(0.35)
                continue

            if self._voice_mode == "api":
                self.voice_out.stop()
                audio.play_chime("wake", blocking=False)
                self._run_live_session()
                time.sleep(0.35)
                continue

            self.voice_out.stop()
            self.hud.set_state("LISTENING", "Listening for command...")
            audio.play_chime("wake", blocking=False)

            pcm = self.speech_in.record_utterance(
                stop_event=self.stop_event,
                on_level=self.hud.set_level,
            )
            if pcm is None:
                self.hud.set_state("IDLE", "No speech detected — say 'Hey Jarvis'")
                continue

            if self.voice_out.is_speaking:
                continue
            self.hud.set_state("THINKING", "Transcribing speech...")
            transcript = self.speech_in.transcribe(pcm)
            if not transcript or self.voice_out.is_speaking or self._is_whisper_loop_or_noise(transcript):
                audio.play_chime("error", blocking=False)
                self.hud.set_state("IDLE", "Could not catch that — say 'Hey Jarvis'")
                continue

            # Strip accidental "Hey Jarvis" prefix if user repeated it after chime
            m = audio.WAKE_PHRASE_RE.match(transcript)
            if m and len(m.group(1).strip()) >= 2:
                transcript = m.group(1).strip()

            audio.play_chime("done", blocking=False)
            self.handle_command(transcript, speak_reply=True, origin="voice")
            time.sleep(0.35)

    def _console_loop(self) -> None:
        if sys.stdin is None:
            _LOG.info("Windowed mode active (no stdin); waiting for stop signal.")
            self.stop_event.wait()
            return
        console.print(
            "[dim]Terminal commands: type any prompt, press [bold]Enter[/bold] for mic, "
            "'reset' for new chat, 'stop' to silence, 'quit' to exit.[/dim]"
        )
        while not self.stop_event.is_set():
            try:
                line = input("\n> ").strip()
            except (EOFError, KeyboardInterrupt):
                self.stop_event.set()
                break

            low = line.lower()
            if low in {"quit", "exit", "bye"}:
                self.stop_event.set()
                self.voice_out.stop()
                break
            if low == "":
                if self.enable_voice:
                    self._trigger_mic()
                continue
            if low == "reset":
                self._reset_session()
                console.print("[dim]Session reset.[/dim]")
                continue
            if low == "wake off":
                self.hud.wake_enabled = False
                self._set_wake_enabled(False)
                continue
            if low == "wake on":
                self.hud.wake_enabled = True
                self._set_wake_enabled(True)
                continue

            self.handle_command(line, speak_reply=self.enable_voice)

    def run(self, open_hud: bool = False) -> None:
        hud_url = f"http://{config.HUD_HOST}:{config.HUD_PORT}/?k={self.hud.launch_key}"
        console.print(
            Panel.fit(
                f"[bold cyan]J.A.R.V.I.S.[/bold cyan] · Antigravity CLI Brain ([green]{self.brain.model}[/green])\n"
                f"HUD: [underline]{hud_url}[/underline]  |  "
                f"MCP: [cyan]jarvis_pc[/cyan] + [cyan]browsentic[/cyan]",
                border_style="cyan",
            )
        )

        if self.enable_hud:
            self._hud_thread, self._hud_server = start_hud_thread(self.hud)
            time.sleep(0.4)
            if open_hud:
                system_actions.open_hud_window(hud_url)

        # Keep dedicated Chrome Profile 14 (Browsentic) running whenever Jarvis is active
        threading.Thread(target=system_actions.ensure_jarvis_chrome_running, daemon=True).start()
        threading.Thread(target=system_actions.cleanup_old_captures, daemon=True).start()

        self._ensure_ui_control_started()

        if self.enable_voice:
            self._voice_thread = threading.Thread(target=self._voice_loop, daemon=True)
            self._voice_thread.start()

        self._console_loop()
        self.shutdown()

    def shutdown(self) -> None:
        """Gracefully stop background workers, timers, audio, hotkey listener, HUD server, and CLI worker."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.stop_event.set()
        self._stop_live_session()
        self.voice_out.stop()
        system_actions.register_timer_callback(None)
        system_actions.cancel_timer("all")
        if self._hud_server is not None:
            try:
                self._hud_server.should_exit = True
            except Exception:
                pass
        ui_control.stop_kill_switch_hotkey()
        if self._voice_thread is not None and self._voice_thread.is_alive():
            self._voice_thread.join(timeout=2.0)
        if self._hud_thread is not None and self._hud_thread.is_alive():
            self._hud_thread.join(timeout=2.0)
        self._voice_thread = None
        self._hud_thread = None
        self._hud_server = None
        self.brain.close_persistent_agy()
        console.print("[cyan]Jarvis offline.[/cyan]")


def _ensure_mcp_config() -> None:
    """Ensure .agents/mcp_config.json points to this machine's jarvis_pc & Browsentic."""
    cfg_path = config.BASE_DIR / ".agents" / "mcp_config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    node_bin = shutil.which("node") or "node"
    browsentic_cli = Path.home() / ".browsentic" / "cli" / "dist" / "cli.js"

    if config.IS_FROZEN:
        mcp_exe = config.APP_DIR / "jarvis-mcp.exe"
        jarvis_pc_entry: dict[str, object] = {
            "command": str(mcp_exe),
            "args": [],
        }
    else:
        if cfg_path.exists():
            return
        jarvis_pc_entry = {
            "command": sys.executable,
            "args": [str(config.BASE_DIR / "jarvis_mcp.py")],
        }

    servers: dict[str, dict[str, object]] = {"jarvis_pc": jarvis_pc_entry}
    if browsentic_cli.exists():
        servers["browsentic"] = {
            "command": node_bin,
            "args": [str(browsentic_cli), "mcp"],
        }
    cfg_path.write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")


def main() -> None:
    _configure_logging()
    config.migrate_legacy_data()
    if not _acquire_single_instance_mutex():
        _LOG.info("Another JARVIS instance is already running; exiting.")
        sys.exit(0)
    _ensure_mcp_config()
    parser = argparse.ArgumentParser(description="Local J.A.R.V.I.S. powered by Antigravity CLI & Browsentic")
    parser.add_argument("--no-voice", action="store_true", help="Disable microphone wake-word and TTS voice output")
    parser.add_argument("--no-hud", action="store_true", help="Disable the local WebSocket HUD server")
    parser.add_argument("--open-hud", action="store_true", help="Automatically open the HUD in Chrome on startup")
    parser.add_argument("--model", default="", help="Override Antigravity model ID (e.g. gemini-3.8-flash-low)")
    parser.add_argument("--voice", default="", help="Override TTS voice ID (bm_george, bm_daniel, bm_lewis, piper)")
    parser.add_argument("--once", default="", help="Run a single command non-interactively and exit")
    args = parser.parse_args()

    app = JarvisApp(enable_voice=not args.no_voice, enable_hud=not args.no_hud)
    if args.model:
        app.brain.set_model(args.model)
        app.hud.set_model(args.model)
    if args.voice:
        app.brain.set_voice(args.voice)
        app.voice_out.set_voice(args.voice)
        app.hud.set_voice(args.voice)

    if args.once:
        try:
            app.handle_command(args.once, speak_reply=not args.no_voice)
        finally:
            app.shutdown()
        sys.exit(0)

    open_hud = args.open_hud or (config.IS_FROZEN and not args.no_hud)
    app.run(open_hud=open_hud)


if __name__ == "__main__":
    main()
