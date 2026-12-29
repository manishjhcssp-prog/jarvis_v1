"""Central configuration for the local J.A.R.V.I.S. assistant."""

import os
from pathlib import Path
import shutil
import sys

IS_FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) if IS_FROZEN else APP_DIR

if IS_FROZEN:
    _local_app_data = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    BASE_DIR = _local_app_data / "JARVIS"
else:
    BASE_DIR = APP_DIR

DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
LOG_FILE = LOGS_DIR / "jarvis.log"
MODELS_DIR = (BUNDLE_DIR / "models") if IS_FROZEN else (BASE_DIR / "models")
CAPTURES_DIR = BASE_DIR / "captures"
STATIC_DIR = (BUNDLE_DIR / "static") if IS_FROZEN else (BASE_DIR / "static")

DATA_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)
CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
if not IS_FROZEN:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)


def migrate_legacy_data(source_dir: Path | None = None) -> list[str]:
    """Non-destructively copy existing data/ files into DATA_DIR without overwriting."""
    copied: list[str] = []
    if not IS_FROZEN and source_dir is None:
        return copied
    src = source_dir if source_dir is not None else (APP_DIR / "data")
    if not src.is_dir():
        return copied
    try:
        if src.resolve() == DATA_DIR.resolve():
            return copied
    except Exception:
        return copied
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if not item.is_file():
            continue
        dest = DATA_DIR / item.name
        if dest.exists():
            continue
        try:
            shutil.copy2(item, dest)
            copied.append(item.name)
        except Exception:
            pass
    return copied

# Antigravity CLI brain
_DEFAULT_AGY = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
AGY_BIN = os.environ.get("JARVIS_AGY_BIN") or shutil.which("agy") or str(_DEFAULT_AGY)
DEFAULT_MODEL = os.environ.get("JARVIS_MODEL", "gemini-4-hydrogen-low")
DEFAULT_EFFORT = os.environ.get("JARVIS_EFFORT", "low")
AGY_TIMEOUT_SECONDS = int(os.environ.get("JARVIS_AGY_TIMEOUT", "90"))
MAX_SESSION_TURNS = int(os.environ.get("JARVIS_MAX_SESSION_TURNS", "8"))
MAX_SESSION_TOKENS = int(os.environ.get("JARVIS_MAX_SESSION_TOKENS", "40000"))

AVAILABLE_MODELS = [
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low · Fastest)"),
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

# Web HUD Server & Dedicated Chrome Profile
HUD_HOST = "127.0.0.1"
HUD_PORT = int(os.environ.get("JARVIS_HUD_PORT", "8766"))
CHROME_PROFILE_DIR = os.environ.get("JARVIS_CHROME_PROFILE", "Profile 14")

# Persistence
MEMORY_FILE = DATA_DIR / "memory.json"
SESSION_FILE = DATA_DIR / "session.json"
VOICE_MODE_FILE = DATA_DIR / "voice_mode.json"

# Voice / Brain Mode: "agy" (default local Whisper + agy + TTS) | "api" (Gemini Live)
DEFAULT_VOICE_MODE = "agy"
GEMINI_LIVE_MODEL = os.environ.get("JARVIS_LIVE_MODEL", "gemini-4-live")
GEMINI_LIVE_FALLBACK_MODEL = os.environ.get("JARVIS_LIVE_FALLBACK_MODEL", "gemini-3.8-live")
GEMINI_LIVE_IDLE_TIMEOUT = float(os.environ.get("JARVIS_LIVE_IDLE_TIMEOUT", "300"))
GEMINI_LIVE_OUT_SAMPLE_RATE = 24000
DEFAULT_LIVE_VOICE = os.environ.get("JARVIS_LIVE_VOICE", "Charon")
AVAILABLE_LIVE_VOICES = [
    ("Charon", "Live: Charon (Deep · Calm)"),
    ("Puck", "Live: Puck (Lively)"),
    ("Kore", "Live: Kore (Clear)"),
    ("Fenrir", "Live: Fenrir (Bold)"),
    ("Aoede", "Live: Aoede (Warm)"),
]
GEMINI_API_KEY_FILE = (
    Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    / "JARVIS"
    / "gemini_api_key.txt"
)


def load_gemini_api_key() -> str:
    """Read Gemini API key from env or %LOCALAPPDATA%\\JARVIS\\gemini_api_key.txt."""
    env_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        if GEMINI_API_KEY_FILE.is_file():
            return GEMINI_API_KEY_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    return ""


def _load_voice_prefs() -> dict:
    try:
        if VOICE_MODE_FILE.is_file():
            import json
            data = json.loads(VOICE_MODE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_voice_prefs(updates: dict) -> None:
    try:
        import json
        VOICE_MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = _load_voice_prefs()
        data.update(updates)
        tmp = VOICE_MODE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, VOICE_MODE_FILE)
    except Exception:
        pass


def load_voice_mode() -> str:
    """Load persisted HUD mode ('agy' or 'api'), defaulting to 'agy'."""
    mode = str(_load_voice_prefs().get("mode", "")).strip().lower()
    return mode if mode in ("agy", "api") else DEFAULT_VOICE_MODE


def save_voice_mode(mode: str) -> None:
    """Persist HUD mode atomically."""
    clean = "api" if str(mode).strip().lower() == "api" else "agy"
    _save_voice_prefs({"mode": clean})


def load_live_voice() -> str:
    """Load persisted Gemini Live voice name."""
    v = str(_load_voice_prefs().get("live_voice", "")).strip()
    valid = {item[0] for item in AVAILABLE_LIVE_VOICES}
    return v if v in valid else DEFAULT_LIVE_VOICE


def save_live_voice(voice_name: str) -> None:
    """Persist Gemini Live voice name atomically."""
    valid = {item[0] for item in AVAILABLE_LIVE_VOICES}
    clean = voice_name if voice_name in valid else DEFAULT_LIVE_VOICE
    _save_voice_prefs({"live_voice": clean})


def load_live_audio_output() -> str:
    """Load Live audio output mode: 'headphones' (full-duplex) or 'speakers' (echo-guarded)."""
    v = str(_load_voice_prefs().get("live_audio_output", "")).strip().lower()
    return v if v in ("headphones", "speakers") else "speakers"


def save_live_audio_output(mode: str) -> None:
    """Persist Live audio output mode atomically."""
    clean = "headphones" if str(mode).strip().lower() == "headphones" else "speakers"
    _save_voice_prefs({"live_audio_output": clean})

# Universal UI Control (App Discovery + Windows UIA + Kill Switch)
UI_CONTROL_ENABLED = os.environ.get("JARVIS_UI_CONTROL", "1").strip().lower() not in {"0", "false", "no", "off"}
UI_MAX_ACTIONS_PER_TURN = int(os.environ.get("JARVIS_UI_MAX_ACTIONS", "25"))
UI_MAX_SECONDS_PER_TURN = float(os.environ.get("JARVIS_UI_MAX_SECONDS", "240"))
UI_MIN_ACTION_INTERVAL = float(os.environ.get("JARVIS_UI_MIN_INTERVAL", "0.15"))
UI_ACTION_LOG_FILE = DATA_DIR / "ui_actions.jsonl"
UI_STATE_FILE = DATA_DIR / "ui_control_state.json"
SPOTIFY_CACHE_FILE = DATA_DIR / "spotify_token.json"
VSCODE_ALLOWED_ROOTS = [
    BASE_DIR,
    Path.home() / "Documents",
    Path.home() / "Desktop",
]
