"""Live Phase 6 tests against agy.exe (harmless prompts, no secrets).

Run manually:
    python tests/test_phase6_live.py
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from brain import JarvisBrain


def run_turn(b: JarvisBrain, prompt: str, label: str, on_first_token=None):
    t0 = time.perf_counter()
    ttft = [None]
    statuses: list[str] = []
    chunks = [0]

    def on_token(delta: str) -> None:
        chunks[0] += 1
        if ttft[0] is None:
            ttft[0] = round((time.perf_counter() - t0) * 1000, 1)
            if on_first_token is not None:
                on_first_token()

    def on_status(st: str) -> None:
        statuses.append(st)

    reply = b.ask(prompt, on_status=on_status, on_token=on_token, allow_local_fastpath=False)
    total_ms = round((time.perf_counter() - t0) * 1000, 1)
    model_ms = round(reply.duration_seconds * 1000, 1) if reply.duration_seconds else 0.0
    print(
        f"\n[{label}] source={reply.source} total_ms={total_ms} ttft_ms={ttft[0]} "
        f"chunks={chunks[0]} tokens={reply.tokens} alive={b.get_status()['persistent_alive']}"
    )
    if statuses:
        print(f"  statuses: {statuses}")
    print(f"  reply: {reply.text[:180]!r}")
    return reply


def main() -> None:
    b = JarvisBrain()
    b.reset_session()

    # 1. Cold start (CLI + MCP init + model)
    run_turn(b, "Reply with exactly the single word: ALPHA", "TURN_1_COLD")

    # 2. Warm reuse (model only)
    run_turn(b, "What single word did I just ask you to reply with? Reply with that word only.", "TURN_2_WARM")

    # 3. Interrupt AFTER the first token arrives
    cancel_elapsed = [None]

    def _cancel_on_first_token() -> None:
        def _do_cancel() -> None:
            t_c = time.perf_counter()
            b.cancel_current()
            cancel_elapsed[0] = round((time.perf_counter() - t_c) * 1000, 1)
        threading.Thread(target=_do_cancel, daemon=True).start()

    r_int = run_turn(
        b,
        "Count from 1 to 200 slowly, one number per line, with no skipping.",
        "INTERRUPT_AFTER_FIRST_TOKEN",
        on_first_token=_cancel_on_first_token,
    )
    print(f"  cancel_after_first_token_elapsed_ms={cancel_elapsed[0]} source={r_int.source}")

    # 4. Kill agy.exe cleanly after tests
    b.close_persistent_agy()
    print("\nDONE alive_after_close=", b.get_status()["persistent_alive"])


if __name__ == "__main__":
    main()
