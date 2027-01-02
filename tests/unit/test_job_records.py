"""Call keys and job records (#183, stage 1).

The key has to be the same for the same call in a *different process* --
that is the whole point of it: the process that submitted the job is the
one that is gone. Each stability case therefore runs a real script in fresh
interpreters with different ``PYTHONHASHSEED`` values, which is what makes
set iteration order (and cloudpickle output) differ between processes.
"""

import errno
import json
import os
import time
import stat
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from clustrix import job_records
from clustrix.config import ClusterConfig
from tests.markers import requires_job_records, requires_posix_modes

SCRIPT = textwrap.dedent("""
    import sys
    import numpy as np
    from clustrix import job_records
    from clustrix.config import ClusterConfig

    SCALE = {"a": 1, "b": 2}
    TAGS = {"x", "y", "z", "w"}

    def helper(v):
        return v * OFFSET

    def f(n, data):
        s = 0
        for i in range(n):
            s += helper(i) * SCALE["a"] + len(TAGS)
        return s + float(np.sum(data))

    OFFSET = int(sys.argv[2])
    config = ClusterConfig(cluster_type="slurm", cluster_host="h", username="u")
    print(job_records.call_key(
        f, (int(sys.argv[1]), np.arange(4)), {"k": {"p", "q", "r"}},
        config=config, job_config={"cores": 2, "memory": "1GB"},
        requirements={"numpy": "2.0"},
    ))
    """)


