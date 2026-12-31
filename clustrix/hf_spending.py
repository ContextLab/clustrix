"""This month's HuggingFace spending and limits for a resource group."""

import datetime
import logging
from typing import Any, Dict, Optional

from huggingface_hub.errors import HfHubHTTPError
from huggingface_hub.utils import build_hf_headers, get_session, hf_raise_for_status

from .config import ClusterConfig, get_config
from .credential_release import HUGGINGFACE_ENDPOINT
from .hf_jobs import RESOURCE_GROUP_LABEL, HFJobsManager

logger = logging.getLogger(__name__)


def huggingface_spending(config: Optional[ClusterConfig] = None) -> Dict[str, Any]:
    """This month's spending, and its limits, of ``hf_resource_group_id``.

    Returns a dictionary; every amount is in US dollars:

    * ``resource_group`` and ``month`` (``"2026-12"``, in UTC, as HuggingFace
      counts);
    * ``limits``: ``{"jobs": ..., "total": ...}``, ``None`` for a limit that is
      not set. HuggingFace applies the stricter. The whole entry is ``None``
      when the token may not read them;
    * ``spent``: ``{"jobs": ..., "total": ...}``;
    * ``estimated``: ``False`` when ``spent`` is HuggingFace's own count. It
      shows that only to some members. For the others ``spent`` is worked out
      from running time and the price of the hardware, for the jobs that
      clustrix submitted to the group and the token can see, so it leaves out
      everything else the group paid for, and its ``total`` is ``None``.
    """
    return spending_of(HFJobsManager(config or get_config()))


def spending_of(manager: HFJobsManager) -> Dict[str, Any]:
    """:func:`huggingface_spending`, asked through ``manager``."""
    group = manager.resource_group()
    if group is None:
        raise ValueError(
            "Set hf_resource_group_id first: spending is counted, and limited, "
            "for a resource group."
        )
    organization = manager.config.hf_namespace
    now = datetime.datetime.now(datetime.timezone.utc)
    limits = _read(manager, f"{organization}/resource-groups/{group['id']}")
    usage = _read(manager, f"{organization}/billing/usage-by-resource-group")
    return {
        "resource_group": group["name"],
        "month": f"{now:%Y-%m}",
        "limits": None if limits is None else _limits(limits),
        "spent": (
            {"jobs": _estimate(manager, group["id"], now), "total": None}
            if usage is None
            else _spent(usage, group["id"], f"{now:%Y-%m}")
        ),
        "estimated": usage is None,
    }


def spending_line(spending: Dict[str, Any]) -> str:
    """:func:`huggingface_spending`'s answer in one sentence."""
    spent = f"${spending['spent']['jobs']:.2f} spent on jobs"
    if spending["estimated"]:
        spent = f"About {spent} submitted by clustrix (an estimate)"
    limits = spending["limits"]
    if limits is None:
        limit = "this token may not see the limit"
    else:
        said = [
            f"${amount:.2f} for {'jobs' if kind == 'jobs' else 'everything'}"
            for kind, amount in limits.items()
            if amount is not None
        ]
        limit = "limit " + " and ".join(said) if said else "no limit is set"
    return f"{spent} in {spending['month']}; {limit}."


def _read(manager: HFJobsManager, path: str) -> Optional[Dict[str, Any]]:
    """An organization's page of HuggingFace's API; ``None`` if not allowed."""
    response = get_session().get(
        f"{manager.api.endpoint or HUGGINGFACE_ENDPOINT}/api/organizations/{path}",
        headers=build_hf_headers(token=manager.api.token),
        timeout=30,
    )
    try:
        hf_raise_for_status(response)
    except HfHubHTTPError:
        if response.status_code in (401, 403):
            return None
        raise
    return response.json()


def _limits(group: Dict[str, Any]) -> Dict[str, Optional[float]]:
    cents = group.get("spendLimits") or {}
    return {
        kind: None if cents.get(kind) is None else cents[kind] / 100
        for kind in ("jobs", "total")
    }


def _spent(usage: Dict[str, Any], group_id: str, month: str) -> Dict[str, float]:
    """HuggingFace's own count. A group that spent nothing has no row."""
    for period in usage["periods"]:
        if not period["period"].startswith(month):
            continue
        for row in period["resourceGroups"]:
            if row["id"] == group_id:
                compute = {k: v["costCents"] for k, v in row["compute"].items()}
                total = sum(compute.values()) + row["inference"]["costCents"]
                return {"jobs": compute["jobs"] / 100, "total": total / 100}
    return {"jobs": 0.0, "total": 0.0}


def _estimate(manager: HFJobsManager, group_id: str, now: datetime.datetime) -> float:
    seconds = {"second": 1, "minute": 60, "hour": 3600}
    prices = {
        hardware.name: hardware.unit_cost_usd / seconds[hardware.unit_label]
        for hardware in manager.api.list_jobs_hardware()
    }
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    dollars = 0.0
    for job in manager.api.list_jobs(
        namespace=manager.config.hf_namespace,
        labels={RESOURCE_GROUP_LABEL: group_id},
    ):
        running = str(job.status.stage).upper() == "RUNNING"
        ended = now if running else job.finished_at
        price = prices.get(str(job.flavor))
        if job.started_at is None or ended is None or ended < month:
            continue
        if price is None:
            logger.warning(
                "The estimate leaves out job %s: HuggingFace lists no price for %s.",
                job.id,
                job.flavor,
            )
            continue
        dollars += (ended - max(job.started_at, month)).total_seconds() * price
    return round(dollars, 4)
