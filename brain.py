"""Brain orchestration for J.A.R.V.I.S.: instant local fast-paths + streaming Antigravity CLI."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

import config
import system_actions
import ui_control
from adapters import games as games_adapter
from adapters import spotify as spotify_adapter
from adapters import vscode as vscode_adapter


_POWER_VERB_RE = re.compile(
    r"(?:\b(?:shut\s*down|shutdown|power\s*(?:off|down)|turn\s*off|switch\s*off|reboot|restart|hibernate|sleep)\b|\bshut\b.*\bdown\b|\b(?:turn|switch|power)\b.*\b(?:off|down)\b)"
)
_POWER_OBJ_RE = re.compile(r"\b(pc|computer|laptop|machine|system|windows)\b")
_NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_SECRET_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_\-]{20,}|sk-[0-9A-Za-z_\-]{16,}|Bearer\s+[0-9A-Za-z._\-]{16,}|(?:api[_\-]?key|token|secret)\s*[:=]\s*['\"]?[^\s'\"]{8,})",
    re.IGNORECASE,
)


def _redact_secrets(text: str) -> str:
    """Scrub likely API keys or bearer tokens from surfaced error strings."""
    return _SECRET_RE.sub("[REDACTED]", text or "")


def _parse_duration_seconds(expr: str) -> int:
    """Parse natural duration expressions like '1 hour 30 minutes' or '45 seconds'."""
    total = 0
    for num_str, unit in re.findall(
        r"(\d+)\s*(hours?|hrs?|hr|minutes?|mins?|min|seconds?|secs?|sec)\b",
        expr,
        flags=re.IGNORECASE,
    ):
        n = int(num_str)
        u = unit.lower()
        if u.startswith(("h",)):
            total += n * 3600
        elif u.startswith(("m",)):
            total += n * 60
        else:
            total += n
    return total


@dataclass
class BrainReply:
    text: str
    source: str  # "local" | "agy" | "error"
    conversation_id: Optional[str] = None
    duration_seconds: float = 0.0
    tokens: int = 0
    retryable: bool = False


class JarvisBrain:
    """Connects user requests to instant local handlers or Antigravity CLI (`agy.exe`)."""

    def __init__(self) -> None:
        self.model: str = config.DEFAULT_MODEL
        self.effort: str = config.DEFAULT_EFFORT
        self.voice: str = config.DEFAULT_VOICE
        self.conversation_id: Optional[str] = None
        self.turn_count: int = 0
        self.last_tokens: int = 0
        self.baseline_tokens: int = 0
        self.last_token_delta: int = 0
        self._pending_power_action: Optional[str] = None
        self._pending_power_at: float = 0.0
        self._agy_proc: Optional[subprocess.Popen[str]] = None
        self._agy_q: Optional[queue.Queue[Optional[str]]] = None
        self._agy_stderr_tail: deque[str] = deque(maxlen=20)
        self._agy_lock = threading.RLock()
        self._cancel_lock = threading.Lock()
        self._cancel_seq: int = 0
        self._last_turn_saw_tool: bool = False
        self._agy_proc_model: str = ""
        self._agy_proc_effort: str = ""
        self._persistent_disabled: bool = False
        self._load_session()

    def _load_session(self) -> None:
        if not config.SESSION_FILE.exists():
            return
        try:
            data = json.loads(config.SESSION_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            self.conversation_id = data.get("conversation_id")
            self.turn_count = int(data.get("turn_count") or 0)
            self.last_tokens = int(data.get("last_tokens") or 0)
            self.baseline_tokens = int(data.get("baseline_tokens") or 0)
            if data.get("model"):
                self.model = str(data["model"])
            if data.get("effort"):
                self.effort = str(data["effort"])
            if data.get("voice"):
                self.voice = str(data["voice"])
        except Exception:
            pass

    def _save_session(self) -> None:
        try:
            config.SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = config.SESSION_FILE.with_suffix(config.SESSION_FILE.suffix + ".tmp")
            payload = json.dumps(
                {
                    "conversation_id": self.conversation_id,
                    "turn_count": self.turn_count,
                    "last_tokens": self.last_tokens,
                    "baseline_tokens": self.baseline_tokens,
                    "model": self.model,
                    "effort": self.effort,
                    "voice": self.voice,
                },
                indent=2,
            )
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, config.SESSION_FILE)
        except Exception:
            pass

    def set_voice(self, voice_id: str) -> None:
        self.voice = voice_id
        self._save_session()

    def set_model(self, model_id: str) -> None:
        self.model = model_id
        if model_id.endswith("-xhigh"):
            self.effort = "xhigh"
        elif model_id.endswith("-high"):
            self.effort = "high"
        elif model_id.endswith("-medium"):
            self.effort = "medium"
        else:
            self.effort = "low"
        self.cancel_current()
        self._save_session()

    def reset_session(self) -> None:
        self.conversation_id = None
        self.turn_count = 0
        self.last_tokens = 0
        self.baseline_tokens = 0
        self.last_token_delta = 0
        self.cancel_current()
        self._save_session()

    @staticmethod
    def _kill_proc_tree(proc: subprocess.Popen[str]) -> None:
        """Terminate a process and all its child MCP processes (Node/Python) on Windows."""
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is not None:
            return
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=4,
                    creationflags=_NO_WINDOW_FLAGS,
                )
                return
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _snapshot_cancel_epoch(self) -> int:
        with self._cancel_lock:
            return self._cancel_seq

    def _is_cancelled(self, epoch: int) -> bool:
        with self._cancel_lock:
            return self._cancel_seq != epoch

    def cancel_current(self) -> None:
        """Cancel any in-flight agy.exe turn using a monotonic epoch without waiting on _agy_lock."""
        with self._cancel_lock:
            self._cancel_seq += 1
            proc, self._agy_proc = self._agy_proc, None
            self._agy_q = None
        if proc is not None:
            self._kill_proc_tree(proc)

    def get_status(self) -> dict[str, object]:
        """Return lightweight brain status without spawning subprocesses or making network calls."""
        return {
            "model": self.model,
            "effort": self.effort,
            "voice": self.voice,
            "conversation_id": bool(self.conversation_id),
            "turn_count": self.turn_count,
            "last_tokens": self.last_tokens,
            "persistent_alive": self._agy_proc is not None and self._agy_proc.poll() is None,
            "persistent_disabled": self._persistent_disabled,
        }

    def check_cli_connection(self) -> dict[str, object]:
        """Verify agy.exe CLI availability and persistent worker status with zero tokens."""
        t0 = time.perf_counter()
        persistent_alive = self._agy_proc is not None and self._agy_proc.poll() is None
        try:
            proc = subprocess.run(
                [config.AGY_BIN, "--version"],
                capture_output=True,
                text=True,
                timeout=6,
                creationflags=_NO_WINDOW_FLAGS,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000)
            version = (proc.stdout or proc.stderr or "").strip().splitlines()[0] if (proc.stdout or proc.stderr) else "agy"
            ok = proc.returncode == 0
            worker_state = "warm" if persistent_alive else "standby"
            detail = (
                f"Frontend ↔ Backend ↔ CLI OK ({version} · {worker_state} · {latency_ms}ms)"
                if ok
                else f"CLI returned code {proc.returncode}"
            )
            return {
                "ok": ok,
                "cli_version": version,
                "persistent_alive": persistent_alive,
                "model": self.model,
                "latency_ms": latency_ms,
                "detail": detail,
            }
        except FileNotFoundError:
            return {"ok": False, "detail": f"agy.exe not found at {config.AGY_BIN}"}
        except Exception as exc:
            return {"ok": False, "detail": f"CLI check failed: {_redact_secrets(str(exc))[:160]}"}

    def close_persistent_agy(self) -> None:
        """Terminate the persistent agy.exe subprocess tree if running."""
        with self._agy_lock:
            proc = self._agy_proc
            self._agy_proc = None
            self._agy_q = None
            if proc is not None:
                self._kill_proc_tree(proc)

    def try_local_command(self, text: str, origin: str = "typed") -> Optional[BrainReply]:
        """Handle ultra-fast deterministic PC commands locally with zero token usage."""
        raw_clean = text.strip().rstrip("?.!")
        q = raw_clean.lower()
        words = q.split()
        if not q:
            return None

        # Handle pending power confirmation ("Are you sure, sir?")
        if self._pending_power_action is not None:
            pending = self._pending_power_action
            fresh = (time.monotonic() - self._pending_power_at) <= 30.0
            self._pending_power_action = None
            if fresh and q in {"yes", "yeah", "yep", "sure", "confirm", "do it", "go ahead", "proceed", "ok", "okay", "yes sir", "shutdown", "shut down", "restart"}:
                res = system_actions.power_control(pending, delay_seconds=3)
                if not res.get("ok"):
                    return BrainReply(text=f"Could not execute {pending}: {res.get('error')}", source="local")
                if pending == "shutdown":
                    return BrainReply(text="Shutting down in 3 seconds, sir.", source="local")
                if pending == "restart":
                    return BrainReply(text="Restarting in 3 seconds, sir.", source="local")
                return BrainReply(text="Putting the PC to sleep, sir.", source="local")
            if fresh and q in {"no", "no sir", "cancel", "abort", "stop", "never mind", "nevermind", "dont", "don't"}:
                return BrainReply(text=f"{pending.title()} cancelled, sir.", source="local")

        # Broad power-intent guard (placed before length/other checks so long phrasings never reach LLM)
        if q in {"cancel shutdown", "abort shutdown", "stop shutdown", "cancel restart", "abort restart"}:
            res = system_actions.power_control("cancel")
            msg = "Scheduled shutdown cancelled, sir." if res.get("ok") else "No active shutdown was scheduled, sir."
            return BrainReply(text=msg, source="local")

        _NON_POWER_TARGETS = {"wifi", "wi-fi", "bluetooth", "chrome", "spotify", "music", "audio", "mic", "microphone", "volume", "sound", "light", "lights", "fan", "ac"}
        if _POWER_VERB_RE.search(q) and (_POWER_OBJ_RE.search(q) or (len(words) <= 2 and not any(w in _NON_POWER_TARGETS for w in words))):
            action = "restart" if re.search(r"restart|reboot", q) else "sleep" if re.search(r"hibernate|sleep", q) else "shutdown"
            self._pending_power_action = action
            self._pending_power_at = time.monotonic()
            label = "shut down in three seconds" if action == "shutdown" else "restart in three seconds" if action == "restart" else "put the PC to sleep"
            return BrainReply(text=f"Are you sure, sir? Say yes to {label}, or no to cancel.", source="local")

        if q in {"stop", "jarvis stop"}:
            ui_control.set_kill_switch(True, reason="HUD kill button")
            return BrainReply(text="Stopped and UI control disarmed, sir. Re-arm it from the HUD.", source="local")

        if q in {"re-arm", "rearm", "re-arm ui", "rearm ui", "arm ui"}:
            if origin != "typed":
                return BrainReply(
                    text="Re-arming is HUD-only, sir. Please use the Re-arm UI button in the HUD.",
                    source="local",
                )
            ui_control.set_kill_switch(False, f"Re-armed by {origin} command")
            return BrainReply(text="UI control re-armed, sir.", source="local")

        # Near-miss verb guard: never launch YouTube on typos like "paly"
        if words and words[0] in {"paly", "plya", "ply"} and len(words) >= 2:
            target = " ".join(raw_clean.split()[1:]).strip()
            return BrainReply(text=f"Did you mean play {target}?", source="local")

        if len(words) > 22:
            return None

        # Only trigger fast-path for single-intent phrases (avoid intercepting compound requests)
        if any(sep in q for sep in (" and ", " then ", " after ", " also ")):
            return None

        # Natural memory save/recall/forget (0 tokens, up to 22 words)
        rem_kv = re.fullmatch(r"(?:please\s+)?remember(?:\s+that)?\s+(?:my\s+)?(.+?)\s+(?:is|are)\s+(.+)", raw_clean, re.IGNORECASE)
        if rem_kv:
            key, val = rem_kv.group(1).strip().lower(), rem_kv.group(2).strip()
            if key and val:
                system_actions.remember_fact(key, val)
                return BrainReply(text=f"Noted, sir. I will remember your {key} is {val}.", source="local")

        my_kv = re.fullmatch(r"my\s+([a-z0-9\s]{2,40}?)\s+(?:is|are)\s+(.+)", raw_clean, re.IGNORECASE)
        if my_kv:
            key, val = my_kv.group(1).strip().lower(), my_kv.group(2).strip()
            allowed_my_keys = {
                "name", "nickname", "birthday", "age", "city", "hometown", "country", "email", "phone", "job", "role",
                "hobby", "hobbies", "goal", "language",
            }
            is_fav = key.startswith(("favorite ", "favourite "))
            if key and val and (key in allowed_my_keys or is_fav):
                system_actions.remember_fact(key, val)
                return BrainReply(text=f"Got it, sir. I've saved your {key} as {val}.", source="local")

        rem_note = re.fullmatch(r"(?:please\s+)?remember(?:\s+that)?\s+i\s+(.+)", raw_clean, re.IGNORECASE)
        if rem_note:
            note = rem_note.group(1).strip()
            if note:
                system_actions.remember_fact(f"note ({note[:24].lower()})", f"User {note}")
                return BrainReply(text=f"Understood, sir. I will remember that you {note}.", source="local")

        like_match = re.fullmatch(r"i\s+(?:really\s+)?(like|love|prefer)\s+(.+)", raw_clean, re.IGNORECASE)
        if like_match:
            thing = like_match.group(2).strip()
            t_words = thing.lower().split()
            blocked_like = {"when", "if", "because", "that", "to", "it", "you", "this", "jarvis", "me", "him", "her"}
            if thing and 1 <= len(t_words) <= 3 and not any(w in blocked_like for w in t_words):
                existing = system_actions.recall_facts("likes").get("facts", {}).get("likes", "")
                items = [x.strip() for x in existing.split(",") if x.strip()] if existing else []
                if thing.lower() not in [x.lower() for x in items]:
                    items.append(thing)
                system_actions.remember_fact("likes", ", ".join(items))
                return BrainReply(text=f"Noted, sir. I'll remember you {like_match.group(1).lower()} {thing}.", source="local")

        ask_my = re.fullmatch(r"(?:what(?:'s| is| are)|tell me)\s+(?:my\s+)(.+)", q)
        if ask_my:
            key = ask_my.group(1).strip()
            if key not in {"time", "date", "cpu", "ram", "battery", "system status", "clipboard", "ip", "ip address"}:
                facts = system_actions.recall_facts(key).get("facts") or {}
                if facts:
                    if len(facts) == 1:
                        k, v = next(iter(facts.items()))
                        return BrainReply(text=f"Your {k} is {v}, sir.", source="local")
                    summary = "; ".join(f"{k}: {v}" for k, v in list(facts.items())[:5])
                    return BrainReply(text=f"Here is what I have saved: {summary}.", source="local")

        if q in {"who am i", "what is my name", "whats my name"}:
            facts = system_actions.recall_facts("name").get("facts") or {}
            if facts:
                name_val = next(iter(facts.values()))
                return BrainReply(text=f"You are {name_val}, sir.", source="local")

        if q in {"what do you remember", "what do you know about me", "recall facts", "show memory", "show my data", "my facts", "my memory"}:
            facts = system_actions.recall_facts().get("facts") or {}
            if not facts:
                return BrainReply(text="I have no saved facts yet, sir.", source="local")
            summary = "; ".join(f"{k}: {v}" for k, v in list(facts.items())[:8])
            return BrainReply(text=f"Here is what I remember: {summary}.", source="local")

        if q in {"clear all memory", "forget everything", "erase memory", "wipe memory"}:
            system_actions.forget_fact("*")
            return BrainReply(text="All saved personal memory has been cleared, sir.", source="local")

        forget_match = re.fullmatch(r"forget\s+(?:my\s+)?(.+?)(?:\s+from memory)?", q) or re.fullmatch(
            r"(?:delete|remove)\s+(?:my\s+)?(.+?)\s+from memory", q
        )
        if forget_match:
            target = forget_match.group(1).strip()
            if target and target not in {"context", "conversation", "session"}:
                res = system_actions.forget_fact(target)
                if res.get("ok"):
                    return BrainReply(text=f"Forgotten {', '.join(res['removed'])}, sir.", source="local")
                # Fall through to LLM if nothing matched in saved memory
                return None

        if len(words) > 9:
            return None

        if (
            re.fullmatch(r"(?:(?:what(?:'s|s| is)|watch|tell me)\s+(?:the\s+|that\s+)?)?(?:current\s+)?time(?:\s+(?:right\s+now|now))?", q)
            or re.fullmatch(r"(?:what|watch)\s+time\s+is\s+it(?:\s+(?:right\s+now|now))?", q)
            or q == "time"
        ):
            now = datetime.now().strftime("%I:%M %p").lstrip("0")
            return BrainReply(text=f"It is {now}, sir.", source="local")

        if (
            re.fullmatch(r"(?:(?:what(?:'s|s| is)|watch|tell me)\s+(?:the\s+|that\s+)?)?(?:today(?:'s|s)?\s+)?date(?:\s+today)?", q)
            or re.fullmatch(r"(?:what|watch)\s+(?:date|day)\s+is\s+it(?:\s+today)?", q)
            or q == "date"
        ):
            today = datetime.now().strftime("%A, %B %d, %Y")
            return BrainReply(text=f"Today is {today}, sir.", source="local")

        if q in {"hi", "hello", "hey", "hey jarvis", "jarvis"}:
            return BrainReply(text="At your service, sir. How may I assist you?", source="local")

        if q in {"good morning", "good afternoon", "good evening"}:
            return BrainReply(text=f"{q.title()}, sir. All systems are operational.", source="local")

        if q in {"mute", "mute volume", "mute audio", "mute sound"}:
            system_actions.control_volume("mute")
            return BrainReply(text="Toggled audio mute, sir.", source="local")

        if q in {"unmute", "unmute volume", "unmute audio", "unmute sound"}:
            system_actions.control_volume("unmute")
            return BrainReply(text="Audio restored, sir.", source="local")

        if q in {"volume up", "increase volume", "turn up the volume", "louder"}:
            system_actions.control_volume("up", steps=5)
            return BrainReply(text="Volume increased, sir.", source="local")

        if q in {"volume down", "decrease volume", "turn down the volume", "lower volume", "quieter"}:
            system_actions.control_volume("down", steps=5)
            return BrainReply(text="Volume lowered, sir.", source="local")

        vol_match = re.fullmatch(r"(?:set )?volume(?: to)? (\d{1,3})(?: ?percent|%)?", q)
        if vol_match:
            lvl = max(0, min(100, int(vol_match.group(1))))
            system_actions.control_volume("set", level=lvl)
            return BrainReply(text=f"Volume set to {lvl} percent, sir.", source="local")

        if q in {"pause", "pause music", "play music", "play pause", "resume music", "play"}:
            system_actions.media_control("play_pause")
            return BrainReply(text="Toggled media playback, sir.", source="local")

        if q in {"play my favorite song", "play my favourite song", "play favorite song", "play favourite song"}:
            facts = system_actions.recall_facts("favorite song").get("facts") or {}
            song = next(iter(facts.values()), "") if facts else ""
            if not song:
                return BrainReply(
                    text="You haven't saved a favorite song yet, sir. Say 'my favorite song is ...' to save it.",
                    source="local",
                )
            res = system_actions.play_youtube(song)
            if res.get("video_id"):
                return BrainReply(text=f"Playing {song} on YouTube now, sir.", source="local")
            return BrainReply(text=f"Opened YouTube search for {song}, sir.", source="local")

        yt_match = re.fullmatch(r"play\s+(.+?)(?:\s+on\s+youtube)?", raw_clean, re.IGNORECASE)
        if yt_match:
            song_query = yt_match.group(1).strip()
            if song_query and song_query.lower() not in {"music", "pause", "the music", "audio"}:
                res = system_actions.play_youtube(song_query)
                if res.get("video_id"):
                    return BrainReply(text=f"Playing {song_query} on YouTube now, sir.", source="local")
                return BrainReply(text=f"Opened YouTube search for {song_query}, sir.", source="local")

        if q in {"next track", "next song", "skip song", "skip track"}:
            res = spotify_adapter.spotify_next()
            if res.get("ok"):
                return BrainReply(text="Skipped to the next track on Spotify, sir.", source="local")
            return BrainReply(text="Skipped to the next track, sir.", source="local")

        if q in {"pause spotify", "stop spotify"}:
            res = spotify_adapter.spotify_pause()
            return BrainReply(text="Paused Spotify, sir." if res.get("ok") else (res.get("error") or "Paused playback, sir."), source="local")

        sp_play = re.fullmatch(r"play\s+(.+?)\s+on\s+spotify", raw_clean, re.IGNORECASE)
        if sp_play:
            song_q = sp_play.group(1).strip()
            res = spotify_adapter.spotify_search_play(song_q)
            if res.get("ok"):
                return BrainReply(text=f"Playing {res.get('playing', song_q)} on Spotify, sir.", source="local")
            return BrainReply(text=res.get("error") or f"Could not play {song_q} on Spotify, sir.", source="local")

        vsc_open = re.fullmatch(r"open\s+(.+?)\s+in\s+(?:vscode|vs\s*code)", raw_clean, re.IGNORECASE)
        if vsc_open:
            target_path = vsc_open.group(1).strip()
            res = vscode_adapter.vscode_open(target_path)
            if res.get("ok"):
                return BrainReply(text=f"Opened {target_path} in VS Code, sir.", source="local")
            return BrainReply(text=res.get("error") or f"Could not open {target_path} in VS Code, sir.", source="local")

        game_m = re.fullmatch(r"launch\s+(?:game\s+)?(.+)", raw_clean, re.IGNORECASE)
        if game_m and "rockstar" in q or (game_m and any(g in q for g in ("gta", "red dead", "max payne", "bully"))):
            res = games_adapter.launch_game(game_m.group(1).strip())
            if res.get("ok"):
                return BrainReply(text=f"Launching {res.get('app') or res.get('window')}, sir.", source="local")
            return BrainReply(text=res.get("error") or "Could not launch game, sir.", source="local")

        if q in {"previous track", "previous song", "last song"}:
            system_actions.media_control("previous")
            return BrainReply(text="Returned to the previous track, sir.", source="local")

        if q in {"system status", "status report", "pc status", "cpu usage", "battery status"}:
            stats = system_actions.get_system_status()
            bat = f" Battery is at {stats['battery_percent']} percent" if stats.get("battery_percent") is not None else ""
            if stats.get("battery_plugged") is True:
                bat += " and charging"
            return BrainReply(
                text=(
                    f"CPU load is {stats['cpu_percent']} percent, memory usage is {stats['memory_percent']} percent, "
                    f"and {stats['disk_free_gb']} gigabytes remain free on C drive.{bat}"
                ).strip(),
                source="local",
            )

        if q in {"new conversation", "reset conversation", "clear context", "forget context", "reset memory"}:
            self.reset_session()
            return BrainReply(text="Fresh conversation initialized, sir.", source="local")

        # Local 0-token timers & reminders
        if q in {"list timers", "active timers", "show timers", "check timer", "check timers", "how much time left", "how much time is left"} or re.fullmatch(
            r"(?:how much )?time(?: is)? left on (?:my |the )?timer", q
        ):
            timers = system_actions.list_timers().get("timers") or []
            if not timers:
                return BrainReply(text="You have no active timers, sir.", source="local")
            parts = [
                f"{t['label'] or 'timer'}: {system_actions.format_duration(t['remaining_seconds'])} left"
                for t in timers[:5]
            ]
            return BrainReply(text="Active timers — " + "; ".join(parts) + ".", source="local")

        cancel_timer_m = re.fullmatch(r"(?:cancel|stop|delete|clear)\s+(?:all\s+|my\s+|the\s+)?timers?(?:\s+(.+))?", q)
        if cancel_timer_m:
            res = system_actions.cancel_timer(cancel_timer_m.group(1) or "")
            if res.get("ok"):
                return BrainReply(text="Timer cancelled, sir.", source="local")
            return BrainReply(text="No active timer matched, sir.", source="local")

        rem_timer_a = re.fullmatch(
            r"(?:please\s+)?remind\s+me\s+in\s+(.+?)\s+to\s+(.+)",
            raw_clean,
            re.IGNORECASE,
        )
        rem_timer_b = re.fullmatch(
            r"(?:please\s+)?remind\s+me\s+to\s+(.+?)\s+in\s+(.+)",
            raw_clean,
            re.IGNORECASE,
        )
        if rem_timer_a or rem_timer_b:
            dur_str = rem_timer_a.group(1) if rem_timer_a else rem_timer_b.group(2)
            label = (rem_timer_a.group(2) if rem_timer_a else rem_timer_b.group(1)).strip()
            secs = _parse_duration_seconds(dur_str)
            if secs > 0 and label:
                system_actions.set_timer(secs, label=label)
                return BrainReply(
                    text=f"Reminder set for {system_actions.format_duration(secs)}, sir: {label}.",
                    source="local",
                )

        timer_m = re.fullmatch(
            r"(?:(?:set|start)\s+(?:a\s+)?)?timer(?:\s+for)?\s+(.+?)(?:\s+(?:called|labeled|for)\s+(.+))?",
            raw_clean,
            re.IGNORECASE,
        ) or re.fullmatch(r"(?:set\s+(?:a\s+)?)?(\d+\s*(?:hours?|hrs?|minutes?|mins?|seconds?|secs?))\s+timer", raw_clean, re.IGNORECASE)
        if timer_m:
            dur_str = timer_m.group(1)
            label = timer_m.group(2).strip() if timer_m.lastindex and timer_m.lastindex >= 2 and timer_m.group(2) else ""
            secs = _parse_duration_seconds(dur_str)
            if secs > 0:
                system_actions.set_timer(secs, label=label)
                spoken = system_actions.format_duration(secs)
                suffix = f" for {label}" if label else ""
                return BrainReply(text=f"Timer set for {spoken}{suffix}, sir.", source="local")

        if q in {"thanks", "thank you", "thank you jarvis", "thanks jarvis"}:
            return BrainReply(text="You are welcome, sir.", source="local")

        if q in {"how are you", "how are you doing", "are you there", "you there"}:
            return BrainReply(text="All systems are nominal, sir. Ready when you are.", source="local")

        if q in {"who are you", "what can you do", "what can you do for me", "how can you help", "how can you help me", "help"}:
            return BrainReply(
                text=(
                    "I am Jarvis, your local Windows and browser assistant. "
                    "I can check system status, control volume and media, launch apps, manage windows, "
                    "take screenshots, remember facts, and automate Chrome."
                ),
                source="local",
            )

        if re.fullmatch(r"(?:lock|log)\s+(?:the\s+|my\s+)?(?:screen|pc|computer|workstation)", q):
            system_actions.lock_screen()
            return BrainReply(text="Workstation locked, sir.", source="local")

        if q in {"take screenshot", "take a screenshot", "screenshot", "capture screen"}:
            res = system_actions.take_screenshot()
            if res.get("ok"):
                return BrainReply(text="Screenshot captured and saved, sir.", source="local")

        if q in {"read clipboard", "what is on my clipboard", "whats on my clipboard", "clipboard"}:
            res = system_actions.clipboard("get")
            clip = str(res.get("text") or "").strip()
            if not clip:
                return BrainReply(text="Your clipboard is currently empty, sir.", source="local")
            preview = clip[:180] + ("..." if len(clip) > 180 else "")
            return BrainReply(text=f"Your clipboard contains: {preview}", source="local")

        if q in {"list windows", "show windows", "open windows", "show open windows"}:
            res = system_actions.manage_window("list")
            wins = res.get("windows") or []
            if not wins:
                return BrainReply(text="No open windows were found, sir.", source="local")
            top = ", ".join(wins[:6])
            return BrainReply(text=f"Open windows include: {top}.", source="local")

        win_match = re.fullmatch(r"(?:(focus|switch to|minimize|maximize|close))\s+(.+?)(?:\s+window)?", q)
        if win_match:
            raw_act, target = win_match.group(1), win_match.group(2).strip()
            act = "focus" if raw_act == "switch to" else raw_act
            if target and target not in {"tab", "this tab", "the tab", "current tab"}:
                if act == "close" and config.UI_CONTROL_ENABLED:
                    res = ui_control.close_window_guarded(target)
                    if res.get("status") == "confirmation_required":
                        return BrainReply(
                            text=f"Approval required to close {target} (unsaved changes), sir. Please approve or deny in the HUD.",
                            source="local",
                        )
                    if res.get("ok"):
                        return BrainReply(text=f"Closed {res.get('closed', target)}, sir.", source="local")
                    return BrainReply(text=res.get("error") or f"Could not close {target}, sir.", source="local")
                res = system_actions.manage_window(act, target)
                if res.get("ok"):
                    return BrainReply(text=f"Done, sir. {act.title()}ed {target}.", source="local")

        SITE_ALIASES = {
            "youtube": "https://www.youtube.com",
            "gmail": "https://mail.google.com",
            "google": "https://www.google.com",
            "github": "https://github.com",
            "chatgpt": "https://chatgpt.com",
            "reddit": "https://www.reddit.com",
        }
        open_match = re.fullmatch(r"(?:open|launch|start)\s+(.+)", q)
        if open_match:
            target = open_match.group(1).strip()
            if target in {"chrome", "google chrome"}:
                res = system_actions.open_application("chrome")
                if res.get("ok"):
                    return BrainReply(text=f"Opening Chrome ({config.CHROME_PROFILE_DIR}), sir.", source="local")
                return BrainReply(text=res.get("error") or "Could not open Chrome, sir.", source="local")
            if target in SITE_ALIASES:
                system_actions.open_url(SITE_ALIASES[target])
                return BrainReply(text=f"Opening {target}, sir.", source="local")
            if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z]{2,})+(?:/\S*)?", target):
                system_actions.open_url(target)
                return BrainReply(text=f"Opening {target}, sir.", source="local")
            if config.UI_CONTROL_ENABLED:
                res = ui_control.launch_app(target)
                if res.get("ok"):
                    verb = "Focusing" if res.get("action") == "focused" else "Opening"
                    return BrainReply(text=f"{verb} {res.get('app') or res.get('window') or target}, sir.", source="local")
                if res.get("status") == "ambiguous":
                    opts = ", ".join(res.get("candidates") or [])
                    return BrainReply(text=f"Multiple apps match {target}: {opts}. Which one should I open, sir?", source="local")
                if "blocklisted" in (res.get("error") or "").lower():
                    return BrainReply(text=res["error"], source="local")
            if target in system_actions.APP_ALIASES:
                res = system_actions.open_application(target)
                if res.get("ok"):
                    return BrainReply(text=f"Opening {target}, sir.", source="local")

        # Remove old duplicate rem_match / recall block (now handled above)
        return None

    def ask(
        self,
        prompt: str,
        on_status: Optional[Callable[[str], None]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        allow_local_fastpath: bool = True,
        origin: str = "typed",
    ) -> BrainReply:
        """Send a command/query through Jarvis (local fast-path first, then Antigravity CLI)."""
        if allow_local_fastpath:
            local = self.try_local_command(prompt, origin=origin)
            if local is not None:
                return local

        # Fast-path disarmed check (<100ms, never calls agy) for UI commands
        if ui_control.is_ui_disabled() and re.search(
            r"\b(open|launch|click|type|scroll|close|vscode|spotify|game|ui)\b",
            prompt,
            re.IGNORECASE,
        ):
            return BrainReply(text="UI is disarmed, sir. Press Re-arm UI in the HUD.", source="local")

        # Prevent unbounded context growth across many turns (reset if total ctx OR growth hits cap)
        grown_tokens = max(0, self.last_tokens - self.baseline_tokens)
        if self.conversation_id and (
            self.turn_count >= config.MAX_SESSION_TURNS
            or self.last_tokens >= config.MAX_SESSION_TOKENS
            or (self.baseline_tokens > 0 and grown_tokens >= config.MAX_SESSION_TOKENS)
        ):
            self.reset_session()

        t0 = time.perf_counter()
        turn_epoch = self._snapshot_cancel_epoch()
        reply = self._run_agy(prompt, use_session=True, on_status=on_status, on_token=on_token, cancel_epoch=turn_epoch)
        # Retry fresh ONLY if failure was a stale/missing conversation AND no tool call started
        if reply.source == "error" and reply.retryable and self.conversation_id and not self._last_turn_saw_tool:
            self.reset_session()
            retry_epoch = self._snapshot_cancel_epoch()
            reply = self._run_agy(prompt, use_session=False, on_status=on_status, on_token=on_token, cancel_epoch=retry_epoch)
        reply.duration_seconds = time.perf_counter() - t0
        return reply

    def _stderr_hint(self) -> str:
        if not self._agy_stderr_tail:
            return ""
        return _redact_secrets(" ".join(list(self._agy_stderr_tail)[-6:]))

    def _format_cool_error(self, raw_error: str, stderr_hint: str = "") -> str:
        """Translate raw CLI/network errors into crisp, in-character J.A.R.V.I.S. responses."""
        low = (raw_error or "").lower()
        combined_low = f"{raw_error or ''} {stderr_hint or ''}".lower()
        if "timed out" in low or "timeout" in low:
            detail = re.sub(r"^timed\s*out\s*[:\-]?\s*", "", (raw_error or "").strip(), flags=re.IGNORECASE).strip()
            detail = _redact_secrets(detail)
            suffix = f" ({detail[:180]})" if detail else ""
            return (
                f"Antigravity CLI timed out{suffix}, sir. "
                "Local PC controls, timers, and memory remain active."
            )
        if any(
            k in combined_low
            for k in (
                "no such host",
                "name or service not known",
                "getaddrinfo",
                "failed to connect",
                "connection refused",
                "connection reset",
                "network is unreachable",
                "no internet",
                "offline",
                "dial tcp",
                "proxyconnect",
                "actively refused",
                "fetchavailablemodels failed",
                "tls handshake",
                "unavailable",
                "econnrefused",
                "enotfound",
            )
        ):
            return (
                "I'm unable to reach the cloud uplink at the moment, sir — your connection appears to be offline. "
                "Local PC controls, timers, and memory remain fully operational."
            )
        if any(k in low for k in ("invalid model", "model not found", "not supported for model", "unknown model", "unsupported model")):
            return (
                f"The {self.model} neural core isn't available right now, sir. "
                "Please switch to another model in the HUD, or I can handle local PC commands."
            )
        if any(k in low for k in ("quota", "rate limit", "resource_exhausted", "429", "credits", "capacity")):
            return (
                "Your Antigravity uplink quota is temporarily at capacity, sir. "
                "Try another model or refresh your account, while local PC controls remain active."
            )
        if any(k in low for k in ("unauthenticated", "unauthorized", "401", "login", "credential", "auth")):
            return "My Antigravity uplink credentials need refreshing, sir. Please run 'agy' in a terminal to sign back in."
        return "I hit a brief uplink hiccup, sir. Please try again or switch models in the HUD."

    def _build_agy_cmd(self, base_args: list[str], use_session: bool) -> list[str]:
        home_rel = "/" + Path.home().relative_to(Path.home().anchor).as_posix()
        safety_settings = json.dumps(
            {
                "toolPermission": "request-review",
                "permissions": {
                    "allow": [
                        "mcp(jarvis_pc/*)",
                        "mcp(browsentic/*)",
                    ],
                    "deny": [
                        "command(*)",
                        "write_file(*)",
                        "execute_url(127.0.0.1)",
                        "execute_url(localhost)",
                        "read_url(127.0.0.1)",
                        "read_url(localhost)",
                        f"read_file({home_rel}/.ssh)",
                        f"read_file({home_rel}/AppData/Local/Google/Chrome/User Data)",
                        "read_file(*.env)",
                    ],
                },
            }
        )
        cmd = [
            config.AGY_BIN,
            *base_args,
            "--output-format",
            "stream-json",
            "--print-timeout",
            "330s",
            "--settings",
            safety_settings,
            "--disable-slash-commands",
            "--model",
            self.model,
        ]
        # Models like gemini-4-hydrogen-medium encode effort in their ID and reject --effort
        if not self.model.endswith(("-low", "-medium", "-high", "-xhigh")):
            cmd.extend(["--effort", self.effort])
        if use_session and self.conversation_id:
            cmd.extend(["--conversation", self.conversation_id])
        return cmd

    def _consume_stream_frames(
        self,
        stdout,
        on_status: Optional[Callable[[str], None]],
        on_token: Optional[Callable[[str], None]],
        stop_on_result: bool,
        timeout_seconds: Optional[float] = None,
        line_q: Optional[queue.Queue[Optional[str]]] = None,
        cancel_epoch: Optional[int] = None,
    ) -> tuple[Optional[str], list[str], Optional[str], float, int, Optional[str], bool]:
        response_chunks: list[str] = []
        final_response: Optional[str] = None
        conv_id: Optional[str] = self.conversation_id
        duration = 0.0
        tokens = 0
        error_msg: Optional[str] = None
        saw_result = False
        self._last_agy_detail = ""
        self._last_turn_saw_tool = False
        eff_epoch = self._snapshot_cancel_epoch() if cancel_epoch is None else cancel_epoch

        if line_q is not None or timeout_seconds is not None:
            q: queue.Queue[Optional[str]]
            if line_q is not None:
                q = line_q
            else:
                q = queue.Queue()
                def _reader() -> None:
                    try:
                        for raw_line in stdout:
                            q.put(raw_line)
                    finally:
                        q.put(None)
                threading.Thread(target=_reader, daemon=True).start()

            idle = float(timeout_seconds or config.AGY_TIMEOUT_SECONDS)
            hard_cap = time.monotonic() + 300.0
            last = time.monotonic()
            self._last_agy_detail = ""
            def _iter_lines():
                nonlocal last
                while True:
                    if self._is_cancelled(eff_epoch):
                        raise InterruptedError("Cancelled by user")
                    now_m = time.monotonic()
                    if now_m - last > idle or now_m > hard_cap:
                        detail = getattr(self, "_last_agy_detail", "") or "no frames received"
                        raise TimeoutError(detail)
                    rem = min(0.5, idle - (now_m - last), hard_cap - now_m)
                    try:
                        item = q.get(timeout=max(0.05, rem))
                    except queue.Empty:
                        continue
                    last = time.monotonic()
                    if item is None:
                        break
                    yield item
            lines_iter = _iter_lines()
        else:
            lines_iter = stdout

        for raw_line in lines_iter:
            line = raw_line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                self._last_agy_detail = _redact_secrets(line[:200])
                continue
            if not isinstance(frame, dict):
                continue

            event = frame.get("event")
            if event == "init":
                init_obj = frame.get("init") if isinstance(frame.get("init"), dict) else {}
                conv_id = frame.get("conversation_id") or init_obj.get("conversation_id") or conv_id
            elif event == "step_update":
                step = frame.get("step_update") if isinstance(frame.get("step_update"), dict) else {}
                if step.get("conversation_id"):
                    conv_id = step["conversation_id"]
                tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                tool_name = step.get("tool_name") or step.get("name")
                step_err = step.get("error") or tool_info.get("error")
                if step_err:
                    self._last_agy_detail = _redact_secrets(f"{tool_name or 'tool'}: {str(step_err)[:180]}")
                elif tool_name:
                    self._last_agy_detail = f"waiting on tool {tool_name}"
                if step.get("step_type") == "tool" or tool_name:
                    self._last_turn_saw_tool = True
                if step.get("step_type") == "tool" and on_status:
                    tool_name = tool_name or "tool"
                    if step_err:
                        on_status(f"Blocked {tool_name}: {_redact_secrets(str(step_err)[:80])}")
                    else:
                        on_status(f"Running {tool_name}")
                delta = step.get("text_delta")
                if delta:
                    response_chunks.append(delta)
                    if on_token:
                        on_token(delta)
            elif event == "result":
                saw_result = True
                res = frame.get("result") if isinstance(frame.get("result"), dict) else frame
                conv_id = res.get("conversation_id") or conv_id
                try:
                    duration = float(res.get("duration_seconds") or 0.0)
                except (TypeError, ValueError):
                    duration = 0.0
                usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
                try:
                    tokens = int(usage.get("total_tokens") or 0)
                except (TypeError, ValueError):
                    tokens = 0
                if res.get("error"):
                    error_msg = str(res["error"])
                elif res.get("status") and str(res["status"]).upper() != "SUCCESS":
                    error_msg = f"Antigravity returned status {res['status']}"
                if res.get("response"):
                    final_response = str(res["response"]).strip()
                if stop_on_result:
                    break

        return conv_id, response_chunks, final_response, duration, tokens, error_msg, saw_result

    @staticmethod
    def _is_retryable_session_error(error_msg: str) -> bool:
        low = (error_msg or "").lower()
        return any(k in low for k in ("conversation", "session not found", "resume", "invalid id"))

    def _record_session_turn(self, conv_id: Optional[str], tokens: int) -> None:
        if not conv_id:
            return
        if conv_id != self.conversation_id:
            self.turn_count = 0
            self.baseline_tokens = 0
            self.last_tokens = 0
        self.conversation_id = conv_id
        self.turn_count += 1
        if tokens:
            if self.turn_count == 1 or self.baseline_tokens == 0:
                self.baseline_tokens = tokens
                self.last_token_delta = 0
            else:
                self.last_token_delta = max(0, tokens - self.last_tokens)
            self.last_tokens = tokens
        self._save_session()

    def _drain_stderr(self, stream, tail: deque[str]) -> None:
        try:
            for line in stream:
                s = line.strip()
                if s:
                    tail.append(s)
        except Exception:
            pass

    def _run_agy_persistent(
        self,
        effective_prompt: str,
        use_session: bool,
        on_status: Optional[Callable[[str], None]],
        on_token: Optional[Callable[[str], None]],
        cancel_epoch: Optional[int] = None,
    ) -> Optional[BrainReply]:
        """Send a turn over a persistent agy.exe stream-json process to keep MCP alive."""
        eff_epoch = self._snapshot_cancel_epoch() if cancel_epoch is None else cancel_epoch
        with self._agy_lock:
            if self._is_cancelled(eff_epoch):
                return BrainReply(text="Task cancelled, sir.", source="local", retryable=False)
            # Drain any stale frames; if a None sentinel is present, the process died between turns
            saw_eof = False
            if self._agy_q is not None:
                while not self._agy_q.empty():
                    try:
                        if self._agy_q.get_nowait() is None:
                            saw_eof = True
                    except queue.Empty:
                        break

            needs_restart = (
                saw_eof
                or self._agy_proc is None
                or self._agy_q is None
                or self._agy_proc.poll() is not None
                or self._agy_proc_model != self.model
                or self._agy_proc_effort != self.effort
            )
            if needs_restart:
                self.close_persistent_agy()
                self._agy_stderr_tail.clear()
                cmd = self._build_agy_cmd(["--input-format", "stream-json"], use_session=use_session)

                try:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(config.BASE_DIR),
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                        creationflags=_NO_WINDOW_FLAGS,
                    )
                    q: queue.Queue[Optional[str]] = queue.Queue()

                    def _pump(p: subprocess.Popen[str] = proc, out_q: queue.Queue[Optional[str]] = q) -> None:
                        try:
                            assert p.stdout is not None
                            for line in p.stdout:
                                out_q.put(line)
                        finally:
                            out_q.put(None)

                    threading.Thread(target=_pump, daemon=True).start()
                    if proc.stderr is not None:
                        threading.Thread(target=self._drain_stderr, args=(proc.stderr, self._agy_stderr_tail), daemon=True).start()
                    with self._cancel_lock:
                        if self._cancel_seq != eff_epoch:
                            cancelled_during_spawn = True
                        else:
                            cancelled_during_spawn = False
                            self._agy_proc = proc
                            self._agy_q = q
                            self._agy_proc_model = self.model
                            self._agy_proc_effort = self.effort
                    if cancelled_during_spawn:
                        self._kill_proc_tree(proc)
                        return BrainReply(text="Task cancelled, sir.", source="local", retryable=False)
                except FileNotFoundError:
                    return BrainReply(
                        text=f"Antigravity CLI was not found at {config.AGY_BIN}.",
                        source="error",
                    )
                except Exception:
                    self._agy_proc = None
                    self._agy_q = None
                    return None

            proc = self._agy_proc
            q = self._agy_q
            if proc is None or proc.stdin is None or q is None or self._is_cancelled(eff_epoch):
                return BrainReply(text="Task cancelled, sir.", source="local", retryable=False)
            self._agy_stderr_tail.clear()
            try:
                payload = {
                    "event": "user",
                    "message": {"role": "user", "content": effective_prompt},
                }
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                conv_id, response_chunks, final_response, duration, tokens, error_msg, saw_result = (
                    self._consume_stream_frames(
                        proc.stdout,
                        on_status,
                        on_token,
                        stop_on_result=True,
                        timeout_seconds=float(config.AGY_TIMEOUT_SECONDS),
                        line_q=q,
                        cancel_epoch=eff_epoch,
                    )
                )
            except InterruptedError:
                self.close_persistent_agy()
                return BrainReply(text="Task cancelled, sir.", source="local", retryable=False)
            except TimeoutError as exc:
                self.close_persistent_agy()
                return BrainReply(
                    text=self._format_cool_error(f"timed out: {exc}", stderr_hint=self._stderr_hint()),
                    source="error",
                    retryable=False,
                )
            except Exception:
                self.close_persistent_agy()
                if self._last_turn_saw_tool:
                    return BrainReply(
                        text="The uplink dropped after a tool action started, sir — the action may be incomplete. I didn't replay the command automatically; please verify before retrying.",
                        source="error",
                        retryable=False,
                    )
                return None

        if error_msg and "stream input" in error_msg.lower():
            self.close_persistent_agy()
            self._persistent_disabled = True
            return None

        if not saw_result:
            # Never auto-replay a prompt after any tool call has started
            self.close_persistent_agy()
            if self._last_turn_saw_tool:
                return BrainReply(
                    text="The uplink dropped after a tool action started, sir — the action may be incomplete. I didn't replay the command automatically; please verify before retrying.",
                    source="error",
                    retryable=False,
                )
            return None

        if conv_id and not error_msg:
            self._record_session_turn(conv_id, tokens)

        if error_msg:
            return BrainReply(
                text=self._format_cool_error(error_msg, stderr_hint=self._stderr_hint()),
                source="error",
                conversation_id=conv_id,
                duration_seconds=duration,
                tokens=tokens,
                retryable=self._is_retryable_session_error(error_msg) and not self._last_turn_saw_tool,
            )

        text = final_response or "".join(response_chunks).strip()
        if not text:
            return BrainReply(text="Done, sir.", source="agy", conversation_id=conv_id, duration_seconds=duration, tokens=tokens)

        return BrainReply(
            text=text,
            source="agy",
            conversation_id=conv_id,
            duration_seconds=duration,
            tokens=tokens,
        )

    def _run_agy(
        self,
        prompt: str,
        use_session: bool,
        on_status: Optional[Callable[[str], None]],
        on_token: Optional[Callable[[str], None]],
        cancel_epoch: Optional[int] = None,
    ) -> BrainReply:
        eff_epoch = self._snapshot_cancel_epoch() if cancel_epoch is None else cancel_epoch
        # On the first turn of a new AI session, inject saved user memory so agy knows it immediately
        effective_prompt = prompt
        if not (use_session and self.conversation_id):
            mem_ctx = system_actions.format_memory_context()
            if mem_ctx:
                effective_prompt = f"{mem_ctx}\n\n{prompt}"

        if not self._persistent_disabled:
            persistent_reply = self._run_agy_persistent(
                effective_prompt, use_session, on_status, on_token, cancel_epoch=eff_epoch
            )
            if persistent_reply is not None:
                return persistent_reply

        if self._is_cancelled(eff_epoch):
            return BrainReply(text="Task cancelled, sir.", source="local", retryable=False)

        cmd = self._build_agy_cmd(["-p", effective_prompt], use_session=use_session)
        stderr_tail: deque[str] = deque(maxlen=20)

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(config.BASE_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=_NO_WINDOW_FLAGS,
            )
        except FileNotFoundError:
            return BrainReply(
                text=f"Antigravity CLI was not found at {config.AGY_BIN}.",
                source="error",
            )
        except Exception as exc:
            return BrainReply(text=f"Failed to launch Antigravity CLI: {_redact_secrets(str(exc))[:160]}", source="error")

        if proc.stderr is not None:
            threading.Thread(target=self._drain_stderr, args=(proc.stderr, stderr_tail), daemon=True).start()
        assert proc.stdout is not None
        try:
            conv_id, response_chunks, final_response, duration, tokens, error_msg, _ = self._consume_stream_frames(
                proc.stdout,
                on_status,
                on_token,
                stop_on_result=False,
                timeout_seconds=float(config.AGY_TIMEOUT_SECONDS),
                cancel_epoch=eff_epoch,
            )
        except InterruptedError:
            self._kill_proc_tree(proc)
            return BrainReply(text="Task cancelled, sir.", source="local", retryable=False)
        except TimeoutError as exc:
            self._kill_proc_tree(proc)
            return BrainReply(
                text=self._format_cool_error(
                    f"timed out: {exc}",
                    stderr_hint=_redact_secrets(" ".join(list(stderr_tail)[-6:])),
                ),
                source="error",
            )

        try:
            proc.wait(timeout=3.0)
        except Exception:
            self._kill_proc_tree(proc)

        if conv_id and not error_msg:
            self._record_session_turn(conv_id, tokens)

        if error_msg:
            return BrainReply(
                text=self._format_cool_error(
                    error_msg,
                    stderr_hint=_redact_secrets(" ".join(list(stderr_tail)[-6:])),
                ),
                source="error",
                conversation_id=conv_id,
                duration_seconds=duration,
                tokens=tokens,
                retryable=self._is_retryable_session_error(error_msg) and not self._last_turn_saw_tool,
            )

        text = final_response or "".join(response_chunks).strip()
        if not text:
            return BrainReply(text="Done, sir.", source="agy", conversation_id=conv_id, duration_seconds=duration, tokens=tokens)

        return BrainReply(
            text=text,
            source="agy",
            conversation_id=conv_id,
            duration_seconds=duration,
            tokens=tokens,
        )
