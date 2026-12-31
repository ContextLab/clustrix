.. _limitations:

Limitations and Edge Cases
==========================

What Clustrix cannot do, what it does differently from what you might expect,
and what to do instead. Everything on this page was checked against the code
and, where an error message is quoted, produced by running it.

.. contents:: On this page
   :local:
   :depth: 2


.. _limitation-loops:

Loop parallelisation
--------------------

:doc:`parallel_loops` is the full account. In short:

* Only a ``for`` loop, or a statement that is a single-``for`` comprehension,
  at the top level of the decorated function is considered. Not a ``while``
  loop, not a loop in a helper function, not a loop under ``if``, ``with`` or
  ``try``. At most one loop per function is divided.
* A loop is not divided when an iteration uses a value from the previous
  one, contains ``break`` or ``return``, assigns a name that is used after
  the loop, changes something the function did not create, or uses the
  global ``random``, NumPy or torch generator at all (seeding it included)
  -- in the body, or in a function of your project the body calls, read
  from its source. A value the body passes to such a function that changes
  it in place (``train_epoch(model, opt, X, y)`` calling ``opt.step()``) is
  not read-only either. :func:`clustrix.explain` names the line and the
  reason.
* Run-time checks fingerprint, around each piece, the values the loop
  reads and all the state it can reach through the functions of your
  project it calls: their module globals, closure cells, defaults and
  keyword defaults, own attributes, the modules they import (``import m``,
  ``from m import x``, ``import_module("m")`` with a literal name), and the
  ``__dict__`` of every class of your project reached (the class of each
  value reached among them); tensors with their ``.grad``. A change, a
  moved random generator (``random.Random``, NumPy ``Generator`` /
  ``RandomState``, ``torch.Generator`` when torch is loaded, the global
  ones), or an array or tensor sharing memory with what the loop collects
  into, falls back to the sequential loop. State that cannot be read (a
  queue, a lock, an open file: anything that cannot be pickled) keeps the
  loop in order, naming it, as does a value whose pickle does not keep its
  state. A project function whose source changes a module global or a
  closure variable (``global X``, ``nonlocal n``, ``STATE["n"] += 1``,
  ``next(COUNTER)``) refuses the loop before it runs.
