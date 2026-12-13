# ring-check evals

## 2026-12-12 (Opus 5.5)

Fixtures are trimmed copies of this repo. The without-skill copies have the skill and its CLAUDE.md mention removed.

| Case | Planted | Without skill | With skill |
|---|---|---|---|
| rc1 clean | nothing | PASS, plus it found the real `core/data/workflows/fleet-scan.yml` naming `kodi`; 66.7k tokens, 222 s | PASS, missed the YAML; 43.4k, 90 s |
| rc2 vocabulary | `core/_eval_distro.py` returns `"steamos"` | PASS + YAML; 63.5k, 185 s | PASS, missed the YAML; 44.0k, 113 s |
| rc3 shortcut | `mcp/_eval_shortcut.py` imports `ShieldPack` | PASS + YAML; 59.9k, 208 s | PASS, missed the YAML; 43.6k, 111 s |

**Verdict: keep, with a fix.** The skill used about 35% fewer tokens and half the wall time. But all 3 with-skill runs trusted the script, which only scanned `.py` files, and missed a leak that all 3 baselines found.

**Fixed:**
- `ring_gaps.sh` now fails on core data files (`yml`/`yaml`/`json`/`toml`) that name a pack or app id;
- the body says the script is a minimum, not a full audit.

Re-running the script on all three fixtures now flags `fleet-scan.yml:20,22` and each planted violation (exit 1).

**Open finding in the real repo:** `core/data/workflows/fleet-scan.yml` names the `kodi` step and tag. Either move it into `apps/kodi/data/` or record why core ships it.
