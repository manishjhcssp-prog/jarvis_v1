"""Audio pipeline for J.A.R.V.I.S.: WASAPI capture, Silero VAD, hybrid wake-word, Whisper STT, and Piper TTS."""

from __future__ import annotations

import collections
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Callable, Optional
import warnings

import numpy as np
from scipy.signal import resample_poly
import sounddevice as sd

import config

WAKE_PHRASE_RE = re.compile(
    r"^\s*(?:hey|hi|ok|okay|yo|hello)?[\s,]*(?:jarvis|jarvish|jarves|charvis|gervis|jervis)\b[\s,.:!?-]*(.*)$",
    re.IGNORECASE,
)

WHISPER_HALLUCINATIONS = {
    "",
    ".",
    "you",
    "thank you",
    "thank you.",
    "thanks for watching",
    "thanks for watching.",
    "bye",
    "bye.",
}


def _cosine_tone(freq_hz: float, duration_s: float, sample_rate: int = 24000, amp: float = 0.14) -> np.ndarray:
    t = np.linspace(0, duration_s, int(sample_rate * duration_s), endpoint=False, dtype=np.float32)
    env = 0.5 * (1.0 - np.cos(2.0 * np.pi * t / duration_s))
    return (amp * env * np.sin(2.0 * np.pi * freq_hz * t)).astype(np.float32)


def play_chime(kind: str = "wake", blocking: bool = False) -> None:
    """Play a subtle synthesized sci-fi feedback tone."""
    sr = 24000
    try:
        if kind == "wake":
            audio = np.concatenate([_cosine_tone(587.33, 0.065, sr, 0.13), _cosine_tone(880.0, 0.095, sr, 0.14)])
        elif kind == "done":
            audio = np.concatenate([_cosine_tone(783.99, 0.055, sr, 0.09), _cosine_tone(659.25, 0.08, sr, 0.09)])
        elif kind == "error":
            audio = np.concatenate([_cosine_tone(329.63, 0.08, sr, 0.13), _cosine_tone(246.94, 0.11, sr, 0.13)])
        else:
            audio = _cosine_tone(660.0, 0.07, sr, 0.09)
        sd.play(audio, samplerate=sr, blocking=blocking)
    except Exception:
        pass


