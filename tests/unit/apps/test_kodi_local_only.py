"""The Deck's local-only profile: nothing in it may reach the home network."""

from __future__ import annotations

import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

from fleetctl.apps.kodi.pack import KodiApp
from fleetctl.apps.kodi.transforms.advanced import RemoveAdvancedSettings
from fleetctl.apps.kodi.transforms.files import RemoveFiles
from fleetctl.apps.kodi.transforms.sources import RemoveNetworkSources
from fleetctl.core.errors import FleetError

HOST = "192.168.1.50"

ADVANCED = f"""<advancedsettings>
  <videodatabase><type>mysql</type><host>{HOST}</host><port>3306</port></videodatabase>
  <network><curlclienttimeout>30</curlclienttimeout></network>
</advancedsettings>"""

SOURCES = f"""<sources>
  <video>
    <source><name>NAS Movies</name><path pathversion="1">smb://{HOST}/Kodi/Movies/</path></source>
    <source><name>Local</name><path pathversion="1">/home/deck/Videos/</path></source>
  </video>
  <files>
    <source><name>NAS TV</name><path pathversion="1">SMB://{HOST}/Kodi/TVShows/</path></source>
  </files>
</sources>"""

# Shaped from a real Deck build's files; only the values are invented.
SETTINGS = {
    "guisettings.xml": '<settings version="2"><setting id="powermanagement.wakeonaccess">true</setting></settings>',
    "addon_data/service.watchedlist/settings.xml": (
        f'<settings version="2"><setting id="db_format">1</setting><setting id="mysql_server">{HOST}</setting>'
        '<setting id="mysql_user">kodi</setting><setting id="mysql_pass">example</setting></settings>'
    ),
    "addon_data/plugin.video.themoviedb.helper/settings.xml": (
        f'<settings version="2"><setting id="movies_library">smb://{HOST}/Kodi/Movies/</setting>'
        f'<setting id="tvshows_library">smb://{HOST}/Kodi/TVShows/</setting></settings>'
    ),
    "addon_data/plugin.video.umbrella/settings.xml": (
        f'<settings version="2"><setting id="library.movie">smb://{HOST}/Kodi/Movies/</setting>'
        f'<setting id="library.tv">smb://{HOST}/Kodi/TVShows/</setting></settings>'
    ),
    "passwords.xml": f"<passwords><path><from>smb://{HOST}/Kodi</from></path></passwords>",
    "mediasources.xml": f'<mediasources><network><location id="0">smb://{HOST}/Kodi/</location></network></mediasources>',
    "wakeonlan.xml": f"<onaccesswakeup><server><host>{HOST}</host></server></onaccesswakeup>",
}


def _profile(root: Path) -> Path:
    """RETURNS: Path: A profile carrying every home-network reference a real capture held."""
    userdata = root / "userdata"
    for relative, body in {"advancedsettings.xml": ADVANCED, "sources.xml": SOURCES, **SETTINGS}.items():
        (userdata / relative).parent.mkdir(parents=True, exist_ok=True)
        (userdata / relative).write_text(body, encoding="utf-8")
    return root


def _build(profile: Path, name: str) -> Path:
    """RETURNS: Path: `profile`, after every transform in the named profile's chain."""
    for transform in KodiApp(name).transforms:
        transform.apply(profile, {})
    return profile


def _settings(profile: Path, relative: str) -> dict[str, str]:
    """RETURNS: dict[str, str]: Setting id to value for one userdata settings file."""
    root = ElementTree.parse(profile / "userdata" / relative).getroot()
    return {element.get("id", ""): element.text or "" for element in root.iter("setting")}


def _home_references(profile: Path) -> list[str]:
    """RETURNS: list[str]: Every userdata file that still names the home server."""
    return sorted(str(path.relative_to(profile)) for path in (profile / "userdata").rglob("*.xml") if HOST in path.read_text(encoding="utf-8"))


def test_a_deck_build_names_the_home_server_nowhere(tmp_path: Path) -> None:
    """The point of the profile: a Deck away from home has nothing to dial."""
    # Act
    profile = _build(_profile(tmp_path), "deck")

    # Assert
    assert _home_references(profile) == []


def test_a_gold_build_keeps_the_shared_library(tmp_path: Path) -> None:
    """The rest of the fleet shares MariaDB on purpose. This also proves the
    fixture carries references a chain without the Deck's removals leaves."""
    # Act
    profile = _build(_profile(tmp_path), "gold")

    # Assert
    assert "userdata/advancedsettings.xml" in [reference.replace("\\", "/") for reference in _home_references(profile)]


