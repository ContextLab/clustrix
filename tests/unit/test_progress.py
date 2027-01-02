"""The messages a remote ``@cluster`` call prints while it runs.

A call can take minutes before anything comes back, so it must say at once
that it was received. Jobs run here through the real in-process SSH server
(``tests/ssh_server.py``) or, for HuggingFace, the local stand-in for its API
that ``test_hf_job_delivery.py`` uses; the real one is in
``tests/real_world/test_hf_jobs_submission_real.py``.
"""

import io
import subprocess
import sys

import pytest

import clustrix
from clustrix.config import ClusterConfig
from clustrix.executor_core import ClusterExecutor
from clustrix.progress import Progress

from tests.ssh_server import LocalSSHServer
from tests.unit.test_hf_job_delivery import hub  # noqa: F401 - a fixture

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-progress-over-ssh"


def add(a, b):
    return a + b


def refuses(a):
    raise LookupError("nothing was sent")


def _lines(capsys):
    shown = capsys.readouterr()
    assert "clustrix:" not in shown.out, "outside a notebook it is stderr's"
    return [x for x in shown.err.splitlines() if x.startswith("clustrix: ")]


def test_a_call_says_what_it_is_doing(hub, capsys):  # noqa: F811
    assert clustrix.cluster(add)(2, 3) == 5
    first, submitted, finished = _lines(capsys)
    assert first == "clustrix: sending add() to HuggingFace Jobs..."
    job = f"{0:024x}"
    assert submitted.startswith(f"clustrix: add() submitted as job {job}: http")
    assert submitted.endswith(job)
    assert finished.startswith("clustrix: add() finished after ")


class SaysWhenPacked:
    """An argument that notes what had been printed when it was packed."""

    def __init__(self, capsys, seen):
        self.capsys, self.seen = capsys, seen

    def __reduce__(self):
        self.seen.append(_lines(self.capsys))
        return int, (2,)


def test_the_first_message_comes_before_anything_is_packed(hub, capsys):  # noqa: F811
    """Packing and uploading are the wait that looks like a hang."""
    seen = []
    assert clustrix.cluster(add)(SaysWhenPacked(capsys, seen), 3) == 5
    assert seen[0] == ["clustrix: sending add() to HuggingFace Jobs..."]


def test_a_background_call_says_so_before_it_returns(hub, capsys):  # noqa: F811
    handle = clustrix.cluster(async_submit=True)(add)(2, 3)
    before = _lines(capsys)
    assert before[0] == "clustrix: sending add() to HuggingFace Jobs..."
    assert handle.get_result() == 5
    lines = before + _lines(capsys)
    assert "submitted as job" in lines[1]
    assert lines[-1].startswith("clustrix: add() finished after ")


def test_show_progress_off_prints_nothing(hub, capsys):  # noqa: F811
    clustrix.configure(show_progress=False)
    assert clustrix.cluster(add)(2, 3) == 5
    assert clustrix.cluster(async_submit=True)(add)(2, 3).get_result() == 5
    assert _lines(capsys) == []


def test_a_local_call_prints_nothing(capsys):
    clustrix.configure(cluster_type="local", cluster_host=None)
    assert clustrix.cluster(add)(2, 3) == 5
    assert _lines(capsys) == []


def test_a_failed_submission_never_says_submitted(hub, capsys):  # noqa: F811
    hub.problems["run_job"] = [LookupError("refused")]
    with pytest.raises(LookupError):
        clustrix.cluster(add)(2, 3)
    assert _lines(capsys) == ["clustrix: sending add() to HuggingFace Jobs..."]


@pytest.mark.skipif(sys.platform == "win32", reason="the job script is POSIX shell")
def test_a_running_job_over_ssh_says_so_once(tmp_path, capsys):
    """Polled several times while a real process runs, it is said once."""
    root = tmp_path / "served"
    job = root / "job_1_0123abcd"
    job.mkdir(parents=True)
    process = subprocess.Popen(["sleep", "60"])
    try:
        with LocalSSHServer(root=str(root), password=PASSWORD) as server:
            config = ClusterConfig(
                cluster_type="ssh",
                cluster_host=server.host,
                cluster_port=server.port,
                username="tester",
                password=PASSWORD,
                ssh_host_key_policy="auto_add",
                remote_work_dir=server.root,
                job_wait_timeout=3,
            )
            with ClusterExecutor(config, Progress(config, "add")) as executor:
                executor.connect()
                executor.scheduler_manager.active_jobs["ssh_1"] = {
                    "remote_dir": str(job),
                    "pid": process.pid,
                }
                with pytest.raises(TimeoutError, match="'running'"):
                    executor._wait_for_scheduler_result("ssh_1")
    finally:
        process.kill()
        process.wait()
    assert _lines(capsys) == ["clustrix: running..."]


def test_a_status_is_said_once_for_each_change(capsys):
    config = ClusterConfig(cluster_type="huggingface")
    progress = Progress(config, "add")
    for status in ("queued", "queued", "unknown", "running", "running", "completed"):
        progress.status("1", status)
    assert _lines(capsys) == [
        "clustrix: waiting for a machine...",
        "clustrix: running (packages are installed first)...",
    ]


def test_a_divided_loop_is_counted_and_its_jobs_are_not_named(capsys):
    config = ClusterConfig(cluster_type="slurm", cluster_host="h")
    progress = Progress(config, "sweep")
    progress.called()
    progress.divided(40)
    for job in range(40):
        progress.submitted(str(job))
        progress.status(str(job), "queued")
    progress.finished()
    lines = _lines(capsys)
    assert lines[:2] == [
        "clustrix: sending sweep() to the SLURM cluster...",
        "clustrix: the loop in sweep() runs as 40 jobs.",
    ]
    assert len(lines) == 3


@pytest.mark.parametrize("closed", [True, False])
def test_a_stream_that_cannot_be_written_never_stops_a_call(
    hub, monkeypatch, closed  # noqa: F811
):
    stream = None
    if closed:
        stream = io.StringIO()
        stream.close()
    monkeypatch.setattr(sys, "stderr", stream)
    assert clustrix.cluster(add)(2, 3) == 5


def test_a_notebook_shows_them_as_ordinary_output():
    """In a real kernel: standard error would look like a failure there."""
    pytest.importorskip("ipykernel")
    client = pytest.importorskip("jupyter_client")
    manager, kernel = client.manager.start_new_kernel(kernel_name="python3")
    try:
        streams = []
        kernel.execute_interactive(
            "from clustrix.config import ClusterConfig\n"
            "from clustrix.progress import Progress\n"
            "Progress(ClusterConfig(cluster_type='huggingface'), 'add').called()",
            timeout=120,
            output_hook=lambda m: streams.append(
                (m["content"].get("name"), m["content"].get("text"))
            ),
        )
    finally:
        kernel.stop_channels()
        manager.shutdown_kernel(now=True)
    print(streams)
    assert ("stdout", "clustrix: sending add() to HuggingFace Jobs...\n") in streams
    assert not [name for name, _ in streams if name == "stderr"]


def test_a_script_keeps_its_standard_output_to_itself():
    """``python job.py > results.csv`` must hold the results only."""
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "from clustrix.config import ClusterConfig\n"
            "from clustrix.progress import Progress\n"
            "Progress(ClusterConfig(cluster_type='huggingface'), 'add').called()",
        ],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == ""
    assert "clustrix: sending add()" in done.stderr
