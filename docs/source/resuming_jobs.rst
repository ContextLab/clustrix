Resuming and checking jobs
==========================

A call on ``ssh``, ``slurm`` or ``huggingface`` keeps a **job record** on
the machine that made it. With it, a job outlives the process that
submitted it: its status can be checked, it can be cancelled, and its
result collected after the notebook or script that asked for it is gone.
:doc:`tutorials/08_resuming_jobs` walks through each of these on a real
SLURM test cluster.

The record
----------

Each job a call submits has one record, ``~/.clustrix/jobs/<key>.json``
(none when ``CLUSTRIX_CONFIG_DIR`` points elsewhere; see `Privacy`_). It is
written before the job is submitted and updated as the job goes:

.. list-table::
   :header-rows: 1

   * - ``state``
     - Means
   * - ``staged``
     - The job's files and result key exist; the scheduler has not given it
       an id yet. A client killed here leaves no job to take back.
   * - ``submitted``
     - The scheduler has the job. Its result has not reached the caller.
   * - ``delivered``
     - The result reached the caller.
   * - ``failed``
     - The job failed.
   * - ``cancelled``
     - The job was cancelled.

The **key** is an HMAC-SHA256 of the call under a random secret kept in
``~/.clustrix/jobs/.secret`` (mode 0600), so keys are per machine: the
same call made on another machine has another key, and nothing that went
into a key -- a command line, a module global, an environment variable --
can be recovered or tested for from it. It covers exactly:

* the function: its code, defaults and closure, the globals and functions
  it reaches, and every project module it reaches -- as shipped, by value:
  the module's current namespace (a value set at run time counts), its
  file's bytes, and the project modules *those* reach, including one
  imported inside the function body;
* the arguments, and the content of the input files it names
  (``@cluster(inputs=[...])``, symlinked directories followed) or
  ``auto_stage`` uploads. A directory that cannot be walked (unreadable, or
  more symlinks in one path than the system follows), holds more than 200,000
  entries (counting each way symlinks reach one), or takes more than 10
  seconds to fingerprint, gives no key: the call runs without one, and the
  log says which directory and why;
* the resources that can change a result: ``cores``, ``partition``,
  ``gpus``, ``hf_flavor``, ``cuda_visible_devices``. ``memory``, ``time``
  and ``hf_timeout`` are left out: they decide whether a job finishes, not
  what it returns;
* the environment: the packages and versions it is built from, the
  Python minor version, the environment recipe's version, and the
  settings ``replicate_local_environment``, ``excluded_packages``,
  ``cluster_packages``, ``torch_index`` and ``venv_post_install_commands``;
* the job's settings: ``plain_environment_variables``,
  ``environment_variables``, ``module_loads``, ``pre_execution_commands``
  and ``hf_image``. No record holds their values;
* the target: backend, host, port, user and ``remote_work_dir``, or for
  Hugging Face Jobs the namespace and user.

Every other setting -- credentials, timeouts, polling, staging limits,
cleanup -- is left out, and ``job_records.NOT_KEY_SETTINGS`` lists them.
With ``torch_index="auto"``, whether an ssh host installs CPU-only torch follows
from its GPUs and the packages, so a host that gains or loses GPUs between two calls is not
noticed. Not covered at all: installed libraries' code beyond their
versions, and files the function reads that it does not name as inputs.

Each piece of a divided loop is its own job with its own key, and the
pieces share a ``group`` key. A call whose arguments cannot be hashed
keeps no record and says so in a warning.

A local call (``cluster_type="local"``) keeps none.

Resume after a lost session
---------------------------

A client that dies while its job runs -- killed, a laptop that slept, a
dropped connection, a restarted kernel -- leaves the job running and its
record ``submitted``. Either of these collects the result:

* **the identical call again.** It finds the record and takes the job back
  (``Resuming job ...`` in the log) instead of submitting a second one,
  whether the job is still running or has finished.
* ``clustrix.resume(key)``, with a key from :func:`clustrix.jobs` or
  ``clustrix jobs``. It needs neither the function nor its arguments.

.. code-block:: python

   # cluster-required: needs a record of an ssh or slurm job
   import clustrix

   (entry,) = [e for e in clustrix.jobs() if e["state"] == "submitted"]
   print(clustrix.resume(entry["key"]))

Only a job whose client is gone is taken back. The record names the
process that submitted the job (or last took it over) and its host. While
that process is alive on this machine, an identical call submits its own
job and keeps no record -- the record stays the other client's -- so
neither removes the other's directory and a Ctrl-C in one never cancels
the other's job; ``clustrix.resume(key)`` refuses and says so. A record
whose owner is on another machine is taken only by ``clustrix.resume``.
Within one process, a call waiting for a job holds it; a job left
behind by a timed-out wait, a result over ``max_result_bytes`` or an
interrupted call may be taken back by the next identical call or
``clustrix.resume``. If another client collected a job anyway (two taking
over the same job at the same moment), the wait says it was delivered
elsewhere instead of failing obscurely.

Either way the result is HMAC-verified with the record's key before it is
deserialized, exactly as for the call that submitted it, and the record
becomes ``delivered``. A record for a job that failed or was cancelled is
not taken back: the identical call submits the job again, and
``resume`` raises.

