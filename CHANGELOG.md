# Changelog

All notable changes to clustrix are recorded here. Dates are the date the work
landed on `master`.

The guiding rule for this file: a capability is only listed as working if it has
been exercised against the real thing. Anything implemented but unproven is
labelled as such and stays labelled until someone runs it for real — and as of
0.2.0, anything that stayed unproven was removed rather than shipped.

## [0.2.0] — 2027-01-01

The first release in which `@cluster` demonstrably runs a function on remote
compute and returns the right answer. Before this, it never had — on any
backend.

Everything listed under "Added" was run against a real `sshd` and a
single-node SLURM installation, or locally; what was not is marked.

### Breaking changes, and what to change

Backends and configuration:

- **Only `local`, `ssh`, `slurm` and `huggingface` remain**
  (`clustrix.config.SUPPORTED_CLUSTER_TYPES`). PBS, SGE, Kubernetes and the
  AWS, GCP, Azure and Lambda Cloud VM providers, the HuggingFace **Spaces**
  provider and the cost monitoring API are removed; see "Removed".
  `cluster_type="huggingface"` (HuggingFace **Jobs**) is unaffected.
- **`cluster_type` defaults to `"local"`.** It was `"slurm"`, which also ran
  on this machine whenever no host was set. A `cluster_host` given without a
  `cluster_type` — to `configure()`, to `ClusterConfig(...)`, or in a
  configuration file — raises `ValueError`: taken as local, the host would be
  ignored and the work would run on the submitting machine. *Migration:* add
  `cluster_type="slurm"` (or `"ssh"`) wherever a host is set without one.
  Files written by `save_to_file` and profiles already name it.
- **`cluster_type="local"` with a `cluster_host` raises `ValueError`**, in
  `configure()` (including `configure(cluster_type="local")` while a host is
  set), `ClusterConfig(...)` and a configuration file. It used to send the
  call through `ClusterExecutor` to `LocalJobManager`, which ran the function
  once, serially, ignoring `cores`; `LocalJobManager` and
  `clustrix/local_executor.py` are deleted and `ClusterExecutor` refuses a
  local job. A notebook widget profile set to local no longer keeps a host
  (the form still shows it). *Migration:* `cluster_host=None` for local, or
  name `ssh`/`slurm`.
- **A `@cluster` call with `cluster_type="ssh"` or `"slurm"` and no
  `cluster_host` raises `ValueError`.** It used to run on this machine and
  report success. A file 0.1 saved with its default `cluster_type: slurm`
  and no host is the exception: it loads as `local` (see below).
  *Migration:* set `cluster_host`, or `configure(cluster_type="local")`.
- **An `SSH_HOST` exported in the shell no longer authorises a host.** The
  host a stored credential names now comes only from the credential file
  (`.env`), and only when the secret it vouches for came from that file too.
  *Migration:* put `SSH_HOST` in the credential file, or name the host from
  a trusted source (`configure()`, `~/.clustrix/config.yml`,
  `load_config(path)`).
- **`<HOST>_PASSWORD` is no longer read** by the key-setup password lookup:
  a suffix template could not tell a host from any other `*_PASSWORD`
  variable (a file naming host `db` received `DB_PASSWORD`). A host name
  outside `[a-z0-9.-]` names no variable. *Migration:*
  `CLUSTRIX_PASSWORD_<HOST>` or `CLUSTER_PASSWORD_<HOST>`.
- **A configuration from an untrusted source loses the settings that choose
  an account or run commands**; see "Security".
- **A `$CLUSTRIX_CONFIG_DIR` is trusted only when `~/.clustrix` lists it.**
  `clustrix trust-config-dir PATH` adds it to
  `~/.clustrix/trusted_config_dirs.json` (`--remove` takes it off); the list
  covers that directory and its `profiles/` subdirectory, and the command
  refuses `/`, `$HOME` and any directory containing `$HOME`. An unlisted one
  still loads, without `cluster_host`, `username`, `cluster_port`,
  `key_file`, `password`, `use_env_password`, `password_env_var`,
  `ssh_host_key_policy` and `hf_image`, one `UserWarning` each naming the
  command. A profile bundle the notebook widget finds outside `~/.clustrix`
  is read the same way. *Migration:* run `clustrix trust-config-dir` on the
  directory you point `CLUSTRIX_CONFIG_DIR` at.
