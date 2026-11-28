# J.A.R.V.I.S. — Local AI Assistant (Antigravity CLI + Browsentic)

A local, voice-controlled desktop J.A.R.V.I.S. assistant built on top of your installed **Antigravity CLI (`agy`)**, **Browsentic Chrome MCP**, offline **OpenWakeWord (`Hey Jarvis`)**, offline **Faster-Whisper STT**, and offline **Piper British neural TTS**.

## Architecture
- **Ears (`audio.py`)**: Always-on offline `"Hey Jarvis"` wake-word detection (`openwakeword`) + automatic speech capture + local `faster-whisper` (`tiny`) transcription.
- **Brain (`brain.py`)**:
  - **Instant Local Fast-Path (<50 ms, 0 tokens)**: Time, date, volume up/down/mute/set, media play/pause/next/prev, CPU/RAM/battery status, interrupt speech, and session reset.
  - **Antigravity CLI (`agy.exe`)**: Complex reasoning, multi-step tasks, coding, web/Chrome automation, and persistent multi-turn memory (`--conversation`).
- **Hands & Eyes (`jarvis_mcp.py` + `browsentic`)**:
  - `jarvis_pc` MCP server gives Antigravity control over Windows apps, windows, volume, media, clipboard, desktop screenshots, and persistent personal memory (`data/memory.json`).
  - `browsentic` MCP server gives Antigravity live control over your open Google Chrome tabs.
- **Mouth (`audio.py`)**: Interruptible offline British neural voice (`models/en_GB-alan-medium.onnx` via `piper-tts`) with Windows SAPI5 fallback.
- **HUD (`hud_server.py` + `static/index.html`)**: Live Arc-Reactor interface at `http://127.0.0.1:8766` with audio orb visualizer, streaming responses, model switcher, and push-to-talk.

## Quick Start
Double-click **`start_jarvis.bat`** or run from PowerShell:
```powershell
cd C:\Users\manis\.gemini\antigravity\scratch\jarvis
python jarvis.py --open-hud
```

### Useful Launch Flags
- `python jarvis.py --open-hud` — Full voice + Wake Word + opens Stark HUD in browser.
- `python jarvis.py --no-voice` — Text + HUD mode without microphone/TTS.
- `python jarvis.py --once "Check system status"` — Single-shot command test.
- `python jarvis.py --model gemini-4-hydrogen-low` — Start with a specific Antigravity model.

## Voice & Terminal Commands
- Say **"Hey Jarvis"** anytime, wait for the chime, and speak your command.
- Press **Enter** in the terminal (or click the glowing **Arc-Reactor orb** in the HUD) for manual push-to-talk.
- Say **"Stop"**, **"Silence"**, or click **Silence Jarvis** to interrupt Jarvis mid-sentence.
- Terminal shortcuts: `reset` (fresh conversation), `wake off` / `wake on`, `quit`.
