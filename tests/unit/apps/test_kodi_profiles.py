"""Profile inheritance, and the variant that drops platform-supplied addons."""

from __future__ import annotations

import pytest

from fleetctl.apps.kodi.merging import deep_merge
from fleetctl.apps.kodi.pack import KodiApp, _load_profile
from fleetctl.apps.kodi.transforms.addons import PruneAddons
from fleetctl.core.errors import FleetError

BINARY_PREFIX = "inputstream."
BINARY_EXACT = "pvr.iptvsimple"


def _prune(profile: str) -> PruneAddons:
    """RETURNS: PruneAddons: The prune transform from a profile's chain."""
    transform = KodiApp(profile).transforms[0]
    assert isinstance(transform, PruneAddons)
    return transform


def test_the_deck_profile_inherits_golds_settings() -> None:
    """The whole point of `extends`: the two profiles cannot drift apart on
    the hundred lines of settings neither of them changes."""
    # Act
    gold, deck = KodiApp("gold").recipe, KodiApp("deck").recipe

    # Assert
    # The Deck adds local-only settings of its own, but every one gold sets
    # still reaches it with gold's value.
    # Two are its own on purpose: it has the memory for a larger cache, and a
    # library no other device can rebuild for it.
    own = {"filecache.memorysize": "200", "library_autoupdate": "true"}
    for relative, entries in gold["apply_settings"]["settings"].items():
        expected = {key: own.get(key, value) for key, value in entries.items()}
        assert {key: deck["apply_settings"]["settings"][relative][key] for key in entries} == expected
    assert deck["apply_view_types"] == gold["apply_view_types"]
    # The hub layout is deliberately not inherited: the Deck's variant adds
    # rows for folders that exist on no other device.
    assert deck["apply_hub_layout"] != gold["apply_hub_layout"]


def test_the_resolved_recipe_does_not_carry_the_extends_key() -> None:
    # Act / Assert
    assert "extends" not in KodiApp("deck").recipe


def test_the_deck_profile_drops_the_binary_stream_engines() -> None:
    """These are compiled `.so` objects. The stick's are `armeabi-v7a` and a
    user-profile addon shadows the application image's native one."""
    # Act
    deck = _prune("deck")

    # Assert
    assert BINARY_PREFIX not in deck.allow_prefixes
    assert BINARY_EXACT not in deck.allow


def test_the_gold_profile_still_keeps_them() -> None:
    """A Fire Stick has no application image supplying them, so gold must
    carry its own. This variant must not leak back into gold."""
    # Act
    gold = _prune("gold")

    # Assert
    assert BINARY_PREFIX in gold.allow_prefixes
    assert BINARY_EXACT in gold.allow


def test_the_deck_profile_keeps_every_python_addon_gold_keeps() -> None:
    """Only the compiled entries differ; dropping a content addon or the skin
    would be a silent regression."""
    # Act
    gold, deck = _prune("gold"), _prune("deck")

    # Assert
    assert set(gold.allow) - set(deck.allow) == {BINARY_EXACT}
    assert set(gold.allow_prefixes) - set(deck.allow_prefixes) == {BINARY_PREFIX}


def test_a_list_replaces_rather_than_accumulates() -> None:
    """If lists merged by union, a variant could never remove an entry, which
    is the only reason this variant exists."""
    # Act
    merged = deep_merge({"prune_addons": {"allow": ["a", "b"]}}, {"prune_addons": {"allow": ["a"]}})

    # Assert
    assert merged["prune_addons"]["allow"] == ["a"]


def test_nested_mappings_merge_key_by_key() -> None:
    """So a variant can change one setting without restating its block."""
    # Act
    merged = deep_merge({"settings": {"x": "1", "y": "2"}}, {"settings": {"y": "9"}})

    # Assert
    assert merged["settings"] == {"x": "1", "y": "9"}


def test_merging_does_not_mutate_the_inherited_recipe() -> None:
    """Profiles are cached per process; mutating the parent would leak the
    child's overrides into every later load of it."""
    # Arrange
    base = {"prune_addons": {"allow": ["a"]}}

    # Act
    deep_merge(base, {"prune_addons": {"allow": ["b"]}})

    # Assert
    assert base == {"prune_addons": {"allow": ["a"]}}


def test_a_profile_that_extends_itself_is_rejected() -> None:
    """Silently recursing would exhaust the stack rather than name the file."""
    # Act / Assert
    with pytest.raises(FleetError, match="extends itself"):
        _load_profile("deck", _seen=("gold", "deck"))


def test_transforms_for_shapes_a_capture_with_another_devices_recipe() -> None:
    """One registered app serves the whole fleet. The instance the entry point
    builds defaults to `gold`, so a Deck build is only possible if a caller can
    name a different profile without constructing a second app."""
    # Arrange
    app = KodiApp()

    # Act
    chain = app.transforms_for("deck")

    # Assert
    assert chain != app.transforms
    assert chain == KodiApp("deck").transforms


def test_transforms_for_falls_back_to_the_default_profile() -> None:
    # Arrange
    app = KodiApp()

    # Act / Assert
    assert app.transforms_for(None) == app.transforms


def test_pinned_overrides_beat_a_named_profile() -> None:
    """A caller that supplied its own recipe means it; a device's profile name
    must not silently replace it."""
    # Arrange
    app = KodiApp(overrides={"prune_addons": {"allow": ["only.this"]}})

    # Act / Assert
    assert app.transforms_for("deck") == app.transforms


def test_an_unknown_profile_names_the_ones_that_ship() -> None:
    """A device pointed at a missing profile would otherwise fail deep in the
    transform chain, or build with the wrong recipe entirely."""
    # Act / Assert
    with pytest.raises(FleetError, match="No Kodi profile 'nope'"):
        KodiApp().transforms_for("nope")


SKIN_SETTINGS = "addon_data/skin.arctic.fuse.3/settings.xml"


def test_the_gold_profile_keeps_next_aired_off_and_names_discover() -> None:
    """Next Aired needs Trakt in both modes; switched on, it showed a Trakt 401 on every visit."""
    # Act
    skin = KodiApp("gold").recipe["apply_settings"]["settings"][SKIN_SETTINGS]

    # Assert
    assert skin["homeswitcher.1106.toggle"] == skin["HomeSwitcher.1106.Toggle"] == ""
    assert skin["homeswitcher.1104.name"] == skin["HomeSwitcher.1104.Name"] == "Discover"


def test_every_managed_spotlight_is_set_in_both_spellings_and_none_repeats() -> None:
    """Home and Browse both showed "Trending Today"; the skin reads whichever key spelling it finds first."""
    # Act
    skin = KodiApp("gold").recipe["apply_settings"]["settings"][SKIN_SETTINGS]
    paths = {hub: skin[f"homeswitcher.{hub}.spotlight.path"] for hub in ("home", "1102", "1103", "1104")}

    # Assert
    assert skin["HomeSwitcher.Home.Spotlight.Path"] == paths["home"]
    assert all(skin[f"HomeSwitcher.{hub}.Spotlight.Path"] == paths[hub] for hub in ("1102", "1103", "1104"))
    assert len(set(paths.values())) == len(paths)
