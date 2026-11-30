# Red-team pass, November 2026 (#126)

Scope: sections 1-5 of issue #126, against `dev` at `7d3ff16`
(2026-11-28; sections 5 and F5, F6 against `ccd4b17`, 2026-11-29), on branch `chore/redteam-ci`. Section 6 (cost safety) has no
subject left: `tests/integration/` and the billable tests were deleted.

Method: property-based tests with Hypothesis (generated inputs, real
execution), the two scanners `bandit` 1.9.4 and `pip-audit` 2.10.1, and
reading the code at every place a scanner or a test pointed to. Each test
named below runs in the ordinary unit suite; CI runs them with
`HYPOTHESIS_PROFILE=ci` (derandomized, 100 examples for the in-process
properties). `HYPOTHESIS_PROFILE=explore` runs 2,000 examples.

Every finding below names the test that pins its fix, or is listed as open.

## Findings

| # | Where | What | Status |
|-|-|-|-|
| F1 | `clustrix/utils.py`, `verify_signed_payload` | A result or error tag holding a non-ASCII character made `hmac.compare_digest` raise `TypeError` instead of `PayloadAuthenticationError`. Nothing was unpickled, but the refusal reached the caller as a different exception. | Fixed (test: `test_every_wrong_tag_is_refused_with_the_authentication_error`) |
| F2 | `clustrix/config.py`, `validate_cluster_type` | `cluster_type: []` (or a mapping) in any configuration file raised `TypeError: unhashable type` instead of the `ValueError` every other bad value gets. | Fixed (test: `tests/unit/test_property_config_sources.py`) |
| F3 | `pyproject.toml`, dev extra | pip-audit: black 26.3.1, CVE-2026-114134 / GHSA-cg8m-r9f2-5wm2 (the black GitHub Action, which this project does not use). | Fixed, pinned 26.10.1; formats all 207 files identically |
| F4 | `pyproject.toml`, `[build-system]` | pip-audit against the local environment: setuptools 78.1.0, CVE-2025-47273, CVE-2026-59890 (MANIFEST.in exclusions matched without Unicode normalization), GHSA-xmj3-9gf7-h52w. The build floor was `setuptools>=64`. | Fixed, floor `>=84.1.0` |
| F5 | `clustrix/ssh_utils.py`, `generate_ssh_key` | A non-empty `passphrase` was passed to `ssh-keygen` as `-N <passphrase>`, so it was in the process's argument list while `ssh-keygen` ran. No caller in `clustrix/` passed one: both calls (`generate_ssh_key_pair` and `setup_ssh_keys`) left it empty. | Fixed, the parameter removed (test: `test_a_passphrase_cannot_be_given`) |
| F6 | `clustrix/executor_scheduler_status.py`, `condense_error_log` | A failed job's message quotes bash's kill report cut at 300 characters. A deep enough job directory cut away `Killed` and half of the `-c "<the job program, N lines>"` note. Found when the long `popen-gwN` path under pytest-xdist pushed the line over the width. Not a security finding: it made a stopped job's message lose its cause. | Fixed (test: `test_a_long_kill_report_is_cut_before_the_fold_not_through_it`) |

No finding was a command injection or a way to have a forged payload
unpickled.

## 1. The remote-to-local trust boundary

**Attacked.** Every place a job's output is read back: `result.pkl` and
`error.pkl` with their `.hmac` tags (SSH and SLURM), and the result block
in a HuggingFace Job's log.

**How.** `tests/unit/test_property_result_authentication.py` generates
payloads, keys and wrong tags: truncated, extended, one character changed
(any Unicode character), upper-cased, the tag of other bytes, the tag under
another key, arbitrary text, empty; and tampered payloads (a bit flipped,
truncated, extended, replaced) under the genuine tag. Each is checked at:

- `verify_signed_payload`, the one check behind every SSH/SLURM read;
- `SchedulerStatusManager.extract_original_exception`, the whole
  read-verify-load path for `error.pkl`, over a real SSH connection to the
  in-process server (`tests/ssh_server.py`);
