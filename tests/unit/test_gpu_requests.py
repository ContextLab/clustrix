"""``@cluster(gpus=N)``: the parts that need no cluster.

The scheduler and ssh paths are exercised for real in
``tests/real_world/test_gpu_requests_real.py``. Nothing here or there runs a
computation on a GPU.
"""

import os
import shutil

import pytest

from clustrix import cluster, configure
from clustrix.config import ClusterConfig
from clustrix.loop_workers import THREAD_COUNT_VARIABLES, available_cpus, gpu_pool
from clustrix.utils import (
    create_job_script,
    gpu_device_groups,
    local_gpu_devices,
    one_gpu_per_worker,
    read_gpu_probe,
    remote_gpu_devices,
    usable_gpu_devices,
)


@pytest.mark.parametrize(
    "devices,per_job,at_most,expected",
    [
        (["0", "1", "2", "3"], 1, 8, ["0", "1", "2", "3"]),
        (["0", "1", "2", "3"], 1, 2, ["0", "1"]),
        (["0", "1", "2", "3"], 2, 8, ["0,1", "2,3"]),
        (["0", "1", "2", "3", "4"], 2, 8, ["0,1", "2,3"]),
        (["0"], 1, 4, ["0"]),
        # #176 G2: the ids handed out are the ids given, not 0..n-1.
        (["3"], 1, 4, ["3"]),
        (["4", "5", "6", "7"], 2, 8, ["4,5", "6,7"]),
        (["GPU-aaaa", "GPU-bbbb"], 1, 8, ["GPU-aaaa", "GPU-bbbb"]),
    ],
)
def test_each_job_gets_its_own_devices(devices, per_job, at_most, expected):
    assert gpu_device_groups(devices, per_job, at_most) == expected


def test_no_two_jobs_are_given_the_same_device():
    groups = gpu_device_groups([str(n) for n in range(8)], 3, 10)

    devices = [device for group in groups for device in group.split(",")]
    assert len(devices) == len(set(devices)) == 6


@pytest.mark.parametrize("devices,per_job", [([], 1), (["0"], 2)])
def test_fewer_devices_than_one_job_needs_is_an_error(devices, per_job):
    with pytest.raises(ValueError, match=f"gpus={per_job} was requested"):
        gpu_device_groups(devices, per_job, 4)


@pytest.mark.parametrize(
    "devices,workers,expected",
    [
        # More workers than GPUs: the devices are shared, in turn.
        (["0", "1"], 4, ["0", "1", "0", "1"]),
        (["0", "1", "2"], 4, ["0", "1", "2", "0"]),
        # Fewer: each worker its own, and some GPUs unused.
        (["0", "1", "2", "3", "4", "5", "6", "7"], 3, ["0", "1", "2"]),
        # The ids given, as given: CUDA_VISIBLE_DEVICES narrowed them.
        (["4", "6"], 3, ["4", "6", "4"]),
        (["GPU-aaaa", "GPU-bbbb"], 2, ["GPU-aaaa", "GPU-bbbb"]),
        # No GPUs, or CUDA_VISIBLE_DEVICES="": nothing is assigned.
        ([], 4, []),
    ],
)
def test_workers_not_asked_for_gpus_are_given_one_each_in_turn(
    devices, workers, expected
):
    assert one_gpu_per_worker(devices, workers) == expected


def test_no_device_is_given_to_more_workers_than_it_must_be():
    assigned = one_gpu_per_worker([str(n) for n in range(3)], 8)
    counts = sorted(assigned.count(device) for device in set(assigned))
    assert counts == [2, 3, 3]
    assert all(len(device.split(",")) == 1 for device in assigned)


#: What ``nvidia-smi --query-gpu=index,uuid --format=csv,noheader`` prints
#: for four devices. Text, for the function that reads it; no test here runs
#: a stand-in ``nvidia-smi``.
FOUR_DEVICES = "0, GPU-aaaa1111\n1, GPU-bbbb2222\n2, GPU-cccc3333\n3, GPU-dddd4444\n"


