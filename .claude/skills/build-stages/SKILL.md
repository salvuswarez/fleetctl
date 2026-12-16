---
name: build-stages
description: The S0–S9 build stages, what each contains, its exit criterion, and what is done so far. Use when starting work, deciding whether something is in scope yet, or checking whether a prerequisite stage has landed.
---

# Build Stages

`fleetctl` is built in stages, each with an exit criterion. Full detail: `docs/architecture.md` §14.

## Status

| # | Stage | Exit criterion | Status |
|---|-------|----------------|--------|
| **S0** | Repo bootstrap | CI green on an empty package | ✅ done |
| **S1** | Core kernel | `FakeTransport` + `LocalArtifactStore` run a trivial step end-to-end in tests, with audit records asserted | ✅ done |
| **S2** | First pack + first app | Parity: capture → build → deploy a real device, matching what `firestick_manager` produces | ✅ done |
| **S3** | Config-as-code + workflows | `fleetctl workflow run kodi-refresh --dry-run` prints a correct plan; `config <device>` explains every key | ✅ done |
| **S4** | Policy + audit hardening | A device marked protected cannot be reached by any actor without a config edit | ✅ done |
| **S5** | Shield Pro | One workflow deploys the same Kodi build to a Stick and a Shield | ✅ done, **verified on hardware 2026-08-12** |
| **S6** | MCP adapter | An agent completes `kodi-refresh` with per-step approval, fully audited | ✅ done |
| **S7** | HA cutover | Live panel runs on `fleetctl`; `firestick_manager` archived | ✅ done (2026-08-06) |
| **S8** | Later | `linux_host` + SSH; HTTP API if a consumer appears; `fleet.lock` | 🟡 in progress — SSH slice only |
| **S9** | Watched-list sync | `kodi.watched_pull` then `kodi.watched_push` round-trip a watched mark between the home MariaDB and a Deck on real hardware, losing no row on either side | 🟡 in progress — addon sync run on hardware 2026-12-16; plugin-play sync landed, not yet run on hardware |

## S8 in progress — what has landed and what has not

S8 as written bundles three unrelated things. Only the first is started:

| Slice | Status |
|-------|--------|
| `packs/posix` (shared SSH base) + `packs/linux_host` + `packs/steamdeck` | ✅ verified on a Steam Deck |
| HTTP API | ⬜ not started, and conditional — only "if a consumer appears" |
| `fleet.lock` | ⬜ not started |

`packs/posix` is the second shared base after `packs/android`, so
`SHARED_PACKS` in `tests/unit/test_architecture.py` is a tuple. A shared base
must have **no entry point** — that is what makes it a base rather than a
sibling, and a test asserts it.

A Steam Deck is claimed by `packs/steamdeck`, not `linux_host`: SteamOS mounts
`/` read-only and keeps applications in Flatpak sandboxes, so `linux_host`
declines `ID=steamos` rather than applying its writable-root defaults.
`linux_host` itself declares neither `STATE` nor `APPS` and remains unverified
against a plain Linux box.

Capture, build, deploy, per-device config, maintenance and cache trimming all
run against the Deck, in both directions, on real hardware (2026-08-06,
SteamOS 3.8.24). Three facts from that run are worth carrying:

- **The Flatpak state root has no `.kodi` subdirectory.** Kodi's profile
  members sit directly in `~/.var/app/{identifier}/data`. The guess that it
  mirrored Android's `.kodi` was wrong, and would have written a profile into a
  directory Kodi does not read. This is why `AppStateSpec` carries
  `app_roots: Mapping[str, str]` per platform — android maps to `.kodi`, linux
  to `""`, and an absent entry legitimately means "no subdirectory".
- **A Deck needs `writable_root: false` and `use_sudo: false`.** `/` is
  read-only and `sudo -n` fails, so `linux_host` declines `ID=steamos` outright
  rather than applying its writable-root defaults.
