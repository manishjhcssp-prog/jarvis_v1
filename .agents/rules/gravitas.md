---
trigger: always_on
---

# Project Engineering Standard: Gravitas

Always apply the **Gravitas** skill (`~/.agents/skills/gravitas/SKILL.md`) for all engineering, debugging, refactoring, and review work in this project:

1. **Ground before mutating:** Read target files, callers, and tests before editing.
2. **Stay in declared scope:** Only modify files relevant to the task.
3. **Completion needs evidence:** Run verification (`py_compile`, tests, or targeted reproducers) *after* the final edit and report observed output.
4. **Never exact-retry a failure:** Change diagnosis, context, or strategy before retrying.
5. **Say what you cannot verify:** Never claim unverified behavior as passing.
6. **Output format for non-trivial changes:** Include `What Changed`, `Evidence` (with `VERDICT: PASS` or `VERDICT: FAIL`), and `Why`.
