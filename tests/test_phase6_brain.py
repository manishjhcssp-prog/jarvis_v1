"""Deterministic unit and regression tests for Phase 6 brain.py fixes."""

from __future__ import annotations

import io
import json
import queue
from pathlib import Path
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from brain import JarvisBrain, _redact_secrets


def test_stream_parser_and_malformed_frames() -> None:
    b = JarvisBrain()
    sample = "\n".join(
        [json.dumps({"event": "step_update", "step_update": {"text_delta": "hi "}}) for _ in range(999)]
        + [json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": {"total_tokens": 100}}})]
    )
    t0 = time.perf_counter()
    out = b._consume_stream_frames(io.StringIO(sample), None, None, stop_on_result=True)
    assert out[6] is True and out[2] == "ok" and out[4] == 100
    print(f"STREAM_1000_MS: {(time.perf_counter() - t0) * 1000:.2f}")

    bad_stream = "\n".join([
        "[1,2,3]",
        '"just a string"',
        "42",
        json.dumps({"event": "init", "init": "not_a_dict", "conversation_id": "abc"}),
        json.dumps({"event": "step_update", "step_update": [1, 2]}),
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "duration_seconds": "bad", "usage": {"total_tokens": "oops"}, "response": "recovered"}}),
        "{truncated",
    ])
    out_bad = b._consume_stream_frames(io.StringIO(bad_stream), None, None, stop_on_result=False)
    assert out_bad[2] == "recovered" and out_bad[6] is True and out_bad[3] == 0.0 and out_bad[4] == 0
    print("MALFORMED_AND_NONDICT_JSON: PASS")


