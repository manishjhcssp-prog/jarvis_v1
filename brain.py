"""Brain orchestration for J.A.R.V.I.S.: instant local fast-paths + streaming Antigravity CLI."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import re
import subprocess
from typing import Callable, Optional

import config
import system_actions


@dataclass
class BrainReply:
    text: str
    source: str  # "local" | "agy" | "error"
    conversation_id: Optional[str] = None
    duration_seconds: float = 0.0
    tokens: int = 0


class JarvisBrain:
    """Connects user requests to instant local handlers or Antigravity CLI (`agy.exe`)."""

    def __init__(self) -> None:
        self.model: str = config.DEFAULT_MODEL
        self.effort: str = config.DEFAULT_EFFORT
        self.voice: str = config.DEFAULT_VOICE
        self.conversation_id: Optional[str] = None
        self._load_session()

    def _load_session(self) -> None:
        if not config.SESSION_FILE.exists():
            return
        try:
            data = json.loads(config.SESSION_FILE.read_text(encoding="utf-8"))
            self.conversation_id = data.get("conversation_id")
            if data.get("model"):
                self.model = data["model"]
            if data.get("effort"):
                self.effort = data["effort"]
            if data.get("voice"):
                self.voice = data["voice"]
        except Exception:
            pass

    def _save_session(self) -> None:
        try:
            config.SESSION_FILE.write_text(
                json.dumps(
                    {
                        "conversation_id": self.conversation_id,
                        "model": self.model,
                        "effort": self.effort,
                        "voice": self.voice,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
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
        self._save_session()

    def reset_session(self) -> None:
        self.conversation_id = None
        self._save_session()

    def try_local_command(self, text: str) -> Optional[BrainReply]:
        """Handle ultra-fast deterministic PC commands locally with zero token usage."""
        q = text.strip().lower().rstrip("?.!")
        words = q.split()
        if not q or len(words) > 9:
            return None

        # Only trigger fast-path for single-intent phrases (avoid intercepting compound requests)
        if any(sep in q for sep in (" and ", " then ", " after ", " also ")):
            return None

        if (
            re.fullmatch(r"(what('s| is) the |tell me the )?(current )?time( right now| now)?", q)
            or re.fullmatch(r"what time is it( right now| now)?", q)
            or q == "time"
        ):
            now = datetime.now().strftime("%I:%M %p").lstrip("0")
            return BrainReply(text=f"It is {now}, sir.", source="local")

        if (
            re.fullmatch(r"(what('s| is) )?(today('s)? )?date", q)
            or re.fullmatch(r"what (date|day) is it( today)?", q)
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

        if q in {"pause", "pause music", "play music", "play pause", "resume music"}:
            system_actions.media_control("play_pause")
            return BrainReply(text="Toggled media playback, sir.", source="local")

        if q in {"next track", "next song", "skip song", "skip track"}:
            system_actions.media_control("next")
            return BrainReply(text="Skipped to the next track, sir.", source="local")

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

        return None

    def ask(
        self,
        prompt: str,
        on_status: Optional[Callable[[str], None]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        allow_local_fastpath: bool = True,
    ) -> BrainReply:
        """Send a command/query through Jarvis (local fast-path first, then Antigravity CLI)."""
        if allow_local_fastpath:
            local = self.try_local_command(prompt)
            if local is not None:
                return local

        reply = self._run_agy(prompt, use_session=True, on_status=on_status, on_token=on_token)
        # If resuming a stale conversation failed, automatically retry fresh once
        if reply.source == "error" and self.conversation_id:
            self.reset_session()
            reply = self._run_agy(prompt, use_session=False, on_status=on_status, on_token=on_token)
        return reply

    def _run_agy(
        self,
        prompt: str,
        use_session: bool,
        on_status: Optional[Callable[[str], None]],
        on_token: Optional[Callable[[str], None]],
    ) -> BrainReply:
        cmd = [
            config.AGY_BIN,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{config.AGY_TIMEOUT_SECONDS}s",
            "--dangerously-skip-permissions",
            "--model",
            self.model,
            "--effort",
            self.effort,
        ]
        if use_session and self.conversation_id:
            cmd.extend(["--conversation", self.conversation_id])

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
            )
        except FileNotFoundError:
            return BrainReply(
                text=f"Antigravity CLI was not found at {config.AGY_BIN}.",
                source="error",
            )
        except Exception as exc:
            return BrainReply(text=f"Failed to launch Antigravity CLI: {exc}", source="error")

        response_chunks: list[str] = []
        final_response: Optional[str] = None
        conv_id: Optional[str] = self.conversation_id
        duration = 0.0
        tokens = 0
        error_msg: Optional[str] = None

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                continue

            event = frame.get("event")
            if event == "init":
                conv_id = frame.get("conversation_id") or frame.get("init", {}).get("conversation_id") or conv_id
            elif event == "step_update":
                step = frame.get("step_update") or {}
                if step.get("conversation_id"):
                    conv_id = step["conversation_id"]
                if step.get("step_type") == "tool" and on_status:
                    tool_name = step.get("tool_name") or step.get("name") or "tool"
                    on_status(f"Running {tool_name}")
                delta = step.get("text_delta")
                if delta:
                    response_chunks.append(delta)
                    if on_token:
                        on_token(delta)
            elif event == "result":
                res = frame.get("result") or frame
                conv_id = res.get("conversation_id") or conv_id
                duration = float(res.get("duration_seconds") or 0.0)
                usage = res.get("usage") or {}
                tokens = int(usage.get("total_tokens") or 0)
                if res.get("error"):
                    error_msg = str(res["error"])
                elif res.get("status") and str(res["status"]).upper() != "SUCCESS":
                    error_msg = f"Antigravity returned status {res['status']}"
                if res.get("response"):
                    final_response = str(res["response"]).strip()

        stderr_tail = ""
        if proc.stderr is not None:
            stderr_tail = proc.stderr.read().strip()
        proc.wait()

        if conv_id and not error_msg:
            self.conversation_id = conv_id
            self._save_session()

        if error_msg:
            return BrainReply(text=error_msg, source="error", conversation_id=conv_id, duration_seconds=duration, tokens=tokens)

        text = final_response or "".join(response_chunks).strip()
        if not text:
            if stderr_tail:
                return BrainReply(text=f"Antigravity CLI error: {stderr_tail[:240]}", source="error")
            return BrainReply(text="Done, sir.", source="agy", conversation_id=conv_id, duration_seconds=duration, tokens=tokens)

        return BrainReply(
            text=text,
            source="agy",
            conversation_id=conv_id,
            duration_seconds=duration,
            tokens=tokens,
        )
