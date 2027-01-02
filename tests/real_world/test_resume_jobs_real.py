"""A finished job whose result was never delivered is taken back, not rerun (#183).

A real client process submits a real job to a real SLURM or ``sshd`` and is
killed with SIGKILL -- nothing in it runs on the way out, as when a laptop
suspends or a notebook kernel dies -- before the job finishes. A second
client then makes the identical call. Before #183 it submitted the job
again and computed everything twice; now it finds the job record written
before submission, downloads the result, verifies its HMAC with the
recorded key, and returns it.

"No second submission" is measured on the host, not taken from a log: the
function appends one line per execution to a file of this test's own, and
every submission creates its own job directory.

Run as ``tests/real_world/test_local_sshd_slurm.py`` describes.
"""

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

import pytest

from tests.real_world.test_local_sshd_slurm import (  # noqa: F401
    HOST,
    KEY,
    PORT,
    USER,
    _remote,
    host_facts,
    pytestmark,
)

PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))

DRIVER = """
import logging, sys
import clustrix
from clustrix import cluster, configure

logging.basicConfig(level=logging.INFO)  # "Resuming job ..." is INFO

kind, work, how = sys.argv[1:4]
configure(cluster_type=kind, cluster_host={host!r}, cluster_port={port!r},
          username={user!r}, key_file={key!r}, ssh_host_key_policy="auto_add",
          remote_work_dir=work, replicate_local_environment=False,
          job_poll_interval=1, cleanup_on_success=True)

@cluster(cores=1, memory="200MB", time="00:10:00", parallel=False)
def slow_square(x, runs):
    import os, time
    with open(os.path.expanduser(runs), "a") as log:
        log.write("ran\\n")
    time.sleep(15)
    return x * x

print("STARTING", flush=True)
if how == "resume":
    (listed,) = clustrix.jobs()
    assert "result_key" not in listed, "jobs() must not hand out the HMAC key"
    print("RESULT", clustrix.resume(listed["key"]), flush=True)
elif how.startswith("resume:"):
    print("RESULT", clustrix.resume(how.split(":", 1)[1]), flush=True)
else:
    print("RESULT", slow_square(7, work + "/runs.log"), flush=True)
"""


def _records(home: Path) -> list:
    folder = home / ".clustrix" / "jobs"
    if not folder.is_dir():
        return []
    return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]


def _runs(work: str) -> int:
    out = _remote(f"cat ~/{work}/runs.log 2>/dev/null; true").stdout
    return len(out.split())


def _job_dirs(work: str) -> list:
    return _remote(f"ls -d ~/{work}/job_* 2>/dev/null; true").stdout.split()