@pytest.mark.parametrize(
    "visible,expected",
    [
        (None, ["0", "1", "2", "3"]),
        # #176 G2: a caller restricted to device 3 had workers handed 0-3.
        ("3", ["3"]),
        ("2,0", ["2", "0"]),
        (" 1 , 3 ", ["1", "3"]),
        ("", []),
        ("-1", []),
        ("GPU-cccc3333", ["GPU-cccc3333"]),
        ("GPU-cccc,GPU-aaaa", ["GPU-cccc", "GPU-aaaa"]),
        # CUDA reads up to the first entry it cannot use.
        ("1,9,2", ["1"]),
        ("1,,2", ["1"]),
        ("1,1", ["1"]),
        ("GPU-zzzz,0", []),
    ],
)
def test_the_devices_a_process_may_use_are_the_ones_it_was_given(visible, expected):
    assert usable_gpu_devices(FOUR_DEVICES, visible) == expected


@pytest.mark.parametrize("visible", [None, "0", "0,1", "GPU-aaaa1111"])
def test_a_variable_cannot_conjure_a_device_the_driver_does_not_list(visible):
    """``CUDA_VISIBLE_DEVICES=0`` left in a shell profile on a machine with
    no GPU is not a GPU."""
    assert usable_gpu_devices("", visible) == []
    assert usable_gpu_devices("No devices were found\n", visible) == []


@pytest.mark.parametrize("bad", [-1, 1.5, "2", True])
def test_gpus_must_be_a_whole_number(bad):
    configure(cluster_type="local", cluster_host=None)

    @cluster(gpus=bad)
    def job():
        return 1

    with pytest.raises(ValueError, match="gpus is the number of GPUs each job"):
        job()


def test_a_slurm_script_asks_for_the_gpus_and_only_when_asked():
    config = ClusterConfig(cluster_type="slurm", cluster_host="login.example.edu")
    # What a submission records once the job's environment is built.
    venv_info = {
        "venv1_path": "/w/envs/k/venv1_serialization",
        "venv2_path": "/w/envs/k/venv2_execution",
    }
    resources = {"cores": 2, "memory": "4GB", "time": "00:10:00"}

    with_gpus = create_job_script(
        "slurm", {**resources, "gpus": 2}, "/w/job", config, venv_info=venv_info
    )
    without = create_job_script(
        "slurm", {**resources, "gpus": 0}, "/w/job", config, venv_info=venv_info
    )

    assert "#SBATCH --gres=gpu:2" in with_gpus.splitlines()
    assert "--gres" not in without


def test_an_ssh_script_exports_the_devices_before_anything_else_runs():
    config = ClusterConfig(cluster_type="ssh", cluster_host="gpu.example.edu")
    # What a submission records once the job's environment is built.
    venv_info = {
        "venv1_path": "/w/envs/k/venv1_serialization",
        "venv2_path": "/w/envs/k/venv2_execution",
    }
    resources = {"cores": 2, "memory": "4GB", "time": "00:10:00"}

    script = create_job_script(
        "ssh",
        {**resources, "cuda_visible_devices": "2,3"},
        "/w/job",
        config,
        venv_info=venv_info,
    ).splitlines()
    plain = create_job_script("ssh", resources, "/w/job", config, venv_info=venv_info)

    assert script.index("export CUDA_VISIBLE_DEVICES=2,3") == 3
    assert "CUDA_VISIBLE_DEVICES" not in plain


def test_devices_that_are_not_a_list_of_numbers_cannot_reach_the_shell():
    config = ClusterConfig(cluster_type="ssh", cluster_host="gpu.example.edu")
    resources = {"cores": 2, "memory": "4GB", "time": "00:10:00"}

    with pytest.raises(ValueError, match="cuda_visible_devices"):
        create_job_script(
            "ssh", {**resources, "cuda_visible_devices": "0; rm -rf ~"}, "/w", config
        )


def reads_its_devices():
    return os.environ.get("CUDA_VISIBLE_DEVICES"), os.getpid()


def test_each_worker_of_a_gpu_pool_sees_only_its_own_devices():
    """Real worker processes; the variable is what a framework reads."""
    pool = gpu_pool(["0", "1,2"])

    seen = pool.map(reads_its_devices, [(), (), (), ()])

    by_process = {}
    for devices, pid in seen:
        by_process.setdefault(pid, set()).add(devices)
    assert os.getpid() not in by_process
    assert all(len(devices) == 1 for devices in by_process.values())
    assert {next(iter(devices)) for devices in by_process.values()} <= {"0", "1,2"}
    assert gpu_pool(["0", "1,2"]) is pool, "kept between calls"


