# clustrix/ — THE PACKAGE

Flat layout, no subpackages. `__init__.__all__` is the public API; everything else is internal.

## MODULE GROUPS

| Group | Modules | Notes |
|-|-|-|
| Entry | `decorator.py`, `async_executor_simple.py` | `@cluster`; one shared async executor per process |
| Loop division | `parallelize.py`, `loop_workers.py` | `plan`/`explain`/`run`; local workers are plain subprocesses, not `multiprocessing`. The only loop analyser |
| Execution | `executor_core.py`, `executor_connections.py`, `executor_schedulers.py`, `executor_scheduler_status.py`, `hf_jobs.py`, `work_root.py` | `executor.py` is a compat shim — edit the split modules, not the shim. A local job is refused here: local runs never reach `ClusterExecutor`. `work_root.py` decides whether `remote_work_dir` is private (see CONVENTIONS) |
| Config | `config.py`, `profile_manager.py` | `SUPPORTED_CLUSTER_TYPES` is the single backend list; no ClusterType enum |
| Auth/credentials | `auth_fallbacks.py`, `credential_manager.py`, `credential_release.py`, `cli_credentials.py` | Credential priority: an environment variable overrides the same name in `.env`; `.env` supplies the rest; GitHub Actions last. `.env` values are single-quoted and read literally. Every stored SSH secret is released through `credential_release.release_credential` |
| SSH | `ssh_security.py`, `ssh_utils.py` | Host-key policy lives ONLY in `ssh_security.configure_host_key_policy` |
| Notebook | `notebook_magic.py`, `notebook_magic_core.py`, `notebook_magic_fallback.py`, `modern_notebook_widget.py`, `widget_style.py`, `widget_controls.py` | One widget (`ModernClustrixWidget`); `notebook_magic.py` re-exports core; fallback provides no-IPython stubs |
| Data | `auto_stage.py`, `staging.py` | `auto_stage` = input files found and staged on ssh/slurm; `staging` = declared `data_package` objects |
| Misc | `utils.py` (serialization, two-venv commands, env setup, dependency detection), `filesystem.py` (read-only `cluster_*`), `cli.py` | `cli.py` is the `clustrix` entry point (`pyproject [project.scripts]`) |

## CONVENTIONS

