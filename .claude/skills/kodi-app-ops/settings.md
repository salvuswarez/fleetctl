# Kodi: Settings that write but do nothing

## Settings that write correctly and do nothing

### `default="true"` discards the value

`default="true"` asserts the value equals the addon's (or Kodi's) default, and Kodi is free to discard
a setting marked that way on load. Writing a non-default value without clearing the attribute leaves
a file that greps back exactly as intended and has no effect:

```xml
<setting id="downloads" default="true">true</setting>   <!-- ignored -->
<setting id="downloads">true</setting>                  <!-- applied -->
```

**There are two independent writers and both had to be fixed** — which is the whole reason this bug
reappeared after being fixed once:

| Writer | Where | Role |
|---|---|---|
| `_apply_file` | `apps/kodi/device_config.py` | per-device reapply |
| `ApplySettings` | `apps/kodi/transforms/settings.py` | build-time transform |

Both now `attrib.pop("default", None)` whenever they change a value, and a test asserts the attribute
is gone. Settings already non-default carry no attribute, which is why per-device `videoplayer.*`
overrides worked while the first attempt at Umbrella's `downloads` did not.

The transforms only rewrite a file when a value actually changes, so **re-running will not repair an
already-correct-looking value** — reset the setting first, then apply. If a third settings writer is
ever added, this is the first thing to check.

### Kodi 21 moved the cache out of `advancedsettings.xml`

Kodi 21 Omega moved caching into GUI settings. The `<cache>` block is still parsed without complaint
and **does nothing**. Measured on Kodi 21.3:

| Where | Value | Effect |
|---|---|---|
| `advancedsettings.xml` `<cache><memorysize>` | 150MB | **inert** |
| `guisettings.xml` `filecache.memorysize` | 32MB | live |

A profile carrying careful cache tuning was actually running a 32MB cache. Tune through
`apply_settings` on `guisettings.xml` (`shield.yml` sets `filecache.memorysize` to 200). The same
applies to `filecache.buffermode`, `filecache.readfactor`, `filecache.chunksize`. Kodi 21.3
allocates `memorysize` **once** per stream (`FileCache.cpp`; the 3x rule is from older versions).

**A recipe that omits a setting does not leave it at the default.** The capture's value rides along:
gold named no cache size, so sticks ran the Shield's 200MB. Name anything that must differ by device.
The same leak set `videoscreen.limitgui` to 9999 (unlimited), and a Shield drew its menus at 4K.

Do not add a `<cache>` block to `advancedsettings.xml`, and do not trust one you find there — check
the Kodi version first. That file is still load-bearing: on this fleet it holds the MySQL
`<videodatabase>` block, so it must be **merged into, never replaced**.

### Frame-rate matching and "Sync playback to display" do not mix on a Fire TV stick

Observed 2026-12-25 on an AFTKA (Fire OS 9, Kodi 21.3). Kodi sees 23.976/24Hz modes only when Fire
OS's **Match Original Frame Rate** is on. With it on and `videoplayer.usedisplayasclock` true, a 24fps
film opened, switched the display, and stayed at 0:00 while `kodi.log` filled with
`OutputPicture - timeout waiting for buffer`. With sync off, the same film played. Check that the
playback *position* advances: the display switching proves nothing. Set it per device in
`vars.kodi.settings` (`guisettings.xml`), because the shared build carries sync on.

Umbrella caches each title's filtered source list (`cache.providers`, 48h here), so a changed quality
limit does nothing for a title searched before it. Test with a title nobody has searched.

### A stripped setting must be creatable on reapply

`StripDeviceSettings` removes hardware-specific settings from a build and `kodi.apply_device_config`
puts each device's own values back. The two only compose if reapply can **create** a setting that is
not in the file — the settings a device most needs to override are precisely the ones the strip
removed. `_apply_file` originally skipped an absent setting, silently reducing per-device display
calibration to a no-op. It now creates the element.

`kodi.deploy` reapplies `vars.kodi` itself (since 0.3.50). It used to be only the workflows' next
step, so a deploy started on one device lost that device's settings and still reported success.

**Still open:** `apply_overscan` (`apps/kodi/device_config.py`) has **no production caller**. It is
defined and unit-tested and nothing invokes it, so `overscan` in `vars.kodi.display` is recorded by
`kodi.read_display`, accepted by `validate_display`, and never applied — the config key promises
behaviour that never runs. Overscan also lives inside the `<resolutions>` calibration blocks, which
the strip removes and only Kodi regenerates, so applying it needs Kodi to have launched at least once
after a deploy.

When adding anything that removes content from a build, check what is supposed to put it back and
confirm that path can handle absence.