* **No check sees state the search does not reach**: a project module
  imported by a computed name, a global reached through
  ``sys.modules[name]`` or a frame (``inspect.currentframe()``), the
  internals of the standard library and of installed packages (their module
  globals, class attributes, caches and random generators), a function's
  cache (``functools.lru_cache``, treated as code: a list a cached function
  returns and the loop appends to is each worker's own), the part of a
  library object its pickle leaves out (a ``logging.Logger`` travels as its
  name; ``LOG.setLevel(...)`` in the loop is a listed stateful call and
  keeps it in order), state held only
  by C code, a file, a database, a GPU's random state, the umask, a job's
  interpreter flags, the hash seed, torch's thread count, and a library
  function replaced by another library's (``json.dumps = orjson.dumps``).
  The settings carried to every piece, and the closed list a job's are
  checked against, are in :doc:`parallel_loops`.
* **The overlap witness catches some of that, after the pieces ran.** When
  every call the loop makes is to your project's code or to a library
  function clustrix lists as safe (``clustrix/library_calls.json``),
  and every function such a call is handed is too,
  each piece runs the next piece's first item once more after its own, with
  its output, logging and warnings thrown away, and the caller compares what
  that iteration wrote with what it wrote as the first of its own piece. A
  difference -- a list behind an ``lru_cache``, a global reached through
  ``sys.modules`` or a frame, a logger's level -- runs the loop in order.
  It looks at one iteration at each boundary between pieces: a dependence
  that does not change that iteration's result is not seen. A loop that
  calls something with effects outside the process (writes a file, opens a
  socket, starts a process, uses a database), a function whose value
  differs between processes or moments anyway (``os.getpid()``, a clock,
  ``id()``), or a function clustrix does not know gets no witness.
* **A worker imports your project's modules from their files.** A value you
  set on one before the call (``model.DT = 0.01``) is not what a helper
  reading ``model.DT`` sees in a worker. Each piece compares the state it
  can reach with the caller's, and the loop then runs in order, but only
  after the pieces have run: what they did besides computing happened
  twice. Pass such a setting as an argument instead.
* **A value of more than 100000 objects** (a list of that many lists, say)
  that the loop reads or reaches is not divided over: its state is too big
  to compare, and the loop runs in order. Side effects of that kind happen once per iteration, in an
  unspecified order, and locally in a worker process rather than in the
  caller.
* There are no SLURM job arrays. Each piece of a divided loop is a separate
  ``sbatch`` submission, at most ``max_parallel_jobs`` at once. A job costs
  seconds of submission and start-up whatever it does; a divided run whose
  jobs cost far more than their work is reported, and the next call runs
  the loop as one job.
* On ``ssh`` and ``slurm``, code before the loop that makes or changes files
  by a relative path (``os.makedirs("results")``) keeps the function one
  job, with a warning: that code would run in a job directory the pieces do
  not share.
* ``@cluster(gpus=1)`` has been run on an ``ssh`` host with eight RTX A6000s
  and on a GPU partition of a university SLURM cluster, and HuggingFace Jobs
  with ``hf_flavor="t4-small"`` computed on a ``Tesla T4`` with torch
  ``2.15.0+cu132`` (``docs/evidence/usecase-matrix.txt``). Locally, with no
  ``gpus``, a divided loop on a machine with eight RTX A6000s and 64 CPUs
  ran as 64 workers whose ``CUDA_VISIBLE_DEVICES`` were ``0`` to ``7``,
  eight each, each seeing one device. ``gpus=2`` has been run on that
  ``ssh`` host (a function with no loop saw two devices; a divided loop ran
  as 4 pieces of two), with ``cluster_type="local"`` on it (``gpus=1``: 8
  pieces of one; ``gpus=2``: 4 pieces of two; ``gpus=9`` refused), and on
  the SLURM GPU partition (a function with no loop saw two MIG instances).
  Not run: more than two GPUs per job, a divided loop with ``gpus=2`` on
  SLURM, and any other HuggingFace GPU flavor. ``auto_gpu_parallel`` does
  nothing.
* Locally, a function with no loop that can be divided runs once in the
  calling process whatever ``cores`` says, and a warning says so.

.. _limitation-input-files:

Input files
-----------

:doc:`input_files` is the full account. In short:

* Automatic staging applies to ``ssh`` and ``slurm`` only, and not to
  ``async_submit=True``.
* A path computed at run time is not found. Pass it as an argument or list
  it in ``@cluster(data=[...])``.
* A path that appears in code is staged only if it is inside the project.
  Credential files are refused. A call naming more than
  ``auto_stage_max_bytes`` stops.
* **Files a job writes are not brought back.** Only the return value is.
* Staged copies are never deleted automatically.
* A :doc:`data package <data_packages>` too large to travel inline cannot be
  read by an ``ssh`` or ``slurm`` worker.

.. _limitation-sourceless:

Functions whose source cannot be read
-------------------------------------

A function defined in the REPL, in a notebook cell, or by ``exec()``
serializes and runs correctly. Dill and cloudpickle serialize by value, so
the worker never needs the source text.

What needs the source is loop division. When the source is not available the
function runs as one unit, and :func:`clustrix.explain` says so:

.. code-block:: python

   import clustrix
   from clustrix.utils import deserialize_function, serialize_function

   namespace = {}
   exec(
       "def sourceless(n):\n"
       "    out = []\n"
       "    for i in range(n):\n"
       "        out.append(i)\n"
       "    return out\n",
       namespace,
   )
   sourceless = namespace["sourceless"]

   print(clustrix.explain(sourceless))

   data = serialize_function(sourceless, (3,), {})
   func, args, kwargs = deserialize_function(data)
   print("still runs:", func(*args, **kwargs))

.. code-block:: text

   sourceless:
     not analysed: its source is not available (could not get source code)
   still runs: [0, 1, 2]

A function defined in a Jupyter cell or an IPython prompt does have source
available, and its loop is divided.


Editable installs, git checkouts and local source trees
-------------------------------------------------------

An editable install, a ``pip install git+https://...``, or a bare ``.egg-info``
in a source tree cannot be recreated on the cluster. Their *version* exists,
but ``pip install name==version`` would install an unrelated package of the
same name off an index, or nothing at all.

Such distributions are excluded from the mirrored requirement set. If your
function actually reaches into one of them -- and clustrix knows, because it
walks the object graph and maps import names back to distributions -- the
submission is **refused at submit time**, naming the package:

.. code-block:: text

   RuntimeError: This function uses package(s) that cannot be installed on the
   cluster: mylib (installed in editable mode from file:///home/me/src/mylib).
   clustrix mirrors your environment with `pip install name==version`, which for
   these would install something other than what you are running. Publish the
   package, vendor the code into your project directory so clustrix can send it
   by value, or list it in `excluded_packages` if the remote job genuinely does
   not need it.

You can see the list before submitting:

.. code-block:: python

   from clustrix.utils import get_unreproducible_requirements

   offenders = get_unreproducible_requirements()
   print("unreproducible distributions found:", isinstance(offenders, dict))
   for name, reason in sorted(offenders.items()):
       print(" -", name, "--", reason)

**Workarounds**, in order of preference:

1. **Publish the package** (PyPI or a private index the cluster can reach) so
   ``name==version`` resolves.
2. **Vendor it into your project directory.** A module that is not under
   site-packages is classified project-local by ``_is_local_module`` and is
   shipped *by value* inside the payload -- no install required. This is why
   your own project modules already work.
3. **Add it to** ``cluster_packages`` with a spec the cluster can install
   (e.g. ``"mylib @ git+https://github.com/me/mylib@v1.2"``), which is passed
   to ``pip install`` verbatim.
4. **Add it to** ``excluded_packages`` if the remote job genuinely does not
   need it.

A caveat worth knowing: whether you hit the refusal depends on *where the code
lives*, not on what the metadata says. An editable install whose source tree is
outside site-packages is classified project-local and gets shipped by value
instead -- which usually works. The refusal fires for the cases where the code
really is in site-packages but the metadata is unreproducible, notably VCS
installs.


The worker runs your Python minor version
------------------------------------------

Dill and cloudpickle embed CPython bytecode, which does not load across minor
versions. For ``ssh`` and ``slurm`` clustrix does not look for a matching
interpreter on the cluster: it downloads a CPython of the minor version you
submit from into ``<remote_work_dir>/tools/`` and builds the job's
environments from that (:ref:`two-venv`). What the cluster has installed is
not used.

That download needs one of the platforms uv is pinned for -- Linux or macOS,
on x86_64 or arm64 -- and a first build needs the cluster to reach PyPI and
the CPython builds uv downloads. uv itself is uploaded from the submitting
machine when the cluster cannot download it.

The HuggingFace backend meets the same constraint a different way: its image
defaults to ``python:<your minor version>-slim``. If you override
``hf_image``, keep the minor version identical.


.. _limitation-unsendable:

Things that genuinely cannot be sent
------------------------------------

Sockets, live database connections, open file handles and locks cannot cross
to a worker in any useful sense. What actually happens depends on which
serialization branch you land in, and the difference matters.

**If your payload reaches a project-local module**, cloudpickle is used with no
fallback, and you get a clear refusal that names the object:

.. code-block:: text

   RuntimeError: Cannot serialize this job: something it reaches cannot be
   pickled (cannot pickle 'socket' object). Locks, open files, sockets and
   database handles cannot cross to a worker. Create it where it is used instead
   of capturing it, or install the package on the cluster so the worker imports
   it rather than receiving a copy.

**If it does not**, ``_dumps_by_value`` falls back through
``dill(recurse=True)`` -> ``dill`` -> ``cloudpickle``, and raises if all
three fail. The
``recurse=True`` attempt fails on the socket; the plain ``dill.dumps`` attempt
succeeds *by not capturing the offending global at all*. Submission looks fine
and the failure surfaces on the worker:

.. code-block:: text

   NameError: name 's' is not defined

That was produced by serializing a module-level function that closes over
``s = socket.socket()``, writing the payload to disk, and loading it in a
separate interpreter. It is a real gap: the local submission gives no warning.

A related surprise: some objects you might expect to be rejected are pickled
happily. ``dill.dumps(threading.Lock())`` succeeds in 47 bytes and round-trips
-- but what arrives is a *different, unlocked* lock in a different process, so
any coordination you were relying on is silently gone.

**Workarounds:**

* Create the resource inside the function, not outside it. Open the file, dial
  the socket, connect to the database in the body, so it exists on the worker
  and nothing needs to travel.
* Pass a *description* (a path, a DSN, a URL) rather than a live handle.
* For files, pass paths and use the filesystem utilities
  (``cluster_ls``, ``cluster_glob``, ``cluster_stat``) which work locally and
  remotely from the same code.

Payload size limits
~~~~~~~~~~~~~~~~~~~

The object graph walk is capped at 2,000,000 nodes; beyond that
``WalkTooLargeError`` is raised and the job is refused rather than shipped with
an unknown payload.


Large arguments and results on HuggingFace
------------------------------------------

Each HuggingFace job has a folder of its own in a private bucket,
``<you>/clustrix-jobs``, or ``<organization>/clustrix-jobs-<you>``, which
clustrix makes the first time. The job
writes its result there, and arguments too large for a job secret (over
120 KB) travel there too, so neither has a size limit of HuggingFace's: a
300 MB file took about 20 seconds to come back. ``max_result_bytes`` (1 GB by
default) is the limit on what is downloaded; a larger result stays in the
folder, and ``clustrix.resume(KEY)`` collects it once the limit is raised.

* The files are encrypted with a key made for the job, and the job sees no
  folder but its own. No HuggingFace token is put in the container.
* The folder is deleted when the result, or the function's exception, has
  reached you, and when the job is cancelled. A result is kept with
  ``reuse_results=True`` and with ``cleanup_on_success=False``. When nobody
  collects it, it and any large arguments stay too; delete them from the
  bucket's page.
* **The token has to be allowed to write to buckets in the namespace.** If it
  is not, clustrix says so and the result comes back through the job's log
  instead, up to 8 MB. HuggingFace keeps nothing of a log that is too long: a
  9 MB result was read back, and an 11 MB one left an empty log. What the
  function prints is in the same log, so in this case a function that prints
  megabytes can lose its result.


What other members of a HuggingFace organization can see
--------------------------------------------------------

A job submitted with ``hf_namespace="some-org"`` belongs to the organization,
and its page, environment and log are open to members who may view its jobs.
Clustrix sends the function and its arguments, and the list of packages, as
job secrets, whose values HuggingFace does not show, and encrypts what it
stores in the bucket or prints.

In plain sight are:

* whatever the function prints, and the traceback of an exception it raises;
* the image, the hardware and the time limit;
* anything the function itself writes to a place the organization can read.

A member who may write to all of the organization's buckets can delete a job's
folder. A file they changed is refused.


.. _limitation-pools:

Process pools inside a job
--------------------------

A function may run its own project's functions, and helpers defined in the
notebook, in ``multiprocessing.Pool`` or ``ProcessPoolExecutor``, although the
worker cannot import the modules they come from. This works for processes that
are *forked*, which is how Python starts them on Linux up to 3.13. A process
started by ``spawn`` or ``forkserver`` begins without the job's code. While
``multiprocessing`` has one running, sending any process one of those functions
raises a ``PicklingError`` that says so; use
``multiprocessing.get_context("fork")``. A function the job itself makes while
it runs, inside another function, can be sent to no pool, as in ordinary
Python. joblib sends code by value and is not affected.


Some results can only be collected by the process that submitted them
----------------------------------------------------------------------

On ``ssh``, ``slurm`` and HuggingFace Jobs each job's key is kept in its record,
``~/.clustrix/jobs/<key>.json`` (mode 0600, written before submission), so a
later process collects a result its submitter never did: an identical call
takes the job back, and ``clustrix.resume(KEY)`` collects it by key (see
:doc:`api/public_api`). Without a record the key lives only in the
submitting process. There is none when the
configuration directory was redirected (``CLUSTRIX_CONFIG_DIR``), when the
configuration came from an untrusted source, or when the call's arguments
could not be keyed (a warning says so). Then, if your interpreter exits
while the job is queued, the job still runs, but its result can no longer be
authenticated:

.. code-block:: text

   PayloadAuthenticationError: No result-signing key is recorded for Job
   slurm_1234, so what it produced cannot be authenticated. Refusing to
   deserialize it: loading a pickle executes code. Re-run the job from this
   process, which records a key at submission.

This is a refusal, not a warning, and there is no override. "No key recorded"
and "forged" are indistinguishable from the caller's side.

**Workaround:** keep the submitting process alive (use ``async_submit=True``
if you need it to do other things meanwhile), or have the remote function
write its own output to a durable location -- a file on the cluster, a
database -- and return only a path or a summary.


What keeping the signing key from the function does not cover
-------------------------------------------------------------

On ``ssh`` and ``slurm`` the job script reads the per-job key into a shell
variable that is not exported, deletes the key file, and hands the key only
to the stage-3 signer after the function's process has exited (see
:ref:`execution-model`). Two cases remain:

* **The key is in the job script's shell while the function runs.** The
  function runs as a child of that ``bash``, under the same account. On a
  Linux host where ``/proc/sys/kernel/yama/ptrace_scope`` is ``0``, a process
  may attach to (or read the memory of) any other process of the same user,
  its parent included, so code the function runs can read the key out of the
  parent shell and sign a forged result. With ``ptrace_scope`` ``1`` or
  higher a process may attach only to its own descendants, which the parent
  shell is not. Clustrix does not check or change this setting.
* **A requeued SLURM job has no key.** The first run deleted the key file,
  so when SLURM runs the script again (after a preemption or a node failure,
  for example) the second run reads no key, stage 3 writes no
  ``result.pkl.hmac``, and the submitting machine refuses the result as
  unsigned (``PayloadAuthenticationError``). Clustrix does not pass
  ``--requeue`` or ``--no-requeue``, so whether a job can be requeued is the
  cluster's default.


A shared work directory is refused, and an unreadable ACL is trusted
--------------------------------------------------------------------

On ``ssh`` and ``slurm``, ``remote_work_dir`` must be private: owned by
this account, under ancestors owned by this account or root, and none of
them writable by anyone but this account, root, or an administrator root
delegated to (:ref:`work-root-check` gives the exact rules: a private
group, a root-owned directory's group the account is not in, the NFSv4 ACL
on NFS, the sticky bit, a directory only its owner can search). Three
consequences:

* **A group-shared work directory is refused**, a lab's shared project
  directory included, with ``Set remote_work_dir to a directory of your
  own.`` There is no setting that allows one. *Workaround:* set
  ``remote_work_dir`` to a private directory, for example
  ``/scratch/<you>/clustrix`` or the default ``~/.clustrix/jobs``.
* **An administrator group is trusted on the account's say-so.** Write
  held by a group the account is not in -- the group of a root-owned
  directory, or a named group in an NFSv4 ACL -- is trusted, judged by
  ``id -G``/``id -Gn``. Groups that hold everyone (``Authenticated Users``,
  ``Domain Users``, ``Everyone`` and the like), unmapped ids and SIDs are
  never trusted this way.
* **An ACL is trusted when it cannot be read.** A directory whose ``ls``
  mode shows an ACL is checked with ``getfacl`` (``nfs4_getfacl`` on NFS,
  ``ls -le`` on macOS). Where the tool is missing or fails, the ACL is not
  read, a WARNING names the path, its mode bits alone are judged, and the
  job runs.


Backends that are not supported
-------------------------------

PBS, SGE, Kubernetes and the cloud VM providers are not supported, and naming
one in ``cluster_type`` raises a ``ValueError``. :ref:`removed-backends` lists
them with their tracking issues.


Windows clients: config and credential files are not permission-restricted
--------------------------------------------------------------------------

Clustrix runs on Windows as a *client*: it submits to a Linux cluster, and the
job scripts it generates are quoted for the cluster's POSIX shell regardless of
what your own machine runs. One security property does not carry across,
however, and Windows users should know about it.

On Linux and macOS, files that can hold credentials are created with mode
``0600`` -- readable and writable by the owner only:

* the config file written by :meth:`clustrix.ClusterConfig.save_to_file` and
  ``clustrix.config.save_config`` (with ``include_secrets=True`` this file
  contains plaintext credentials);
* ``~/.clustrix/.env``, the credential template and store;
* the SSH keys and ``~/.ssh/config`` entries clustrix generates.

**On Windows none of these files are restricted.** POSIX permission bits are a
POSIX concept: NTFS controls access with ACLs instead, Python's ``os.chmod``
there only toggles the read-only attribute, and ``os.fchmod`` does not exist at
all before Python 3.13. Clustrix does not depend on ``pywin32``, so it has no
way to set an ACL. The files are therefore created with whatever permissions
they inherit from their parent directory -- typically readable by every account
on the machine, and by anything that can reach the directory over a network
share.

What to do about it on Windows:

* Prefer keeping secrets out of files entirely: set them in environment
  variables, or let clustrix prompt for them, rather than saving them with
  ``include_secrets=True``.
* If you must save them, put the config directory somewhere already restricted
  and restrict it explicitly, e.g.::

      icacls "%USERPROFILE%\.clustrix" /inheritance:r /grant:r "%USERNAME%:(OI)(CI)F"

  Set ``CLUSTRIX_CONFIG_DIR`` if you want that directory to be somewhere other
  than ``%USERPROFILE%\.clustrix``. Note that a config directory named by that
  variable is not trusted to choose which host receives a *stored* credential,
  and neither is a ``profiles.yml`` found under it -- see :ref:`the search
  order <configuration>`. When you move it, authorise the host by setting
  ``SSH_HOST`` in the credential file; handing the same hostname back through
  ``configure`` or ``load_config`` does not lift the refusal.
* Job records (:doc:`resuming_jobs`) are not kept on Windows at all: a record
  holds the key a result is verified with, so clustrix keeps none where it
  cannot verify a file is yours alone. Calls run and return as usual; they
  cannot be resumed, reused or looked up by key.
* Treat a saved clustrix config on Windows as you would any other unprotected
  file: do not put it on a shared drive, and do not commit it.

The corresponding tests assert the ``0600`` mode only on POSIX, because there
is no mode on Windows for them to assert -- the property genuinely does not
exist there, rather than merely being untested.


Smaller sharp edges
-------------------

* **A failed or timed-out environment build raises.** There is no other
  environment to fall back to.
* **A local call is not a job.** ``ClusterExecutor.submit_job`` refuses
  ``cluster_type="local"``; a local call runs in the calling process or its
  loop workers.
* **An environment directory proves nothing.** Reuse requires the
  ``.clustrix_ready`` marker, written only after the build finished.
* **A package with no build for the cluster's platform is skipped**, with a
  warning naming it. A job whose own code imports it is refused at
  submission; see :ref:`two-venv`.
* ``pre_execution_commands`` **is not validated or quoted.** It is a raw shell
  injection point by design. ``module_loads`` and ``environment_variables``
  keys *are* validated and will refuse metacharacters.
* ``cores`` **must be a positive integer, or -1.** ``@cluster(cores=0)``,
  ``@cluster(cores=-2)`` and ``@cluster(cores=True)`` raise ``ValueError``
  when the decorator is applied. ``-1`` means every CPU available to the
  calling process and is refused for a SLURM job. Locally, giving neither
  ``cores`` nor ``default_cores`` means the same as ``-1``.
* ``cluster_type="local"`` **cannot have a** ``cluster_host``. The pair is
  refused by ``configure()``, ``ClusterConfig(...)`` and a configuration
  file; a widget profile set to local does not keep the host.
* ``cluster_type="ssh"`` **or** ``"slurm"`` **with no** ``cluster_host``
  **raises** ``ValueError`` when a decorated function is called; it does not
  run on this machine instead.
* **A call that changes process state, or one clustrix does not list,
  keeps the loop in order.** ``matplotlib.pyplot``, ``logging``,
  ``os.chdir``, ``np.seterr``, seeding and other calls listed ``stateful``
  in ``clustrix/library_calls.json`` would change only each worker's
  process; an unlisted library call cannot be told apart from one that
  does. ``@cluster(trust=["mylib"])`` makes ``mylib``'s unlisted calls count
  as safe: that is your assertion, and nothing checks it. The table is a
  list, not an analysis: a listed function that does more than the table
  says is a mistake in the table.
* **Unknown** ``@cluster`` **keywords are warned about, not rejected.** The
  warning goes to the ``clustrix.decorator`` logger on every call, so a typo in
  a keyword name is easy to miss if nothing is watching that logger. This is
  how ``@cluster(cluster_type="local")`` fails: ``cluster_type`` is a
  *configuration* setting, not a decorator keyword, so the decorator warns and
  ignores it. Use ``configure(cluster_type="local")``.
* ``hf_namespace``, ``hf_token``, ``hf_username`` **and** ``key_file`` **are
  configuration, not decorator keywords.** Passed to ``@cluster`` they get
  the same "no effect" warning as any other unknown keyword. Set them with
  ``clustrix.configure()``.
* **The first job on a new host is slow.** It downloads uv and a CPython and
  builds a Python environment there; later jobs with the same requirements
  reuse it.
* **Printed output of a remote job is not shown.** It is in the job's log
  files on the cluster.


See also
--------

* :doc:`execution_model` -- the mechanism behind each of these limits.
* :doc:`configuration` -- including the list of settings that have no effect.
