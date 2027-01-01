.. _backends:

Backends
========

Where a ``@cluster`` function runs is chosen by ``cluster_type``, which is set
with :func:`clustrix.configure` (or a configuration file), never on the
decorator. There are four values, the contents of
:data:`clustrix.config.SUPPORTED_CLUSTER_TYPES`; the CLI and the notebook
widget offer the same four.

.. _supported-cluster-types:

The four backends
-----------------

.. list-table::
   :header-rows: 1
   :widths: 16 30 54

   * - ``cluster_type``
     - Status
     - Runs the function
   * - ``local``
     - The default
     - On this machine: in the calling process, or, for a loop marked
       ``parallel=True``, among worker subprocesses -- every CPU unless ``cores`` or
       ``default_cores`` was given, and one NVIDIA GPU per worker, in turn,
       when there are any. See :doc:`parallel_loops`.
   * - ``ssh``
     - Verified end to end against a real GPU host
     - On one remote machine reached over SSH, with no scheduler.
   * - ``slurm``
     - Verified end to end against a real scheduler
     - As ``sbatch`` jobs submitted from a login node reached over SSH.
   * - ``huggingface``
     - Verified end to end against real HF Jobs containers
     - In a container on Hugging Face Jobs, which is billed per second.

``huggingface`` means Hugging Face **Jobs**. There is no Hugging Face
**Spaces** backend.

Which one
~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 60 40

   * - Situation
     - ``cluster_type``
   * - Writing and debugging; one machine
     - ``local``
   * - One lab machine or rented server
     - ``ssh``
   * - A cluster with a SLURM scheduler
     - ``slurm``
   * - No machine of your own
     - ``huggingface``

Configuring each
----------------

``local``
~~~~~~~~~

Nothing to configure. ``local`` cannot be given a ``cluster_host``:
``configure()``, ``ClusterConfig(...)`` and a configuration file refuse the
pair, because the host would be ignored.

.. code-block:: python

   from clustrix import configure

   configure(cluster_type="local", cluster_host=None)

``ssh`` and ``slurm``
~~~~~~~~~~~~~~~~~~~~~

Both need a host, a user and a way to authenticate; the host must already be
in your ``known_hosts`` (:doc:`ssh_setup`). A ``cluster_host`` given without
a ``cluster_type`` raises, rather than being ignored.

.. code-block:: python

   # cluster-required: needs a SLURM login node
   import os

   from clustrix import cluster, configure

   configure(
       cluster_type="slurm",                       # or "ssh"
       cluster_host="login.cluster.example.edu",
       username="your-username",
       key_file=os.path.expanduser("~/.ssh/id_ed25519"),
       remote_work_dir="/scratch/your-username/clustrix",
       default_partition="short",                  # slurm only
       max_parallel_jobs=20,
   )

   @cluster(cores=1, memory="2GB", time="00:30:00")
   def simulate(seeds):
       ...

On both, clustrix builds the job's Python environment itself, under
``remote_work_dir``, from a CPython of your own minor version that it
downloads, and uses nothing the host has installed (:ref:`two-venv`). A loop
marked ``parallel=True`` becomes one job per piece, at most ``max_parallel_jobs``
of them; each piece of a SLURM loop is its own ``sbatch``, since there are no
job arrays. Local files the call names are staged first
(:doc:`input_files`). The :doc:`tutorials/03_ssh_cluster` and
:doc:`tutorials/04_slurm` notebooks go through each step.

``huggingface``
~~~~~~~~~~~~~~~

Needs a Hugging Face token with permission to run jobs in the namespace you
name, from ``hf_token``, ``HF_TOKEN`` or the token ``hf auth login`` cached.

.. code-block:: python

   # cluster-required: needs a Hugging Face token; jobs are billed
   from clustrix import cluster, configure

   configure(cluster_type="huggingface", hf_namespace="your-org")

   @cluster(hf_flavor="cpu-basic", hf_timeout="30m")
   def total(values):
       return sum(values)