def _key_in_new_process(tmp_path: Path, seed: str, n: int = 3, offset: int = 2):
    script = tmp_path / "call.py"
    script.write_text(SCRIPT)
    # This checkout, not whatever clustrix the interpreter would find.
    root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONPATH=root)
    out = subprocess.run(
        [sys.executable, str(script), str(n), str(offset)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return out.stdout.strip().splitlines()[-1]


@requires_job_records
def test_same_call_same_key_in_different_processes(tmp_path):
    keys = {_key_in_new_process(tmp_path, seed) for seed in ("0", "1", "12345")}
    print("keys from three processes:", keys)
    assert len(keys) == 1
    (key,) = keys
    assert len(key) == 64


class Collides:
    """A set has these in the order in which they were added."""

    def __init__(self, name, held):
        self.name = name
        self.held = held

    def __hash__(self):
        return 0


def test_the_order_of_a_set_is_not_in_a_digest():
    """A set of classes has another order in every process. What was met in one
    of them counted as seen for the next, and for all that came after the set."""

    def digest(names):
        held = ["the same list"]
        items = {name: Collides(name, held) for name in "abc"}
        found = {items[name] for name in names}
        assert [item.name for item in found] == list(names)
        return job_records.canonical_digest((found, items["b"], held))

    assert digest("abc") == digest("cba") == digest("bac")


def test_what_the_items_of_a_set_share_is_in_a_digest():
    """Equal parts are not the same part: a loop can tell, so a key must."""
    digest = job_records.canonical_digest

    def pair(shared):
        held = [3, 4]
        return {
            Collides("a", held),
            Collides("b", held if shared else list(held)),
        }

    assert digest(pair(True)) == digest(pair(True)) != digest(pair(False))

    def crossed(turned):
        one, two = [0], [0]
        return {
            Collides("a", (one, two)),
            Collides("b", (two, one) if turned else (one, two)),
        }

    assert digest(crossed(False)) != digest(crossed(True))

    def with_a_set_inside(shared):
        held = [3, 4]
        return {
            Collides("a", {Collides("in", held)}),
            Collides("b", held if shared else list(held)),
        }

    assert digest(with_a_set_inside(True)) != digest(with_a_set_inside(False))

    def followed_by(shared):
        held = [3, 4]
        return {Collides("a", held)}, held if shared else list(held)

    assert digest(followed_by(True)) != digest(followed_by(False))


PIECES = """
from clustrix import job_records
from clustrix.config import ClusterConfig
from clustrix.parallelize import plan

def step(i):
    return i * 2

def doubled(n):
    out = []
    for i in range(n):
        out.append(step(i) + 1)
    return out

def dispatch(function, calls):
    for position, call in enumerate(calls):
        print(job_records.call_key(
            function, call.for_key, {}, config=config, job_config={"cores": 1},
            requirements={}, piece=(position, len(calls)),
        ))
    raise SystemExit

config = ClusterConfig(cluster_type="slurm", cluster_host="h", username="u")
plan(doubled).run((3,), {}, 3, dispatch)
"""


def _keys_of_the_pieces(tmp_path, seed, source=PIECES, package=None):
    script = tmp_path / "loop.py"
    script.write_text(source)
    package = package or Path(__file__).resolve().parents[2]
    env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONPATH=str(package))
    command = [sys.executable, str(script)]
    done = subprocess.run(command, capture_output=True, text=True, env=env, check=True)
    keys = done.stdout.split()
    assert len(set(keys)) == 3
    return keys


@requires_job_records
def test_the_pieces_of_a_loop_have_the_same_keys_in_every_process(tmp_path):
    """Or what an interrupted loop had finished is not found again."""
    first = _keys_of_the_pieces(tmp_path, "0")
    for seed in ("1", "2", "12345", "random", "random"):
        assert _keys_of_the_pieces(tmp_path, seed) == first


@requires_job_records
def test_the_loggers_are_not_in_the_keys_of_the_pieces(tmp_path):
    """A first call imports more than the one that resumes it, and each library
    sets its own loggers. The warning filters can change what a loop gives."""

    def after(*lines):
        # Below the functions, whose line numbers are in a key.
        source = PIECES.replace("config =", "\n".join([*lines, "config ="]))
        return _keys_of_the_pieces(tmp_path, "0", source)

    first = after()
    logs = "import logging", "logging.getLogger('a.library').setLevel(10)"
    assert after(*logs) == first
    strict = "import warnings", "warnings.simplefilter('error')"
    assert after(*strict) != first


@requires_job_records
@pytest.mark.parametrize(
    "before, after", [("step(i) + 1", "step(i) + 2"), ("i * 2", "i * 3")]
)
def test_a_changed_loop_or_helper_gives_its_pieces_new_keys(tmp_path, before, after):
    assert PIECES.count(before) == 1
    first = _keys_of_the_pieces(tmp_path, "0")
    changed = _keys_of_the_pieces(tmp_path, "0", PIECES.replace(before, after))
    assert not set(first) & set(changed)


@requires_job_records
@pytest.mark.parametrize(
    "before, after",
    [
        ("seconds = time.perf_counter() - started", "seconds = 1.0"),
        ("packed_end = packed[i] * shape[i]", "packed_end = packed[i]"),
    ],
    ids=["run_piece", "a function of a method"],
)
def test_a_changed_runner_gives_the_pieces_new_keys(tmp_path, before, after):
    first = _keys_of_the_pieces(tmp_path, "0")
    root = Path(__file__).resolve().parents[2]
    ignore = shutil.ignore_patterns("__pycache__")
    shutil.copytree(root / "clustrix", tmp_path / "other" / "clustrix", ignore=ignore)
    runner = tmp_path / "other" / "clustrix" / "loop_piece.py"
    source = runner.read_text(encoding="utf-8")
    assert source.count(before) == 1
    runner.write_text(source.replace(before, after), encoding="utf-8")
    changed = _keys_of_the_pieces(tmp_path, "0", package=tmp_path / "other")
    assert not set(first) & set(changed)


@requires_job_records
def test_changed_argument_or_code_gives_a_new_key(tmp_path):
    base = _key_in_new_process(tmp_path, "1")
    other_arg = _key_in_new_process(tmp_path, "1", n=4)
    other_global = _key_in_new_process(tmp_path, "1", offset=3)
    print(base, other_arg, other_global)
    assert len({base, other_arg, other_global}) == 3


def _key(func, config=None, job_config=None, **extra):
    return job_records.call_key(
        func,
        (1,),
        {},
        config=config
        or ClusterConfig(cluster_type="slurm", cluster_host="h", username="u"),
        job_config=job_config or {"cores": 1},
        requirements={},
        **extra,
    )


def _plain(x):
    return x + 1


@requires_job_records
def test_code_target_resources_and_inputs_all_change_the_key(tmp_path):
    def edited(x):
        return x + 2

    base = _key(_plain)
    assert _key(_plain) == base
    assert _key(edited) != base
    other_host = ClusterConfig(cluster_type="slurm", cluster_host="h2", username="u")
    assert _key(_plain, config=other_host) != base
    assert _key(_plain, job_config={"cores": 2}) != base

    data = tmp_path / "in.csv"
    data.write_text("1,2\n")
    with_input = _key(_plain, inputs=[data])
    assert with_input != base
    data.write_text("1,3\n")
    assert _key(_plain, inputs=[data]) != with_input
    with pytest.raises(FileNotFoundError):
        _key(_plain, inputs=[tmp_path / "missing"])


def _record_on_disk(key, config):
    record = job_records.JobRecord.new(key, config)
    record.staged("/remote/job_1_0123abcd", "k" * 64)
    record.submitted("4242")
    return job_records.record_path(key)


SLURM = dict(cluster_type="slurm", cluster_host="h", username="u")


@requires_job_records
@requires_posix_modes
def test_record_and_secret_are_0600_in_a_0700_directory():
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    secret = job_records.records_dir() / ".secret"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    record = job_records.JobRecord.new(key, config)
    record.staged("/remote/job_1_0123abcd", "k" * 64)
    path = job_records.record_path(key)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    record.submitted("4242")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@requires_job_records
def test_record_holds_what_resume_needs():
    # conftest points CLUSTRIX_CONFIG_DIR at $HOME/.clustrix, the default.
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    record = job_records.JobRecord.new(key, config)
    record.staged("/remote/job_1_0123abcd", "k" * 64)
    path = job_records.record_path(key)
    assert path == Path.home() / ".clustrix" / "jobs" / f"{key}.json"
    data = json.loads(path.read_text())
    assert data["state"] == "staged" and data["job_id"] is None
    record.submitted("4242")
    data = json.loads(path.read_text())
    print(json.dumps({k: v for k, v in data.items() if k != "result_key"}))
    assert data["backend"] == "slurm"
    assert data["target"]["cluster_host"] == "h"
    assert data["job_id"] == "4242"
    assert data["remote_dir"] == "/remote/job_1_0123abcd"
    assert data["result_key"] == "k" * 64
    assert data["state"] == "submitted"
    loaded = job_records.JobRecord.load(key, config)
    assert loaded is not None
    assert loaded.job_info()["result_key"] == "k" * 64
    assert "k" * 64 not in repr(loaded)
    assert job_records.JobRecord.load("0" * 64, config) is None
    with pytest.raises(ValueError):
        job_records.record_path("../../etc/passwd")


@requires_job_records
def test_a_record_for_another_target_or_key_is_refused():
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    path = _record_on_disk(key, config)
    other_host = ClusterConfig(**{**SLURM, "cluster_host": "h2"})
    assert job_records.JobRecord.load(key, other_host) is None
    other_backend = ClusterConfig(**{**SLURM, "cluster_type": "ssh"})
    assert job_records.JobRecord.load(key, other_backend) is None
    # A record copied to another key's name is not that key's record.
    other_key = "f" * 64
    job_records.write_text_securely(
        job_records.record_path(other_key), path.read_text()
    )
    assert job_records.JobRecord.load(other_key, config) is None
    # Not a JSON object at all.
    job_records.write_text_securely(path, "[1, 2]")
    assert job_records.JobRecord.load(key, config) is None


@requires_job_records
@requires_posix_modes
def test_a_record_others_could_have_written_is_refused():
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    path = _record_on_disk(key, config)
    assert job_records.JobRecord.load(key, config) is not None

    path.chmod(0o640)
    assert job_records.JobRecord.load(key, config) is None
    path.chmod(0o600)

    path.parent.chmod(0o770)
    assert job_records.JobRecord.load(key, config) is None
    path.parent.chmod(0o700)
    assert job_records.JobRecord.load(key, config) is not None


@requires_job_records
def test_a_symlink_or_directory_in_a_record_s_place_is_not_followed(tmp_path):
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    path = _record_on_disk(key, config)
    target = tmp_path / "elsewhere.json"
    target.write_text(path.read_text())
    target.chmod(0o600)
    path.unlink()
    path.symlink_to(target)
    assert job_records.JobRecord.load(key, config) is None
    assert job_records.list_records() == []
    path.unlink()
    path.mkdir()
    assert job_records.JobRecord.load(key, config) is None
    path.rmdir()
    # The secret too: a call key is never made with a secret read elsewhere
    # (the call is then unkeyable, so it runs without a record).
    secret = job_records.records_dir() / ".secret"
    secret.unlink()
    secret.symlink_to(target)
    with pytest.raises(job_records.Unkeyable, match="it must be a regular file"):
        _key(_plain)


@requires_job_records
def test_a_record_swapped_in_after_its_checks_is_refused():
    """The checks are made on an ``os.lstat``; the file then opened must be
    that same file, by ``(st_dev, st_ino)``, or it is not read."""
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    path = _record_on_disk(key, config)
    seen = os.lstat(path)
    assert json.loads(job_records._read_if_unchanged(path, seen))["key"] == key
    # Another file of the same kind, owner and mode put in its place.
    job_records.write_text_securely(path, path.read_text())
    assert not job_records._not_private(os.lstat(path), False)
    with pytest.raises(PermissionError, match="replaced while it was being opened"):
        job_records._read_if_unchanged(path, seen)
    assert job_records.JobRecord.load(key, config) is not None  # checked afresh


@requires_posix_modes
def test_a_records_file_and_directory_are_checked_for_owner_and_bits(tmp_path):
    loose = tmp_path / "loose"
    loose.write_text("x")
    folder = tmp_path / "folder"
    folder.mkdir()
    link = tmp_path / "link"
    link.symlink_to(loose)
    check = job_records._not_private
    for mode in (0o640, 0o604, 0o610):
        loose.chmod(mode)
        assert "owned by you with mode 0600" in check(os.lstat(loose), False)
    loose.chmod(0o600)
    assert check(os.lstat(loose), False) == ""
    for mode in (0o770, 0o702):
        folder.chmod(mode)
        assert "nobody else can write to" in check(os.lstat(folder), True)
    folder.chmod(0o750)
    assert check(os.lstat(folder), True) == ""
    assert check(os.lstat(link), False) != ""
    assert check(os.lstat(folder), False) != ""
    assert check(os.lstat(loose), True) != ""
    # Owned by someone else: the superuser's root directory.
    if os.getuid() != 0:
        assert "owned by you" in check(os.lstat("/"), True)


@pytest.mark.parametrize(
    "os_name, refused",
    [("nt", job_records.NO_RECORDS_ON_WINDOWS), ("posix", "")],
)
def test_records_are_refused_on_windows_and_kept_on_posix(os_name, refused):
    """The one platform decision, each branch run here by its ``os.name``."""
    assert job_records.records_refused_on(os_name) == refused


@pytest.mark.skipif(
    os.name != "nt", reason="Windows only: on POSIX records are kept and used"
)
def test_on_windows_no_record_is_written_or_read(caplog, monkeypatch):
    """What the refusal means where it applies, through every way in."""
    import logging

    import clustrix
    from clustrix import job_status

    reason = job_records.NO_RECORDS_ON_WINDOWS
    monkeypatch.setattr(job_records, "_refusal_logged", False)
    config = ClusterConfig(**SLURM)
    assert not job_records.records_are_trusted(config)
    with pytest.raises(job_records.Unkeyable, match=reason):
        _key(_plain)
    assert job_records.group_key(config, _plain, {}, [[1]]) is None
    assert job_records.JobRecord.load("0" * 64, config) is None
    with caplog.at_level(logging.WARNING, logger="clustrix.job_records"):
        assert job_records.list_records() == []
        assert clustrix.jobs() == []
        for ask in (job_status.status, job_status.cancel, clustrix.resume):
            with pytest.raises(LookupError, match=reason):
                ask("0" * 64)
    assert [r.getMessage() for r in caplog.records].count(reason) == 1
    assert not job_records.records_dir().exists()


@requires_job_records
def test_no_records_in_a_redirected_config_dir(tmp_path, monkeypatch):
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    _record_on_disk(key, config)
    monkeypatch.setenv("CLUSTRIX_CONFIG_DIR", str(tmp_path / "redirected"))
    assert not job_records.records_are_trusted(config)
    job_records.JobRecord.new(key, config).save(state="submitted")
    assert job_records.JobRecord.load(key, config) is None


def test_only_a_generated_job_dir_under_the_work_root_is_accepted():
    ok = job_records.is_generated_job_dir
    assert ok(
        "/home/u/.clustrix/jobs/job_1700000000_0123abcd", "/home/u/.clustrix/jobs"
    )
    assert ok("/w/job_1_0123abcd", "/w/")
    assert not ok("/w/job_1_0123abcd/../../etc", "/w")
    assert not ok("/w/sub/job_1_0123abcd", "/w")
    assert not ok("/elsewhere/job_1_0123abcd", "/w")
    assert not ok("/w/job_1_0123abcd; rm -rf ~", "/w")
    assert not ok(None, "/w")


def test_input_tree_digest_is_framed(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    (a / "x").mkdir(parents=True)
    (b / "x").mkdir(parents=True)
    # Same concatenation of names and bytes, different trees.
    (a / "x" / "ab").write_bytes(b"c")
    (b / "x" / "a").write_bytes(b"bc")
    assert job_records.path_digest(a) != job_records.path_digest(b)
    # A file and a one-file tree holding the same bytes differ.
    (tmp_path / "f").write_bytes(b"c")
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "f").write_bytes(b"c")
    assert job_records.path_digest(tmp_path / "f") != job_records.path_digest(
        tmp_path / "t"
    )
    before = job_records.path_digest(a)
    (a / "x" / "ab").write_bytes(b"d")
    assert job_records.path_digest(a) != before


def test_an_object_that_cannot_be_described_is_reported_as_unkeyable():
    import threading

    with pytest.raises(job_records.Unkeyable):
        job_records.canonical_digest(threading.Lock())


def test_a_compiled_pattern_and_a_dataclass_are_described_by_what_they_hold():
    """A warning filter's message pattern (a divided loop's pieces carry
    the caller's filters) and a dataclass handed in (its fields' metadata
    is a ``mappingproxy``) were Unkeyable -- ``__reduce_ex__`` refuses
    both -- so every such call kept no job record and could not be resumed
    (#183; review of fac6b45, F2). Each is described by what it holds: the
    same value gives the same digest, a different one another."""
    import dataclasses
    import re
    import types

    def make(default):
        @dataclasses.dataclass
        class Rec:
            n: int = default

        Rec.__module__ = __name__
        Rec.__qualname__ = "Rec"
        return Rec

    digest = job_records.canonical_digest
    patterns = [digest(re.compile(p, f)) for p, f in (("a.*", 0), ("a.*", 0))]
    print("patterns:", patterns)
    assert patterns[0] == patterns[1]
    assert digest(re.compile("a.*")) != digest(re.compile("b.*"))
    assert digest(re.compile("a.*")) != digest(re.compile("a.*", re.I))
    assert digest(make(1)) == digest(make(1))
    assert digest(make(1)) != digest(make(2))
    proxies = [digest(types.MappingProxyType(d)) for d in ({"k": 1}, {"k": 2})]
    assert proxies[0] != proxies[1]


@requires_job_records
def test_jobs_lists_records_without_their_hmac_keys():
    import clustrix

    assert clustrix.jobs() == []
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    _record_on_disk(key, config)
    (listed,) = clustrix.jobs()
    print(listed)
    assert listed["key"] == key and listed["job_id"] == "4242"
    assert "result_key" not in listed
    assert "k" * 64 not in json.dumps(listed)


@requires_job_records
def test_resume_refuses_what_it_cannot_take_back():
    import clustrix
    from clustrix.config import configure

    configure(**SLURM)
    with pytest.raises(LookupError, match="No job record"):
        clustrix.resume("0" * 64)
    key = _key(_plain)
    record = job_records.JobRecord.new(key, ClusterConfig(**SLURM))
    record.staged("/remote/job_1_0123abcd", "k" * 64)
    record.save(state=job_records.DELIVERED)
    with pytest.raises(ValueError, match="'delivered'"):
        clustrix.resume(key)
    # A record for another host is not this configuration's to resume.
    configure(cluster_host="h2")
    with pytest.raises(LookupError):
        clustrix.resume(key)


@requires_job_records
def test_identical_pieces_of_one_loop_have_different_keys():
    # A loop whose chunks are identical: [5, 5] and [5, 5].
    def body(env, chunk):
        return [x * x for x in chunk]

    def piece_key(position):
        return job_records.call_key(
            body,
            ({}, [5, 5]),
            {},
            config=ClusterConfig(**SLURM),
            job_config={"cores": 1},
            requirements={},
            piece=(position, 2),
        )

    assert piece_key(0) != piece_key(1)
    assert piece_key(0) == piece_key(0)
    assert _key(_plain) != piece_key(0)


@requires_job_records
def test_a_job_this_call_already_holds_is_not_adopted_twice():
    from clustrix.executor_core import ClusterExecutor

    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    _record_on_disk(key, config)
    record = job_records.JobRecord.load(key, config)
    executor = ClusterExecutor(config)
    # As if an earlier, identical piece of this call had adopted job 4242.
    executor.active_jobs["4242"] = {"manager": "scheduler", "job_id": "4242"}
    # Refused before any connection is attempted (h does not resolve).
    assert executor.adopt(record) is None


# -- live status (clustrix.status / jobs(live=True)) ------------------------


@requires_job_records
def test_status_of_a_record_for_another_target_is_not_checked():
    import clustrix
    from clustrix.config import configure

    key = _key(_plain)
    _record_on_disk(key, ClusterConfig(**SLURM))
    # The configured target is another host: the record's own host is
    # never connected to on the record's word.
    configure(cluster_type="slurm", cluster_host="elsewhere.invalid", username="u")
    started = time.monotonic()
    found = clustrix.status(key)
    print(found)
    assert time.monotonic() - started < 2
    assert found["live"] is None
    assert found["note"] == (
        "not checked: record is for slurm on h; configure that target to check it"
    )
    assert found["state"] == "submitted" and found["job_id"] == "4242"
    assert "result_key" not in found
    (listed,) = clustrix.jobs(live=True)
    assert listed["note"] == found["note"]


@requires_job_records
def test_status_on_an_unreachable_host_is_unknown_with_the_reason():
    import socket

    import clustrix
    from clustrix.config import configure

    # A port nothing listens on: bound, then closed.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    target = dict(
        cluster_type="slurm",
        cluster_host="127.0.0.1",
        cluster_port=port,
        username="u",
        ssh_host_key_policy="auto_add",
    )
    configure(**target)
    key = _key(_plain, config=ClusterConfig(**target))
    _record_on_disk(key, ClusterConfig(**target))
    started = time.monotonic()
    found = clustrix.status(key)
    print(found)
    assert time.monotonic() - started < 10
    assert found["live"] == "unknown"
    assert found["note"].startswith("could not reach 127.0.0.1")
    assert "k" * 64 not in json.dumps(found)


