"""Moving watched history between the home database and a device that travels.

A device whose Kodi must work away from home keeps its watched history in a
local `service.watchedlist` file instead of on the home MariaDB, and so drifts
from the rest of the fleet. These two steps reconcile it on demand — before a
trip, after one, after a redeploy — without the device ever holding the home
database's address or password.

Each step moves two kinds of record, because this fleet watches two ways:

- library items, through the `service.watchedlist` addon's database (`watched.py`);
- everything played from a TMDbHelper node or a provider addon, which is never
  a library item, through Kodi's own play records for `plugin://` URLs
  (`plays.py`). On the home fleet those live in the shared `MyVideos*` schema
  on the same MariaDB, so that is where the device's are merged to and from.

Both merges keep the newer row and delete nothing, so either step can run at
any time and repeating one is harmless.

A device whose TMDbHelper writes its library to a local folder also gets home's
library rebuilt there (`library.py`): the `.strm` tree, the folders registered
for scanning, and each file's watched state written ahead of the scan. Without
a library, TMDbHelper draws no tick outside the Videos window however the play
records are synced. Push carries the device's library viewing back onto the
same files at home.
"""

from __future__ import annotations

import logging
import posixpath
import shlex
from pathlib import Path
from typing import Mapping

from fleetctl.apps.kodi.library import HomeLibrary, library_roots, plays_at, rehome, tar_bytes, tree
from fleetctl.apps.kodi.plays import (
    VIDEO_DB_DIR,
    Plays,
    PlayStore,
    PlayStoreOpener,
    newer_plays,
    newest,
    open_sqlite_plays,
    umbrella_as_tmdbhelper,
    video_database,
)
from fleetctl.apps.kodi.spec import APP_ID, state_spec
from fleetctl.apps.kodi.watched import (
    ADDON_DB,
    MariaDbSettings,
    SqliteWatchedStore,
    StoreOpener,
    WatchedList,
    newer_in,
    open_mariadb,
    open_mariadb_plays,
)
from fleetctl.core.effects import Capability, Effect
from fleetctl.core.errors import FleetError
from fleetctl.core.registry import RegisteredStep
from fleetctl.core.workflow.step import DeviceStepContext, StepResult, StepSpec

LOGGER = logging.getLogger(__name__)

# TMDbHelper's settings, which name the device's library folders.
_TMDBHELPER_SETTINGS = "userdata/addon_data/plugin.video.themoviedb.helper/settings.xml"

PULL = StepSpec(
    id="kodi.watched_pull",
    summary="Merge home watched state (library and plugin plays) into a device's local copy, rebuilding home's library in its local library folders. Stops Kodi on the device.",
    # Rewrites rows on the device, writes `.strm` files into its library
    # folders, and stops Kodi. Deletes nothing: a row or file the device has
    # and home lacks is kept, and a newer device row beats home's.
    effect=Effect.MUTATING,
    requires=frozenset({Capability.EXEC, Capability.FILES, Capability.STATE, Capability.APPS}),
    scope="device",
)

PUSH = StepSpec(
    id="kodi.watched_push",
    summary="Merge a device's local watched state (library and plugin plays) into the home databases.",
    # Writes the home database every other Kodi in the fleet reads. Deletes
    # nothing, and a row is only replaced by one with a newer lastChange.
    effect=Effect.MUTATING,
    requires=frozenset({Capability.EXEC, Capability.FILES, Capability.STATE}),
    scope="device",
)


