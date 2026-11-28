"""Tests for the three-stage remote execution script.

`generate_two_venv_execution_commands` emits bash that embeds three Python
programs as `python -c "..."` arguments. Two classes of bug live here and both
have shipped before:

* the Python does not compile, or compiles but cannot do what it is asked --
  the released version handed a dill-deserialized function to stdlib pickle,
  which cannot serialize a ``__main__`` function by name, so every realistic
  ``@cluster`` call failed;
* the Python is fine but the *shell* mangles it, because a double quote ends
  the argument early.

These tests run the real generator and check both.
"""

import pytest

from clustrix.utils import generate_two_venv_execution_commands


def _stages(*args, **kwargs):
    """Extract the three embedded Python programs from the generated bash."""
    lines = generate_two_venv_execution_commands(*args, **kwargs)
    blocks, current, inside = [], [], False
    for line in lines:
        if line.endswith('python -c "'):
            inside, current = True, []
            continue
        if inside and line == '"':
            blocks.append("\n".join(current))
            inside = False
            continue
        if inside:
            current.append(line)
    return blocks


#: The two environments ``setup_two_venv_environment`` builds for a job.
VENVS = ("/remote/envs/k/venv1_serialization", "/remote/envs/k/venv2_execution")


@pytest.mark.parametrize("args", [VENVS], ids=["virtualenv"])
class TestGeneratedStages:
    def test_there_are_exactly_three_stages(self, args):
        assert len(_stages(*args)) == 3

    def test_every_stage_is_valid_python(self, args):
        for i, block in enumerate(_stages(*args), 1):
            compile(block, f"<stage-{i}>", "exec")

    def test_no_stage_contains_a_double_quote(self, args):
        """A double quote would close the `python -c "` shell argument."""
        for i, block in enumerate(_stages(*args), 1):
            assert '"' not in block, f"stage {i} would break shell embedding"

    def test_handoffs_never_use_stdlib_pickle(self, args):
        """The cross-stage handoffs must go through dill/cloudpickle.

        stdlib pickle serializes a function by qualified name, which cannot be
        resolved in a fresh remote interpreter. This is the exact defect that
        made remote execution fail with "attribute lookup <func> on __main__
        failed".
        """
        for handoff in ("function_deserialized.pkl", "result_raw.pkl", "result.pkl"):
            for block in _stages(*args):
                if handoff not in block:
                    continue
                for line in block.splitlines():
                    if handoff in line or "_ser." in line:
                        continue
                    assert f"pickle.dump({handoff}" not in line

    def test_each_stage_selects_a_rich_serializer(self, args):
        for block in _stages(*args):
            assert "import dill as _ser" in block
            assert "import cloudpickle as _ser" in block

    def test_no_stage_degrades_to_stdlib_pickle(self, args):
        """Falling back to pickle was not a degradation, it was a second bug.

        Every payload these stages exchange is dill bytes, which stdlib pickle
        cannot read, so `_ser = pickle` produced an unrelated failure deep in
        the unpickler instead of naming the missing package (#121).
        """
        for block in _stages(*args):
            assert "_ser = pickle" not in block
            assert "pip install dill" in block

    def test_stages_do_not_clobber_each_other_error_file(self, args):
        """The first failure must survive the cascade it causes.

        Each stage writes its own error_<stage>.pkl unconditionally and only
        claims the shared error.pkl if no earlier stage did. Without this the
        caller is shown "result_raw.pkl not found" instead of the real cause.
        """
        for block in _stages(*args):
            if "except Exception as e:" not in block:
                continue
            assert "if not _os.path.exists('error.pkl'):" in block
            assert "error_venv" in block

    def test_every_stage_names_itself_in_its_error_payload(self, args):
        stages = _stages(*args)
        expected = ["venv1_deserialize", "venv2_execute", "venv1_serialize"]
        for block, name in zip(stages, expected):
            assert f"'stage': '{name}'" in block
            assert f"error_{name}.pkl" in block


