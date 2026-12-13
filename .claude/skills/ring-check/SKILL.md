---
name: ring-check
description: Verify fleetctl's inward-only dependency rule — run the architecture test, then check the gaps it does not cover (newer device vocabulary in core/, agent/ and mcp/ reaching packs directly). Use after a change crosses rings, before a commit that touches core/, agent/ or mcp/, or when asked whether the ring rule still holds.
allowed-tools: Bash(uv run pytest tests/unit/test_architecture.py *) Bash(bash .claude/skills/ring-check/scripts/ring_gaps.sh)
---

# Ring check

Run both steps from the repo root and report every hit with `file:line`.

## 1. Run the test that enforces the rule

```bash
uv run pytest tests/unit/test_architecture.py -v
```

It is AST-based, so it holds for modules that fail to import. It asserts that `core/` imports nothing
outward, apps and device packs never import each other, a pack composes only `packs.android` or
`packs.posix`, a shared base has no entry point, and `core/` identifiers and runtime string literals
carry none of the terms in `FORBIDDEN_IN_CORE`. Docstrings and comments are exempt on purpose: the
rule is about coupling, not vocabulary.

If it is green, those rules hold — do not re-grep for them by hand.

**Check:** the test passed, or every failure is listed with `file:line`.

## 2. Check the gaps the test does not cover

```bash
bash .claude/skills/ring-check/scripts/ring_gaps.sh
```

It checks what the test cannot see:

- device vocabulary in `core/` Python that `FORBIDDEN_IN_CORE` does not list yet — it reads the test's list and adds every pack and app id from `pyproject.toml`, so a new pack is covered automatically;
- data files under `core/` (`.yml`, `.yaml`, `.json`, `.toml`) naming a pack or app id — the test parses only Python, so a built-in workflow that names an app step goes unseen;
- `agent/` and `mcp/`, which no architecture test scans, importing a pack or app directly.

Exit 1 means one of those found something. Mentions of pack or app ids in `agent/` and `mcp/` are listed for review only; most are docstrings naming a workflow.

The script is a minimum, not a full audit. If the change under review touches something it does not cover — a new non-Python file type, dynamic imports, a new top-level package — check that by hand too.

**Check:** for each hit, name the pack it should move to, or say why it is not a violation.

## If something fails

| Symptom | Meaning | Do |
|---|---|---|
| Vocabulary or import test fails in `core/` | a vendor quirk leaked into the kernel | move it to the pack that has the quirk, as data in `data/*.yml` |
| `ring_gaps.sh` finds a term in `core/` code | the term belongs in `FORBIDDEN_IN_CORE` | propose adding it to the test, and move the code |
| a `core/` data file names a pack or app id | app or vendor knowledge shipped from the kernel | move the file to the owning pack or app (e.g. a Kodi workflow under `apps/kodi/data/`), or record why core must ship it |
| Direct import in `agent/` or `mcp/` | the same bug one ring out | route through the registry; propose extending the test to scan that ring |
| Script exits 2 | not at the repo root | `cd` to the repo root and re-run |

Use the `fleetctl-architecture` skill for what belongs in which ring.
