"""Central configuration for the local J.A.R.V.I.S. assistant."""

import os
from pathlib import Path
import shutil

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
MODELS_DIR = BASE_DIR / "models"
CAPTURES_DIR = BASE_DIR / "captures"
STATIC_DIR = BASE_DIR / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
MODELS_DIR.mkdir(parents=True, exist_ok=True)
CAPTURES_DIR.mkdir(parents=True, exist_ok=True)

# Antigravity CLI brain
_DEFAULT_AGY = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
AGY_BIN = os.environ.get("JARVIS_AGY_BIN") or shutil.which("agy") or str(_DEFAULT_AGY)
DEFAULT_MODEL = os.environ.get("JARVIS_MODEL", "gemini-3.8-flash-low")
DEFAULT_EFFORT = os.environ.get("JARVIS_EFFORT", "low")
AGY_TIMEOUT_SECONDS = int(os.environ.get("JARVIS_AGY_TIMEOUT", "180"))
MAX_SESSION_TURNS = int(os.environ.get("JARVIS_MAX_SESSION_TURNS", "8"))
MAX_SESSION_TOKENS = int(os.environ.get("JARVIS_MAX_SESSION_TOKENS", "40000"))

AVAILABLE_MODELS = [
    ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low · Fastest)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
]

# Speech-to-Text (faster-whisper)
WHISPER_MODEL = os.environ.get("JARVIS_WHISPER_MODEL", "small.en")
WHISPER_DEVICE = os.environ.get("JARVIS_WHISPER_DEVICE", "cuda")
WHISPER_COMPUTE_TYPE = os.environ.get("JARVIS_WHISPER_COMPUTE", "float16")
WHISPER_CPU_THREADS = int(os.environ.get("JARVIS_WHISPER_CPU_THREADS", "4"))
WHISPER_NUM_WORKERS = int(os.environ.get("JARVIS_WHISPER_WORKERS", "2"))
WHISPER_BEAM_SIZE = int(os.environ.get("JARVIS_WHISPER_BEAM", "2"))
WHISPER_CACHE = Path.home() / ".cache" / "whisper"

# Text-to-Speech (Kokoro-82M natural neural voices + Piper ultra-fast fallback)
DEFAULT_VOICE = os.environ.get("JARVIS_VOICE", "bm_george")
KOKORO_REPO = os.environ.get("JARVIS_KOKORO_REPO", "hexgrad/Kokoro-82M")
KOKORO_SPEED = float(os.environ.get("JARVIS_KOKORO_SPEED", "1.02"))
PIPER_VOICE_PATH = MODELS_DIR / "en_GB-alan-medium.onnx"
TTS_LENGTH_SCALE = 0.94  # slightly brisker than 1.0 for crisp Jarvis cadence

AVAILABLE_VOICES = [
    ("bm_george", "Voice: George (British · Natural)"),
    ("bm_daniel", "Voice: Daniel (British · Crisp)"),
    ("bm_lewis", "Voice: Lewis (British · Warm)"),
    ("piper", "Voice: Alan (Piper · Ultra-Fast)"),
]

# Audio & Wake Word
SAMPLE_RATE = 16000
WAKE_CHUNK_SAMPLES = 1280  # 80 ms frames required by OpenWakeWord (2 * 640 for Silero VAD)
WAKEWORD_THRESHOLD = float(os.environ.get("JARVIS_WAKE_THRESHOLD", "0.22"))
VAD_SPEECH_THRESHOLD = float(os.environ.get("JARVIS_VAD_THRESHOLD", "0.42"))
SILENCE_STOP_SECONDS = float(os.environ.get("JARVIS_SILENCE_STOP", "0.85"))
MAX_RECORD_SECONDS = 20.0
MIN_SPEECH_RMS = 0.0025

# Web HUD Server
HUD_HOST = "127.0.0.1"
HUD_PORT = int(os.environ.get("JARVIS_HUD_PORT", "8766"))

# Persistence
MEMORY_FILE = DATA_DIR / "memory.json"
SESSION_FILE = DATA_DIR / "session.json"
