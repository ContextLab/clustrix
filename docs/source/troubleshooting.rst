.. _troubleshooting:

Troubleshooting
===============

This page is about what to do when a job fails: where to look, what the
messages mean, and which failures are yours versus the cluster's.

:doc:`execution_model` has a table of *what* can fail at each stage. This page
is about *finding out which one happened*.

Turn on logging first
---------------------

Clustrix logs through the standard :mod:`logging` module and says nothing at
default levels. Almost every question below is answered faster with logging on:

.. code-block:: python

   import logging

   logging.basicConfig(
       level=logging.DEBUG,
       format="%(levelname)s %(name)s: %(message)s",
   )

``INFO`` is usually enough to see the job id, the remote directory, which
execution mode was chosen and why, and whether an environment was built or
reused. ``DEBUG`` adds the generated job script and the SSH commands.

Where the files are
-------------------

Every job gets its own directory on the remote host, under
``remote_work_dir`` (default ``~/.clustrix/jobs``), named
``job_<epoch>_<random>``. The random suffix exists so two jobs submitted in
the same second cannot collide.

The directory is created mode ``700`` and contains:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - File
     - What it is
   * - ``function_data.pkl``
     - the serialized function, arguments and requirements you sent
   * - ``job.sh``
     - the generated job script, exactly as submitted
   * - ``result.pkl`` / ``result.pkl.hmac``
     - the result and its signature, written by the worker on success
   * - ``error.pkl`` / ``error.pkl.hmac``
     - the exception and traceback, signed the same way, written on failure
   * - ``error_venv1_deserialize.pkl``, ``error_venv2_execute.pkl``, ``error_venv1_serialize.pkl``
     - per-stage errors. The **first** stage to fail claims ``error.pkl``; these say which stage it was
   * - ``.clustrix_result_key``
     - the per-job signing key, mode ``600``. The job script reads it and
       deletes it before anything else runs, so after a job has started it
       is no longer there; see :ref:`execution-model`
   * - ``job.exit``
     - the job script's exit status, written last; the ``ssh`` and ``slurm``
       status checks read it

Scheduler output lands in the same directory:

.. list-table::
   :header-rows: 1
   :widths: 20 80

   * - Backend
     - Files
   * - SLURM
     - ``slurm-<jobid>.out``, ``slurm-<jobid>.err``
   * - SSH
     - ``job.out``, ``job.err``
   * - HuggingFace Jobs
     - no files; the job log is fetched through the API

.. important::

   ``cleanup_on_success`` defaults to ``True``, so a **successful** job's
   directory is removed. A **failed** job's directory is kept -- that is the
   whole point. If you want to inspect a successful run, set
   ``cleanup_on_success=False`` before submitting.

.. _troubleshooting-disk:

Disk use, and cleaning up
-------------------------

Everything clustrix writes on an ``ssh`` or ``slurm`` host is under
``remote_work_dir``. Nothing is deleted automatically except a successful
job's own directory (``cleanup_on_success``):

.. list-table::
   :header-rows: 1
   :widths: 25 45 30

   * - Path
     - What it holds
     - Safe to delete
   * - ``job_<epoch>_<random>/``
     - one job. Kept when it failed, was refused or was cancelled, and when
       ``cleanup_on_success=False``
     - any whose job is not running
   * - ``envs/<key>/``
     - one built environment per distinct set of packages, reused by every
       job asking for the same set. A full mirror with torch is several GB
     - any, when no job is running; the next job rebuilds it
   * - ``tools/``
     - the pinned uv, the Python it downloads, and uv's download cache
       (``tools/uv-cache``), usually the largest item
     - when no build is running; the next build downloads again
   * - ``data/``
     - input files staged by ``auto_stage``, read-only on purpose (below)
     - when no job is running, with the command below

See what is taking the space:

