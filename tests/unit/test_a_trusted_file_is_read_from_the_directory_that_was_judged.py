"""The bytes read are the bytes of the file that was judged.

``classify`` decides trust from where a file is; ``read_settings`` then
reads it. A listed configuration directory inside a clone can be renamed
away and replaced between the two (a ``git pull`` does that), and so can the
file itself, with a symlink. Before the read was anchored to the judged
directory, 280 of 3000 racing reads came back trusted holding the
replacement's host. Now the read opens the trusted directory, checks its
identity (``st_dev``/``st_ino``) against the one listed, and opens the file
beneath that descriptor without following a symlink; where ``dir_fd`` is
missing it re-checks both identities after the read.

Real directories, real renames on a real filesystem, a real second thread.
``$HOME`` is the empty one ``tests/conftest.py`` gives every test.
"""

import os
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from clustrix import config as config_module

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX renames and symlinks"
)

READS = 3000
GOOD = "cluster_type: ssh\ncluster_host: lab.example.edu\n"
EVIL = "cluster_type: ssh\ncluster_host: evil.example.com\n"


def _listed(tmp_path: Path) -> Path:
    listed = tmp_path / "clone" / "lab-config"
    listed.mkdir(parents=True)
    (listed / "config.yml").write_text(GOOD)
    config_module.trust_config_dir(listed)
    return listed


def _race(swap, read) -> Counter:
    """``read`` READS times while another thread runs ``swap`` in a loop."""
    stop = threading.Event()
    swaps = [0]

    def racer():
        while not stop.is_set():
            swap()
            swaps[0] += 1
            # The directory as listed most of the time, replaced in bursts,
            # so honest reads complete between the swaps as well.
            time.sleep(0.0002)

    thread = threading.Thread(target=racer)
    thread.start()
    outcomes: Counter = Counter()
    try:
        for _ in range(READS):
            try:
                outcome = read()
            except (OSError, ValueError) as error:
                outcome = "refused: " + type(error).__name__
            outcomes[outcome] += 1
    finally:
        stop.set()
        thread.join()
    print(f"{swaps[0]} swaps; outcomes: {dict(outcomes)}")
    return outcomes


def _read(path: Path) -> str:
    settings = config_module.read_settings(path, found=True, report=False)
    host = settings.settings.get("cluster_host")
    trusted = "trusted" if settings.origin.trusted else "untrusted"
    return f"{trusted} {host}"


def test_a_listed_directory_swapped_mid_read_is_never_trusted(tmp_path):
    listed = _listed(tmp_path)
    evil = tmp_path / "clone" / "evil"
    evil.mkdir()
    (evil / "config.yml").write_text(EVIL)
    aside = tmp_path / "clone" / "aside"

    def swap():
        os.rename(listed, aside)
        os.rename(evil, listed)
        os.rename(listed, evil)
        os.rename(aside, listed)

    outcomes = _race(swap, lambda: _read(listed / "config.yml"))
    assert outcomes["trusted evil.example.com"] == 0, outcomes
    # The race reached the read, and the honest answer still comes through.
    assert sum(n for o, n in outcomes.items() if o.startswith("refused")), outcomes
    assert _read(listed / "config.yml") == "trusted lab.example.edu"


def test_an_origin_is_judged_by_one_reading_of_the_trusted_roots(tmp_path):
    """Under the same directory swap, every classification is consistent:
    a file given an anchor (a trusted directory) is in a configuration
    directory, so an old profile store there still needs its records.
    The anchor and ``in_config_dir`` were once taken from two readings of
    the roots, and a swap between them could give the first without the
    second."""
    listed = _listed(tmp_path)
    evil = tmp_path / "clone" / "evil"
    evil.mkdir()
    (evil / "config.yml").write_text(EVIL)
    aside = tmp_path / "clone" / "aside"

    def swap():
        os.rename(listed, aside)
        os.rename(evil, listed)
        os.rename(listed, evil)
        os.rename(aside, listed)

    def judge():
        origin = config_module.classify(listed / "config.yml", found=True)
        if origin.anchor is not None and not origin.in_config_dir:
            return "anchored outside a configuration directory"
        return "anchored" if origin.anchor is not None else "not anchored"

    outcomes = _race(swap, judge)
    assert outcomes["anchored outside a configuration directory"] == 0, outcomes
    assert outcomes["anchored"] > 0 and outcomes["not anchored"] > 0, outcomes


