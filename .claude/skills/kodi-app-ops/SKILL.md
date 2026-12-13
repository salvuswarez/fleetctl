---
name: kodi-app-ops
description: Kodi behaviour verified against real hardware — settings that write correctly and never take effect, what a gold build carries that it should not, caches a deploy does not invalidate, and what can and cannot be delivered into a profile. Use when working in apps/kodi, changing a profile recipe or transform, or debugging a deploy that reported success and changed nothing.
---

# Kodi App Operations

Everything here was observed on a device. The unifying symptom is **the step said it worked and
nothing changed** — Kodi is unusually good at accepting a change and ignoring it.

A Kodi deploy is not verified done when the transfer step reports success. It is verified when the
on-device result is re-read and shown to reflect the new state.

## Where to look

Read only the file that matches the problem.

| Symptom or task | Read |
|---|---|
| A setting is written and has no effect; `default="true"`; cache size settings; a stripped setting is missing on reapply | `settings.md` |
| A gold build carries capture-device hardware; a build lands on the wrong device class; stale caches after deploy; what a profile can and cannot carry | `builds.md` |
| Library sources, scraping, network dependence; TMDbHelper navigation | `library.md` |
| Arctic Fuse 3 skin limits and widgets | `arctic-fuse.md` |
| A download does nothing | below |

## Triaging a download that does nothing

An Umbrella download producing no file, no error and no `kodi.log` line has **two** unrelated causes,
and hours went into device, path, permission, keymap and Flatpak theories for both. Neither was ever
the problem.

1. **A confirm dialog is waiting.** `doDownload(..., no_confirm=False)` shows a prompt and does
   nothing until accepted. Dismissing it is not a failure, so there is no file, no error and nothing
   logged — silence meaning "waiting" reads as silence meaning "broken". The same link that had
   "failed" repeatedly downloaded all 370MB the moment the prompt was accepted.
2. **The magnet will not resolve.** `sourcesResolve` pushes the magnet to the debrid service, waits,
   fails, deletes the torrent and returns nothing; `download()` then raises on the empty URL and a
   bare `except` prints the traceback to **stderr, not the Kodi log**. A source shown as `unchecked`
   still offers Download — the menu only hides it for `UNCACHED` — so "Download is offered" does not
   mean "this will resolve".

Cheapest-first ladder:

1. **Look for a blocking dialog** — `DialogConfirm.xml` in `kodi.log`. When a Kodi action produces no
   output at all, a waiting dialog comes before any fault theory.
2. **Read `temp/umbrella.log`**, with `debug.enabled` *and* `debug.level` both set (two separate
   settings under the addon's Debugging category). It logs the resolved URL and destination on
   success, and the resolution failure otherwise.
3. **`curl -sI <resolved url>`** — the downloader aborts without a usable `Content-Length`.
4. **Only then** suspect paths or permissions, and test them from **inside** the sandbox
   (`flatpak run --command=touch tv.kodi.Kodi <path>`) — a host shell can write where the sandbox
   cannot.
5. If the magnet will not resolve, try another source.

Download is only reachable through the "Source Select" player; "Auto Play" resolves and plays
immediately and never shows sources.

## Related

- `.claude/skills/adb-device-ops/SKILL.md` — why a failed device command reports success.
- `.claude/skills/pack-authoring/SKILL.md` — where a fact becomes pack or recipe data.
- `.claude/rules/apps.md` — the ring rules this all has to live inside.
