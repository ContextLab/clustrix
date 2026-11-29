"""What the jobs on record are doing now, and stopping them (#183).

``clustrix.jobs(live=True)`` and ``clustrix.status(key)`` ask the backend
about recorded jobs through the status paths a waiting call uses
(``ClusterExecutor.recorded_job_status``, which goes through
``SchedulerManager.check_job_status``). Nothing here downloads or loads a
result, and no HMAC key leaves the record. ``clustrix.cancel(key)`` stops
a recorded job through the path an interrupted call uses
(``decorator._cancel_abandoned``: ``scancel``, or a kill of the job's
process) and records it as cancelled.

Only a record whose target is the current configuration's is checked: a
record names a host, and connecting to it on the record's word would skip
the trust rules the configuration's own host is held to. Any other record
is reported as not checked, with the target it names, and is not
cancelled.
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
    records_refused,
    target_name,
    target_of,
)

logger = logging.getLogger(__name__)

#: What ``live`` can be.
LIVE_STATES = ("queued", "running", "completed", "failed", "cancelled", "unknown")

#: The fewest characters of a key that ``status``/``cancel`` accept.
SHORTEST_KEY = 8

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

    def elsewhere(self, entry: Dict[str, Any]) -> Optional[str]:
        """The target a record names, when it is not the configured one."""
        target = entry.get("target") or {}
        if entry.get("backend") == self.config.cluster_type and target == target_of(
            self.config
        ):
            return None
        return f"record is for {entry.get('backend')} on {target_name(target)}"

    def _live(self, entry: Dict[str, Any]):
        other = self.elsewhere(entry)
        if other is not None:
            return None, f"not checked: {other}; configure that target to check it"
        state = entry.get("state")
        if state in _ENDED:
            return _ENDED[state], f"recorded as {state}"
        if state != SUBMITTED:
            return "unknown", (
                "never submitted: the client stopped before the scheduler "
                "gave the job an id"
            )
        record, problem = self._record_and_executor(entry)
        if problem is not None:
            return "unknown", problem
        if self.executor is None:
            raise RuntimeError(
                "_record_and_executor reported no problem but left no executor"
            )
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

    def _record_and_executor(self, entry: Dict[str, Any]):
        """The trusted record of a submitted entry, and a connected executor.

        Returns ``(record, None)``, or ``(None, why not)``.
        """
        if self.config.cluster_type not in ("ssh", "slurm", "huggingface"):
            return None, f"{self.config.cluster_type} jobs are not checked"
        record = JobRecord.load(entry["key"], self.config)
        if record is None:
            return None, "the record could not be trusted (see the log)"
        if self.unreachable is not None:
            return None, self.unreachable
        if self.executor is None and self.config.cluster_type == "huggingface":
            # An HTTP API: nothing to connect to first. A failure to reach
            # it is the status call's, said with its reason.
            self.executor = ClusterExecutor(self.config)
        if self.executor is None:
            self.executor = ClusterExecutor(self.config)
            try:
                self.executor.connect()
            except Exception as error:  # noqa: BLE001 - never fatal here
                self.unreachable = (
                    f"could not reach {self.config.cluster_host}: "
                    f"{type(error).__name__}: {error}"
                )
                return None, self.unreachable
        return record, None

    def cancel(self, entry: Dict[str, Any]) -> str:
        """Cancel the job of a record for this target; says what happened."""
        state = entry.get("state")
        if state in _ENDED:
            return f"not cancelled: recorded as {state}"
        if state != SUBMITTED:
            return "not cancelled: never submitted, so no job to stop"
        record, problem = self._record_and_executor(entry)
        if problem is not None:
            return f"not cancelled: {problem}"
        if self.executor is None:
            raise RuntimeError(
                "_record_and_executor reported no problem but left no executor"
            )
        from .decorator import _cancel_abandoned

        try:
            job_id = self.executor.track_recorded(record)
            if _cancel_abandoned(self.executor, [job_id]):
                return "cancelled"
            now = self.executor.get_job_status(job_id)
        except Exception as error:  # noqa: BLE001 - said, not raised
            return f"not cancelled: {type(error).__name__}: {error}"
        if now in ("completed", "failed"):
            return f"not cancelled: it has already {now}"
        return f"not cancelled: the cancel failed (status {now}; see the log)"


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
    listed by :func:`jobs`), or the start of one (``_recorded_under``). For a job: its entry from :func:`jobs` with
    ``live`` and ``note``. For a loop: ``pieces`` (each such an entry, in
    order), ``done`` and ``total``, ``summary`` ("3 of 8 done") and
    ``live`` -- ``completed`` when every piece is, ``failed`` or
    ``cancelled`` when any piece is, else the first piece's state that is
    not ``completed``. An unreachable host gives ``unknown`` with the
    reason in ``note``; nothing raises but an unknown key.

    Raises:
        LookupError: no record has ``key`` as its call or group key (on
            Windows none is kept: ``job_records.records_refused_on``).
    """
    single, pieces = _recorded_under(key)
    with _Checker(config) as checker:
        if single:
            return checker.check(single[0])
        checked = [checker.check(entry) for entry in pieces]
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