#: How the result is collected after the kill: the identical call once the
#: job has finished; ``clustrix.resume(key)`` once it has finished; or the
#: identical call while the job is still running, which reattaches to it;
#: or ``clustrix.resume(key)`` on another machine -- another home -- which
#: refuses until the record is copied there.
HOW = ["call", "resume", "running", "elsewhere"]


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("kind", ["slurm", "ssh"])
def test_killed_client_result_is_taken_back_without_resubmitting(
    kind, how, host_facts, tmp_path
):
    if kind == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-resume-{uuid.uuid4().hex[:10]}"
    script = tmp_path / "driver.py"
    script.write_text(
        textwrap.dedent(DRIVER).format(host=HOST, port=PORT, user=USER, key=KEY)
    )
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "PYTHONPATH": PACKAGE_ROOT,
        "HOME": str(home),
        "CLUSTRIX_CONFIG_DIR": str(home / ".clustrix"),
    }
    command = [sys.executable, str(script), kind, f"~/{work}"]
    call = command + ["call"]
    try:
        first = subprocess.Popen(
            call,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        # Killed once the job is submitted and running, before it ends.
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline and first.poll() is None:
            records = _records(home)
            if records and records[0]["state"] == "submitted" and _runs(work):
                break
            time.sleep(1)
        assert first.poll() is None, first.communicate()
        records = _records(home)
        assert [r["state"] for r in records] == ["submitted"], records
        submitted = records[0]
        first.send_signal(signal.SIGKILL)
        first.communicate(timeout=30)
        print("record after the kill:", {**submitted, "result_key": "<hidden>"})
        assert len(_job_dirs(work)) == 1

        result_pkl = f"{submitted['remote_dir']}/result.pkl.hmac"
        if how != "running":
            # The job finishes with nobody waiting for it.
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if _remote(f"test -s {result_pkl} && echo y; true").stdout.strip():
                    break
                time.sleep(1)
        else:
            assert not _remote(f"test -s {result_pkl} && echo y; true").stdout.strip()

        collector = home
        if how == "elsewhere":
            # Another machine: a home that never held the record. The key
            # is not on the cluster (the job deleted its copy), so nothing
            # there lets it collect -- until the record is copied over.
            collector = tmp_path / "elsewhere"
            collector.mkdir()
            elsewhere_env = {
                **env,
                "HOME": str(collector),
                "CLUSTRIX_CONFIG_DIR": str(collector / ".clustrix"),
            }
            by_key = command + [f"resume:{submitted['key']}"]
            refused = subprocess.run(
                by_key, capture_output=True, text=True, env=elsewhere_env, timeout=300
            )
            print(refused.stderr[-2000:])
            assert refused.returncode != 0
            assert "LookupError" in refused.stderr
            assert "kept in the record on the machine that submitted" in refused.stderr
            jobs_dir = collector / ".clustrix" / "jobs"
            jobs_dir.mkdir(parents=True, mode=0o700)
            copied = jobs_dir / f"{submitted['key']}.json"
            copied.write_bytes(
                (home / ".clustrix" / "jobs" / f"{submitted['key']}.json").read_bytes()
            )
            copied.chmod(0o600)
            second = subprocess.run(
                by_key, capture_output=True, text=True, env=elsewhere_env, timeout=300
            )
        else:
            second = subprocess.run(
                command + ["resume" if how == "resume" else "call"],
                capture_output=True,
                text=True,
                env=env,
                timeout=300,
            )
        print(second.stdout, second.stderr[-3000:])
        assert second.returncode == 0, second.stderr
        assert "RESULT 49" in second.stdout
        assert "Resuming job" in second.stderr
        if how == "running":
            assert "(status completed)" not in second.stderr
        assert _runs(work) == 1, "the function ran a second time"
        # Delivered, then (cleanup_on_success) removed -- in that order.
        (record,) = _records(collector)
        assert record["state"] == "delivered"
        assert record["job_id"] == submitted["job_id"]
        assert _job_dirs(work) == []

        if how != "call":
            return
        # Delivered is not reused without reuse_results=True: it runs again.
        third = subprocess.run(
            call, capture_output=True, text=True, env=env, timeout=300
        )
        assert third.returncode == 0, third.stderr
        assert "RESULT 49" in third.stdout
        assert _runs(work) == 2
    finally:
        if kind == "slurm":
            listed = _remote("squeue -h -u $(id -un) -o '%i %Z'").stdout
            mine = [
                line.split()[0]
                for line in listed.splitlines()
                if f"/{work}/" in line + "/"
            ]
            if mine:
                _remote("scancel " + " ".join(mine))
        _remote(f"rm -rf ~/{work}")


LOOP_DRIVER = """
import logging, sys
from clustrix import cluster, configure

logging.basicConfig(level=logging.INFO)

kind, work = sys.argv[1:3]
configure(cluster_type=kind, cluster_host={host!r}, cluster_port={port!r},
          username={user!r}, key_file={key!r}, ssh_host_key_policy="auto_add",
          remote_work_dir=work, replicate_local_environment=False,
          job_poll_interval=1, cleanup_on_success=True, max_parallel_jobs=4)

def step(i, work):
    # Logs each execution, then is slow while the test's flag file exists:
    # a file no argument names, so it is not part of any key.
    import os, time
    root = os.path.expanduser(work)
    with open(os.path.join(root, "runs.log"), "a") as log:
        log.write(f"{{i}}\\n")
    if i >= 2:
        while os.path.exists(os.path.join(root, "slow")):
            time.sleep(1)
    return i * i

@cluster(parallel=True, cores=1, memory="200MB", time="00:10:00")
def squares(n, work):
    out = []
    for i in range(n):
        out.append(step(i, work))
    return out

print("RESULT", squares(4, work), flush=True)
"""


def _loop_runs(work: str) -> dict:
    out = _remote(f"cat ~/{work}/runs.log 2>/dev/null; true").stdout.split()
    return {i: out.count(str(i)) for i in range(4)}


def test_interrupted_divided_loop_reruns_only_the_missing_pieces(host_facts, tmp_path):
    if not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-resume-loop-{uuid.uuid4().hex[:10]}"
    _remote(f"mkdir -p ~/{work} && touch ~/{work}/slow")
    script = tmp_path / "loop.py"
    script.write_text(
        textwrap.dedent(LOOP_DRIVER).format(host=HOST, port=PORT, user=USER, key=KEY)
    )
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "PYTHONPATH": PACKAGE_ROOT,
        "HOME": str(home),
        "CLUSTRIX_CONFIG_DIR": str(home / ".clustrix"),
    }
    command = [sys.executable, str(script), "slurm", f"~/{work}"]
    try:
        first = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
        )
        # Pieces 0 and 1 finish; pieces 2 and 3 are held by the flag.
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline and first.poll() is None:
            done = _remote(
                f"ls ~/{work}/job_*/result.pkl.hmac 2>/dev/null | wc -l"
            ).stdout.strip()
            if done == "2" and _loop_runs(work) == {0: 1, 1: 1, 2: 1, 3: 1}:
                break
            time.sleep(1)
        assert first.poll() is None, first.communicate()
        assert len(_job_dirs(work)) == 4
        records = _records(home)
        assert len(records) == 4
        assert all(r["state"] == "submitted" for r in records), records

        # Ctrl-C: the two unfinished pieces are cancelled; the two finished
        # ones were loaded by nobody who returned, and are kept.
        first.send_signal(signal.SIGINT)
        out, err = first.communicate(timeout=90)
        print(err[-2000:])
        assert first.returncode != 0
        assert len(_job_dirs(work)) == 4
        _remote(f"rm -f ~/{work}/slow")

        second = subprocess.run(
            command, capture_output=True, text=True, env=env, timeout=400
        )
        print(second.stdout, second.stderr[-3000:])
        assert second.returncode == 0, second.stderr
        assert "RESULT [0, 1, 4, 9]" in second.stdout
        # Pieces 0 and 1 were taken back; 2 and 3 ran again.
        assert second.stderr.count("Resuming job") == 2
        assert _loop_runs(work) == {0: 1, 1: 1, 2: 2, 3: 2}
        records = _records(home)
        delivered = [r for r in records if r["state"] == "delivered"]
        assert len(delivered) == 4, records
        # Every delivered piece was cleaned up (cleanup_on_success). What is
        # left is the two cancelled pieces' first directories, with no
        # result: cleanup_on_success does not touch a job that did not
        # succeed.
        left = _job_dirs(work)
        assert len(left) == 2, left
        assert {r["remote_dir"] for r in records}.isdisjoint(left)
        assert not _remote(
            "ls " + " ".join(f"{d}/result.pkl" for d in left) + " 2>/dev/null; true"
        ).stdout.strip()
    finally:
        listed = _remote("squeue -h -u $(id -un) -o '%i %Z'").stdout
        mine = [
            line.split()[0] for line in listed.splitlines() if f"/{work}/" in line + "/"
        ]
        if mine:
            _remote("scancel " + " ".join(mine))
        _remote(f"rm -rf ~/{work}")