def test_no_auto_replay_after_tool_started() -> None:
    orig_sf = config.SESSION_FILE
    with tempfile.TemporaryDirectory() as td:
        # Isolate session state so the user's real session.json (e.g., over MAX_SESSION_TOKENS)
        # never triggers reset_session() before the fake persistent worker runs.
        config.SESSION_FILE = Path(td) / "session.json"
        try:
            b = JarvisBrain()
            b._persistent_disabled = False

            class _FakeStdin:
                def __init__(self, out_q: queue.Queue) -> None:
                    self._q = out_q

                def write(self, data: str) -> int:
                    # Emit tool step + EOF only AFTER the prompt is actually written
                    self._q.put(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "desktop_click"}}) + "\n")
                    self._q.put(None)
                    return len(data)

                def flush(self) -> None:
                    pass

                def close(self) -> None:
                    pass

            class _FakeProc:
                def __init__(self, out_q: queue.Queue) -> None:
                    self.stdin = _FakeStdin(out_q)
                    self.stdout = io.StringIO("")
                    self.stderr = None
                    self.pid = 999999

                def poll(self):
                    return None

            q: queue.Queue = queue.Queue()
            b._agy_proc = _FakeProc(q)  # type: ignore[assignment]
            b._agy_q = q
            b._agy_proc_model = b.model
            b._agy_proc_effort = b.effort

            called_oneshot = {"n": 0}
            orig_popen = __import__("subprocess").Popen
            orig_kill = b._kill_proc_tree

            def _fail_if_replayed(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == str(config.AGY_BIN):
                    called_oneshot["n"] += 1
                    raise AssertionError("Prompt must NOT be auto-replayed after a tool call started!")
                return orig_popen(cmd, *args, **kwargs)

            import brain as brain_mod
            brain_mod.subprocess.Popen = _fail_if_replayed  # type: ignore[assignment]
            b._kill_proc_tree = lambda _proc: None  # type: ignore[method-assign]
            try:
                reply = b.ask("Click something", allow_local_fastpath=False)
            finally:
                brain_mod.subprocess.Popen = orig_popen  # type: ignore[assignment]
                b._kill_proc_tree = orig_kill  # type: ignore[method-assign]

            assert called_oneshot["n"] == 0
            assert reply.source == "error" and reply.retryable is False
            assert "may be incomplete" in reply.text.lower()
            print("NO_AUTO_REPLAY_AFTER_TOOL: PASS ->", reply.text)
        finally:
            config.SESSION_FILE = orig_sf


def test_cancel_race_at_turn_start() -> None:
    b = JarvisBrain()
    # Hold _agy_lock on a helper thread, confirm cancel_current() does NOT block on it
    lock_held = threading.Event()
    release_lock = threading.Event()

    def _hold():
        with b._agy_lock:
            lock_held.set()
            release_lock.wait(timeout=2.0)

    t_hold = threading.Thread(target=_hold, daemon=True)
    t_hold.start()
    assert lock_held.wait(timeout=1.0)

    # Snapshot epoch right as a new turn would start
    turn_epoch = b._snapshot_cancel_epoch()

    # Stop arrives while _agy_lock is held -> must return quickly and invalidate turn_epoch
    t0 = time.perf_counter()
    b.cancel_current()
    cancel_ms = (time.perf_counter() - t0) * 1000
    assert cancel_ms < 200.0, f"cancel_current blocked on _agy_lock ({cancel_ms:.1f}ms)"
    assert b._is_cancelled(turn_epoch) is True

    release_lock.set()
    t_hold.join(timeout=1.0)

    # Once the turn acquires _agy_lock, it must immediately see it was cancelled
    reply = b._run_agy_persistent("should not run", False, None, None, cancel_epoch=turn_epoch)
    assert reply is not None and reply.source == "local" and "cancelled" in reply.text.lower()
    print(f"CANCEL_RACE_AT_TURN_START: PASS cancel_ms={cancel_ms:.2f}")


def test_offline_error_from_stderr() -> None:
    b = JarvisBrain()
    raw_err = 'invalid model selection (--model "gemini-4-hydrogen-low" --effort ""): model gemini-4-hydrogen-low is not recognized'
    stderr_hint = 'FetchAvailableModels failed: proxyconnect tcp: dial tcp 127.0.0.1:9: connectex: No connection could be made because the target machine actively refused it.'
    msg = b._format_cool_error(raw_err, stderr_hint=stderr_hint)
    assert "offline" in msg.lower(), msg
    print("OFFLINE_FROM_STDERR: PASS ->", msg)


def test_secret_redaction_and_atomic_session() -> None:
    b = JarvisBrain()
    fake_key = "AIza" + "X" * 25
    red = _redact_secrets(f"timeout with {fake_key} and Bearer abcdefghijklmnopqrst")
    assert fake_key not in red and "abcdefghijklmnopqrst" not in red and "[REDACTED]" in red
    tmsg = b._format_cool_error("timed out: i/o timeout api_key=supersecret123")
    assert "supersecret123" not in tmsg and "timed out" in tmsg.lower()
    print("SECRET_REDACTION: PASS")

    orig_sf = config.SESSION_FILE
    with tempfile.TemporaryDirectory() as td:
        config.SESSION_FILE = Path(td) / "session.json"
        b._save_session()
        assert config.SESSION_FILE.exists() and not (Path(td) / "session.json.tmp").exists()
        config.SESSION_FILE.write_text("[corrupt_list]", encoding="utf-8")
        b._load_session()
    config.SESSION_FILE = orig_sf
    print("ATOMIC_SESSION_SAVE_AND_CORRUPT_LOAD: PASS")


def test_local_fastpath() -> None:
    b = JarvisBrain()
    t0 = time.perf_counter()
    r = b.try_local_command("what time is it")
    assert r is not None and r.source == "local"
    print(f"LOCAL_FASTPATH: PASS {(time.perf_counter() - t0) * 1000:.3f}ms")


if __name__ == "__main__":
    test_stream_parser_and_malformed_frames()
    test_no_auto_replay_after_tool_started()
    test_cancel_race_at_turn_start()
    test_offline_error_from_stderr()
    test_secret_redaction_and_atomic_session()
    test_local_fastpath()
    print("ALL_PHASE6_UNIT_TESTS: PASS")
