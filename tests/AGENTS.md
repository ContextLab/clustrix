# tests/ — TEST SUITES

Two suites with different cost profiles, plus root-level modules from before the split.

## STRUCTURE

```
tests/
├── unit/            # fast, no credentials; what CI runs plus root modules
├── real_world/      # need real clusters/credentials (see real_world/AGENTS.md); test_local_sshd_slurm.py runs against a local sshd + single-node SLURM (scripts/setup_local_slurm.sh)
├── comprehensive/   # edge cases, performance benchmarks, failure recovery (real, not mocked)
├── infrastructure/  # Docker-based local SSH/SLURM test servers
├── reference_workflows/  # end-to-end workflow snapshots
└── test_*.py        # root modules from before the split; some have _real twins
```

## CONVENTIONS

- **Mocking policy** — CLAUDE.md states it once and that statement governs. Condensed:
  1. Real first: a capability is not working until it has run against the real thing.
  2. A mock is a cost-control measure after a real call verified the contract, never a correctness argument.
  3. A mock may never be a fallback; if the real thing is unavailable the test fails.
  4. Production code must never know it is being tested.
  5. Never weaken a test to make it pass.
  No test module uses `unittest.mock` (issue #117); the one file the pattern below matches is
  `tests/unit/test_no_mocks_in_shipped_code.py`, which names what it scans for. Recount before quoting:
  `grep -lE "unittest\.mock|Mock\(|MagicMock\(|@patch" $(find tests -name "test_*.py") | wc -l`
- `pytest --strict-markers` — every marker must be registered in pyproject.toml (4 are); `cluster_network` is registered by `tests/conftest.py` instead, because it must exist in runs that exclude the suite that uses it.
- `pyproject.toml [tool.pytest.ini_options]` is the ONLY pytest config — never add pytest.ini/tox.ini/setup.cfg (#130). Enforced by `tests/unit/test_pytest_config.py`.
- Coverage floor `fail_under = 66` (measured 68%); raise it only as coverage actually rises (#115).
- `tests/conftest.py` provides shared fixtures; `tests/ssh_server.py` is an in-process SSH server for tests that need a real protocol exchange. Its `max_sessions` refuses channel opens past that many per connection as sshd's `MaxSessions` does; `exec_reply_delay` holds each request reply, making the reply-before-command ordering testable.
- A test that runs a job over `tests/ssh_server.py` builds the job's environment for real (uv, a managed CPython, PyPI), so those tests need the network and fail without it. The session fixture `cluster_tools` (`tests/conftest.py`) runs the uv and CPython downloads once and links that `tools/` directory into each test's `remote_work_dir`; pass the work directory through it. `tests/unit/test_isolated_environment.py` is the module that runs the bootstrap from an empty directory.
- A job script is generated only with a `venv_info` argument (the environment it runs in; never a configuration field); a test that calls `create_job_script` directly passes one with `venv1_path` / `venv2_path`.
- Config trust: `tests/unit/test_config_trust_scenarios.py` runs each untrusted-file scenario as a real process and checks a second, fresh process. A unique sentinel per restricted setting is the oracle, and the oracle never reads clustrix's own provenance labels. A scenario still waiting on a migration step of the config-trust plan is `xfail(strict=True)` naming that step; remove the mark in the commit that fixes it.
- Root `test_x.py` + `test_x_real.py` pairs are historical: neither uses mocks any more. Add a new case to whichever already covers the behaviour; do not start a third file.

## ANTI-PATTERNS

- Never weaken or delete a failing test to go green — fix the code, or rewrite the assertion with a stated reason.
- Never introduce a new marker without registering it in pyproject.
- Never commit credentials, hosts, or usernames — tests read them from env (`CLUSTRIX_TEST_*`, `HF_TOKEN`).
