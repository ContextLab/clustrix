Filesystem Utilities
====================

.. currentmodule:: clustrix.filesystem

Every member of this module is documented explicitly below (grouped by
purpose). A blanket ``automodule:: :members:`` is deliberately not used here: this
project's global ``autodoc_default_options`` sets ``members: True``, so an
``automodule`` directive combined with the explicit per-member directives
below would document every class and function twice.

Overview
--------

One set of calls -- ``cluster_ls``, ``cluster_find``, ``cluster_stat``,
``cluster_exists``, ``cluster_isdir``, ``cluster_isfile``, ``cluster_glob``,
``cluster_du``, ``cluster_count_files`` -- answers questions about a
filesystem, and the same call works whether that filesystem is the one under
your feet or one on a cluster. Which it is depends on the
:class:`~clustrix.config.ClusterConfig` you pass, not on how you write the
call. In other words, you write the code once and choose the machine later.

``cluster_stat`` and ``cluster_du`` return :class:`FileInfo` and
:class:`DiskUsage` rather than tuples, so the fields have names.

These utilities are **read-only**. There is no ``cluster_put``, no
``cluster_get``, and no copy or delete. They tell you what is on a filesystem.
Input files reach a job by other means: automatically on ``ssh`` and
``slurm`` (:doc:`../input_files`), or through a declared
:func:`clustrix.data_package` (:doc:`../data_packages`).

Behind the Scenes
------------------

Every ``cluster_*()`` convenience function (``cluster_ls``, ``cluster_stat``,
...) is a thin wrapper that constructs a fresh :class:`ClusterFilesystem`
from the ``config`` you pass, calls the matching method, and lets it go --
verified directly against ``clustrix/filesystem.py``: each one is
``fs = ClusterFilesystem(config); return fs.<method>(...)``. What that
instance actually does depends on ``config.cluster_type``:

**Local** (``cluster_type="local"``). Every operation is a plain ``os`` /
``glob`` call against ``config.local_work_dir`` (or the current directory if
that's unset) -- no network, no subprocess, nothing to open or close.

**Remote (anything else).** Operations go over SFTP. The connection is
opened *lazily* -- ``ClusterFilesystem.__init__`` does not connect; the
first method call that needs one triggers ``_get_ssh_client()``, which
opens a ``paramiko.SSHClient`` (applying ``config.ssh_host_key_policy`` --
see :doc:`config` -- and the ``ssh_connect_timeout``/``auth_timeout``/
``banner_timeout`` settings so an unreachable host fails fast instead of
hanging), and ``_get_sftp_client()``, which opens an SFTP channel on top of
it. Both are cached on the instance and reused for every subsequent call on
*that instance* -- but because each ``cluster_*()`` call builds its own new
``ClusterFilesystem``, calling several ``cluster_*()`` functions in a row
against a remote config opens (and, via ``__del__``, closes) a **separate**
SSH connection per call, not one shared connection. Instantiate
``ClusterFilesystem`` yourself and reuse it across calls when that matters
for a tight loop:

.. code-block:: python

   # cluster-required: needs a real, reachable remote host
   from clustrix.filesystem import ClusterFilesystem
   from clustrix.config import ClusterConfig

   remote_config = ClusterConfig(
       cluster_type="slurm", cluster_host="cluster.example.edu", username="researcher"
   )
   fs = ClusterFilesystem(remote_config)
   for name in fs.ls("data/"):        # first call opens the connection
       info = fs.stat(f"data/{name}")  # reused, not reopened

**Paths** are resolved against ``config.local_work_dir`` (local) or
``config.remote_work_dir`` (remote) unless the path you pass is already
absolute -- see ``ClusterFilesystem._get_full_path``.

**"Already on the cluster" detection.** ``ClusterFilesystem.__init__`` also
calls ``_auto_detect_cluster_location()``, which can switch a *non-local*
config over to local operations transparently: if this process's own
hostname matches ``config.cluster_host`` *and* ``config.remote_work_dir`` is
actually visible on this filesystem (a real, checkable fact -- as opposed to
the previous heuristic of comparing hostnames by substring, which judged a
laptop on a VPN to be the SLURM login node it was tunnelling into), it
rewrites ``config.cluster_type`` to ``"local"`` in place and logs that it
did so. This matters for code that runs *on* a shared-filesystem HPC
cluster already: it avoids SSH-ing to itself over the loopback interface
for every filesystem call.

What the remote side promises
-----------------------------

The point of one call working against two filesystems is that it gives the
same answer on both. Three places where that is easy to get wrong, and what
each one actually does:

**Globbing is** ``glob.glob``. ``_local_glob`` is a thin wrapper around the
standard library, and the remote side runs that same algorithm --
``glob._iglob``, ``_glob0``, ``_glob1`` and ``_iterdir``, mirrored
component-for-component with SFTP where the stdlib uses ``os`` -- against
remote directory entries. Nothing reaches a shell, so no pattern needs
quoting and none can be injected. Every rule you know from ``glob.glob``
therefore holds remotely: a trailing slash matches directories only, so
``"*/"`` returns directories and ``"alpha.csv/"`` returns nothing at all; a
leading dot is matched only by a pattern that has one; and an absolute
pattern ignores the working directory entirely. Both sides then reduce each
match with ``os.path.relpath`` against the search directory, so a pattern
containing ``..`` comes back in the same normalised shape either way. Brace
expansion is a shell feature rather than a ``glob``
one, so ``"*.{yml,json}"`` matches a file literally named that and nothing
else. Match each extension separately.

``cluster_du`` **counts symlinks the way** ``os.walk(followlinks=False)``
plus ``os.path.getsize`` count them, on both sides. A link to a regular file
contributes its *target's* size, counted once. A link to a directory
contributes nothing and is never descended into, which is also why the walk
terminates: a symlink loop is the only way to build a cycle out of
directories, and the walk does not follow them. A broken link is skipped
rather than raising.

``FileInfo.permissions`` **is always three octal digits.** ``"000"``,
``"007"``, ``"644"`` -- a fixed width, so string comparison and slicing mean
what they look like they mean.

Core Functions
--------------

Directory Operations
~~~~~~~~~~~~~~~~~~~~

.. autofunction:: clustrix.cluster_ls
.. autofunction:: clustrix.cluster_find
.. autofunction:: clustrix.cluster_glob
.. autofunction:: clustrix.cluster_count_files

File Operations
~~~~~~~~~~~~~~~

.. autofunction:: clustrix.cluster_stat
.. autofunction:: clustrix.cluster_exists
.. autofunction:: clustrix.cluster_isdir
.. autofunction:: clustrix.cluster_isfile

Storage Operations
~~~~~~~~~~~~~~~~~~

.. autofunction:: clustrix.cluster_du

Data Classes
------------

.. autoclass:: clustrix.filesystem.FileInfo
   :members:
   :undoc-members:

.. autoclass:: clustrix.filesystem.DiskUsage
   :members:
   :undoc-members:

Core Implementation
-------------------

.. autoclass:: clustrix.filesystem.ClusterFilesystem
   :members:
   :undoc-members:
   :show-inheritance:

Usage Examples
--------------

The blocks without a ``# cluster-required`` first line run against a local
directory and are executed by ``scripts/check_docs_examples.py``.

Results are relative to the directory searched
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``cluster_ls``, ``cluster_find`` and ``cluster_glob`` return names relative
to the directory they were given, not to the working directory. Join the
directory back on before passing a name to ``cluster_stat`` or
``cluster_exists``:

.. code-block:: python

    import os

    from clustrix import cluster_find, cluster_stat
    from clustrix.config import ClusterConfig

    config = ClusterConfig(cluster_type="local", local_work_dir=".")

    os.makedirs("data/sub", exist_ok=True)
    for name, text in [("data/a.csv", "x\n1\n"), ("data/sub/b.csv", "x\n2\n3\n")]:
        with open(name, "w") as handle:
            handle.write(text)

    found = sorted(cluster_find("*.csv", "data", config))
    print(found)                                   # ['a.csv', 'sub/b.csv']
    sizes = {name: cluster_stat(os.path.join("data", name), config).size
             for name in found}
    print(sizes)                                   # {'a.csv': 4, 'sub/b.csv': 6}

Against a cluster
~~~~~~~~~~~~~~~~~

The same calls, given a configuration with a host, run over SFTP:

.. code-block:: python

    # cluster-required: needs a real, reachable remote host
    import os

    from clustrix import cluster_exists, cluster_glob, cluster_stat
    from clustrix.config import ClusterConfig

    config = ClusterConfig(
        cluster_type="slurm",
        cluster_host="cluster.example.edu",
        username="researcher",
        remote_work_dir="/scratch/project",
    )

    csv_files = cluster_glob("*.csv", "datasets", config)
    if cluster_exists("results/output.json", config):
        print("results already computed")
    info = cluster_stat(os.path.join("datasets", csv_files[0]), config)
    print(f"Size: {info.size:,} bytes")

Choosing inputs before a call
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Look at the filesystem in the calling process, and pass what you found to
the decorated function. The loop in ``row_counts`` is then divided among
workers or jobs (``path`` is private to each iteration and ``counts`` is
only written to), and ``clustrix.explain(row_counts)`` says so:

.. code-block:: python

    import os

    from clustrix import cluster, cluster_glob
    from clustrix.config import ClusterConfig

    config = ClusterConfig(cluster_type="local", local_work_dir=".")

    @cluster(cores=2)
    def row_counts(paths):
        counts = {}
        for path in paths:
            with open(path) as handle:
                counts[path] = sum(1 for _ in handle) - 1
        return counts

    paths = [os.path.join("data", name) for name in sorted(cluster_glob("*.csv", "data", config))]
    print(row_counts(paths))                       # {'data/a.csv': 1}

On ``ssh`` and ``slurm`` the paths passed as arguments are staged for the
job automatically (:doc:`../input_files`).

Patterns, counts and usage
~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    from clustrix import cluster_count_files, cluster_du, cluster_glob
    from clustrix.config import ClusterConfig

    config = ClusterConfig(cluster_type="local", local_work_dir=".")

    # Plain globs: brace expansion is a shell feature, so match each
    # extension separately.
    tables = cluster_glob("*.csv", "data", config) + cluster_glob("*.json", "data", config)

    print(cluster_count_files("data", "*.csv", config))   # recursive: 2
    usage = cluster_du("data", config)
    print(usage.file_count, usage.total_bytes)

Missing paths
~~~~~~~~~~~~~

.. code-block:: python

    from clustrix import cluster_exists, cluster_stat
    from clustrix.config import ClusterConfig

    config = ClusterConfig(cluster_type="local", local_work_dir=".")

    try:
        cluster_stat("nonexistent.txt", config)
    except FileNotFoundError:
        print("File does not exist")

    print(cluster_exists("nonexistent.txt", config))      # False

See Also
--------

- :doc:`config` - Configuration management
- :doc:`decorator` - Using filesystem utilities with the @cluster decorator