@requires_job_records
def test_status_of_an_ended_or_unknown_record():
    import clustrix

    config = ClusterConfig(**SLURM)
    from clustrix.config import configure

    configure(**SLURM)
    key = _key(_plain)
    record = job_records.JobRecord.new(key, config)
    record.staged("/remote/job_1_0123abcd", "k" * 64)
    # Staged, never given a job id: nothing to ask the scheduler.
    found = clustrix.status(key)
    assert found["live"] == "unknown" and "never submitted" in found["note"]
    record.save(state=job_records.DELIVERED)
    assert clustrix.status(key)["live"] == "completed"
    record.save(state=job_records.CANCELLED)
    assert clustrix.status(key)["live"] == "cancelled"
    with pytest.raises(LookupError):
        clustrix.status("e" * 64)


@requires_job_records
def test_status_of_a_divided_loop_counts_its_pieces():
    import clustrix
    from clustrix.config import configure

    configure(**SLURM)
    config = ClusterConfig(**SLURM)
    group = job_records.group_key(config, _plain, {}, [[1], [2], [3]])
    states = [job_records.DELIVERED, job_records.DELIVERED, job_records.CANCELLED]
    for position, state in enumerate(states):
        key = job_records.call_key(
            _plain,
            ({}, [position]),
            {},
            config=config,
            job_config={"cores": 1},
            requirements={},
            piece=(position, 3),
        )
        record = job_records.JobRecord.new(
            key, config, piece=(position, 3), group=group
        )
        record.staged(f"/remote/job_1_0000000{position}", "k" * 64)
        record.save(state=state)
    found = clustrix.status(group)
    print(found["summary"], [p["live"] for p in found["pieces"]])
    assert found["summary"] == "2 of 3 done"
    assert (found["done"], found["total"]) == (2, 3)
    assert [p["piece"][0] for p in found["pieces"]] == [0, 1, 2]
    assert found["live"] == "cancelled"