class WatchedSync:
    """The pull and push steps, bound to a way of reaching the home database.

    The openers are injected rather than called from inside the step so a test
    can hand in SQLite stores where production connects to MariaDB. The app
    pack registers this with the real openers; nothing else constructs one.

    **PARAMETERS:**
        `opener` (StoreOpener): Opens the home addon store from resolved settings. Defaults to `open_mariadb`.  <br>
        `plays_opener` (PlayStoreOpener): Opens the home video schema of a given name. Defaults to `open_mariadb_plays`.  <br>
    """

    def __init__(self, opener: StoreOpener = open_mariadb, plays_opener: PlayStoreOpener = open_mariadb_plays) -> None:
        self._opener = opener
        self._plays_opener = plays_opener

    def steps(self) -> list[RegisteredStep]:
        """RETURNS: list[RegisteredStep]: The pull and push steps."""
        return [
            RegisteredStep(spec=PULL, run=self.pull, provider=APP_ID),
            RegisteredStep(spec=PUSH, run=self.push, provider=APP_ID),
        ]

    def pull(self, context: DeviceStepContext) -> StepResult:
        """Bring the device's watched state up to date with home.

        Everything home holds is read before Kodi is touched, so an
        unreachable server stops the step with Kodi still running. Kodi is
        then stopped: it holds both files open and writes its in-memory view
        back, which would undo the merge. The addon applies its rows to the
        library, and Kodi draws the plugin ticks, the next time Kodi starts.

        **PARAMETERS:**
            `context` (DeviceStepContext): The device, its transport, state and app managers, and resolved config.  <br>

        **RETURNS:**
            `StepResult`: How many movies, episodes and plugin plays the device received.  <br>

        **RAISES:**
            `FleetError`: If sync is unconfigured, the home database is unreachable, a device file exists but could not be read, or Kodi left a journal beside its database. Nothing is written to the device in any of those cases.  <br>
        """
        settings = _settings(context)
        context.handle.log(f"Reading the home watched list from {settings.host}...")
        home = self._read_home(settings)
        video_db = _device_video_db(context)
        roots = _device_library_roots(context) if video_db else {}
        home_plays, library = self._read_home_plays(context, settings, video_db) if video_db else ({}, HomeLibrary())

        identifier = state_spec().identifier_for(context.state.platform)
        context.handle.check_cancelled()
        context.handle.log(f"Stopping {identifier} so it cannot overwrite the merge...")
        context.apps.stop(identifier)
        if video_db:
            _refuse_hot_journal(context, _video_path(context, video_db))

        changes = self._pull_addon(context, home)
        mirrored = _mirror_library(context, library, roots)
        plays = self._pull_plays(context, video_db, home_plays, library, roots) if video_db else {}
        return _result(context, "received from home", changes, plays, mirrored)

    def push(self, context: DeviceStepContext) -> StepResult:
        """Bring home's watched state up to date with the device.

        Kodi is left running: this only reads the device. What it sends is
        what Kodi and the addon last wrote to their files, so a play still in
        progress is not included.

        **PARAMETERS:**
            `context` (DeviceStepContext): The device, its transport and state manager, and resolved config.  <br>

        **RETURNS:**
            `StepResult`: How many movies, episodes and plugin plays home received.  <br>

        **RAISES:**
            `FleetError`: If sync is unconfigured, the home database is unreachable or refused the write, or a device file could not be read.  <br>
        """
        settings = _settings(context)
        changes = self._push_addon(context, settings)
        video_db = _device_video_db(context)
        plays: Plays = {}
        if video_db is None:
            context.handle.log(f"{context.device.id}'s Kodi has no video database yet; no plays to send.")
        else:
            local = context.workspace / f"{video_db}.db"
            roots = _device_library_roots(context)
            if _fetch(context, _video_path(context, video_db), local):
                store = open_sqlite_plays(local)
                try:
                    travelled = store.read()
                    travelled_library = store.read(tuple(roots.values()))
                finally:
                    store.close()
                context.handle.check_cancelled()
                context.handle.log(f"Merging plugin and library plays into {video_db} at {settings.host}...")
                home = self._plays_opener(settings, video_db)
                try:
                    plays = newer_plays(travelled, home.read())
                    plays.update(_library_plays_for_home(home, travelled_library, roots))
                    home.upsert(plays)
                finally:
                    home.close()
        return _result(context, "sent to home", changes, plays)

    def _pull_addon(self, context: DeviceStepContext, home: WatchedList) -> WatchedList:
        """RETURNS: WatchedList: The addon rows the device took. Its file is rewritten only if something changed, or it had none."""
        remote = _remote_path(context)
        local = context.workspace / "watchedlist.db"
        existed = _fetch(context, remote, local)
        device = SqliteWatchedStore(local)
        try:
            changes = newer_in(home, device.read())
            if changes:
                device.upsert(changes)
        finally:
            device.close()
        if changes or not existed:
            context.handle.check_cancelled()
            context.transport.exec_ok(f"mkdir -p {shlex.quote(posixpath.dirname(remote))}", effect=Effect.MUTATING)
            context.transport.put(local, remote, effect=Effect.MUTATING)
        return changes

    def _pull_plays(self, context: DeviceStepContext, video_db: str, home_plays: Plays, library: HomeLibrary, roots: dict[str, str]) -> Plays:
        """Merge home's plays into the device's video database.

        Library files' rows are written under the device's own folders before
        Kodi has scanned them. Kodi's scanner reuses an existing `files` row
        for a path it adds, so the episode arrives in the library already
        carrying its play count.

        **RETURNS:**
            `Plays`: The plugin and library plays the device took. Its database is rewritten only if something changed.  <br>
        """
        remote = _video_path(context, video_db)
        local = context.workspace / f"{video_db}.db"
        if not _fetch(context, remote, local):
            return {}
        device = open_sqlite_plays(local)
        try:
            registered = [device.register_source(library.sources[content].at(root)) for content, root in roots.items() if content in library.sources]
            plays = newer_plays(home_plays, device.read())
            plays.update(newer_plays(plays_at(library, roots), device.read(tuple(roots.values()))))
            device.upsert(plays)
        finally:
            device.close()
        if plays or any(registered):
            context.handle.check_cancelled()
            context.transport.put(local, remote, effect=Effect.MUTATING)
        return plays

    def _push_addon(self, context: DeviceStepContext, settings: MariaDbSettings) -> WatchedList:
        """RETURNS: WatchedList: The addon rows home took; empty when the device has no addon file yet."""
        local = context.workspace / "watchedlist.db"
        if not _fetch(context, _remote_path(context), local):
            context.handle.log(f"{context.device.id} has no watched-list file yet; no library rows to send.")
            return WatchedList()
        device = SqliteWatchedStore(local)
        try:
            travelled = device.read()
        finally:
            device.close()
        context.handle.check_cancelled()
        context.handle.log(f"Merging into the home watched list at {settings.host}...")
        store = self._opener(settings)
        try:
            changes = newer_in(travelled, store.read())
            if changes:
                store.upsert(changes)
        finally:
            store.close()
        return changes

    def _read_home_plays(self, context: DeviceStepContext, settings: MariaDbSettings, video_db: str) -> tuple[Plays, HomeLibrary]:
        """RETURNS: tuple[Plays, HomeLibrary]: Home's plugin plays from the schema matching the device's Kodi version, plus its library and Umbrella plays re-keyed as TMDbHelper plays; and its library."""
        context.handle.log(f"Reading plugin plays and the library from {video_db} at {settings.host}...")
        store = self._plays_opener(settings, video_db)
        try:
            plays = store.read()
            as_tmdbhelper = store.read_library_as_tmdbhelper()
            library = store.read_library()
        finally:
            store.close()
        # The device's menus look ticks up by TMDbHelper's URL, so everything
        # home watched another way is also offered under that URL.
        return newest(plays, umbrella_as_tmdbhelper(plays), as_tmdbhelper), library

    def _read_home(self, settings: MariaDbSettings) -> WatchedList:
        """RETURNS: WatchedList: Every row of the home copy. Read before touching the device, so an unreachable server stops the step with Kodi still running."""
        store = self._opener(settings)
        try:
            return store.read()
        finally:
            store.close()