REUSE_DRIVER = """
import logging, sys
from clustrix import cluster, configure

logging.basicConfig(level=logging.INFO)

kind, work, data = sys.argv[1:4]
configure(cluster_type=kind, cluster_host={host!r}, cluster_port={port!r},
          username={user!r}, key_file={key!r}, ssh_host_key_policy="auto_add",
          remote_work_dir=work, replicate_local_environment=False,
          job_poll_interval=1, cleanup_on_success=True, auto_stage=False)

@cluster(cores=1, memory="200MB", time="00:10:00", parallel=False,
         reuse_results=True, inputs=[data])
def count(runs):
    import os
    with open(os.path.expanduser(runs), "a") as log:
        log.write("ran\\n")
    return 42

print("RESULT", count(work + "/runs.log"), flush=True)
"""


@pytest.mark.parametrize("kind", ["slurm", "ssh"])
def test_reuse_results_reuses_until_an_input_changes(kind, host_facts, tmp_path):
    if kind == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-reuse-{uuid.uuid4().hex[:10]}"
    script = tmp_path / "reuse.py"
    script.write_text(
        textwrap.dedent(REUSE_DRIVER).format(host=HOST, port=PORT, user=USER, key=KEY)
    )
    data = tmp_path / "input.csv"
    data.write_text("a,b\n1,2\n")
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "PYTHONPATH": PACKAGE_ROOT,
        "HOME": str(home),
        "CLUSTRIX_CONFIG_DIR": str(home / ".clustrix"),
    }
    command = [sys.executable, str(script), kind, f"~/{work}", str(data)]

    def call():
        done = subprocess.run(
            command, capture_output=True, text=True, env=env, timeout=300
        )
        print(done.stdout, done.stderr[-2000:])
        assert done.returncode == 0, done.stderr
        assert "RESULT 42" in done.stdout
        return done.stderr

    try:
        assert "Reusing the delivered result" not in call()
        assert _runs(work) == 1
        assert "Reusing the delivered result" in call()
        assert _runs(work) == 1, "a delivered result was not reused"
        data.write_text("a,b\n1,3\n")  # the key covers inputs=[...] content
        assert "Reusing the delivered result" not in call()
        assert _runs(work) == 2
        states = sorted(r["state"] for r in _records(home))
        assert states == ["delivered", "delivered"]
    finally:
        _remote(f"rm -rf ~/{work}")


