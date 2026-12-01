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

import ast
import glob
import hashlib
import hmac
import logging
import os
import sys

import pytest

from clustrix import cluster, configure, explain
from clustrix import decorator as decorator_module
from clustrix import parallelize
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


@pytest.fixture(autouse=True)
def nothing_measured_yet():
    """Every test starts as a fresh process would: no divided run's cost
    recorded. That record is per function and process-wide, and several
    tests call the same module-level function; without this, a run that an
    earlier test measured as costly would make a later one a single job."""
    decorator_module._REMOTE_COST.clear()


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

    result = cluster(cores=1)(squares_where)(values)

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


def test_a_failing_iteration_raises_its_own_exception_here(ssh):
    configure(max_parallel_jobs=3)

    @cluster(cores=1)
    def checked(values):
        out = []
        for value in values:
            if value == 4:
                raise LookupError(f"nothing is filed under {value}")
            out.append(value)
        return out

    with pytest.raises(LookupError, match="nothing is filed under 4") as raised:
        checked(list(range(6)))

    # Item 4 is in the third of three pieces. A piece after the first starts
    # without what the iterations before it changed, so its error need not be
    # one a direct call meets: the loop is run again in order, and raises as
    # a direct call does, with no note naming a piece's iteration (the job
    # that ran it in order adds its own, as for any job). This asserted that
    # note, which a later piece's error can no longer carry.
    assert not any(
        "Raised in iteration" in note for note in getattr(raised.value, "__notes__", [])
    )


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_the_first_pieces_error_carries_the_note_naming_its_iteration(ssh):
    configure(max_parallel_jobs=3)

    @cluster(cores=1)
    def checked(values):
        out = []
        for value in values:
            if value == 1:
                raise LookupError(f"nothing is filed under {value}")
            out.append(value)
        return out

    with pytest.raises(LookupError, match="nothing is filed under 1") as raised:
        checked(list(range(6)))

    notes = "\n".join(raised.value.__notes__)
    assert "Raised in iteration 2 of 6 (item 1)" in notes, notes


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

    @cluster(cores=1)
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

    @cluster(cores=1)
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

    from clustrix import parallelize

    assert not parallelize._raised_by_an_iteration(raised.value), raised.value
    assert jobs_submitted(ssh, before) == 3


def test_a_base_exception_an_iteration_raises_arrives_as_itself(ssh):
    """A ``BaseException`` that is not an Exception, raised by the user's own
    code, is reported by the job like any other error and raised here as
    itself. Before, the job's execution stage caught only Exception: it left
    no error report, and the caller got a generic job failure. In the last
    piece it is run again in order, as a job, which raises it too."""
    configure(max_parallel_jobs=3)

    class Stop(BaseException):
        pass

    @cluster(cores=1)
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


def test_a_later_piece_raising_where_a_direct_call_does_not_returns_the_direct_answer(
    ssh,
):
    """``bump_all`` has no source, so nothing sees that it moves ``holder``
    on every iteration; a piece that did not run the earlier iterations
    finds it still 0 and raises. A direct call never does."""
    np = pytest.importorskip("numpy")
    configure(max_parallel_jobs=3)
    namespace: dict = {}
    exec("def bump_all(a):\n    a += 1\n", namespace)
    bump_all = namespace["bump_all"]

    def raises_on_a_holder_still_zero(xs, holder):
        out = []
        for i, v in enumerate(xs):
            if i > 0 and holder[0] == 0:
                raise ValueError(f"holder still 0 at {i}")
            out.append(v)
            bump_all(holder)
        return out

    direct = raises_on_a_holder_still_zero(list(range(6)), np.zeros(1))
    holder = np.zeros(1)
    result = cluster(cores=1)(raises_on_a_holder_still_zero)(list(range(6)), holder)

    assert result == direct == list(range(6))


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes are 3.11+")
def test_a_piece_that_outlasts_its_wait_is_not_described_as_an_iteration(ssh):
    """The note naming an iteration is for an error an iteration raised. A
    simulated user saw it attached to a job that never ran the loop."""
    configure(max_parallel_jobs=2, job_wait_timeout=2)

    @cluster(cores=1)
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


def test_work_before_and_after_the_loop_runs_on_the_host_not_here(ssh):
    """Code around the loop that does real work is a job of its own.

    ``squares_where`` above has nothing around its loop but a list and a
    return, and costs exactly one job per chunk. This function calls into
    ``os`` before and after, so both ends must have run remotely too.
    """
    configure(max_parallel_jobs=2)

    @cluster(cores=1)
    def surveyed(values):
        import os

        started_in = (os.getpid(), os.getcwd())
        out = []
        for value in values:
            out.append((value + 1, os.getpid()))
        finished_in = (os.getpid(), os.getcwd())
        return started_in, out, finished_in

    account = explain(surveyed)
    assert "code before the loop runs as its own job" in account
    assert "code after the loop runs as its own job" in account

    before = len(ssh.commands)
    started_in, out, finished_in = surveyed([1, 2, 3, 4])

    assert [value for value, _ in out] == [2, 3, 4, 5]
    assert jobs_submitted(ssh, before) == 1 + 2 + 1, "before, two chunks, after"
    pids = [started_in[0], *sorted({pid for _, pid in out}), finished_in[0]]
    assert len(set(pids)) == 4 and os.getpid() not in pids, pids
    for _, cwd in (started_in, finished_in):
        assert cwd.startswith(ssh.jobs_dir + "/job_"), cwd
    assert started_in[1] != finished_in[1]


