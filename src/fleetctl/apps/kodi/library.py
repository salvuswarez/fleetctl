"""A home Kodi library, rebuilt as a local one on a device that travels.

TMDbHelper draws a watched tick itself only for an item it finds in the Kodi
library; anywhere else it leaves the count to Kodi, which fills one only in the
Videos window. A device with an empty library therefore ticks nothing in a
hub row, a widget or an info dialog, however its play records are synced.

The home library is TMDbHelper's own `.strm` export, scanned by the TMDb
scrapers, so it is fully described by the home database: each file's folder
and name, and the TMDb id of its show or film. That is enough to write the
same tree onto the device's local library folders and register them for
scanning, with no copy from the home share. TMDbHelper's format, read off its
`update/items/*.py`:

- `<Show (year)>/tvshow.nfo` holding ``https://www.themoviedb.org/tv/<id>``;
  `<Show (year)>/Season N/SxxEyy - <title>.strm` holding the episode's play URL.
- `<Film (year)>/<Film (year)>.strm` and `movie.nfo` beside it.

Watched state needs no scan to arrive: Kodi's scanner reuses an existing
`files` row for a path it adds, play count included, so the rows are written
under the device's paths before Kodi next starts and the library comes up
already ticked.
"""

from __future__ import annotations

import io
import posixpath
import tarfile
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # `plays` reads the library through this module's types
    from fleetctl.apps.kodi.plays import Plays, PluginPlay

TVSHOWS = "tvshows"
MOVIES = "movies"

# TMDbHelper's own settings naming each library folder.
_ROOT_SETTINGS = {TVSHOWS: "tvshows_library", MOVIES: "movies_library"}

_EPISODE_STRM = "plugin://plugin.video.themoviedb.helper/?info=play&tmdb_type=tv&islocal=True&tmdb_id={tmdb}&season={season}&episode={episode}"
_MOVIE_STRM = "plugin://plugin.video.themoviedb.helper/?info=play&tmdb_id={tmdb}&tmdb_type=movie&islocal=True"

# Every file is stamped with this one time. Each file's contents follow from
# its ids alone, so a rebuilt file is the same file; stamped "now", every pull
# changed every folder's fingerprint and Kodi rechecked the whole library at
# its next start.
STABLE_MTIME = 946684800  # 2000-01-01T00:00:00Z


@dataclass(frozen=True, slots=True)
class LibrarySource:
    """One scanned library folder, as Kodi's `path` table records it.

    **PARAMETERS:**
        `content` (str): ``tvshows`` or ``movies``.  <br>
        `root` (str): The folder, with a trailing slash.  <br>
        `scraper` (str): The scraper addon id.  <br>
        `settings` (str): The scraper's settings XML, copied verbatim so a device scrapes the way home does.  <br>
        `scan_recursive` (int): Kodi's recursion depth for the folder.  <br>
        `use_folder_names` (int): Kodi's flag for naming items by folder.  <br>
    """

    content: str
    root: str
    scraper: str
    settings: str
    scan_recursive: int
    use_folder_names: int

    def at(self, root: str) -> LibrarySource:
        """RETURNS: LibrarySource: The same source, registered at another folder."""
        return LibrarySource(self.content, _folder(root), self.scraper, self.settings, self.scan_recursive, self.use_folder_names)


@dataclass(frozen=True, slots=True)
class LibraryFile:
    """One `.strm` in the library, relative to its source folder.

    **PARAMETERS:**
        `content` (str): The source it belongs to.  <br>
        `folder` (str): Its folder under the source root, with a trailing slash (``Show (2024)/Season 2/``).  <br>
        `filename` (str): Its file name.  <br>
        `strm` (str): The play URL the file holds.  <br>
        `nfo` (tuple[str, str] | None): The ``(relative path, contents)`` of the show's or film's `.nfo`.  <br>
        `play` (PluginPlay | None): Its watched state at home, if any.  <br>
    """

    content: str
    folder: str
    filename: str
    strm: str
    nfo: tuple[str, str] | None = None
    play: PluginPlay | None = None


@dataclass(slots=True)
class HomeLibrary:
    """Everything needed to rebuild home's library elsewhere.

    **PARAMETERS:**
        `sources` (dict[str, LibrarySource]): Home's scanned folders by content.  <br>
        `files` (list[LibraryFile]): Every `.strm` under them.  <br>
    """

    sources: dict[str, LibrarySource] = field(default_factory=dict)
    files: list[LibraryFile] = field(default_factory=list)