- **Every other untrusted source (a working-directory `clustrix.yml`, a URL
  without `sha256`) no longer sets `cluster_host`, `username`,
  `cluster_port`, `key_file`, the password settings,
  `ssh_host_key_policy` or `hf_image`**; they are removed when the file is
  read, one `UserWarning` each, instead of being kept and refused or ignored
  at use. *Migration:* set them in `clustrix.configure(...)` or
  `~/.clustrix/config.yml`. A file in `~/.clustrix` or a listed directory
  keeps every field. `clustrix trust-config-dir --remove` of a path not on the list exits
  1 and prints the list. Every API taking a path
  (`load_config`, `ClusterConfig.load_from_file`,
  `ProfileManager.import_profile`/`load_from_file`, the widget's `load_url`
  and Load) classifies it one way, so `import_profile("clustrix.yml")` is
  untrusted as the search's read is. The path is expanded and resolved once
  and that one path is checked, read, hashed and classified, so
  `~/.clustrix/config.yml` and its absolute spelling agree. Naming the
  profile store that `ProfileManager` restores by itself gives it the
  restore's source, and a file the widget's Load offers gets the stricter
  of its standard location's source and the found-file answer. For one
  file, no entry point gives a weaker source than another. A file at two
  standard locations (a `./clustrix.yml` symlinked to the profile store)
  gets the stricter of their sources, and a path that cannot be compared
  gets the strictest. One classifier, `config.classify`, now answers for
  every reader, and a named file anywhere inside an unlisted
  `$CLUSTRIX_CONFIG_DIR` is untrusted, not only its `config.yml`. A location
  is judged as spelled and as resolved, the stricter winning, and directories
  are compared by identity, so a symlink or a different-case spelling does
  not make an untrusted file trusted.
  `clustrix trust-config-dir` records each directory's identity
  (`st_dev`, `st_ino`); an entry counts only while its path is still that
  directory with no symlink in it, and `profiles/` only while it is a real
  directory inside the root. Entries written without an identity are
  ignored with a warning to list them again. `local_cache_dir` and `local_work_dir`
  are restricted too.
  One function, `config.read_settings(location, *, found, sha256=None)`,
  now opens every configuration file, profile bundle or store, URL and
  `.env`; callers pass a location, never a source, and
  `ProfileManager.load_from_file` takes `found=` instead of `source=`.
  `parse_config_file` and `config_document_from_url` are gone. An AST
  inventory (`tests/unit/test_one_reader_opens_configuration.py`) fails
  on any new reader of bytes in `clustrix/` until it says what it reads.
  Only `load_config`, `read_config_url` and `ProfileManager.import_profile`
  fetch a URL; a bundle, store or `.env` reader handed one refuses it
  without a request. A malformed file or URL document is reported by
  problem, line and column only: the YAML error used to quote the
  offending line, which could be a password. Reading a file (including
  the widget's check of whether a file is a profile bundle) no longer
  records its host.
  `read_settings` returns one canonical form (a settings mapping, or
  `(profile name, settings)` pairs for a bundle or store) and removes every
  restricted setting from each settings mapping an untrusted origin holds
  -- `cluster_host` included, for `./clustrix.yml`, an unlisted
  `$CLUSTRIX_CONFIG_DIR` and a URL alike -- after translating the old
  setting names (`ssh_port` and the rest), so neither a nested profile, a
  profile named like a setting, nor an old name carries one through.
  `read_config_url` returns only that filtered form. A host dropped there
  is never recorded, so `configure(cluster_host=...)` afterwards is the user
  choosing it. Untrusted files
  are parsed without YAML anchors and aliases; every file is refused for a
  merge key (`<<`), more than 64 levels or 100,000 values (counted while
  composing), a set, tuple, timestamp or binary value, a `profiles`
  mapping beside a setting, or a setting given a value of the wrong type
  in an untrusted file.
- **No configuration carries a record of where it came from, and nothing
  clustrix saves records one.** Since nothing an untrusted source set
  survives the read, the provenance labels are gone: a `ClusterConfig`
  has no source attribute, there is no per-process record of hosts
  untrusted files named, and `config.set_config_source`,
  `get_config_source`, `config_source_is_trusted`,
  `record_discovered_hostname`, `source_that_named_hostname`,
  `host_was_chosen_in_python`, `config_built_from_file`,
  `describe_config_source`, `config_source_for_saved_entry`,
  `CONFIG_SOURCES`, `profile_manager.carry_profile_provenance`,
  `credential_release.derived_provenance` and
  `ssh_security.may_weaken_host_key_checking` are removed.
  `ClusterConfig.from_file_content(mapping, *, origin)` takes no source.
  Saves, exports and the profile store write no `config_sources`,
  `profile_sources` or `settings_checked_at_read` key; one an earlier
  development version wrote is applied when read, by
  `config.effective_trust` alone (what each record removes is combined, and
  a profile's own record can only remove more, never vouch for itself). **Upgrade note:** an existing `~/.clustrix` profile
  store needs `clustrix adopt-profiles` once after upgrading. A profile
  recorded `unrecorded-provenance`, or any profile of a store without
  `store_format: 2`, is withheld -- not loaded, kept in the file, its name
  reserved -- until `clustrix adopt-profiles` (`adopt_profile_store()`)
  confirms it; `remove_profile(name)` discards one. Stores are written with
  `store_format: 2`; the original is kept as
  `profiles.yml.before-store-format-2.bak` (or `.before-adoption.bak`). A stored
  credential that names no host is released to the configuration's own
  `cluster_host` and to no other host; `hf_image`, `cluster_packages` and
  `ssh_host_key_policy: auto_add` are honoured as configured, since an
  untrusted source cannot set them. `ProfileManager.import_profile`
  replaces a same-named profile only when nothing it holds would be lost.
- **`ClusterConfig.venv_info` is removed.** Nothing read it. A saved file
  holding it at `null` still loads; any other value raises `ValueError`, and
  `ClusterConfig(venv_info=...)` raises `TypeError`.
- **`ssh` and `slurm` jobs always run in an environment clustrix builds
  itself, from a Python of the submitting interpreter's minor version that
  it downloads; the settings that chose another are removed.** No Python,
  conda or uv installed on the cluster is looked for or used.
  `conda_env_name`, `python_executable`, `package_manager` and `use_two_venv`
  are no longer `ClusterConfig` fields, and `@cluster(environment=...)` is no
  longer a keyword. `configure(<name>=...)` and a configuration file that
  sets one raise `ValueError`; `ClusterConfig(<name>=...)` raises
  `TypeError`; `@cluster(environment=...)` raises `ValueError` when the
  function is decorated. A file or profile saved earlier, which holds the four
  at their old defaults (`None`, `"python"`, `"pip"`, `True`), still loads,
  and the keys are dropped. *Migration:* remove the setting. To have a
  package on the worker, install it locally or list it in `cluster_packages`.
- **`local_parallel_threshold` is removed.** Nothing read it.
  `ClusterConfig(local_parallel_threshold=...)` raises `TypeError`;
  `configure()` and a file that set it to anything but its old default (1000)
  raise `ValueError`, and a file saved earlier with 1000 still loads.
- **`ClusterConfig.api_key` is removed.** Nothing read it.
  `configure(api_key=...)` and an `api_key` key in a configuration file are
  refused with that explanation; `api_key: null`, which every file 0.1.1
  saved carries, is dropped. *Migration:* delete it.
- **`ssh_port` is no longer a field.** It is accepted as a deprecated alias
  for `cluster_port` and warns. *Migration:* rename it to `cluster_port`.
- **`configure()` validates every keyword, type and range before applying
  any of them.** It used to `setattr` its way through and raise partway, so a
  call that failed had still changed the live configuration.
  `configure(default_cores=0)`, `cluster_port="abc"` and
  `ssh_host_key_policy="yolo"` now raise `ValueError`.
- **`configure(auto_install_deps=...)`** is removed (it installed cloud
  provider dependencies).
- **Values in the credential file (`.env`) are read literally.** `${VAR}` is
  no longer expanded, and values are written single-quoted. *Migration:* if a
  stored value relied on expansion, write the expanded value.
- **`setup.py` is a shim** that reads `pyproject.toml`. The version lives in
  `pyproject.toml`, `clustrix/__init__.py` and `docs/source/conf.py`.

Loop division and local execution:

- **A loop is divided only where you write `@cluster(parallel=True)`.** In 0.1
  every decorated function's loop was a candidate. A function without the mark
  now runs whole, on every backend. *Migration:* add `parallel=True` to
  functions whose loop passes do not depend on one another, after reading the
  rules in the parallel-loops guide.
- **`parallel=True` divides the loop or raises.** A loop that cannot be
  divided raises `clustrix.LoopError` (a `ValueError`) when the function is
  decorated, and a check that fails while it runs raises the same error. It
  is never run in order instead. *Migration:* the message names the line and
  what to change; or leave out `parallel=True`.
- **The `auto_parallel` setting is removed.** `configure(auto_parallel=...)`
  and `ClusterConfig(auto_parallel=...)` raise an error that names
  `parallel=True`. A saved file that holds the setting still loads, and the
  setting is ignored.
- **A divided loop returns the function's own return value.** The old
  protocol is gone: `@cluster` no longer passes `_chunk_range_<var>`,
  `_chunk_index` or `_parallel_<var>` keywords, and never returns a list of
  per-chunk results. *Migration:* delete those parameters and the code that
  merged chunk results; write the loop plainly.
- **`async_submit=True` with `parallel=True` raises on `ssh`, `slurm` and
  `huggingface`.** *Migration:* leave out one of the two. On `local` the two
  work together.
- **`clustrix.loop_analysis` is deleted**, with `detect_loops`,
  `detect_loops_in_function`, `find_parallelizable_loops`, `LoopAnalyzer` and
  `analyze_function_loops`. *Migration:* `clustrix.explain(function)`.
- **`LocalExecutor`, `create_local_executor` and `choose_executor_type` are
  deleted.** *Migration:* `@cluster(cores=N)` with no `cluster_host` divides
  a qualifying loop among `N` worker processes; for anything else use
  `concurrent.futures` or joblib directly.
- **Locally, a divided loop uses every CPU by default.** With neither
  `@cluster(cores=...)` nor a `default_cores` given, a local loop is divided
  among every CPU the process may use (`SLURM_CPUS_PER_TASK`, then the
  affinity mask), not four. A `default_cores` that was set — by
  `configure()`, `ClusterConfig(...)` or a file, a saved `default_cores: 4`
  included — still caps it, except in a file 0.1 saved (see below). `ssh` and `slurm` jobs still ask for 4 cores when
  nothing is given. `save_to_file` no longer writes a `default_cores` nobody
  set. *Migration:* pass `cores=4` or `configure(default_cores=4)` to keep
  four workers.
- **Locally, a divided loop's workers are given GPUs.** When `gpus` is not
  given and `nvidia-smi` lists GPUs this process may use, each worker is
  started with one of them in `CUDA_VISIBLE_DEVICES`, in turn (shared when
  there are more workers than GPUs), and the assignment is logged at INFO.
  With no `nvidia-smi`, or `CUDA_VISIBLE_DEVICES=""`, nothing is set.
  `gpus=N` is unchanged. Workers started for `gpus=N`, or for this, now get
  their share of BLAS/OpenMP threads like any other worker; they used to get
  none. What was run is under `@cluster(gpus=N)` in "Added".
- **`async_submit=True` divides a local loop.** It used to run the function
  once, on a thread, ignoring `cores`; it now returns a handle on the same
  divided run a direct call makes.
- **`auto_gpu_parallel` and `max_gpu_parallel_jobs` have no effect** and
  warn when set; see "Fixed".

Other API:

- **`clustrix.setup_environment` is deleted**, with `utils.is_uv_available`,
  `is_conda_available` and `get_package_manager_command`. It built a list of
  commands, ran none of them and returned the path of an interpreter it had
  not created; nothing called it. *Migration:* none needed.
- **The legacy notebook widget is deleted**: `EnhancedClusterConfigWidget`,
  `DEFAULT_CONFIGS`, `detect_config_files`, `load_config_from_file`,
  `validate_ip_address`, `validate_hostname`, and the modules
  `clustrix.notebook_magic_widget` and `clustrix.notebook_magic_config`.
  *Migration:* `ModernClustrixWidget` (or `%%remote`) for the form,
  `clustrix.config.load_config(path)` to read a file.
- **`display_modern_widget()` is now `clustrix.configurator()`.** The old name
  is removed. *Migration:* call `clustrix.configurator()`.
- **`show_widget()` is removed.** *Migration:* call `clustrix.configurator()`.
- **HuggingFace Jobs install only what the function imports.** They used to
  install every package of the local environment, in every job. `ssh` and
  `slurm` still do by default. A `replicate_local_environment` that was set
  holds on every backend, and a `true` in a file saved by an earlier version
  counts as set. *Migration:* name a package that is not detected in
  `cluster_packages`, or set `configure(replicate_local_environment=True)`;
  remove the setting from an old file to get the new default.
- **`configurator()` returns `None`.** It used
  to return the container, which showed the widget twice when the call ended
  a cell. *Migration:* construct `ModernClustrixWidget()` to keep a handle.
- **`%clustrix status` returns `None`.** It used to return the configuration,
  which a notebook then printed in full under the summary. Its first line is
  now `backend`, the backend in effect, not `cluster_type`.
  *Migration:* `%clustrix config` still returns the configuration.
- **`clustrix.validation` is deleted.** *Migration:* `clustrix status`, or
  `ClusterExecutor(config).connect()`.
- **`clustrix status` exits 1 when the connection fails.** It used to exit 0.
  With no `ssh` or `slurm` host configured it prints where `@cluster` runs a
  function, in the words `%clustrix status` uses (`backend      : local
  (...)`), makes no connection, and exits 0.
- **`clustrix config --api-key` is removed.** It set a field nothing reads
  and put a secret on a command line.
- **`clustrix config --cores 0` is an error** rather than "not given".
- **`clustrix credentials list` no longer shows a `LOCAL` provider.**
- **Ten `@cluster` parameters of the removed backends are gone**:
  `provider`, `instance_type`, `region`, `platform`, `auto_provision`,
  `cluster_name`, `node_count`, `node_type`, `kubernetes_version`,
  `from_scratch`.
- **Importing a cost monitoring function from `clustrix` raises
  `ImportError`**: `cost_tracking_decorator`, `get_cost_monitor`,
  `start_cost_monitoring`, `generate_cost_report`, `get_pricing_info`.

Remote jobs:

- **A failed or timed-out remote environment build raises.** It used to fall
  back silently to an environment containing only the serializers.
- **`replicate_local_environment=False` installs the packages the job was
  detected to need.** It used to install nothing.
- **A SLURM job is named after its function**, not `clustrix`; a piece of a
  divided loop is `<function>.loop`. *Migration:* anything that selects jobs
  with `squeue --name=clustrix` needs another selector, such as `--user`.
- **A result larger than `max_result_bytes` (default 1,000,000,000) is
  refused, not read.** On `ssh` and `slurm` the size of `result.pkl` or
  `error.pkl` is checked before it is downloaded and again while it is read;
  on HuggingFace Jobs the log is held only up to a bound derived from the
  limit, and a result block over it is not decoded. The call raises
  `ResultTooLargeError` (a `RuntimeError`), and on `ssh`/`slurm` the job
  directory is kept. *Migration:* return less, or
  `configure(max_result_bytes=...)`.
- **A `remote_work_dir` that is group- or world-writable, or under an
  ancestor that another account owns or that others can write to without
  the sticky bit, is refused** before a job is submitted. The physical path
  (symbolic links resolved) is checked and used for every job directory and
  the `auto_stage` store; an ACL is read with `getfacl` or `nfs4_getfacl`
  and refused if it lets another account write, and where neither tool
  exists a WARNING names the path and the check goes on. A group-shared
  project directory used as a work directory is refused with it.
  *Migration:* set `remote_work_dir` to a directory of your own, such as
  `/scratch/<you>/clustrix`, or leave the default `~/.clustrix/jobs`.
- **A file 0.1 saved no longer caps local loops or uses `/tmp/clustrix`.**
  A file carrying the removed settings 0.1.1 wrote into every file is read
  as 0.1's: its `default_cores: 4` is read as not given (a local loop uses
  every CPU; `ssh`/`slurm` jobs still ask for 4), its `remote_work_dir:
  /tmp/clustrix` is dropped with a warning so `~/.clustrix/jobs` applies,
  and its `cluster_type: slurm` with no `cluster_host` is dropped so the
  backend is `local`. *Migration:* to keep a work directory, set `remote_work_dir` to one of
  your own.
- **A job that was stopped rather than raising reports in a few lines.** The
  exception is `JobFailedError`, still a `RuntimeError`; the text `Error
  log:` followed by the entire log is gone from the message, and the log is
  the exception's `error_log`. *Migration:* read `error_log` instead of
  parsing the message.

### Added

- **`torch_index`** (`"auto"`, `"cpu"` or `"pypi"`): where a remote environment
  gets torch. `"cpu"` installs the CPU-only build and leaves out the NVIDIA
  packages only torch needs, on `slurm` too. `"auto"`, the default, does so on an
  `ssh` host without an NVIDIA GPU. A `+cu132` version is asked for by its public
  number; if the CPU index does not have it, the build goes on with the packages
  as they are here and says so. The check for a GPU runs after `module_loads` and
  cannot hang the build.

- **A remote call says at once that it was received.** A `@cluster` call on
  `ssh`, `slurm` or `huggingface` prints a line before anything is packed or
  sent, then the job id (with a link on HuggingFace), and when the job waits,
  runs and finishes; `async_submit=True` too. In a notebook it is ordinary
  output, elsewhere standard error. `configure(show_progress=False)` turns it
  off.
- **Resuming an ssh, slurm or HuggingFace job whose result was never
  delivered** (#183). Each single-job call has a call key (`clustrix.job_records`:
  SHA-256 over the function, arguments, staged inputs, files named in the
  new `@cluster(inputs=[...])`, the project modules it reaches, target,
  the resources that can change a result, the environment and the job's
  settings; `docs/source/resuming_jobs.rst` lists exactly what; an
  HMAC under a per-machine secret, so keys are per machine) and a
  0600 job record in `~/.clustrix/jobs/<key>.json`, written before
  submission. A later identical call takes the job back -- a finished one's
  result is downloaded and HMAC-verified with the recorded key, a running
  one is waited for -- instead of submitting it again, but only once the
  client that owns it (named in the record) has ended; `clustrix.jobs()`
  lists the records and `clustrix.resume(key)` collects one. Run against
  the local SLURM and sshd test host with the client killed by SIGKILL
  (`tests/real_world/test_resume_jobs_real.py`). Each piece of a divided
  loop has its own key, so after an interruption a re-run submits only the
  missing pieces. `@cluster(reuse_results=True)` (opt-in) reuses an
  already delivered result until the call or an `inputs=[...]` file
  changes. `clustrix.status(key)`, `clustrix.jobs(live=True)`,
  `AsyncJobResult.status()` and `clustrix jobs [--live]` /
  `clustrix status KEY` show what a recorded job is doing now
  (queued/running/completed/failed/cancelled/unknown; "3 of 8 done" for a
  divided loop). They ask the scheduler without waiting, and never download a
  result or show its key. `clustrix.cancel(key)` / `clustrix cancel KEY`
  stop a recorded job or every piece of a loop. Keys may be given by their
  first 8+ characters. Not on Windows: no record is written or read there
  (clustrix cannot verify a file is the user's alone), so calls run and
  return but cannot be resumed, reused or looked up by key; clustrix says
  so once where a record is asked for.
  `AsyncJobResult.cancel()` now stops the remote job (it returned False and
  the SLURM job ran on). Ctrl-C in `get_result()`, or while Python waits for
  outstanding async jobs at exit, cancels them, and the wait at exit is
  announced. `AsyncJobResult.scheduler_job_id` and `.key` are exposed.
  **Changed:** `get_result()` raises the job's own exception type, as a
  waiting call does, instead of a RuntimeError wrapping it.
  A result over `max_result_bytes` names its kept directory and the key that
  `clustrix.resume` collects it with; a job directory keeps the result once
  (`result_raw.pkl` is moved, not copied). Files a job wrote are named in a
  warning before `cleanup_on_success` removes them, and a failed job's
  exception carries the last lines it printed. HuggingFace Jobs keep the
  same records, status, cancel and resume (run on real `cpu-basic` jobs,
  `tests/real_world/test_hf_job_records_real.py`). Resuming on another
  machine needs a private copy of the record, which alone holds the
  result key; without one `resume` raises `LookupError` saying so. The
  user guide is `docs/source/resuming_jobs.rst`, with tutorial 8.
  `get_environment_info()` reads `importlib.metadata`, so a pip-less venv
  lists its packages. A HuggingFace job waiting for hardware (stage
  `SCHEDULING`) reports `queued`; it reported `unknown`. SIGTERM while
  Python waits at exit for async jobs cancels them, as Ctrl-C does (one
  HF job was left billing that way). When one piece of a divided ssh or
  slurm loop fails with any `TimeoutError` -- the environment build's
  `venv_setup_timeout`, a socket timeout, or one the function raised --
  the loop's other queued or running pieces are cancelled, as for any
  other failure; they were all left running. Only `job_wait_timeout`
  (now `JobWaitTimeout`, a `TimeoutError`) leaves them, as it leaves a
  single job. A HuggingFace record whose job id, payload repo or payload
  path is not one clustrix writes is refused, so a tampered record cannot
  have cleanup delete another file in a repo the token can write. The
  key cannot see what the function reads that no argument or `inputs`
  entry names.
- **Loading a configuration from an `https://` URL**:
  `clustrix.config.load_config(url)`, `ProfileManager.import_profile(url)`
  and `ModernClustrixWidget.load_url(url)`, with
  `ModernClustrixWidget.apply()` to press Apply from code. Only https,
  10 s in all, 256 KB at most, YAML without anchors or aliases. A URL
  configuration is untrusted (source `url`): the settings only a trusted
  source may set, plus `ssh_host_key_policy` and `hf_image`, are removed
  when it is read, and no credential is offered to the host it names.
  With `sha256=` the fetched bytes must have that digest, and the
  configuration is then trusted as `configure()` is. At most five redirects,
  followed by clustrix, https only. Tested against a real HTTPS server on
  127.0.0.1.
- **`@cluster(parallel=True)` divides a loop.** With it you say that no pass
  of the function's loop depends on another pass. The first top-level `for`
  loop, or else the first comprehension, is divided among `cores` worker
  processes locally (`cores=-1`, or no `cores` and no `default_cores`, uses
  every CPU available to the process), or into one job per piece, at most
  `max_parallel_jobs`, on the other backends. What the passes collect
  (`out.append(v)`, `out[k] = v`, `total += v` and similar) is brought back
  and applied in loop order, by the function's own statements on the caller's
  own objects. The code before and after the loop runs in the caller.
  - *What stops with a `LoopError`:* a name that carries a value from one pass
    to the next; `break`, `return` and `yield`; reading what
    the loop collects, also through another name, a function or a view; an unseeded global random generator (`random`, NumPy,
    torch on the CPU); a random generator made outside the loop, also when a
    helper function uses it; a changed array, data frame, tensor, container or
    iterator that was made before the loop; something that cannot be pickled;
    a loop variable used after the loop.
  - *What gives a warning:* another object, made before the loop, that a pass
    changed. The change is lost.
  - *What is not noticed:* passes that share a file, a database, state kept by
    an imported module or on a class, or a GPU's random state. The result can
    then be wrong without an error.
  - A pass may change a value after it has written it: the result is what an
    ordinary loop gives. The writes are carried out after the passes, outside
    any `try` in the loop.
  - An exception from a pass arrives as its own type, with a note that says
    which pass it was and the worker's traceback.
  - Comparing the inputs before and after costs time proportional to their
    size (about 0.12 s for 80 MB per piece on the development Mac).
  - Over HuggingFace Jobs each piece is one job, by the same code. That was
    **not run**.
- **`clustrix.explain(function)`** says what `parallel=True` would do with a
  function's loop: the lines that are brought back and what each pass is given
  a copy of, or why the loop cannot be divided.
- **`@cluster(gpus=N)`**: GPUs per job. `--gres=gpu:N` on SLURM; on `ssh`
  and locally, each piece of a divided loop is given its own devices through
  `CUDA_VISIBLE_DEVICES` and no more pieces run at once than there are
  devices for; on `ssh` a function that is not divided is given the first
  `N`. Too few GPUs raises instead of running without one, on every
  local and `ssh` route: a function with no loop, `cores=1`,
  `parallel=False` and `async_submit=True` are checked like a divided loop,
  before anything is submitted (on `ssh`, one remote command per host per
  session). The devices are the ones the caller may use: when
  `CUDA_VISIBLE_DEVICES` is set, that list is what is divided, with its ids
  as spelled (indices or UUIDs), and only entries `nvidia-smi` lists count.
  **Run** (`docs/evidence/usecase-matrix.txt`): on an `ssh` host with eight
  RTX A6000s, a `gpus=1` computation on `NVIDIA RTX A6000` with torch
  `2.15.0+cu132`, and a divided loop with `gpus=1` as 4 pieces whose
  `CUDA_VISIBLE_DEVICES` were `0`, `1`, `2` and `3`; on a GPU partition of a
  university SLURM cluster, the computation on `NVIDIA A100 80GB PCIe MIG
  3g.40gb`, and the 4 loop pieces as separate jobs that reported two
  different MIG device ids between them (three reported the same id); on
  HuggingFace Jobs `t4-small`, the computation on a `Tesla T4` with torch
  `2.15.0+cu132`; locally, with no `gpus`, on a machine with eight RTX A6000s
  and 64 CPUs, 64 workers given `CUDA_VISIBLE_DEVICES` `0` to `7` eight times
  each, each seeing exactly one device. With `gpus=2`, on that `ssh` host, a
  function with no loop saw `CUDA_VISIBLE_DEVICES` `0,1`, torch counted 2
  and computed on both, and a divided loop ran as 4 pieces with `0,1`,
  `2,3`, `4,5` and `6,7`, torch counting 2 in each; with
  `cluster_type="local"` run on the same host, a divided loop with `gpus=1`
  ran as 8 pieces, `0` to `7`, and with `gpus=2` as 4 pieces of two, torch
  counting 2 in each; on the SLURM GPU partition, a function with no loop
  was given two `NVIDIA A100 80GB PCIe MIG 3g.40gb` instances, torch
  counting 2 and computing on each. `gpus=9` on the 8-GPU host raised
  `ValueError` over `ssh` and locally. `gpus=3` was run on that host, and
  a divided loop with `gpus=2` on SLURM. **Not run: more than three GPUs per
  job, more than two on SLURM, and any HuggingFace GPU flavor other than
  `t4-small`.**
- **Automatic staging of input files** on `ssh` and `slurm`
  (`clustrix.auto_stage`; `ClusterConfig.auto_stage`, default on;
  `auto_stage_max_bytes`, default 1 GB; `@cluster(data=[...], no_data=[...])`).
  An input already on the cluster at the same path is used in place only
  when it is shown to be the same data: same size and SHA-256 for a file,
  the same files with the same sizes and SHA-256 for a directory, computed
  on the cluster. Above 256 MB an input is not read whole: names and sizes
  must match, and up to 64 blocks of 1 MB (both ends of each file, the rest
  at random offsets) are hashed on both sides, which finds a different
  version of a file but not a small change inside one. Different data stops
  the call with what differs; a cluster that cannot hash gets an upload.
  Otherwise the input is uploaded once over SSH and linked at the path the
  code uses. Limits: a path found in code must be inside the project, and the
  code must be the project's own (nothing under
  `site-packages`/`dist-packages`); the home directory, a directory
  containing it and `/` are never a project, so from there nothing found in
  code is staged; credential files are refused, judged by the path as written
  and by its real path behind any symbolic link, from a list of names
  (`staging.SENSITIVE_PATTERNS`: keys, `.env`/`*.env`, `.netrc`, `.pgpass`,
  `.my.cnf`, `.vault-token`, `kaggle.json`, cloud and HuggingFace credential
  locations, ...) plus one content check for Google service-account JSON — a
  secret in an ordinarily named file is not recognised; a path computed at
  run time is not found; it does not apply to `async_submit=True` (which
  warns) or HuggingFace Jobs; files a job writes are not brought back; staged
  data is never deleted automatically. Inside a staged directory, credential
  files, `no_data` paths, symbolic links and
  `.git`/`__pycache__`/`.ipynb_checkpoints` are left out, and each credential
  left out is named in a warning. The project directory, the working
  directory, the home directory and anything above them are refused, as
  constants and as arguments. **Staged copies are read-only and private**
  (store `0700`, copies `0500`, files `0400`, whatever the remote umask; an
  open store is closed when next used): a job that writes into a staged
  input gets `PermissionError`, with a sentence saying the path was staged as
  an input and that `@cluster(no_data=[path])` keeps it out; removing the
  store by hand needs `chmod -R u+w <remote_work_dir>/data` first. A relative
  input named like a file clustrix writes in the job directory
  (`result.pkl`, `job.sh`, ...) is refused at submission. A copy is only used
  once its upload finished; an upload cut short by a lost connection leaves a
  `.incoming-*` directory that nothing removes.
- **`auto_stage_on_mismatch="use_cluster"`**: when an input is on the
  cluster at the same path and is not the same data, run on the cluster's
  copy with a warning naming what differs, instead of stopping. The default,
  `"error"`, is unchanged.
- **`plain_environment_variables`**: `NAME=value` lines for variables that
  are not secret (`["OMP_NUM_THREADS=4"]`). Saved in configuration files and
  profiles and shown as typed, where `environment_variables` is withheld from
  disk and masked. A job gets both; a name in both takes the value from
  `environment_variables`.
- **Project modules travel with the job**, including a module imported
  inside a function body.
- **Dependency detection** from the serialized job (`required_packages`).
- **Declared data packages work on `ssh` and `slurm` workers** when they
  travel inline. A package stored in a HuggingFace repository still cannot be
  read there, and now says so.
- **Notebook widget**: edits are a draft until **Apply**; **Revert**;
  separate "applied" and "last result" indicators; **Test connection** and
  **Run test job** through the real executor; **Trust this host**; **Set up
  SSH key**; **Export** / **Import** of profiles; fields for partition and
  the HuggingFace time limit.
- **`clustrix.ssh_security.trust_offered_host_key(error)`** records exactly
  the key a refused connection was offered.
- **`%clustrix status | config | config <profile> | load <file>`**, and
  `%load_ext clustrix` puts `cluster`, `configure` and `get_config` in the
  notebook namespace.
- **`scripts/verify_cluster_usecases.py`** tests your own hardware from one
  command. `--check` connects to each target and reports what is there
  (Python, GPUs, partitions, the HuggingFace account) without submitting
  anything. Cases cover a divided loop, an automatically staged input file,
  both kinds of environment variable, and three GPU checks: a device is
  visible, arithmetic on it is right, and each piece of a divided loop sees
  exactly one. Targets are described by the variables in
  `scripts/cluster_test.env.example`; `hf-gpu` runs only when the hardware to
  rent is named. The guide is "On your own clusters" in
  `docs/REAL_WORLD_TESTING.md`. Results, in
  `docs/evidence/usecase-matrix.txt`: two `ssh` hosts with eight RTX A6000s,
  29/29 cases correct on each; two university SLURM clusters, 21/21 on their
  `standard` partitions (the 8 GPU cases not run) and 26/26 on a GPU
  partition; HuggingFace Jobs `cpu-basic`, 18/18, and `t4-small`, 20/20, each
  with a divided loop.
- HuggingFace Jobs backend (`cluster_type="huggingface"`) — verified end to end.
- `clustrix.config.SUPPORTED_CLUSTER_TYPES` as the single list of backends.
  The CLI's own list had drifted and omitted `huggingface` entirely, so a
  working backend could not be selected from the command line.
- `ClusterConfig` is exported from the package root.
- **Python 3.13** classifier and CI job.
- `scripts/aws/` — resource cleanup and cluster destruction utilities, for
  operators (not an execution backend). They default to a dry run and refuse
  to touch anything not tagged `clustrix:managed=true`. (The originals,
  recovered from git history, deleted every NAT gateway and VPC in the
  account with no ownership check at all.)
- Documentation pages: loop parallelisation, input files, command line, and
  a usage-patterns tutorial. Every example in the docs is executed by
  `scripts/check_docs_examples.py`.

### Changed

- The widget's "Install my local packages on the worker" shows the default of
  the backend on screen until it is changed.
- A `ModuleNotFoundError` from a HuggingFace job says how to have the package
  installed, as those from `ssh` and `slurm` jobs do.
- **How the remote environment is built on `ssh` and `slurm`.** The build
  downloads uv 0.13.10 into `<remote_work_dir>/tools/`, verifying the
  archive's SHA-256 against a digest in `clustrix.utils.UV_ARCHIVES` (Linux
  and macOS, x86_64 and arm64); uv downloads a CPython of the caller's minor
  version there; and the two virtualenvs are created under
  `<remote_work_dir>/envs/<key>/`. `UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`,
  `UV_PYTHON_PREFERENCE=only-managed` and `UV_NO_CONFIG=1` are set, so
  nothing is read from or written to the rest of the account. A host with no
  `curl` or `wget`, or that cannot reach GitHub, is sent the archive over
  SFTP by the submitting machine, which downloads and verifies it. Run on a
  development Mac, directly and through the in-process SSH server the unit
  tests use, and on Linux x86_64 on an `ssh` host and a university SLURM
  cluster, where the jobs in `docs/evidence/usecase-matrix.txt` ran under
  Python 3.12.16 at `<remote_work_dir>/envs/<key>/venv2_execution/bin/python`
  (the caller was Python 3.12.14). That file does not record whether uv
  reached those hosts by download or over SFTP.
