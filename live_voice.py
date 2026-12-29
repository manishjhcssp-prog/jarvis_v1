"""Optional Gemini Live API voice conversation engine for J.A.R.V.I.S.

Activated ONLY when HUD mode is switched to 'api'.
Exposes exactly one tool (`run_jarvis_task`) that delegates to the existing
brain.ask() path so all local fast-paths, memory, MCP tools, and agy.exe
deny rules remain enforced in Python.

Features:
- Continuous session until End, switch to AGY, or 5-min (300s) silence.
- Live captions for both user and JARVIS.
- Mute toggle, Gemini voice selection, echo suppression during playback.
- Session resumption & bounded reconnect on GoAway / transient drops.
- Non-blocking async tool execution when supported by the SDK/model.
"""

from __future__ import annotations

import asyncio
import math
import queue
import threading
import time
from typing import Callable, Optional

import numpy as np
from scipy.signal import resample_poly
import sounddevice as sd

from audio import _resample_to_16k
from brain import _redact_secrets
import config

_LIVE_TOOL_DECLARATION = {
    "name": "run_jarvis_task",
    "description": (
        "Execute any PC control action, app launch, web/browser task, timer, "
        "reminder, memory save/recall, or system query through J.A.R.V.I.S.'s "
        "guarded brain. Use this for anything that requires checking the PC, "
        "opening apps, controlling media/volume, setting timers, or saving/recalling facts."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "instruction": {
                "type": "STRING",
                "description": "Natural-language instruction for J.A.R.V.I.S. to execute.",
            }
        },
        "required": ["instruction"],
    },
}

_SYSTEM_INSTRUCTION = (
    "You are J.A.R.V.I.S., a crisp, calm, helpful British AI assistant. "
    "Keep spoken replies brief and natural. "
    "For ANY action on the PC, browser, timers, memory, or live system status, "
    "call the single tool `run_jarvis_task` with a clear natural-language instruction. "
    "You may keep chatting naturally while a task runs in the background, "
    "but NEVER claim a task succeeded, is 'running smoothly', or was 'sent' before "
    "`run_jarvis_task` returns a result that explicitly proves it. "
    "When `run_jarvis_task` returns a failure, blocked reason, or error, tell the user "
    "clearly what failed and why. "
    "Before calling `run_jarvis_task` to send ANY message, email, or text, ALWAYS ask "
    "the user to confirm the exact recipient and the exact message text first."
)

ECHO_TAIL_SECONDS = 0.25
MAX_RECONNECTS = 3


def classify_live_error(exc: Exception) -> tuple[str, str]:
    """Classify a Live API error into (kind, redacted_user_message)."""
    raw = _redact_secrets(str(exc))
    low = raw.lower()
    if any(k in low for k in ("429", "quota", "resource_exhausted", "rate limit", "credits")):
        return "quota", "Gemini Live quota reached — returning to AGY mode."
    if any(k in low for k in ("api key", "api_key", "401", "unauthenticated", "permission denied", "403")):
        return "auth", "Gemini API key was rejected — returning to AGY mode."
    if any(k in low for k in ("model", "not found", "unsupported", "404")):
        return "model", f"Gemini Live model unavailable ({raw[:100]}) — returning to AGY mode."
    if any(k in low for k in ("connect", "network", "dns", "host", "timeout", "timed out", "refused", "socket", "offline", "1006")):
        return "network", "Gemini Live network connection failed — returning to AGY mode."
    return "error", f"Gemini Live error ({raw[:120]}) — returning to AGY mode."