@requires_job_records
def test_cli_jobs_and_status_print_no_result_key():
    from click.testing import CliRunner

    from clustrix.cli import cli
    from clustrix.config import configure

    configure(**SLURM)
    key = _key(_plain)
    _record_on_disk(key, ClusterConfig(**SLURM))
    runner = CliRunner()
    listed = runner.invoke(cli, ["jobs"])
    print(listed.output)
    assert listed.exit_code == 0 and key[:12] in listed.output
    assert "job 4242" in listed.output and "k" * 64 not in listed.output
    shown = runner.invoke(cli, ["status", "e" * 64])
    assert shown.exit_code == 1


def test_a_job_line_escapes_what_the_backend_and_the_record_supplied():
    """A note carries exception text from the backend, the live state is the
    scheduler's word, and the rest is read off a record on disk: an escape
    sequence in any of them is printed escaped, never sent to the terminal."""
    from clustrix.cli import _job_line

    line = _job_line(
        {
            "key": "a" * 64,
            "backend": "slurm",
            "target": {"cluster_host": "login\x1b]0;pwned\x07.example.org"},
            "job_id": "4242\x1b[2J",
            "state": "submitted",
            "live": "RUNNING\x1b[31m",
            "note": "SSHException: \x1b[1Ahidden\rline\nbbbbbbbbbbbb  slurm@x  job 1\tz",
        }
    )

    print(line)
    assert "\x1b" not in line and "\x07" not in line and "\r" not in line
    assert (
        "\n" not in line and "\t" not in line
    ), "a field could print a line of its own"
    assert "\\nbbbbbbbbbbbb" in line and "\\tz" in line
    assert "\\x1b[2J" in line and "\\x1b[1Ahidden" in line and "\\r" in line


