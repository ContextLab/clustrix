Clustrix Documentation
======================

**Run an ordinary Python function somewhere else.**

Add ``@cluster`` to a function, call it normally, and Clustrix serializes it
with its arguments, ships it to the compute resource you configured, runs it
there, and hands you back the return value. No job script, no ``scp``, no
polling loop, no result-unpickling glue.

.. image:: https://img.shields.io/pypi/v/clustrix.svg
   :target: https://pypi.org/project/clustrix/
   :alt: PyPI version

.. image:: https://img.shields.io/pypi/pyversions/clustrix.svg
   :target: https://pypi.org/project/clustrix/
   :alt: Python versions

.. image:: https://img.shields.io/github/license/ContextLab/clustrix.svg
   :target: https://github.com/ContextLab/clustrix/blob/master/LICENSE
   :alt: License

.. code-block:: python

   import clustrix
   from clustrix import cluster, configure

   configure(cluster_type="local")  # no cluster needed to try this


   @cluster(cores=4)
   def roots(numbers):
       import math

       found = []
       for number in numbers:
           found.append(math.sqrt(number))
       return sum(found)


   print(clustrix.explain(roots))
   print(roots(range(10_000)))

Configure a SLURM login node or an SSH host in place of ``"local"`` and the
same function runs there.

Start here
----------

- :doc:`introduction` -- what Clustrix is and is not.
- :doc:`installation`
- :doc:`quickstart`
- :doc:`backends` -- the four backends, what has been run on each, and the
  ones that are not supported.

What it does
------------

- **Runs a function elsewhere.** The function is serialized by value, so
  functions defined in a script, a notebook or the REPL work, and modules
  from your own project travel with it.
- **Divides a loop where you ask for it.** With ``@cluster(parallel=True)``
  the passes of a function's loop run in parallel: among ``cores`` worker
  processes locally, as one job per piece on ``ssh`` and ``slurm``. Results
  come back in loop order. You say that the passes are independent; Clustrix
  checks what it can and stops with an error when it finds they are not. See
  :doc:`parallel_loops`, including what it cannot check.
- **Stages input files automatically** on ``ssh`` and ``slurm``. A local file
  the call names is uploaded once and made available at the path the code
  uses. See :doc:`input_files`, including its limits. Files a job writes are
  not brought back.
- **Builds the remote environment.** On ``ssh`` and ``slurm`` it downloads a
  CPython of your minor version and builds a cached environment under
  ``remote_work_dir`` that mirrors your installed packages (or, with
  ``replicate_local_environment=False``, only the ones the job imports),
  using nothing the host has installed.
- **Four backends**: ``slurm``, ``ssh``, ``huggingface`` (HuggingFace Jobs)
  and ``local``. See :doc:`backends`.
- **Verifies what it connects to and what it receives.** Unknown SSH hosts
  are refused by default, and a result is authenticated before it is
  deserialized.
- **A notebook widget and a command line.** See :doc:`api/notebook_magic`
  and :doc:`cli`.
- **Read-only filesystem helpers.** ``cluster_ls``, ``cluster_glob``,
  ``cluster_stat`` and others answer the same question about a local or a
  remote path.

What it does not do
-------------------

- It does not divide a loop without ``parallel=True``, or one that is inside
  a helper function or nested under ``if``/``with``/``try``.
- It cannot check everything about a loop you mark: passes that share a file,
  a database, a counter in a module you import or GPU random state are not
  noticed.
- It does not use SLURM job arrays. ``@cluster(gpus=N)`` requests GPUs;
  ``gpus=1`` has been run on an ``ssh`` host with eight RTX A6000s and on a
  GPU partition of a university SLURM cluster, and HuggingFace Jobs with
  ``hf_flavor="t4-small"`` computed on a ``Tesla T4``. Locally, with no
  ``gpus``, a divided loop on a machine with eight RTX A6000s gave each of
  its 64 workers one of the eight. ``gpus=2`` has been run on that ``ssh``
  host, with ``cluster_type="local"`` on it, and for a function with no
  loop on the SLURM GPU partition; each job or piece saw two devices. Not
  run: more than two GPUs per job, a divided loop with ``gpus=2`` on SLURM,
  and any other HuggingFace GPU flavor. ``auto_gpu_parallel`` does nothing.
- It does not find a path that is computed at run time, does not stage files
  for HuggingFace Jobs or asynchronous calls, and does not delete staged
  data.
- It does not support PBS, SGE, Kubernetes or cloud VM providers
  (:ref:`removed-backends`).

:doc:`limitations` has the full list.

Table of Contents
-----------------

.. toctree::
   :maxdepth: 2
   :caption: Getting Started

   introduction
   installation
   quickstart

.. toctree::
   :maxdepth: 2
   :caption: User Guide

   backends
   ssh_setup
   parallel_loops
   input_files
   data_packages
   configuration
   cli
   resuming_jobs
   execution_model
   limitations
   troubleshooting

.. toctree::
   :maxdepth: 2
   :caption: Tutorials

   tutorials/index

.. toctree::
   :maxdepth: 2
   :caption: API Reference

   api/decorator
   api/config
   api/notebook_magic
   api/filesystem
   api/public_api

Links
-----

* **GitHub Repository**: https://github.com/ContextLab/clustrix
* **PyPI Package**: https://pypi.org/project/clustrix/
* **Issue Tracker**: https://github.com/ContextLab/clustrix/issues
* **Discussions**: https://github.com/ContextLab/clustrix/discussions

Indices and tables
==================

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`