.. code-block:: bash

   du -sh ~/.clustrix/jobs/*        # your remote_work_dir

Remove everything of one work directory (no job of yours may be running
from it):

.. code-block:: bash

   chmod -R u+w ~/.clustrix/jobs/data   # staged inputs are read-only
   rm -rf ~/.clustrix/jobs

A plain ``rm -rf`` stops at ``data/`` with ``Permission denied``. That is
deliberate: a staged copy is reused by later calls without being hashed again,
so its files *and directories* are made read-only to make sure a job cannot
change, delete or replace (``os.replace``, an atomic save) what the next call
will read. Making the directories writable would let exactly that happen, so
the store is removed with the ``chmod`` above.

``tools/`` and ``envs/`` belong to one ``remote_work_dir``. Several projects
that use the same ``remote_work_dir`` share one ``tools/`` and reuse each
other's environments; every job still gets its own directory. They are not
moved to one place per host because uv links an environment's files from its
cache, which works only on one filesystem (a cache in a small home directory
and environments on scratch would copy every file and fill the home quota).

Reading a failure
-----------------

When a job fails, clustrix retrieves the signed ``error.pkl`` and re-raises the
original exception, with its original type, in your process. Most of the time
you do not need to log in at all -- the traceback you get is the one from the
compute node.

You do need to log in when the failure happened *before* Python started: a
missing module, a scheduler rejection, an exit 127. Those appear in the
scheduler's ``.err`` file, not in ``error.pkl``.

.. code-block:: bash

   ssh you@cluster
   cd ~/.clustrix/jobs
   ls -t | head            # most recent job directories first
   cd job_1787099351_a1b2c3d4
   cat slurm-*.err         # or job.err on the ssh backend
   cat job.sh              # exactly what ran

Messages you are likely to see
------------------------------

**"... produced a payload with no signature. Refusing to deserialize it."**

The job produced a result or error file that carries no HMAC. Loading a pickle
executes code, so clustrix refuses rather than trusting a file from a remote
host. Treat it as a warning sign: a result that should have been signed at
submission was not. See :doc:`execution_model`.

**"No result-signing key is recorded for Job ... "**

No key is held for that job here. On ``ssh`` and ``slurm`` each job's key is
kept in its record, ``~/.clustrix/jobs/<key>.json`` (mode 0600), so a later
process -- a fresh interpreter after a notebook restart -- collects the result
with an identical call or ``clustrix.resume(KEY)``. There is no record, and so
no key, when the configuration directory was redirected
(``CLUSTRIX_CONFIG_DIR``), the configuration came from an untrusted source, the
call's arguments could not be keyed (a warning says so), or the job ran on
HuggingFace Jobs. See :doc:`api/public_api`.

**"Host key verification failed for '<host>' ..."**

The host is not in your ``known_hosts``. This is the default and it is
deliberate. The message contains the fingerprint the host offered and a
shell command that appends exactly that key (creating ``~/.ssh`` if needed);
the notebook widget offers a "Trust this host" button instead. See
:ref:`host-key-verification`.

**"The SSH host key of <host> has CHANGED since it was recorded in your known_hosts ..."**

The host offered a different key from the one recorded. clustrix refuses
under every ``ssh_host_key_policy``. The message gives both fingerprints:
confirm the new one with the host's administrators before running the
commands it prints, which replace the old entry with exactly the offered key.

**"Connection refused on <host>:<port>"**

Nothing accepted an SSH connection at that address: usually a wrong
``cluster_port`` (``clustrix config --port``) or host. No credential was
tried.

**A remote exception's notes**

An exception the function raised on ``ssh`` or ``slurm`` is re-raised as
itself, with a note naming the job id, its directory on the cluster and its
log (``slurm-<id>.out`` / ``.err`` under SLURM, ``job.err`` / ``job.out``
under ``ssh``). A ``ModuleNotFoundError`` gets a second note: a module the
function imports by name at run time (``importlib.import_module``, a plugin)
is not seen when clustrix decides what to install, so name its distribution
in ``cluster_packages``.
The alternative, ``ssh_host_key_policy="auto_add"``, trusts any key and is what
makes machine-in-the-middle attacks possible; choose it knowingly or not at
all. It also writes: on that policy clustrix creates ``~/.ssh/known_hosts`` if
it is absent -- directory ``0700``, file ``0600`` -- so that the key it accepts
is actually recorded and the *second* connection to that host is verified
rather than re-accepted. ``reject`` never creates anything.

**"This function uses package(s) that cannot be installed on the cluster: ..."**

Your function reaches into a package that exists only on your machine -- an
editable install, a git checkout, a bare source tree. The message names the
package and how it was installed. :doc:`limitations` lists the workarounds.

**"Failed to setup two-venv environment. The build script (...) ended with: ..."**

The environment build on the cluster failed; the message carries the build's
output. The build needs a supported platform (Linux or macOS, x86_64 or
arm64), ``bash``, ``tar``, ``sha256sum`` or ``shasum``, and network access to
PyPI and the CPython downloads. The script is ``clustrix_env_setup.sh`` in
the job directory, and the environments are under
``<remote_work_dir>/envs/<key>/``; see :ref:`two-venv`. A pin that could not
be installed is listed in ``<key>/.clustrix_skipped``.

**"Building the job's Python ... environment: N packages, ... took longer than venv_setup_timeout"**

The first build of an environment downloads a Python and every package; the
message says how many packages and whether they are the whole local
environment (``replicate_local_environment=True``, the default on ``ssh``
and ``slurm``) or only what
the job imports. Submit again: nothing of the stopped build is used, but every
package that finished downloading is kept in ``tools/uv-cache`` (a package
that was still downloading starts over). Or raise ``venv_setup_timeout``
(default 1800 s), or install less
(``replicate_local_environment=False``, ``excluded_packages``). With
``INFO`` logging each step of the build is reported as it starts.

The usual reason for a long build is ``torch``: on Linux, PyPI's wheel pulls
in several GB of CUDA libraries. On an ``ssh`` host with no NVIDIA GPU
clustrix installs the CPU-only wheel by itself. On a SLURM cluster whose
compute nodes have no GPU, ask for it:

.. code-block:: python

   from clustrix import configure

   configure(torch_index="cpu")

This installs ``torch``, ``torchvision`` and ``torchaudio`` at your versions
from ``https://download.pytorch.org/whl/cpu`` and leaves out the ``nvidia-*``,
``cuda-*`` and ``triton`` packages that only PyPI's CUDA build of torch needs;
a package that depends on torch (``accelerate``, ``timm``) keeps the CPU
build. Hand-made recipes with ``excluded_packages`` and ``cluster_packages``
do not do this: the CUDA packages stay in the set, and a package that depends
on torch installs PyPI's build before ``cluster_packages`` runs.

**Exit 127, no other output**

The job died before it could write a diagnostic, almost always because
``remote_work_dir`` is not visible from the compute node. On SLURM each node
has its own ``/tmp``, so an environment built on the login node
simply is not there at run time. Use a home directory or shared scratch. The
default (``~/.clustrix/jobs``) is already safe; this bites people who set
``/tmp/...`` deliberately.

**The call has not returned and the job is still queued**

A scheduler backend blocks in a poll loop, and that loop has a deadline:
``job_wait_timeout``, 24 hours by default. On expiry you get a
``TimeoutError`` naming the job's last known status and the remote directory
its files are in. The job is deliberately **not** cancelled -- it may still be
queued, and cancelling someone's allocation because the client got bored is
not that function's decision. On ``ssh`` and ``slurm`` the message also
names the job's record key: ``clustrix status KEY`` shows the job, an
identical call or ``clustrix.resume(KEY)`` collects its result once it has
finished, and ``clustrix cancel KEY`` stops it. Raise ``job_wait_timeout`` for a queue
that legitimately runs longer, or set it to ``None`` to wait indefinitely.
Polling starts one second apart and backs off to ``job_poll_interval``
(30 seconds), which is the longest gap between checks.

**"@cluster(cores=N) has no effect here"**

Locally, ``cores`` is the number of worker processes the loop of a function
marked ``parallel=True`` is divided among. This function is not marked, so it
ran once in the calling process. If no pass of its loop depends on another,
add ``parallel=True``; see :doc:`parallel_loops`.

**LoopError**

The function is marked ``parallel=True`` and its loop cannot be divided, or a
check failed while it ran. The message gives the line and what to change.
:doc:`parallel_loops` lists the rules. Without ``parallel=True`` the function
runs whole.

**FileNotFoundError on the cluster for a file that exists locally**

The path was not found by automatic staging. Usually it is computed at run
time (``os.path.join(...)`` with a variable, a glob, a path read from a
configuration file). Pass it as an argument or list it in
``@cluster(data=[...])``. Staging does not apply to HuggingFace Jobs or to
``async_submit=True``. See :doc:`input_files`.

**"This call names ... of local input, more than clustrix copies to a cluster automatically"**

The call would upload more than ``auto_stage_max_bytes``. Put the data on the
cluster and pass that path, raise the limit, or exclude a path with
``@cluster(no_data=[...])``.

**"clustrix: the work directory ... can be written to by other users (...)"**

``remote_work_dir`` on the cluster can be written by a group you share with
others, or by everyone, and the job was not submitted; the parentheses name
the mode, ACL entry or ACE that grants it. The same check refuses a work
directory another account owns, and an ancestor of it that another account
owns or that someone untrusted can write to; each message names the
directory and ends ``Set remote_work_dir to a directory of your own.``
Your own private group, a root-owned directory's group you are not in, and
group write below a directory only you can search are not refused
(``tools/`` and ``envs/`` are held to a stricter rule: see
:ref:`work-root-check`). A
group-shared project directory is refused this way. Set
``remote_work_dir`` to a directory only you can write to (for example
``configure(remote_work_dir="/scratch/<you>/clustrix")``) or leave the
default, ``~/.clustrix/jobs``. See :ref:`work-root-check`.

**"clustrix: the input store ... belongs to another account, remove it"**

``<remote_work_dir>/data/`` exists and another account owns it. Remove it
(or have its owner remove it), or use another ``remote_work_dir``.

**"... has an ACL that could not be read (no getfacl or nfs4_getfacl there) ..."**

A WARNING, not an error: the directory named carries an ACL and the host has
no tool to read it, so whether another account can write to it was not
checked, and the job ran. Installing ``getfacl`` (the ``acl`` package) or
``nfs4_getfacl`` on the host makes the check read it.

**"... is ... more than max_result_bytes=... allows, so it was not read"**

The job finished, but its result (or error report) is larger than
``max_result_bytes`` (one gigabyte by default), so it was not downloaded. On
``ssh`` and ``slurm`` the job directory is left on the cluster. Return less
-- write large output to a file on the cluster and return its path -- or
raise the limit with ``configure(max_result_bytes=...)``. See
:ref:`result-size-limit`.

**"... was saved by clustrix 0.1 and carries its default remote_work_dir /tmp/clustrix ..."**

A configuration file written by 0.1 was loaded. Its ``/tmp/clustrix`` is
ignored and jobs go to ``~/.clustrix/jobs``. To use another directory, set
``remote_work_dir`` in the file to one of your own. See
:ref:`config-files-from-0-1`.

**A file the job wrote is not on my machine**

Only the return value comes back. See :doc:`input_files`.

**The first job on a host takes much longer than later ones**

It downloads uv and a CPython into ``<remote_work_dir>/tools/`` and builds the
Python environment there. Later jobs with the same requirements reuse it, and
a different environment on the same host reuses the downloads.
``configure(replicate_local_environment=False)`` builds a smaller
environment from only the packages the job was found to need.

**"... could not be installed for HuggingFace Job ..."**

pip failed on that package before the function ran. If
``replicate_local_environment`` was set to ``True``, the job was given every
package installed on your machine, needed or not. Set
``configure(replicate_local_environment=False)`` (in the widget, untick "Install
my local packages on the worker") to install only what the function imports,
which is the default on this backend, and name anything that misses in
``cluster_packages``. pip's own output is in the exception's ``error_log``.

**"The job could not import ..."**

The package was not seen in the function's imports, for example because it is
imported by name at run time. Name it in ``cluster_packages``, or install
everything with ``configure(replicate_local_environment=True)``.

**"... does not look like a HuggingFace token"**

The text found where the token belongs has spaces, several lines or characters
outside ASCII, so it was not sent. The message says where it was found: the
``hf_token`` setting, the ``HF_TOKEN`` environment variable or the saved login.
In Colab, ``HF_TOKEN`` is often copied from a secret; correct the secret.

When the answer looks wrong rather than missing
-----------------------------------------------

- A function marked ``parallel=True`` gives wrong results when its passes are
  not independent in a way Clustrix cannot check, for example when one reads
  a file another wrote. Compare a small run with and without the mark, and
  see :ref:`parallel-loops-unseen`.
- Passing a keyword to ``@cluster`` that it does not recognise is accepted and
  **ignored**, with a warning -- ``cluster_type``, ``hf_token`` and
  ``key_file`` included, which are configuration settings. If a setting
  seems not to apply, check :doc:`configuration` for whether it is read at
  all.

Getting help
------------

If you open an issue, the useful things to include are: the clustrix version
(``python -c "import clustrix; print(clustrix.__version__)"``), the
``cluster_type``, the ``INFO``-level log of the submission, and the contents of
the failed job directory's ``.err`` file. The job script itself (``job.sh``) is
usually more informative than any description of it.
