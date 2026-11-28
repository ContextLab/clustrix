"""Call keys and job records (#183, stage 1).

The key has to be the same for the same call in a *different process* --
that is the whole point of it: the process that submitted the job is the
one that is gone. Each stability case therefore runs a real script in fresh
interpreters with different ``PYTHONHASHSEED`` values, which is what makes
set iteration order (and cloudpickle output) differ between processes.
"""

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from clustrix import job_records
from clustrix.config import ClusterConfig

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
    env = dict(os.environ, PYTHONHASHSEED=seed)
    out = subprocess.run(
        [sys.executable, str(script), str(n), str(offset)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return out.stdout.strip().splitlines()[-1]


def test_same_call_same_key_in_different_processes(tmp_path):
    keys = {_key_in_new_process(tmp_path, seed) for seed in ("0", "1", "12345")}
    print("keys from three processes:", keys)
    assert len(keys) == 1
    (key,) = keys
    assert len(key) == 64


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


def test_record_is_0600_holds_what_resume_needs():
    # conftest points CLUSTRIX_CONFIG_DIR at $HOME/.clustrix, the default.
    config = ClusterConfig(**SLURM)
    key = _key(_plain)
    record = job_records.JobRecord.new(key, config)
    record.staged("/remote/job_1_0123abcd", "k" * 64)
    path = job_records.record_path(key)
    assert path == Path.home() / ".clustrix" / "jobs" / f"{key}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    data = json.loads(path.read_text())
    assert data["state"] == "staged" and data["job_id"] is None
    record.submitted("4242")
    data = json.loads(path.read_text())
    print(json.dumps({k: v for k, v in data.items() if k != "result_key"}))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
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


def test_a_record_others_could_have_written_is_refused(tmp_path):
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

    # A symlink in the record's place is not followed.
    target = tmp_path / "elsewhere.json"
    target.write_text(path.read_text())
    target.chmod(0o600)
    path.unlink()
    path.symlink_to(target)
    assert job_records.JobRecord.load(key, config) is None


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