- **The `gold` build carries exactly three compiled objects, all ELF ARM
  32-bit** — `inputstream.adaptive`, `inputstream.rtmp`, `pvr.iptvsimple`.
  Nothing else is architecture-specific. Deploying `gold` verbatim to an x86_64
  Deck would shadow the Flatpak's own working engines with unloadable ARM ones,
  which is what `deck.yml` (`extends: gold`) exists to prune.

`steamdeck.check` also reports handheld facts — battery charge, status, cycles
and wear, the hottest thermal zone, and the microSD card's mount and free
space — through generic sysfs and `df -kP` readers in `packs/posix/actions.py`.
**Not yet verified on a Deck:** which battery fields Valve's fuel gauge
populates (`charge_*` or `energy_*`, whether `cycle_count` exists) is
unmeasured. Run `steamdeck.check` against a live Deck and replace the
verification note in `packs/steamdeck/data/health.yml` with what it reported.

## S9 — watched-list sync

Added by the owner on 2026-12-16. The Deck's Kodi runs with no home-network
dependency (`deck.yml` strips `<videodatabase>` and sets
`service.watchedlist` to local-file mode), so its watched history drifts from
the rest of the fleet's and is wiped by every redeploy. S9 closes that gap
**on demand**, never as a live connection: Kodi on the Deck stays offline.

Each step moves **two** kinds of record, because this fleet watches two ways:

| Viewing | Recorded in | Home copy |
|---|---|---|
| Library items (scraped from the share) | `service.watchedlist`'s own database | MariaDB `watchedlist` (lowercase: `WatchedList`, the addon default, is "Unknown database") |
| Everything played from TMDbHelper or a provider — most viewing | Kodi's `files`/`path`/`bookmark` rows for `plugin://` URLs | MariaDB `MyVideos131`, the fleet's shared library schema |

- `kodi.watched_pull` merges both home copies into the device: the addon's
  local file, and the device's own `userdata/Database/MyVideos<N>.db`. Run
  before travel, and after a redeploy.
- `kodi.watched_push` merges both back. Run after travel, and **before any
  redeploy**: a deploy replaces `userdata/` wholesale.

Both keep the newer row (`lastChange` for the addon, `lastPlayed` for plugin
plays) and delete nothing. Plugin-play sync touches only rows under a
`plugin://` path, never library rows, and picks the home schema matching the
device's own Kodi version, refusing when home has none of that name.

**What the first live runs settled (2026-12-16):**

- Addon-only sync worked end to end and changed nothing visible: the Deck's
  library is empty (wiped by every redeploy, never rescanned), so the addon
  had no library item to apply a row to. A show watched through TMDbHelper
  — "12 12 12" — was in neither the Fire Stick library nor `watchedlist`, only
  in `MyVideos131.files` as `plugin://plugin.video.themoviedb.helper/?info=play&tmdb_type=tv&tmdb_id=…&season=…&episode=…`.
  That is why plugin plays were added.
- Live `MyVideos131` held ~1,040 plugin plays against 843 addon rows.
- Plugin-play sync then ticked "12 12 12" on the Deck (a straight TMDbHelper
  play), but not Bad Monkey S2E1–2: ticked on the Shield from the **library**,
  and S2E2's only plugin rows were Umbrella URLs (two of them, the metadata blob
  having drifted between plays). A device with no library ticks an item only
  through TMDbHelper's play URL, so **a pull also re-keys home's watched library
  episodes and movies (by TMDb id from `uniqueid`) and its Umbrella plays (by the
  ids in the URL) onto TMDbHelper's URL**. On the live database that took the
  TMDbHelper rows offered from 410 to 1,515. A later push sends those rows home
  too, which is harmless: they only add ticks to home's TMDbHelper menus.