def reads_its_devices_and_threads():
    return (
        os.environ.get("CUDA_VISIBLE_DEVICES"),
        {name: os.environ.get(name) for name in THREAD_COUNT_VARIABLES},
        os.getpid(),
    )


@pytest.mark.parametrize(
    "groups",
    [["2", "3,4"], one_gpu_per_worker(["0", "1"], 4)],
    ids=["gpus=N groups", "one per worker, shared"],
)
def test_each_worker_of_a_gpu_pool_gets_its_device_and_its_share_of_threads(
    groups, monkeypatch
):
    """Real worker processes. The thread share is the shared pool's: CPUs
    divided among the workers. A GPU pool used to set no thread count, so
    each worker's BLAS started a pool as wide as the machine."""
    for name in THREAD_COUNT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    pool = gpu_pool(groups)
    share = str(max(1, available_cpus() // len(groups)))

    seen = pool.map(reads_its_devices_and_threads, [()] * (2 * len(groups)))
    print(seen)

    by_process = {pid: (devices, threads) for devices, threads, pid in seen}
    assert os.getpid() not in by_process
    assert {devices for devices, _ in by_process.values()} <= set(groups)
    for _, threads in by_process.values():
        assert threads == dict.fromkeys(THREAD_COUNT_VARIABLES, share)


def test_a_gpu_pool_leaves_a_thread_count_the_user_set(monkeypatch):
    name = THREAD_COUNT_VARIABLES[0]
    monkeypatch.setenv(name, "3")
    pool = gpu_pool(["5", "6"])

    seen = pool.map(reads_its_devices_and_threads, [(), ()])

    assert all(threads[name] == "3" for _, threads, _ in seen)


no_gpu_here = pytest.mark.skipif(
    shutil.which("nvidia-smi") is not None,
    reason="This machine has nvidia-smi; the test is about a machine without GPUs.",
)


@no_gpu_here
def test_dividing_a_loop_across_gpus_on_a_machine_without_any_says_so():
    if available_cpus() < 2:
        pytest.skip("With one CPU the loop is not divided, so no GPU is looked for.")
    assert local_gpu_devices() == []
    configure(cluster_type="local", cluster_host=None)

    @cluster(cores=2, gpus=1)
    def train_each(settings):
        out = []
        for setting in settings:
            out.append(setting)
        return out

    with pytest.raises(ValueError) as raised:
        train_each(["a", "b", "c", "d"])

    assert "gpus=1 was requested and 0 GPU(s) were found on this machine" in str(
        raised.value
    )


def no_loop(n):
    return os.environ.get("CUDA_VISIBLE_DEVICES", "ran without a GPU")


def has_a_loop(n):
    out = []
    for i in range(n):
        out.append(i)
    return out


@no_gpu_here
@pytest.mark.parametrize(
    "function,options,setting",
    [
        (no_loop, dict(cores=4), {}),
        (has_a_loop, dict(cores=1), {}),
        (has_a_loop, dict(cores=4, parallel=False), {}),
        (has_a_loop, dict(cores=4, async_submit=True), {}),
        (
            no_loop,
            dict(),
            dict(
                cluster_type="ssh",
                cluster_host="gpu.example.edu",
                prefer_local_parallel=True,
            ),
        ),
    ],
    ids=["no loop", "cores=1", "parallel=False", "async_submit", "prefer_local"],
)
def test_every_local_route_refuses_gpus_this_machine_does_not_have(
    function, options, setting
):
    """#176 G1. Only the divided path checked. Each of these ran the
    function without a GPU and said nothing."""
    configure(**{"cluster_type": "local", "cluster_host": None, **setting})
    ran = []

    def recorded(n):
        ran.append(n)
        return function(n)

    recorded.__name__ = function.__name__

    with pytest.raises(ValueError) as raised:
        cluster(gpus=1, **options)(recorded)(4)

    assert "gpus=1 was requested and 0 GPU(s) were found on this machine" in str(
        raised.value
    )
    assert ran == [], "the function must not have run"


@no_gpu_here
def test_the_refusal_says_when_the_environment_restricts_the_devices(monkeypatch):
    configure(cluster_type="local", cluster_host=None)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "3")

    with pytest.raises(ValueError) as raised:
        cluster(gpus=1)(no_loop)(1)

    assert "CUDA_VISIBLE_DEVICES='3' is set in this process" in str(raised.value)


@no_gpu_here
def test_without_gpus_a_divided_loop_sets_no_device():
    """No ``nvidia-smi``: exactly what happened before GPUs were assigned."""
    if available_cpus() < 2:
        pytest.skip("With one CPU the loop is not divided.")
    configure(cluster_type="local", cluster_host=None)

    @cluster(cores=2)
    def devices_each_piece_sees(n):
        seen = []
        for _ in range(n):
            seen.append((os.environ.get("CUDA_VISIBLE_DEVICES"), os.getpid()))
        return seen

    seen = devices_each_piece_sees(8)

    assert os.getpid() not in {pid for _, pid in seen}, "the loop was not divided"
    assert {devices for devices, _ in seen} == {os.environ.get("CUDA_VISIBLE_DEVICES")}


@no_gpu_here
def test_looking_for_gpus_on_a_machine_without_nvidia_smi_is_asked_once(
    tmp_path, monkeypatch
):
    """A divided loop asks on every call; the missing program is remembered.

    Checked by what would happen if it were asked again, not by how long
    1000 calls take: once the first answer is in, a real ``nvidia-smi`` is
    put on ``PATH`` that leaves a file behind when it runs. It must never
    run.
    """
    local_gpu_devices()

    ran = tmp_path / "nvidia-smi-ran"
    tripwire = tmp_path / "bin" / "nvidia-smi"
    tripwire.parent.mkdir()
    tripwire.write_text(f"#!/bin/sh\ntouch '{ran}'\n")
    tripwire.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tripwire.parent}{os.pathsep}{os.environ['PATH']}")
    if shutil.which("nvidia-smi") is None:
        pytest.skip("this platform cannot run a shell script as nvidia-smi")

    for _ in range(1000):
        assert local_gpu_devices() == []
    assert not ran.exists(), "nvidia-smi was looked for again"


