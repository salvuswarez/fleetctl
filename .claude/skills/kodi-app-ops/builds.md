# Kodi: Builds, caches and profile delivery

## A gold build carries the capture device's hardware

`kodi.build` produces one artifact for the whole fleet, but the `userdata/guisettings.xml` inside it
comes verbatim from **one device's** capture:

| Setting | What a Fire Stick capture contributes |
|---|---|
| `videoscreen.resolution` | a *mode index*, meaningless on other hardware |
| `<resolutions>` calibration | 21 blocks, every one with `<refreshrate>0.000000</refreshrate>` |
| `audiooutput.audiodevice` / `passthroughdevice` | Android AudioTrack device strings |
| `audiooutput.passthrough` | `true`, explicitly set |

Across identical sticks this is invisible. Deployed to a Steam Deck it produced zero calibration
entries matching the real panel, and Kodi died with **SIGFPE** seconds into a 4K HEVC 23.976fps
stream. Kodi self-heals *some* of it — `ValidateOutputDevices` rewrites the audio device strings at
startup — but not `videoscreen.resolution`, the calibration blocks, or `audiooutput.passthrough`.

`StripDeviceSettings` (`apps/kodi/transforms/device_settings.py`) now runs in **every** build, between
`prune_addons` and `apply_settings`, driven by `strip_device_settings` in the recipe. It is
unconditional — no recipe can opt out by omission — because `apply_device_config` only *overlays*
`device.vars.kodi` and returns early for a device with no vars. Overlaying is not neutralising, so a
newly-added device used to inherit the capture source's hardware silently.

Side effect worth knowing: a device with no `vars.kodi.display` now gets Kodi's own detection rather
than the gold stick's overscan. Correct, but a behaviour change for any Fire Stick that relied on the
inheritance.

The SIGFPE's faulting instruction was never confirmed — `coredumpctl` reported the corefile
inaccessible and Kodi's crashlog says gdb is not installed. Zero refresh rate in the matched
calibration entry is strong circumstantial evidence, not proof. The fix removes the class regardless.

## A build must match the device it lands on

`registry.discover()` loads packs with `entry.load()()` — **no arguments** — so the one registered
`KodiApp` is always `KodiApp(profile="gold")` and its `profile` parameter is reachable only by code
that builds its own instance. Nothing in the HA path does, so a Steam Deck capture built through the
panel produced a **gold** image: ARM binaries the Deck cannot execute, plus the display settings
behind the SIGFPE. It looked like it worked.

Profile resolution therefore lives where the knowledge is:

- The **device pack** declares `app_profiles` (`{"kodi": "deck"}`) — hardware is the reason, so the
  pack that knows the hardware states it.
- The **composition root** (`cli/main.py:_transforms_for`) resolves it, because the decision needs the
  artifact store, the inventory and the pack, and no single ring holds all three. Order: explicit
  flag, then `device.vars.kodi.profile`, then the pack default.
- The **app pack** gains `transforms_for(name)` and stays device-agnostic.

The resolved name is written onto the build's metadata, and `deploy` uses it twice: it refuses a build
shaped for other hardware, and when no build is named it picks the newest one **matching this
device's profile** rather than the newest overall. Both matter because `kodi-refresh` deploys to a
mixed fleet without naming a build — publishing one Deck build made it the newest, and every Fire
Stick would have received it.

**An identical build is reused, not remade.** `kodi.build` records a `fingerprint` of the capture's name,
the recipe as resolved, the per-transform config, the fleetctl version and every file in the Kodi pack,
and returns the newest build for the profile when it matches. Only the newest: `kodi-refresh` deploys
without naming a build, so reusing an older one would send devices something else. Anything a build
starts to depend on must go into the fingerprint, or a stale build is reused silently. To force a new
build, delete the old one.

**A build made for another device must say so.** By default a build takes the recipe of the device
that was *captured*. Apply Gold from a Fire TV to the Shield therefore produced a `gold` build; the
deploy that followed named no build, passed over it as the wrong profile, and restored the Shield's
own day-old `shield` build — reporting success, with older addons. Two fixes, both needed:

- `kodi.build` takes `target_device`, which outranks the source device (an explicit `profile` still
  outranks both). The panel sends the Apply Gold target.
- A chained deploy names the build by the `build` fact the build step now reports, so a mismatch
  fails loudly instead of resolving to something else. A deploy that does pick for itself logs the
  build it chose and every newer one it passed over.

A Fire TV capture can carry 32-bit ARM binary addons (`inputstream.adaptive`, `inputstream.rtmp`,
`pvr.iptvsimple` on the AFTS). Whether a 64-bit Kodi can load them is `_require_runnable`'s call at
deploy, before any transfer — expect it to refuse rather than to ship them broken.

## Caches the deploy path does not invalidate

Two instances of one shape: content is replaced, an index that describes it is not.

- **`Textures13.db` survives a thumbnail prune.** Pruning `userdata/Thumbnails` without
  `userdata/Database/Textures13.db` (and its `-wal`/`-shm` siblings) leaves a database confidently
  pointing at files that no longer exist. A freshly-deployed 1.7GB-RAM Fire Stick logged 87
  `"DoWork - Direct texture file loading failed"` entries at startup, each triggering a background
  re-cache. `CAPTURE_EXCLUDE` in `apps/kodi/spec.py` now lists the directory and all three
  `Textures13.db*` files adjacent, with a comment, so a future edit does not split them again.
- **Arctic Fuse compiles its shortcut config.** A hub-layout deploy can transfer byte-correctly and
  still render the old layout, because the skin's compiled shortcut XML cache only regenerates under
  specific conditions and does not invalidate just because the source config changed. **Still open:**
  `apps/kodi/transforms/hub_layout.py` writes the skin's `skinvariables-shortcut-*.json` from
  `data/hubs/*.yml`, but nothing in that transform or the deploy path clears the compiled cache or
  forces a restart. Any workflow changing hub layout or HomeSwitcher slots must do both explicitly.

If a deployed device is reported unstable, diff the transferred config against the gold source before
assuming a config regression — and check `logcat` for a **multi-process death cluster** within the
same ~300ms window, which is Android's low-memory killer rather than an app bug. The texture storm
above was one of three compounding causes of a real low-memory kill; a dead MariaDB backend and
bloat apps in DNS-blocked retry loops supplied the other two.

## What can be delivered into a profile

Build transforms edit an extracted profile and `kodi.apply_device_config` sets `id`/value pairs inside
an existing settings XML. For a long time neither could **create a file**, so anything that is a whole
file had no home.

Closed for fleet-wide content — both wired into `apps/kodi/pack.py`'s chain:

| Transform | Module | Driven by |
|---|---|---|
| `ShipFiles` | `apps/kodi/transforms/files.py` | the recipe's `shipped.files` |
| `AddVideoSources` | `apps/kodi/transforms/sources.py` | the recipe's `add_video_sources.sources`, merged into the captured `sources.xml` |

**Still open: genuinely per-device files.** There is no mechanism, and the hazard is unchanged —
hand-placed files live under the state root, which `restore` replaces **wholesale**. Anything put on a
device by hand is gone at the next deploy, silently. If a file needs to differ per device, reaching
for `ShipFiles` is the wrong answer.
