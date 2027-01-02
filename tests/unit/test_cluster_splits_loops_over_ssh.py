"""``@cluster`` dividing a loop into jobs on an SSH host.

The host is the real in-process SSH server of ``tests/ssh_server.py``: a
real handshake, real SFTP uploads, a real shell running real job scripts in
fresh interpreters. What ran where is read from what the jobs themselves
report (their pid and working directory) and from the server's log of the
commands it was asked to run -- one ``mkdir -m 700 .../job_*`` per job
submitted.

Functions are defined inside the tests so that they travel by value: the
"remote" interpreter cannot import this module.
"""

import functools
import glob
import logging
import os
import sys
import threading

import pytest

from clustrix import LoopError, cluster, configure
from tests.ssh_server import LocalSSHServer

pytestmark = pytest.mark.timeout(300)


PASSWORD = "s3cret"


@pytest.fixture(scope="module")
def server(tmp_path_factory, cluster_tools):
    """One server for the module, so the remote environment is built once."""
    root = tmp_path_factory.mktemp("remote")
    with LocalSSHServer(root=str(root), password=PASSWORD) as running:
        running.jobs_dir = cluster_tools(root / "jobs")
        yield running


@pytest.fixture
def ssh(server):
    """Point clustrix at the server. ``reset_config`` undoes it afterwards."""
    configure(
        cluster_type="ssh",
        cluster_host=server.host,
        cluster_port=server.port,
        username="tester",
        password=PASSWORD,
        # The server's key is generated per run; verifying host keys is
        # tests/unit/test_host_key_policy.py's subject, not this module's.
        ssh_host_key_policy="auto_add",
        remote_work_dir=server.jobs_dir,
        replicate_local_environment=False,
        job_poll_interval=1,
    )
    return server


def jobs_submitted(server, since):
    """How many job directories the server was asked to create after ``since``."""
    return sum(
        1 for command in server.commands[since:] if command.startswith("mkdir -m 700 ")
    )


def squares_where(values):
    out = []
    for value in values:
        import os

        out.append((value * value, os.getpid(), os.getcwd()))
    return out


@pytest.mark.parametrize(
    "count, max_jobs, expected_jobs",
    [(7, 3, 3), (2, 5, 2)],
    ids=["more-items-than-jobs", "fewer-items-than-jobs"],
)
def test_a_loop_becomes_one_job_per_chunk_and_returns_the_direct_answer(
    ssh, count, max_jobs, expected_jobs
):
    configure(max_parallel_jobs=max_jobs)
    values = list(range(count))
    before = len(ssh.commands)

    result = cluster(parallel=True, cores=1)(squares_where)(values)

    assert [v for v, _, _ in result] == [v for v, _, _ in squares_where(values)]
    assert jobs_submitted(ssh, before) == expected_jobs == min(count, max_jobs)
    # Each chunk ran in its own process, in its own job directory, on the host.
    assert len({pid for _, pid, _ in result}) == expected_jobs
    directories = {cwd for _, _, cwd in result}
    assert len(directories) == expected_jobs
    assert all(d.startswith(ssh.jobs_dir + "/job_") for d in directories), directories
    assert os.getpid() not in {pid for _, pid, _ in result}
    # Contiguous chunks, in order: the job changes exactly jobs - 1 times.
    in_order = [cwd for _, _, cwd in result]
    changes = sum(1 for a, b in zip(in_order, in_order[1:]) if a != b)
    assert changes == expected_jobs - 1, in_order


def test_a_later_piece_whose_result_fails_verification_raises_and_submits_nothing_more(
    ssh,
):
    """A later piece's job replaces its own result tag with a link to
    /dev/null before stage 3 writes it, as anyone who can write the job
    directory could: its result arrives with an empty tag. That is no error
    of an iteration's, so it is raised as it is, once -- not answered by
    running the loop again in another job, on the same host."""
    from clustrix.utils import PayloadAuthenticationError

    configure(max_parallel_jobs=3)

    @cluster(parallel=True, cores=1)
    def tampers_in_the_last_piece(values):
        out = []
        for value in values:
            if value >= 4:
                import os

                if not os.path.islink("result.pkl.hmac"):
                    os.symlink("/dev/null", "result.pkl.hmac")
            out.append(value)
        return out

    before = len(ssh.commands)
    with pytest.raises(PayloadAuthenticationError):
        tampers_in_the_last_piece(list(range(6)))

    # Three pieces of two items: one job each, and no fourth.
    assert jobs_submitted(ssh, before) == 3