def big_result(n):
    return b"x" * n


@pytest.mark.parametrize("kind", ["slurm", "ssh"])
def test_a_result_too_large_is_collected_by_resume_under_a_larger_limit(
    kind, host_facts
):
    """The refusal names the kept directory and the key; resume collects it.

    And the job directory holds the result once: result_raw.pkl is moved to
    result.pkl, not copied.
    """
    import clustrix
    from clustrix import cluster, configure
    from clustrix.utils import ResultTooLargeError
    from tests.real_world.test_job_status_real import _target

    if kind == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-too-large-{uuid.uuid4().hex[:10]}"
    configure(**_target(kind, work), max_result_bytes=200_000)
    try:
        with pytest.raises(ResultTooLargeError) as raised:
            cluster(parallel=False, cores=1, memory="200MB")(big_result)(1_000_000)
        message = str(raised.value)
        print(message)
        error = raised.value
        assert error.key and error.remote_dir
        assert f"clustrix.resume({error.key!r})" in message
        assert f"kept on the cluster in {error.remote_dir}" in message
        listed = _remote(f"ls {error.remote_dir}").stdout.split()
        print("job directory:", listed)
        assert "result.pkl" in listed and "result_raw.pkl" not in listed

        configure(max_result_bytes=5_000_000)
        assert clustrix.resume(error.key) == b"x" * 1_000_000
        assert clustrix.jobs()[0]["state"] == "delivered"
    finally:
        _remote(f"rm -rf ~/{work}")


