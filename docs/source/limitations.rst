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

* No loop is divided unless the function is marked ``parallel=True``. With the
  mark, you say that no pass depends on another.
* One loop per function: the first ``for`` statement at the top level of the
  function, or else the first list, dictionary or set comprehension. Not a
  ``while`` loop, not a loop in a helper function, not a loop under ``if``,
  ``with`` or ``try``.
* A loop that cannot be divided raises ``clustrix.LoopError``. It is not run
  in order instead.
* Only what the loop collects in the ways listed there comes back. Each piece
  works on copies, so other changes to objects are lost.
* Not everything is checked. Passes that share a file, a database, a counter
  in a module you import or a GPU's random state give wrong results
  without an error (:ref:`parallel-loops-unseen`).
* There are no SLURM job arrays. Each piece of a divided loop is a separate
  ``sbatch`` submission, at most ``max_parallel_jobs`` of them. A job costs
  seconds of submission and start-up whatever it does; when that is most of
  the time a divided loop took, a warning says so.
* The code before the loop runs on your machine. A directory it makes
  (``os.makedirs("results")``) is not on the cluster; make it in the loop.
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
  ``gpus=3`` was run on the ``ssh`` host, and a divided loop with ``gpus=2``
  on SLURM. Not run: more than three GPUs per job, more than two on SLURM, and
  any other HuggingFace GPU flavor. ``auto_gpu_parallel`` does
  nothing.
* Locally, a function that is not marked ``parallel=True`` runs once in the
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

Only ``parallel=True`` needs the source. Without it, a loop cannot be found
or divided, and :func:`clustrix.explain` says so:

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

   The loop cannot be divided. sourceless: Python has no source for it (could not get source code), and the loop is found by reading the source. Define the function in a file or a notebook cell.
   still runs: [0, 1, 2]

A function defined in a Jupyter cell or an IPython prompt does have source
available, and its loop can be divided.


Editable installs, git checkouts and local source trees
-------------------------------------------------------

An editable install, a ``pip install git+https://...``, or a bare ``.egg-info``
in a source tree cannot be recreated on the cluster. Their *version* exists,
but ``pip install name==version`` would install an unrelated package of the
same name off an index, or nothing at all.

Such distributions are excluded from the mirrored requirement set. If your
function or its arguments use one of them, the submission is **refused at
submit time**, naming the package. Clustrix reads this off what it is about to
send, so a package that the notebook imports and the function does not use is no
obstacle. An ``import`` statement inside the function body is not checked: it
fails on the worker if the package is not there. The error:

.. code-block:: text

   RuntimeError: This function uses package(s) that cannot be installed on the
   cluster: mylib (installed in editable mode from file:///home/me/src/mylib).
   clustrix mirrors your environment with `pip install name==version`, which for
   these would install something other than what you are running. Publish the
   package, vendor the code into your project directory so clustrix can send it
   by value, name where the cluster can install it from in `cluster_packages`, or
   list it in `excluded_packages` if the remote job genuinely does not need it.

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

Sockets, live database connections, files open for writing and locks cannot cross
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
  files on the cluster. What the passes of a divided loop print is shown.


See also
--------

* :doc:`execution_model` -- the mechanism behind each of these limits.
* :doc:`configuration` -- including the list of settings that have no effect.
