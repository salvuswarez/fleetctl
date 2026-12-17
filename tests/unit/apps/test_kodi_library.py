"""Rebuilding a home Kodi library on a device that travels (`library.py`).

Home's shapes are the live `MyVideos131`'s (2026-12-16): a TV source at
``smb://<host>/Kodi/TVShows/`` scraped by `metadata.tvshows.themoviedb.org.python`,
episodes as ``<Show (year)>/Season N/SxxEyy - <title>.strm``, and TMDbHelper's
own `.strm` and `.nfo` contents read off its `update/` code.
"""

from __future__ import annotations

import io
import sqlite3
import tarfile
from pathlib import Path
from typing import Callable

import pytest

from fleetctl.apps.kodi.library import (
    MOVIES,
    STABLE_MTIME,
    TVSHOWS,
    HomeLibrary,
    LibrarySource,
    episode_file,
    library_roots,
    movie_file,
    plays_at,
    rehome,
    tar_bytes,
    tree,
)
from fleetctl.apps.kodi.plays import PluginPlay, open_sqlite_plays

TV = LibrarySource(TVSHOWS, "smb://192.168.1.50/Kodi/TVShows/", "metadata.tvshows.themoviedb.org.python", '<settings version="2"/>', 0, 0)
FILMS = LibrarySource(MOVIES, "smb://192.168.1.50/Kodi/Movies/", "metadata.themoviedb.org.python", '<settings version="2"/>', 2147483647, 0)
SD_TV = "/run/media/deck/SC400/kodi/Library/TVShows/"
SD_FILMS = "/run/media/deck/SC400/kodi/Library/Movies/"
WATCHED = PluginPlay(1, "2026-12-14 15:52:30")
SETTINGS = f"""<settings version="2">
    <setting id="movies_library">{SD_FILMS}</setting>
    <setting id="tvshows_library">{SD_TV}</setting>
    <setting id="library_autoupdate">true</setting>
</settings>
"""


def test_an_episode_strm_holds_tmdbhelpers_play_url_and_its_show_gets_an_nfo() -> None:
    # Act
    item = episode_file(TV, TV.root + "Example Show (2024)/Season 2/", "S02E01 - Pilot.strm", 1000, 2, 1, WATCHED)

    # Assert
    assert item is not None
    assert item.folder == "Example Show (2024)/Season 2/"
    assert item.strm == "plugin://plugin.video.themoviedb.helper/?info=play&tmdb_type=tv&islocal=True&tmdb_id=1000&season=2&episode=1"
    assert item.nfo == ("Example Show (2024)/tvshow.nfo", "https://www.themoviedb.org/tv/1000")


def test_a_movie_strm_holds_tmdbhelpers_play_url_beside_a_movie_nfo() -> None:
    # Act
    item = movie_file(FILMS, FILMS.root + "Example Film (2020)/", "Example Film (2020).strm", 2000, None)

    # Assert
    assert item is not None
    assert item.strm == "plugin://plugin.video.themoviedb.helper/?info=play&tmdb_id=2000&tmdb_type=movie&islocal=True"
    assert item.nfo == ("Example Film (2020)/movie.nfo", "https://www.themoviedb.org/movie/2000")


@pytest.mark.parametrize(
    ("path", "filename"),
    [
        pytest.param(TV.root + "Example Show (2024)/Season 1/", "S01E01.mkv", id="real-video-file"),
        pytest.param("smb://192.168.1.50/Other/Example Show (2024)/Season 1/", "S01E01.strm", id="outside-the-source"),
        pytest.param(TV.root, "S01E01.strm", id="no-show-folder"),
    ],
)
def test_an_episode_that_cannot_be_rebuilt_is_skipped(path: str, filename: str) -> None:
    # Act / Assert
    assert episode_file(TV, path, filename, 1000, 1, 1, None) is None


def test_the_tree_holds_each_strm_and_one_nfo_per_show() -> None:
    # Arrange
    library = HomeLibrary(
        sources={TVSHOWS: TV},
        files=[
            item
            for item in (
                episode_file(TV, TV.root + "Example Show (2024)/Season 1/", "S01E01 - A.strm", 1000, 1, 1, None),
                episode_file(TV, TV.root + "Example Show (2024)/Season 1/", "S01E02 - B.strm", 1000, 1, 2, None),
            )
            if item
        ],
    )

    # Act
    files = tree(library, TVSHOWS)

    # Assert
    assert set(files) == {"Example Show (2024)/tvshow.nfo", "Example Show (2024)/Season 1/S01E01 - A.strm", "Example Show (2024)/Season 1/S01E02 - B.strm"}


def test_the_archive_is_gnu_tar_so_long_names_extract_on_any_tar() -> None:
    # Arrange
    long_name = "An Example Show With A Very Long Title (2024)/Season 1/" + "S01E01 - " + "x" * 120 + ".strm"

    # Act
    archive = tarfile.open(fileobj=io.BytesIO(tar_bytes({long_name: "plugin://example"})))

    # Assert
    member = archive.getmember(long_name)
    assert archive.extractfile(member).read() == b"plugin://example"  # type: ignore[union-attr]
    assert b"PaxHeader" not in tar_bytes({long_name: "plugin://example"})


