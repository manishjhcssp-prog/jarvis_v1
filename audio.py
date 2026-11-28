"""Audio pipeline for J.A.R.V.I.S.: wake-word, VAD speech capture, Whisper STT, and Piper TTS."""

from __future__ import annotations

import collections
import os
import re
import threading
import time
from typing import Callable, Optional

import numpy as np
import sounddevice as sd

import config


def _cosine_tone(freq_hz: float, duration_s: float, sample_rate: int = 24000, amp: float = 0.14) -> np.ndarray:
    t = np.linspace(0, duration_s, int(sample_rate * duration_s), endpoint=False, dtype=np.float32)
    env = 0.5 * (1.0 - np.cos(2.0 * np.pi * t / duration_s))
    return (amp * env * np.sin(2.0 * np.pi * freq_hz * t)).astype(np.float32)


def play_chime(kind: str = "wake") -> None:
    """Play a subtle synthesized sci-fi feedback tone."""
    sr = 24000
    try:
        if kind == "wake":
            audio = np.concatenate([_cosine_tone(587.33, 0.075, sr, 0.14), _cosine_tone(880.0, 0.11, sr, 0.15)])
        elif kind == "done":
            audio = np.concatenate([_cosine_tone(783.99, 0.06, sr, 0.10), _cosine_tone(659.25, 0.09, sr, 0.10)])
        elif kind == "error":
            audio = np.concatenate([_cosine_tone(329.63, 0.09, sr, 0.14), _cosine_tone(246.94, 0.13, sr, 0.14)])
        else:
            audio = _cosine_tone(660.0, 0.08, sr, 0.10)
        sd.play(audio, samplerate=sr, blocking=True)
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


class VoiceOutput:
    """Interruptible offline neural TTS using Piper (with SAPI5 pyttsx3 fallback)."""

    def __init__(self) -> None:
        self._piper = None
        self._syn_config = None
        self._stop_event = threading.Event()
        self._speaking_lock = threading.Lock()
        self._is_speaking = False
        self._load_piper()

    def _load_piper(self) -> None:
        if not config.PIPER_VOICE_PATH.exists():
            try:
                import subprocess, sys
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
    ) -> None:
        """Speak text aloud cleanly; can be interrupted via stop()."""
        spoken = clean_text_for_speech(text)
        if not spoken:
            return

        with self._speaking_lock:
            self._stop_event.clear()
            self._is_speaking = True
            try:
                if self._piper is not None:
                    self._speak_piper(spoken, on_level=on_level)
                else:
                    self._speak_pyttsx3(spoken)
            finally:
                self._is_speaking = False
                if on_level:
                    on_level(0.0)

    def _speak_piper(self, text: str, on_level: Optional[Callable[[float], None]] = None) -> None:
        sample_rate = None
        arrays = []
        for chunk in self._piper.synthesize(text, syn_config=self._syn_config):
            if self._stop_event.is_set():
                return
            sample_rate = chunk.sample_rate
            pcm = chunk.audio_int16_array.astype(np.float32) / 32768.0
            arrays.append(pcm)

        if not arrays or sample_rate is None:
            return

        audio = np.concatenate(arrays)
        block_size = int(sample_rate * 0.04)  # 40 ms streaming blocks for fast interrupt
        idx = 0
        with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32") as stream:
            while idx < len(audio) and not self._stop_event.is_set():
                block = audio[idx : idx + block_size]
                if on_level:
                    rms = float(np.sqrt(np.mean(block * block))) if len(block) else 0.0
                    on_level(min(1.0, rms * 6.0))
                stream.write(block.reshape(-1, 1))
                idx += block_size

    def _speak_pyttsx3(self, text: str) -> None:
        try:
            import pyttsx3

            engine = pyttsx3.init()
            engine.setProperty("rate", 185)
            engine.say(text)
            engine.runAndWait()
        except Exception:
            pass