def test_a_later_piece_whose_job_dies_raises_and_submits_nothing_more(ssh):
    """The last piece's process exits mid-loop, leaving no result: the job
    failed, which no iteration raised. That failure is raised as it is, and
    the loop is not run again in another job."""
    configure(max_parallel_jobs=3)

    @cluster(parallel=True, cores=1)
    def dies_in_the_last_piece(values):
        out = []
        for value in values:
            if value == 4:
                import os

                os._exit(3)
            out.append(value)
        return out

    before = len(ssh.commands)
    with pytest.raises(Exception) as raised:
        dies_in_the_last_piece(list(range(6)))

    assert not isinstance(raised.value, LoopError), raised.value
    assert jobs_submitted(ssh, before) == 3


def test_a_base_exception_a_pass_raises_arrives_as_itself(ssh):
    """A ``BaseException`` that is not an Exception, raised by the user's own
    code, is reported by the job like any other error and raised here as
    itself. Before, the job's execution stage caught only Exception: it left
    no error report, and the caller got a generic job failure. In the last
    piece it is run again in order, as a job, which raises it too."""
    configure(max_parallel_jobs=3)

    class Stop(BaseException):
        pass

    @cluster(parallel=True, cores=1)
    def stops_in_the_last_piece(values):
        out = []
        for value in values:
            if value == 4:
                raise Stop(f"stopped at {value}")
            out.append(value)
        return out

    @cluster(cores=1)
    def stops_with_no_loop(value):
        raise Stop(f"stopped with {value}")

    # A class local to a function travels by value, so what arrives is a
    # rebuilt ``Stop``, not this one: told by its name and its kind.
    for call, message in (
        (lambda: stops_in_the_last_piece(list(range(6))), "stopped at 4"),
        (lambda: stops_with_no_loop(7), "stopped with 7"),
    ):
        with pytest.raises(BaseException) as raised:
            call()
        assert type(raised.value).__qualname__.endswith("Stop"), raised.value
        assert not isinstance(raised.value, Exception)
        assert str(raised.value) == message


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_a_piece_that_outlasts_its_wait_is_not_described_as_an_iteration(ssh):
    """The note naming an iteration is for an error an iteration raised. A
    simulated user saw it attached to a job that never ran the loop."""
    configure(max_parallel_jobs=2, job_wait_timeout=2)

    @cluster(parallel=True, cores=1)
    def slow(values):
        out = []
        for value in values:
            import time

            time.sleep(8)
            out.append(value)
        return out

    with pytest.raises(TimeoutError) as raised:
        slow([1, 2])

    assert not any(
        "Raised in" in note for note in getattr(raised.value, "__notes__", [])
    )


def test_a_returned_path_inside_a_deleted_job_directory_is_warned_of(ssh, caplog):
    configure(max_parallel_jobs=2, cleanup_on_success=True)

    @cluster(parallel=True, cores=1)
    def writes_and_returns_paths(n):
        out = []
        for i in range(n):
            import os

            path = os.path.abspath(f"out_{i}.txt")
            with open(path, "w") as fh:
                fh.write("x")
            out.append(path)
        return out

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        paths = writes_and_returns_paths(4)

    assert all(p.startswith(ssh.jobs_dir + "/job_") for p in paths), paths
    assert not any(os.path.exists(p) for p in paths), "the directories are gone"
    assert "returned 4 path(s) inside job directories" in caplog.text


