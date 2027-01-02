"""Property tests: generated job scripts with arbitrary values (#126 §2).

``tests/unit/test_script_injection.py`` holds the payloads someone thought of.
These generate the rest -- job directories, environment variable names and
values, module names, partitions, memory and time strings drawn from any
text, with shell syntax (``$(...)``, backticks, quotes, ``;``, newlines,
``|``, ``&``, globs) mixed in -- and require one of two outcomes:

* the generator refuses the value with ``ValueError`` naming the setting; or
* the script means exactly what was asked, which is checked by **running
  it**: real ``bash``, two real virtualenvs, a real serialized function. The
  function reports the working directory and environment it saw, the result
  comes back signed with the job's key and is verified and loaded the way the
  client does, and a canary file that every injected command would create
  must not exist.

Scheduler directives cannot be run here (there is no SLURM), so for them the
property is structural: every ``#SBATCH`` line is one option and one value,
with nothing in the value a shell or SLURM would split on.
"""

import errno
import os
import pickle
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, event, given, settings
from hypothesis import strategies as st

from clustrix.config import ClusterConfig
from clustrix.utils import (
    _RESERVED_SHELL_NAMES,
    JOB_RESULT_KEY_NAME,
    JOB_SECRET_ENVIRONMENT_NAME,
    create_job_script,
    environment_setup_lines,
    loads_remote_payload,
    module_load_lines,
    secret_environment_file,
    serialize_function,
    validate_env_var_name,
    validate_shell_fragment,
    verify_signed_payload,
)

from tests.unit.test_result_authentication import _virtualenv

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the job scripts are bash for a POSIX host, run through <venv>/bin",
)

KEY = "5e" * 32

#: What a shell, or SLURM reading a directive, would act on.
SHELL_SYNTAX = [
    "$(touch {canary})",
    "`touch {canary}`",
    "; touch {canary}",
    "&& touch {canary}",
    "| touch {canary}",
    "\ntouch {canary}\n",
    "' ; touch {canary} ; '",
    '" ; touch {canary} ; "',
    "$IFS",
    "${HOME}",
    "*",
    "?",
    "~",
    "\\",
    "#",
    "!",
    " --wrap='touch {canary}'",
    "\t",
    "\r",
]


SAFE_CHARACTERS = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:/=+,@%-"
)


def _hostile_text(canary, *, max_size: int = 12):
    """Any text, with pieces of shell syntax spliced in."""
    pieces = st.one_of(
        st.text(
            alphabet=st.characters(codec="utf-8", exclude_characters="\x00"),
            max_size=max_size,
        ),
        # The characters an unquoted site allows, so that values which pass
        # the allowlist are drawn often enough to be run.
        st.text(alphabet=SAFE_CHARACTERS, min_size=1, max_size=max_size),
        st.sampled_from([s.replace("{canary}", str(canary)) for s in SHELL_SYNTAX]),
    )
    return st.lists(pieces, max_size=4).map("".join)


@pytest.fixture(scope="module")
def environments(tmp_path_factory):
    root = tmp_path_factory.mktemp("envs")
    return (
        _virtualenv(root / "venv1_serialization", with_this_environments_packages=True),
        _virtualenv(root / "venv2_execution", with_this_environments_packages=True),
    )


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    """Where job directories go, and the canary an injection would create."""
    root = tmp_path_factory.mktemp("jobs")
    return root, root / "CANARY-an-injected-command-ran"


def _report(names):
    """The job's function: what the job's process could see."""
    import os

    return {"cwd": os.getcwd(), "env": {name: os.environ.get(name) for name in names}}