# -- cancel (clustrix.cancel / clustrix cancel KEY) ---------------------------


@requires_job_records
def test_cancel_refuses_a_record_for_another_target_without_connecting():
    import clustrix
    from clustrix.config import configure

    key = _key(_plain)
    _record_on_disk(key, ClusterConfig(**SLURM))
    configure(cluster_type="slurm", cluster_host="elsewhere.invalid", username="u")
    started = time.monotonic()
    with pytest.raises(ValueError, match="record is for slurm on h") as raised:
        clustrix.cancel(key)
    print(raised.value)
    assert time.monotonic() - started < 2
    # Still submitted: nothing was cancelled or recorded.
    (listed,) = clustrix.jobs()
    assert listed["state"] == "submitted"


@requires_job_records
def test_cancel_on_an_unreachable_host_says_so_and_changes_nothing():
    import socket

    import clustrix
    from clustrix.config import configure

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    target = dict(
        cluster_type="slurm",
        cluster_host="127.0.0.1",
        cluster_port=port,
        username="u",
        ssh_host_key_policy="auto_add",
    )
    configure(**target)
    key = _key(_plain, config=ClusterConfig(**target))
    _record_on_disk(key, ClusterConfig(**target))
    (outcome,) = clustrix.cancel(key)
    print(outcome["outcome"])
    assert outcome["outcome"].startswith("not cancelled: could not reach 127.0.0.1")
    assert "result_key" not in outcome
    assert clustrix.jobs()[0]["state"] == "submitted"


@requires_job_records
def test_cancel_leaves_an_ended_or_unsubmitted_record_alone():
    import clustrix
    from clustrix.config import configure

    configure(**SLURM)
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    record = job_records.JobRecord.new(key, config)
    record.staged("/remote/job_1_0123abcd", "k" * 64)
    # No connection is needed to decide either: h does not resolve.
    assert clustrix.cancel(key)[0]["outcome"] == (
        "not cancelled: never submitted, so no job to stop"
    )
    record.save(state=job_records.DELIVERED)
    assert clustrix.cancel(key)[0]["outcome"] == "not cancelled: recorded as delivered"
    with pytest.raises(LookupError):
        clustrix.cancel("e" * 64)


@requires_job_records
def test_a_key_may_be_given_by_its_first_characters():
    import clustrix
    from clustrix.config import configure

    configure(cluster_type="slurm", cluster_host="elsewhere.invalid", username="u")
    first, second = _key(_plain), _key(_plain, job_config={"cores": 2})
    for key in (first, second):
        _record_on_disk(key, ClusterConfig(**SLURM))
    assert clustrix.status(first[:12])["key"] == first
    with pytest.raises(LookupError, match="No job record"):
        clustrix.status(first[:7])  # shorter than SHORTEST_KEY
    common = os.path.commonprefix([first, second])
    if len(common) >= 8:  # astronomically unlikely, but then it is ambiguous
        with pytest.raises(LookupError, match="give more of it"):
            clustrix.status(common)


@requires_job_records
def test_cli_cancel_exits_non_zero_when_nothing_was_cancelled():
    from click.testing import CliRunner

    from clustrix.cli import cli
    from clustrix.config import configure

    configure(cluster_type="slurm", cluster_host="elsewhere.invalid", username="u")
    key = _key(_plain)
    _record_on_disk(key, ClusterConfig(**SLURM))
    runner = CliRunner()
    elsewhere = runner.invoke(cli, ["cancel", key[:12]])
    print(elsewhere.output)
    assert elsewhere.exit_code == 1 and "record is for slurm on h" in elsewhere.output
    assert runner.invoke(cli, ["cancel", "e" * 64]).exit_code == 1


# -- HuggingFace Jobs ----------------------------------------------------------

HF = dict(cluster_type="huggingface", hf_namespace="lab-a", hf_username="u")


@requires_job_records
def test_a_huggingface_record_names_its_namespace_and_is_kept_to_it():
    """The namespace is HF's "host": in the key, the target, the CLI line.

    Two namespaces are two accounts billed separately; a record for one must
    not be checked, cancelled or resumed under the other.
    """
    from click.testing import CliRunner

    import clustrix
    from clustrix.cli import cli
    from clustrix.config import configure

    config = ClusterConfig(**HF)
    other = ClusterConfig(**{**HF, "hf_namespace": "lab-b"})
    key = _key(_plain, config=config, job_config={"hf_flavor": "cpu-basic"})
    assert key != _key(_plain, config=other, job_config={"hf_flavor": "cpu-basic"})
    assert job_records.target_of(config)["hf_namespace"] == "lab-a"

    record = job_records.JobRecord.new(key, config)
    record.staged(None, "k" * 64, hf_folder=None)
    record.submitted("6b0ba8256c5d61fff18ea793")
    assert job_records.JobRecord.load(key, config).data["remote_dir"] is None
    assert job_records.JobRecord.load(key, other) is None

    configure(**{**HF, "hf_namespace": "lab-b"})
    found = clustrix.status(key)
    print(found["note"])
    assert found["live"] is None
    assert "on namespace lab-a" in found["note"]
    with pytest.raises(ValueError, match="namespace lab-a"):
        clustrix.cancel(key)
    with pytest.raises(LookupError, match="kept in the record on the machine"):
        clustrix.resume(key)

    listed = CliRunner().invoke(cli, ["jobs"])
    print(listed.output)
    assert "huggingface@lab-a" in listed.output and "k" * 64 not in listed.output