def test_only_a_whole_one_line_path_counts_and_the_example_is_cut(caplog):
    """The warning logs what a job returned. A string that merely mentions a
    job directory -- a log, a report, a token next to it -- is not a path
    and is not logged; the example that is logged is repr'd and cut."""
    from clustrix.config import ClusterConfig
    from clustrix.decorator import _warn_of_deleted_paths

    job = "/home/u/.clustrix/jobs/job_1795925420_b480d45e"
    long_path = job + "/" + "d" * 400 + "/out.txt"
    result = {
        "path": job + "/out.txt",
        "long": long_path,
        "log": f"wrote {job}/out.txt\nTOKEN=sk-live-secret",
        "huge": job + "/" + "x" * 5000,
        "mention": f"see {job}/a.txt\tand more",
    }

    def returns_paths():
        return result

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        _warn_of_deleted_paths(
            returns_paths, result, ClusterConfig(cleanup_on_success=True)
        )

    print(caplog.text)
    assert "returned 2 path(s) inside job directories" in caplog.text
    assert "sk-live-secret" not in caplog.text
    assert "x" * 300 not in caplog.text
    assert "d" * 250 not in caplog.text
    example = caplog.text.split("e.g. ", 1)[1].split(". Files a job writes", 1)[0]
    assert len(example) <= 200, example
    assert (
        example.startswith("'") and example.endswith("...") or example.endswith("'")
    ), example


#: What ``nvidia-smi`` reported on the eight-GPU ``ssh`` host where both
#: tests below were first run for real (docs/evidence/usecase-matrix.txt).
#: The server here has no GPU, so the host's answer is put where clustrix
#: keeps it, per account, after asking once.
EIGHT_DEVICES = ["0", "1", "2", "3", "4", "5", "6", "7"]


def test_a_job_that_asks_for_two_gpus_sees_two_not_every_device(ssh, monkeypatch):
    """On that host a gpus=2 function with no loop saw all eight devices:
    nothing told the job which were its own."""
    from clustrix import decorator

    account = (ssh.host, ssh.port, "tester")
    monkeypatch.setitem(decorator._REMOTE_GPU_DEVICES, account, EIGHT_DEVICES)

    @cluster(cores=1, gpus=2)
    def devices_seen(_):
        import os

        return os.environ.get("CUDA_VISIBLE_DEVICES")

    assert devices_seen(0) == "0,1"


def test_pieces_of_a_loop_that_ask_for_two_gpus_each_get_two_of_their_own(
    ssh, monkeypatch
):
    from clustrix import decorator

    account = (ssh.host, ssh.port, "tester")
    monkeypatch.setitem(decorator._REMOTE_GPU_DEVICES, account, EIGHT_DEVICES)

    @cluster(cores=1, gpus=2, parallel=True)
    def devices_for_each(labels):
        import os

        seen = []
        for label in labels:
            seen.append((label, os.getpid(), os.environ.get("CUDA_VISIBLE_DEVICES")))
        return seen

    labels = [f"i{n}" for n in range(8)]
    seen = devices_for_each(labels)
    pieces = {(pid, devices) for _, pid, devices in seen}
    print(sorted(pieces))

    assert [label for label, _, _ in seen] == labels
    assert {devices for _, devices in pieces} == {"0,1", "2,3", "4,5", "6,7"}
    assert len(pieces) == 4