def _settings(context: DeviceStepContext) -> MariaDbSettings:
    """RETURNS: MariaDbSettings: `kodi.watched_sync` from the resolved config — fleet-wide in `fleet.yml`, overridable in a device's `vars.kodi`."""
    kodi = context.config.get(APP_ID)
    return MariaDbSettings.from_mapping(kodi.get("watched_sync") if isinstance(kodi, Mapping) else None)


def _device_video_db(context: DeviceStepContext) -> str | None:
    """RETURNS: str | None: The device's live video database name (``MyVideos131``), or ``None`` before Kodi's first start."""
    folder = posixpath.join(context.state.state_root(state_spec()), VIDEO_DB_DIR)
    return video_database(context.transport.exec_ok(f"ls -1 {shlex.quote(folder)}", effect=Effect.READ))


def _device_library_roots(context: DeviceStepContext) -> dict[str, str]:
    """RETURNS: dict[str, str]: Where the device's TMDbHelper keeps each library, when that is a local folder; empty when it has no settings file or writes to a share."""
    local = context.workspace / "tmdbhelper-settings.xml"
    if not _fetch(context, posixpath.join(context.state.state_root(state_spec()), _TMDBHELPER_SETTINGS), local):
        return {}
    return library_roots(local.read_text(encoding="utf-8", errors="replace"))