def writes_a_checkpoint(n):
    with open("checkpoint.txt", "w") as f:
        f.write(str(n))
    # A name that is not UTF-8 (Linux allows it). Listing it in the same
    # command as the removal used to be able to raise between the verified
    # result and the caller.
    open(b"bad\xffname", "w").close()
    print("saved checkpoint", n)
    return n


def prints_then_fails(n):
    print("epoch", n, "loss 0.5")
    raise ValueError("diverged")


@pytest.mark.parametrize("kind", ["slurm", "ssh"])
def test_outputs_and_printed_lines_are_not_lost_silently(kind, host_facts, caplog):
    """A file the job wrote is named before cleanup removes it; a failed
    job's exception carries what it printed and where the rest is."""
    import logging

    from clustrix import cluster, configure
    from tests.real_world.test_job_status_real import _target

    if kind == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-outputs-{uuid.uuid4().hex[:10]}"
    configure(**_target(kind, work))
    try:
        with caplog.at_level(logging.WARNING, logger="clustrix"):
            assert (
                cluster(parallel=False, cores=1, memory="200MB")(writes_a_checkpoint)(7)
                == 7
            )
        warned = [
            r.getMessage()
            for r in caplog.records
            if "cleanup_on_success" in r.getMessage()
        ]
        print(warned)
        assert len(warned) == 1
        assert "'checkpoint.txt'" in warned[0] and "in its directory" in warned[0]
        # Decoded with backslashreplace, then shown with repr().
        assert repr("bad\\xffname") in warned[0]
        # Only that file: clustrix's own files are not named.
        assert "result.pkl" not in warned[0] and "job.sh" not in warned[0]

        with pytest.raises(ValueError, match="diverged") as raised:
            cluster(parallel=False, cores=1, memory="200MB")(prints_then_fails)(3)
        notes = "\n".join(getattr(raised.value, "__notes__", []))
        print(notes)
        if sys.version_info >= (3, 11):
            assert "epoch 3 loss 0.5" in notes
            expected = "slurm-" if kind == "slurm" else "job.out"
            assert "all of it is in" in notes and expected in notes
    finally:
        _remote(f"rm -rf ~/{work}")


SETTINGS_DRIVER = """
import logging, sys
from clustrix import cluster, configure

logging.basicConfig(level=logging.INFO)

kind, work, seed, module_line = sys.argv[1:5]
configure(cluster_type=kind, cluster_host={host!r}, cluster_port={port!r},
          username={user!r}, key_file={key!r}, ssh_host_key_policy="auto_add",
          remote_work_dir=work, replicate_local_environment=False,
          job_poll_interval=1, cleanup_on_success=True, auto_stage=False,
          environment_variables={{"SEED": seed}},
          pre_execution_commands=[module_line])

@cluster(cores=1, memory="200MB", time="00:10:00", parallel=False,
         reuse_results=True)
def seeded(runs):
    import os
    with open(os.path.expanduser(runs), "a") as log:
        log.write("ran\\n")
    return os.environ["SEED"] + "/" + os.environ.get("CLX_EXTRA", "-")

print("RESULT", seeded(work + "/runs.log"), flush=True)
"""