def test_a_module_global_the_loop_never_reads_is_not_sent_to_the_host(
    ssh, tmp_path, monkeypatch
):
    """A piece is sent what the loop reads, never another global of a module
    it reaches: a token a module read from the environment as it was imported
    stays here."""
    secret = "hunter" + "2"
    monkeypatch.setenv("CLUSTRIX_TEST_MODULE_SECRET", secret)
    (tmp_path / "holds_a_secret.py").write_text(
        "import os\n"
        "SECRET = os.environ.get('CLUSTRIX_TEST_MODULE_SECRET', '')\n"
        "SCALE = 3\n"
        "def scale(value):\n"
        "    return value * SCALE\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    from holds_a_secret import scale

    configure(max_parallel_jobs=2, cleanup_on_success=False)
    existing = set(glob.glob(f"{ssh.jobs_dir}/job_*"))

    @cluster(parallel=True, cores=1)
    def scaled(values):
        out = []
        for value in values:
            out.append(scale(value))
        return out

    assert scaled([1, 2, 3]) == [3, 6, 9]
    new = set(glob.glob(f"{ssh.jobs_dir}/job_*")) - existing
    assert len(new) == 2
    files = [f for d in new for f in glob.glob(f"{d}/**", recursive=True)]
    held = [f for f in files if os.path.isfile(f) and secret in _text(f)]
    assert len(files) > 4 and held == []


def _text(path):
    with open(path, "rb") as handle:
        return handle.read().decode("latin-1")


def test_a_failing_pass_is_raised_after_the_passes_before_it(ssh, capsys):
    """The writes and the output of the passes before it, and no others."""
    configure(max_parallel_jobs=3)

    @cluster(parallel=True, cores=1)
    def checked(values, into):
        for value in values:
            print("checking", value)
            if value == 3:
                raise LookupError(f"nothing is filed under {value}")
            into.append(value)

    into = []
    with pytest.raises(LookupError, match="nothing is filed under 3") as raised:
        checked(list(range(6)), into)
    assert into == [0, 1, 2]
    assert capsys.readouterr().out == "".join(f"checking {i}\n" for i in range(4))
    if sys.version_info >= (3, 11):
        assert "In pass 4 of 6" in "\n".join(raised.value.__notes__)


def test_a_divided_call_says_how_many_jobs_it_runs_as(ssh, capsys):
    configure(max_parallel_jobs=2, show_progress=True)

    @cluster(parallel=True, cores=1)
    def doubled(values):
        out = []
        for value in values:
            out.append(value * 2)
        return out

    assert doubled([1, 2, 3]) == [2, 4, 6]
    told = capsys.readouterr().err
    assert "clustrix: sending doubled() to the SSH host..." in told
    assert "clustrix: the loop in doubled() runs as 2 jobs." in told
    assert "clustrix: doubled() finished after" in told


def test_functions_with_a_cache_or_attributes_reach_a_job(ssh):
    """A job has only the functions of loop_piece that its code names."""
    configure(max_parallel_jobs=2)

    @functools.lru_cache(maxsize=8)
    def cube(value):
        return value**3

    def scaled(value):
        return value * scaled.factor

    scaled.factor = 10

    @cluster(parallel=True, cores=1)
    def both(values):
        out = []
        for value in values:
            out.append(cube(value) + scaled(value))
        return out

    assert both([1, 2, 3, 4]) == [11, 28, 57, 104]


def test_the_code_around_the_loop_runs_here_and_each_piece_on_the_host(ssh):
    configure(max_parallel_jobs=2)

    @cluster(parallel=True, cores=1)
    def around(values):
        import os

        places = [os.getpid()]
        pids = set()
        for value in values:
            pids.add(os.getpid())
        places.append(os.getpid())
        return places, pids

    places, pids = around([1, 2, 3])
    assert places == [os.getpid()] * 2
    assert len(pids) == 2 and os.getpid() not in pids


def test_a_loop_that_cannot_be_divided_submits_nothing(ssh):
    before = len(ssh.commands)
    with pytest.raises(LoopError, match="`best` is read before"):

        @cluster(parallel=True, cores=1)
        def running_best(values):
            best, out = 0, []
            for value in values:
                best = max(best, value)
                out.append(best)
            return out

    def uses_a_lock(values, lock):
        return [value for value in values if lock]

    with pytest.raises(LoopError, match=r"`lock` \(a lock\), which cannot be sent"):
        cluster(parallel=True, cores=1)(uses_a_lock)([1, 2], threading.Lock())
    assert jobs_submitted(ssh, before) == 0


def test_a_mistake_seen_on_the_host_is_the_same_error_as_here(ssh):
    configure(max_parallel_jobs=2)

    def draws(values):
        import random

        return [random.random() * value for value in values]

    with pytest.raises(LoopError, match="global generator of `random`"):
        cluster(parallel=True, cores=1)(draws)([1, 2, 3])


def test_a_divided_loop_cannot_be_submitted_asynchronously(ssh):
    before = len(ssh.commands)
    with pytest.raises(ValueError, match="parallel=True and async_submit=True"):
        cluster(parallel=True, async_submit=True)(squares_where)([1, 2])
    assert jobs_submitted(ssh, before) == 0


def test_an_identical_call_takes_back_the_pieces_that_finished(ssh, tmp_path):
    """The last piece fails once. The call after it runs only that piece."""
    configure(max_parallel_jobs=3)
    switch = tmp_path / "failing"
    switch.write_text("")
    # Backwards: a string that names a file is an input, and part of the key.
    where = str(switch)[::-1]

    @cluster(parallel=True, cores=1)
    def fails_while_the_file_is_there(values):
        import os

        out = []
        for value in values:
            if value == 5 and os.path.exists(where[::-1]):
                raise RuntimeError("not yet")
            out.append((value, os.getpid()))
        return out

    before = len(ssh.commands)
    with pytest.raises(RuntimeError, match="not yet"):
        fails_while_the_file_is_there(list(range(6)))
    assert jobs_submitted(ssh, before) == 3
    switch.unlink()
    before = len(ssh.commands)
    rows = fails_while_the_file_is_there(list(range(6)))
    assert [value for value, _ in rows] == list(range(6))
    assert jobs_submitted(ssh, before) == 1


class Study:
    def __init__(self):
        self.results = []
        self.scale = 3

    def run(self, values, look):
        results = self.results
        for value in values:
            if look:
                try:
                    len(self.results)
                except Exception:
                    pass
            results.append(value * self.scale)
        return self.results


def test_a_list_of_the_object_the_loop_uses(ssh):
    """``self`` is sent with a stand-in for the list, which says if a job
    uses it. The job has unpickled the function and its arguments apart."""
    configure(max_parallel_jobs=2)
    run = cluster(parallel=True, cores=1)(Study.run)
    assert run(Study(), [1, 2, 3], False) == [3, 6, 9]
    with pytest.raises(LoopError, match="reaches it through `self`"):
        run(Study(), [1, 2, 3], True)


def test_a_helper_that_imports_a_project_module_in_its_body_runs_divided(
    ssh, tmp_path, monkeypatch
):
    """A helper the loop calls imports a project module inside its body.
    The undivided job is sent that module (``serialize_function``'s
    ``local_modules``); aa03f64's pieces were not, because the loop's
    names travel inside a packed env the payload's import walk did not
    enter, and each raised ``ModuleNotFoundError`` where the undivided job
    returns."""
    (tmp_path / "lazy_target.py").write_text(
        "SCALE = 3\n" "def scale(value):\n" "    return value * SCALE\n"
    )
    (tmp_path / "imports_lazily.py").write_text(
        "def by(value):\n"
        "    from lazy_target import scale\n"
        "    return scale(value)\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import imports_lazily
    import lazy_target

    monkeypatch.setitem(sys.modules, "imports_lazily", imports_lazily)
    monkeypatch.setitem(sys.modules, "lazy_target", lazy_target)
    lazy_target.SCALE = 7

    def scaled(values, by):
        out = []
        for value in values:
            out.append(by(value))
        return out

    configure(max_parallel_jobs=3)
    before = len(ssh.commands)

    result = cluster(parallel=True, cores=1)(scaled)(list(range(9)), imports_lazily.by)

    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"
    undivided = cluster(cores=1, parallel=False)(scaled)(
        list(range(9)), imports_lazily.by
    )
    assert result == undivided == [v * 7 for v in range(9)]


def test_a_loop_calling_a_function_imported_from_a_project_module_runs_divided(
    ssh, tmp_path, monkeypatch
):
    """The loop's own module does ``from imported_helper import scale, Box``
    and calls ``scale`` and ``Box``: globals the loop reads, sent to each
    job by value.
    fac6b45 pickled it before the backend embeds project modules, so by
    reference, and every piece raised ``ModuleNotFoundError: No module
    named 'imported_helper'`` on the host, where the undivided job (whose
    payload embeds the module) returns (review of fac6b45, F1)."""
    (tmp_path / "imported_helper.py").write_text(
        "def scale(value, by=3):\n"
        "    return value * by\n"
        "class Box:\n"
        "    def __init__(self, value):\n"
        "        self.value = value + 1\n"
    )
    (tmp_path / "calls_imported_helper.py").write_text(
        "from imported_helper import scale, Box\n"
        "def scaled(values):\n"
        "    out = []\n"
        "    for value in values:\n"
        "        out.append(scale(value) + Box(value).value)\n"
        "    return out\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import calls_imported_helper
    import imported_helper

    monkeypatch.setitem(sys.modules, "imported_helper", imported_helper)
    monkeypatch.setitem(sys.modules, "calls_imported_helper", calls_imported_helper)

    configure(max_parallel_jobs=3)
    before = len(ssh.commands)

    result = cluster(parallel=True, cores=1)(calls_imported_helper.scaled)(
        list(range(9))
    )

    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"
    undivided = cluster(cores=1, parallel=False)(calls_imported_helper.scaled)(
        list(range(9))
    )
    assert result == undivided == [v * 4 + 1 for v in range(9)]