def test_a_deck_build_switches_watchedlist_to_its_local_file(tmp_path: Path) -> None:
    """At 1 (MySQL) it syncs to the router at every start; 0 is its local file."""
    # Act
    profile = _build(_profile(tmp_path), "deck")

    # Assert
    assert _settings(profile, "addon_data/service.watchedlist/settings.xml")["db_format"] == "0"


def test_a_deck_build_stops_waking_servers(tmp_path: Path) -> None:
    # Act
    profile = _build(_profile(tmp_path), "deck")

    # Assert
    assert _settings(profile, "guisettings.xml")["powermanagement.wakeonaccess"] == "false"


@pytest.mark.parametrize(
    ("relative", "keys"),
    [
        ("addon_data/plugin.video.themoviedb.helper/settings.xml", ("movies_library", "tvshows_library")),
        ("addon_data/plugin.video.umbrella/settings.xml", ("library.movie", "library.tv")),
    ],
)
def test_a_deck_build_keeps_its_strm_library_on_the_sd_card(tmp_path: Path, relative: str, keys: tuple[str, ...]) -> None:
    """Beside the downloads, so the files outlive a redeploy that resets userdata."""
    # Act
    settings = _settings(_build(_profile(tmp_path), "deck"), relative)

    # Assert
    assert all(settings[key].startswith("/run/media/deck/SC400/kodi/Library/") for key in keys)


def test_removing_the_database_block_keeps_the_rest_of_the_file(tmp_path: Path) -> None:
    """The file also holds network timeouts the Deck still wants."""
    # Arrange
    profile = _profile(tmp_path)

    # Act
    changes = RemoveAdvancedSettings(elements=("videodatabase",)).apply(profile, {})

    # Assert
    root = ElementTree.parse(profile / "userdata" / "advancedsettings.xml").getroot()
    assert changes == ["advancedsettings.xml: removed <videodatabase>"]
    assert root.find("videodatabase") is None
    assert root.find("network") is not None


def test_an_element_the_file_lacks_is_not_a_change(tmp_path: Path) -> None:
    # Act / Assert
    assert RemoveAdvancedSettings(elements=("musicdatabase",)).apply(_profile(tmp_path), {}) == []


def test_unparseable_advanced_settings_are_left_alone_by_the_removal(tmp_path: Path) -> None:
    # Arrange
    (tmp_path / "userdata").mkdir()
    (tmp_path / "userdata" / "advancedsettings.xml").write_text("<not valid xml", encoding="utf-8")

    # Act / Assert
    assert RemoveAdvancedSettings(elements=("videodatabase",)).apply(tmp_path, {}) == []


def test_network_sources_go_from_every_section_and_local_ones_stay(tmp_path: Path) -> None:
    """Kodi lets a share be added under any section, so all are checked."""
    # Arrange
    profile = _profile(tmp_path)

    # Act
    changes = RemoveNetworkSources(schemes=("smb",)).apply(profile, {})

    # Assert
    root = ElementTree.parse(profile / "userdata" / "sources.xml").getroot()
    remaining = [source.findtext("name") for source in root.iter("source")]
    assert remaining == ["Local"]
    assert changes == ["sources.xml: removed video source NAS Movies", "sources.xml: removed files source NAS TV"]


def test_no_schemes_configured_leaves_sources_untouched(tmp_path: Path) -> None:
    # Act / Assert
    assert RemoveNetworkSources().apply(_profile(tmp_path), {}) == []


def test_listed_files_are_deleted_and_absent_ones_skipped(tmp_path: Path) -> None:
    # Arrange
    profile = _profile(tmp_path)

    # Act
    changes = RemoveFiles(paths=("userdata/passwords.xml", "userdata/never-there.xml")).apply(profile, {})

    # Assert
    assert not (profile / "userdata" / "passwords.xml").exists()
    assert changes == ["removed userdata/passwords.xml"]


@pytest.mark.parametrize("path", ["/etc/passwd", "../escape.xml", "userdata/../../escape.xml"])
def test_a_removal_outside_the_profile_is_refused(tmp_path: Path, path: str) -> None:
    """A recipe is hand-edited; a build must not delete outside its own tree."""
    # Act / Assert
    with pytest.raises(FleetError, match="profile-relative|escapes the profile"):
        RemoveFiles(paths=(path,)).apply(tmp_path, {})


def test_a_directory_is_refused_rather_than_deleted(tmp_path: Path) -> None:
    # Arrange
    profile = _profile(tmp_path)

    # Act / Assert
    with pytest.raises(FleetError, match="not directories"):
        RemoveFiles(paths=("userdata/addon_data",)).apply(profile, {})
    assert (profile / "userdata" / "addon_data").is_dir()