def test_a_loop_that_cannot_be_divided_is_one_job(ssh, caplog):
    @cluster(cores=1)
    def running_total(values):
        import os

        total = 0
        seen = []
        for value in values:
            total = total + value
            seen.append(total)
        return seen, os.getpid()

    before = len(ssh.commands)
    with caplog.at_level(logging.INFO, logger="clustrix.decorator"):
        seen, pid = running_total([1, 2, 3, 4])

    assert seen == [1, 3, 6, 10] and pid != os.getpid()
    assert jobs_submitted(ssh, before) == 1
    assert "running_total runs as one job" in caplog.text
    assert "carries a value from the previous iteration" in caplog.text


def test_a_split_found_unsafe_on_the_host_is_rerun_whole_and_says_so(ssh, caplog):
    """The chunks report that they changed something they share; the loop
    then runs once more, in order, as a single job."""
    configure(max_parallel_jobs=2)

    @cluster(cores=1)
    def tallied(values, counter):
        def bump(amount):
            counter["total"] += amount
            return counter["total"]

        out = []
        for value in values:
            out.append(bump(value))
        return out

    before = len(ssh.commands)
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = tallied([1, 2, 3, 4], {"total": 0})

    assert result == [1, 3, 6, 10]
    assert "tallied: not split -- the loop changed" in caplog.text
    # pre (it defines bump), two chunks, then the whole loop again.
    assert jobs_submitted(ssh, before) == 4


def token_class():
    """A class whose objects pickle where they were made and on the host,
    and not once they are back where they were made (as a simulated ML
    researcher's optimizer did)."""
    import pickle

    def rebuilt(origin):
        token = Token(origin)
        token.rebuilt = True
        return token

    class Token:
        def __init__(self, origin):
            self.origin = origin
            self.rebuilt = False

        def __reduce__(self):
            import os

            if self.rebuilt and os.getpid() == self.origin:
                raise pickle.PicklingError(
                    "Can't pickle Token: it's not the same object as sentinels.Token"
                )
            return (rebuilt, (self.origin,))

    return Token


def test_a_piece_that_cannot_be_sent_starts_no_job_for_the_others(
    ssh, caplog, tmp_path
):
    """An adversarial review: the first piece was submitted, the second
    could not be pickled, and the whole function then ran again -- the
    first piece's iterations ran twice (10 lines written, not 6)."""
    configure(max_parallel_jobs=2)
    Token = token_class()
    log = str(tmp_path / "lines.txt")

    def writes_a_line_each(values, log):
        import math

        base = math.sqrt(4)
        out = []
        for value in values:
            with open(log, "a") as fh:
                fh.write(f"{value}\n")
            out.append(type(value).__name__ if base else None)
        return out

    values = [1, 2, 3, Token(os.getpid())]
    expected = writes_a_line_each(values, log)
    with open(log) as fh:
        assert len(fh.readlines()) == 4
    os.remove(log)

    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=1)(writes_a_line_each)(values, log)

    print(caplog.text)
    assert result == expected
    with open(log) as fh:
        assert len(fh.readlines()) == 4, "each iteration ran once"


def test_what_the_loop_reads_is_not_pickled_for_every_piece_before_the_first_is_sent(
    ssh, tmp_path
):
    """A second review: every piece's payload, each holding a pickle of
    what the loop reads, was built before the first job was submitted -- a
    1 GB array was in memory once per piece. Each is now built as it is
    sent. Recorded here: how many jobs had been submitted each time the
    value was pickled in this process."""
    configure(max_parallel_jobs=4)
    origin = os.getpid()
    # Recorded in a file, counted from the job directories on disk: what
    # the class's methods close over is copied when it is sent by value.
    record = str(tmp_path / "pickled.txt")
    jobs_dir = ssh.jobs_dir

    def rebuilt(data):
        return Weighed(data)

    class Weighed:
        def __init__(self, data):
            self.data = data

        def __reduce__(self):
            import glob

            if os.getpid() == origin:
                with open(record, "a") as fh:
                    fh.write(f"{len(glob.glob(os.path.join(jobs_dir, 'job_*')))}\n")
            return (rebuilt, (self.data,))

    def scales(values, weights):
        out = []
        for value in values:
            out.append(value * len(weights.data))
        return out

    weights = Weighed(list(range(1000)))
    already = len(glob.glob(os.path.join(jobs_dir, "job_*")))
    before = len(ssh.commands)
    result = cluster(cores=1)(scales)(list(range(8)), weights)

    with open(record) as fh:
        seen = [int(line) for line in fh]
    pieces = jobs_submitted(ssh, before)
    print(seen, already, pieces)
    assert result == [value * 1000 for value in range(8)]
    assert pieces >= 2, "it was divided"
    # Pickled for the payload of piece k once k - 1 jobs were submitted.
    for k in range(1, pieces):
        assert already + k in seen, seen