- Re-keying alone still drew no Bad Monkey tick: the rows were on the Deck
  at the exact URL (read back off its `MyVideos131.db`), but with no library
  TMDbHelper sets no play count itself, and Kodi fills one from `files` only in
  the **Videos window** (`CGUIWindowVideoBase::LoadVideoInfo` →
  `GetPlayCounts`) — never in a dialog, an info screen or a widget. So **a pull
  now rebuilds home's library on the Deck** (`apps/kodi/library.py`): the
  TMDbHelper `.strm`/`.nfo` tree generated from home's `path`/`files`/`episode`
  rows into the device's TMDbHelper library folders (no SMB copy), the root
  folders registered on their `path` rows with home's scraper and settings,
  and every watched file's `files` row written under the Deck path ahead of
  the scan. `videolibrary.updateonstartup` turns the tree into library items at
  the next Kodi start. Push maps library viewing back onto the same file at
  home, and only onto files home has. Live home: 937 `.strm` episodes (60
  `episode` rows have no file), 6 movies.

**Unverified until a live run:** that Kodi's scan reuses the pre-written
`files` rows (so library items arrive ticked), that the scan reads
TMDbHelper's bare-URL `.nfo`s offline from home, and that the Deck ticks a
*movie* from a re-keyed row.

## Six decisions that were open before S1 — five now settled

Full detail in `docs/architecture.md` §14 ("Open before S1").

| # | Decision | Outcome |
|---|---|---|
| 1 | `Transport.exec()` effect parameter | ✅ every mutating entry point takes `effect`, defaulting to `MUTATING` (fail-safe) |
| 2 | Split `StepContext` by step kind | ✅ `FleetStepContext` / `DeviceStepContext` / `TransformStepContext` |
| 3 | The app↔pack contract | ✅ `state` is the deep verb — the pack owns paths, archives, staging and free space; an app pack issues no transfer command |
| 4 | Config layering earlier than S3 | ✅ landed in S1 (`core/config/layering.py`) |
| 5 | Enforce the ring rule in CI | ✅ `tests/unit/test_architecture.py`, part of the gate |
| 6 | `Step` returns `StepResult` | ✅ carries `summary`, `artifacts`, `facts` |

All six are settled. Decision 3 resolved in favour of the deep `state` verb: an app declares an `AppStateSpec` (its platform identifiers, state subdirectory, members, exclusions) and the device pack resolves the path, builds the archive with whatever tooling actually works on that hardware, checks headroom, and verifies the result. This is what keeps `apps/kodi` from encoding the toybox `tar -z` quirk that a Shield must not inherit.

## Ordering rules

1. **S1 before everything.** Both `ArtifactStore` adapters land in S1 — the local one is what makes S2 testable at all.
2. **S4 before S6.** Policy and audit precede MCP. This is the only ordering in the plan that is hard to walk back: agent-facing tools over a fleet with no policy layer and no audit record.
3. **S2 is the honesty gate.** Parity against real hardware before any of the interesting work.
4. **S5 validates the design.** If adding the Shield requires touching `core/` or `apps/kodi/`, the seams are wrong — stop and fix rather than working around.
5. **S7 is a two-repo coordinated release** with its own deploy quirks (manual manifest bump, `scp`, restart, on a feature branch not `main`).

## Scope discipline

Do not build ahead of the current stage. Concretely:

- No empty `core/` subpackages with stub `__init__.py` files "ready for later."
- No abstraction whose second adapter does not exist yet in the same stage.
- No policy hooks before S4; no MCP surface before S6.

The architecture doc describes the destination. The stage table describes what is allowed to exist right now.

## Carried forward from `firestick_manager`

Hard-won behaviour that must survive the port intact (S2/S5):

| Behaviour | Lands in |
|-----------|----------|
| Netcat upload; listener cannot be backgrounded; md5 tail check | `AdbTransport.put()` |
| `tar cf` + separate `gzip`, never `tar czf` | `packs/firetv` quirk |
| Flat build archives (no `.kodi/` wrapper) | `apps/kodi` build |
| Single-archive transfer, never per-file sync | `apps/kodi` deploy |
| Size-scaled timeouts for transfer and unpack | `AdbTransport` |
| Working cancellation, debounced flush, restart handling | `core/operations` |
| Serial → MAC → address reconciliation; only overwrite on a real value | `core/inventory` |
| Device protection (situational, not a standing rule) | `core/policy`, as opt-in config |