The container starts empty, so every job installs its packages: those the
function imports, and ``cluster_packages``. With
``configure(replicate_local_environment=True)`` it is every package installed
on your machine. When one cannot be
installed the job ends with ``clustrix.hf_jobs.PackageInstallError``, which names
it and gives the reason. The ``slim`` image has no C compiler, so a package
published only as C source cannot be installed there.

The hardware is the flavor, not ``gpus``: a flavor that does not start with
``cpu-`` is refused unless ``hf_allow_gpu_flavors=True``. Input files are not
staged automatically on this backend; send data with a
:doc:`data package <data_packages>`. :ref:`decorator-extras` lists the
settings and :doc:`tutorials/07_huggingface_jobs` walks through a job.

.. _backend-evidence:

What has been run
-----------------

``scripts/verify_cluster_usecases.py`` runs 29 cases (closures, module
globals, project-local modules, third-party imports, large arguments and
returns, exceptions, a divided loop, a staged input file, environment
variables, and eight GPU cases) on each target, compares each answer with
the one the same function gives locally, and reports a target or case it
cannot run as skipped. Its last output is
``docs/evidence/usecase-matrix.txt``:

.. list-table::
   :header-rows: 1
   :widths: 46 54

   * - Target
     - Result
   * - ``slurm``, two university clusters, ``standard`` partition
     - 21/21 correct on each; the 8 GPU cases not run
   * - ``slurm``, the first of them, GPU partition
     - 26/26 correct; not run: the 2 cases with three GPUs and the one about
       asking a host for more than it has
   * - ``ssh``, two hosts with eight RTX A6000s each
     - 29/29 correct on each
   * - ``huggingface``, ``cpu-basic``
     - 18/18 correct, with a divided loop; not run: the input file and the
       environment variables, which are for ``ssh`` and ``slurm``, the GPU
       cases, and the exception
   * - ``huggingface``, ``t4-small``
     - 20/20 correct; not run: the same but for 2 GPU cases

On the ``ssh`` and ``slurm`` targets every job ran under the Python clustrix
built, ``python 3.12.16 at <remote_work_dir>/envs/<key>/venv2_execution/bin/python``,
for a caller running Python 3.12.11. What was and was not run with GPUs is
listed under :ref:`parallel-loops-gpus`.

A failed case appears in that output, which is committed, as its exception
type alone (``FAIL  RuntimeError``). A message from a remote host can name
nodes or paths that no redaction rule can list, so the message is kept out.
The full message is still reported, through two channels the committed
output never contains. The terminal shows it, with the hosts and accounts
the run knows of replaced. When stderr is redirected rather than a
terminal, it gets only the log file's path, so ``2>&1 | tee`` can't carry a
message into a committed file. A private log file
(``~/.clustrix/verify-logs/``, or ``--debug-log PATH``, created 0600) holds
it unredacted, with the whole traceback. The last line of the run names that
file.

.. _removed-backends:

Backends that are not supported
-------------------------------

PBS, SGE, Kubernetes and the AWS, GCP, Azure and Lambda Cloud VM providers
are absent, and so are the cost-monitoring and cloud pricing functions that
went with the cloud providers. Setting ``cluster_type`` to one of these names
raises a ``ValueError`` that names the backend and its tracking issue. Each
is planned for a future update:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Backend
     - Tracking issue
   * - PBS
     - `#140 <https://github.com/ContextLab/clustrix/issues/140>`_
   * - SGE
     - `#141 <https://github.com/ContextLab/clustrix/issues/141>`_
   * - Kubernetes
     - `#142 <https://github.com/ContextLab/clustrix/issues/142>`_
   * - AWS
     - `#143 <https://github.com/ContextLab/clustrix/issues/143>`_
   * - GCP
     - `#144 <https://github.com/ContextLab/clustrix/issues/144>`_
   * - Azure
     - `#145 <https://github.com/ContextLab/clustrix/issues/145>`_
   * - Lambda Cloud
     - `#146 <https://github.com/ContextLab/clustrix/issues/146>`_

Until then: a machine you start yourself, in any cloud, is reachable with
``cluster_type="ssh"``, and rented GPUs are available through
``cluster_type="huggingface"``.