- **Remote environments are keyed by content** under
  `<remote_work_dir>/envs/` and reused; a scheduler manager resolves the
  environment once per set of requirements, not once per submission. The
  cache recipe version is `4`, so environments built by earlier versions are
  not reused. `venv_post_install_commands` is part of the key, and a command
  that fails fails the build.
- **A pinned package that cannot be installed on the worker is skipped and
  named in a warning.** The job is refused, with an error naming the package,
  only when the code that runs remotely imports it. The pins are installed as
  one set first; if that fails, each is installed on its own without
  dependencies and the failures are recorded, then the ones that installed
  are installed once more as a set so their dependencies are present.
- A remote environment build that outlasts `venv_setup_timeout` is stopped
  on the cluster before `TimeoutError` is raised; it used to be left running.
  A connection that ends during the build raises `ConnectionError`, not the
  build-failure `RuntimeError`.
- **Waiting for a result** starts polling one second apart and backs off to
  `job_poll_interval`, which is now the ceiling. Four one-second SLURM jobs
  went from 67 s to 9.5 s in the commit's own measurement.
- **SSH connections use `ssh_connect_timeout`** (default 30 s), the job's
  connection included; the executor used a fixed 30 s whatever the setting
  said.
- **`clustrix config ...` and `clustrix load` persist** to
  `<config dir>/config.yml` (mode 0600, secrets omitted). They used to print
  success and save nothing.