def clean_text_for_speech(text: str) -> str:
    """Strip markdown, code blocks, and raw URLs so TTS sounds natural."""
    if not text:
        return ""
    cleaned = re.sub(r"```[\s\S]*?```", " I have placed the code output on your screen. ", text)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "the link on screen", cleaned)
    cleaned = re.sub(r"^#{1,6}\s*", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"[*_~>|]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _pick_input_config() -> tuple[Optional[int], int, int, str]:
    """Select the cleanest microphone device (preferring Windows WASAPI native rate over muffled MME)."""
    try:
        default_in = sd.default.device[0]
        if default_in is None or default_in < 0:
            return None, config.SAMPLE_RATE, 1, "default"

        default_info = sd.query_devices(default_in)
        base_prefix = str(default_info["name"]).split("(")[0].strip().lower()

        hostapis = sd.query_hostapis()
        wasapi_idx = next((idx for idx, api in enumerate(hostapis) if "WASAPI" in api["name"]), None)

        if wasapi_idx is not None:
            for idx, dev in enumerate(sd.query_devices()):
                if (
                    dev["hostapi"] == wasapi_idx
                    and dev["max_input_channels"] > 0
                    and base_prefix in dev["name"].lower()
                ):
                    sr = int(round(dev["default_samplerate"])) or 48000
                    ch = min(2, int(dev["max_input_channels"]))
                    # Verify stream actually opens
                    with sd.InputStream(device=idx, samplerate=sr, channels=ch, dtype="float32"):
                        pass
                    return idx, sr, ch, f"{dev['name']} (WASAPI {sr}Hz)"

        sr = int(round(default_info["default_samplerate"])) or config.SAMPLE_RATE
        return int(default_in), sr, 1, f"{default_info['name']} ({sr}Hz)"
    except Exception:
        return None, config.SAMPLE_RATE, 1, "default (16000Hz)"


def _resample_to_16k(mono_float: np.ndarray, orig_sr: int) -> np.ndarray:
    if orig_sr == config.SAMPLE_RATE or len(mono_float) == 0:
        return mono_float.astype(np.float32, copy=False)
    g = math.gcd(config.SAMPLE_RATE, orig_sr)
    up = config.SAMPLE_RATE // g
    down = orig_sr // g
    return resample_poly(mono_float, up, down).astype(np.float32)


def _normalize_for_whisper(audio: np.ndarray) -> np.ndarray:
    if len(audio) == 0:
        return audio
    centered = audio - float(np.mean(audio))
    peak = float(np.max(np.abs(centered)))
    if peak < 1e-4:
        return centered
    gain = min(35.0, 0.80 / peak)
    return np.clip(centered * gain, -0.98, 0.98).astype(np.float32)


class _AdaptiveGain:
    """Smooth AGC to bring quiet laptop microphones into OpenWakeWord / VAD optimal range."""

    def __init__(self, target_rms: float = 0.09, max_gain: float = 28.0) -> None:
        self.target_rms = target_rms
        self.max_gain = max_gain
        self.gain = 4.0

    def process_to_int16(self, frame_f32: np.ndarray) -> np.ndarray:
        rms = float(np.sqrt(np.mean(frame_f32 * frame_f32)))
        if rms > 0.0012:
            desired = max(1.0, min(self.max_gain, self.target_rms / rms))
            self.gain = 0.82 * self.gain + 0.18 * desired
        boosted = np.clip(frame_f32 * self.gain, -0.95, 0.95)
        return (boosted * 32767.0).astype(np.int16)


_CUDA_DLLS_CONFIGURED = False


def _configure_cuda_dll_paths() -> None:
    """Register PyTorch/NVIDIA CUDA & cuDNN DLL directories without importing torch."""
    global _CUDA_DLLS_CONFIGURED
    if _CUDA_DLLS_CONFIGURED:
        return
    _CUDA_DLLS_CONFIGURED = True
    try:
        import site

        dll_dirs: list[str] = []
        roots = [str(config.BUNDLE_DIR)] if config.IS_FROZEN else []
        try:
            roots.extend(site.getsitepackages())
        except Exception:
            pass
        for sp in roots:
            torch_lib = os.path.join(sp, "torch", "lib")
            if os.path.isdir(torch_lib):
                dll_dirs.append(torch_lib)
            nvidia_dir = os.path.join(sp, "nvidia")
            if os.path.isdir(nvidia_dir):
                for pkg in os.listdir(nvidia_dir):
                    bin_dir = os.path.join(nvidia_dir, pkg, "bin")
                    if os.path.isdir(bin_dir):
                        dll_dirs.append(bin_dir)
        path_parts = os.environ.get("PATH", "").split(os.pathsep)
        for d in dll_dirs:
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(d)
                except Exception:
                    pass
            if d not in path_parts:
                path_parts.insert(0, d)
        os.environ["PATH"] = os.pathsep.join(path_parts)
    except Exception:
        pass


_SPECTRUM_CACHE: dict[tuple[int, int, int], tuple[np.ndarray, list[np.ndarray]]] = {}


class VoiceOutput:
    """Interruptible offline natural neural TTS (Kokoro-82M streaming + Piper + SAPI5 fallback)."""

    def __init__(self, voice: str = config.DEFAULT_VOICE) -> None:
        self.voice: str = voice
        self._kokoro = None
        self._kokoro_failed = False
        self._piper = None
        self._syn_config = None
        self._stop_event = threading.Event()
        self._speaking_lock = threading.Lock()
        self._load_lock = threading.Lock()
        self._is_speaking = False
        self._load_piper()

    def set_voice(self, voice_id: str) -> None:
        self.voice = voice_id

    def ensure_loaded(self) -> None:
        """Eagerly load Kokoro-82M so first spoken response has minimal latency."""
        if self.voice == "piper" or self._kokoro is not None or self._kokoro_failed:
            return
        with self._load_lock:
            if self._kokoro is not None or self._kokoro_failed:
                return
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    from kokoro import KPipeline

                    self._kokoro = KPipeline(
                        lang_code="b",
                        repo_id=config.KOKORO_REPO,
                        device="cpu",
                    )
            except Exception:
                self._kokoro_failed = True
                self._kokoro = None

    def _load_piper(self) -> None:
        if not config.PIPER_VOICE_PATH.exists():
            if config.IS_FROZEN:
                return
            try:
                subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "piper.download_voices",
                        "--download-dir",
                        str(config.MODELS_DIR),
                        "en_GB-alan-medium",
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
                )
            except Exception:
                return
        try:
            from piper import PiperVoice
            from piper.config import SynthesisConfig

            self._piper = PiperVoice.load(str(config.PIPER_VOICE_PATH))
            self._syn_config = SynthesisConfig(length_scale=config.TTS_LENGTH_SCALE)
        except Exception:
            self._piper = None

    @property
    def is_speaking(self) -> bool:
        return self._is_speaking

    def stop(self) -> None:
        """Immediately stop any active speech output."""
        self._stop_event.set()
        try:
            sd.stop()
        except Exception:
            pass

    def speak(
        self,
        text: str,
        on_level: Optional[Callable[[float], None]] = None,
        on_spectrum: Optional[Callable[[list[float]], None]] = None,
    ) -> None:
        """Speak text aloud cleanly; can be interrupted via stop()."""
        spoken = clean_text_for_speech(text)
        if not spoken:
            return

        with self._speaking_lock:
            self._stop_event.clear()
            self._is_speaking = True
            try:
                if self.voice != "piper":
                    self.ensure_loaded()
                if self.voice != "piper" and self._kokoro is not None:
                    self._speak_kokoro(spoken, on_level=on_level, on_spectrum=on_spectrum)
                elif self._piper is not None:
                    self._speak_piper(spoken, on_level=on_level, on_spectrum=on_spectrum)
                else:
                    self._speak_pyttsx3(spoken)
            finally:
                self._is_speaking = False
                if on_level:
                    on_level(0.0)
                if on_spectrum:
                    on_spectrum([0.0] * 24)

    def start_stream(
        self,
        on_level: Optional[Callable[[float], None]] = None,
        on_start: Optional[Callable[[], None]] = None,
        on_spectrum: Optional[Callable[[list[float]], None]] = None,
    ) -> "SpeechStream":
        """Start a streaming TTS session that speaks sentences as LLM tokens arrive."""
        return SpeechStream(self, on_level=on_level, on_start=on_start, on_spectrum=on_spectrum)

    @staticmethod
    def _compute_spectrum(block: np.ndarray, sample_rate: int, num_bins: int = 24) -> list[float]:
        """Extract real voice-frequency magnitudes (85 Hz - 6 kHz) from a PCM audio block."""
        n = len(block)
        if n < 32:
            return [0.0] * num_bins
        cache_key = (n, sample_rate, num_bins)
        cached = _SPECTRUM_CACHE.get(cache_key)
        if cached is None:
            win = np.hanning(n).astype(np.float32)
            freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
            edges = np.geomspace(85.0, min(6000.0, sample_rate * 0.48), num_bins + 1)
            masks = [(freqs >= edges[i]) & (freqs < edges[i + 1]) for i in range(num_bins)]
            cached = (win, masks)
            if len(_SPECTRUM_CACHE) > 16:
                _SPECTRUM_CACHE.clear()
            _SPECTRUM_CACHE[cache_key] = cached
        win, masks = cached
        mag = np.abs(np.fft.rfft(block * win)) / max(1.0, n * 0.5)
        return [
            round(min(1.0, (float(np.mean(mag[m])) if np.any(m) else 0.0) * 14.0), 3)
            for m in masks
        ]

    def get_status(self) -> dict[str, Any]:
        """Return lightweight TTS pipeline status without loading models."""
        return {
            "voice": self.voice,
            "is_speaking": self._is_speaking,
            "kokoro_loaded": self._kokoro is not None,
            "kokoro_failed": self._kokoro_failed,
            "piper_loaded": self._piper is not None,
        }

    def _play_float_audio(
        self,
        stream: sd.OutputStream,
        audio: np.ndarray,
        sample_rate: int,
        on_level: Optional[Callable[[float], None]],
        on_spectrum: Optional[Callable[[list[float]], None]] = None,
    ) -> None:
        block_size = int(sample_rate * 0.04)  # 40 ms streaming blocks for fast interrupt
        idx = 0
        while idx < len(audio) and not self._stop_event.is_set():
            block = audio[idx : idx + block_size]
            if on_level:
                rms = float(np.sqrt(np.mean(block * block))) if len(block) else 0.0
                on_level(min(1.0, rms * 6.0))
            if on_spectrum:
                on_spectrum(self._compute_spectrum(block, sample_rate))
            stream.write(block.reshape(-1, 1))
            idx += block_size

    def _speak_kokoro(
        self,
        text: str,
        on_level: Optional[Callable[[float], None]] = None,
        on_spectrum: Optional[Callable[[list[float]], None]] = None,
    ) -> None:
        assert self._kokoro is not None
        sample_rate = 24000
        chunk_q: queue.Queue[Optional[np.ndarray]] = queue.Queue(maxsize=4)
        voice_name = self.voice if self.voice.startswith("b") else "bm_george"

        def producer() -> None:
            try:
                gen = self._kokoro(
                    text,
                    voice=voice_name,
                    speed=config.KOKORO_SPEED,
                    split_pattern=r"(?<=[.!?])\s+|\n+",
                )
                for res in gen:
                    if self._stop_event.is_set():
                        break
                    raw_audio = res.audio
                    if raw_audio is None:
                        continue
                    arr = (
                        raw_audio.detach().cpu().numpy().astype(np.float32)
                        if hasattr(raw_audio, "detach")
                        else np.asarray(raw_audio, dtype=np.float32)
                    )
                    if len(arr) > 0:
                        # Subtle tiny pause between sentences for natural phrasing
                        pause = np.zeros(int(sample_rate * 0.08), dtype=np.float32)
                        chunk_q.put(np.concatenate([arr, pause]))
            except Exception:
                pass
            finally:
                chunk_q.put(None)

        t = threading.Thread(target=producer, daemon=True)
        t.start()

        with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32") as stream:
            while not self._stop_event.is_set():
                try:
                    arr = chunk_q.get(timeout=0.1)
                except queue.Empty:
                    if not t.is_alive():
                        break
                    continue
                if arr is None:
                    break
                self._play_float_audio(stream, arr, sample_rate, on_level, on_spectrum=on_spectrum)

    def _speak_piper(
        self,
        text: str,
        on_level: Optional[Callable[[float], None]] = None,
        on_spectrum: Optional[Callable[[list[float]], None]] = None,
    ) -> None:
        stream: Optional[sd.OutputStream] = None
        try:
            for chunk in self._piper.synthesize(text, syn_config=self._syn_config):
                if self._stop_event.is_set():
                    break
                pcm = chunk.audio_int16_array.astype(np.float32) / 32768.0
                if len(pcm) == 0:
                    continue
                if stream is None:
                    stream = sd.OutputStream(samplerate=chunk.sample_rate, channels=1, dtype="float32")
                    stream.start()
                self._play_float_audio(stream, pcm, chunk.sample_rate, on_level, on_spectrum=on_spectrum)
        finally:
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

    def _speak_pyttsx3(self, text: str) -> None:
        try:
            import pyttsx3

            engine = pyttsx3.init()
            engine.setProperty("rate", 185)
            engine.say(text)
            engine.runAndWait()
        except Exception:
            pass


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


