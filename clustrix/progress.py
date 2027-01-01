"""The short messages a remote ``@cluster`` call prints while it runs.

A call that goes to a cluster can take minutes before anything comes back:
packing the function, uploading it, building an environment, waiting for a
machine. These lines say, from the moment the function is called, that it has
not hung. ``configure(show_progress=False)`` turns them off.
"""

import sys
import threading
import time
from typing import Any, Dict, Optional

#: What a call is sent to, by ``cluster_type``.
_TARGETS = {
    "huggingface": "HuggingFace Jobs",
    "slurm": "the SLURM cluster",
    "ssh": "the SSH host",
}


def _stream() -> Any:
    """Standard output in a notebook; standard error anywhere else.

    A notebook shows standard error as if something had failed. A script's
    standard output may be piped to a file or a program, which these lines
    do not belong in.
    """
    ipython = sys.modules.get("IPython")
    shell = ipython.get_ipython() if ipython is not None else None
    return sys.stdout if getattr(shell, "kernel", None) is not None else sys.stderr


class Progress:
    """What one call has told its user so far.

    Built without a configuration, or with ``show_progress`` off, it prints
    nothing. Its methods may be called from any thread.
    """

    def __init__(self, config: Any = None, name: str = "") -> None:
        self._shown = config is not None and config.show_progress
        self._target = _TARGETS.get(getattr(config, "cluster_type", ""), "the cluster")
        self._name = name
        self._began = time.monotonic()
        self._states: Dict[str, str] = {}
        self._lock = threading.Lock()
        #: How many jobs the call's loop was divided into, once it was. Jobs
        #: are then counted, not named one by one.
        self._pieces = 0

    def _say(self, message: str) -> None:
        if not self._shown:
            return
        try:
            print(f"clustrix: {message}", file=_stream(), flush=True)
        except (OSError, ValueError, AttributeError):
            # A closed, missing or broken stream: a message is never why a
            # call fails.
            self._shown = False

    def called(self) -> None:
        """The function was called; nothing has been packed or sent yet."""
        self._say(f"sending {self._name}() to {self._target}...")

    def building_environment(self) -> None:
        self._say(
            "preparing the Python environment there (this can take several "
            "minutes the first time)..."
        )

    def divided(self, pieces: int) -> None:
        """The call's loop runs as ``pieces`` jobs, about to be submitted."""
        self._pieces = pieces
        self._say(f"the loop in {self._name}() runs as {pieces} jobs.")

    def submitted(self, job_id: str, url: Optional[str] = None) -> None:
        if not self._pieces:
            self._say(
                f"{self._name}() submitted as job {job_id}"
                + (f": {url}" if url else "")
            )

    def taken_back(self, job_id: str) -> None:
        """An earlier call's job is used instead of a new one."""
        if not self._pieces:
            self._say(f"using job {job_id}, submitted by an earlier call.")

    def status(self, job_id: str, status: str) -> None:
        """Say that a job waits or runs, once for each change."""
        with self._lock:
            if self._pieces or self._states.get(job_id) == status:
                return
            self._states[job_id] = status
        if status == "queued":
            self._say("waiting for a machine...")
        elif status == "running":
            first = (
                " (packages are installed first)"
                if self._target == _TARGETS["huggingface"]
                else ""
            )
            self._say(f"running{first}...")

    def finished(self) -> None:
        seconds = round(time.monotonic() - self._began)
        took = (
            f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"
        )
        self._say(f"{self._name}() finished after {took}.")
