from .decorator import cluster, resume
from .job_status import cancel, jobs, status
from .config import ClusterConfig, configure, get_config
from .executor import ClusterExecutor
from .ssh_utils import (
    setup_ssh_keys,
    setup_ssh_keys_with_fallback,
    find_ssh_keys,
    list_ssh_keys,
    add_host_key,
)
from .filesystem import (
    ClusterFilesystem,
    FileInfo,
    DiskUsage,
    cluster_ls,
    cluster_find,
    cluster_stat,
    cluster_exists,
    cluster_isdir,
    cluster_isfile,
    cluster_glob,
    cluster_du,
    cluster_count_files,
)
from .staging import (
    DataPackage,
    PackagedFile,
    StagingError,
    data_package,
    list_data_packages,
    delete_data_package,
    materialize_packages,
)
from .profile_manager import ProfileManager, adopt_profile_store
from .modern_notebook_widget import (
    ModernClustrixWidget,
    create_modern_cluster_widget,
    display_modern_widget,
    show_widget,
)

# Imported unconditionally: ``%load_ext clustrix`` looks for
# ``clustrix.load_ipython_extension``. It used to be bound only when an
# IPython shell already existed at import time, so a process that imported
# clustrix first and opened a shell afterwards (``IPython.embed()``, a test)
# was told "The clustrix module is not an IPython extension".
from .notebook_magic import auto_display_on_import, load_ipython_extension
from .hf_spending import huggingface_spending

__version__ = "0.2.0"


def __getattr__(name):
    # Loaded when first asked for: a program that marks no function with
    # ``parallel=True`` never loads the code that divides loops.
    if name in ("LoopError", "explain"):
        from . import parallelize

        return getattr(parallelize, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "cluster",
    "cancel",
    "jobs",
    "resume",
    "status",
    "configure",
    "get_config",
    "ClusterConfig",
    "ClusterExecutor",
    "LoopError",
    "explain",
    "huggingface_spending",
    "setup_ssh_keys",
    "setup_ssh_keys_with_fallback",
    "find_ssh_keys",
    "list_ssh_keys",
    "add_host_key",
    "ClusterFilesystem",
    "FileInfo",
    "DiskUsage",
    "cluster_ls",
    "cluster_find",
    "cluster_stat",
    "cluster_exists",
    "cluster_isdir",
    "cluster_isfile",
    "cluster_glob",
    "cluster_du",
    "cluster_count_files",
    "DataPackage",
    "PackagedFile",
    "StagingError",
    "data_package",
    "list_data_packages",
    "delete_data_package",
    "materialize_packages",
    "ProfileManager",
    "adopt_profile_store",
    "ModernClustrixWidget",
    "create_modern_cluster_widget",
    "display_modern_widget",
    "show_widget",
    "load_ipython_extension",
]

# Auto-register IPython magic command and display widget if in notebook environment
try:
    from IPython import get_ipython

    ipython = get_ipython()
    if ipython is not None:
        # Load the magic command (only register once)
        if not hasattr(ipython, "_clustrix_magic_loaded"):
            load_ipython_extension(ipython)
            ipython._clustrix_magic_loaded = True

        # Always auto-display widget if in notebook (even on re-imports)
        auto_display_on_import()
except (ImportError, AttributeError):
    # Not in IPython/Jupyter environment
    pass
