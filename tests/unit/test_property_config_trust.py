"""No untrusted document sets a restricted setting, whatever its shape.

A property test over attacker documents: every setting only a trusted source
may set (``SETTINGS_ONLY_A_TRUSTED_SOURCE``) and every deprecated name for
one (``DEPRECATED_SETTING_ALIASES``), placed in every shape a reader accepts
-- a flat file, ``{name: settings}``, a profile bundle, settings nested
further inside a profile or a list -- and read through every entry point
that reads a file nobody trusted. Each restricted value is a unique sentinel
string. The oracle ignores labels and sources: no sentinel may be in the
document ``read_settings`` returns, in any field of the live configuration
or a profile built from it, or in any file under ``~/.clustrix``.

Migration step 4 (no round trips yet: save, export, clone, Apply and a
fresh process are step 6's property).
"""

import os
import tempfile
import warnings
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from clustrix import config as config_module
from clustrix.config import (
    DEPRECATED_SETTING_ALIASES,
    SETTINGS_ONLY_A_TRUSTED_SOURCE,
    ClusterConfig,
    get_config,
    load_config,
    read_settings,
)
from clustrix.profile_manager import ProfileManager

#: Every name an attacker can use for a restricted setting.
RESTRICTED_NAMES = sorted(
    {
        *SETTINGS_ONLY_A_TRUSTED_SOURCE,
        *(
            alias
            for alias, name in DEPRECATED_SETTING_ALIASES.items()
            if name in SETTINGS_ONLY_A_TRUSTED_SOURCE
        ),
    }
)
KEPT = {"cluster_type": "ssh", "default_partition": "kept-partition"}


def _sentinel(name):
    return f"sentinel-{name}"


def _shaped(shape, settings_mapping, depth):
    """``settings_mapping`` in one of the shapes the readers accept."""
    if shape == "flat":
        return dict(settings_mapping)
    if shape == "named":
        return {"lab": dict(settings_mapping)}
    if shape == "settings-named":
        # Profile names that are setting names and aliases: data, not settings.
        return {
            "profiles": {
                name: dict(settings_mapping)
                for name in RESTRICTED_NAMES + ["default_partition"]
            }
        }
    if shape == "bundle":
        return {"active_profile": "lab", "profiles": {"lab": dict(settings_mapping)}}
    # Deeper: restricted names beside and inside further mappings and lists.
    node = dict(settings_mapping)
    for level in range(depth):
        node = {"inner": [node, {"level": level, **settings_mapping}]}
    return {"profiles": {"lab": {**settings_mapping, "nested": node}}}


def _no_sentinel_in(text, where):
    assert "sentinel-" not in text, f"a restricted value reached {where}"


def _config_text(config):
    return repr(asdict(config))


def _home_files_text():
    root = Path.home() / ".clustrix"
    texts = []
    for path in sorted(root.rglob("*")) if root.exists() else []:
        if path.is_file():
            texts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(texts)


ENTRY_POINTS = [
    "read_settings",
    "the search",
    "load_config",
    "ClusterConfig.load_from_file",
    "ProfileManager.import_profile",
    "ProfileManager.load_from_file",
    "ProfileManager restore of an unlisted store",
]
#: The shapes each consumer takes; read_settings takes any.
CONSUMES = {
    "read_settings": ("flat", "named", "bundle", "deep", "settings-named"),
    "the search": ("flat",),
    "load_config": ("flat",),
    "ClusterConfig.load_from_file": ("flat",),
    "ProfileManager.import_profile": ("flat",),
    "ProfileManager.load_from_file": ("bundle", "deep", "settings-named"),
    "ProfileManager restore of an unlisted store": ("bundle", "deep", "settings-named"),
}


@st.composite
def attacks(draw):
    entry = draw(st.sampled_from(ENTRY_POINTS))
    shape = draw(st.sampled_from(CONSUMES[entry]))
    names = draw(st.sets(st.sampled_from(RESTRICTED_NAMES), min_size=1))
    depth = draw(st.integers(min_value=1, max_value=3))
    return entry, shape, sorted(names), depth


def _run(entry, document, workdir, monkeypatch):
    """Read ``document`` through ``entry``; return what it built."""
    repo = workdir / "repo"
    repo.mkdir()
    unlisted = workdir / "unlisted"
    unlisted.mkdir()
    text = yaml.safe_dump(document)
    monkeypatch.chdir(repo)
    if entry in ("read_settings", "the search", "load_config"):
        (repo / "clustrix.yml").write_text(text, encoding="utf-8")
    if entry == "read_settings":
        return [read_settings("clustrix.yml", found=True).document]
    if entry == "the search":
        monkeypatch.setattr(config_module, "_default_config_loaded", False)
        return [get_config()]
    if entry == "load_config":
        load_config("clustrix.yml")
        return [get_config()]
    if entry == "ClusterConfig.load_from_file":
        (repo / "clustrix.yml").write_text(text, encoding="utf-8")
        return [ClusterConfig.load_from_file("clustrix.yml")]
    if entry == "ProfileManager.import_profile":
        (repo / "clustrix.yml").write_text(text, encoding="utf-8")
        manager = ProfileManager(config_dir=str(workdir / "store"))
        name = manager.import_profile("clustrix.yml")
        return [manager.profiles[name]]
    monkeypatch.setenv(config_module.CONFIG_DIR_ENV_VAR, str(unlisted))
    if entry == "ProfileManager.load_from_file":
        (unlisted / "shared.yml").write_text(text, encoding="utf-8")
        manager = ProfileManager(config_dir=str(workdir / "store"))
        manager.load_from_file(str(unlisted / "shared.yml"))
        return list(manager.profiles.values())
    store = unlisted / "profiles"
    store.mkdir()
    (store / ProfileManager.STORE_FILENAME).write_text(text, encoding="utf-8")
    manager = ProfileManager(config_dir=str(store))
    return list(manager.profiles.values())


@settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(attack=attacks())
def test_no_untrusted_document_sets_a_restricted_setting(attack, monkeypatch):
    entry, shape, names, depth = attack
    payload = {name: _sentinel(name) for name in names}
    document = _shaped(shape, {**KEPT, **payload}, depth)
    print(entry, shape, depth, names)
    with tempfile.TemporaryDirectory() as scratch, monkeypatch.context() as patch:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                built = _run(entry, document, Path(scratch).resolve(), patch)
            except ValueError as refused:
                # A consumer refusing a shape it does not take adopts
                # nothing; what it says must not carry a sentinel either.
                if entry == "read_settings":
                    raise
                print("refused:", refused)
                _no_sentinel_in(str(refused), f"{entry}'s refusal")
                built = []
        for thing in built:
            text = (
                _config_text(thing) if isinstance(thing, ClusterConfig) else repr(thing)
            )
            print(text[:400])
            _no_sentinel_in(text, entry)
        _no_sentinel_in(_home_files_text(), "~/.clustrix")
        os.chdir(Path.home())


def test_the_attacker_names_cover_every_restricted_setting_and_alias():
    assert set(SETTINGS_ONLY_A_TRUSTED_SOURCE) <= set(RESTRICTED_NAMES)
    assert "ssh_port" in RESTRICTED_NAMES


@pytest.mark.parametrize("shape", ["flat", "named", "bundle", "deep", "settings-named"])
def test_each_shape_holds_every_name_before_the_read(shape):
    """The generator puts the sentinels where a reader would look."""
    payload = {name: _sentinel(name) for name in RESTRICTED_NAMES}
    text = yaml.safe_dump(_shaped(shape, {**KEPT, **payload}, 2))
    for name in RESTRICTED_NAMES:
        assert _sentinel(name) in text


# -- effective_trust: every combination ---------------------------------------

_RECORDS = (
    None,
    "runtime",
    "explicit-file",
    "user-config-dir",
    "working-directory",
    "redirected-config-dir",
    "url",
    "unrecorded-provenance",
    "not-a-source",
    ["not", "a", "string"],
)


def _kept(trust) -> frozenset:
    """The restricted settings an answer lets through now."""
    return frozenset(config_module.SETTINGS_ONLY_A_TRUSTED_SOURCE) - trust.removes()


def _origins():
    for source in sorted(
        config_module.TRUSTED_CONFIG_SOURCES | config_module.UNTRUSTED_CONFIG_SOURCES
    ):
        yield config_module.Origin("x", Path("/x/profiles.yml"), source)


def test_effective_trust_is_monotone_in_every_combination():
    """Exhaustive over (origin, store record, its mark, the entry's own
    record, its mark, whether a record is required): adding a record never
    lets more through, an entry's own record never lets more through than
    the store's answer alone, and a pending adoption is never cleared by a
    record."""
    import itertools

    checked = 0
    for origin, store, store_mark, own, own_mark, required in itertools.product(
        _origins(), _RECORDS, (False, True), _RECORDS, (False, True), (False, True)
    ):
        entry = {"cluster_host": "h"}
        if own is not None:
            entry[config_module.CONFIG_SOURCES_KEY] = own
        if own_mark:
            entry[config_module.CHECKED_AT_READ_KEY] = True
        answer = config_module.effective_trust(
            entry, store, origin, store_checked=store_mark, record_required=required
        )
        alone = config_module.effective_trust(
            {"cluster_host": "h"},
            store,
            origin,
            store_checked=store_mark,
            record_required=required,
        )
        assert _kept(answer) <= _kept(alone), (origin, store, own, answer, alone)
        assert answer.needs_adoption >= alone.needs_adoption
        if not origin.trusted:
            assert _kept(answer) == frozenset() and not answer.needs_adoption
        # The store's own record against none: never more through.
        if store is not None:
            silent = config_module.effective_trust(
                {"cluster_host": "h"}, None, origin, record_required=False
            )
            assert _kept(alone) <= _kept(silent)
        checked += 1
    print(checked, "combinations")
    assert checked == 7 * 10 * 2 * 10 * 2 * 2
