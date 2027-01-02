The ``@cluster`` decorator
==========================

.. autofunction:: clustrix.cluster

Parameters
----------

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - Parameter
     - Meaning
   * - ``cores``
     - CPUs per job. Locally, the number of worker processes the loop of a
       function marked ``parallel=True`` is divided among; ``-1`` means every CPU available to the process.
       ``-1`` is refused for a SLURM job. Default: ``default_cores``, and
       locally, when that was not set either, every CPU available to the
       process.
   * - ``memory``
     - Memory per job, for example ``"8GB"``. Recorded but not enforced by
       the local backend. Default: ``default_memory``.
   * - ``time``
     - Wall-time limit per job, for example ``"01:00:00"``. Default:
       ``default_time``.
   * - ``partition``
     - SLURM partition. Default: ``default_partition``.
   * - ``gpus``
     - GPUs per job (per piece of a divided loop). SLURM:
       ``--gres=gpu:N``. ``ssh`` and local: checked against the devices
       the machine has, and each piece of a divided loop gets its own
       through ``CUDA_VISIBLE_DEVICES``. HuggingFace: no effect, with a
       warning. See :ref:`parallel-loops-gpus`, including what has not been
       run.
   * - ``parallel``
     - ``True`` divides the function's loop among worker processes or jobs.
       You say with it that no pass depends on another. A loop that cannot be
       divided raises ``clustrix.LoopError``. Unset or ``False``, the
       function runs whole. See :doc:`../parallel_loops`.
   * - ``async_submit``
     - ``True`` returns an ``AsyncJobResult`` (see :ref:`async-calls`) at once; call ``.get_result()``
       on it. Locally a loop marked ``parallel=True`` is divided as in a
       direct call. On a cluster the two together raise ``ValueError``, and
       automatic input staging does not apply to an asynchronous call.
   * - ``data``
     - A list of local paths to stage for calls of this function, in addition
       to the ones found automatically. See :doc:`../input_files`.
   * - ``no_data``
     - A list of local paths that must not be staged.
   * - ``hf_flavor``, ``hf_timeout``
     - Per-function hardware flavor and time limit for HuggingFace Jobs.
   * - ``auto_gpu_parallel``
     - No effect. Accepted; passing it logs a warning.

``environment=`` raises ``ValueError``: clustrix always builds the job's
environment itself. Any other
keyword is ignored, with a warning that names it. In particular
``cluster_type`` is **not** a decorator keyword: the backend is chosen with
:func:`clustrix.configure`. Nor are ``hf_namespace``, ``hf_token``,
``hf_username`` or ``key_file``, which are configuration settings.

.. code-block:: python

   import logging

   from clustrix import cluster, configure

   logging.basicConfig(format="%(levelname)s %(name)s: %(message)s")
   configure(cluster_type="local")


   @cluster(cores=2, cluster_type="local")
   def double(x):
       return 2 * x


   print(double(21))

.. code-block:: text

   WARNING clustrix.decorator: @cluster received unrecognised option(s) cluster_type; they have no effect. Recognised extras: data, hf_flavor, hf_timeout, inputs, no_data, reuse_results
   WARNING clustrix.decorator: @cluster(cluster_type='local') does not choose a backend: the backend is set with clustrix.configure(cluster_type=...); this call ran on this machine (cluster_type='local').
   WARNING clustrix.decorator: @cluster(cores=2) has no effect here: the local backend runs the decorated function once, in this process. Locally, cores is the number of worker processes the loop of a function marked parallel=True is divided among.
   42

Where a call runs
-----------------

Decided on every call from the live configuration:

.. list-table::
   :header-rows: 1
   :widths: 45 55

   * - Configuration
     - The call runs
   * - ``cluster_type="huggingface"``
     - As a HuggingFace job.
   * - ``cluster_type="ssh"`` or ``"slurm"``, no ``cluster_host``
     - Nowhere: the call raises ``ValueError``.
   * - ``cluster_type="local"`` (the default)
     - On this machine. A loop marked ``parallel=True`` is divided among ``cores``
       worker processes (every CPU when neither ``cores`` nor
       ``default_cores`` was given), each given one GPU in turn when
       ``gpus`` was not given and ``nvidia-smi`` lists GPUs.
   * - ``cluster_host`` set, ``prefer_local_parallel=True``
     - On this machine, as above.
   * - ``cluster_host`` set, ``cluster_type="ssh"`` or ``"slurm"``
     - On the cluster.
   * - ``cluster_host`` set, ``cluster_type="local"``
     - Never: ``configure()``, ``ClusterConfig(...)`` and a configuration
       file refuse the pair with ``ValueError``.

Both spellings of the decorator work:

.. code-block:: python

   from clustrix import cluster, configure

   configure(cluster_type="local")


   @cluster
   def bare(x):
       return x + 1


   @cluster(memory="2GB")
   def with_options(x):
       return x + 2


   print(bare(1), with_options(1))

``clustrix.explain``
--------------------

.. autofunction:: clustrix.explain

See :doc:`../parallel_loops` for how to read its output.

``clustrix.LoopError``
----------------------

.. autoexception:: clustrix.LoopError