A result larger than ``max_result_bytes`` is left on the cluster with its
record ``submitted``, and the ``ResultTooLargeError`` names the key (and
on ssh/slurm the job directory): raise the limit and
``clustrix.resume(KEY)`` collects it.

``reuse_results``
-----------------

A delivered result is not reused by default: the identical call runs the
function again. ``@cluster(reuse_results=True)`` opts in. The job's
directory is kept after delivery (``cleanup_on_success`` does not remove
it), and a later identical call takes the result from it without running
the function. On Hugging Face Jobs the result stays in the job's folder of the
private bucket.

.. code-block:: python

   # cluster-required: needs an ssh or slurm host
   from clustrix import cluster

   @cluster(cores=1, reuse_results=True)
   def total(n):
       return sum(range(n))

   total(10_000_000)  # runs
   total(10_000_000)  # "Reusing the delivered result of job ..."

Reuse is only right when the answer depends on nothing but what the key
covers. A function that reads a file that has since changed, a database,
the time or a random seed it does not take as an argument gets its old
answer back.

Status, live jobs and cancelling
--------------------------------

:func:`clustrix.jobs` lists the records on this machine, newest first.
``jobs(live=True)`` and :func:`clustrix.status` also ask the backend what
each job is doing now -- ``queued``, ``running``, ``completed``,
``failed``, ``cancelled`` or ``unknown`` -- without waiting for it or
downloading anything. ``status`` takes a call key, a loop's group key (then
it reports the loop as a whole: ``3 of 8 done``), or the first twelve
characters of either (at least eight).

:func:`clustrix.cancel` stops a recorded job as an interrupted call does --
``scancel`` on SLURM, a kill of the job's process on an ssh host, a cancel
through the Hugging Face API -- and records it as ``cancelled``. A job that
has already finished is left alone. On an ``async_submit=True`` handle,
``handle.status()`` and ``handle.cancel()`` do the same for that job, and
``handle.key`` is its record key (:ref:`async-calls`).

A record is checked or cancelled only for the configured target. A record
for another target is reported ``not checked`` (and ``cancel`` raises), and
its host is not connected to.

The command line
----------------

.. code-block:: console

   $ clustrix jobs              # the records on this machine
   $ clustrix jobs --live       # ... and what each job is doing now
   $ clustrix status KEY        # one job, or one loop
   $ clustrix cancel KEY        # stop it

``clustrix status`` exits 1 for an unknown key; ``clustrix cancel`` exits 1
when nothing was cancelled. Transcripts are in :doc:`cli`.

Privacy
-------

A record holds the key that authenticates the job's result, so:

* it is created with mode ``0600``;
* a record is used only if it is a regular file owned by you with no group
  or other permissions, not a symlink, in a directory owned by you that
  nobody else can write to, and names the configured target; the file
  opened must be the one those checks were made on (same device and inode),
  so a file swapped in between is refused. Anything else
  is reported and ignored -- the call then runs as if there were no record;
* what a record names is acted on, so it must be what clustrix writes: on
  ssh/slurm a job directory clustrix made in ``remote_work_dir``; on
  Hugging Face Jobs a job id of HuggingFace's form and, for a staged
  payload, a ``payloads/<32 hex>.b64`` file in the configured payload
  repo. A record naming anything else is refused (an identical call then
  submits again; ``status`` says ``unknown`` and why; ``cancel`` does
  nothing);
* no record is kept or read for a configuration from an untrusted source
  (the line credentials are held to), or when ``CLUSTRIX_CONFIG_DIR``
  redirects the configuration directory;
* :func:`clustrix.jobs`, :func:`clustrix.status`, the command line and the
  log never show the result key.

The record also names the host, user, job id and remote directory of the
job.

**On Windows no job record is written or read.** Access there is decided by
ACLs, which a file's mode and owner do not show and clustrix does not read, so
clustrix cannot verify that a record is yours alone -- and a record someone
else could plant or swap would hand over the key a forged result is accepted
with. A remote call still runs and returns its result, but it cannot be taken
back after the client dies, ``reuse_results=True`` reuses nothing, and
``clustrix.resume``, ``clustrix.jobs``, ``clustrix.status`` and
``clustrix.cancel`` (and their commands) find no record. Where one is asked
for, clustrix says once: "job records are not kept on Windows: clustrix cannot
verify a file there is yours alone".

What is not covered
-------------------

* **Another machine.** The result key is in the record on the machine that
  submitted the job and nowhere else: the job script deletes its own copy
  before the function runs, so nothing on the cluster can authenticate the
  result. ``clustrix.resume(key)`` on another machine raises
  ``LookupError`` saying so, rather than read a result it cannot
  authenticate. To collect it there, copy the record file privately to that
  machine's ``~/.clustrix/jobs/`` with mode ``0600``, with the same target
  configured, and call ``clustrix.resume(key)`` there. The identical call
  does not find it: keys are per machine (above). Neither does a client
  take over a job whose recorded owner is on another machine.
* **A changed call.** Any change to what the key covers (above) is a
  different key, so a new job.
* **A client killed before the scheduler gave the job an id.** The record
  stays ``staged``; the identical call submits the job again.
* **Output files** the job writes are not brought back, only the return
  value (:doc:`input_files`).
* **Old records** are never removed. They are small files under
  ``~/.clustrix/jobs/``; delete the ones you no longer need.
* **Local calls** keep no records.