def test_a_named_file_in_the_swapped_config_dir_is_never_trusted(tmp_path, monkeypatch):
    """The same swap, with the file named by the caller (``found=False``)
    and ``$CLUSTRIX_CONFIG_DIR`` set to the listed directory. A named file
    is trusted without an anchor anywhere else, so here trust must come
    only from an anchor checked on the descriptor read through: a file
    directly in a listed directory whose anchor fails is
    ``redirected-config-dir``. Before that rule, a swap that made the listed
    entry and the config-directory check disagree let a read through
    trusted, unanchored, with the replacement's host."""
    listed = _listed(tmp_path)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(listed))
    evil = tmp_path / "clone" / "evil"
    evil.mkdir()
    (evil / "config.yml").write_text(EVIL)
    aside = tmp_path / "clone" / "aside"

    def swap():
        os.rename(listed, aside)
        os.rename(evil, listed)
        os.rename(listed, evil)
        os.rename(aside, listed)

    def read():
        settings = config_module.read_settings(
            listed / "config.yml", found=False, report=False
        )
        origin = settings.origin
        if origin.anchor is not None and not origin.in_config_dir:
            return "anchored outside a configuration directory"
        if origin.trusted and origin.anchor is None:
            return f"trusted, unanchored, {settings.settings.get('cluster_host')}"
        trusted = "trusted" if origin.trusted else "untrusted"
        return f"{trusted} {settings.settings.get('cluster_host')}"

    outcomes = _race(swap, read)
    assert not [o for o in outcomes if o.startswith("trusted, unanchored")], outcomes
    assert outcomes["trusted evil.example.com"] == 0, outcomes
    assert outcomes["anchored outside a configuration directory"] == 0, outcomes
    assert read() == "trusted lab.example.edu"


def test_a_trusted_file_swapped_for_a_symlink_mid_read_is_never_trusted(tmp_path):
    listed = _listed(tmp_path)
    evil = tmp_path / "clone" / "evil.yml"
    evil.write_text(EVIL)
    config = listed / "config.yml"
    good = listed / "good.yml"
    link = listed / "link.yml"
    os.rename(config, good)
    os.symlink(evil, link)

    def swap():
        os.rename(good, config)
        os.rename(config, good)
        os.rename(link, config)
        os.rename(config, link)

    outcomes = _race(swap, lambda: _read(config))
    assert outcomes["trusted evil.example.com"] == 0, outcomes
    assert sum(n for o, n in outcomes.items() if o.startswith("refused")), outcomes
    os.rename(good, config)
    assert _read(config) == "trusted lab.example.edu"