- Serialization pairs come in symmetric dill/cloudpickle twins (`serialize_function`/`deserialize_function`, `serialize_result`/`deserialize_result`). Change one side → change both.
- Every remote result is HMAC-SHA256 verified before unpickling; the per-job key arrives as a 0600 file, never baked into world-readable `job.sh`; the job script reads it into an unexported shell variable and deletes it before anything the user wrote runs (`utils.result_key_capture_line`), and only stage 3 is handed it, on descriptor 3, after the function's process has exited. On HF the function runs in a child of the bootstrap, which holds the key (`hf_jobs._function_runner_source`).
- The work root (S4): `ConnectionManager.verified_work_root` — the only way jobs and the `auto_stage` store find `remote_work_dir` — runs `work_root.facts_script` (one round trip: `umask 077` mkdir, `cd -P`/`pwd -P`, then nonce-framed `ls -ldn`, fs type, `getfacl`, `nfs4_getfacl`, macOS `ls -le`, `id`, `getent` for the dir and every ancestor) and decides locally in `work_root.judge`, a pure function tested on text captured from Discovery (DartFS NFSv4) and tensor (XFS) in `tests/unit/test_work_root_policy.py`. Group write is trusted only for the account's private group (primary gid, named as the account, no `getent` member), for a uid-0 directory's group that is not gid 0 and that the account is not in, and for an NFSv4 named group (`g`) the account is not in that is not broad (`work_root.BROAD_PRINCIPALS`), unmapped or a SID, and that `getent` resolves wherever it resolves any ACL group; a POSIX named group only if private; below an ancestor only its owner can search (and whose ACL was read), ancestors' group write is excused (never other write, never the work dir itself). On NFSv4 the NFSv4 ACL replaces the mode bits; on any NFS (`stat -f` or `df -T`; disagreement or unreadable df = `nfs?`) `getfacl` can refuse but never trust or make a barrier, and on any NFS an unread NFSv4 ACL is unread (and no barrier) whatever `ls` shows. A principal with a `DOMAIN\`/`@DOMAIN` is never "you", and a bare one only on an exact, case-sensitive match (case folding and stripping are used only to refuse). Rule of thumb: an unread or ambiguous fact may only refuse or warn. macOS ACLs (`ls -le`) are judged, sticky ancestors included. Unparseable facts refuse; an unreadable ACL warns and is trusted. Refusal is `work_root.WorkRootRefused`, reason first. Docs: `docs/source/execution_model.rst` (work-root-check).
- Two-venv execution: VENV1 (only dill/cloudpickle) moves bytes and signs the result; VENV2 runs the function and is the only place user objects exist. Both are built by clustrix (`utils.environment_build_script`: uv and a managed CPython under `<remote_work_dir>/tools/`; nothing installed on the host is used), content-keyed under `<remote_work_dir>/envs/` and reused. Commands generated in `utils.py`; round-trip tests in `tests/unit/test_two_venv_execution.py`.
- Removed config settings raise `ValueError` naming the replacement (`config._removed_setting_reason`) — never silently ignore a stale key.
- Extensive rationale comments with issue refs (#109–#159) are the house style. Keep them current when you change the code they explain.

## ANTI-PATTERNS

Root ANTI-PATTERNS apply in full — the two most likely to bite here: host-key policy only via `ssh_security.configure_host_key_policy`, and dill/cloudpickle only (never stdlib `pickle`) for function/result payloads. Module-local additions:

- No new module may read `cluster_type` as an enum — it is a plain `str`, validated against `SUPPORTED_CLUSTER_TYPES`.
- No test-awareness in production code (checking whether an object is a test double, env sniffing for pytest).
- No UI side effects at import time — widget display is opt-in (`%%remote`, `display_modern_widget()`, or `CLUSTRIX_AUTO_WIDGET=1`).
- No second loop analyser and no second widget.

## MECHANISM NOTES

Moved here from `CLAUDE.md`, which keeps the rules and points at this section. Each detail below exists because a silently wrong answer happened without it.

### Loop division (`parallelize.py`, `loop_workers.py`)

- `plan(func)` classifies every name the loop body touches as private to an iteration, read-only, or a write-only *collector* (`acc.append(x)`, `acc[k] = v`, `acc += v`, `acc = acc + v`, any discarded-result method call). The body never writes a collector: it logs each write, and `post` replays the log in iteration order — no associativity assumption, bit-identical float sums.
- **Refused, with line and reason:** a value carried between iterations, `break`, `return` in the loop, a value used after the loop, a change to anything the function did not create, **any** direct use of the global RNG (seeding included; `random`, `numpy.random`, and torch's `rand`/`randn`/`randint`/`manual_seed`/... without `generator=`, `parallelize._TORCH_RNG_CALLS`), a function defined before the loop that reads a variable assigned later.
- **Not analysed at all** (only means what it does in one piece): a `global`/`nonlocal` statement; a function wrapped by another decorator (`plan` never calls `inspect.unwrap` — the wrapper's code would be skipped); code that is not what its source compiles to alone (`_compiles_to`: file edited after import, `super()`, class-private names).
- **Run-time checks** stand behind the static analysis (which can prove a loop unsafe, never safe): anything the body reads (values, items, a generator before it is listed) reaching an object a collector can reach; a read-only value or loop item changed by a chunk; the global `random`/NumPy state or torch's CPU generator moved (`__cx_torch_rng`; NumPy and torch are imported first when installed, and CUDA generators are not read); a logged record that changed before the chunk ended (`__cx_seal`); a NumPy view of an array the loop was handed, or of another collected array; a collected value that cannot be copied; a closure made in the loop and kept. A failed check runs `rest` once, in order, on the environment `pre` produced (never `pre` twice).
- Items are listed before dividing only for containers and iterators that merely walk containers (the generated `__cx_lazy` helper; generated helpers are prefixed by `parallelize._P`). A generator, `map`, a file or any other iterator runs in order, unlisted, because listing it would run the producer before the first iteration.
- A collector write inside `try`/`with` is postponed only if it cannot raise (`_may_be_deferred`/`_conditional_kind`): `acc.append(v)`/`acc.appendleft(v)` (`_APPENDING_METHODS`) on an exact `list` or `deque`, and `acc[k] = v` on an exact `dict`, its key hashed when the write is logged. The type is checked before any chunk runs (`__cx_kinds`); another type runs the loop in order. `extend`, `add`, `update`, `insert`, `acc[k] += v` and `total += v` there are refused.
- Module-level data the body names is fingerprinted and keeps its identity. The log never copies an object that existed before the loop: `__cx_dump` writes it as a path (variable or item, then list/tuple index, dict-value position, attribute) and `__cx_load` in `post` puts the original back.
- A `map_chunks` backend that cannot pickle raises `parallelize.CannotShip`.
- Locally, `cores` is the worker count (`-1`: every CPU this process may use; `SLURM_CPUS_PER_TASK` before the affinity mask). `ClusterConfig.default_cores` defaults to `config._CoresNotGiven(4)`, an `int` subclass that `config.default_cores_were_given` tells apart from a 4 somebody wrote; `config_document`/`strip_secret_fields` leave the unset one out of saved files. Each worker gets `CPUs // workers` BLAS/OpenMP threads (`loop_workers._threads_per_worker`, GPU pools included; a variable the user set is left alone). `cluster_type="local"` with a `cluster_host` raises.
- GPUs locally: `loop_workers.gpu_pool`; on ssh: `job_config["cuda_visible_devices"]`. Device ids come from `nvidia-smi` narrowed by the caller's `CUDA_VISIBLE_DEVICES` (`utils.usable_gpu_devices`), so `gpu_device_groups` takes ids, not a count. With no `gpus`, `utils.one_gpu_per_worker` assigns devices in turn (shared when workers outnumber GPUs), logged at INFO; no `nvidia-smi` or `CUDA_VISIBLE_DEVICES=""` sets nothing; the listing is asked once per process (`utils._GPU_LISTING`). An undivided function, and `gpus=0`, are left alone.
- On `ssh`/`slurm`, the code around the loop runs as its own job unless it only unpacks arguments or returns what was collected (`ParallelPlan.pre_is_cheap`/`post_is_cheap`).

### Environment build (`utils.py`)

- `utils.environment_build_script` emits one bash script: it downloads uv (`UV_VERSION`, SHA-256 checked against `UV_ARCHIVES`) into `<remote_work_dir>/tools/`, has uv download a managed CPython of the caller's minor version (`UV_PYTHON_PREFERENCE=only-managed`, `UV_NO_CONFIG=1`, cache and Pythons under `tools/`), and builds `venv1_serialization` and `venv2_execution` under `<remote_work_dir>/envs/<key>/`, behind `.lock`, marked `.clustrix_ready` last.
- If the host cannot download uv, the script prints `clustrix-uv-needed <archive>` and exits 75; `setup_two_venv_environment` then downloads, verifies and uploads it over SFTP (`fetch_uv_archive`).
- A pin that cannot be installed is skipped and logged by name (whole set first, then one at a time with `--no-deps`; uv's error text is never parsed). `refuse_uninstallable_imports` refuses the job only when its own code imports the package (`imported_distributions` in the payload).

### Input staging (`auto_stage.py`)

- Finds the paths a call names: path-like values among the arguments at any depth; string constants in the function, in the project functions it calls, and in the globals they read. Keeps those that exist locally.
- A path already on the cluster at the same absolute path with the same data (names, sizes and SHA-256 on both sides; above `_HASH_LIMIT_BYTES`, 256 MB, names, sizes and the SHA-256 of up to 64 sampled 1 MB blocks — both ends of each file plus random offsets, `_choose_samples` — which finds a different version but not a small edit) is used in place. A difference raises `StagingError` unless `auto_stage_on_mismatch="use_cluster"`, which runs on the cluster's copy with a warning.
- Otherwise the input is uploaded once over SSH into a content-addressed store under `<remote_work_dir>/data/` and linked into each job directory at the relative path the code uses; an absolute path passed as an argument is rewritten.
- **Limits:** a path found in *code* must be inside the project (git top level, else cwd; the home directory, its ancestors and `/` are never a project) after resolving symlinks; a path passed as an *argument* may be anywhere; credentials are refused; nothing the cluster reports can widen that; above `auto_stage_max_bytes` (1 GB) the call stops and lists sizes. A path computed at run time (`os.path.join(root, f"{x}.csv")`, a glob, a path read from a config file) is not seen — pass it as an argument, list it in `@cluster(data=[...])`, or declare it with `staging.data_package`.