- **`%%clusterfy`** is a deprecated alias for `%%remote`.
- **Remote tracebacks reach the caller**, and a job that died without an
  error report says how it ended.
- **A class sent to a worker by value comes back as the caller's class**, so
  `isinstance` and `except MyError` work on results and remote errors.
- **`cancel_job` on the `ssh` backend kills the process tree.**
- **Ctrl-C during a divided loop stops it.** Locally the call returns at
  once and no worker is left running; on `ssh` and `slurm` every job the loop
  started is cancelled, including the one being waited for.
- **SIGTERM does the same, and so does the death of the client.** On `ssh`
  and `slurm`, SIGTERM while a call waits cancels the jobs it started — a
  divided loop's, or a single job's, which Ctrl-C now cancels too — and the
  process then ends by the signal. A SIGTERM handler the program installed is
  left in charge; calls from other threads and `async_submit=True` are not
  covered. Local loop workers exit within about a second of their parent's
  death, however it died. **SIGKILL of a client with remote jobs cannot be
  handled**: those jobs keep running.
- **Local workers see the caller's current directory and environment
  variables** as they are at the call, not as they were when the workers
  started. What iterations write to standard error is shown on standard
  error, warnings reach the caller's warning filters, and an exception
  arrives as its own type even when its class cannot be rebuilt from its
  arguments.
