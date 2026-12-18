# J.A.R.V.I.S. (`jarvis_v1`)

Local Windows 11 AI assistant powered by **Antigravity CLI (`agy`)**, **Faster-Whisper** (CUDA with automatic CPU fallback), **Kokoro / Piper** British neural TTS, **OpenWakeWord + Silero VAD**, a **60 FPS WebSocket HUD**, **Windows UI Automation + Win32 `SendInput` desktop control**, and **Browsentic** Chrome isolation.

---

## One-Prompt Setup (Ready to Use in One Shot)

Paste **this single prompt** into Antigravity on any Windows 11 PC to install everything—Python packages, Browsentic, dedicated Chrome profile, MCP config, and launch Jarvis ready to use:

````text
Set up J.A.R.V.I.S. (https://github.com/manishjhcssp-prog/jarvis_v1.git) on my Windows 11 PC from scratch so it is completely ready to use:

1. Check and install missing system prerequisites (using winget where available, or stop and tell me only if manual sign-in is needed):
   - Python 3.11+ (`python --version`)
   - Node.js (`node --version`) and Google Chrome
   - Antigravity CLI (`agy --version` — if not signed in, tell me to run `agy` and sign in)
2. Clone `https://github.com/manishjhcssp-prog/jarvis_v1.git` into `./jarvis_v1` (or pull latest if already cloned) and `cd` into it.
3. Create `.venv` (`python -m venv .venv`), upgrade `pip`, and install all Python packages from `requirements.txt` (`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`).
   - Check `nvidia-smi`: if an NVIDIA CUDA GPU is present, verify `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` work with `faster-whisper`; if no NVIDIA GPU is present, configure `JARVIS_WHISPER_DEVICE=cpu` and `JARVIS_WHISPER_COMPUTE=int8` (or verify CPU fallback).
4. Set up **Browsentic** on this PC:
   - Check if `%USERPROFILE%\.browsentic\cli\dist\cli.js` exists; if it is missing, search for/install Browsentic (`browsentic` CLI + MCP server) or guide me through the exact single install step if it requires a manual extension/login step.
   - Check `%LOCALAPPDATA%\Google\Chrome\User Data\Local State` and create/use a dedicated Jarvis Chrome profile (separate from my personal profile), set `JARVIS_CHROME_PROFILE` if not `Profile 14`, and ensure the Browsentic Chrome extension is installed and enabled in that profile.
5. Run `.\.venv\Scripts\python.exe -c "import jarvis; jarvis._ensure_mcp_config()"` so `.agents/mcp_config.json` points to `.venv\Scripts\python.exe` (`jarvis_pc`) and Node (`browsentic`).
6. Verify the setup:
   - Run `py_compile` on all `.py` files in the repo and `adapters/`.
   - Start `jarvis_mcp.py` over stdio and confirm `tools/list` succeeds with `ui_*`, `desktop_*`, `spotify_*`, `vscode_*`, and game tools.
7. Never commit `data/`, `captures/`, `.env`, or `.agents/mcp_config.json`.
8. Launch Jarvis ready to use with `.\.venv\Scripts\python.exe jarvis.py --open-hud` and confirm the HUD opens.
````

---

## What J.A.R.V.I.S. Can Do

- **Voice & Wake Word:** Always-on `"Hey Jarvis"` detection, Faster-Whisper STT (`small.en`, CUDA `float16` with automatic CPU fallback), Kokoro / Piper British voices, and voice barge-in.
- **Web HUD (`http://127.0.0.1:8766`):** 6-state 60 FPS Arc Reactor visualizer, live UI Action Feed, model/voice/wake-word controls, CLI connection check, **New Session**, **Stop**, **KILL UI**, and **Re-arm UI**.
- **Instant Local Fast-Paths:** Time/date, CPU/RAM/disk/battery status, volume/mute, media keys, timers/reminders, personal memory (`remember` / `recall` / `forget`), app & site launching, power confirmation (`shutdown`/`restart`/`sleep`), and `"stop"` / `"Jarvis stop"` kill-switch trigger.
- **Windows App & Desktop Control (`jarvis_pc` MCP):**
  - `ui_control.py`: `list_installed_apps`, `launch_app`, `get_ui_state`, `ui_click`, `ui_type`, `ui_select`, `ui_scroll`, `ui_hotkey`, `read_window_text`, `screenshot_window`, `close_window_guarded` (Tier 3 HUD approval).
  - `desktop_control.py`: Win32 `SendInput` (`KEYEVENTF_UNICODE`, normalized virtual-screen coords, `ClipCursor` 1×1 click pinning, `PER_MONITOR_AWARE_V2`, user-takeover guard), `desktop_show_numbers` + `desktop_click_number`, `desktop_click`, `desktop_drag`, `desktop_scroll`, `desktop_type`, `desktop_press_keys`, `desktop_screen_info`, `desktop_halt`.
- **Dedicated App Adapters (`adapters/`):**
  - **Spotify** (`spotify.py`): search/play, pause, resume, next, previous, queue, volume, now playing, devices.
  - **VS Code** (`vscode.py`): `vscode_open`, `vscode_goto` (restricted to allowed workspace/Documents/Desktop roots).
  - **Games** (`games.py`): `launch_game_launcher`, `launch_game`, `close_game_launcher`.
- **Isolated Chrome Control (`browsentic` MCP):** Runs in a dedicated Chrome profile (`Profile 14` by default, kept running on Jarvis startup) separate from personal browsing.

---

## Manual Installation (Windows 11)

### Prerequisites
- **Windows 11** with **Python 3.11+**
- **Antigravity CLI (`agy`)** installed and authenticated (run `agy` once in a terminal to sign in)
- **Google Chrome** (with a dedicated Jarvis profile, e.g. `Profile 14`) + **Node.js**
- **Browsentic** installed on the PC (`%USERPROFILE%\.browsentic\cli\dist\cli.js`) with the Browsentic Chrome extension enabled in the dedicated Jarvis Chrome profile (required for browser automation via `browsentic` MCP)
- *(Optional)* **NVIDIA GPU** with CUDA support for Faster-Whisper (`nvidia-cublas-cu12`, `nvidia-cudnn-cu12` are included in `requirements.txt`)

### Setup Steps
```powershell
git clone https://github.com/manishjhcssp-prog/jarvis_v1.git
cd jarvis_v1

python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### Run J.A.R.V.I.S.
```powershell
# Full mode (Voice + HUD opened in Chrome app window)
python jarvis.py --open-hud

# Text/HUD mode without microphone or TTS
python jarvis.py --no-voice --open-hud

# Console-only single command
python jarvis.py --no-voice --no-hud --once "system status"
```

### CLI Flags
- `--open-hud`: Open the HUD automatically in a Chrome app-mode window.
- `--no-voice`: Disable microphone wake-word and TTS output.
- `--no-hud`: Disable the local WebSocket HUD server.
- `--model <id>`: Override the default Antigravity model.
- `--voice <id>`: Override the TTS voice (`bm_george`, `bm_daniel`, `bm_lewis`, `piper`).
- `--once "<command>"`: Run one command non-interactively and exit.

---

## Configuration (Environment Variables)

| Variable | Default | Purpose |
| --- | --- | --- |
| `JARVIS_MODEL` | `gemini-4-hydrogen-low` | Default Antigravity CLI model |
| `JARVIS_WHISPER_MODEL` | `small.en` | Faster-Whisper model (`tiny.en`, `small.en`, etc.) |
| `JARVIS_WHISPER_DEVICE` | `cuda` | `cuda` or `cpu` |
| `JARVIS_WHISPER_COMPUTE` | `float16` | `float16` (CUDA) or `int8` (CPU) |
| `JARVIS_VOICE` | `bm_george` | Default TTS voice |
| `JARVIS_CHROME_PROFILE` | `Profile 14` | Dedicated Chrome profile for Browsentic |
| `JARVIS_HUD_PORT` | `8766` | Local HUD port (`127.0.0.1`) |
| `JARVIS_UI_CONTROL` | `1` | Enable/disable `ui_*` & `desktop_*` control (`0` to disable) |
| `JARVIS_AGY_TIMEOUT` | `90` | Idle timeout (seconds) for `agy` stream frames |
| `JARVIS_UI_MAX_SECONDS` | `240` | Max UI automation time (seconds) per turn |

---

## Security & Privacy Notes

- `agy` runs with `"toolPermission": "request-review"`, allowing only `mcp(jarvis_pc/*)` and `mcp(browsentic/*)` while denying raw shell (`command(*)`), file writes (`write_file(*)`), localhost URLs, and sensitive paths (`.ssh`, Chrome User Data, `*.env`).
- Terminals (`cmd`, `powershell`, `pwsh`, `WindowsTerminal`), password managers, elevated/UAC dialogs, Chrome, and the Jarvis HUD are blocklisted from `ui_*` and `desktop_*` input.
- Password fields (`CurrentIsPassword`) are automatically redacted.
- Local runtime files (`data/`, `captures/`, `.agents/mcp_config.json`, `.env`) are git-ignored so personal logs, memory, and screenshots stay private.
