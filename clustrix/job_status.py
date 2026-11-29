"""What the jobs on record are doing now, without waiting for any (#183).

``clustrix.jobs(live=True)`` and ``clustrix.status(key)`` ask the backend
about recorded jobs through the status paths a waiting call uses
(``ClusterExecutor.recorded_job_status``, which goes through
``SchedulerManager.check_job_status``). Nothing here downloads or loads a
result, and no HMAC key leaves the record.

Only a record whose target is the current configuration's is checked: a
record names a host, and connecting to it on the record's word would skip
the trust rules the configuration's own host is held to. Any other record
is reported as not checked, with the target it names.

HuggingFace Jobs keep no records yet, so none are checked here.
"""

import logging
from typing import Any, Dict, List, Optional

from .config import get_config
from .executor_core import ClusterExecutor
from .job_records import (
    CANCELLED,
    DELIVERED,
    FAILED,
    SUBMITTED,
    JobRecord,
    list_records,
    target_of,
)

logger = logging.getLogger(__name__)

#: What ``live`` can be.
LIVE_STATES = ("queued", "running", "completed", "failed", "cancelled", "unknown")

#: A recorded state that already says how the job ended.
_ENDED = {DELIVERED: "completed", FAILED: "failed", CANCELLED: "cancelled"}


class _Checker:
    """One connection, made on first need, for every record checked at once."""

    def __init__(self, config) -> None:
        self.config = config
        self.executor: Optional[ClusterExecutor] = None
        self.unreachable: Optional[str] = None

    def __enter__(self) -> "_Checker":
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.executor is not None:
            self.executor.disconnect()

    def check(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """``entry`` (a listed record) with ``live`` and ``note`` added."""
        live, note = self._live(entry)
        return {**entry, "live": live, "note": note}

    def _live(self, entry: Dict[str, Any]):
        target = entry.get("target") or {}
        if entry.get("backend") != self.config.cluster_type or target != target_of(
            self.config
        ):
            return None, (
                f"not checked: record is for {entry.get('backend')} on "
                f"{target.get('cluster_host')}; configure that target to check it"
            )
        state = entry.get("state")
        if state in _ENDED:
            return _ENDED[state], f"recorded as {state}"
        if state != SUBMITTED:
            return "unknown", (
                "never submitted: the client stopped before the scheduler "
                "gave the job an id"
            )
        if self.config.cluster_type not in ("ssh", "slurm"):
            return "unknown", f"{self.config.cluster_type} jobs are not checked"
        record = JobRecord.load(entry["key"], self.config)
        if record is None:
            return "unknown", "the record could not be trusted (see the log)"
        if self.unreachable is not None:
            return "unknown", self.unreachable
        if self.executor is None:
            self.executor = ClusterExecutor(self.config)
            try:
                self.executor.connect()
            except Exception as error:  # noqa: BLE001 - a status is never fatal
                self.unreachable = (
                    f"could not reach {self.config.cluster_host}: "
                    f"{type(error).__name__}: {error}"
                )
                return "unknown", self.unreachable
        try:
            live = self.executor.recorded_job_status(record)
        except Exception as error:  # noqa: BLE001 - a status is never fatal
            return "unknown", f"{type(error).__name__}: {error}"
        if live in ("unknown", "failed"):
            # Delivered while it was being asked about: the call that waited
            # for it collected the result and may have removed its files,
            # which reads as unknown (slurm) or failed (ssh).
            now = JobRecord.load(entry["key"], self.config)
            if now is not None and now.state in _ENDED:
                return _ENDED[now.state], f"recorded as {now.state}"
        return live, None


def jobs(live: bool = False) -> List[Dict[str, Any]]:
    """The job records on this machine, newest first, without their HMAC keys.

    Each entry holds the call key, the backend and target, the scheduler
    job id, the recorded ``state``, ``created``/``submitted_at``/``updated``
    times, and for a piece of a divided loop its ``piece`` (position,
    count) and ``group`` key. With ``live=True`` each also gets ``live``
    (one of :data:`LIVE_STATES`, or ``None`` when not checked) and a
    ``note`` saying why, from the backend, without waiting for anything.
    """
    listed = list_records()
    if not live:
        return listed
    with _Checker(get_config()) as checker:
        return [checker.check(entry) for entry in listed]


def status(key: str) -> Dict[str, Any]:
    """The live status of one recorded job, or of every piece of one loop.

    Checked against the current configuration (:func:`clustrix.get_config`);
    see :func:`status_under`.
    """
    return status_under(key, get_config())


def status_under(key: str, config) -> Dict[str, Any]:
    """The live status of the job or loop recorded under ``key``, for ``config``.

    ``key`` is a call key, or a divided loop's ``group`` key (both are
    listed by :func:`jobs`). For a job: its entry from :func:`jobs` with
    ``live`` and ``note``. For a loop: ``pieces`` (each such an entry, in
    order), ``done`` and ``total``, ``summary`` ("3 of 8 done") and
    ``live`` -- ``completed`` when every piece is, ``failed`` or
    ``cancelled`` when any piece is, else the first piece's state that is
    not ``completed``. An unreachable host gives ``unknown`` with the
    reason in ``note``; nothing raises but an unknown key.

    Raises:
        LookupError: no record has ``key`` as its call or group key.
    """
    listed = list_records()
    single = [entry for entry in listed if entry.get("key") == key]
    pieces = [entry for entry in listed if entry.get("group") == key]
    if not single and not pieces:
        raise LookupError(
            f"No job record {key}; clustrix.jobs() lists the records on this "
            "machine."
        )
    with _Checker(config) as checker:
        if single:
            return checker.check(single[0])
        checked = [
            checker.check(entry)
            for entry in sorted(pieces, key=lambda e: (e.get("piece") or [0])[0])
        ]
    total = max((entry.get("piece") or [0, 0])[1] for entry in checked)
    done = sum(1 for entry in checked if entry["live"] == "completed")
    lives = [entry["live"] for entry in checked]
    if len(checked) == total and all(live == "completed" for live in lives):
        overall: Optional[str] = "completed"
    elif "failed" in lives:
        overall = "failed"
    elif "cancelled" in lives:
        overall = "cancelled"
    else:
        overall = next((live for live in lives if live != "completed"), None)
    return {
        "key": key,
        "pieces": checked,
        "done": done,
        "total": total,
        "summary": f"{done} of {total} done",
        "live": overall,
    }