class SpeechStream:
    """Streams LLM text deltas directly into sentence-level TTS synthesis & audio playback."""

    def __init__(
        self,
        voice_out: VoiceOutput,
        on_level: Optional[Callable[[float], None]] = None,
        on_start: Optional[Callable[[], None]] = None,
        on_spectrum: Optional[Callable[[list[float]], None]] = None,
    ) -> None:
        self._vo = voice_out
        self._on_level = on_level
        self._on_start = on_start
        self._on_spectrum = on_spectrum
        self._buf = ""
        self._in_code_block = False
        self._fed_any = False
        self._started_audio = False
        self._finished = False

        self._sentence_q: queue.Queue[Optional[str]] = queue.Queue()
        self._audio_q: queue.Queue[Optional[tuple[int, np.ndarray]]] = queue.Queue(maxsize=6)

        self._vo._speaking_lock.acquire()
        self._vo._stop_event.clear()
        self._vo._is_speaking = True

        self._synth_thread = threading.Thread(target=self._synth_worker, daemon=True)
        self._play_thread = threading.Thread(target=self._play_worker, daemon=True)
        self._synth_thread.start()
        self._play_thread.start()

    def _put_audio(self, item: Optional[tuple[int, np.ndarray]]) -> None:
        while not self._vo._stop_event.is_set():
            try:
                self._audio_q.put(item, timeout=0.1)
                return
            except queue.Full:
                continue

    def feed(self, delta: str) -> None:
        """Feed a streaming text delta (non-blocking)."""
        if not delta or self._finished or self._vo._stop_event.is_set():
            return
        self._fed_any = True
        self._buf += delta
        self._drain_complete_sentences(flush_all=False)

    def _emit_sentence(self, raw_text: str) -> None:
        cleaned = clean_text_for_speech(raw_text)
        if cleaned:
            self._sentence_q.put(cleaned)

    def _drain_complete_sentences(self, flush_all: bool) -> None:
        while self._buf:
            # Handle fenced code blocks incrementally so code isn't read aloud
            fence_idx = self._buf.find("```")
            if fence_idx != -1:
                before = self._buf[:fence_idx]
                self._buf = self._buf[fence_idx + 3 :]
                if not self._in_code_block:
                    if before.strip():
                        self._emit_sentence(before)
                    self._emit_sentence("I have placed the code output on your screen.")
                    self._in_code_block = True
                else:
                    self._in_code_block = False
                continue

            if self._in_code_block:
                # Keep at most 2 trailing chars in case a closing ``` spans chunks
                if len(self._buf) > 2:
                    self._buf = self._buf[-2:]
                break

            # Look for sentence boundary (.!? followed by whitespace, or newline)
            m = _SENTENCE_SPLIT_RE.search(self._buf)
            if m:
                candidate = self._buf[: m.start()].strip()
                if len(candidate) >= 10 or "\n" in self._buf[m.start() : m.end()]:
                    self._buf = self._buf[m.end() :]
                    if candidate:
                        self._emit_sentence(candidate)
                    continue

            # If a single sentence grows very long without punctuation, break at a clause
            if len(self._buf) >= 140:
                clause = re.search(r"[,;:]\s+", self._buf[70:])
                if clause:
                    cut = 70 + clause.end()
                    part = self._buf[:cut].strip()
                    self._buf = self._buf[cut:]
                    if part:
                        self._emit_sentence(part)
                    continue

            break

        if flush_all and not self._in_code_block and self._buf.strip():
            self._emit_sentence(self._buf.strip())
            self._buf = ""

    def _synth_worker(self) -> None:
        try:
            if self._vo.voice != "piper":
                self._vo.ensure_loaded()
            use_kokoro = self._vo.voice != "piper" and self._vo._kokoro is not None
            voice_name = self._vo.voice if self._vo.voice.startswith("b") else "bm_george"

            while not self._vo._stop_event.is_set():
                try:
                    sentence = self._sentence_q.get(timeout=0.1)
                except queue.Empty:
                    continue
                if sentence is None:
                    break

                if use_kokoro and self._vo._kokoro is not None:
                    try:
                        gen = self._vo._kokoro(
                            sentence,
                            voice=voice_name,
                            speed=config.KOKORO_SPEED,
                            split_pattern=r"(?<=[.!?])\s+|\n+",
                        )
                        for res in gen:
                            if self._vo._stop_event.is_set():
                                break
                            raw_audio = res.audio
                            if raw_audio is None:
                                continue
                            arr = (
                                raw_audio.detach().cpu().numpy().astype(np.float32)
                                if hasattr(raw_audio, "detach")
                                else np.asarray(raw_audio, dtype=np.float32)
                            )
                            if len(arr) > 0:
                                pause = np.zeros(int(24000 * 0.06), dtype=np.float32)
                                self._put_audio((24000, np.concatenate([arr, pause])))
                    except Exception:
                        pass
                elif self._vo._piper is not None:
                    try:
                        for chunk in self._vo._piper.synthesize(sentence, syn_config=self._vo._syn_config):
                            if self._vo._stop_event.is_set():
                                break
                            pcm = chunk.audio_int16_array.astype(np.float32) / 32768.0
                            if len(pcm) > 0:
                                self._put_audio((chunk.sample_rate, pcm))
                    except Exception:
                        pass
                else:
                    self._vo._speak_pyttsx3(sentence)
        finally:
            try:
                self._audio_q.put_nowait(None)
            except queue.Full:
                pass

    def _play_worker(self) -> None:
        stream: Optional[sd.OutputStream] = None
        current_sr: Optional[int] = None
        try:
            while not self._vo._stop_event.is_set():
                try:
                    item = self._audio_q.get(timeout=0.1)
                except queue.Empty:
                    if not self._synth_thread.is_alive():
                        break
                    continue
                if item is None:
                    break
                sr, arr = item
                if stream is None or current_sr != sr:
                    if stream is not None:
                        stream.stop()
                        stream.close()
                    stream = sd.OutputStream(samplerate=sr, channels=1, dtype="float32")
                    stream.start()
                    current_sr = sr
                if not self._started_audio:
                    self._started_audio = True
                    if self._on_start:
                        self._on_start()
                self._vo._play_float_audio(stream, arr, sr, self._on_level, on_spectrum=self._on_spectrum)
        finally:
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

    def finish(self, fallback_text: Optional[str] = None) -> None:
        """Flush remaining text, optionally speak fallback_text if nothing was streamed, and wait."""
        if self._finished:
            return
        self._finished = True
        try:
            if not self._fed_any and fallback_text:
                self._buf = fallback_text
            self._drain_complete_sentences(flush_all=True)
            self._sentence_q.put(None)
            self._synth_thread.join()
            self._play_thread.join()
        finally:
            self._vo._is_speaking = False
            if self._on_level:
                self._on_level(0.0)
            if self._on_spectrum:
                self._on_spectrum([0.0] * 24)
            self._vo._speaking_lock.release()