- `ClusterExecutor._verify_result_signature`, which reads `result.pkl`'s tag
  with `cat` over the same connection;
- `HFJobsManager._decode_between`, which verifies and loads the HF block.

Every refused payload is a pickle whose loading creates a marker directory;
the tests assert the directory never appears. Positive controls check that
a genuine tag (with or without a trailing newline) is accepted and loads.

**Found.** F1.

**Covered elsewhere, not repeated here.** Unsigned and badly signed
`error.pkl` (`tests/unit/test_result_authentication.py`); the signing key
unreachable from the function (`test_the_function_can_reach_the_key_by_no_route`,
from #177 R1, commit `9c7ade0`); results over `max_result_bytes`, including
an endless `/dev/zero` link, refused while read
(`tests/unit/test_result_size_is_bounded.py`, commits `59ad1e6`, `cfb8d93`,
`e5d571d`).

**Not tested.**
- Replay of a job's *own* result: the key is per job, so a result from
  another job is refused (section 5), but the tag covers only the bytes,
  so two `result.pkl` files signed with the same job's key cannot be told
  apart. Only a holder of that key can make the second one.
- The issue's "restricted unpickler" item has no subject: clustrix does not
  restrict unpickling. `loads_remote_payload` is dill's unpickler with one
  class-resolution change; its safety rests entirely on the HMAC check
  happening first.
- Whether a compromised remote host can do harm: it runs the function and
  holds the key during stage 3, so it can sign anything. The HMAC bounds
  trust to whoever can write the job directory.

## 2. Injection into generated remote scripts

**Attacked.** The SSH and SLURM job scripts (`create_job_script`), the
`module load` lines, `export` lines, and `#SBATCH` directives. The
Kubernetes and cloud generators named in the issue no longer exist.

**How.** `tests/unit/test_property_job_scripts.py` draws job directory
names, environment variable names and values, module names, partitions,
memory, time and job names from arbitrary text with shell syntax spliced
in: `$(...)`, backticks, single and double quotes, `;`, `&&`, `|`,
newlines, `\r`, tabs, `$IFS`, `${HOME}`, globs, `#`, `!`,
` --wrap='...'`. Each value must either be refused with `ValueError`
naming the setting, or the script must be run and do exactly what was
asked:

- the whole script, run by real `bash` through two real virtualenvs, with a
  real serialized function that returns the working directory and
  environment it saw. The result must verify against the job's key, the
  key file must be gone, the directory and variables must be exactly the
  ones asked for, and a canary file every injected command would create
  must not exist anywhere under the sandbox;
- `module_load_lines` run against a `module` shell function that records
  its arguments one per line: each module must arrive as exactly `load`
  and its name;
- SLURM directives, which no shell reads: every `#SBATCH` line must be one
  option and one value from the allowlist `[A-Za-z0-9._:/=+,@%-]`.

**Found.** Nothing. Quoting held for every generated value; every value
the allowlist refused was refused by name.

**Checked by reading.** `ssh-copy-id` receives the destination as one
argument, `user@host`. A user name beginning with `-o` turns that argument
into an option; run against `/usr/bin/ssh-copy-id` on macOS, the result is
a usage error with no host left to connect to, and no `ProxyCommand` ran.
Only macOS's `ssh-copy-id` was tried.

**Not tested.** `pre_execution_commands` and `venv_post_install_commands`
are shell commands by design and are not quoted; only a trusted source may
set them (section 4). The environment build script
(`environment_build_script`) and the HuggingFace job command line were not
part of these properties. `tests/unit/test_script_injection.py` and
`tests/unit/test_filesystem_injection.py` hold the hand-written cases for
those and for the `cluster_*` filesystem helpers.

## 3. Serialization and function capture

**Attacked.** Loop division (`parallelize.plan` / `run`), the code path that
rewrites and re-executes the user's function.

**How.** `tests/unit/test_property_parallelize.py` generates functions with
one top-level loop from independent pieces (temporaries, branches, `try`,
lambdas, a module-level helper) and dependent ones (a value carried to the
next iteration, `break`, `return` in the loop, a read of the collector, a
write to an argument, a value used after the loop), with every collector
write `plan` knows over lists, dicts, sets, ints, floats and strings,
iterating lists, ranges, `iter()`, `reversed()` and generators. `plan` and
`explain` must never raise; a divided run must return exactly what a
direct call returns (the value, or the same exception type and message)
and leave the arguments the same. Chunks run on unpickled copies in this
process, and in real `loop_workers` subprocesses.

**Found.** Nothing in 2,000 examples.

**Not tested.** The issue's other function-capture cases (closures over
mutable state, generators, coroutines, nested decorators, C extensions,
unpicklable members, deeply recursive or cyclic arguments) were not
generated in this pass. `utils.py`'s `eval(range_part)` and the Kubernetes
`exec` reconstruction are gone (`grep -n "eval(" clustrix/utils.py` is
empty).