- Notebook widget: environment variables are two fields. **Environment
  variables** (`plain_environment_variables`) is shown exactly as typed,
  saved with the profile on Apply, exported and imported with it, and copied
  by Duplicate. **Secret environment variables** (`environment_variables`) is
  the masked field: held in memory, never saved. Each says which it is on the
  line under it. A name set in both, or twice in the plain one, is reported
  when the field is left and on Apply; the job gets the secret value. A plain
  line that is not `NAME=value` is outlined and quoted, and Apply is refused;
  the secret field never echoes a line.
- **A save writes only the settings that differ from their defaults**
  (`config.without_defaults`), so a default that changes later is not kept
  in the file as somebody's choice. `default_cores` is judged by whether it
  was set, not by its value.
- **Remote commands and SFTP transfers give up after 300 s with no data
  from the host** (`TimeoutError` naming the command), and SSH connections
  send a keepalive every 30 s. A host that went silent used to block a
  status poll for ever, so `job_wait_timeout` never fired.
- **`scripts/pre_push_check.py` repeats only black** (at most five passes,
  and the run fails if black changed a file); flake8, mypy and pytest run
  once, so a flaky test is no longer hidden by a retry.
  `scripts/check_quality.py` runs the same checks
  (`pre_push_check --check --coverage`). `scripts/check_claude_md.py` checks
  that the claims `CLAUDE.md` makes about the tree still hold; it runs in
  `pre_push_check` and in CI's docs job.
- Version strings in `pyproject.toml`, `clustrix/__init__.py` and
  `docs/source/conf.py` agree. They had drifted to two different values.
- Documentation builds with zero sphinx warnings, down from 60.

### Fixed

- On Linux a process forked while another thread was looking for the
  configuration file could hang: the search imported a module, and the fork
  copied that import's lock. The search imports nothing now.
- Packages in an environment that joins `sys.path` while a notebook runs, as
  davos makes for each project, count as installed. They were taken for the
  user's own code and packed with the job, which failed or crashed the kernel.
- A package installed while a notebook runs (`%pip install`) is seen by the next
  call. The list of installed packages was read once.
- A function is refused for a package the cluster cannot install (a git
  checkout, an editable install) only if it uses that package. Every function of
  a notebook that had imported one was refused. `excluded_packages` and
  `cluster_packages` now lift the refusal, as its message and the guide say.
- Text that cannot be a HuggingFace token (several words or lines, characters
  outside ASCII) is refused before it is sent, with where it came from and how
  to replace it. The job failed with a `UnicodeEncodeError`. Space around a
  token is dropped.
- A HuggingFace job that cannot install a package says which one, the reason
  pip gave and what to change. It showed the end of a Python traceback with the
  whole `pip install` command, which was in the job's log too. pip's output is
  in the exception's `error_log`.
- `replicate_local_environment=False` installs the packages a function imports
  on HuggingFace Jobs, as on SSH and SLURM. It installed only the serializers.
- The widget's **Run test job** installs none of the local packages: its
  function needs none.
- When HuggingFace refuses a job for want of `job.write` and no resource group
  is set, the error lists the account's groups in that organization and how to
  use one.
- The HuggingFace token is found where `huggingface_hub` finds it: `HF_TOKEN_PATH`
  and `XDG_CACHE_HOME` were ignored, and `~` in `HF_HOME` was not expanded.
- The error for a HuggingFace job canceled with no reason says that clustrix did
  not cancel it and, for a job billed to a resource group, that the group's
  spending limit may be why.
- On Python 3.10, a job with `replicate_local_environment=False` was sent
  without NumPy, pandas, SciPy, scikit-learn and any other package that ships
  no `top_level.txt`.
- Unpacking a declared data package into the default cache created
  `~/.clustrix` readable by other accounts (0755), and every other part of
  clustrix then warned about it. Each folder it makes is now 0700.
- The warning that a remote directory's ACL could not be read is given once for
  each path and host in a process; it was repeated three times for every job.
- **A function that runs its own project's code in a process pool works in a
  job.** `multiprocessing` pickles functions by name, and the worker has no
  module of that name, so `pool.map` failed with `PicklingError: Can't pickle
  <function ...>: import of module '...' failed`; helpers defined in a
  notebook failed alike. On `ssh`, `slurm` and HuggingFace Jobs. Processes
  must be forked, the default on Linux up to Python 3.13; `spawn` and
  `forkserver` raise a `PicklingError` that says so.
- **A HuggingFace job that fails says why.** A submission refused for the
  token, its permissions or the account's credit names which and what to do; a
  job HuggingFace stopped carries the reason HuggingFace gives, with the
  settings for time and memory; a function killed with status -9 names memory
  as the likely cause.
- **The widget has a field for packages to install** (`cluster_packages`), and on
  HuggingFace a package written with spaces, `numpy >= 2`, is no longer left out.
- **`%%remote` alone in a cell shows the widget**, as the documentation says.
  IPython refused it: "the cell body is empty".
- **`clustrix.configurator(url)` opens the widget on the configuration at an
  `https://` URL**, with `sha256=` to pin it, under the rules of `load_url`.
  Nothing is applied until **Apply**. The Result box names the URL and the
  settings that were left out because the file is not trusted; a file that
  cannot be read is reported there and the widget opens without it.
- **`hf_resource_group_id="auto"`** uses the one resource group the account has
  in `hf_namespace`. With none, or several, the submission is refused with
  their names and ids. The widget has a **Find my groups** button and a list to
  choose from.
- **`hf_resource_group_id` bills HuggingFace jobs to a resource group**, so that
  its monthly spending limit applies. A group that the token does not belong to
  is refused: HuggingFace would run the job and bill the organization. A job
  refused or stopped at the limit says so, and `clustrix.huggingface_spending()`
  returns the month's limits and spending.
- **A HuggingFace job returns results, and takes arguments, of any size.**
  Results came back through the job's log, and HuggingFace keeps nothing of a
  log that is too long, so a job that returned 11 MB completed and the call
  failed with "produced no clustrix result marker". Arguments between 128 KB
  and 256 KB were refused. Both now go through the job's own folder in a
  private bucket, encrypted, and the folder is deleted when the result has
  arrived. A token that may not write to buckets still gets results up to 8 MB.
- **An exception raised on HuggingFace Jobs is not raised again by the next
  identical call.** The job counted as completed, so its record was taken back.
- **`from multiprocessing import Pool` in a project module** no longer takes the
  submitting machine's way of starting processes along to the worker.
- **Dividing a loop no longer slows a hundredfold after a notebook
  traceback.** IPython's traceback display sets a ``parent`` attribute on
  every syntax node it reads, including the ``Load``/``Store`` objects that
  ``ast.parse`` shares among all trees, and each copy clustrix made of a
  statement then copied a whole foreign module (CI, Python 3.10: one test
  went from 4 s to 270 s and the job hit its time limit). Statements are now
  copied by their syntax fields only.

- **An environment variable value with a NUL character is refused by
  name**, before the job is written (the value is not shown). It was quoted
  into the export line, and the job's shell stopped on a quoting syntax
  error. The name `_` is refused like the other reserved names: the shell
  sets it after every command, so its value never reached the job. Both
  were found by sourcing the generated environment file in a real `sh`.
- **An untrusted file is warned about only for values it chose.** Every
  setting only a trusted source may set is still removed from it, but a
  removed value equal to the default is no longer named: a profile store
  clustrix saved holds every field, so opening one from an unlisted
  `$CLUSTRIX_CONFIG_DIR` printed a paragraph per default per profile
  (`cluster_port: 22`, `ssh_host_key_policy: reject`, ...).
- **The notebook widget's Test connection, Run test job and key setup no
  longer take `ssh_host_key_policy` or `hf_image` from the selected
  profile**; they use the live configuration's, as Apply always did.
- **A killed job's folded command line keeps its marker when the paths are
  long.** The line bash prints for a killed `python -c` is folded to
  `-c "<the job program, N lines>"`, then cut to 300 characters; a long job
  directory or interpreter path pushed the marker past the cut, so the
  message ended in the middle of a path. The cut is now taken from the
  middle of the echoed command.
- **An `ssh` job with `gpus=N` and no divided loop saw every GPU on the
  host.** On an eight-GPU host a `gpus=2` function counted 8 devices:
  nothing set `CUDA_VISIBLE_DEVICES` for a job run whole. It is now given
  the first `N` devices the host lists (two such calls at once are both
  given them; there is no scheduler on a plain host).
- **A shadowed copy of a package set the remote pin.** When one distribution
  was installed twice on `sys.path` (Colab ships numpy 2.4.6 and a Debian
  numpy 1.26.4), the last copy found was pinned, and uv compiled the older one
  from source until the environment build timed out. The copy `import`
  actually loads is now the one pinned (`utils._distribution_records`).

Execution returned a wrong or fabricated answer:

- **`@cluster` returned a fabricated GPU result instead of your answer.**
  `_attempt_client_side_gpu_parallelization` never called the decorated
  function. It ran a fixed `torch.randn(100, 100)` program on each GPU,
  scraped the matrix trace out of stdout, and returned those numbers.
  `auto_gpu_parallel` defaulted to `True` and the path triggered on any host
  reporting two or more GPUs. The path is deleted, with
  `clustrix/gpu_utils.py` (its other four public functions had no callers,
  and two generated code referencing undefined names). `auto_gpu_parallel`
  and `max_gpu_parallel_jobs` are kept so existing configurations load, have
  no effect, and warn.
- **`@cluster` could return a fabricated answer instead of your result.**
  When a function was classified "complex" and flattening failed,
  `_execute_single` substituted a stub whose entire remote body was
  `result = "Function execution completed"`; for `def add(a, b): return a +
  b` the caller received that string instead of `5`. The stub, function
  flattening (1,384 lines, whose generators emitted code that could not
  compile) and the complexity analysis that triggered it (it scored any
  function whose source it could not read as 999) are deleted. The caller's
  own function is always what gets serialized; `serialize_function` already
  round-trips nested functions, closures, module-level helpers and functions
  created by `exec()`.