def _run(script: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CX_")}
    return subprocess.run(
        ["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True
    )


# -- the whole script, run --------------------------------------------------


@settings(
    max_examples=20,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(data=st.data(), scheduler=st.sampled_from(["ssh", "slurm"]))
def test_a_job_script_runs_as_asked_or_is_refused(
    data, scheduler, environments, sandbox
):
    root, canary = sandbox
    # The directory's payloads name the canary relative to where they would
    # run (the sandbox root, or the job directory): a name holds no "/".
    name = data.draw(
        _hostile_text(canary.name).filter(
            lambda n: n
            and "/" not in n
            and n not in (".", "..")
            # A file name is at most 255 bytes.
            and len(n.encode()) < 200
        ),
        label="job directory name",
    )
    variables = data.draw(
        st.dictionaries(
            st.from_regex(r"CX_[A-Za-z0-9_]{0,8}", fullmatch=True),
            _hostile_text(canary),
            max_size=3,
        ),
        label="environment_variables",
    )
    directory = root / f"{uuid.uuid4().hex[:8]}-{name}"
    config = ClusterConfig(environment_variables=variables)
    venv_info = {"venv1_path": str(environments[0]), "venv2_path": str(environments[1])}

    try:
        script = create_job_script(
            scheduler,
            {"cores": 1, "memory": "1GB", "time": "00:05:00"},
            str(directory),
            config,
            venv_info=venv_info,
        )
    except ValueError as refused:
        # Only SLURM refuses a directory: it is pasted into #SBATCH --output.
        assert scheduler == "slurm", refused
        assert "remote_work_dir" in str(refused)
        event("refused")
        return

    try:
        directory.mkdir()
    except OSError as error:
        # APFS refuses a name holding a code point it does not know yet
        # (EILSEQ); that is the filesystem, not the script.
        assume(error.errno != errno.EILSEQ)
        raise
    with open(directory / "function_data.pkl", "wb") as handle:
        pickle.dump(serialize_function(_report, (sorted(variables),), {}), handle, 4)
    key_file = directory / JOB_RESULT_KEY_NAME
    key_file.write_text(KEY)
    key_file.chmod(0o600)
    # environment_variables travel as the submitter sends them
    # (SchedulerManager): a 0600 file beside the key, never in job.sh.
    secret_file = directory / JOB_SECRET_ENVIRONMENT_NAME
    if variables:
        secret_file.write_text(secret_environment_file(config))
        secret_file.chmod(0o600)
        for variable in variables:
            assert f"{variable}=" not in script, "a secret is exported in job.sh"

    event(f"{scheduler} script run")
    # Started from the sandbox root, not the job directory: the script has to
    # get itself there.
    completed = _run(script, root)

    assert not canary.exists() and not list(
        root.rglob(canary.name)
    ), f"an injected command ran\nscript:\n{script}\nstderr:\n{completed.stderr}"
    assert completed.returncode == 0, completed.stderr
    assert (
        not key_file.exists()
    ), "the key file was left where the function could read it"
    assert not secret_file.exists(), "the environment file was left behind"
    payload = (directory / "result.pkl").read_bytes()
    verify_signed_payload(
        payload, (directory / "result.pkl.hmac").read_text(), KEY, "generated job"
    )
    seen = loads_remote_payload(payload)
    assert os.path.samefile(seen["cwd"], directory)
    assert seen["env"] == variables


# -- the pieces that cannot be quoted ---------------------------------------


@given(data=st.data())
def test_a_module_name_is_loaded_exactly_or_refused(data, sandbox):
    """``module load`` takes the name bare; it must be exactly one word."""
    root, canary = sandbox
    names = data.draw(st.lists(_hostile_text(canary), min_size=1, max_size=3))
    try:
        lines = module_load_lines(ClusterConfig(module_loads=names))
    except ValueError as refused:
        assert "module_loads" in str(refused)
        event("refused")
        return

    event("module lines run")
    log = root / f"module-calls-{uuid.uuid4().hex}"
    # `module` is a shell function on a real cluster; here it records what it
    # was called with, one argument per line, so splitting is visible.
    recorder = f"module() {{ printf '%s\\n' \"$@\" >> {log}; }}"
    completed = _run("\n".join([recorder, *lines]), root)

    assert completed.returncode == 0, completed.stderr
    assert not canary.exists()
    expected = [
        part for name in names if name.strip() for part in ("load", name.strip())
    ]
    recorded = log.read_text().split("\n")[:-1] if log.exists() else []
    assert recorded == expected


def _usable_name(name):
    """The documented rule: a shell identifier that bash neither reserves
    nor overwrites (``validate_env_var_name``)."""
    return bool(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
        and name not in _RESERVED_SHELL_NAMES
        and not name.startswith("BASH_")
    )


@given(
    name=st.one_of(
        st.text(max_size=12),
        st.sampled_from(sorted(_RESERVED_SHELL_NAMES)),
        st.just("BASH_ENV"),
    )
)
def test_an_environment_variable_name_is_an_identifier_or_refused(name):
    try:
        accepted = validate_env_var_name(name)
    except ValueError:
        assert not _usable_name(name)
        return
    assert _usable_name(accepted) and accepted == name


def _assert_sh_sources_exactly(text, names):
    """Source ``text`` in ``sh`` with an empty environment and compare what
    it exported, NUL-separated so any value survives, with ``names``.

    From a file, as the job does: bash 3.2 (macOS /bin/sh) sometimes reads
    nothing from ``. /dev/stdin`` on a pipe, which made this flaky."""
    import tempfile

    if not os.path.exists("/bin/sh"):
        pytest.skip("needs a POSIX /bin/sh to source the environment file")
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "env")
        with open(path, "wb") as handle:
            handle.write(text.encode("utf-8", "surrogateescape"))
        shown = subprocess.run(
            ["/bin/sh", "-c", '. "$0" || exit 9; exec env -0', path],
            env={},
            capture_output=True,
            check=False,
        )
    assert shown.returncode == 0, (text, shown.stderr)
    exported = dict(
        item.split("=", 1)
        for item in shown.stdout.decode("utf-8", "surrogateescape").split("\0")
        if item
    )
    for noise in ("PWD", "SHLVL", "_", "OLDPWD"):  # what sh sets itself
        if noise not in names:
            exported.pop(noise, None)
    assert exported == {k: str(v) for k, v in names.items()}, text


@given(
    names=st.dictionaries(
        st.text(max_size=8), st.text(max_size=8), min_size=1, max_size=3
    )
)
def test_setup_lines_refuse_every_name_that_is_not_an_identifier(names):
    """The name in ``export NAME=`` cannot be quoted, so it is validated.
    The exports go into the 0600 environment file, one per name; the setup
    lines hold only the one line that sources and deletes it."""
    config = ClusterConfig()
    config.environment_variables = names
    usable = all(_usable_name(n) for n in names)
    if usable and not any("\0" in v for v in names.values()):
        lines = environment_setup_lines(config, "/jobs/one")
        assert len(lines) == 1 and JOB_SECRET_ENVIRONMENT_NAME in lines[0]
        # What the job's shell ends up with, not a count of lines: a value
        # holding a newline is one quoted export over two lines (Hypothesis
        # drew {"A": "\n"}), and one holding U+0085 is one line that
        # str.splitlines would break. Every name must come back from a real
        # sh with exactly its value, and nothing else must be set.
        _assert_sh_sources_exactly(secret_environment_file(config), names)
    else:
        with pytest.raises(ValueError):
            environment_setup_lines(config, "/jobs/one")


@pytest.mark.parametrize("setting", ["environment_variables", "plain"])
def test_a_nul_in_a_value_is_refused_by_name_without_showing_the_value(setting):
    """RED before the fix: ``{"A": "x\\0"}`` was written into the export
    line, and the job's shell stopped on a quoting syntax error."""
    config = ClusterConfig()
    if setting == "plain":
        config.plain_environment_variables = ["TOKEN_LIKE=s3cr3t\0tail"]
    else:
        config.environment_variables = {"TOKEN_LIKE": "s3cr3t\0tail"}
    with pytest.raises(ValueError) as refused:
        environment_setup_lines(config, "/jobs/one")
    print(refused.value)
    assert "TOKEN_LIKE" in str(refused.value) and "NUL" in str(refused.value)
    assert "s3cr3t" not in str(refused.value)


SAFE_VALUE = re.compile(r"[A-Za-z0-9._:/=+,@%-]+")


@given(
    data=st.data(),
    field=st.sampled_from(["partition", "memory", "time", "cores", "job_name", "dir"]),
)
def test_every_slurm_directive_is_one_option_and_one_safe_value(data, field, sandbox):
    root, canary = sandbox
    value = data.draw(_hostile_text(canary).filter(bool))
    job_config = {"cores": 1, "memory": "1GB", "time": "00:05:00"}
    directory, job_name = "/scratch/job_1", "clustrix"
    if field == "dir":
        directory = value
    elif field == "job_name":
        job_name = value
    else:
        job_config[field] = value
    venv_info = {"venv1_path": "/e/venv1", "venv2_path": "/e/venv2"}

    try:
        script = create_job_script(
            "slurm", job_config, directory, ClusterConfig(), job_name, venv_info
        )
    except ValueError:
        event("refused")
        return
    event("accepted")

    directives = [line for line in script.split("\n") if line.startswith("#SBATCH")]
    assert len(directives) == 6 + bool(job_config.get("partition")), script
    for line in directives:
        option, _, given_value = line[len("#SBATCH ") :].partition("=")
        assert re.fullmatch(r"--[a-z-]+", option), line
        assert SAFE_VALUE.fullmatch(given_value), line


@given(value=st.text(max_size=16))
def test_validate_shell_fragment_accepts_only_the_allowlist(value):
    try:
        accepted = validate_shell_fragment("setting", value)
    except ValueError as refused:
        assert "setting" in str(refused)
        assert not SAFE_VALUE.fullmatch(value)
        return
    assert accepted == value and SAFE_VALUE.fullmatch(value)