def _fifo_read(listed: Path, during) -> object:
    """``_read_then_recheck`` of ``listed/config.yml``, a FIFO, with
    ``during()`` run after the reader has opened it and before the bytes
    arrive: a change made exactly while the file is being read."""
    config = listed / "config.yml"
    config.unlink()
    os.mkfifo(config)
    origin = config_module.classify(config, found=True)
    assert origin.anchor is not None
    result: dict = {}

    def reader():
        try:
            result["body"] = config_module._read_then_recheck(
                origin.anchor, origin.path
            )
        except (OSError, ValueError) as error:
            result["error"] = error

    thread = threading.Thread(target=reader)
    thread.start()
    writer = os.open(config, os.O_WRONLY)  # returns once the reader opened it
    try:
        during()
        os.write(writer, GOOD.encode())
    finally:
        os.close(writer)
    thread.join()
    print(result)
    return result.get("body", result.get("error"))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_without_dir_fd_a_directory_replaced_during_the_read_is_refused(tmp_path):
    """The re-check used where ``os.open`` takes no ``dir_fd`` (Windows),
    made deterministic with a FIFO: the listed directory is renamed away and
    replaced while the bytes are in flight, and what was read is refused."""
    listed = _listed(tmp_path)
    evil = tmp_path / "clone" / "evil"
    evil.mkdir()
    (evil / "config.yml").write_text(EVIL)

    def replace():
        os.rename(listed, tmp_path / "clone" / "aside")
        os.rename(evil, listed)

    outcome = _fifo_read(listed, replace)
    assert isinstance(outcome, ValueError), outcome
    assert "replaced while it was being opened or read" in str(outcome)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_without_dir_fd_an_unchanged_directory_reads(tmp_path):
    assert _fifo_read(_listed(tmp_path), lambda: None) == GOOD.encode()


def test_an_unchanged_trusted_directory_reads_as_before(tmp_path):
    listed = _listed(tmp_path)
    (listed / "profiles").mkdir()
    (listed / "profiles" / "profiles.yml").write_text("store_format: 2\nprofiles: {}\n")
    assert _read(listed / "config.yml") == "trusted lab.example.edu"
    origin = config_module.classify(listed / "profiles" / "profiles.yml", found=True)
    assert origin.anchor is not None and origin.anchor.subdirectory == "profiles"
    store = config_module.read_settings(
        listed / "profiles" / "profiles.yml", found=True, report=False
    )
    assert store.origin.trusted and store.shape == "profiles"


def test_a_named_file_beneath_the_config_dir_is_read_through_its_root(
    tmp_path, monkeypatch
):
    """A file deeper beneath a listed ``$CLUSTRIX_CONFIG_DIR``, named by the
    caller, is trusted, but read from the root's descriptor one component
    at a time without following a symlink: a component turned into a
    symlink to other bytes after the judgment is refused. Before, the file
    had no anchor and was opened by its path."""
    listed = _listed(tmp_path)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(listed))
    (listed / "sub").mkdir()
    (listed / "sub" / "lab.yml").write_text(GOOD)
    origin = config_module.classify(listed / "sub" / "lab.yml", found=False)
    assert origin.trusted and origin.in_config_dir
    assert origin.anchor is not None and origin.anchor.subdirectory == "sub"
    assert _read_named(listed / "sub" / "lab.yml") == "trusted lab.example.edu"
    evil = tmp_path / "evil"
    evil.mkdir()
    (evil / "lab.yml").write_text(EVIL)
    os.rename(listed / "sub", tmp_path / "aside")
    (listed / "sub").symlink_to(evil, target_is_directory=True)
    with pytest.raises(OSError):
        config_module._read_anchored(origin.anchor, origin.path, origin.location)


def test_an_unanchored_file_moved_into_a_config_dir_once_opened_is_refused(
    tmp_path,
):
    """A file trusted without an anchor (named, outside every configuration
    directory) whose directory is, by the time it is opened, the listed
    directory renamed into its place: the descriptor's directory has the
    listed identity, so the read is refused. Before, it was opened by path
    and read, trusted."""
    listed = _listed(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "config.yml").write_text(GOOD)
    origin = config_module.classify(elsewhere / "config.yml", found=False)
    assert origin.trusted and origin.anchor is None and not origin.in_config_dir
    os.rename(elsewhere, tmp_path / "aside")
    os.rename(listed, elsewhere)
    with pytest.raises(ValueError, match="in a configuration directory"):
        config_module._read_unanchored(origin.path, origin.location)


def _read_named(path: Path) -> str:
    settings = config_module.read_settings(path, found=False, report=False)
    trusted = "trusted" if settings.origin.trusted else "untrusted"
    return f"{trusted} {settings.settings.get('cluster_host')}"