def _hf_record(key, config, job_id, folder):
    record = job_records.JobRecord.new(key, config)
    record.staged(None, "k" * 64, hf_folder=folder)
    record.submitted(job_id)
    return record


GOOD_HF_ID = "6b0ba8256c5d61fff18ea793"  # a real cpu-basic job's id
GOOD_FOLDER = {
    "bucket_id": "lab-a/clustrix-jobs-someone",
    "folder": "0123456789abcdef" * 2,
}


@pytest.mark.parametrize(
    "field, job_id, folder",
    [
        ("job id", "../../api/repos/delete", GOOD_FOLDER),
        ("job id", GOOD_HF_ID.upper(), None),
        ("bucket_id", GOOD_HF_ID, {**GOOD_FOLDER, "bucket_id": "lab-a/precious"}),
        (
            "bucket_id",
            GOOD_HF_ID,
            {**GOOD_FOLDER, "bucket_id": "lab-b/clustrix-jobs-someone"},
        ),
        (
            "bucket_id",
            GOOD_HF_ID,
            {**GOOD_FOLDER, "bucket_id": "lab-a/clustrix-jobs-x/../y"},
        ),
        ("bucket_id", GOOD_HF_ID, {**GOOD_FOLDER, "bucket_id": 7}),
        ("folder", GOOD_HF_ID, {**GOOD_FOLDER, "folder": ""}),
        ("folder", GOOD_HF_ID, {**GOOD_FOLDER, "folder": "models"}),
        (
            "folder",
            GOOD_HF_ID,
            {**GOOD_FOLDER, "folder": GOOD_FOLDER["folder"] + "/../x"},
        ),
    ],
)
@requires_job_records
def test_a_tampered_huggingface_record_is_refused(field, job_id, folder, caplog):
    """A record's job id and folder are acted on -- asked about, cancelled,
    deleted from a bucket the token can write -- so a record that
    names anything clustrix would not have written is refused, before any
    call to HuggingFace, on every path that reads one."""
    import logging

    import clustrix
    from clustrix.config import configure
    from clustrix.executor_core import ClusterExecutor
    from clustrix.hf_jobs import JOB_BUCKET_NAME

    assert GOOD_FOLDER["bucket_id"] == f"lab-a/{JOB_BUCKET_NAME}-someone"
    configure(**HF)
    config = ClusterConfig(**HF)
    key = _key(_plain, config=config, job_config={"hf_flavor": "cpu-basic"})
    record = _hf_record(key, config, job_id, folder)

    with ClusterExecutor(config) as executor:
        # The genuine shape is accepted: the check is not refusing everything.
        assert (
            executor.hf_jobs_manager.recorded_job_problem(GOOD_HF_ID, GOOD_FOLDER)
            is None
        )
        problem = executor.hf_jobs_manager.recorded_job_problem(job_id, folder)
        print(field, "->", problem)
        assert problem is not None
        with caplog.at_level(logging.WARNING, logger="clustrix.executor_core"):
            assert executor.adopt(record) is None
        assert any("Ignoring a job record" in r.getMessage() for r in caplog.records)
        with pytest.raises(ValueError, match="is refused"):
            executor.track_recorded(record)
        assert executor.hf_jobs_manager._jobs == {}

    found = clustrix.status(key)
    print(found["live"], found["note"])
    assert found["live"] == "unknown" and "is refused" in found["note"]
    (outcome,) = clustrix.cancel(key)
    assert (
        outcome["outcome"].startswith("not cancelled")
        and "is refused" in outcome["outcome"]
    )


def test_input_tree_digest_follows_a_symlinked_directory(tmp_path):
    """A job reads through a symlinked subdirectory, so the key must too.

    ``Path.rglob`` did not descend into one: editing a file under it left
    the key unchanged, and an undelivered job was resumed for the old data.
    A link back up the tree is named once, not walked for ever.
    """
    data = tmp_path / "data"
    shared = tmp_path / "shared"
    data.mkdir()
    shared.mkdir()
    (shared / "values.csv").write_text("1,2,3\n")
    (data / "linked").symlink_to(shared, target_is_directory=True)
    before = job_records.path_digest(data)
    (shared / "values.csv").write_text("4,5,6\n")
    after = job_records.path_digest(data)
    print(before, after)
    assert after != before
    (shared / "loop").symlink_to(data, target_is_directory=True)
    looped = job_records.path_digest(data)
    assert looped not in (before, after)
    assert job_records.path_digest(data) == looped


def test_every_setting_is_either_in_the_key_or_left_out_for_a_reason():
    """A new ``ClusterConfig`` field fails here until it is classified.

    Five settings that change what a job computes were missing from the
    key (``environment_variables`` among them), so a different call took
    another's result. The two tuples are the whole list.
    """
    import dataclasses

    fields = {f.name for f in dataclasses.fields(ClusterConfig)}
    in_key = set(job_records.KEY_SETTINGS)
    left_out = set(job_records.NOT_KEY_SETTINGS)
    assert not in_key & left_out
    assert fields == in_key | left_out, (fields - in_key - left_out) or (
        (in_key | left_out) - fields
    )


CHANGED_SETTINGS = {
    "plain_environment_variables": ["MODE=fast"],
    "environment_variables": {"SEED": "2"},
    "module_loads": ["gcc/12"],
    "pre_execution_commands": ["export CLX_EXTRA=x"],
    "hf_image": "python:3.12-slim",
    "replicate_local_environment": False,
    "excluded_packages": ["numpy"],
    "cluster_packages": ["requests==2.32.3"],
    "venv_post_install_commands": ["echo built"],
}