class SpeechInput:
    """WASAPI mic capture + Silero VAD + hybrid OpenWakeWord/Whisper wake + Faster-Whisper STT."""

    def __init__(self) -> None:
        self._whisper = None
        self._oww = None
        self._vad = None
        self._wake_model_key: Optional[str] = None
        self._load_lock = threading.Lock()
        self._mic_lock = threading.Lock()
        self.device_idx, self.native_sr, self.native_ch, self.device_label = _pick_input_config()

    def ensure_loaded(self) -> None:
        with self._load_lock:
            if self._whisper is None:
                from faster_whisper import WhisperModel

                # Register CUDA/cuDNN DLL directories without importing torch
                _configure_cuda_dll_paths()

                # Try configured device first (with encode probe for CUDA), then fall back to CPU int8
                candidates: list[tuple[str, str, bool]] = [
                    (config.WHISPER_DEVICE, config.WHISPER_COMPUTE_TYPE, True),
                ]
                if config.WHISPER_DEVICE != "cpu":
                    candidates.append(("cpu", "int8", True))
                candidates.append((config.WHISPER_DEVICE, config.WHISPER_COMPUTE_TYPE, False))
                if config.WHISPER_DEVICE != "cpu":
                    candidates.append(("cpu", "int8", False))

                last_err: Optional[Exception] = None
                for dev, ctype, local_only in candidates:
                    try:
                        model = WhisperModel(
                            config.WHISPER_MODEL,
                            device=dev,
                            compute_type=ctype,
                            cpu_threads=config.WHISPER_CPU_THREADS,
                            num_workers=config.WHISPER_NUM_WORKERS,
                            download_root=str(config.WHISPER_CACHE),
                            local_files_only=local_only,
                        )
                        if dev == "cuda":
                            # Verify CUDA runtime DLLs (cublas64_12 / cudnn) actually work
                            segs, _ = model.transcribe(np.zeros(1600, dtype=np.float32), language="en", beam_size=1)
                            list(segs)
                        self._whisper = model
                        self._whisper_device = dev
                        break
                    except Exception as exc:
                        last_err = exc
                        self._whisper = None
                if self._whisper is None and last_err is not None:
                    raise last_err

            if self._oww is None or self._vad is None:
                import openwakeword
                from openwakeword.model import Model
                from openwakeword.vad import VAD

                models_dir = os.path.join(os.path.dirname(openwakeword.__file__), "resources", "models")
                jarvis_onnx = os.path.join(models_dir, "hey_jarvis_v0.1.onnx")
                if os.path.exists(jarvis_onnx):
                    self._oww = Model(wakeword_models=[jarvis_onnx], inference_framework="onnx")
                else:
                    self._oww = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
                self._wake_model_key = next(iter(self._oww.models.keys()))
                self._vad = VAD()

    def get_status(self) -> dict[str, Any]:
        """Return lightweight STT/wake-word status without triggering model loads."""
        return {
            "whisper_loaded": self._whisper is not None,
            "whisper_model": config.WHISPER_MODEL,
            "whisper_device": getattr(self, "_whisper_device", config.WHISPER_DEVICE),
            "oww_loaded": self._oww is not None,
            "vad_loaded": self._vad is not None,
            "mic_device": self.device_label,
        }

    def _read_16k_frame(self, stream: sd.InputStream, native_chunk: int) -> np.ndarray:
        raw, _ = stream.read(native_chunk)
        mono = raw.mean(axis=1) if raw.shape[1] > 1 else raw[:, 0]
        return _resample_to_16k(mono.astype(np.float32, copy=False), self.native_sr)

    def wait_for_wakeword(
        self,
        stop_event: threading.Event,
        trigger_event: threading.Event,
        pause_event: threading.Event,
        on_level: Optional[Callable[[float], None]] = None,
        on_debug: Optional[Callable[[str], None]] = None,
    ) -> tuple[str, Optional[str]]:
        """
        Listen until wake word or manual trigger fires.
        Returns:
          ("wake", None)       - wake phrase detected; proceed to record_utterance()
          ("command", text)    - one-breath "Hey Jarvis, <cmd>" captured directly
          ("manual", None)     - HUD/Enter push-to-talk triggered
          ("stop", None)       - shutdown requested
        """
        self.ensure_loaded()
        assert self._oww is not None and self._vad is not None and self._wake_model_key is not None

        native_chunk = max(1, int(round(config.WAKE_CHUNK_SAMPLES * self.native_sr / config.SAMPLE_RATE)))
        agc = _AdaptiveGain()

        while not stop_event.is_set():
            if trigger_event.is_set():
                trigger_event.clear()
                return "manual", None

            if pause_event.is_set():
                time.sleep(0.08)
                continue

            self._oww.reset()
            self._vad.reset_states()

            pre_roll = collections.deque(maxlen=7)  # ~560 ms pre-roll
            vad_history = collections.deque(maxlen=6)
            speech_frames: list[np.ndarray] = []
            speech_active = False
            speech_chunks = 0
            silence_chunks = 0

            if not self._mic_lock.acquire(blocking=False):
                time.sleep(0.08)
                continue
            try:
                with sd.InputStream(
                    device=self.device_idx,
                    samplerate=self.native_sr,
                    channels=self.native_ch,
                    dtype="float32",
                    blocksize=native_chunk,
                ) as stream:
                    while not stop_event.is_set() and not pause_event.is_set():
                        if trigger_event.is_set():
                            trigger_event.clear()
                            return "manual", None

                        frame_f32 = self._read_16k_frame(stream, native_chunk)
                        rms = float(np.sqrt(np.mean(frame_f32 * frame_f32)))
                        if on_level:
                            on_level(min(1.0, rms * 8.0))

                        pcm_i16 = agc.process_to_int16(frame_f32)
                        # Silero VAD works on multiples of 640 samples (1280 = 2 * 640)
                        vad_n = (len(pcm_i16) // 640) * 640
                        vad_prob = float(self._vad.predict(pcm_i16[:vad_n], frame_size=640)) if vad_n >= 640 else 0.0
                        vad_history.append(vad_prob)

                        # Pad/trim to exact 1280 samples for OpenWakeWord
                        oww_pcm = pcm_i16[:1280] if len(pcm_i16) >= 1280 else np.pad(pcm_i16, (0, 1280 - len(pcm_i16)))
                        scores = self._oww.predict(oww_pcm)
                        oww_score = float(scores.get(self._wake_model_key, 0.0))

                        # Path 1: Fast OpenWakeWord trigger (gated by recent voice activity to prevent false fan triggers)
                        if oww_score >= config.WAKEWORD_THRESHOLD and max(vad_history) >= 0.22:
                            self._oww.reset()
                            if on_debug:
                                on_debug(f"Wake word triggered (oww={oww_score:.2f}, vad={max(vad_history):.2f})")
                            if on_level:
                                on_level(0.0)
                            return "wake", None

                        # Path 2: Silero-VAD segment capture -> Whisper fallback wake check
                        is_voice = vad_prob >= config.VAD_SPEECH_THRESHOLD and rms >= config.MIN_SPEECH_RMS
                        if not speech_active:
                            pre_roll.append(frame_f32)
                            if is_voice:
                                speech_active = True
                                speech_frames = list(pre_roll)
                                speech_chunks = 1
                                silence_chunks = 0
                        else:
                            speech_frames.append(frame_f32)
                            if is_voice:
                                speech_chunks += 1
                                silence_chunks = 0
                            else:
                                silence_chunks += 1

                            # End of idle utterance (after >= 0.72s silence or max 6.5s) -> check if it started with "Hey Jarvis"
                            if (silence_chunks >= 9) or len(speech_frames) >= 82:
                                segment = np.concatenate(speech_frames)
                                speech_active = False
                                speech_frames = []
                                min_speech = speech_chunks >= 4  # at least ~320 ms voiced speech
                                speech_chunks = 0
                                silence_chunks = 0

                                if min_speech:
                                    text = self.transcribe(segment)
                                    if on_debug and text:
                                        on_debug(f"Heard: {text!r} (oww={oww_score:.2f})")
                                    match = WAKE_PHRASE_RE.match(text)
                                    if match:
                                        trailing = match.group(1).strip()
                                        if on_level:
                                            on_level(0.0)
                                        if len(trailing) >= 3:
                                            return "command", trailing
                                        return "wake", None
            except Exception as exc:
                if on_debug:
                    on_debug(f"Mic stream error (retrying): {exc}")
                if on_level:
                    on_level(0.0)
                time.sleep(1.0)
            finally:
                self._mic_lock.release()

        return "stop", None

    def wait_for_barge_in(
        self,
        is_active: Callable[[], bool],
    ) -> Optional[str]:
        """
        Monitor mic while Jarvis is speaking to support hands-free barge-in.
        Returns:
          "wake" - user said 'Hey Jarvis' (stop speaking & listen for command)
          "stop" - user said 'Stop' / 'Silence' / 'Quiet' (stop speaking only)
          None   - speech finished naturally
        """
        if self._oww is None or self._vad is None or self._wake_model_key is None:
            return None

        native_chunk = max(1, int(round(config.WAKE_CHUNK_SAMPLES * self.native_sr / config.SAMPLE_RATE)))
        agc = _AdaptiveGain()
        self._oww.reset()
        self._vad.reset_states()

        vad_history = collections.deque(maxlen=6)
        pre_roll = collections.deque(maxlen=4)
        speech_frames: list[np.ndarray] = []
        speech_active = False
        speech_chunks = 0
        silence_chunks = 0
        barge_oww_thresh = max(0.30, config.WAKEWORD_THRESHOLD + 0.08)
        stop_words = {"stop", "quiet", "shut up", "silence", "stop speaking", "cancel", "jarvis stop"}

        try:
            if not self._mic_lock.acquire(timeout=0.5):
                return None
            try:
                with sd.InputStream(
                    device=self.device_idx,
                    samplerate=self.native_sr,
                    channels=self.native_ch,
                    dtype="float32",
                    blocksize=native_chunk,
                ) as stream:
                    while is_active():
                        frame_f32 = self._read_16k_frame(stream, native_chunk)
                        rms = float(np.sqrt(np.mean(frame_f32 * frame_f32)))
                        pcm_i16 = agc.process_to_int16(frame_f32)
                        vad_n = (len(pcm_i16) // 640) * 640
                        vad_prob = float(self._vad.predict(pcm_i16[:vad_n], frame_size=640)) if vad_n >= 640 else 0.0
                        vad_history.append(vad_prob)

                        oww_pcm = pcm_i16[:1280] if len(pcm_i16) >= 1280 else np.pad(pcm_i16, (0, 1280 - len(pcm_i16)))
                        scores = self._oww.predict(oww_pcm)
                        oww_score = float(scores.get(self._wake_model_key, 0.0))

                        if oww_score >= barge_oww_thresh and max(vad_history) >= 0.25:
                            self._oww.reset()
                            return "wake"

                        # Higher energy gate so speaker echo doesn't trigger short-word stop check
                        is_loud_voice = vad_prob >= 0.50 and rms >= max(0.018, config.MIN_SPEECH_RMS * 4.0)
                        if not speech_active:
                            pre_roll.append(frame_f32)
                            if is_loud_voice:
                                speech_active = True
                                speech_frames = list(pre_roll)
                                speech_chunks = 1
                                silence_chunks = 0
                        else:
                            speech_frames.append(frame_f32)
                            if is_loud_voice:
                                speech_chunks += 1
                                silence_chunks = 0
                            else:
                                silence_chunks += 1

                            if (silence_chunks >= 5 or len(speech_frames) >= 24) and speech_chunks >= 2:
                                segment = np.concatenate(speech_frames)
                                speech_active = False
                                speech_frames = []
                                speech_chunks = 0
                                silence_chunks = 0
                                text = self.transcribe(segment).lower().strip(" .,!?")
                                if text in stop_words:
                                    return "stop"
                                if WAKE_PHRASE_RE.match(text):
                                    return "wake"
            finally:
                self._mic_lock.release()
        except Exception:
            return None
        return None

    def record_utterance(
        self,
        stop_event: threading.Event,
        on_level: Optional[Callable[[float], None]] = None,
        max_seconds: float = config.MAX_RECORD_SECONDS,
        initial_wait_seconds: float = 5.5,
    ) -> Optional[np.ndarray]:
        """Record a spoken command using Silero VAD + RMS energy for crisp endpoints."""
        self.ensure_loaded()
        assert self._vad is not None
        self._vad.reset_states()

        chunk_16k = 1280  # 80 ms frames -> exact 2x640 Silero VAD frames
        chunk_sec = chunk_16k / config.SAMPLE_RATE
        native_chunk = max(1, int(round(chunk_16k * self.native_sr / config.SAMPLE_RATE)))

        pre_roll = collections.deque(maxlen=7)  # ~560 ms pre-roll
        recorded: list[np.ndarray] = []
        agc = _AdaptiveGain()

        speech_started = False
        voiced_frames = 0
        silence_elapsed = 0.0
        elapsed = 0.0

        with self._mic_lock, sd.InputStream(
            device=self.device_idx,
            samplerate=self.native_sr,
            channels=self.native_ch,
            dtype="float32",
            blocksize=native_chunk,
        ) as stream:
            while elapsed < max_seconds and not stop_event.is_set():
                frame_f32 = self._read_16k_frame(stream, native_chunk)
                rms = float(np.sqrt(np.mean(frame_f32 * frame_f32)))
                if on_level:
                    on_level(min(1.0, rms * 8.0))

                pcm_i16 = agc.process_to_int16(frame_f32)
                vad_n = (len(pcm_i16) // 640) * 640
                vad_prob = float(self._vad.predict(pcm_i16[:vad_n], frame_size=640)) if vad_n >= 640 else 0.0
                is_voice = vad_prob >= 0.35 or rms >= 0.015

                if not speech_started:
                    pre_roll.append(frame_f32)
                    if vad_prob >= config.VAD_SPEECH_THRESHOLD and rms >= config.MIN_SPEECH_RMS:
                        speech_started = True
                        voiced_frames = 1
                        recorded.extend(pre_roll)
                        silence_elapsed = 0.0
                    elif elapsed >= initial_wait_seconds:
                        break
                else:
                    recorded.append(frame_f32)
                    if is_voice:
                        voiced_frames += 1
                        silence_elapsed = 0.0
                    else:
                        silence_elapsed += chunk_sec
                        if silence_elapsed >= config.SILENCE_STOP_SECONDS:
                            break

                elapsed += chunk_sec

        if on_level:
            on_level(0.0)

        if not recorded or voiced_frames < 3:
            return None
        audio = np.concatenate(recorded)
        if len(audio) < int(config.SAMPLE_RATE * 0.35):
            return None
        return audio

    def _fallback_to_cpu_whisper(self) -> None:
        """Release existing Whisper model and reload on CPU (int8) if GPU inference fails at runtime."""
        import gc
        from faster_whisper import WhisperModel

        with self._load_lock:
            self._whisper = None
            gc.collect()
            for local_only in (True, False):
                try:
                    self._whisper = WhisperModel(
                        config.WHISPER_MODEL,
                        device="cpu",
                        compute_type="int8",
                        cpu_threads=config.WHISPER_CPU_THREADS,
                        num_workers=config.WHISPER_NUM_WORKERS,
                        download_root=str(config.WHISPER_CACHE),
                        local_files_only=local_only,
                    )
                    self._whisper_device = "cpu"
                    return
                except Exception:
                    continue

    def transcribe(self, audio: np.ndarray) -> str:
        """Normalize audio and transcribe 16 kHz float32 audio with Faster-Whisper."""
        self.ensure_loaded()
        assert self._whisper is not None

        norm = _normalize_for_whisper(audio)
        try:
            segments, _ = self._whisper.transcribe(
                norm,
                language="en",
                beam_size=config.WHISPER_BEAM_SIZE,
                best_of=config.WHISPER_BEAM_SIZE,
                vad_filter=False,
                condition_on_previous_text=False,
                initial_prompt="Hey Jarvis. What's the time? Lock the PC. Set a timer. Play my favorite song. Open Chrome, YouTube, VS Code, system status, volume.",
            )
            text = " ".join(seg.text.strip() for seg in segments).strip()
        except Exception:
            if getattr(self, "_whisper_device", "cpu") == "cpu":
                raise
            self._fallback_to_cpu_whisper()
            assert self._whisper is not None
            segments, _ = self._whisper.transcribe(
                norm,
                language="en",
                beam_size=config.WHISPER_BEAM_SIZE,
                best_of=config.WHISPER_BEAM_SIZE,
                vad_filter=False,
                condition_on_previous_text=False,
                initial_prompt="Hey Jarvis. What's the time? Lock the PC. Set a timer. Play my favorite song. Open Chrome, YouTube, VS Code, system status, volume.",
            )
            text = " ".join(seg.text.strip() for seg in segments).strip()

        if text.lower().strip(" .,!?") in WHISPER_HALLUCINATIONS:
            return ""
        return text