@pytest.mark.parametrize("kind", ["slurm", "ssh"])
def test_a_changed_setting_is_a_different_call(kind, host_facts, tmp_path):
    """The settings that change what a job computes are in its key.

    Reported against the branch: with reuse_results=True, SEED=1 returned
    "1" and then SEED=2 returned "1" as well -- the delivered result of
    the other call. ``environment_variables`` (which may hold a secret)
    and ``pre_execution_commands`` are changed here in turn; each must run
    the job again, and the unchanged call must still be reused.
    """
    if kind == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-settings-{uuid.uuid4().hex[:10]}"
    script = tmp_path / "settings.py"
    script.write_text(
        textwrap.dedent(SETTINGS_DRIVER).format(
            host=HOST, port=PORT, user=USER, key=KEY
        )
    )
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "PYTHONPATH": PACKAGE_ROOT,
        "HOME": str(home),
        "CLUSTRIX_CONFIG_DIR": str(home / ".clustrix"),
    }

    def call(seed, line="true"):
        done = subprocess.run(
            [sys.executable, str(script), kind, f"~/{work}", seed, line],
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
        )
        print(done.stdout, done.stderr[-2000:])
        assert done.returncode == 0, done.stderr
        return done.stdout.split("RESULT ", 1)[1].strip(), done.stderr

    try:
        assert call("1")[0] == "1/-"
        assert call("2")[0] == "2/-", "another SEED's result was reused"
        assert _runs(work) == 2
        result, log = call("1")
        assert result == "1/-" and "Reusing the delivered result" in log
        assert _runs(work) == 2
        assert call("1", "export CLX_EXTRA=x")[0] == "1/x"
        assert _runs(work) == 3
        for record in _records(home):
            assert "SEED" not in json.dumps(record), "a secret reached the record"
    finally:
        _remote(f"rm -rf ~/{work}")


@pytest.mark.parametrize("interrupt", [False, True], ids=["waits", "ctrl-c"])
@pytest.mark.parametrize("kind", ["slurm", "ssh"])
def test_a_live_client_s_job_is_never_taken_over(kind, interrupt, host_facts, tmp_path):
    """Two live clients making one call each run their own job.

    Before, the second adopted the first's job: when the first delivered
    it and removed its directory the second failed, and Ctrl-C in the
    second cancelled the first's job. A job is adopted only from a client
    that is gone (:func:`clustrix.job_records.owner_is_gone`).
    """
    if kind == "slurm" and not host_facts["slurm"]:
        pytest.skip(f"The test host {HOST} has no sbatch, so SLURM cannot be tested.")
    work = f"clustrix-live-{uuid.uuid4().hex[:10]}"
    script = tmp_path / "driver.py"
    script.write_text(
        textwrap.dedent(DRIVER).format(host=HOST, port=PORT, user=USER, key=KEY)
    )
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "PYTHONPATH": PACKAGE_ROOT,
        "HOME": str(home),
        "CLUSTRIX_CONFIG_DIR": str(home / ".clustrix"),
    }
    call = [sys.executable, str(script), kind, f"~/{work}", "call"]

    def start():
        return subprocess.Popen(
            call,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    first = second = None
    try:
        first = start()
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline and first.poll() is None:
            records = _records(home)
            if records and records[0]["state"] == "submitted" and _runs(work):
                break
            time.sleep(1)
        assert first.poll() is None, first.communicate()
        second = start()
        if interrupt:
            # While the first's 15-second job still runs: by then the
            # second has submitted its own, or (before the fix) adopted
            # the first's and is waiting on it.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and second.poll() is None:
                if len(_job_dirs(work)) >= 2:
                    break
                time.sleep(1)
            second.send_signal(signal.SIGINT)
        out2, err2 = second.communicate(timeout=300)
        out1, err1 = first.communicate(timeout=300)
        print("FIRST", out1, err1[-2000:])
        print("SECOND", out2, err2[-2000:])
        assert first.returncode == 0, err1
        assert "RESULT 49" in out1, "the first client's job was cancelled"
        assert "Resuming job" not in err2
        if not interrupt:
            assert second.returncode == 0, err2
            assert "RESULT 49" in out2
            assert _runs(work) == 2
    finally:
        for proc in (first, second):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()
        if kind == "slurm":
            listed = _remote("squeue -h -u $(id -un) -o '%i %Z'").stdout
            mine = [
                line.split()[0]
                for line in listed.splitlines()
                if f"/{work}/" in line + "/"
            ]
            if mine:
                _remote("scancel " + " ".join(mine))
        _remote(f"rm -rf ~/{work}")