class SpeechInput:
    """Wake-word listener (OpenWakeWord) + VAD recorder + Whisper STT."""

    def __init__(self) -> None:
        self._whisper = None
        self._oww = None
        self._wake_model_key: Optional[str] = None
        self._load_lock = threading.Lock()

    def ensure_loaded(self) -> None:
        with self._load_lock:
            if self._whisper is None:
                from faster_whisper import WhisperModel

                local_only = config.WHISPER_CACHE.exists()
                try:
                    self._whisper = WhisperModel(
                        config.WHISPER_MODEL,
                        device="cpu",
                        compute_type="int8",
                        download_root=str(config.WHISPER_CACHE),
                        local_files_only=local_only,
                    )
                except Exception:
                    self._whisper = WhisperModel(
                        config.WHISPER_MODEL,
                        device="cpu",
                        compute_type="int8",
                        download_root=str(config.WHISPER_CACHE),
                    )

            if self._oww is None:
                import openwakeword
                from openwakeword.model import Model

                models_dir = os.path.join(os.path.dirname(openwakeword.__file__), "resources", "models")
                jarvis_onnx = os.path.join(models_dir, "hey_jarvis_v0.1.onnx")
                if os.path.exists(jarvis_onnx):
                    self._oww = Model(wakeword_models=[jarvis_onnx], inference_framework="onnx")
                else:
                    self._oww = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
                self._wake_model_key = next(iter(self._oww.models.keys()))

    def wait_for_wakeword(
        self,
        stop_event: threading.Event,
        trigger_event: threading.Event,
        pause_event: threading.Event,
        on_level: Optional[Callable[[float], None]] = None,
    ) -> str:
        """Block until wake word is heard ('wake'), manual trigger fires ('manual'), or stop ('stop')."""
        self.ensure_loaded()
        assert self._oww is not None and self._wake_model_key is not None
        self._oww.reset()

        while not stop_event.is_set():
            if trigger_event.is_set():
                trigger_event.clear()
                return "manual"

            if pause_event.is_set():
                time.sleep(0.08)
                continue

            triggered = False
            with sd.InputStream(
                samplerate=config.SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=config.WAKE_CHUNK_SAMPLES,
            ) as stream:
                while not stop_event.is_set() and not pause_event.is_set():
                    if trigger_event.is_set():
                        trigger_event.clear()
                        return "manual"

                    chunk, _ = stream.read(config.WAKE_CHUNK_SAMPLES)
                    pcm = chunk[:, 0]
                    if on_level:
                        rms = float(np.sqrt(np.mean((pcm.astype(np.float32) / 32768.0) ** 2)))
                        on_level(min(1.0, rms * 10.0))

                    scores = self._oww.predict(pcm)
                    score = float(scores.get(self._wake_model_key, 0.0))
                    if score >= config.WAKEWORD_THRESHOLD:
                        self._oww.reset()
                        triggered = True
                        break

            if triggered:
                if on_level:
                    on_level(0.0)
                return "wake"

        return "stop"

    def record_utterance(
        self,
        stop_event: threading.Event,
        on_level: Optional[Callable[[float], None]] = None,
        max_seconds: float = config.MAX_RECORD_SECONDS,
        initial_wait_seconds: float = 4.5,
    ) -> Optional[np.ndarray]:
        """Record a single spoken command with automatic end-of-speech detection."""
        chunk_samples = 512  # 32 ms at 16 kHz
        chunk_sec = chunk_samples / config.SAMPLE_RATE
        pre_roll = collections.deque(maxlen=int(0.35 / chunk_sec))
        recorded: list[np.ndarray] = []

        # Calibrate ambient noise briefly (180 ms)
        noise_samples = []
        speech_started = False
        silence_elapsed = 0.0
        elapsed = 0.0

        with sd.InputStream(
            samplerate=config.SAMPLE_RATE,
            channels=1,
            dtype="float32",
            blocksize=chunk_samples,
        ) as stream:
            while elapsed < max_seconds and not stop_event.is_set():
                data, _ = stream.read(chunk_samples)
                frame = data[:, 0].copy()
                rms = float(np.sqrt(np.mean(frame * frame)))
                if on_level:
                    on_level(min(1.0, rms * 12.0))

                if elapsed < 0.18:
                    noise_samples.append(rms)
                    pre_roll.append(frame)
                    elapsed += chunk_sec
                    continue

                ambient = float(np.median(noise_samples)) if noise_samples else 0.005
                threshold = max(config.MIN_SPEECH_RMS, ambient * 2.4)

                if not speech_started:
                    pre_roll.append(frame)
                    if rms >= threshold:
                        speech_started = True
                        recorded.extend(pre_roll)
                        silence_elapsed = 0.0
                    elif elapsed >= initial_wait_seconds:
                        break
                else:
                    recorded.append(frame)
                    if rms >= threshold * 0.75:
                        silence_elapsed = 0.0
                    else:
                        silence_elapsed += chunk_sec
                        if silence_elapsed >= config.SILENCE_STOP_SECONDS:
                            break

                elapsed += chunk_sec

        if on_level:
            on_level(0.0)

        if not recorded:
            return None
        audio = np.concatenate(recorded)
        if len(audio) < int(config.SAMPLE_RATE * 0.35):
            return None
        return audio

    def transcribe(self, audio: np.ndarray) -> str:
        """Transcribe 16 kHz float32 audio into English text."""
        self.ensure_loaded()
        assert self._whisper is not None
        segments, _ = self._whisper.transcribe(
            audio,
            language="en",
            beam_size=1,
            vad_filter=True,
        )
        return " ".join(seg.text.strip() for seg in segments).strip()