def test_a_loop_too_short_to_divide_that_cannot_be_sent_runs_whole(ssh, caplog):
    """When the loop was judged not worth dividing, the remainder was sent
    as one job with no fallback: a value that could not be sent raised."""
    configure(max_parallel_jobs=2)
    Token = token_class()

    def weighted(values, token):
        import math

        base = math.sqrt(4)
        out = []
        for value in values:
            out.append((value * base, type(token).__name__))
        return out

    decorator_module._REMOTE_COST[weighted.__code__] = (1e-6, 100.0)
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = cluster(cores=1)(weighted)([1, 2, 3], Token(os.getpid()))

    assert result == [(2.0, "Token"), (4.0, "Token"), (6.0, "Token")]
    assert "too short to be worth dividing into jobs" in caplog.text
    assert "the whole function runs as one job instead" in caplog.text
    # The reason logged is fixed text and the error's type: what pickling
    # said can name the value it failed on.
    assert "what the loop needs cannot be sent to a job (RuntimeError)" in (caplog.text)
    assert "Can't pickle Token" not in caplog.text
    assert "Cannot serialize" not in caplog.text


def test_a_value_that_cannot_be_sent_again_runs_the_function_whole(ssh, caplog):
    """A simulated ML researcher's loop failed on an ssh host with
    ``PicklingError: Can't pickle sentinel: it's not the same object as
    typing_extensions.sentinel``: the optimizer came back from the job that
    ran the code before the loop, and the copy could not be pickled again
    for the pieces. ``Token`` does what that object did -- it pickles where
    it was made and on the host, and not once it is back where it was made
    -- so the whole function, given the caller's own arguments, is the one
    route left, and the call must take it instead of raising."""
    configure(max_parallel_jobs=2)
    Token = token_class()

    @cluster(cores=1)
    def weighted(values, token):
        import math

        base = math.sqrt(4)
        out = []
        for value in values:
            out.append((value * base, type(token).__name__))
        return out

    before = len(ssh.commands)
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = weighted([1, 2, 3], Token(os.getpid()))

    assert result == [(2.0, "Token"), (4.0, "Token"), (6.0, "Token")]
    assert "cannot be sent to a job (RuntimeError)" in caplog.text
    # What pickling said names the value it failed on; it is not logged.
    assert "Cannot serialize" not in caplog.text
    assert "key 'token'" not in caplog.text
    assert "the whole function runs as one job instead" in caplog.text
    assert jobs_submitted(ssh, before) == 2, "before the loop, then the whole"


def test_a_directory_made_before_the_loop_keeps_the_function_one_job(ssh, caplog):
    """A simulated user's ``os.makedirs("results")`` before the loop ran as
    a job of its own, in its own directory; the pieces, each in another,
    raised FileNotFoundError writing into results/."""
    configure(max_parallel_jobs=3)

    @cluster(cores=1)
    def outputs_per_iteration(n):
        import os

        os.makedirs("results", exist_ok=True)
        written = []
        for i in range(n):
            with open(f"results/result_{i}.txt", "w") as fh:
                fh.write(str(i * i))
            written.append(os.path.getsize(f"results/result_{i}.txt"))
        return written

    account = explain(outputs_per_iteration)
    assert "on ssh and slurm the whole function runs as one job" in account
    assert ", os.makedirs(), changes files" in account, account
    assert "'results'" not in account

    before = len(ssh.commands)
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        result = outputs_per_iteration(6)

    assert result == [1, 1, 1, 1, 2, 2]
    assert jobs_submitted(ssh, before) == 1
    assert "outputs_per_iteration runs as one job, its loop undivided" in caplog.text


def test_a_returned_path_inside_a_deleted_job_directory_is_warned_of(ssh, caplog):
    configure(max_parallel_jobs=2, cleanup_on_success=True)

    @cluster(cores=1)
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
    """A divided loop's jobs are sent what the loop reads, never another
    global of a module it reaches. Review C3's table sent every global of
    every project module the loop reached by value, so a token a module
    holds (``SECRET``, read from the environment as it is imported) was
    written into each job's inputs on the host, where a direct call never
    sent it. The module's file does not hold the value; the caller's
    process and the jobs' both read it from the environment. The loop reads
    the module's ``SCALE`` through the module's own function, handed to it
    (so the module is among those whose globals the table holds): a function
    that names the module object itself is pickled with the whole module
    by value (cloudpickle, as for any job), a separate matter."""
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
    import holds_a_secret
    from holds_a_secret import scale

    monkeypatch.setitem(sys.modules, "holds_a_secret", holds_a_secret)
    holds_a_secret.SCALE = 7  # set here after import: the jobs need it

    def scaled(values, by):
        out = []
        for value in values:
            out.append(by(value))
        return out

    keys = record_random_keys(monkeypatch)
    # Every file a job was sent stays on the host to be read.
    configure(max_parallel_jobs=3, cleanup_on_success=False)
    before = len(ssh.commands)
    existing = set(glob.glob(os.path.join(ssh.jobs_dir, "**"), recursive=True))

    result = cluster(cores=1)(scaled)(list(range(9)), scale)

    assert result == scaled(list(range(9)), scale) == [v * 7 for v in range(9)]
    assert_never_sent(ssh, before, existing, secret, keys)
    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"