- **The old loop parallelisation never worked.** Remote chunking injected
  `_chunk_range_<var>`/`_chunk_index` keywords the function could not take
  (`TypeError`); local chunking injected `_parallel_<var>`, swallowed the
  `TypeError` and ran sequentially; `detect_loops` guessed `range(10)` for
  any range it could not evaluate (found by calling `eval()` on source text),
  so a loop over `range(n)` silently did a tenth of the work; and the
  analyser reported `total += i` as parallelizable and returned `[]` for any
  method or closure. All of it — `clustrix.loop_analysis` and the chunk
  protocol — is replaced by `@cluster(parallel=True)` (see "Breaking changes").
- **Environment replication silently dropped a third of the environment.**
  Every freeze line containing `@` was skipped; with `uv` on `PATH`, every
  conda-built package is rendered `name @ file:///...`, so 187 of 563
  packages vanished. Requirements now come from the installed distributions
  (`importlib.metadata`). A package the job's code reaches that cannot be
  reproduced on the cluster (an editable install, a private VCS checkout) is
  refused at submit time, naming the package.
- **`detect_gpu_capabilities` reported a GPU as available when it could not
  parse `nvidia-smi`'s output** (#172), which routed a job to a host whose
  driver output the parser could not read. The function was later removed
  with the GPU branch of the environment build; see "Removed".
- NumPy and other third-party objects as arguments or return values failed
  on `ssh` and `slurm` with `ModuleNotFoundError`.
- The by-value serialization walk missed instance attributes, local classes
  subclassing builtin containers, PEP-420 namespace packages, and
  `functools.partial`; and it silently degraded to by-reference at its
  20,000-node cap, producing a payload that could not load.
- `cloudpickle>=2.0.0` was too low a floor: 2.x cannot load a by-value
  package that defines a `typing.NamedTuple` when the module object is in the
  function's globals (the ordinary `import mypkg; mypkg.f(x)` idiom).
- `async_submit=True` kept the configuration that was live at the first
  async call of the process: after `load_config`, a job for the `ssh` host
  the file named ran in the calling process instead. The shared executor now
  follows the live configuration, and each job keeps a copy of the one it was
  submitted under (a queued job used to hold the live object, which
  `configure()` changes in place). An async `huggingface` job runs on
  HuggingFace Jobs; it used to run on this machine, because it has no
  `cluster_host`. With `cleanup_on_success` (the default) a finished async
  job, and its result, are no longer held for the life of the process.
- A local worker pool could exceed its size, and a decorated function called
  from inside a divided loop divided again in every worker.
- **Kept local workers used stale code.** A worker now adopts the caller's
  `sys.path` with each task, and one whose imported project module changed
  on disk hands the task to a fresh worker, so a module edited and reloaded
  is the one the loop uses. Idle workers whose BLAS/OpenMP thread share no
  longer matches the call's worker count are replaced, and asking for other
  GPU device groups retires the previous pinned pool instead of keeping
  every pool for the session.

Backends and jobs:

- `cluster_type="local"` raised `ValueError: Unsupported cluster type`,
  though it was offered in the widget and the CLI.
- The scheduler backends did not share a staging and environment-setup path,
  so they drifted. They now do.
- An `ssh` job that was killed or called `sys.exit` appeared to be running
  for a day; job ids could collide.
- `module_loads` did nothing in a non-login shell.
- `sbatch` refusing a job produced an `IndexError`.
- `key_file="~/.ssh/id_x"` failed with "No such file"; `cluster_ls("~/dir")`
  and every relative path under a `~` work directory returned nothing on a
  remote cluster.
- Idle local loop workers died with a traceback each on Ctrl-C and at
  notebook kernel shutdown. They now ignore the interrupt; a running task
  still receives it.
- **A SLURM job that had left the queue was judged from `result.pkl` and
  from its own output.** `result.pkl` exists a moment before its signature,
  and a function that printed "error bars computed" was reported failed.
  The job script now writes `job.exit` last, from an `EXIT` trap, as the
  `ssh` wrapper does, and the verdict comes from that record; a job that
  never wrote it is looked up in `sacct`, else its status is `unknown`.
  Each status check used to open a new SSH connection; it uses the
  executor's.
- With `replicate_local_environment=False`, dill and cloudpickle were not
  pinned, so the worker could unpickle with a different dill from the one
  that wrote the payload. Both are now pinned to the caller's versions, on
  HuggingFace Jobs too.
- Two async submissions at once could write a job script from each other's
  environment: the environment was stored on the shared configuration. It
  is now passed to the script generator.
- A failed synchronous remote call kept its SSH connection open for as long
  as its traceback lived.
- A HuggingFace job whose cancel failed was forgotten, so it could not be
  cancelled again and its result could not be verified.
- HuggingFace jobs did not receive the project modules a function imports
  inside its body (`local_modules`); they are registered as on `ssh`/`slurm`.
- `connect()` kept a session the host had dropped instead of reconnecting,
  and after a failed connect the next command raised `AttributeError`
  instead of "not connected".
- A `TimeoutError` while waiting for a divided loop's jobs cancelled the
  other jobs.
- Input-file staging sent every remote probe as one command, and Linux
  refuses a single shell argument over 128 KiB: a call naming many files
  failed with exit 1 and no output. Probes are sent in batches of at most
  64 KiB.

Configuration, CLI and widget:

- **Pressing the widget's Save broke the next `import clustrix`.** The widget
  writes a bundle of named profiles into the same locations the automatic
  search reads flat configurations from; strict loading then raised
  `ConfigFileError`. The search now detects the bundle shape, declines to
  adopt it, says so naming the file and the profiles, and keeps looking
  (#159).
- **A malformed configuration file you explicitly chose was reported as
  empty** (#168). A named file now raises like
  `clustrix.config.load_config`; only *discovered* files are skipped, and
  their reason is logged.
- **Renaming a profile onto an existing name silently destroyed that other
  profile** (#171). The rename is refused and names both profiles. Known
  limitation: the refusal does not reset the name box, so it can show a name
  the profile does not hold until you type again; no data is lost.
- **Ten `ClusterConfig` fields that nothing reads now warn when set** (#161):
  `max_gpu_parallel_jobs`, `gpu_detection_enabled`, `gpu_memory_fraction`,
  `auto_gpu_packages`, `prefer_gpu_execution`, `cache_credentials`,
  `cuda_version_preference`, `gpu_requirements`, `credential_cache_ttl` and
  `rapids_ecosystem` (`config.DEAD_BUT_ACCEPTED_FIELDS`). They stay accepted
  so old configuration files load; defaults stay silent.
- Two notebook sessions sharing a profile store erased each other's
  profiles; an unreadable store was overwritten with the built-in profiles.
- Notebook widget: Duplicate carried the secret environment variables into
  the new profile for the rest of the session. They are now left behind like
  the password and token, and the console says so.
- `clustrix credentials setup` could not change an existing value and
  cancelled itself on first run; the `.env` template stated the opposite
  precedence from the code.
- **`clustrix credentials test` never worked for SSH.** It passed lower-case
  field names to a helper that indexes `SSH_HOST`/`SSH_USERNAME`/…, so every
  run raised `KeyError` inside that helper's own `try` and reported "invalid
  or inaccessible" for credentials that were fine.
- **`scripts/aws/` could never authenticate.** They asked the clustrix
  credential manager for provider `"aws"`, which never existed in
  `PROVIDER_ENV_NAMES`. They use boto3's own credential chain now, which also
  keeps AWS keys out of clustrix's credential surface.
- `%load_ext clustrix` failed when Clustrix was imported before a shell
  existed; `%clustrix config <profile>` raised `AttributeError`.
- Saving a configuration into a directory that did not exist failed; the
  directory is now created, mode 0700.
- `import clustrix` failed without `ipywidgets` installed.
- `default_memory` and `default_time` were checked only by the notebook
  widget. `ClusterConfig(...)`, `configure()`, a configuration file and
  `clustrix config --memory/--time` now refuse a value such as `"lots"`
  with the widget's rule.
- **`clustrix config` and `clustrix load` dropped a hand-written password,
  token or `environment_variables`** from the file they replaced. They now
  write those back when they match what is in use, and otherwise change
  nothing and name each setting that would be lost.
- `clustrix config --cluster-type local` could not leave an `ssh` or
  `slurm` host behind; it now clears the host (naming one as well is still
  refused).
- Notebook widget: Apply left the previous profile's settings that have no
  control live; opening the widget saved a new "Current configuration (N)"
  profile each time.
- In a notebook kernel on a machine with no display, the password dialog
  raised `TclError`; it now falls back to the ipywidgets prompt.
- The tutorials were listed out of order in the table of contents, and the
  documentation workflow ran `nbconvert` on a deleted notebook.

The test suite and CI:

- **The documented "safe" test command ran tests that make real SSH and
  cloud calls.** Six files under `tests/real_world/` carried no
  `@pytest.mark.real_world`, so 26 tests were selected by
  `pytest tests/ -m "not real_world"`. The marker is now applied by path.
- Production code branched on `isinstance(..., Mock)`, and a module of fake
  widgets was importable from the shipped package.
- `.flake8` sat in the working tree with unresolved conflict markers, so
  flake8 silently fell back to its defaults.
- CI's flake8 step passed `--exit-zero` and could not fail; its mypy step
  carried `continue-on-error: true`; and it ran only `tests/unit/` — about
  350 of the ~1,750 non-billable tests that existed.
- **The pre-push hook could not block a push** (#147).
  `scripts/run_real_world_tests.py` discarded every `runner.run_*_tests()`
  return value and never called `sys.exit`, so it exited 0 whatever
  happened, and its failure message printed only `stdout`, which was empty
  because a pytest collection error goes to `stderr`.
- **The host-key tests wrote into the developer's real
  `~/.ssh/known_hosts`**, where 83 stale `[127.0.0.1]:<ephemeral port>`
  entries had accumulated and later raised `BadHostKeyException`. The fixture
  now redirects `~`.
- **Docs-only pull requests could not merge** (#169): branch protection
  requires the `CI Status` check, but `fast_ci.yml` is path-filtered and
  never ran for docs-only changes. The status-check job now reports success
  without running the suite for such PRs, and three more ways to silence a
  required check are closed.
- The Tests and Fast CI workflows triggered on a `develop` branch that does
  not exist, so nothing on `dev` was tested and Python 3.13 never ran. The
  integration job's `-k` selected one test; it now runs 58. `--timeout` is
  passed.
- Tests that tested nothing were rewritten: the performance benchmarks
  collected no tests; four `assert True` tests; failure-recovery tests whose
  function caught its own simulated failure. Hand-written stand-ins for SSH
  and HuggingFace were replaced by the in-process SSH server and real
  HuggingFace jobs (`tests/real_world/test_hf_jobs_submission_real.py`, which
  skips without `HF_TOKEN` and has not yet been run against HuggingFace), and `tests/unit/test_no_stand_ins_in_tests.py` catches new
  ones (not `monkeypatch.setattr`). Timing bounds now separate the claim from
  its failure; network-dependent tests fail naming the host they cannot reach.
- The `real-world-tests` workflow's `local-cluster` job ran on GitHub for the
  first time and passed (run 46167494951: 137 passed, 10 skipped).

### Security

- **What a divided loop's job is sent of the caller's settings** is the
  warning filters, as text. A warning category of your own goes by name, never
  as a class.
- **A HuggingFace job no longer shows its function, arguments or result to
  the rest of an organization.** The payload was an environment variable, and
  the result was printed in the log as base64; members of an organization can
  read both. The payload and the package list are now job secrets, and what is
  stored in a bucket or printed for the caller is encrypted. No job is given
  the account's token any more, and the payload has left the environment before
  a package is installed. What the function prints, and its traceback,
  are still plain text there. `cryptography`, which `paramiko` already
  required, is now a direct dependency and is installed in the job.
- **A trusted configuration file is read from the directory it was judged
  in.** Trust was decided from the path, and the file then opened by the
  path again; renaming a listed directory (or the file, for a symlink)
  between the two gave 280 of 3000 racing reads the replacement's host,
  trusted. `config.read_settings` now opens the trusted directory, compares
  its identity with the one listed, and opens the file beneath that
  descriptor with `O_NOFOLLOW`; where `os.open` takes no `dir_fd` it checks
  both identities again after the read and refuses on a change.
- **A file in a configuration directory is trusted through its anchor or
  not at all.** With `$CLUSTRIX_CONFIG_DIR` set to a listed directory and
  the file named in a call, the same rename race let 1 to 4 reads in 3000
  through trusted, unanchored, with the replacement's host. Trust there now
  needs the file's own directory to be a listed directory or `~/.clustrix`
  (or the real `profiles/` directly in one), its identity checked at read
  time; any other file in or beneath one of them or the configuration
  directory -- deeper, under a symlinked `profiles/`, or in a replaced
  listed directory nested in another -- is `redirected-config-dir`, even
  when named in a call. Whether a file is in a configuration directory is now judged
  from every listed entry, by identity and by casefolded, NFC-normalised
  spelling (a nonexistent or differently cased path no longer slips
  through), before and after the judgment; a file trusted elsewhere is
  refused if, once opened, its directory is one of them.
- **A configuration directory is listed only while it is yours alone.**
  `clustrix trust-config-dir` listed any directory, so one another user
  owned or could write to made their files trusted as yours. It now refuses
  a directory owned by another user, writable by everyone, or writable by a
  group that is not your private group (the job root's rule), and says why;
  a listed directory that later becomes writable by others is dropped from
  the list, and the read checks the directory it opened -- `~/.clustrix`
  included, whose message says `chmod go-w ~/.clustrix` -- and the file it
  opened. Listing warns about files already there that fail the rule. The
  private group must also be no other account's primary group (as
  `pwd.getpwall` lists them), and access control lists count: macOS
  extended ACLs (`acl_get_fd_np`), Linux `system.posix_acl_access` and
  `system.nfs4_acl` (`GROUP@` follows the private-group rule). Two tiers:
  - `~/.clustrix` is held to the `~/.ssh` standard. Another owner, the
    mode bits, or an ACL entry clustrix reads that grants a write refuse
    it. Nothing else does, so an NFS home or a container still works.
  - A listed directory is also refused wherever clustrix cannot rule a
    write out. That covers an unreadable ACL, an unknown macOS rule tag,
    and any other Linux `system.*` attribute. It also covers a Linux
    filesystem other than ext2/3/4, xfs, btrfs, tmpfs or f2fs (by
    `fstatfs` `f_type`), and on macOS a filesystem other than APFS or HFS+,
    one not local, or one that ignores ownership. The message says to keep
    that configuration in `~/.clustrix`. The tier comes from the opened
    directory's device and inode.
  - Every entry of every ACL is read, so an unreadable entry never hides a
    later grant. A macOS ACL that was returned but cannot be parsed refuses
    both tiers.
  - A macOS rule written `allow,file_inherit` (or `inherited`,
    `directory_inherit`) used to be skipped. Now only `deny` is skipped.
  - The ACL attributes are read directly, whatever `listxattr` says.
  - On Windows nothing is evaluated: `~/.clustrix` is trusted, and a
    directory cannot be listed. A junction (or other reparse point) at
    `~/.clustrix` or its `profiles/` is refused, as is a `profiles/`
    that resolves outside `~/.clustrix`.
  - The trust list grants only while it and `~/.clustrix` are yours alone.
    It is opened beneath `~/.clustrix`'s descriptor with `O_NOFOLLOW`.
    `trust-config-dir` used to rebuild and rewrite the list from an
    unverified read, which laundered a tampered list into one written by
    you. It now refuses to rewrite a list that fails the check.
  - A fix is printed as a command only for a printable path.
- **A `.env`'s trust is the trust of the read that returned its secrets.**
  `DotEnvCredentialSource` classified the file a second time, apart from
  the read; it now uses that read's `Origin`, and a test checks that
  nothing outside `read_settings` calls `classify`.
- **A backup of an old profile store is withheld like the store.** Whether
  a profile store needs records or `clustrix adopt-profiles` was decided by
  the source's label, so naming `profiles.yml.before-store-format-2.bak` to
  `load_from_file` loaded what the store itself withheld. It is decided by
  content and location now: a bundle without `store_format: 2` anywhere in
  `~/.clustrix`, the configuration directory or a listed one.
- **Names read from a file are shown escaped.** An unknown setting's name
  (and a profile name in a warning) was printed as written, so an escape
  sequence or a newline in it reached the terminal. `config.shown_key`
  prints such a name as its `repr`.

- **Remote-to-local code execution via `error.pkl`.** Results were
  HMAC-verified before deserialization; error payloads were not. A hostile or
  compromised cluster only had to make the job fail and write its own
  `error.pkl`, which the caller ran through `dill.load` at two sites, both
  wrapped in `except Exception: pass`. Demonstrated with a payload whose
  `__reduce__` called `os.system`. Every payload a job hands back is now
  signed and verified. (Results from the since-removed cloud VM backends were
  deserialized with no signature at all.)
- Verification **failed open**: a job with no recorded key, or an empty key,
  logged a warning and loaded the payload anyway. It now refuses.
- **The user's function could read the result-signing key** and sign a
  forged result, which the submitting machine then unpickles. On `ssh` and
  `slurm` the key was exported to every stage and its file stayed in the job
  directory; now the job script reads the file into an unexported shell
  variable and deletes it before module loads, pre-execution commands or any
  stage run, and only the stage-3 signer is handed the key, on file
  descriptor 3, after the function's process has exited. Stage 3 also signs
  the `error.pkl` an earlier stage left. On HuggingFace the function ran in
  the process holding the key; it now runs in a child process started after
  the key left the environment (and after `pip install`), with the parent
  marked not dumpable on Linux. What this does not cover is under
  "Limitations" in the documentation.
- **An untrusted configuration source can no longer choose an account or
  run commands.** A `./clustrix.yml` in a cloned repository, a directory
  `CLUSTRIX_CONFIG_DIR` names that `~/.clustrix` does not list, or a URL
  without `sha256` loses, when it is read and with a warning: `hf_token`, `hf_username`,
  `hf_namespace`, `hf_data_repo`, `hf_allow_gpu_flavors`,
  `cluster_packages`, `venv_post_install_commands`, `module_loads`,
  `pre_execution_commands`, `environment_variables` and
  `plain_environment_variables`; `remote_work_dir` is reset to
  `~/.clustrix/jobs`. `hf_image` and `ssh_host_key_policy` are removed the
  same way, so the notebook widget's Test connection, Run test job, Save
  and Apply, and `%clustrix config <profile>` -- which used to rebuild an
  untrusted profile into a trusted configuration that honoured both --
  have nothing of the kind to honour.
- **The environment build ran whatever was at `tools/uv-<version>/uv`**
  under a `remote_work_dir` that may be shared. It now runs under
  `umask 077`, creates its directories with mode 0700, refuses a `tools/` or
  `envs/` that this account does not own or that its group or others can
  write, and verifies uv's archive SHA-256 on every run.
- Input-file staging used a cluster copy in place when another account owned
  it or could write to it; such a copy is now uploaded to the private store
  instead. A copy that changed on the cluster after it was compared is
  compared again rather than trusted for the rest of the session.
- **SSH host keys were never verified.** `paramiko.AutoAddPolicy()` was used
  unconditionally at 12 sites. Host keys are now checked against
  `known_hosts` by default, and an unknown host is refused with its
  fingerprint and the exact `ssh-keyscan` command. Opting out requires
  `ClusterConfig.ssh_host_key_policy="auto_add"`. The notebook widget shows
  the fingerprint and records exactly that key on request.
- **One gate for every credential release.** A stored credential could reach
  a host you never named by seven separate routes (issue #167, reported as
  one leak). All now go through
  `clustrix.credential_release.release_credential(target)`, whose first
  positional parameter is the recipient: a frozen `CredentialTarget` naming
  the hostname, the username and how to describe it in a refusal; a secret
  that names no host goes only to the configuration's own `cluster_host`.
  A target that names
  nobody cannot be constructed; a release carries a secret or a refusal,
  never both and never neither; and
  `FlexibleCredentialManager._ensure_credential_unchecked` raises for any
  caller that is not the gate.
- **`ClusterConfig.get_env_password()` is removed.** It read
  `os.environ[password_env_var]` with no host check, and the result went
  straight into `paramiko.connect(hostname=config.cluster_host)`; with a
  working-directory `clustrix.yml`, the file named both. Neither can come
  from such a file now, and the variable is offered only to the
  configuration's own `cluster_host`. `ConnectionManager.setup_ssh_connection` now honours
  `password_env_var`, which it never did, under the same rules.
- **The interactive password prompt no longer offers to persist an untrusted
  host** (`SSH_HOST=<whatever cluster_host says>` plus the password, written
  to `~/.clustrix/.env`).
- **`ClusterConfig.from_file_content(mapping, *, origin)`** is the only
  supported way to build a config from a settings mapping
  `config.read_settings` read, which has already removed what an
  untrusted origin may not set.
- **Shell injection into the generated job script.** `clustrix/utils.py`
  contained no `shlex.quote`; `remote_work_dir`, module loads, environment
  variables, partition, queue and requirement strings reached the shell
  unquoted, two of them inside a `python -c "` string. Ordinary shell words
  are now quoted; values the scheduler parses are validated and rejected if
  they carry shell metacharacters.
- Saved configuration files were written world-readable with credentials in
  plaintext. They are now created 0600, and secret-bearing fields are omitted
  unless `include_secrets=True`. `environment_variables` is filtered entry by
  entry, so `OMP_NUM_THREADS` survives a save/reload while
  `AWS_SECRET_ACCESS_KEY` does not.
- **Installing a key no longer removes other Clustrix keys** from the
  cluster's `authorized_keys`. Setting up a second computer used to lock out
  the first.
- **`update_ssh_config` only replaces a block Clustrix wrote**; a `Host`
  block of yours with the same alias is left unchanged.
- **Passwords in the credential file round-trip exactly**; a value
  containing spaces or `#` used to be truncated.
- **A password or token typed into the notebook widget is not left in the
  form.** With "Save Widget State Automatically" on, Jupyter writes every
  field's content into the `.ipynb` file. The widget now moves a typed secret
  into memory and empties the field as soon as it is entered. The same holds
  for secret environment variables: each value is held in memory and the
  field shows `NAME=••••`; an unchanged line keeps its value, a retyped one
  replaces it. A **Forget** button drops a held password or token, and
  **Duplicate** does not copy one. Not covered: a line that is only a valid
  name with no `=` stays in the field as typed. Checked in a real Jupyter
  Notebook 7 with widget-state saving on, light theme only.
- **Automatic staging never treats the home directory as a project.** With
  the home directory as the working directory and no git repository, a
  constant such as `"~/.kaggle/kaggle.json"` in an installed library was
  uploaded.
- **A symbolic link in a parent directory no longer hides a credential from
  staging** (`keys -> ~/.ssh`, then `keys/aws-prod` or `keys`).
- **Staged copies are no longer world-readable** on the cluster.

### Removed

- **Seven unverified execution backends.** Each was implemented and none had
  ever run a job end to end against real hardware. Each has a tracking issue;
  the gate for restoring one is a real job, on real hardware, whose result
  comes back and is committed as evidence.

  | Removed | Issue | What it was |
  |-|-|-|
  | PBS | [#140](https://github.com/ContextLab/clustrix/issues/140) | `cluster_type="pbs"` — the PBS/Torque scheduler |
  | SGE | [#141](https://github.com/ContextLab/clustrix/issues/141) | `cluster_type="sge"` — Sun/Son of Grid Engine |
  | Kubernetes | [#142](https://github.com/ContextLab/clustrix/issues/142) | `cluster_type="kubernetes"`, the `k8s_*` settings, cluster auto-provisioning |
  | AWS | [#143](https://github.com/ContextLab/clustrix/issues/143) | `provider="aws"` — EC2 and EKS |
  | GCP | [#144](https://github.com/ContextLab/clustrix/issues/144) | `provider="gcp"` — Google Compute Engine |
  | Azure | [#145](https://github.com/ContextLab/clustrix/issues/145) | `provider="azure"` — Azure VMs |
  | Lambda Cloud | [#146](https://github.com/ContextLab/clustrix/issues/146) | `provider="lambda"` — Lambda Labs GPU cloud |

  Asking for one is refused with a message that says which kind of wrong it
  is; an ordinary typo still gets the did-you-mean hint:

  ```
  ClusterConfig(cluster_type="pbs")
    ValueError: cluster_type='pbs' is no longer implemented. It was removed in
    v0.2.0 because it had never been verified against real hardware. Its return
    is tracked in issue #140. Supported types are: local, ssh, slurm, huggingface.

  load_config, file containing `k8s_namespace: compute`
    ValueError: <path> contains unknown setting(s): k8s_namespace configured
    Kubernetes, which has been removed (see issue #142)

  load_config, file containing a genuine typo `cluster_hostt`
    ValueError: <path> contains unknown setting(s): cluster_hostt
    (did you mean cluster_host?)
  ```

  `validate_cluster_type()` is the single check, called from
  `ClusterConfig.__post_init__`, `configure()`, `load_config()` and the
  executor. Previously only `load_config` checked, and `submit_job` tested the
  type only after `self.connect()`.
- **The HuggingFace Spaces provider** (`provider="huggingface"`). This is not
  `cluster_type="huggingface"` (HuggingFace Jobs), which stays. `hf_hardware`
  and `hf_username` are read by `hf_jobs.py` and stay; `hf_sdk` was
  Spaces-only and is gone.
- **Every `k8s_*`, `aws_*`, `azure_*`, `gcp_*`, `lambda_*`, `cloud_*`,
  `cost_monitoring` and `hf_sdk` field** on `ClusterConfig`.
- **The cost monitoring and cloud pricing API**: `cost_tracking_decorator`,
  `get_cost_monitor`, `start_cost_monitoring`, `generate_cost_report`,
  `get_pricing_info`. They priced the removed cloud VM backends.
- Every use of conda on the cluster, the search for a matching remote
  `python3.x`, and the single-environment job script; the widget's Package
  manager, Python executable and Existing conda environment fields;
  `CLUSTRIX_TEST_SSH_ENV` and `CLUSTRIX_TEST_SLURM_ENV` in
  `scripts/verify_cluster_usecases.py`.
- The GPU branch of the environment build (`setup_gpu_enabled_venv2`), which
  replaced the caller's pinned PyTorch, TensorFlow and RAPIDS packages with
  CUDA builds it chose, and `detect_gpu_capabilities` /
  `gpu_detection_summary`, which only it used.
- `clustrix.utils.setup_remote_environment`,
  `setup_python_compatible_environment`,
  `enhanced_setup_two_venv_environment`, `validate_environment_name` and
  `config.validate_conda_env_name`.
- 1,837 lines of orphaned modules. (The issue that requested this claimed
  ~5,100 lines and named five files that do not exist on `master`.)
- `setuptools-scm` from the build requirements (the sdist had contained
  `notes/`, `.claude/` and all of `tests/`), `[tool.flake8]` from
  `pyproject.toml` (flake8 never read it), and a tracked personal
  `clustrix.yml`.
- **Tests that could not run.** 95 files: `tests/integration/` (26 modules,
  24 of which loaded a `gpu_cluster_config.yml` or `slurm_cluster_config.yml`
  the repository never contained) with its `CLUSTRIX_ALLOW_BILLABLE` guard;
  twelve `tests/real_world/` modules that loaded the same files; the
  `validation/`, `cluster_validation/` and `api_validation/` scripts; and the
  modules that could not reach a job on any cluster — they passed parameters
  `ClusterConfig` does not have, or connected with the default host-key
  policy from the empty `$HOME` every test is given. Tests of the standard
  library that sat beside them are gone as well. Nothing was ported: each
  behaviour that still exists was already tested against a real sshd and
  SLURM. `pytest tests/real_world -m real_world` against
  `scripts/setup_local_slurm.sh` ended 147 passed, 6 skipped, where it ended
  22 failed, 6 errors, 88 skipped.
- **With them:** the `integration`, `expensive`, `visual` and `ssh_required`
  markers; `--run-expensive`, `--run-visual`, `--api-cost-limit` and
  `--api-call-limit`; `tests/run_real_world_tests.py`; and the `--api`,
  `--hybrid`, `--visual`, `--expensive` and `--demo` options of
  `scripts/run_real_world_tests.py`, none of which had a test to run. Its
  `--ssh` now runs the tests that connect to a cluster. *Migration:* drop
  `--ignore=tests/integration` from any command that has it.
- **The `real-world-tests` workflow no longer builds a password sshd** for
  tests that did not exist. Its manual job runs `scripts/setup_local_slurm.sh`
  in an Ubuntu 24.04 container and then the real-world suite. Not yet run on
  GitHub: that the hosted runner behaves like the container the suite was
  developed in is inferred.
- Historical documents about features that no longer exist, which named
  tests and scripts that are gone: `docs/aws/`, `docs/gpu/`, `docs/notes/`,
  the issue-66 and issue-71 summaries, the complexity-threshold analysis,
  the finished mock-migration guide, and the `coverage_improvement` issue
  template. Git history has them.
- **`clustrix credentials migrate`.** It did nothing but print that
  1Password support had been removed.
- **`clustrix.secure_credentials`.** `SecureCredentialManager` was the inert
  remnant of the 1Password integration: every lookup returned `None` and
  `store_credential` raised. `ValidationCredentials` is now in
  `clustrix.credential_release`. *Migration:* `from clustrix.credential_release
  import ValidationCredentials`.
- **`clustrix/auth_manager.py` and `clustrix/auth_methods.py`**, which
  nothing imported. The helpers `auth_methods` re-exported
  (`hostname_matches`, `stored_credential_is_for_config`, ...) are in
  `clustrix.credential_release`; `clustrix/auth_fallbacks.py` stays.
- **The `requests` dependency**, which nothing in clustrix imports.
- **The "Local all cores" built-in widget profile.** It did the same as
  "Local (all CPUs)", the default. A saved profile of that name is kept.

### Known limitations

- **GPU paths not run:** more than three GPUs per job, more than two on
  SLURM, and any HuggingFace GPU flavor other than `t4-small`. What was run is under `@cluster(gpus=N)` in "Added".
- Only a loop at the top level of a function marked `parallel=True` is
  divided. Not every dependence between passes is noticed; see "What is not
  checked" in the parallel-loops guide.
- On `ssh` and `slurm` each piece of a divided loop is its own job; there
  are no SLURM job arrays.
- Output files a job writes are not brought back, only the return value.
  Automatic input staging does not apply to `async_submit` or to
  HuggingFace Jobs, and cannot see a path computed at run time.
- Nothing staged on a cluster is deleted automatically.
- PBS, SGE, Kubernetes and the cloud VM providers are absent (#140–#146).

## [0.1.1] and earlier

No changelog was kept. See the git history.
