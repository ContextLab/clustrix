.. _execution-model:

Execution Model
===============

This page describes what Clustrix actually does, in order, from the moment
Python reads your ``@cluster`` decorator to the moment your result comes back.
Everything here was traced in the source (``clustrix/decorator.py``,
``clustrix/utils.py``, ``clustrix/executor_core.py``,
``clustrix/executor_connections.py``, ``clustrix/executor_schedulers.py``,
``clustrix/loop_workers.py``, ``clustrix/hf_jobs.py``), and every message
quoted below is the real message the code prints.

If you only remember one thing: **the decorator does almost nothing at import
time.** All of the interesting work happens on the call.

.. contents:: On this page
   :local:
   :depth: 2


Decoration time versus call time
--------------------------------

At import time, ``@cluster(...)`` builds a wrapper with ``functools.wraps`` and
attaches the raw (un-defaulted) arguments to it as ``_cluster_config``. It does
**not** read the configuration, does not contact a cluster, does not serialize
anything, and does not inspect your function's source. The only checks made
then are on the arguments themselves: a ``cores`` that is not a positive
integer or ``-1``, and the removed ``environment=`` keyword, raise
``ValueError``.

.. code-block:: python

   import clustrix

   @clustrix.cluster(cores=8, memory="16GB")
   def analyze(x):
       return x * 2

   print(analyze._cluster_config)

That prints the arguments exactly as you passed them, with ``None`` for
everything you left out:

.. code-block:: text

   {'cores': 8, 'memory': '16GB', 'time': None, 'partition': None,
    'gpus': None, 'parallel': None, 'auto_gpu_parallel': None,
    'async_submit': None}

The consequence is that **configuration order does not matter**. Decorating
before ``clustrix.configure()`` is fine; the wrapper calls ``get_config()`` on
every invocation, so the configuration in force is the one present when you
*call* the function, not when you defined it.

Unrecognised keyword arguments are accepted by the decorator (they are stored
in ``_cluster_config``) but warned about on every call, because a silently
ignored option is worse than a rejected one:

.. code-block:: text

   WARNING clustrix.decorator: @cluster received unrecognised option(s) gpu_type;
   they have no effect. Recognised extras: data, hf_flavor, hf_timeout, no_data

The authoritative list is ``passthrough_params`` plus ``INPUT_DATA_OPTIONS``
in ``clustrix/decorator.py``; the warning prints it sorted.


The order of operations on a call
---------------------------------

1. Read the global configuration (``get_config()``).
2. Build ``job_config`` by merging decorator arguments over configuration
   defaults.
3. Decide local or remote (``_choose_execution_mode``).
4. Decide sync or async (``async_submit``).
5. On ``ssh`` and ``slurm``, stage the local input files the call names
   (:doc:`input_files`).
6. If the function is marked ``parallel=True``, divide its loop: each piece
   then goes through steps 7--11 as its own job (:doc:`parallel_loops`).
   Otherwise the whole function is one job.
7. Serialize the function, its arguments and the environment description.
8. Submit: create the remote job directory, upload the payload, build or
   reuse the remote environment, generate and submit a job script.
9. Poll for completion.
10. Download ``result.pkl``, **verify its HMAC**, then deserialize it with
    dill.
11. Clean up the remote job directory if the job succeeded and
    ``cleanup_on_success`` is set.


Steps 7--10 differ per backend; see :ref:`per-backend-divergence`.


Resource resolution
-------------------

Each of ``cores``, ``memory``, ``time`` and ``partition`` falls back to a
configuration default when the decorator left it as ``None``:

===============  =============================
Decorator arg    Config fallback
===============  =============================
``cores``        ``default_cores`` (4)
``memory``       ``default_memory`` (``"8GB"``)
``time``         ``default_time`` (``"01:00:00"``)
``partition``    ``default_partition`` (None)
===============  =============================

The fallback is written as ``cores or config.default_cores``. ``cores`` is
validated before that merge: anything other than a positive integer or
``-1`` raises ``ValueError`` at decoration time, so ``cores=0``,
``cores=-2`` and ``cores=True`` are rejected rather than absorbed -- the last of those because
``bool`` subclasses ``int`` and would otherwise be read as one worker. Any resource key still missing when a job script is
generated is filled in again by ``resolve_job_resources``.

On this machine there is one more rule. When the call runs locally and
neither ``@cluster(cores=...)`` nor a ``default_cores`` was given, ``cores``
becomes ``-1``: a divided loop uses every CPU the process may use. The
``default_cores`` nobody set holds 4, the number an ``ssh`` or ``slurm`` job
asks for, but it is a ``ClusterConfig`` default of its own type
(``clustrix.config.default_cores_were_given`` tells it apart), so a 4
written in ``configure()``, a constructor or a file is still a 4.

``queue`` is not a decorator parameter. ``@cluster(queue=...)`` lands in
``**kwargs`` and is reported as an unrecognized option. ``ClusterConfig``
has a ``default_queue`` field, but no backend reads it; a non-empty value
warns on every call. Use ``default_partition`` or ``@cluster(partition=...)``
on SLURM.

Memory strings are rewritten per scheduler by ``normalize_memory``:

.. code-block:: python

   from clustrix.utils import normalize_memory

   print(normalize_memory("8GB", "slurm"))  # SLURM wants 8G


Local or remote
---------------

``_choose_execution_mode`` answers this, in this order:

1. ``cluster_type == "huggingface"`` -> remote. This backend reaches its
   compute over an HTTP API, so it legitimately has no ``cluster_host``;
   without this rule it would fall into rule 2 and silently run on your laptop
   while reporting success.
2. No ``cluster_host`` -> **local**.
3. ``prefer_local_parallel`` is true -> local.
4. Otherwise -> remote.

Note rule 2: with the default configuration and no ``cluster_host``, a
``@cluster`` function runs on your own machine. That is the intended
development behaviour, not a failure. ``cluster_type="local"`` cannot be
given a ``cluster_host``: ``configure()``, ``ClusterConfig(...)`` and a
configuration file refuse the pair, so a local call always takes rule 2.

Before these rules, ``_refuse_a_backend_with_no_host`` checks the other
direction: a call with ``cluster_type="ssh"`` or ``"slurm"`` and no
``cluster_host`` raises rather than taking rule 2:

.. code-block:: text

   ValueError: cluster_type='slurm' is configured with no cluster_host, so
   there is nowhere to send the job. Set cluster_host
   (configure(cluster_host=...)), or configure(cluster_type='local') to run
   on this machine.