def episode_file(source: LibrarySource, path: str, filename: str, tmdb: int, season: int, episode: int, play: PluginPlay | None) -> LibraryFile | None:
    """Describe a library episode's `.strm`, or nothing if it is not one this can rebuild.

    **PARAMETERS:**
        `source` (LibrarySource): The TV source the file should sit under.  <br>
        `path` (str): The file's folder as home records it.  <br>
        `filename` (str): The file's name.  <br>
        `tmdb` (int): The show's TMDb id.  <br>
        `season` (int): Season number.  <br>
        `episode` (int): Episode number.  <br>
        `play` (PluginPlay | None): Its watched state, if any.  <br>

    **RETURNS:**
        `LibraryFile | None`: ``None`` for a real video file, which cannot be rebuilt, or a file outside the source folder or nested too shallow to have a show folder.  <br>
    """
    folder = _relative(source, path)
    if folder is None or not filename.lower().endswith(".strm") or "/" not in folder.rstrip("/"):
        return None
    show = folder.split("/", 1)[0]
    nfo = (f"{show}/tvshow.nfo", f"https://www.themoviedb.org/tv/{tmdb}")
    return LibraryFile(TVSHOWS, folder, filename, _EPISODE_STRM.format(tmdb=tmdb, season=season, episode=episode), nfo, play)


def movie_file(source: LibrarySource, path: str, filename: str, tmdb: int, play: PluginPlay | None) -> LibraryFile | None:
    """Describe a library film's `.strm`, or nothing if it is not one this can rebuild.

    **PARAMETERS:**
        `source` (LibrarySource): The movie source the file should sit under.  <br>
        `path` (str): The file's folder as home records it.  <br>
        `filename` (str): The file's name.  <br>
        `tmdb` (int): The film's TMDb id.  <br>
        `play` (PluginPlay | None): Its watched state, if any.  <br>

    **RETURNS:**
        `LibraryFile | None`: ``None`` for a real video file or a file outside the source folder.  <br>
    """
    folder = _relative(source, path)
    if folder is None or not filename.lower().endswith(".strm") or not folder:
        return None
    nfo = (f"{folder}movie.nfo", f"https://www.themoviedb.org/movie/{tmdb}")
    return LibraryFile(MOVIES, folder, filename, _MOVIE_STRM.format(tmdb=tmdb), nfo, play)


def tree(library: HomeLibrary, content: str) -> dict[str, str]:
    """RETURNS: dict[str, str]: Relative path to contents for every `.strm` and `.nfo` of one source."""
    files: dict[str, str] = {}
    for item in library.files:
        if item.content != content:
            continue
        files[item.folder + item.filename] = item.strm
        if item.nfo:
            files[item.nfo[0]] = item.nfo[1]
    return files


def tar_bytes(files: dict[str, str]) -> bytes:
    """Pack a file tree as a GNU tar.

    GNU rather than PAX, the house rule for anything a device's `tar`
    extracts: long names in PAX headers are what a set-top `tar` cannot read.
    Every member carries `STABLE_MTIME`, so the archive for an unchanged
    library is byte-identical from one pull to the next.

    **PARAMETERS:**
        `files` (dict[str, str]): Relative path to text contents.  <br>

    **RETURNS:**
        `bytes`: The archive.  <br>
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as archive:
        for name in sorted(files):
            payload = files[name].encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(payload), 0o644, STABLE_MTIME
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def plays_at(library: HomeLibrary, roots: dict[str, str]) -> Plays:
    """RETURNS: Plays: Home's watched library files, keyed by where the same files sit under `roots`."""
    plays: Plays = {}
    for item in library.files:
        root = roots.get(item.content)
        if root and item.play is not None:
            plays[(_folder(root) + item.folder, item.filename)] = item.play
    return plays


def rehome(plays: Plays, from_roots: dict[str, str], to_roots: dict[str, str]) -> Plays:
    """Move plays under one set of library folders to the same relative place under another.

    **PARAMETERS:**
        `plays` (Plays): Any plays; only those under a `from_roots` folder are moved.  <br>
        `from_roots` (dict[str, str]): Folders by content, as the plays are keyed.  <br>
        `to_roots` (dict[str, str]): Folders by content, as the result is keyed. A content missing here is dropped.  <br>

    **RETURNS:**
        `Plays`: The moved plays only.  <br>
    """
    moved: Plays = {}
    for (path, filename), play in plays.items():
        for content, root in from_roots.items():
            source, target = _folder(root), to_roots.get(content)
            if target and path.startswith(source):
                moved[(_folder(target) + path[len(source) :], filename)] = play
    return moved


def library_roots(settings_xml: str) -> dict[str, str]:
    """Read where TMDbHelper writes each library, from its settings file.

    **PARAMETERS:**
        `settings_xml` (str): TMDbHelper's `settings.xml` on the device.  <br>

    **RETURNS:**
        `dict[str, str]`: Content to local folder, with a trailing slash. A folder that is not a local absolute path — a share — is left out: this mirrors onto the device's own storage only.  <br>
    """
    try:
        root = ElementTree.fromstring(settings_xml)
    except ElementTree.ParseError:
        return {}
    values = {element.get("id"): (element.text or "").strip() for element in root.iter("setting")}
    return {content: _folder(values[key]) for content, key in _ROOT_SETTINGS.items() if values.get(key, "").startswith("/")}


def _relative(source: LibrarySource, path: str) -> str | None:
    """RETURNS: str | None: `path` relative to the source folder, or ``None`` when outside it."""
    return path[len(source.root) :] if path.startswith(source.root) else None


def _folder(path: str) -> str:
    """RETURNS: str: `path` with exactly one trailing slash, the way Kodi stores folders."""
    return posixpath.join(path, "") if path else path