def _mirror_library(context: DeviceStepContext, library: HomeLibrary, roots: dict[str, str]) -> int:
    """Write home's `.strm` tree into the device's library folders.

    One archive per folder. Only files the folder lacks are written:
    `--skip-old-files` leaves an existing one untouched, so a folder whose
    show gained no episode keeps its modification time and Kodi's fast
    scan passes over it. Nothing is removed, so anything the device's own
    TMDbHelper added stays. Needs GNU `tar` 1.28 or later, which a device
    with a local library folder (a Linux host) has.

    **RETURNS:**
        `int`: How many files were written.  <br>

    **RAISES:**
        `CommandFailedError`: If a folder could not be made or its archive did not unpack whole. Watched rows must not be written for files that are not there.  <br>
    """
    written = 0
    for content, root in roots.items():
        files = tree(library, content)
        if not files:
            continue
        context.handle.check_cancelled()
        context.handle.log(f"Writing {len(files)} library file(s) into {root}...")
        archive = context.workspace / f"library-{content}.tar"
        archive.write_bytes(tar_bytes(files))
        remote = posixpath.join(root, ".fleetctl-library.tar")
        context.transport.exec(f"mkdir -p {shlex.quote(root)}", effect=Effect.MUTATING)
        try:
            context.transport.put(archive, remote, effect=Effect.MUTATING)
            context.transport.exec(f"tar --skip-old-files -xf {shlex.quote(remote)} -C {shlex.quote(root)}", effect=Effect.MUTATING)
        finally:
            context.transport.exec_ok(f"rm -f {shlex.quote(remote)}", effect=Effect.MUTATING)
        written += len(files)
    return written


def _library_plays_for_home(home: PlayStore, travelled: Plays, roots: dict[str, str]) -> Plays:
    """Map the device's library viewing onto the same files in home's library.

    Only files home already has are written: a row for a file home lacks
    would be a `files` row no library item points at.

    **RETURNS:**
        `Plays`: The home rows to update.  <br>
    """
    if not travelled:
        return {}
    library = home.read_library()
    home_roots = {content: source.root for content, source in library.sources.items()}
    known = {(home_roots[item.content] + item.folder, item.filename) for item in library.files if item.content in home_roots}
    rehomed = {key: play for key, play in rehome(travelled, roots, home_roots).items() if key in known}
    return newer_plays(rehomed, home.read(tuple(home_roots.values())))


def _video_path(context: DeviceStepContext, video_db: str) -> str:
    """RETURNS: str: The device's video database file."""
    return posixpath.join(context.state.state_root(state_spec()), VIDEO_DB_DIR, f"{video_db}.db")


def _refuse_hot_journal(context: DeviceStepContext, remote: str) -> None:
    """Stop before rewriting a database Kodi was killed in the middle of writing.

    SQLite replays a leftover `-journal` over the main file at next open. A
    file rewritten here beside one would have the merge rolled back over it
    — or worse, a journal applied to pages it no longer matches.

    **RAISES:**
        `FleetError`: If a journal or WAL file sits beside the database.  <br>
    """
    sidecars = " ".join(shlex.quote(remote + suffix) for suffix in ("-journal", "-wal"))
    found = context.transport.exec_ok(f"ls -1 {sidecars} 2>/dev/null", effect=Effect.READ).strip()
    if found:
        raise FleetError(f"{context.device.id}: Kodi left an unfinished write beside {posixpath.basename(remote)}; start and quit Kodi once, then pull again")


def _remote_path(context: DeviceStepContext) -> str:
    """RETURNS: str: The addon's file on this device. The device pack resolves the profile root, so this works on any platform."""
    return posixpath.join(context.state.state_root(state_spec()), ADDON_DB)


def _fetch(context: DeviceStepContext, remote: str, local: Path) -> bool:
    """Copy the device's file into the workspace, if it has one.

    Existence is asked separately rather than inferred from a failed copy. A
    copy that fails on a live connection is not "no file", and treating it as
    one would push home's rows over the device's — the travel viewing a pull
    is careful to keep.

    **RETURNS:**
        `bool`: Whether the device had a file. When ``False`` nothing is copied.  <br>

    **RAISES:**
        `FleetError`: If the file exists and could not be copied.  <br>
    """
    answer = context.transport.exec_ok(f"test -f {shlex.quote(remote)} && echo present", effect=Effect.READ).strip()
    local.parent.mkdir(parents=True, exist_ok=True)
    if answer != "present":
        return False
    try:
        context.transport.get(remote, local)
    except FleetError as exc:
        raise FleetError(f"{context.device.id} has a watched-list file that could not be copied: {exc}") from exc
    return True


def _result(context: DeviceStepContext, verb: str, changes: WatchedList, plays: Plays, mirrored: int = 0) -> StepResult:
    """RETURNS: StepResult: A summary and counts, the same shape for both directions."""
    summary = f"{context.device.id}: {len(changes.movies)} movie(s), {len(changes.episodes)} episode(s), {len(plays)} play(s) {verb}"
    if mirrored:
        summary += f"; {mirrored} library file(s) written"
    context.handle.log(summary)
    facts = {"movies": len(changes.movies), "episodes": len(changes.episodes), "plays": len(plays), "library_files": mirrored}
    return StepResult(summary=summary, facts=facts)