Local execution then depends on the mark:

* without ``parallel=True`` -> ``func(*args, **kwargs)``, directly, with no
  serialization at all. The function's source is not read.
* with ``parallel=True`` -> the loop was found when the decorator ran
  (``clustrix.parallelize.plan``). The code before the loop runs in the
  calling process, the loop's items are cut into ``cores`` contiguous pieces
  that run in worker subprocesses (``clustrix.loop_workers``), and what the
  passes collected is written in loop order, before the code after the loop
  runs. A loop that cannot be divided raises ``clustrix.LoopError``. When
  ``gpus`` was not given and ``nvidia-smi`` lists GPUs this process may use,
  each worker is started with one of them in ``CUDA_VISIBLE_DEVICES``, in
  turn. See :doc:`parallel_loops`.

With ``async_submit=True`` the same happens on a thread of a shared pool and
the call returns a handle at once; ``handle.get_result()`` waits for it.
The pool is shared by the whole process, but each job runs under a copy of
the configuration taken when it was submitted (``copy.deepcopy`` in
``submit_job_async``), so a ``load_config`` or ``configure`` between two
async calls applies to the second, and one made while a job waits in the
queue does not change where that job runs. An async ``huggingface`` call
runs on HuggingFace Jobs, as a direct one does: having no ``cluster_host``
does not make it local. With ``cleanup_on_success`` (the default) the pool
forgets a job once it has finished, so its result is not held for the life
of the process.

Serialization
-------------

``serialize_function(func, args, kwargs)`` produces a plain dict. This is the
payload every backend receives:

.. code-block:: text

   function:               <213 bytes>       # the function, by value
   function_source:        None              # inspect.getsource(func), or None
   args:                   <16 bytes>
   kwargs:                 <21 bytes>
   local_modules:          None              # project modules imported in a body
   requirements:           <130 packages>    # name -> version of your environment
   required_packages:      {...}             # what the payload itself imports
   imported_distributions: ['dill']
   func_info:              {'name': 'demo', 'job_name': 'demo',
                            'module': '__main__', 'file': None, 'source': None}
   python_version:         '3.12.11 (main, Oct  7 2025, 15:53:48) [Clang 20.1.4 ]'
   working_directory:      '/path/where/you/called/it'

.. warning::

   **A project module is sent with its current state.** A module of your
   project that the job's code references is sent with the job as it is in
   your process at that moment: every attribute it holds, whether its file
   sets it or your code set it at run time. A secret held in such a module's
   globals (a token, a password, an API key) is therefore written into the
   job's files on the cluster. Keep secrets out of module globals: read them
   inside the function, or pass them with ``environment_variables`` (which
   clustrix keeps out of saved configuration files).

``function``, ``args`` and ``kwargs`` all go through the same private helper,
``_dumps_by_value``. Arguments get the same treatment as the function on
purpose: stdlib pickle stores a class by qualified name, so passing an instance
of a class defined in your ``__main__`` would fail on the worker with
``Can't get attribute 'Point'``.

How ``_dumps_by_value`` chooses a serializer
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

1. Walk the object graph (``_walk_referenced_modules``) and split every module
   it reaches into *project-local* and *installed*.

   ``_is_local_module`` calls a module local when its file (or, for a PEP 420
   namespace package, its ``__path__``) is not under the standard library, a
   ``site-packages``/``purelib``/``platlib`` directory, or the user site
   directory. ``__main__`` and ``clustrix`` itself are always excluded:
   ``__main__`` is serialized by value anyway, and shipping a copy of clustrix
   would bloat every payload for nothing.

   The walk is bounded at 2,000,000 nodes. Exceeding that raises
   ``WalkTooLargeError`` and the submission is refused -- not knowing what a
   payload needs is not the same as knowing it needs nothing.

2. Refuse the job if any *installed* module it reaches belongs to a
   distribution the cluster cannot install (see
   :ref:`environment-replication`).

3. If there are project-local modules, register them with
   ``cloudpickle.register_pickle_by_value`` (under a lock and a refcount,
   because that registry is process-global and ``AsyncClusterExecutor``
   serializes on a thread pool) and use ``cloudpickle.dumps(obj, protocol=4)``.
   **There is no fallback in this branch.** Falling back to a by-reference
   payload would produce exactly the ``ModuleNotFoundError`` the branch exists
   to prevent, minutes later, on the cluster. Instead the failure is reported
   here, with the offending object located by ``_unpicklable_location``:

   .. code-block:: text

      RuntimeError: Cannot serialize this job: something it reaches cannot be
      pickled (cannot pickle 'socket' object). Locks, open files, sockets and
      database handles cannot cross to a worker. Create it where it is used
      instead of capturing it, or install the package on the cluster so the
      worker imports it rather than receiving a copy.

4. If there are no project-local modules, try in order:
   ``dill.dumps(obj, protocol=4, recurse=True)``, then plain ``dill.dumps``,
   then ``cloudpickle.dumps``. If all three fail the submission raises
   ``RuntimeError``; stdlib ``pickle`` is never used, because it stores a
   function by name and a fresh interpreter has no ``__main__`` to find it
   in.

   ``recurse=True`` is the important one: plain ``dill.dumps(func)`` captures
   closure cells but **not** ``func.__globals__``, so a function that calls a
   module-level helper serializes fine and then dies on the worker with
   ``NameError: name '_helper' is not defined``. ``recurse=True`` walks the
   globals the body actually names and bundles them.

   The silent-degradation risk of this fallback chain is real and is documented
   in :ref:`limitation-unsendable`.

Source code is *metadata*, not the mechanism
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``function_source`` and ``func_info["source"]`` come from
``inspect.getsource(func)`` and are ``None`` when it fails (REPL, notebook
cell, ``exec``). They are only a last-ditch fallback for the worker if binary
deserialization fails. A function with no readable source still serializes and
still runs correctly -- what you lose is the source-based *analysis* features.
See :ref:`limitation-sourceless`.

.. _environment-replication:

Environment replication
-----------------------

``get_environment_requirements()`` reads ``importlib.metadata`` directly -- not
``pip freeze``, not ``uv pip freeze``. Those two disagree about the same
environment (uv renders conda-built distributions as ``name @ file://...``,
pip renders them as ``name==version``), so whichever happened to be on
``PATH`` changed both the requirement set and the environment cache key for a
machine whose environment had not changed at all. Metadata gives the same
answer every time.

The scan is cached in-process, keyed on ``tuple(sys.path)``.

