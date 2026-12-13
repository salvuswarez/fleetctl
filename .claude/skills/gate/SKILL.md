---
name: gate
description: Run fleetctl's quality gate (black, isort, strict mypy, pytest with coverage) exactly as CI does, and fix what it reports. Use in this repo instead of the global py-quality-gate — after changing code, before a commit, or when asked to make the gate pass.
---

# fleetctl gate

This is exactly what CI runs on Python 3.12 and 3.13; green here should mean green there.

1. Format in place: `uv run black src tests && uv run isort src tests`.
2. `uv run mypy` — must report no issues; strict mode stays on.
3. `uv run pytest --cov=src --cov-report=term-missing` — all green. `tests/unit/test_architecture.py`
   is part of this run and carries the ring rule, absolute imports, and docstring coverage.
4. Fix what failed and re-run from the failing step. Stop and report after three attempts at the same
   failure rather than looping.

Report what changed and the final result of each step.