@requires_job_records
@pytest.mark.parametrize("name", sorted(CHANGED_SETTINGS))
def test_each_setting_in_the_key_changes_it(name):
    backend = (
        dict(
            cluster_type="huggingface",
            hf_namespace="ns",
            hf_image="python:3.12",
        )
        if name == "hf_image"
        else dict(SLURM, environment_variables={"SEED": "1"})
    )
    before = job_records.call_key(
        _plain,
        (1,),
        {},
        config=ClusterConfig(**backend),
        job_config={},
        requirements={},
    )
    after = job_records.call_key(
        _plain,
        (1,),
        {},
        config=ClusterConfig(**{**backend, name: CHANGED_SETTINGS[name]}),
        job_config={},
        requirements={},
    )
    print(name, before[:12], after[:12])
    assert before != after


@requires_job_records
def test_resources_that_cannot_change_the_result_are_not_in_the_key():
    def key(**job_config):
        return job_records.call_key(
            _plain,
            (1,),
            {},
            config=ClusterConfig(**SLURM),
            job_config=job_config,
            requirements={},
        )

    base = key(cores=2, memory="1GB", time="01:00:00", gpus=1)
    assert key(cores=2, memory="8GB", time="09:00:00", gpus=1) == base
    assert key(cores=4, memory="1GB", time="01:00:00", gpus=1) != base
    assert key(cores=2, memory="1GB", time="01:00:00", gpus=2) != base


@requires_job_records
def test_a_secret_enters_the_key_only_as_a_keyed_digest():
    """The key is shown (``clustrix.jobs()``); a secret hashed into it
    plainly could be guessed from it. Keyed with this machine's records
    secret, it cannot without that file -- and the value is in no file."""
    config = ClusterConfig(**SLURM, environment_variables={"TOKEN": "s3cr3t-value"})
    key = job_records.call_key(
        _plain, (1,), {}, config=config, job_config={}, requirements={}
    )
    secret = job_records.records_dir() / ".secret"
    # Its mode: test_record_and_secret_are_0600_in_a_0700_directory.
    assert stat.S_ISREG(os.lstat(secret).st_mode)
    assert (
        job_records.call_key(
            _plain, (1,), {}, config=config, job_config={}, requirements={}
        )
        == key
    )
    job_records.JobRecord.new(key, config).save(state="submitted")
    for path in job_records.records_dir().iterdir():
        assert b"s3cr3t-value" not in path.read_bytes(), path
    # Another machine's secret: another key for the same secret value.
    secret.write_text(os.urandom(32).hex())
    assert (
        job_records.call_key(
            _plain, (1,), {}, config=config, job_config={}, requirements={}
        )
        != key
    )


PROJECT_SCRIPT = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    import mod1
    from clustrix import job_records
    from clustrix.config import ClusterConfig

    def g():
        return mod1.helper()

    def lazy():
        import mod3
        return mod3.value()

    config = ClusterConfig(cluster_type="slurm", cluster_host="h", username="u")
    def key(f):
        return job_records.call_key(f, (), {}, config=config, job_config={},
                                    requirements={})
    import importlib
    importlib.import_module("mod3")  # loaded, but no global names it
    print(key(g), key(lazy))
    mod1.STATE = 2
    print(key(g), key(lazy))
    """)


@requires_job_records
def test_project_code_a_function_reaches_through_modules_is_in_the_key(tmp_path):
    """``g`` calls ``mod1.helper()``, which calls ``mod2.f()``.

    Only ``mod1``'s file was digested, so editing ``mod2.py`` -- or
    setting ``mod1.STATE`` at run time -- left the key unchanged and an
    undelivered job of the old code was taken back. A project module is
    shipped by value, whole, so it is digested whole: its namespace as it
    is now, and the modules that reaches. ``mod3`` is imported in the
    function body and shipped as ``local_modules``.
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "mod1.py").write_text(
        "import mod2\nSTATE = 1\n\ndef helper():\n    return mod2.f() + STATE\n"
    )
    (project / "mod2.py").write_text("def f():\n    return 1\n")
    (project / "mod3.py").write_text("def value():\n    return 1\n")
    root = str(Path(__file__).resolve().parents[2])
    script = tmp_path / "keys.py"
    script.write_text(PROJECT_SCRIPT)

    def keys():
        out = subprocess.run(
            [sys.executable, str(script), str(project)],
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONPATH=root),
            timeout=120,
        )
        assert out.returncode == 0, out.stderr
        print(out.stdout)
        return [line.split() for line in out.stdout.splitlines()]

    (g1, lazy1), (g_state, lazy_state) = keys()
    assert g_state != g1, "a project module's run-time state is not in the key"
    assert keys() == [[g1, lazy1], [g_state, lazy_state]], "not stable"
    (project / "mod2.py").write_text("def f():\n    return 2\n")
    (g2, lazy2), _ = keys()
    assert g2 != g1, "an edit to a module mod1 reaches left the key unchanged"
    assert lazy2 == lazy1
    (project / "mod3.py").write_text("def value():\n    return 3\n")
    (_, lazy3), _ = keys()
    assert lazy3 != lazy1, "a module imported in the body is not in the key"


def test_input_tree_digest_walks_every_alias_and_names_where_a_cycle_leads(tmp_path):
    """Only an ancestor is a cycle; a directory reached twice side by side
    is walked twice.

    With one ``seen`` set for the whole walk, ``b`` -- a second way into a
    directory already walked -- got a bare cycle marker, so pointing it at
    ``shared`` or at ``shared/sub`` gave one digest for two different
    inputs; so did a cycle link retargeted from one ancestor to another.
    """
    shared = tmp_path / "shared"
    (shared / "sub").mkdir(parents=True)
    (shared / "top.csv").write_text("top\n")
    (shared / "sub" / "inner.csv").write_text("inner\n")
    data = tmp_path / "data"
    data.mkdir()
    (data / "a").symlink_to(shared, target_is_directory=True)
    (data / "b").symlink_to(shared, target_is_directory=True)
    whole = job_records.path_digest(data)
    (data / "b").unlink()
    (data / "b").symlink_to(shared / "sub", target_is_directory=True)
    part = job_records.path_digest(data)
    print(whole, part)
    assert whole != part, "a second alias was not walked"

    tree = tmp_path / "tree"
    (tree / "x" / "y").mkdir(parents=True)
    loop = tree / "x" / "y" / "loop"
    loop.symlink_to(tree, target_is_directory=True)
    to_root = job_records.path_digest(tree)
    loop.unlink()
    loop.symlink_to(tree / "x", target_is_directory=True)
    to_x = job_records.path_digest(tree)
    assert to_root != to_x, "a cycle retargeted between ancestors went unseen"