def test_library_roots_are_read_from_tmdbhelpers_settings() -> None:
    # Act / Assert
    assert library_roots(SETTINGS) == {MOVIES: SD_FILMS, TVSHOWS: SD_TV}


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param('<settings version="2"><setting id="tvshows_library">smb://192.168.1.50/Kodi/TVShows/</setting></settings>', id="share"),
        pytest.param('<settings version="2"><setting id="tvshows_library" default="true"></setting></settings>', id="unset"),
        pytest.param("not xml", id="unparseable"),
    ],
)
def test_a_library_that_is_not_a_local_folder_is_not_mirrored(settings: str) -> None:
    # Act / Assert
    assert library_roots(settings) == {}


def test_plays_are_keyed_where_the_files_sit_on_the_device() -> None:
    # Arrange
    item = episode_file(TV, TV.root + "Example Show (2024)/Season 2/", "S02E01 - Pilot.strm", 1000, 2, 1, WATCHED)
    unwatched = episode_file(TV, TV.root + "Example Show (2024)/Season 2/", "S02E02 - Next.strm", 1000, 2, 2, None)
    library = HomeLibrary(sources={TVSHOWS: TV}, files=[item, unwatched])  # type: ignore[list-item]

    # Act
    plays = plays_at(library, {TVSHOWS: SD_TV})

    # Assert
    assert plays == {(SD_TV + "Example Show (2024)/Season 2/", "S02E01 - Pilot.strm"): WATCHED}


def test_rehome_moves_device_rows_onto_home_folders_and_drops_others() -> None:
    # Arrange
    plays = {
        (SD_TV + "Example Show (2024)/Season 2/", "S02E01 - Pilot.strm"): WATCHED,
        ("/run/media/deck/SC400/kodi/TVShows/Example/", "download.mkv"): WATCHED,
    }

    # Act
    moved = rehome(plays, {TVSHOWS: SD_TV}, {TVSHOWS: TV.root})

    # Assert
    assert moved == {(TV.root + "Example Show (2024)/Season 2/", "S02E01 - Pilot.strm"): WATCHED}


# --- The store: reading home's library, registering a device's folder -------


def _home(path: Path, kodi_db: Callable[[Path], Path]) -> Path:
    kodi_db(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "INSERT INTO path (idPath, strPath, strContent, strScraper, strSettings, scanRecursive, useFolderNames) VALUES (1, ?, ?, ?, ?, ?, ?)",
        (TV.root, TV.content, TV.scraper, TV.settings, TV.scan_recursive, TV.use_folder_names),
    )
    connection.execute("INSERT INTO path (idPath, strPath) VALUES (2, ?)", (TV.root + "Example Show (2024)/Season 2/",))
    connection.execute("INSERT INTO files (idFile, idPath, strFilename, playCount, lastPlayed) VALUES (1, 2, 'S02E01 - Pilot.strm', 1, '2026-12-14 15:52:30')")
    connection.execute("INSERT INTO files (idFile, idPath, strFilename) VALUES (2, 2, 'S02E02 - Next.strm')")
    connection.execute("INSERT INTO episode (idFile, c12, c13, idShow) VALUES (1, '2', '1', 56)")
    connection.execute("INSERT INTO episode (idFile, c12, c13, idShow) VALUES (2, '2', '2', 56)")
    connection.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (56, 'tvshow', '1000', 'tmdb')")
    connection.commit()
    connection.close()
    return path


def test_the_home_library_is_read_with_every_episode_and_its_watched_state(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    store = open_sqlite_plays(_home(tmp_path / "home.db", kodi_db))

    # Act
    library = store.read_library()
    store.close()

    # Assert
    assert library.sources == {TVSHOWS: TV}
    assert {(item.filename, item.play) for item in library.files} == {("S02E01 - Pilot.strm", WATCHED), ("S02E02 - Next.strm", None)}


def test_registering_a_folder_sets_its_scraping_and_clears_its_hash(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    path = kodi_db(tmp_path / "device.db")
    store = open_sqlite_plays(path)

    # Act
    first = store.register_source(TV.at(SD_TV))
    second = store.register_source(TV.at(SD_TV))
    store.close()

    # Assert
    row = sqlite3.connect(path).execute("SELECT strContent, strScraper, strSettings, strHash, noUpdate FROM path WHERE strPath = ?", (SD_TV,)).fetchone()
    assert row == (TVSHOWS, TV.scraper, TV.settings, None, 0)
    assert (first, second) == (True, False)


def test_read_with_prefixes_returns_library_rows_and_not_plugin_ones(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    store = open_sqlite_plays(kodi_db(tmp_path / "device.db"))
    store.upsert({(SD_TV + "Example Show (2024)/Season 2/", "S02E01 - Pilot.strm"): WATCHED, ("plugin://plugin.video.themoviedb.helper/", "x"): WATCHED})

    # Act
    found = store.read((SD_TV,))
    store.close()

    # Assert
    assert found == {(SD_TV + "Example Show (2024)/Season 2/", "S02E01 - Pilot.strm"): WATCHED}


def test_an_unchanged_library_packs_to_the_same_bytes_with_a_fixed_time() -> None:
    """Stamped "now", every pull changed every folder and Kodi rescanned the whole library at its next start."""
    # Arrange
    files = {"Example Show (2024)/Season 1/S01E01 - A.strm": "plugin://example"}

    # Act
    first = tar_bytes(files)
    archive = tarfile.open(fileobj=io.BytesIO(first))

    # Assert
    assert archive.getmember("Example Show (2024)/Season 1/S01E01 - A.strm").mtime == STABLE_MTIME
    assert tar_bytes(files) == first