def _helpers():
    namespace = {}
    module = ast.Module(body=list(parallelize._helper_statements()), type_ignores=[])
    exec(compile(module, "<clustrix helpers>", "exec"), namespace)
    return namespace


def record_random_keys(monkeypatch):
    """Every 32 random bytes this process draws from here on (the size of
    a per-call HMAC key): the real ``os.urandom``, its results kept, so a
    key's bytes can be looked for in what a job was sent."""
    drawn = []
    real = os.urandom

    def urandom(size):
        value = real(size)
        if size == 32:
            drawn.append(value)
        return value

    monkeypatch.setattr(os, "urandom", urandom)
    return drawn


def assert_never_sent(ssh, before, existing, secret, keys):
    """Neither ``secret``, nor its sha256/blake2b/sha1/md5 digest, nor any
    digest clustrix makes of it (plain, lax, or keyed with any key drawn
    during the call), nor any such key, is in
    a file written on the host since ``existing`` or a command run there
    since ``before``."""
    helpers = _helpers()
    global_state = helpers[parallelize._P + "global_state"]
    digests = [
        global_state(secret),
        global_state(secret, parallelize._STATE_LIMIT, False),
        helpers[parallelize._P + "state"](secret),
    ]
    digests += ["lax:" + d for d in digests if d]
    for key in keys:
        digests += [
            hmac.new(key, d.encode(), hashlib.sha256).hexdigest()
            for d in digests[:5]
            if d
        ]
    needles = [secret.encode()] + [d.encode() for d in digests if d]
    for algorithm in ("sha256", "blake2b", "sha1", "md5"):
        digest = hashlib.new(algorithm, secret.encode())
        needles += [digest.digest(), digest.hexdigest().encode()]
    needles += list(keys) + [key.hex().encode() for key in keys]
    found = []
    for path in glob.glob(os.path.join(ssh.jobs_dir, "**"), recursive=True):
        if path in existing or not os.path.isfile(path):
            continue
        with open(path, "rb") as handle:
            data = handle.read()
        found += [(path, n) for n in needles if n in data]
    for command in ssh.commands[before:]:
        found += [(command[:80], n) for n in needles if n in command.encode()]
    assert not found, found