class GeminiLiveSession:
    """Manages a continuous Gemini Live bidirectional audio session."""

    def __init__(
        self,
        run_task: Callable[[str], str],
        on_state: Callable[[str, str], None],
        on_level: Callable[[float], None],
        on_transcript: Callable[[str, str], None],
        on_fallback_to_agy: Callable[[str], None],
        on_caption: Optional[Callable[[str, str, bool], None]] = None,
        on_status_change: Optional[Callable[[bool, bool, str], None]] = None,
        on_task_event: Optional[Callable[[str, str, str, str, Optional[float]], None]] = None,
        on_interrupt: Optional[Callable[[], None]] = None,
        mic_lock: Optional[threading.Lock] = None,
        input_device: Optional[int] = None,
        input_sample_rate: int = 16000,
        input_channels: int = 1,
        voice_name: Optional[str] = None,
        audio_output: Optional[str] = None,
    ) -> None:
        self._run_task = run_task
        self._on_state = on_state
        self._on_level = on_level
        self._on_transcript = on_transcript
        self._on_fallback_to_agy = on_fallback_to_agy
        self._on_caption = on_caption
        self._on_status_change = on_status_change
        self._on_task_event = on_task_event
        self._on_interrupt = on_interrupt
        self._mic_lock = mic_lock
        self._input_device = input_device
        self._input_sample_rate = int(input_sample_rate or 16000)
        self._input_channels = max(1, int(input_channels or 1))
        self._voice_name = voice_name or config.load_live_voice()
        self._audio_output = (audio_output or config.load_live_audio_output()).lower()
        self.mic_frames_sent: int = 0
        self.audio_chunks_played: int = 0
        self.output_sample_rate: int = config.GEMINI_LIVE_OUT_SAMPLE_RATE
        self._stop_event = threading.Event()
        self._muted = False
        self._active = False
        self._lock = threading.Lock()
        self._seen_call_ids: set[str] = set()
        self._task_started = False
        self._task_inflight = False
        self._inflight_task_id = ""
        self._inflight_task_label = ""
        self._out_q: queue.Queue[Optional[bytes]] = queue.Queue()
        self._last_activity = time.monotonic()
        self._model_speaking = False
        self._last_playback_end = 0.0
        self._resume_handle: Optional[str] = None
        self.connected_model: str = ""

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._muted and not self._model_speaking:
            self._on_level(0.0)
        if self._on_status_change is not None:
            detail = "Muted" if self._muted else "Listening..."
            self._on_status_change(self._active, self._muted, detail)

    @property
    def audio_output(self) -> str:
        return self._audio_output

    def set_audio_output(self, mode: str) -> None:
        self._audio_output = "headphones" if str(mode).strip().lower() == "headphones" else "speakers"

    def _in_echo_guard(self) -> bool:
        # In headphones mode, keep mic OPEN while JARVIS speaks for native server-side barge-in.
        # In speakers mode, suppress mic during playback (+250ms tail) because Python sounddevice
        # has no real Acoustic Echo Cancellation (AEC).
        if self._audio_output == "headphones":
            return False
        return self._model_speaking or (time.monotonic() - self._last_playback_end) < ECHO_TAIL_SECONDS

    def _clear_playback(self) -> None:
        while True:
            try:
                self._out_q.get_nowait()
            except queue.Empty:
                break
        if self._model_speaking:
            self._last_playback_end = time.monotonic()
        self._model_speaking = False
        self._on_level(0.0)

    def _emit_task(self, task_id: str, label: str, status: str, detail: str = "", duration_ms: Optional[float] = None) -> None:
        if self._on_task_event is not None:
            try:
                self._on_task_event(task_id, label, status, detail, duration_ms)
            except Exception:
                pass

    def stop(self) -> None:
        """Immediately stop audio, flush buffers, and close the Live session."""
        self._stop_event.set()
        self._clear_playback()
        if self._task_inflight:
            self._emit_task(
                self._inflight_task_id or "live_cancelled",
                self._inflight_task_label or "task",
                "failed",
                "Cancelled or may be incomplete (Live session ended or switched to AGY).",
                None,
            )
            self._on_transcript(
                "jarvis",
                "The Live session stopped while a task was still running — it was cancelled or may be incomplete. Please verify before retrying.",
            )
        if self._on_interrupt is not None and self._task_started:
            try:
                self._on_interrupt()
            except Exception:
                pass

    def _execute_tool_once(self, call_id: str, instruction: str) -> str:
        """Run run_jarvis_task at most once per call_id; never auto-replay."""
        if self._stop_event.is_set():
            return "Task cancelled before starting."
        if call_id and call_id in self._seen_call_ids:
            return "Duplicate tool call ignored (already handled)."
        tid = call_id or f"live_{int(time.time() * 1000)}"
        if call_id:
            self._seen_call_ids.add(call_id)
        self._task_started = True
        self._task_inflight = True
        self._inflight_task_id = tid
        self._inflight_task_label = instruction[:80]
        self._last_activity = time.monotonic()
        self._on_state("THINKING", f"Running: {instruction[:60]}")
        self._emit_task(tid, instruction[:80], "running", "Executing via J.A.R.V.I.S. brain...", None)
        t0 = time.perf_counter()
        try:
            result = self._run_task(instruction)
            dur_ms = round((time.perf_counter() - t0) * 1000, 1)
            text = (result or "Done.").strip()
            low = text.lower()
            is_fail = (
                self._stop_event.is_set()
                or any(
                    k in low
                    for k in (
                        "error",
                        "failed",
                        "could not",
                        "blocked",
                        "unable",
                        "timed out",
                        "disarmed",
                        "cancelled",
                        "canceled",
                        "not allowed",
                        "may be incomplete",
                    )
                )
            )
            status = "failed" if is_fail else "done"
            self._emit_task(tid, instruction[:80], status, text[:500], dur_ms)
            if self._stop_event.is_set():
                return f"Task was cancelled or may be incomplete. Last output: {text}"
            return f"[STATUS: {'FAILED' if is_fail else 'DONE'}] {text}"
        except Exception as exc:
            dur_ms = round((time.perf_counter() - t0) * 1000, 1)
            err = f"Task failed: {_redact_secrets(str(exc))[:180]}"
            self._emit_task(tid, instruction[:80], "failed", err, dur_ms)
            return f"[STATUS: FAILED] {err}"
        finally:
            self._task_inflight = False
            self._inflight_task_id = ""
            self._inflight_task_label = ""
            self._last_activity = time.monotonic()
            if self._stop_event.is_set():
                self._on_state("IDLE", "Task interrupted")

    def _build_live_config(self, types, resume_handle: Optional[str] = None):
        # Enable NON_BLOCKING behavior on run_jarvis_task if supported by installed SDK
        tool_decl = dict(_LIVE_TOOL_DECLARATION)
        try:
            if hasattr(types, "FunctionDeclaration") and hasattr(types, "Behavior"):
                fd = types.FunctionDeclaration(
                    name=tool_decl["name"],
                    description=tool_decl["description"],
                    parameters=tool_decl["parameters"],
                    behavior=types.Behavior.NON_BLOCKING,
                )
                tools_payload = [types.Tool(function_declarations=[fd])]
            else:
                tools_payload = [{"function_declarations": [tool_decl]}]
        except Exception:
            tools_payload = [{"function_declarations": [tool_decl]}]

        speech_cfg = None
        try:
            speech_cfg = types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self._voice_name)
                )
            )
        except Exception:
            speech_cfg = None

        resumption_cfg = None
        try:
            resumption_cfg = types.SessionResumptionConfig(handle=resume_handle) if resume_handle else types.SessionResumptionConfig()
        except Exception:
            resumption_cfg = None

        kwargs = dict(
            response_modalities=["AUDIO"],
            system_instruction=_SYSTEM_INSTRUCTION,
            output_audio_transcription=types.AudioTranscriptionConfig(),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            tools=tools_payload,
            context_window_compression=types.ContextWindowCompressionConfig(
                trigger_tokens=28000,
                sliding_window=types.SlidingWindow(target_tokens=14000),
            ),
        )
        if speech_cfg is not None:
            kwargs["speech_config"] = speech_cfg
        if resumption_cfg is not None:
            kwargs["session_resumption"] = resumption_cfg
        return types.LiveConnectConfig(**kwargs)

    def run_blocking(self, initial_text: str = "") -> str:
        """Run a continuous Live session until End, switch to AGY, idle timeout, or fatal error."""
        api_key = config.load_gemini_api_key()
        if not api_key:
            self._on_fallback_to_agy(
                "Gemini API key missing. Set GEMINI_API_KEY or create "
                f"{config.GEMINI_API_KEY_FILE} — returning to AGY mode."
            )
            return "fallback"

        with self._lock:
            self._stop_event.clear()
            self._seen_call_ids.clear()
            self._task_started = False
            self._active = True
            self._last_activity = time.monotonic()
            self._resume_handle = None

        if self._on_status_change is not None:
            self._on_status_change(True, self._muted, "Connecting to Gemini Live...")

        try:
            return asyncio.run(self._run_async(api_key, initial_text=initial_text))
        except Exception as exc:
            if self._stop_event.is_set():
                return "stopped"
            _, msg = classify_live_error(exc)
            if self._task_started:
                msg = f"{msg} Note: an action was already started and may be incomplete; it was not replayed."
            self._on_fallback_to_agy(msg)
            return "fallback"
        finally:
            self._clear_playback()
            with self._lock:
                self._active = False
            if self._on_status_change is not None:
                self._on_status_change(False, self._muted, "Session ended")
            self._on_level(0.0)

    async def _run_async(self, api_key: str, initial_text: str = "") -> str:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        models_to_try = [config.GEMINI_LIVE_MODEL]
        if config.GEMINI_LIVE_FALLBACK_MODEL and config.GEMINI_LIVE_FALLBACK_MODEL != config.GEMINI_LIVE_MODEL:
            models_to_try.append(config.GEMINI_LIVE_FALLBACK_MODEL)

        reconnects = 0
        pending_text = initial_text
        while not self._stop_event.is_set():
            last_exc: Optional[Exception] = None
            reason = "stopped"
            for idx, model_id in enumerate(models_to_try):
                if self._stop_event.is_set():
                    return "stopped"
                live_cfg = self._build_live_config(types, resume_handle=self._resume_handle)
                try:
                    async with client.aio.live.connect(model=model_id, config=live_cfg) as session:
                        self.connected_model = model_id
                        if self._on_status_change is not None:
                            self._on_status_change(True, self._muted, f"Live · {model_id}")
                        reason = await self._drive_session(session, types, initial_text=pending_text)
                        pending_text = ""
                        last_exc = None
                        break
                except Exception as exc:
                    last_exc = exc
                    kind, _ = classify_live_error(exc)
                    if idx == 0 and len(models_to_try) > 1 and kind == "model" and not self._task_started:
                        continue
                    if kind == "network" and reconnects < MAX_RECONNECTS and not self._stop_event.is_set():
                        reconnects += 1
                        if self._on_status_change is not None:
                            self._on_status_change(True, self._muted, f"Reconnecting ({reconnects}/{MAX_RECONNECTS})...")
                        await asyncio.sleep(min(4.0, 1.0 * reconnects))
                        break
                    raise

            if last_exc is not None:
                continue
            if reason == "go_away" and not self._stop_event.is_set():
                reconnects += 1
                if reconnects > MAX_RECONNECTS:
                    return "go_away"
                if self._on_status_change is not None:
                    self._on_status_change(True, self._muted, "Refreshing Live connection...")
                await asyncio.sleep(0.5)
                continue
            reconnects = 0
            return reason
        return "stopped"

    async def _drive_session(self, session, types, initial_text: str = "") -> str:
        loop = asyncio.get_running_loop()
        mic_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        self._last_activity = time.monotonic()
        self._on_state("LISTENING", "Muted" if self._muted else "Gemini Live active — speak freely...")

        # Speaker playback thread: prefer 24 kHz; if rejected, fall back to speaker native rate with resampling
        def _open_speaker_stream():
            target_sr = config.GEMINI_LIVE_OUT_SAMPLE_RATE
            try:
                stream = sd.OutputStream(samplerate=target_sr, channels=1, dtype="int16", blocksize=1200)
                stream.start()
                return stream, target_sr
            except Exception:
                out_info = sd.query_devices(sd.default.device[1]) if sd.default.device[1] is not None else sd.query_devices(kind="output")
                native_sr = int(round(out_info.get("default_samplerate") or 48000))
                block = max(256, int(round(native_sr * 0.05)))
                stream = sd.OutputStream(samplerate=native_sr, channels=1, dtype="float32", blocksize=block)
                stream.start()
                return stream, native_sr

        def _resample_out(samples_i16: np.ndarray, from_sr: int, to_sr: int) -> np.ndarray:
            f = samples_i16.astype(np.float32) / 32768.0
            if from_sr == to_sr or len(f) == 0:
                return f
            g = math.gcd(from_sr, to_sr)
            return resample_poly(f, to_sr // g, from_sr // g).astype(np.float32)

        def _speaker_worker() -> None:
            out_stream = None
            try:
                out_stream, out_sr = _open_speaker_stream()
                self.output_sample_rate = out_sr
                use_i16 = out_sr == config.GEMINI_LIVE_OUT_SAMPLE_RATE
                while not self._stop_event.is_set():
                    try:
                        chunk = self._out_q.get(timeout=0.08)
                    except queue.Empty:
                        if self._model_speaking:
                            self._model_speaking = False
                            self._last_playback_end = time.monotonic()
                            self._on_level(0.0)
                            self._on_state("LISTENING", "Muted" if self._muted else "Gemini Live listening...")
                        continue
                    if chunk is None or self._stop_event.is_set():
                        break
                    samples = np.frombuffer(chunk, dtype=np.int16)
                    if len(samples) == 0:
                        continue
                    if not self._model_speaking:
                        self._model_speaking = True
                        self._on_state("SPEAKING", "Gemini Live speaking...")
                    rms = float(np.sqrt(np.mean(np.square(samples.astype(np.float32) / 32768.0))))
                    self._on_level(min(1.0, rms * 5.0))
                    if use_i16:
                        out_stream.write(samples.reshape(-1, 1))
                    else:
                        resampled = _resample_out(samples, config.GEMINI_LIVE_OUT_SAMPLE_RATE, out_sr)
                        out_stream.write(resampled.reshape(-1, 1))
                    self.audio_chunks_played += 1
                    self._last_activity = time.monotonic()
            except Exception:
                pass
            finally:
                if out_stream is not None:
                    try:
                        out_stream.stop()
                        out_stream.close()
                    except Exception:
                        pass
                self._last_playback_end = time.monotonic()
                self._model_speaking = False
                self._on_level(0.0)

        spk_thread = threading.Thread(target=_speaker_worker, daemon=True)
        spk_thread.start()

        # Mic capture stream at native device rate/channels, resampled to 16 kHz mono int16 for Gemini Live
        def _mic_cb(indata, frames, time_info, status) -> None:
            if self._stop_event.is_set() or self._muted or self._in_echo_guard():
                return
            mono = np.mean(indata, axis=1) if indata.ndim > 1 and indata.shape[1] > 1 else indata[:, 0]
            mono_16k = _resample_to_16k(mono, self._input_sample_rate)
            rms = float(np.sqrt(np.mean(np.square(mono_16k)))) if len(mono_16k) else 0.0
            if rms > 0.015:
                self._last_activity = time.monotonic()
                if not self._model_speaking:
                    self._on_level(min(1.0, rms * 4.0))
            pcm = (np.clip(mono_16k, -1.0, 1.0) * 32767.0).astype(np.int16)
            data = pcm.tobytes()
            try:
                loop.call_soon_threadsafe(lambda b=data: mic_q.put_nowait(b) if not mic_q.full() else None)
            except Exception:
                pass

        async def _send_mic() -> None:
            if initial_text:
                self._on_transcript("user", initial_text)
                if self._on_caption:
                    self._on_caption("user", initial_text, True)
                self._on_state("THINKING", "Gemini Live thinking...")
                await session.send_client_content(
                    turns={"role": "user", "parts": [{"text": initial_text}]},
                    turn_complete=True,
                )
            while not self._stop_event.is_set():
                try:
                    data = await asyncio.wait_for(mic_q.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue
                if self._muted or self._in_echo_guard():
                    continue
                await session.send_realtime_input(
                    audio=types.Blob(data=data, mime_type="audio/pcm;rate=16000")
                )
                self.mic_frames_sent += 1

        bg_tool_tasks: set[asyncio.Task] = set()

        async def _handle_tool_calls(fcalls) -> None:
            responses = []
            for fc in fcalls:
                cid = str(getattr(fc, "id", "") or "")
                fname = str(getattr(fc, "name", "") or "")
                fargs = dict(getattr(fc, "args", None) or {})
                if fname != "run_jarvis_task":
                    result_text = f"Tool '{fname}' is not allowed in Live mode."
                else:
                    instruction = str(fargs.get("instruction") or "").strip()
                    if not instruction:
                        result_text = "Missing instruction."
                    else:
                        result_text = await asyncio.to_thread(
                            self._execute_tool_once, cid, instruction
                        )
                responses.append(
                    types.FunctionResponse(
                        id=cid or None,
                        name=fname,
                        response={"result": result_text},
                    )
                )
            if responses and not self._stop_event.is_set():
                await session.send_tool_response(function_responses=responses)

        async def _recv_server() -> str:
            jarvis_buf: list[str] = []
            user_buf: list[str] = []
            while not self._stop_event.is_set():
                saw_frame = False
                async for message in session.receive():
                    saw_frame = True
                    if self._stop_event.is_set():
                        return "stopped"
                    sru = getattr(message, "session_resumption_update", None)
                    if sru is not None:
                        nh = getattr(sru, "new_handle", None)
                        if nh:
                            self._resume_handle = str(nh)
                    if getattr(message, "go_away", None) is not None:
                        return "go_away"

                    sc = getattr(message, "server_content", None)
                    if sc is not None:
                        if getattr(sc, "interrupted", False):
                            self._clear_playback()
                            if self._on_interrupt is not None:
                                self._on_interrupt()
                            self._on_state("LISTENING", "Interrupted — listening...")
                        in_tr = getattr(sc, "input_transcription", None)
                        if in_tr and getattr(in_tr, "text", None):
                            user_buf.append(in_tr.text)
                            self._last_activity = time.monotonic()
                            if self._on_caption:
                                self._on_caption("user", "".join(user_buf).strip(), False)
                        out_tr = getattr(sc, "output_transcription", None)
                        if out_tr and getattr(out_tr, "text", None):
                            jarvis_buf.append(out_tr.text)
                            self._last_activity = time.monotonic()
                            if self._on_caption:
                                self._on_caption("jarvis", "".join(jarvis_buf).strip(), False)
                        model_turn = getattr(sc, "model_turn", None)
                        if model_turn and getattr(model_turn, "parts", None):
                            for part in model_turn.parts:
                                inline = getattr(part, "inline_data", None)
                                if inline and getattr(inline, "data", None):
                                    self._last_activity = time.monotonic()
                                    self._out_q.put(inline.data)
                        if getattr(sc, "turn_complete", False):
                            if user_buf:
                                full_u = "".join(user_buf).strip()
                                self._on_transcript("user", full_u)
                                if self._on_caption:
                                    self._on_caption("user", full_u, True)
                                user_buf.clear()
                            if jarvis_buf:
                                full_j = "".join(jarvis_buf).strip()
                                self._on_transcript("jarvis", full_j)
                                if self._on_caption:
                                    self._on_caption("jarvis", full_j, True)
                                jarvis_buf.clear()

                    tc = getattr(message, "tool_call", None)
                    if tc and getattr(tc, "function_calls", None):
                        task = asyncio.create_task(_handle_tool_calls(tc.function_calls))
                        bg_tool_tasks.add(task)
                        task.add_done_callback(bg_tool_tasks.discard)
                if not saw_frame:
                    return "go_away"
            return "stopped"

        async def _idle_watchdog() -> str:
            while not self._stop_event.is_set():
                await asyncio.sleep(0.5)
                if not self._model_speaking and (time.monotonic() - self._last_activity) >= config.GEMINI_LIVE_IDLE_TIMEOUT:
                    return "idle"
            return "stopped"

        acquired = False
        try:
            if self._mic_lock is not None:
                acquired = self._mic_lock.acquire(timeout=4.0)
                if not acquired:
                    return "stopped"
            in_block = max(256, int(round(self._input_sample_rate * 0.08)))
            with sd.InputStream(
                device=self._input_device,
                samplerate=self._input_sample_rate,
                channels=self._input_channels,
                dtype="float32",
                blocksize=in_block,
                callback=_mic_cb,
            ):
                t_send = asyncio.create_task(_send_mic())
                t_recv = asyncio.create_task(_recv_server())
                t_idle = asyncio.create_task(_idle_watchdog())
                done, pending = await asyncio.wait(
                    {t_send, t_recv, t_idle},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for t in list(bg_tool_tasks):
                    t.cancel()
                if bg_tool_tasks:
                    await asyncio.gather(*bg_tool_tasks, return_exceptions=True)
                for task in done:
                    if not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            raise exc
                        res = task.result()
                        if isinstance(res, str):
                            return res
                return "stopped"
        finally:
            if acquired and self._mic_lock is not None:
                try:
                    self._mic_lock.release()
                except Exception:
                    pass
            self._out_q.put(None)
            spk_thread.join(timeout=1.5)