class TestWhichEnvironmentRunsWhichStage:
    def test_no_stage_is_run_through_conda(self):
        """Every stage runs in an environment clustrix built; none asks the
        host for a conda."""
        lines = generate_two_venv_execution_commands(*VENVS)
        invocations = [line for line in lines if line.endswith('python -c "')]
        assert len(invocations) == 3
        assert not any("conda" in line for line in lines)

    def test_venv1_runs_stages_one_and_three_and_venv2_runs_the_function(self):
        """Serialization happens in VENV1; only execution happens in VENV2."""
        lines = generate_two_venv_execution_commands(*VENVS)
        activations = [line for line in lines if "bin/activate" in line]
        assert activations == [
            ". /remote/envs/k/venv1_serialization/bin/activate || exit 1",
            ". /remote/envs/k/venv2_execution/bin/activate || exit 1",
            ". /remote/envs/k/venv1_serialization/bin/activate || exit 1",
        ]
        invocations = [line for line in lines if line.endswith('python -c "')]
        assert invocations == [
            'python -c "',
            '/remote/envs/k/venv2_execution/bin/python -c "',
            'python -c "',
        ]

    def test_the_environments_are_deactivated_between_stages(self):
        lines = generate_two_venv_execution_commands(*VENVS)
        assert lines.count("deactivate") == 2

    def test_a_path_with_shell_syntax_in_it_is_quoted(self):
        lines = generate_two_venv_execution_commands("/r/$(id)/v1", "/r/a b/v2")
        text = "\n".join(lines)
        assert ". '/r/$(id)/v1'/bin/activate" in text
        assert "'/r/a b/v2'/bin/python -c " in text


class TestEveryBackendRunsTheSameBody:
    """Remote backends used to each carry their own copy of the job body.

    PBS ended its script with ``python execute_function.py`` -- a file nothing
    in clustrix has ever created, so every PBS job died immediately. SGE
    carried its own copy of the script, which meant it silently missed the
    two-venv path and the result signing as those were fixed on the SLURM
    one. Both backends have since been removed
    (issues #140, #141) for never having been run against real hardware, so
    the invariant is asserted over the two remote backends that remain: only
    the directive header may differ between them.
    """

    SCHEDULERS = ("slurm", "ssh")

    def _script(self, scheduler):
        from clustrix.config import ClusterConfig
        from clustrix.utils import create_job_script

        config = ClusterConfig(cluster_type=scheduler)
        config.venv_info = {"venv1_path": VENVS[0], "venv2_path": VENVS[1]}
        return create_job_script(
            scheduler,
            {"cores": 2, "memory": "8GB", "time": "01:00:00"},
            "/remote/job",
            config,
        )

    @pytest.mark.parametrize("scheduler", SCHEDULERS)
    def test_no_backend_runs_a_file_that_is_never_created(self, scheduler):
        assert "execute_function.py" not in self._script(scheduler)

    @pytest.mark.parametrize("scheduler", SCHEDULERS)
    def test_every_backend_reads_the_function_payload(self, scheduler):
        assert "function_data.pkl" in self._script(scheduler)

    @pytest.mark.parametrize("scheduler", SCHEDULERS)
    def test_every_backend_runs_through_the_two_environments(self, scheduler):
        script = self._script(scheduler)
        assert "VENV1" in script
        assert f". {VENVS[0]}/bin/activate || exit 1" in script
        assert f'{VENVS[1]}/bin/python -c "' in script
        assert "conda" not in script

    @pytest.mark.parametrize("scheduler", SCHEDULERS)
    def test_every_backend_signs_its_result(self, scheduler):
        script = self._script(scheduler)
        assert "result.pkl.hmac" in script
        assert "CLUSTRIX_RESULT_KEY" in script

    def test_the_bodies_are_identical_across_backends(self):
        """Only the directive header should differ between backends.

        The slice starts at the result-key export rather than at the first
        `cd`. The SSH script emits its own `cd <job dir>` before the shared
        block, so the shared block itself begins one line later; comparing
        from the first `cd` would compare SSH's redundant one against SLURM's
        and report a difference that is not in the executed body. Everything
        that actually runs the function -- venv activation, both `python -c`
        programs, the signing step -- is inside the compared region.
        """
        bodies = {}
        for scheduler in self.SCHEDULERS:
            script = self._script(scheduler)
            body = script[script.index("export CLUSTRIX_RESULT_KEY") :]
            bodies[scheduler] = body
        assert bodies["slurm"] == bodies["ssh"]