def _linked_levels(root, depth, back_to=None):
    """``depth`` levels, each holding two links ``a`` and ``b`` to the next:
    ``2 ** depth`` ways to the last level, whose file is ``leaf.csv``."""
    levels = [root / f"level{i}" for i in range(depth + 1)]
    for level in levels:
        level.mkdir(parents=True)
    for here, below in zip(levels, levels[1:]):
        (here / "a").symlink_to(below, target_is_directory=True)
        (here / "b").symlink_to(below, target_is_directory=True)
    (levels[-1] / "leaf.csv").write_text("1\n")
    if back_to is not None:
        (levels[-1] / "up").symlink_to(back_to, target_is_directory=True)
    return levels


@pytest.mark.timeout(60)
def test_a_tree_of_links_is_digested_once_per_directory(tmp_path):
    """2**24 ways to one file: each directory is digested once and reused.

    Walking every alias whole, as the ancestor-chain walk alone did, would
    take hours here.
    """
    levels = _linked_levels(tmp_path / "data", 24)
    started = time.monotonic()
    first = job_records.path_digest(levels[0])
    took = time.monotonic() - started
    print(f"digested in {took:.2f}s")
    assert took < 10
    assert job_records.path_digest(levels[0]) == first
    (levels[-1] / "leaf.csv").write_text("2\n")
    assert job_records.path_digest(levels[0]) != first


@pytest.mark.timeout(180)
def test_a_tree_too_linked_to_fingerprint_is_unkeyable(tmp_path):
    """With a cycle under every level nothing can be reused, and 2**24
    ways would be walked: past MAX_TREE_ENTRIES it stops and says why.

    On a machine short of memory, Linux can refuse a path (ELOOP, "Too many
    levels of symbolic links") before that, although it has fewer links than
    the limit of 40. Seen in CI, and with /proc/sys/vm/drop_caches written in a
    loop: some calls fail on paths of 24 links or more, none on 18. It is the
    other refusal this class documents, with the same outcome.
    """
    said = "too large or too linked"
    if sys.platform.startswith("linux"):
        said += f"|could not be walked.*{os.strerror(errno.ELOOP)}"
    data = tmp_path / "data"
    levels = _linked_levels(data, 24, back_to=data / "level0")
    with pytest.raises(job_records.Unkeyable, match=said) as e:
        job_records.path_digest(levels[0])
    print(e.value)


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permissions, which root ignores",
)
def test_a_tree_the_system_will_not_walk_is_unkeyable_not_an_error(tmp_path):
    """An inputs directory the operating system refuses to walk -- here an
    unreadable subdirectory; on Linux also a path through more than 40
    symlinks (ELOOP) -- used to raise OSError out of the call. It gives no
    key instead, and the call runs without a record."""
    data = tmp_path / "data"
    locked = data / "locked"
    locked.mkdir(parents=True)
    (locked / "x.csv").write_text("1\n")
    locked.chmod(0)
    try:
        with pytest.raises(job_records.Unkeyable, match="could not be walked") as e:
            job_records.path_digest(data)
        print(e.value)
    finally:
        locked.chmod(0o700)


def test_a_tree_that_takes_too_long_to_fingerprint_is_unkeyable(tmp_path, monkeypatch):
    """The entry cap is not the only bound: a slow filesystem walking a
    linked tree must not hold the call for minutes before refusing. With no
    time to spare, the first entry past the deadline refuses, and says why."""
    data = tmp_path / "data"
    _linked_levels(data, 4)
    monkeypatch.setattr(job_records, "MAX_TREE_SECONDS", 0.0)
    with pytest.raises(job_records.Unkeyable, match="took more than 0 s") as e:
        job_records.path_digest(data / "level0")
    print(e.value)
    assert "too large or too linked" in str(e.value)


@requires_job_records
def test_the_call_key_is_keyed_with_this_machine_s_secret():
    """A key is an HMAC under ``.secret``: with another secret (another
    machine) the same call has another key, so whoever reads a key cannot
    test guesses at a command line or a global that went into it -- and a
    record written under the earlier, unkeyed scheme names no call now."""
    config = ClusterConfig(**SLURM, pre_execution_commands=["export K=guess"])
    here = _key(_plain, config)
    secret = job_records.records_dir() / ".secret"
    assert len(bytes.fromhex(secret.read_text())) == 32
    assert _key(_plain, config) == here
    secret.write_text(os.urandom(32).hex())
    assert _key(_plain, config) != here
    group = job_records.group_key(config, _plain, {}, [[1]])
    secret.write_text(os.urandom(32).hex())
    assert job_records.group_key(config, _plain, {}, [[1]]) != group


@requires_job_records
def test_a_job_is_taken_over_only_from_a_client_that_is_gone():
    """Real processes: one alive, one ended, this one; and another host."""
    import socket

    key = _key(_plain)
    here = socket.gethostname()

    def state(owner):
        return job_records.owner_state({"key": key, "owner": owner})

    alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait()
    try:
        assert state({"host": here, "pid": alive.pid}) == "live"
        assert state({"host": here, "pid": ended.pid}) == "gone"
        assert state({"host": "another-machine", "pid": alive.pid}) == "elsewhere"
        assert state(None) == "gone"  # a record from before owners
        assert state({"host": here, "pid": "-1"}) == "gone"
    finally:
        alive.kill()
        alive.wait()

    config = ClusterConfig(**SLURM)
    record = job_records.JobRecord.new(key, config)
    record.staged("/w/job_1_0123abcd", "k" * 64)
    assert record.data["owner"] == job_records.current_owner()
    assert job_records.owner_state(record.data) == "this process"
    record.release()
    assert job_records.owner_state(record.data) == "gone"
    assert record.claim()
    assert job_records.owner_state(record.data) == "this process"
    record.save(state=job_records.DELIVERED)
    assert job_records.owner_state(record.data) == "gone"


def _class_whose_methods_return(value):
    class Model:
        @staticmethod
        def fixed():
            return value

        @classmethod
        def made(cls):
            return value

        @property
        def size(self):
            return value

    return Model


def test_a_class_with_a_property_or_a_static_method_can_be_described():
    """Neither can be pickled as it is, so a call given an object of such a
    class kept no record and could not be resumed."""
    canonical_digest = job_records.canonical_digest
    first = canonical_digest(_class_whose_methods_return(1))
    assert first == canonical_digest(_class_whose_methods_return(1))
    assert first != canonical_digest(_class_whose_methods_return(2))
