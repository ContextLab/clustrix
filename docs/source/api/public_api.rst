Public API
==========

``clustrix.__all__`` is the public API. Every name in it is listed here with
the page that documents it. The list on this page was compared with
``sorted(clustrix.__all__)`` when it was written.

.. list-table::
   :header-rows: 1
   :widths: 46 54

   * - Names
     - Documented in
   * - ``cluster``, ``explain``
     - :doc:`decorator`, :doc:`../parallel_loops`
   * - ``configure``, ``get_config``, ``ClusterConfig``
     - :doc:`config`, :doc:`../configuration`
   * - ``data_package``, ``DataPackage``, ``PackagedFile``, ``materialize_packages``,
       ``list_data_packages``, ``delete_data_package``, ``StagingError``
     - :doc:`../data_packages`
   * - ``cluster_ls``, ``cluster_find``, ``cluster_glob``, ``cluster_stat``,
       ``cluster_exists``, ``cluster_isdir``, ``cluster_isfile``,
       ``cluster_du``, ``cluster_count_files``, ``ClusterFilesystem``,
       ``FileInfo``, ``DiskUsage``
     - :doc:`filesystem`
   * - ``ModernClustrixWidget``, ``create_modern_cluster_widget``,
       ``display_modern_widget``, ``show_widget``,
       ``load_ipython_extension``
     - :doc:`notebook_magic`
   * - ``setup_ssh_keys``, ``setup_ssh_keys_with_fallback``,
       ``add_host_key``, ``find_ssh_keys``, ``list_ssh_keys``
     - :doc:`../ssh_setup` and below
   * - ``huggingface_spending``
     - Below, and :ref:`Spending limits <hf-resource-groups>`
   * - ``jobs``, ``status``, ``resume``, ``cancel``
     - Below (`Job records`_), and ``clustrix jobs`` / ``clustrix status KEY``
       / ``clustrix cancel KEY`` in :doc:`../cli`. The handle an
       ``async_submit=True`` call returns: `Asynchronous calls`_
   * - ``ClusterExecutor``, ``ProfileManager``, ``adopt_profile_store``
     - Below

There is no separate module to import for loop division or input staging.
``clustrix.parallelize``, ``clustrix.loop_workers`` and
``clustrix.auto_stage`` are used by ``@cluster``; the user-facing parts are
``clustrix.explain``, the ``cores`` and ``parallel`` parameters, and the
``data`` / ``no_data`` keywords and ``auto_stage`` settings.

SSH helpers
-----------

.. py:function:: clustrix.setup_ssh_keys(config, password, cluster_alias=None, key_type="ed25519", force_refresh=False, auto_refresh_days=None)
   :no-index:

   Generate a key, install it on ``config.cluster_host`` using ``password``
   once, test it, and optionally write a ``~/.ssh/config`` entry. Returns a
   dict with ``success``, ``key_path``, ``key_already_existed``,
   ``key_deployed``, ``connection_tested``, ``error`` and ``details``.
   ``auto_refresh_days`` is accepted and not implemented. See
   :doc:`../ssh_setup`.

.. autofunction:: clustrix.setup_ssh_keys_with_fallback

.. autofunction:: clustrix.find_ssh_keys

.. autofunction:: clustrix.list_ssh_keys

.. autofunction:: clustrix.add_host_key

``add_host_key`` trusts whatever key the host presents at that moment. To
record the key a refused connection was actually offered, after you have
compared its fingerprint, use
:func:`clustrix.ssh_security.trust_offered_host_key`; see
:ref:`host-key-verification`.

.. autofunction:: clustrix.ssh_security.trust_offered_host_key

.. autoexception:: clustrix.ssh_security.HostKeyVerificationError
   :no-members:

``ClusterExecutor``
-------------------

The object ``@cluster`` uses to connect, submit, poll and fetch. Use it
directly to test a connection or to manage a job yourself.

.. code-block:: python

   # cluster-required: needs an SSH host
   from clustrix import ClusterExecutor, get_config

   executor = ClusterExecutor(get_config())
   try:
       executor.connect()
       print("connected")
   finally:
       executor.disconnect()