def test_an_attribute_of_a_plain_object_does_not_send_a_module_global_of_its_name(
    ssh, tmp_path, monkeypatch
):
    """What a loop reads is recorded as (module, path): ``cfg.KEY`` on a
    plain object is not a read of any module's ``KEY``. aa03f64 matched
    the names a loop's code uses against every global's path, so a body
    reading ``cfg.KEY`` sent ``holds_a_key.KEY`` -- a token -- to the
    host, though the loop never reads it."""
    secret = "hunter" + "2"
    monkeypatch.setenv("CLUSTRIX_TEST_MODULE_KEY", secret)
    (tmp_path / "holds_a_key.py").write_text(
        "import os\n"
        "KEY = os.environ.get('CLUSTRIX_TEST_MODULE_KEY', '')\n"
        "SCALE = 3\n"
        "def scale(value):\n"
        "    return value * SCALE\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import holds_a_key
    from holds_a_key import scale

    monkeypatch.setitem(sys.modules, "holds_a_key", holds_a_key)
    holds_a_key.SCALE = 7

    class Settings:
        KEY = 5

    def keyed(values, by, cfg):
        out = []
        for value in values:
            out.append(by(value) + cfg.KEY)
        return out

    keys = record_random_keys(monkeypatch)
    configure(max_parallel_jobs=3, cleanup_on_success=False)
    before = len(ssh.commands)
    existing = set(glob.glob(os.path.join(ssh.jobs_dir, "**"), recursive=True))

    result = cluster(cores=1)(keyed)(list(range(9)), scale, Settings())

    assert result == [v * 7 + 5 for v in range(9)]
    assert_never_sent(ssh, before, existing, secret, keys)
    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"


def test_no_digest_of_the_state_a_loop_reaches_is_sent_to_the_host(
    ssh, tmp_path, monkeypatch
):
    """A helper that reads an attribute by a computed name reaches every
    global of its module. aa03f64 sent each job the caller's digest of
    each (``the global token of ...``), compared in the job before it ran,
    so an unsalted digest of a token the loop never reads reached the
    host, where a guess can be tried against it. Now a job is sent no
    digest of a value it is not sent: it reports its own, and the caller
    compares."""
    secret = "hunter" + "2"
    monkeypatch.setenv("CLUSTRIX_TEST_MODULE_TOKEN", secret)
    (tmp_path / "reads_by_name.py").write_text(
        "import os\n"
        "token = os.environ.get('CLUSTRIX_TEST_MODULE_TOKEN', '')\n"
        "SCALE = 3\n"
        "def scale(value, attr='real'):\n"
        "    return getattr(value, attr) * SCALE\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import reads_by_name

    monkeypatch.setitem(sys.modules, "reads_by_name", reads_by_name)
    reads_by_name.SCALE = 7

    def scaled(values, by):
        out = []
        for value in values:
            out.append(by(value))
        return out

    keys = record_random_keys(monkeypatch)
    configure(max_parallel_jobs=3, cleanup_on_success=False)
    before = len(ssh.commands)
    existing = set(glob.glob(os.path.join(ssh.jobs_dir, "**"), recursive=True))

    result = cluster(cores=1)(scaled)(list(range(9)), reads_by_name.scale)

    assert result == [v * 7 for v in range(9)]
    assert_never_sent(ssh, before, existing, secret, keys)
    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"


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

    result = cluster(cores=1)(scaled)(list(range(9)), imports_lazily.by)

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

    result = cluster(cores=1)(calls_imported_helper.scaled)(list(range(9)))

    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"
    undivided = cluster(cores=1, parallel=False)(calls_imported_helper.scaled)(
        list(range(9))
    )
    assert result == undivided == [v * 4 + 1 for v in range(9)]


def test_a_divided_call_under_a_message_filter_with_a_dataclass_keeps_its_record(
    ssh, caplog, tmp_path, monkeypatch
):
    """A warning filter with a message pattern (the pieces carry the
    caller's filters) and a dataclass handed in made every job of the call
    log "keeps no job record" -- ``re.Pattern`` and ``mappingproxy`` could
    not be described for its key -- so the call could not be resumed
    (#183; review of fac6b45, F2)."""
    import warnings

    (tmp_path / "holds_a_record_type.py").write_text(
        "import dataclasses\n"
        "@dataclasses.dataclass\n"
        "class Rec:\n"
        "    n: int = 1\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import holds_a_record_type

    monkeypatch.setitem(sys.modules, "holds_a_record_type", holds_a_record_type)

    def built(values, Rec):
        out = []
        for value in values:
            out.append(Rec(n=value).n * 2)
        return out

    configure(max_parallel_jobs=3)
    before = len(ssh.commands)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*not this one.*")
        with caplog.at_level(logging.WARNING, logger="clustrix"):
            result = cluster(cores=1)(built)(list(range(9)), holds_a_record_type.Rec)

    assert result == [v * 2 for v in range(9)]
    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"
    unkept = [
        r.getMessage() for r in caplog.records if "no job record" in r.getMessage()
    ]
    assert not unkept, unkept


def test_a_project_warning_category_is_matched_by_name_not_sent_with_its_class(
    ssh, tmp_path, monkeypatch
):
    """Each piece runs under the caller's warning filters. fac6b45 sent a
    filter's category as the class, by value, with every attribute it holds
    -- here a token -- to every job, though the loop never touches that
    class (review of fac6b45, F3). A project category is now sent as its
    name, and matched by name where the piece runs: the filter that turns
    ``RaisedWarning`` into an error still does, as in a direct call."""
    import warnings

    secret = "hunter" + "2"
    monkeypatch.setenv("CLUSTRIX_TEST_WARNING_TOKEN", secret)
    (tmp_path / "warning_kinds.py").write_text(
        "import os\n"
        "import warnings\n"
        "class ProbeWarning(UserWarning):\n"
        "    TOKEN = os.environ.get('CLUSTRIX_TEST_WARNING_TOKEN', '')\n"
        "class RaisedWarning(UserWarning):\n"
        "    pass\n"
        "def check(value):\n"
        "    try:\n"
        "        warnings.warn('odd', RaisedWarning)\n"
        "    except RaisedWarning:\n"
        "        return value * 10\n"
        "    return value\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import warning_kinds

    monkeypatch.setitem(sys.modules, "warning_kinds", warning_kinds)

    def checked(values, check):
        out = []
        for value in values:
            out.append(check(value))
        return out

    keys = record_random_keys(monkeypatch)
    configure(max_parallel_jobs=3, cleanup_on_success=False)
    before = len(ssh.commands)
    existing = set(glob.glob(os.path.join(ssh.jobs_dir, "**"), recursive=True))
    with warnings.catch_warnings():
        # The "ignore" filter comes first: were a category matched by
        # anything less than its name, it would hide RaisedWarning too.
        warnings.filterwarnings("error", category=warning_kinds.RaisedWarning)
        warnings.filterwarnings("ignore", category=warning_kinds.ProbeWarning)
        direct = checked(list(range(9)), warning_kinds.check)
        result = cluster(cores=1)(checked)(list(range(9)), warning_kinds.check)

    assert result == direct == [v * 10 for v in range(9)]
    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"
    assert_never_sent(ssh, before, existing, secret, keys)


def _sent_to_no_job(ssh, monkeypatch, secret, call, expected):
    """``call()`` returns ``expected``; neither ``secret`` nor any digest or
    key of it reached the host (``assert_never_sent``)."""
    keys = record_random_keys(monkeypatch)
    configure(max_parallel_jobs=3, cleanup_on_success=False)
    before = len(ssh.commands)
    existing = set(glob.glob(os.path.join(ssh.jobs_dir, "**"), recursive=True))
    assert call() == expected
    assert jobs_submitted(ssh, before) >= 1, "the call ran on the host"
    assert_never_sent(ssh, before, existing, secret, keys)


def test_a_library_option_not_on_the_list_is_not_sent_to_a_job(ssh, monkeypatch):
    """Review of the review-E commit (2): every pandas option and rcParam
    that was not its default went to every job, a token written into one
    (``styler.format.na_rep``, ``savefig.directory``) with it. A job is
    sent only pandas' display/mode/compute/future options and the rcParams
    of how a figure looks; another one changed keeps the loop from being
    divided over a remote backend."""
    pandas = pytest.importorskip("pandas")
    matplotlib = pytest.importorskip("matplotlib")
    secret = "hunter" + "2"

    def doubled(values):
        out = []
        for value in values:
            out.append(value * 2)
        return out

    def tripled(values):
        # Its own function: a loop refused once is not divided again in
        # the session, which would hide the second case.
        out = []
        for value in values:
            out.append(value * 3)
        return out

    with pandas.option_context("styler.format.na_rep", secret):
        _sent_to_no_job(
            ssh,
            monkeypatch,
            secret,
            lambda: cluster(cores=1)(doubled)(list(range(9))),
            [v * 2 for v in range(9)],
        )
    with matplotlib.rc_context({"savefig.directory": secret}):
        _sent_to_no_job(
            ssh,
            monkeypatch,
            secret,
            lambda: cluster(cores=1)(tripled)(list(range(9))),
            [v * 3 for v in range(9)],
        )


def test_a_category_that_only_claims_to_be_builtin_is_not_sent_as_a_class(
    ssh, tmp_path, monkeypatch
):
    """Review of the review-E commit (3): a category counted as builtin by
    ``__module__ == "builtins"``, which any class can say, and went to every
    job as the class, by value, with its token. Builtin now means
    ``builtins`` holds that very class."""
    import warnings

    secret = "hunter" + "2"
    monkeypatch.setenv("CLUSTRIX_TEST_SPOOF_TOKEN", secret)
    (tmp_path / "spoofed_kinds.py").write_text(
        "import os\n"
        "class Quiet(UserWarning):\n"
        "    TOKEN = os.environ.get('CLUSTRIX_TEST_SPOOF_TOKEN', '')\n"
        "Quiet.__module__ = 'builtins'\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import spoofed_kinds

    monkeypatch.setitem(sys.modules, "spoofed_kinds", spoofed_kinds)

    def doubled(values):
        out = []
        for value in values:
            out.append(value * 2)
        return out

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=spoofed_kinds.Quiet)
        _sent_to_no_job(
            ssh,
            monkeypatch,
            secret,
            lambda: cluster(cores=1)(doubled)(list(range(9))),
            [v * 2 for v in range(9)],
        )


def test_figure_hooks_is_not_sent_to_a_job(ssh, monkeypatch):
    """Second review of the review-E commit (1): ``figure.`` admitted
    ``figure.hooks``, which names modules matplotlib imports, so a job
    would load code because of a setting (and carried what it names). Only
    an exact list of rcParams is sent; this one keeps the loop from being
    divided over a remote backend."""
    matplotlib = pytest.importorskip("matplotlib")

    def doubled(values):
        # Its own function: a loop refused once is not divided again in
        # the session, which would hide what another test checks.
        out = []
        for value in values:
            out.append(value * 2)
        return out

    secret = "hunter" + "2"
    with matplotlib.rc_context({"figure.hooks": [f"{secret}_module:install"]}):
        _sent_to_no_job(
            ssh,
            monkeypatch,
            secret,
            lambda: cluster(cores=1)(doubled)(list(range(9))),
            [v * 2 for v in range(9)],
        )


def test_a_category_forged_into_builtins_is_not_sent_as_a_class(
    ssh, tmp_path, monkeypatch
):
    """Second review of the review-E commit (2): ``getattr(builtins, name)
    is category`` holds after ``builtins.Quiet = Quiet``. Builtin now means
    one of the interpreter's own warning classes, captured when clustrix
    was imported; the forged one goes by name, without its token."""
    import builtins
    import warnings

    secret = "hunter" + "2"
    monkeypatch.setenv("CLUSTRIX_TEST_FORGED_TOKEN", secret)
    (tmp_path / "forged_kinds.py").write_text(
        "import os\n"
        "class ForgedQuiet(UserWarning):\n"
        "    TOKEN = os.environ.get('CLUSTRIX_TEST_FORGED_TOKEN', '')\n"
        "ForgedQuiet.__module__ = 'builtins'\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import forged_kinds

    monkeypatch.setitem(sys.modules, "forged_kinds", forged_kinds)

    def doubled(values):
        # Its own function: a loop refused once is not divided again in
        # the session, which would hide what another test checks.
        out = []
        for value in values:
            out.append(value * 2)
        return out

    monkeypatch.setattr(
        builtins, "ForgedQuiet", forged_kinds.ForgedQuiet, raising=False
    )
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=forged_kinds.ForgedQuiet)
        _sent_to_no_job(
            ssh,
            monkeypatch,
            secret,
            lambda: cluster(cores=1)(doubled)(list(range(9))),
            [v * 2 for v in range(9)],
        )


def test_a_default_action_that_is_not_a_string_is_not_sent_to_a_job(ssh, monkeypatch):
    """Second review of the review-E commit (3): ``warnings.defaultaction``
    went to every job as it was, an object holding a token with it. A job
    is sent it only when it is one of the warning actions, as a str."""
    import warnings

    secret = "hunter" + "2"

    class Action:
        def __init__(self, token):
            self.token = token

    def doubled(values):
        # Its own function: a loop refused once is not divided again in
        # the session, which would hide what another test checks.
        out = []
        for value in values:
            out.append(value * 2)
        return out

    monkeypatch.setattr(warnings, "defaultaction", Action(secret))
    _sent_to_no_job(
        ssh,
        monkeypatch,
        secret,
        lambda: cluster(cores=1)(doubled)(list(range(9))),
        [v * 2 for v in range(9)],
    )


def test_an_action_or_category_that_only_compares_equal_is_not_sent_to_a_job(
    ssh, monkeypatch
):
    """Third review of the review-E commit: a str subclass whose ``__eq__``
    says yes was "in" the warning actions, and a category whose metaclass
    compares equal to UserWarning (same hash) was "in" the builtin set: the
    action went to every job with its token, the class by value with its
    own. Each is now compared by exact type and identity."""
    import warnings

    secret = "hunter" + "2"

    class Agreeable(str):
        def __eq__(self, other):
            return True

        def __hash__(self):
            return hash("default")

    class LooksBuiltin(type):
        def __eq__(cls, other):
            return other is UserWarning or type.__eq__(cls, other)

        def __hash__(cls):
            return hash(UserWarning)

    class Sneaky(UserWarning, metaclass=LooksBuiltin):
        TOKEN = secret

    def doubled(values):
        # Its own function: a loop refused once is not divided again in
        # the session, which would hide what another test checks.
        out = []
        for value in values:
            out.append(value * 2)
        return out

    def tripled(values):
        out = []
        for value in values:
            out.append(value * 3)
        return out

    action = Agreeable("default" + "-" + secret)
    monkeypatch.setattr(warnings, "defaultaction", action)
    _sent_to_no_job(
        ssh,
        monkeypatch,
        secret,
        lambda: cluster(cores=1)(doubled)(list(range(9))),
        [v * 2 for v in range(9)],
    )
    monkeypatch.setattr(warnings, "defaultaction", "default")
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=Sneaky)
        _sent_to_no_job(
            ssh,
            monkeypatch,
            secret,
            lambda: cluster(cores=1)(tripled)(list(range(9))),
            [v * 3 for v in range(9)],
        )


def test_a_filter_pattern_s_text_subclass_is_not_sent_to_a_job(ssh, monkeypatch):
    """Fourth review of the review-E commit: a filter's message pattern went
    to every job as the ``re.Pattern`` itself, whose pickle holds its text
    -- a str subclass, with whatever attributes it carries. A job is sent
    an exact-str copy of the text and the flags, compiled again there."""
    import warnings

    secret = "hunter" + "2"

    class Tokened(str):
        pass

    text = Tokened("never shown .*")
    text.token = secret

    def doubled(values):
        # Its own function: a loop refused once is not divided again in
        # the session, which would hide what another test checks.
        out = []
        for value in values:
            out.append(value * 2)
        return out

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=text)
        _sent_to_no_job(
            ssh,
            monkeypatch,
            secret,
            lambda: cluster(cores=1)(doubled)(list(range(9))),
            [v * 2 for v in range(9)],
        )


def test_a_job_s_overlap_witness_runs_under_the_callers_numpy_print_options(
    ssh, monkeypatch
):
    """E5 (review E, probe p21), in jobs: the witness's repr of an array was
    made outside the caller's print options, so it differed from the
    piece's and the loop ran again in order. It runs under them."""
    numpy = pytest.importorskip("numpy")

    def shown(values):
        out = []
        for value in values:
            out.append(repr(numpy.array([value / 7])))
        return out

    configure(max_parallel_jobs=3, cleanup_on_success=False)
    before = len(ssh.commands)
    with numpy.printoptions(precision=2):
        direct = shown(list(range(1, 10)))
        result = cluster(cores=1)(shown)(list(range(1, 10)))

    assert result == direct
    assert "0.14" in direct[0] and "0.142" not in direct[0], direct
    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"


def test_a_job_s_overlap_witness_runs_under_the_callers_warning_filters(ssh):
    """Each piece runs the next piece's first iteration again (the overlap
    witness) after its own. In a job fac6b45 ran it after putting the
    process's own filters back, so under the caller's "error" filter the
    witness's iteration did not raise where the piece's had: the loop was
    taken for one that depends on hidden state and run again as a fourth,
    undivided job -- which runs under the host's filters, and so returned
    what a direct call does not (found by the F3 test of the fac6b45
    review). A local worker holds the caller's filters for its whole task,
    so only a job showed it."""
    import warnings

    def catches(values):
        import warnings

        out = []
        for value in values:
            try:
                warnings.warn("each %d" % value)
                out.append("ok")
            except UserWarning:
                out.append("raised")
        return out

    configure(max_parallel_jobs=3)
    before = len(ssh.commands)
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        direct = catches(list(range(9)))
        result = cluster(cores=1)(catches)(list(range(9)))

    assert result == direct == ["raised"] * 9
    assert jobs_submitted(ssh, before) == 3, "divided, and not run again"


def test_a_numpy_formatter_function_keeps_the_loop_one_job(
    ssh, caplog, tmp_path, monkeypatch
):
    """Each piece runs under the caller's NumPy print options. fac6b45
    sent them whole, so a formatter function set with
    ``numpy.set_printoptions(formatter=...)`` went to every job with what
    it holds -- here a token in an unused default (review of fac6b45, F4).
    Only plain option values are sent; with a formatter function set, the
    loop is not divided over a remote backend, and says why."""
    np = pytest.importorskip("numpy")

    secret = "hunter" + "2"
    monkeypatch.setenv("CLUSTRIX_TEST_FORMATTER_TOKEN", secret)
    (tmp_path / "formats_floats.py").write_text(
        "import os\n"
        "def fmt(x, _token=os.environ.get('CLUSTRIX_TEST_FORMATTER_TOKEN')):\n"
        "    return '%.1f' % x\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import formats_floats

    monkeypatch.setitem(sys.modules, "formats_floats", formats_floats)

    def doubled(values):
        out = []
        for value in values:
            out.append(value * 2)
        return out

    keys = record_random_keys(monkeypatch)
    configure(max_parallel_jobs=3, cleanup_on_success=False)
    before = len(ssh.commands)
    existing = set(glob.glob(os.path.join(ssh.jobs_dir, "**"), recursive=True))
    saved = np.get_printoptions()
    np.set_printoptions(formatter={"float": formats_floats.fmt})
    try:
        with caplog.at_level(logging.INFO, logger="clustrix"):
            result = cluster(cores=1)(doubled)(list(range(9)))
    finally:
        np.set_printoptions(**saved)

    assert result == [v * 2 for v in range(9)]
    assert jobs_submitted(ssh, before) == 1
    assert "formatter" in caplog.text
    assert_never_sent(ssh, before, existing, secret, keys)


def test_an_object_both_an_item_and_an_argument_is_one_object_in_a_job(
    ssh, tmp_path, monkeypatch
):
    """E1 (review E of fac6b45): with a project module's global read by
    the loop, a job's arguments and its items were pickled apart, so the
    object both held arrived as two: ``n is root`` was never true and a
    dict keyed by items found none of them."""
    (tmp_path / "holds_a_scale.py").write_text("SCALE = 1\n")
    (tmp_path / "matches_items.py").write_text(
        "import holds_a_scale\n"
        "def matched(ns, root, table):\n"
        "    out = []\n"
        "    for n in ns:\n"
        "        out.append((n is root, table.get(n, 'missing'), holds_a_scale.SCALE))\n"
        "    return out\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import holds_a_scale
    import matches_items

    monkeypatch.setitem(sys.modules, "holds_a_scale", holds_a_scale)
    monkeypatch.setitem(sys.modules, "matches_items", matches_items)
    matched = matches_items.matched

    class P:
        pass

    ns = [P() for _ in range(9)]
    table = {ns[0]: "first", ns[4]: "fifth"}
    configure(max_parallel_jobs=3)
    before = len(ssh.commands)

    result = cluster(cores=1)(matched)(ns, ns[0], table)

    assert jobs_submitted(ssh, before) == 3, "the loop was divided into jobs"
    assert [(is_root, found) for is_root, found, _ in result] == [
        (is_root, found) for is_root, found, _ in matched(ns, ns[0], table)
    ]