def test_asking_for_no_gpus_looks_for_none():
    configure(cluster_type="local", cluster_host=None)

    assert cluster(gpus=0)(no_loop)(1) == "ran without a GPU"
    assert cluster()(no_loop)(1) == "ran without a GPU"


@pytest.mark.parametrize("exported", [None, "3", ""])
def test_an_ssh_host_is_asked_in_one_command_and_its_environment_is_read(
    tmp_path, exported
):
    """A real SSH server and a real remote shell, with and without a
    ``CUDA_VISIBLE_DEVICES`` in the account's environment. There is no GPU
    behind it, so what this shows is that the probe runs, that the variable
    reaches :func:`usable_gpu_devices` as it is, and that a variable alone
    finds no device. The same probe on a host that has GPUs has not been
    run."""
    from clustrix.executor import ClusterExecutor
    from clustrix.utils import GPU_PROBE_COMMAND
    from tests.ssh_server import LocalSSHServer

    if shutil.which("nvidia-smi") is not None:
        pytest.skip("This machine has nvidia-smi; the server would list its GPUs.")
    env = {} if exported is None else {"CUDA_VISIBLE_DEVICES": exported}
    with LocalSSHServer(root=str(tmp_path), password="s3cret", env=env) as server:
        config = ClusterConfig(
            cluster_type="ssh",
            cluster_host=server.host,
            cluster_port=server.port,
            username="tester",
            password="s3cret",
            ssh_host_key_policy="auto_add",
        )
        with ClusterExecutor(config) as executor:
            executor.connect()
            connection = executor.connection_manager
            printed, _ = connection.execute_remote_command(GPU_PROBE_COMMAND)
            before = len(server.commands)
            devices = remote_gpu_devices(connection)
            asked = len(server.commands) - before

    assert read_gpu_probe(printed) == ("", exported)
    assert devices == [] and asked == 1


def test_a_probe_s_answer_is_read_back_as_a_listing_and_a_variable():
    answer = "CLUSTRIX-CUDA-VISIBLE-DEVICES set 1,3\n" + FOUR_DEVICES

    listing, visible = read_gpu_probe(answer)

    assert visible == "1,3" and listing.splitlines() == FOUR_DEVICES.splitlines()
    assert usable_gpu_devices(listing, visible) == ["1", "3"]
    assert read_gpu_probe("CLUSTRIX-CUDA-VISIBLE-DEVICES  \n" + FOUR_DEVICES)[1] is None
    assert read_gpu_probe("CLUSTRIX-CUDA-VISIBLE-DEVICES set \n")[1] == ""
