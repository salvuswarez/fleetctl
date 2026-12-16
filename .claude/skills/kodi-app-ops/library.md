# Kodi: Library and navigation

## The library is fleet-wide and needs the network

`advancedsettings.xml` points the video library at MySQL on the router. Two consequences:

- **Library views require the network.** Offline, Kodi cannot reach the database, so the library and
  every `library://` smartlist — including Arctic Fuse's *Recently Added* rows — are unavailable.
  Putting downloads in the library defeats the reason for downloading them.
- **The library is shared.** Scraping a device-local path writes entries every other device can see
  and none can open.

Device-local media belongs in `userdata/sources.xml` only, browsed through **Videos → Files**: local,
no network, per-device. Content type and scraping deliberately unset. Before adding any source to a
Kodi library, check `advancedsettings.xml` for a shared `<videodatabase>`.

**The Deck is the exception: it is local-only.** It travels, so `profiles/deck.yml` strips every
home-network reference the gold capture carries. `<videodatabase>` is not the only one, and
removing it alone still leaves the device dialing home:

| Reference | Reaches | Removed by |
|---|---|---|
| `advancedsettings.xml` `<videodatabase>` | MariaDB | `remove_advanced_settings` |
| `service.watchedlist` `db_format=1` (0 = File, 1 = MySQL) | MariaDB, at start and every 24h | `apply_settings` |
| `sources.xml` video sources (four: each share under two names) | SMB | `remove_network_sources` |
| TMDbHelper / Umbrella .strm library paths; TMDbHelper rewrites them nightly | SMB | `apply_settings`, repointed to the SD card |
| `passwords.xml`, `mediasources.xml`, `wakeonlan.xml` | SMB login, router | `remove_files` |
| `powermanagement.wakeonaccess` | wake-on-LAN to the router | `apply_settings` |

The cost: the Deck's library and watched state live in `userdata/Database/`, and a deploy replaces
`userdata/` wholesale, so **they reset at every redeploy**. `kodi.watched_pull` / `kodi.watched_push`
copy watched state across on demand (build-stages S9).

**Most watched state is not library state.** Viewing started from TMDbHelper and played through a
provider is never a library item. Kodi records it as a `files` row keyed by the exact `plugin://` play
URL (plus a type-1 `bookmark` for resume), in `MyVideos<N>` — on MariaDB for the home fleet. The
`service.watchedlist` addon reconciles library items only and never sees these. So "watchedlist synced
and nothing changed" on the Deck is expected: its library is empty, and the ticks that matter come from
the plugin rows. Kodi looks a tick up by the **exact** URL, and TMDbHelper's menus use
`plugin://plugin.video.themoviedb.helper/?info=play&tmdb_type=tv&tmdb_id=<show>&season=<s>&episode=<e>`
(`tmdb_type=movie&tmdb_id=<id>` for a film) — so a library-less device ticks nothing watched from the
library or through Umbrella unless it is re-keyed onto that URL, which `kodi.watched_pull` does. Even then, a play count from `files` is filled only in the **Videos window**; hub rows, widgets and info dialogs tick only a library item, so the pull also rebuilds home's `.strm` library in the device's TMDbHelper library folders and pre-writes each file's play count for the next scan. Home's addon schema is `watchedlist` (lowercase); `WatchedList`, the addon default, is
refused as an unknown database. When a new capture gains another
network reference, the test that guards this is `tests/unit/apps/test_kodi_local_only.py`; extend
its fixture from a real build, not from memory.

That backend is Entware-hosted MariaDB (3306) and SMB (445) on the router, and it fails independently
of fleetctl — so a Kodi symptom that looks like a deploy bug ("watchedlist won't sync", "library is
empty") is very often the shared infrastructure being down. TCP-test both ports on the router before
debugging the pipeline. Three traps when it is down:

1. The init script redirects all output to `/dev/null`, so a failed start produces no visible error
   and `status` just says "not running". Run the daemon binary directly to see why.
2. The Android devices run an always-on VPN tunnel, so testing connectivity *from* a device cannot
   distinguish "server down" from "device can't route there". Test from a machine outside the tunnel.
3. `/opt` is a symlink into a ramdisk that a firmware update wipes, along with the `post-mount` script
   that relinks it at boot — and `post-mount` only runs when JFFS custom scripts are enabled, a toggle
   a firmware update has been seen to silently reset. Check that the toggle is on before concluding
   the symlink is the whole story. A reboot alone does not fix either; the broken state is the
   post-reboot steady state.
4. **An SMB logon failure is usually a missing account, not a service fault.** The router's Samba
   accounts live in the `acc_list` nvram variable, and nvram is persisted to a small UBI volume
   (`/data`, mtd `data`). When that volume runs out of spare erase blocks — check
   `/sys/class/ubi/ubi1/{bad_peb_count,reserved_for_bad}`; `reserved_for_bad = 0` with a nonzero bad
   count is terminal — UBIFS remounts it read-only, every `nvram commit` fails with
   `wlcsm_nvram_commit: could not open nvram file`, and a JFFS restore can silently empty `acc_list`.
   The tell is an inconsistent nvram: `acc_num` and `acc_webdavproxy` still name the account while
   `acc_list` is zero bytes, so the web UI *lists* the account but refuses to edit it, and
   `/etc/samba/smbpasswd` is regenerated without it. `smb.conf` still shows it under `valid users`,
   because those lists come from `.__<user>_var.txt` files on the USB drive, which survive.

   Recovering it needs no nvram write: `/etc` is a symlink to tmpfs, so append the user to
   `/etc/passwd` and `/etc/group` and run `/usr/sbin/smbpasswd <user> <password>`. **Do not restart
   Samba afterwards** — the ASUS init script regenerates `passwd` and `smbpasswd` from the empty
   `acc_list` and undoes it. The smbpasswd backend is read per-authentication, so no restart is
   needed; to reload `smb.conf` alone, kill and relaunch `smbd -D -s /etc/smb.conf` by hand rather
   than calling `service restart_samba`. To survive reboots, re-apply from a Merlin
   `/jffs/scripts/service-event-end` hook — `/jffs` is a separate jffs2 partition and stays writable
   when `/data` does not.

**Do not verify any of this from a Windows client.** The router runs **Samba 3.6.25**, whose
`max protocol = SMB2` means SMB 2.0.2. Windows 10/11 have SMB1 removed and will not complete a
session against it: TCP connects, the redirector aborts before negotiate, and *every* share —
including `IPC$` — returns `System error 67, The network name cannot be found`, with nothing at all
in the server log. That failure is the Windows redirector and says nothing about the share. Kodi
ships its own libsmbclient and talks to Samba 3.6 fine, so a Kodi device is the only meaningful test.

## Navigation is TMDbHelper-first

Every hub row, link and menu entry in Arctic Fuse is a TMDbHelper node or widget. Provider addons
(Umbrella, The Crew) are invoked as **players** from TMDbHelper's player dialog and are never browsed
directly. This decides where a UI change belongs:

- What appears in a playback menu comes from TMDbHelper's players
  (`userdata/addon_data/plugin.video.themoviedb.helper/players/*.json`), not the provider's own menu
  settings. Those JSONs are whole files, so `ShipFiles` can deliver them.
- A provider's context-menu options are effectively **dead configuration** — those menus are never
  reached.
- A provider setting still matters when it changes what the provider *does* once invoked (scraping,
  debrid, downloads), just not what is shown.

Reaching for the skin or the hub layout to add a menu entry is the wrong layer.