While waiting for a result the executor checks after one second and backs
off from there; ``job_poll_interval`` is the longest it waits between checks,
not the interval. ``job_wait_timeout`` bounds the whole wait.

Job records
-----------

An ``ssh``, ``slurm`` or ``huggingface`` call keeps a record of its job in
``~/.clustrix/jobs/<key>.json`` (mode 0600), written before the job is
submitted. A later identical call takes back a job whose result was never
delivered instead of running it again. These functions read the records.
None of them returns or prints a record's result key, and :func:`clustrix.jobs`
with ``live=True`` and :func:`clustrix.status` only ask the scheduler how a job
stands: they never wait for it or download its result. :func:`clustrix.cancel`
stops a recorded job. :func:`clustrix.status` and :func:`clustrix.cancel` also take the
first twelve characters of a key, as ``clustrix jobs`` shows it (at
least eight).

A record is checked or cancelled only when it is for the configured target
(backend, host, port, user and ``remote_work_dir``). Any other record is
reported ``not checked`` (and :func:`clustrix.cancel` raises), and its host is not
connected to. A host that cannot be reached gives ``unknown`` and the
reason.

A result too large for ``max_result_bytes`` is left on the cluster with its
record, and the error names the directory and the key: raise the limit and
``clustrix.resume(KEY)`` collects it. A record is used only on the
machine that holds it: the result's key is in it and nowhere else.
:doc:`../resuming_jobs` covers all of this.

.. autofunction:: clustrix.jobs

.. autofunction:: clustrix.status

.. autofunction:: clustrix.resume

.. autofunction:: clustrix.cancel

.. autofunction:: clustrix.huggingface_spending

.. _async-calls:

Asynchronous calls
------------------

``@cluster(async_submit=True)`` returns an
:class:`~clustrix.async_executor_simple.AsyncJobResult` at once. Its
attributes:

* ``job_id`` -- the handle's own name, ``async_<time>_<n>``, which
  ``get_active_jobs`` and ``wait_for_all`` are keyed by. It is not the
  scheduler's id.
* ``scheduler_job_id`` -- the SLURM job id, the ssh job id or the
  HuggingFace job id, once the job is submitted; ``None`` before, and for a
  call run on this machine.
* ``key`` -- the job's record key on ``ssh``/``slurm``/``huggingface``, for
  :func:`clustrix.status`, :func:`clustrix.cancel`, :func:`clustrix.resume`
  and the CLI.

``status()`` asks the backend what the job is doing now (``queued``,
``running``, ``completed``, ``failed``, ``cancelled`` or ``unknown``).
``get_status()`` is this process's own view and makes no call: ``running``
from submission until the handle's thread ends, so it never says
``queued``. ``get_result()`` raises what the job raised, of its own type,
as a call that waits does.

Ctrl-C in ``get_result()`` cancels the job. A script that ends with jobs
outstanding logs which jobs Python waits for before it exits, and Ctrl-C
or SIGTERM then cancels them (after SIGTERM the process still ends by it). ``cancel()`` stops the job on the cluster (``scancel``,
a kill of its process on an ssh host, or a HuggingFace cancel) and records
it as cancelled.

.. autoclass:: clustrix.async_executor_simple.AsyncJobResult
   :members: status, get_status, get_result, cancel, key, scheduler_job_id, is_complete, wait

Profiles
--------

``ProfileManager`` is the store of named configurations behind the notebook
widget and ``%clustrix config <profile>``. It lives in
``<config dir>/profiles/profiles.yml``; the constructor takes a different
directory.

.. code-block:: python

   import tempfile

   from clustrix import ClusterConfig, ProfileManager

   manager = ProfileManager(tempfile.mkdtemp())
   manager.create_profile("mine", ClusterConfig(cluster_type="local", default_cores=2))
   print("mine" in manager.get_profile_names())
   print(manager.load_profile("mine").default_cores)
   manager.remove_profile("mine")
   print("mine" in manager.get_profile_names())

.. code-block:: text

   True
   2
   False

.. autofunction:: clustrix.adopt_profile_store