## 4. Credential handling and trusted settings

**Attacked.** Configuration content from sources the user did not choose:
`./clustrix.yml` in the working directory, a redirected config directory,
a profile store with no provenance record, and an `https://` URL.

**How.** `tests/unit/test_property_config_sources.py` generates mappings:
any keys and values, and documents setting the trusted-only settings
(`HF_`, `CLUSTER_` and `WORK_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`)
plus `ssh_host_key_policy: auto_add` and `hf_image`, with or without a
host, with or without a `config_sources` record naming any source. They
travel through `ClusterConfig.from_file_content`, through YAML and JSON
files read back by `parse_config_file`, through the real search of the
standard locations finding `./clustrix.yml`, and through `load_config` over
real HTTPS from a server on 127.0.0.1. Properties: any mapping is a
`ClusterConfig` or a `ValueError`; from an untrusted source every
trusted-only setting is at its default, the config is not trusted,
`host_key_policy_name` is `reject`, and a URL also loses
`URL_SETTINGS_REMOVED_AT_LOAD`; a `config_sources` record never raises
trust.

**Found.** F2 (a crash, not a trust failure). No generated document from
an untrusted source kept a trusted-only setting.

*Later:* when trust moved to the read (`config.read_settings` removes every
setting in `SETTINGS_ONLY_A_TRUSTED_SOURCE` from an untrusted origin, and a
configuration carries no source), the test was ported: documents go through
`config._canonical` and `ClusterConfig.from_file_content`, the file case is
read back by `read_settings`, and the properties are that every setting in
`SETTINGS_ONLY_A_TRUSTED_SOURCE` is at its default with `host_key_policy_name`
`reject`, and that a `config_sources` record removes what
`config.effective_trust` says and never adds.

**Found by reading.** F5.

**Not tested.** File modes under a hostile umask, beyond the job
directory and key (section 5) and the files the existing
`test_credential_file_permissions.py` and `test_persisted_files_are_private.py`
cover; whether a credential
reaches a log, a traceback or a temporary file; `/proc/<pid>/environ`.
Local configuration files are parsed with `yaml.safe_load`, which accepts
anchors and aliases, while a URL document refuses them
(`_NoAliasesLoader`); the effect of an alias-heavy `./clustrix.yml` was not
measured. The #177 items S2, S3 (credential release) were fixed before this
pass (`e602d99`, `c8c1393`) and were not re-attacked.

## 5. Concurrency, umask, and replay of a result

**Attacked.** The job directory and signing key every SSH and SLURM
submission gets (`SchedulerManager._prepare_job_dir`): whether a
result signed for one job is accepted in another, whether simultaneous
submissions can share a directory or a key, and what modes they get
under a permissive umask.

**How.** In `tests/unit/test_property_result_authentication.py`, over a
real SSH connection to the in-process server, with directories and keys
made by `_prepare_job_dir` itself:

- `test_an_earlier_jobs_signed_result_is_refused_in_a_later_job`: a
  genuinely signed `result.pkl` and its tag, copied from one job into
  the next, is refused by `_verify_result_signature`. The same bytes
  verify in the job that made them.
- `test_concurrent_submissions_get_their_own_private_directory_and_key`:
  sixteen threads submit at once over one connection, under umask 000 in
  the process that serves SFTP and runs `mkdir`. The result is sixteen
  distinct directories at 0700 and sixteen distinct 64-hex-digit keys,
  each in a 0600 file that holds exactly its key.

**Found.** Nothing. By reading:
- The key is `secrets.token_hex(32)`, drawn per submission (`executor_schedulers.py`).
  HuggingFace Jobs draw theirs the same way per submission (`hf_jobs.py`).
- The directory name carries `secrets.token_hex(4)`, and `mkdir -m 700`
  without `-p` fails on a name that already exists rather than sharing it.
- The key file is opened over SFTP and `chmod`ed to 0600 before the key
  is written. For that moment the file exists empty, at the server's
  default mode, but inside a directory no other account can enter.

**Not tested.**
- Thousands of submissions, or file-descriptor and thread growth over a
  long run. (`tests/unit/test_sftp_channel_leak.py` checks that SFTP
  channels do not accumulate over a connection's life.)
- Timeout and cancellation paths under load.
- A remote host whose `mkdir` ignores `-m`.
- The umask on a real cluster: the test sets it in the process that is
  the server.

Results are size-bounded (section 1).

## Scanners

`bandit -c pyproject.toml -r clustrix` and `pip-audit --skip-editable` run
in `fast_ci.yml`'s `security-scan` job and fail it on any finding.

bandit reported 65 findings on `dev` (0 high, 22 medium, 43 low). Twelve
are import-level (B403 pickle/dill imported, B404 subprocess imported);
those two checks are skipped in `[tool.bandit]`, and every use of those
modules is still checked. The other 53 were read at their call sites and
judged false positives; each carries `# nosec <id>` on its line and a
`# bandit <id>: <reason>` comment above it:

| Check | Count | Why it is not a vulnerability |
|-|-|-|
| B601 paramiko `exec_command` | 9 | constant commands, `shlex.quote`d values, or a public key matched against `_PUBLIC_KEY_LINE` |
| B603 subprocess without shell | 10 | argument lists, no shell |
| B607 partial executable path | 4 | `git`, `ssh-keygen`, `nvidia-smi` by name |
| B301 pickle/dill load | 6 | the caller's own payload, bytes whose HMAC verified, or a worker's own pipe from its parent |
| B105/B107 hard-coded password | 8 | UI labels and placeholders, a `None` placeholder, the no-passphrase default (that one went with F5) |
| B101 assert | 6 | type narrowing and internal invariants, not checks on input |
| B102 exec | 2 | `plan()`'s rewrite of the user's own function; a clustrix constant |
| B615 HF download without revision | 2 | each file SHA-256-checked against the package manifest; a manifest parsed as fixed-schema JSON |
| B110/B112 except-pass/continue | 3 | `__del__` at shutdown; an unreadable Colab secret skipped for the next name |
| B108 /tmp | 1 | clustrix 0.1's old default, kept only to recognise and replace it |
| B310 urlopen | 1 | an `https` URL from a constant prefix and an archive name pinned in `UV_ARCHIVES`, digest-checked |
| B506 yaml.load | 1 | the loader is a `yaml.SafeLoader` subclass |

pip-audit, in a fresh virtualenv after `pip install -e ".[dev,test,widget]"`
and with setuptools upgraded as the job does: no known vulnerabilities
after F3 and F4.

## Reproducing

```bash
pip install -e ".[dev]"
HYPOTHESIS_PROFILE=explore pytest tests/unit/test_property_*.py
bandit -c pyproject.toml -r clustrix
pip-audit --skip-editable
```