Distributions that cannot be recreated elsewhere are **excluded** from the
requirement map and reported separately by
``get_unreproducible_requirements()``. Three cases qualify:

* installed in editable mode (``direct_url.json`` with ``dir_info.editable``);
* installed from a VCS checkout (``direct_url.json`` with ``vcs_info``);
* present only as a source checkout -- a bare ``.egg-info`` outside every
  installed root, which is what ``setup.py develop`` leaves behind.

A ``name @ file:///.../work`` line from conda is **not** one of these: conda
records the build directory it compiled from, but the artifact landed in
site-packages like any other wheel and ``name==version`` reinstalls it.
Treating those as unreproducible would strip roughly a third of a conda
environment out of the mirrored requirement set for no reason.

If your function reaches into one of those packages, submission is refused
immediately, naming the package:

.. code-block:: text

   RuntimeError: This function uses package(s) that cannot be installed on the
   cluster: mylib (installed in editable mode from file:///home/me/src/mylib).
   clustrix mirrors your environment with `pip install name==version`, which for
   these would install something other than what you are running. Publish the
   package, vendor the code into your project directory so clustrix can send it
   by value, name where the cluster can install it from in `cluster_packages`, or
   list it in `excluded_packages` if the remote job genuinely does not need it.

You can see the same information before you submit:

.. code-block:: python

   from clustrix.utils import (
       get_environment_requirements,
       get_unreproducible_requirements,
   )

   reqs = get_environment_requirements()
   print(type(reqs), "packages will be mirrored:", len(reqs) > 0)
   for name, reason in get_unreproducible_requirements().items():
       print("cannot be reinstalled remotely:", name, "--", reason)

The content-addressed environment cache
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Remote environments are named after *what is in them*, not after the job.
``_environment_key`` hashes:

* ``ENVIRONMENT_RECIPE_VERSION`` (currently ``"4"``),
* the Python version,
* every ``name==version`` in the requirement map,
* ``replicate_local_environment``,
* ``excluded_packages``,
* ``cluster_packages``,
* ``venv_post_install_commands``,

and renders the first 12 hex digits as ``py<version>_<digest>``. The two
environments are the directories
``<remote_work_dir>/envs/<key>/venv1_serialization`` and
``<remote_work_dir>/envs/<key>/venv2_execution``.

.. code-block:: python

   from clustrix.config import ClusterConfig
   from clustrix.utils import ENVIRONMENT_RECIPE_VERSION, _environment_key

   cfg = ClusterConfig()
   key_a = _environment_key("3.11", {"numpy": "1.26.4"}, cfg)
   key_b = _environment_key("3.11", {"numpy": "1.26.3"}, cfg)
   print("recipe version:", ENVIRONMENT_RECIPE_VERSION)
   print("same requirements reuse one environment:",
         key_a == _environment_key("3.11", {"numpy": "1.26.4"}, cfg))
   print("different requirements never share one:", key_a != key_b)

Two consequences:

* The second job with the same requirements reuses the first job's
  environments. Building them per job cost roughly ten minutes each on a shared
  filesystem, every time, and left them behind.
* ``ENVIRONMENT_RECIPE_VERSION`` must be bumped whenever the *recipe* changes,
  because the key hashes the inputs. Without it a policy change leaves every
  existing environment matching its old key, so the cache serves a stale
  environment forever.

An environment is only reused if ``<remote_work_dir>/envs/<key>/`` contains
``.clustrix_ready``, which the build script writes after its last install and
its last post-install command. The directory alone proves nothing: a build
that stopped part-way leaves one behind, and the next job rebuilds it. A build
holds a lock on ``<remote_work_dir>/envs/<key>/.lock``, so two jobs that need
the same environment at the same moment build it once.

.. _two-venv:

The two-venv model
------------------

This is the part of Clustrix that is most often misunderstood, so it is worth
being precise.

``setup_two_venv_environment`` builds **two** environments on the cluster:

* **VENV1 -- the serialization environment.** Contains ``dill`` and
  ``cloudpickle`` and nothing else. It never rebuilds your objects: the first
  program unpacks the envelope and hands the function, argument and module
  bytes on to VENV2 unchanged, and the last one signs the result bytes VENV2
  wrote.
* **VENV2 -- the execution environment.** A mirror of your local environment:
  every ``name==version`` from ``get_environment_requirements()`` (minus
  ``excluded_packages``), plus ``cluster_packages``, plus any
  ``venv_post_install_commands``. Your function runs here.

Both run your **local** Python minor version, and neither uses anything
installed on the cluster. The build script
(``clustrix.utils.environment_build_script``) does this, in order:

1. Downloads `uv <https://docs.astral.sh/uv/>`_ |uv_version| from its GitHub
   release into ``<remote_work_dir>/tools/`` and checks the archive's SHA-256
   against the digest recorded in ``clustrix.utils.UV_ARCHIVES`` (Linux and
   macOS, x86_64 and arm64). A host that has neither ``curl`` nor ``wget``, or
   that cannot reach GitHub, is sent the archive instead: the submitting
   machine downloads it, checks the same digest, and uploads it over SFTP.
2. Has uv download a CPython of your minor version into
   ``<remote_work_dir>/tools/python``. ``UV_PYTHON_PREFERENCE=only-managed``
   is set, so an interpreter the host already has is not used.
3. Creates the two virtualenvs from that interpreter and installs into them.

uv's cache is ``<remote_work_dir>/tools/uv-cache`` and ``UV_NO_CONFIG=1`` is
set, so the build reads and writes nothing outside ``remote_work_dir``. A
conda, a ``python3.x`` or a uv that the host has is not looked for.
``module_loads`` and ``pre_execution_commands`` still run in the job script,
before the function does.

.. |uv_version| replace:: 0.13.10

A package that cannot be installed on the cluster
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The mirrored pins are installed as one set. If that fails -- a package
installed locally has no build for the cluster's platform, for example -- each
pin is installed on its own, without its dependencies, and the ones that fail
are recorded and logged by name in a warning. The pins that did install are
then installed once more as a set so that their own dependencies are present.

What happens next depends on the job:

* If the code that runs remotely imports one of the skipped packages, the
  submission raises ``RuntimeError`` naming it, and no job is submitted.
* Otherwise the job is submitted and runs without that package.

``excluded_packages`` removes a package from the set before any of this.

Why two environments
~~~~~~~~~~~~~~~~~~~~~~~~

Because the environment that can *read the payload* and the environment that
can *run the function* have different requirements, and forcing them to be the
same environment means either the deserializer is missing or the user's
packages are.

VENV1 needs exactly dill and cloudpickle, at versions that match the sender.
VENV2 needs whatever your function imports -- possibly hundreds of packages,
possibly a GPU build of PyTorch -- and must not have its dependency resolution
disturbed by clustrix's own needs.

The three programs
~~~~~~~~~~~~~~~~~~~~~~

``generate_two_venv_execution_commands`` emits three separate ``python -c``
programs into the job script, communicating through files in the job
directory:

.. code-block:: text

   VENV1  read function_data.pkl        -> write function_deserialized.pkl
   VENV2  read function_deserialized.pkl -> run it -> write result_raw.pkl
   VENV1  read result_raw.pkl           -> write result.pkl + result.pkl.hmac

You can print the real commands without a cluster:

.. code-block:: python

   from clustrix.utils import generate_two_venv_execution_commands

   env = "/scratch/me/jobs/envs/py311_abc"
   lines = generate_two_venv_execution_commands(
       env + "/venv1_serialization", env + "/venv2_execution"
   )
   print("\n".join(lines[:8]))

which prints:

.. code-block:: text

   # Two-venv approach for cross-version compatibility
   # VENV1: Serialization/deserialization with compatible Python
   # VENV2: Function execution with proper environment

   # Step 1: Use VENV1 to deserialize function data
   . /scratch/me/jobs/envs/py311_abc/venv1_serialization/bin/activate || exit 1
   python -c "
   import os as _os

Never stdlib pickle
~~~~~~~~~~~~~~~~~~~~~~~

Every handoff in that chain binds ``_ser`` to ``dill``, falling back to
``cloudpickle``, and **raises if neither is importable**:

.. code-block:: text

   RuntimeError: clustrix needs dill (or at least cloudpickle) in this
   environment: the function, its arguments and its result are exchanged as dill
   bytes, which stdlib pickle cannot read. Install it on the cluster (pip install
   dill) and re-submit.

There is a deliberate asymmetry here that has broken this path before. Stdlib
pickle serializes a function *by qualified name*: it writes down
``__main__.analyze`` and expects the loading interpreter to be able to import
it. A fresh remote interpreter cannot -- there is no ``__main__.analyze``
there -- so the payload fails with ``AttributeError: Can't get attribute
'analyze' on <module '__main__'>``. Since almost every function you decorate is
defined in your ``__main__``, this affected essentially every job. Dill and
cloudpickle serialize by *value* instead, embedding the code object, so a fresh
interpreter can rebuild the function without importing anything.

Falling back to stdlib pickle in these stages was therefore never a graceful
degradation -- pickle cannot even read the dill bytes the previous stage wrote,
and the job died somewhere inside the unpickler naming neither the missing
package nor the real cause. The same rule applies on the receiving end:
``result.pkl`` is loaded with ``dill.loads``, because replaying dill's
reconstruction opcodes through stdlib pickle builds a *fresh* class for
anything defined in your ``__main__``, so a returned instance failed
``isinstance()`` against the very class that defined it.

A failed environment build is an error
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Each step of a build (uv, the Python, the two environments, the package
install, done) is logged at ``INFO`` as it starts, with the time taken so far,
and a step that runs on for a minute is reported as still running; the first
line says how many packages will be installed and which setting chose them.

If the environment build fails, the submission raises that error with the
build's output. If it exceeds ``venv_setup_timeout`` the submission
raises ``TimeoutError``, after stopping the build on the cluster; the message
names what was being built and what to try. If the
connection ends while the build is running the submission raises
``ConnectionError``, which says nothing about the build. There is no fallback to another
environment, and no setting that runs a job outside the two clustrix builds.

A build that did not finish is never used: an environment counts as built
only once its ``.clustrix_ready`` marker is written, at the very end, and the
next attempt recreates an unmarked one. uv's cache under
``<remote_work_dir>/tools/uv-cache`` keeps every package that finished
downloading, and the recreated environment is linked from it; a package that
was still downloading starts over (uv cannot resume one), and the partial copy
it left in the cache is removed by the next build (``uv cache prune``, which
waits for any other build using the cache). On a test cluster a full mirror
built cold in 317 s; cut off at 120 s, the retry took 439 s, most of it the
large CUDA wheels that had not finished. The build is not resumed in place,
because a package that was being unpacked when the build was stopped may be
incomplete. Installing
the detected packages first and the rest of the mirror later, while jobs
run, is not done either: a job would see the environment change under it,
and the environment's key would no longer name its contents.

``torch_index`` decides where a mirrored ``torch``, ``torchvision`` or
``torchaudio`` comes from. With ``"cpu"`` it is PyPI's version without its
local label (``2.15.0+cu132`` here is ``2.15.0``) from PyTorch's CPU-only
index (``https://download.pytorch.org/whl/cpu``), and the ``nvidia-*``,
``cuda-*`` and ``triton`` distributions that nothing else in the set requires
are left out: PyPI's Linux build carries several GB of them, which a host
without a GPU cannot use. If the CPU index cannot provide it (unreachable, no
such version) the build goes on with the packages as mirrored and says so in
a WARNING. ``"pypi"`` installs torch as pinned. The default, ``"auto"``, is
``"cpu"`` on an ``ssh`` host where ``nvidia-smi -L`` -- run after
``module_loads``, and given 20 seconds -- lists no GPU, and ``"pypi"``
everywhere else, including when that probe fails or does not answer. On
``slurm`` it is ``"pypi"`` because the environment is built on the login
node, which often has no GPU when the compute nodes do; set
``torch_index="cpu"`` for a cluster without GPUs.

What is installed
~~~~~~~~~~~~~~~~~

With ``replicate_local_environment=True`` (the default on ``ssh`` and
``slurm``, but not on ``huggingface``) the execution
environment mirrors every reproducible distribution installed locally. With
``False`` it contains only the packages the job was found to need: those the
serialized function, its arguments and the project code shipped with it
import, closed over their dependencies. In both cases the environment is
keyed by its contents under ``<remote_work_dir>/envs/`` and reused.

The worker's Python is always your minor version, because clustrix downloads
it. The cluster needs to be one of the platforms uv is pinned for (Linux or
macOS, x86_64 or arm64) and needs ``bash``, ``tar`` and either ``sha256sum``
or ``shasum``.


The job directory and the signing key
-------------------------------------

For every SSH-reachable backend, ``_stage_job_directory`` does this:

1. Resolve ``remote_work_dir`` (expanding a leading ``~/`` via ``echo $HOME``,
   because SFTP does not expand ``~`` and would create a directory literally
   named ``~``), then check it on the cluster and take its physical path
   (``ConnectionManager.verified_work_root``; see :ref:`work-root-check`).
   The job directory is made in that physical path, and every later step
   uses it.
2. ``mkdir -m 700`` the job directory itself.
   The exclusive create is deliberate. ``mkdir -p`` succeeds on a directory
   somebody else already owns, so on a world-writable work directory an
   attacker who could predict the name would pre-create the directory and
   receive the signing key into it. Names are ``job_<unix-time>_<8 hex
   chars>``, and the hex is what makes them unpredictable.
3. Write a fresh 64-hex-character key to ``.clustrix_result_key`` with mode
   0600, **over SFTP** -- writing it with ``printf ... > file`` would put the
   secret in a remote command line, readable from ``ps`` by any user on the
   login node.
4. ``pickle.dump`` the ``func_data`` dict (the outer dict only; its inner
   values are already dill/cloudpickle bytes) and upload it as
   ``function_data.pkl``.

.. _work-root-check:

The work-root check
~~~~~~~~~~~~~~~~~~~

Every ``job_*`` directory, its payload and signing key, and the
``auto_stage`` input store (``<remote_work_dir>/data/``) are made in
``remote_work_dir``. ``verified_work_root`` runs one shell program on the
cluster (``clustrix.work_root.facts_script``) that:

1. creates the directory if it is absent, every level it creates 0700
   (``umask 077``);
2. resolves it through every symbolic link (``cd -P`` and ``pwd -P``) and
   uses the result from then on, so a link changed after the check changes
   nothing that follows;
3. prints, for the resolved directory and each ancestor up to ``/``,
   ``ls -ldn``, the filesystem type (``stat -f``, ``df -T``), and the output
   of ``getfacl`` and ``nfs4_getfacl`` where installed (``ls -le`` on
   macOS); and who this account
   is (``id``, and ``getent group`` for its primary group). Every line
   carries a random per-call token, so nothing else the host prints is
   taken for a fact.

``clustrix.work_root.judge`` then decides on the client. A directory is
*writable by others* when someone who is neither this account, nor root,
nor an administrator root delegated to can create, delete or rename entries
in it. The work directory must be this account's; each ancestor this
account's or root's; and none writable by others, where:

* **Group write** is harmless when the group is this account's private
  group (its primary group: ``getent group`` exited 0, naming it as the
  account, and listed no member; a failed lookup proves nothing, and a
  listed member refuses), or, on an ancestor whose owner is uid 0, when the
  group is not gid 0, this account is not in it and this account is not
  root: root delegated that directory to it. Group write by any other
  group this account is in is refused.
* **Other write** is refused, except on an ancestor with the sticky bit
  (``/tmp``), which is then not judged by its ACL.
* **A POSIX ACL** (``ls`` shows ``+``) is read with ``getfacl``, the rights
  left after the mask: write for a named user other than this account or
  root is refused; for a named group, unless it is the private group; for
  the owning group, by the group rule above. On any NFS mount, and where
  the output has no named or mask entry (no ACL at all), the ACL counts as
  unread: what ``getfacl`` shows can still refuse but never trust, nor make
  a barrier. A directory is on NFS when ``stat -f`` or ``df -T`` says so;
  ``df``'s type is read from the right, past the numeric columns, and when
  the two disagree, or ``df`` printed something unreadable, the version is
  taken as unknown. On any NFS a directory whose NFSv4 ACL was not read
  counts as unread, and is no barrier, whatever ``ls`` shows.
* **A macOS ACL** (``+`` or ``@``) is read with ``ls -le`` (an
  ``inherited`` entry is read as such): an allow entry granting ``write``,
  ``append``, ``add_file``, ``add_subdirectory``, ``delete``,
  ``delete_child``, ``writesecurity`` or ``chown`` to anyone but this
  account or root is refused -- on a sticky ancestor, one granting
  ``delete``, ``delete_child``, ``writesecurity`` or ``chown``. ``@`` with
  no listing, or ``+`` whose listing has no entry, counts as unread.
* **On NFS, the NFSv4 ACL decides** when ``nfs4_getfacl`` reads one; the
  mode bits, a lossy view of it, are not used. An Allow ACE (not
  inherit-only) granting
  write, append, delete-child, delete, write-ACL or write-owner (``w``,
  ``a``, ``D``, ``d``, ``C``, ``o``) is refused unless it is ``OWNER@``;
  ``GROUP@`` passing the group rule; the private group named; on an
  *ancestor* (never the work directory) and when this account is not root,
  a named group (``g`` flag) this account is not in, compared with ``id
  -Gn`` without regard to case -- delegation by that ancestor's owner, root
  or this account, who alone (or whoever they gave write-ACL) could have
  added the ACE; or this account or root named. On the work directory
  such a group is a writer. ``EVERYONE@`` and every other ``...@`` principal
  are refused, and so are named groups that hold everyone whether or not
  ``id -Gn`` lists them (``Authenticated Users``, ``Domain Users``,
  ``Everyone``, ``Users``, ``Domain Computers``, ``Interactive``,
  ``Network``, ``Anonymous Logon``, ``nobody``, ``nogroup``, ``Batch``,
  ``Dialup``, ``This Organization`` and similar, compared without spaces,
  ``_`` or ``-``), an empty name, an unmapped number and a SID. For these
  and for membership, names are compared with any ``DOMAIN\`` prefix and
  ``@DOMAIN`` suffix removed, on both sides, which can only refuse more; a
  principal carrying a domain is never taken for this account, root or its
  private group, because the domain cannot be verified, and a bare one only
  when it matches exactly, case included. Where ``getent group`` resolves any group the ACLs name, a
  named group it does not resolve is refused; where it resolves none (as
  for directory-service groups on some hosts), the membership rule alone
  decides. Deny ACEs are ignored, which can only refuse more.
* **A traversal barrier**: below an ancestor that only its owner can search
  (no ``x`` for group or others in the mode, and none for anyone but the
  owner in its ACL), group write on the ancestors in between is not
  refused, because no one else can reach them. Other write still is, and
  the work directory itself is judged whatever is above it, because what is
  in it is run. A directory whose ACL went unread is never a barrier.

Anything the program printed that cannot be read -- an ACE with an unknown
letter, a missing ancestor, a malformed ``ls`` line, a line after the first
fact that is not one, no group list from ``id -G`` or ``id -Gn`` (or
either failing: not being in a group is what root delegation and a named
group's trust rest on) -- refuses, and so does a path holding a control or
line-separator character, before anything is sent and again once the host
has resolved it. Only once
the directory is accepted is it made 0700 (a second command), so a
directory another account owns is never changed; no ancestor is ever
changed.

Where ``ls`` shows an ACL that its tool (``getfacl``; ``nfs4_getfacl`` on
NFS) cannot read, the check goes on, judging the mode bits, and a WARNING
names the path and the host, once for each in a Python process:

.. code-block:: text

   <path> on <host> has an ACL that could not be read (no getfacl or
   nfs4_getfacl there), so whether another account can write to it was not
   checked.

A refusal raises ``clustrix.work_root.WorkRootRefused`` (a
``RuntimeError``) whose message is the reason, for example:

.. code-block:: text

   clustrix: the work directory /proj/lab/clustrix can be written to by other
   users (mode drwxrwx---: group 5012). Set remote_work_dir to a directory
   of your own.

The other refusals name the directory and what grants the write, and end
the same way: one that is not this account's (``... is not this account's,
so nothing in it can be trusted.``), an ancestor another account owns
(``..., above the work directory ..., belongs to another account, which
could replace it.``), and a writable ancestor (``..., above the work
directory ..., can be written to by other users (<mode, ACL entry or
ACE>) ..., so it could be replaced.``; ``without the sticky bit`` follows
the mode).

The input store is made inside the physical path the check printed. Before
its mode is changed, ``auto_stage`` checks that this account owns it
(``[ -O ... ]``); one that belongs to another account is refused with
``clustrix: the input store <path> belongs to another account, remove it``.

The ``tools/`` and ``envs/`` directories under ``remote_work_dir``, and the
environment under ``envs/`` a job is about to use, are judged by this same
check before the environment build runs, each as a work directory of its
own, and more strictly, because what is in them is run as it stands. The
private group is trusted on no directory, the ancestors included, because
that no other account has it as primary group cannot be proven (below a
home only its owner can search, the traversal barrier still excuses the
ancestors' group write). On the directory itself no group's or other
write is trusted; an ACL that cannot be read counts against it; and it
must not be a link, because the build uses the path it was given.

Such a directory is not refused, nor made 0700 and reused. It is renamed
to ``<name>.untrusted-<UTC time>-<random>``, a WARNING says why and that
the renamed one may be deleted, and a new one is made 0700 and checked
again; the build then starts afresh in it. Every environment is built
with what is in ``tools/``, so when ``tools/`` is replaced ``envs/`` is
moved aside first. And ``tools/`` holds a random id made once with it
(``.clustrix_generation``), which each environment records
(``.clustrix_tools_generation``): an environment that holds anything but
not this id -- built before a ``tools/`` was replaced by a process that
died before it moved ``envs/`` aside, or by a clustrix that wrote no id --
is moved aside and built again. Its parent is the work root,
already proven private, so no one else can make or swap what is renamed.
So an ``envs/`` that is 0775 with the account's private group costs one
rebuild, and one a shared group can write is never used. A problem above
the directory is not fixed by renaming it, and refuses, as does a new
directory that fails the check (an ACL inherited from the parent that
cannot be read, for one). The build script then checks again that each is
this account's and writable by neither group nor others, which after the
chmod holds, so it refuses only a directory changed between the two.

Root delegation (a root-owned ancestor whose group is not gid 0 and not one
of this account's, or an NFSv4 named-group ACE on an ancestor) is never
trusted when the account is root, and never applies to a work directory
itself.


The job script
--------------

``create_job_script`` dispatches on cluster type to ``_create_slurm_script``
and ``_create_ssh_script``. Anything else raises
``ValueError: Unsupported cluster type: ...``. Both share
``environment_setup_lines`` and ``job_execution_lines``.

.. code-block:: python

   from clustrix.config import ClusterConfig
   from clustrix.utils import create_job_script

   cfg = ClusterConfig(
       cluster_type="slurm",
       cluster_host="hpc.example.edu",
       username="me",
       module_loads=["python/3.9"],
       environment_variables={"OMP_NUM_THREADS": "4"},
   )
   # A submission passes the environments it built to the script
   # generator; without them create_job_script raises. They are an
   # argument, not a field of the shared configuration, so two submissions
   # at once cannot write each other's.
   env = "/home/me/.clustrix/jobs/envs/py312_0123456789ab"
   venv_info = {
       "venv1_path": env + "/venv1_serialization",
       "venv2_path": env + "/venv2_execution",
   }
   script = create_job_script(
       "slurm",
       {"cores": 8, "memory": "16GB", "time": "02:00:00"},
       "/home/me/.clustrix/jobs/job_1",
       cfg,
       venv_info=venv_info,
   )
   print("\n".join(script.splitlines()[:7]))

Real output:

.. code-block:: text

   #!/bin/bash
   #SBATCH --job-name=clustrix
   #SBATCH --output=/home/me/.clustrix/jobs/job_1/slurm-%j.out
   #SBATCH --error=/home/me/.clustrix/jobs/job_1/slurm-%j.err
   #SBATCH --cpus-per-task=8
   #SBATCH --mem=16G
   #SBATCH --time=02:00:00

After the directives come, in order: the ``EXIT`` trap that writes
``job.exit`` when the script ends, the line that takes the result-signing key
off the disk, the ``module load`` lines (each stops the job if it fails), the
``export`` lines, the pre-execution commands, ``cd`` to the job directory,
and the three programs of :ref:`two-venv`.

``--job-name`` is ``clustrix`` here only because ``create_job_script`` was
called directly, with no function. A job submitted through ``@cluster`` is
named after the function, reduced to letters, digits and ``_ . -`` and cut to
48 characters, so ``squeue`` and ``sacct`` say which analysis a row belongs
to. A piece of a divided loop is named after the function the loop is in:
``sweep_thresholds.loop``. The number of the piece is not part of the name.

Three settings are pasted into that script unquoted, because quoting would
break what they mean, and are therefore validated instead:

* ``module_loads`` -- ``module`` is a shell function and the module name is its
  bare argument. Entries must match ``[A-Za-z0-9._:/=+,@%-]+``.
* ``environment_variables`` keys -- ``export NAME=`` needs the bare name.
  Values beside them *are* quoted with ``shlex.quote``.
* ``pre_execution_commands`` -- shell commands by definition, passed through
  unchanged. A user who writes a command there is asking for it to run.

.. code-block:: python

   from clustrix.utils import validate_shell_fragment

   try:
       validate_shell_fragment("module_loads", "python; rm -rf /")
   except ValueError as exc:
       print(type(exc).__name__, "raised as expected")

The refusal reads:

.. code-block:: text

   ValueError: clustrix config module_loads='python; rm -rf /' cannot be used: it
   is written into a generated job script at a place that must stay unquoted (a
   scheduler directive or a module-load line), so a shell metacharacter there
   would run as a command. Allowed characters are letters, digits and
   . _ : / = + , @ % -

The result-signing key is not written into ``job.sh``, which is
world-readable on some shared filesystems. It arrives as the 0600 file
``.clustrix_result_key`` in the job directory, and the first line of the
script that runs the job (``result_key_capture_line``) reads it into a shell
variable that is not exported and deletes the file; if the file cannot be
deleted the job stops. The module loads, the pre-execution commands and the
first two stages therefore run with no key in their environment or on disk.
Only stage 3 signs: after stage 2's process has exited, the script hands it
the key on file descriptor 3 (``exec 3<<<"$_clustrix_key"``), and it signs
``result.pkl`` -- or, when an earlier stage failed, the ``error.pkl`` that
stage left. Stage 3 runs whether or not the earlier stages succeeded, and the
script ends with the failed stage's exit status. What this leaves open is in
:doc:`limitations`.

``environment_variables`` travel the same way, because their values may be
secrets: they are written as the 0600 file ``.clustrix_environment`` in the
0700 job directory (created exclusively, ``chmod`` before the first byte),
never into ``job.sh``. The script sources the file and deletes it before
the pre-execution commands run, whether or not every export succeeded; then
a failed export (a read-only variable, say) stops the job. The script's EXIT
trap deletes the file too, so a script that ends before reaching that line
-- a module load that fails, say -- does not leave it behind.
``plain_environment_variables`` are declared not secret and stay inline.

Two consequences. A job that never starts at all -- cancelled while
pending, or refused by ``sbatch`` -- leaves the file in its job directory,
readable only by your account, until you delete the directory; nothing
deletes it automatically. And the values cannot be given to the same script
twice: a SLURM job carrying them is submitted with ``#SBATCH --no-requeue``,
and a rerun of the script by any other means fails at the start, saying the
file is gone and to resubmit.


Polling, verification, and the result
-------------------------------------

``wait_for_result`` polls ``check_job_status`` until the status is
``completed`` or ``failed``. The first check is one second after submission
and each later wait is 1.5 times the one before, up to ``job_poll_interval``
(default 30), which is the ceiling rather than the interval. A short job
therefore returns within a second or two of finishing.

* **SLURM** -- ``squeue -j <id> -h -o %T`` while the job is queued or
  running. Once it has left the queue, the verdict comes from ``job.exit``,
  which the job script's ``EXIT`` trap writes last, read over the executor's
  own connection and judged as for SSH below. A job that never wrote
  ``job.exit`` is looked up with ``sacct``; with no answer there its status
  is ``unknown``.
* **SSH** -- the job script runs under a wrapper that writes its exit status
  to ``job.exit`` after everything else. One remote command reads
  ``job.exit``, or else asks whether the wrapper process is still alive. Exit
  status 0 with a ``result.pkl`` is ``completed``; any other exit status, exit
  status 0 without ``result.pkl``, or a process that is gone without writing
  ``job.exit`` is ``failed``.

On ``completed``, the result path is downloaded, and then -- **before** any
deserialization -- ``_verify_result_signature`` reads ``result.pkl.hmac`` from
the job directory and checks it against the key recorded at submission.

This matters because ``dill.loads`` executes code. The result file arrives from
a remote host over a shared filesystem, so it is not something to open on
trust. Verification is done by one function, ``verify_signed_payload``, and it
has exactly three refusals:

.. code-block:: python

   from clustrix.utils import verify_signed_payload, PayloadAuthenticationError

   for tag, key in [("abc", None), ("", "k" * 8), ("deadbeef", "k" * 8)]:
       try:
           verify_signed_payload(b"payload", tag, key, "Job slurm_1234")
       except PayloadAuthenticationError as exc:
           print(type(exc).__name__, "->", str(exc).split(".")[0])

The three real messages:

.. code-block:: text

   PayloadAuthenticationError: No result-signing key is recorded for Job
   slurm_1234, so what it produced cannot be authenticated. Refusing to
   deserialize it: loading a pickle executes code. Re-run the job from this
   process, which records a key at submission.

   PayloadAuthenticationError: Job slurm_1234 produced a payload with no
   signature. Refusing to deserialize it: loading a pickle executes code, and an
   unsigned payload cannot be told apart from a file someone else wrote into the
   job directory.

   PayloadAuthenticationError: Job slurm_1234 payload failed its integrity
   check. Refusing to deserialize it.

Read the first one carefully: **a missing key is a refusal, not a warning.**
"No key recorded" and "forged" are indistinguishable from the caller's side, so
both are refused. The key is held in ``SchedulerManager.active_jobs`` while a
job is waited for, and on ``ssh``/``slurm`` also in the job's record
(``~/.clustrix/jobs/<key>.json``, mode 0600), which lets a later process collect
the result: an identical call, or ``clustrix.resume(KEY)``. Without a record
(HuggingFace Jobs, a redirected or untrusted configuration directory, a call
that could not be keyed) a restarted interpreter cannot reach the result.

``error.pkl`` is signed and verified exactly the same way, for the same reason:
it is also passed to ``dill.loads`` on your machine, so a failing job must not
be a cheaper way onto the submitting host than a succeeding one.

.. _result-size-limit:

How large a result may be
~~~~~~~~~~~~~~~~~~~~~~~~~

A result is read whole into memory to be verified and unpickled, so it is
bounded by ``max_result_bytes`` (default ``1000000000``, one gigabyte).

* **ssh and slurm.** ``result.pkl`` and ``error.pkl`` are read over SFTP by
  ``ConnectionManager.read_remote_file``. The size SFTP reports is checked
  before anything is transferred; the file is then read in pieces of at most
  1 MiB, counted as they arrive, and the read stops one byte past the limit,
  for a file that grew after it was measured or reports no size. Nothing is
  written to local disk.
* **huggingface.** The result is a file in the job's bucket folder. Its size is
  checked before it is downloaded, to a temporary directory. A job without a
  folder prints its result, base64-encoded, in its log.
  Only the lines of the result and error blocks are kept, with the last 30
  other lines (each cut to 2,000 characters) for the message when no result
  is found. What is kept is refused once it exceeds four times the base64
  size of a ``max_result_bytes`` result, as is any single line longer than
  that. A block whose decoded size would exceed the limit is skipped before
  decoding and refused only if no other block verifies. The HTTP stream
  inside ``huggingface_hub`` is not bounded: it assembles each line before
  clustrix sees it.

Either way ``ResultTooLargeError`` is raised, a ``RuntimeError``
subclass in ``clustrix.utils``:

.. code-block:: text

   Job 123's result.pkl is 2,000,000,000 bytes, more than
   max_result_bytes=1,000,000,000 allows, so it was not read: a result is held
   whole in memory to be verified and unpickled. Return less (write large
   output to a file on the cluster and return its path), or raise the limit
   with configure(max_result_bytes=...).

When the size is not known (the read went past the limit) the message says
``is more than max_result_bytes=... allows``.

What verification is and is not
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

It bounds trust to whoever can already read the job directory. It stops an
unrelated user on a shared filesystem, a stale file from an earlier run, and a
truncated transfer. It is **not** a defence against a wholly compromised remote
host -- that host runs your function anyway.

Errors
~~~~~~~~~~

On ``failed``, ``extract_original_exception`` downloads and verifies
``error.pkl`` and deserializes it with dill. The remote stages ship the
exception *object* under an ``exception`` key, so the original type survives
and ``except ValueError:`` fires as you would expect.

A job that ended without raising -- cancelled, killed, out of time, or
``sys.exit`` -- has no exception to hand back, and raises ``JobFailedError``
(a ``RuntimeError``, in ``clustrix.executor_scheduler_status``). Its message is
a few lines: how the job ended as far as clustrix could find out, the job
directory on the cluster, and the last lines of the job's error log. From a
real ``scancel``:

.. code-block:: text

   Job 519 was cancelled (according to sacct: state=CANCELLED by 30033 exit_code=0:0 node=vm workdir=).
   Its files and logs are in /home/clx/clustrix-realworld-tests/job_1795769288_2ca8791f on 127.0.0.1.
   Its error log:
     starting the long part
     slurmstepd-vm: error: *** JOB 519 ON vm CANCELLED AT 2026-11-27T08:48:11 ***

The whole log is the exception's ``error_log`` attribute, beside ``job_id``,
``reason`` and ``remote_dir``. When a process is killed, bash reports it by
printing the command it was running, which here is the entire generated
program; the message folds that echo into one line and ``error_log`` keeps it.

Each of the three stages writes its own ``error_<stage>.pkl`` unconditionally
but only claims the shared ``error.pkl`` if no earlier stage already did, so a
stage-1 failure is not overwritten by the cascade it causes.


.. _per-backend-divergence:

Per-backend divergence
----------------------

===================  ==================================================================
Backend              How the flow differs
===================  ==================================================================
``local``            Never submitted: it is the local route above. No SSH, no job
                     script, no venvs, no HMAC.
                     ``ClusterExecutor.submit_job`` refuses ``cluster_type="local"``
                     with ``ValueError``.
``ssh``              Full flow. ``job.sh`` runs under ``nohup`` with its output in
                     ``job.out`` and ``job.err``, and its exit status is written to
                     ``job.exit`` when it ends. Job id is
                     ``ssh_<unix-time>_<8 hex digits>``, after the job directory;
                     completion is detected from ``job.exit`` (see above).
``slurm``            Full flow. ``sbatch --parsable job.sh``; the job id is what
                     sbatch prints, without any ``;<cluster>`` suffix. Output that
                     is not a job id raises, quoting sbatch.
``huggingface``      No SSH. One ``python -c`` bootstrap runs in a container whose
                     image defaults to ``python:<your minor version>-slim``. It pops
                     ``CLUSTRIX_HMAC_KEY`` from the environment *before* pip runs,
                     installs ``dill``, ``cloudpickle`` and ``CLUSTRIX_PACKAGES``
                     (your mirrored environment plus ``cluster_packages``), then
                     runs the function and writes its result, encrypted, to the
                     job's folder in a **private bucket**. Payloads over 120 KB
                     are read from there; smaller ones are a job secret. A
                     function that raises exits 0 -- an exception is an ordinary
                     outcome, not a failed job.
===================  ==================================================================

No other ``cluster_type`` is accepted; :ref:`removed-backends` lists the
ones that are not supported.

Two things every backend does share: the payload produced by
``serialize_function``, and the rule that results are dill-serialized and
HMAC-signed before they are trusted.


Failure modes, stage by stage
-----------------------------

=========================  =======================================================
Stage                      What you see when it goes wrong
=========================  =======================================================
Decoration                 ``ValueError`` for an unusable ``cores`` or for
                           ``environment=``. Nothing else is checked.
Resource resolution        ``WARNING ... unrecognised option(s) X``; the option is
                           ignored.
Serialization              ``RuntimeError: Cannot serialize this job: ...`` naming
                           the offending object, **or** (no project-local module
                           involved) a payload from plain ``dill`` that is
                           missing an unpicklable global, which fails remotely
                           with ``NameError``.
Environment scan           ``RuntimeError: This function uses package(s) that
                           cannot be installed on the cluster: ...``
SSH connection             ``ValueError: cluster_host must be specified for
                           SSH-based clusters``; paramiko errors; an unknown host
                           key is rejected unless
                           ``ssh_host_key_policy="auto_add"``.
Job directory              ``RuntimeError`` from the work-root check
                           (:ref:`work-root-check`); ``mkdir -m 700`` failing
                           is fatal and is not retried.
Environment build          ``RuntimeError: Failed to setup two-venv environment.
                           The build script (...) ended with: <output>``, a
                           ``RuntimeError`` naming a package the job imports
                           that could not be installed, or a ``TimeoutError``
                           after ``venv_setup_timeout``. All three are raised
                           to the caller.
Job submission             Scheduler stderr; a job id that does not parse.
Execution                  The remote exception, re-raised locally with its
                           original type.
Result collection          ``PayloadAuthenticationError`` (missing key, missing
                           signature, or mismatch). Never downgraded to a warning.
                           ``ResultTooLargeError`` for a result over
                           ``max_result_bytes``.
Cleanup                    ``rm -rf <job dir>`` only runs on success and only when
                           ``cleanup_on_success`` is true, so a failed job's
                           directory is left for inspection.
=========================  =======================================================


See also
--------

* :doc:`configuration` -- every setting that changes the behaviour above.
* :doc:`limitations` -- what this model cannot do, and the workarounds.