def _recorded_under(key: str):
    """The record whose call key is ``key``, or the pieces of loop ``key``.

    ``key`` may be cut short, to no fewer than :data:`SHORTEST_KEY`
    characters (``clustrix jobs`` shows twelve), when only one call or
    group key starts with it. Returns ``(single, pieces)``: a list of at
    most one entry, and the pieces in order.

    Raises:
        LookupError: no record has ``key`` as its call or group key, or a
            short ``key`` begins more than one, or records are not kept on
            this platform (``job_records.records_refused``).
    """
    refused = records_refused()
    if refused:
        raise LookupError(f"No job record {key}: {refused}.")
    listed = list_records()
    if len(key) >= SHORTEST_KEY:
        starting = {
            full
            for entry in listed
            for full in (entry.get("key"), entry.get("group"))
            if full and full.startswith(key)
        }
        if len(starting) > 1:
            raise LookupError(
                f"{key} begins {len(starting)} job keys; give more of it."
            )
        if starting:
            key = starting.pop()
    single = [entry for entry in listed if entry.get("key") == key]
    pieces = [entry for entry in listed if entry.get("group") == key]
    if not single and not pieces:
        raise LookupError(
            f"No job record {key}; clustrix.jobs() lists the records on this "
            "machine."
        )
    return single, sorted(pieces, key=lambda e: (e.get("piece") or [0])[0])


def cancel(key: str) -> List[Dict[str, Any]]:
    """Cancel the job recorded under ``key``, or every piece of loop ``key``.

    Checked against the current configuration (:func:`clustrix.get_config`);
    see :func:`cancel_under`.
    """
    return cancel_under(key, get_config())


def cancel_under(key: str, config) -> List[Dict[str, Any]]:
    """Cancel the job or loop recorded under ``key``, for ``config``.

    The job is stopped as an interrupted call stops it -- ``scancel`` on
    SLURM, a kill of the job's process on an ssh host -- and its record says
    ``cancelled``, so the next identical call submits it again. A job that
    has already completed or failed is left alone: a completed one's result
    can still be collected (an identical call, or :func:`clustrix.resume`).

    Returns one entry per job (a loop's pieces in order), as :func:`jobs`
    lists it, with ``outcome``: ``"cancelled"``, or ``"not cancelled: ..."``
    and why. An unreachable host is an outcome, not an exception.

    Raises:
        LookupError: no record has ``key`` as its call or group key (on
            Windows none is kept: ``job_records.records_refused_on``).
        ValueError: a record is for another target than ``config``. Nothing
            is cancelled and the record's host is not connected to.
    """
    single, pieces = _recorded_under(key)
    entries = single or pieces
    with _Checker(config) as checker:
        for entry in entries:
            other = checker.elsewhere(entry)
            if other is not None:
                raise ValueError(
                    f"Not cancelled: {other}; configure that target to cancel it."
                )
        return [{**entry, "outcome": checker.cancel(entry)} for entry in entries]
