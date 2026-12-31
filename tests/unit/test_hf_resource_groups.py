"""Jobs billed to a HuggingFace resource group, whose spending is limited.

The client is a real ``HfApi`` speaking HTTP; the server it is pointed at is on
this machine and answers in the shapes HuggingFace's own API was seen to use.
"""

import datetime
import http.server
import json
import threading

import pytest
from huggingface_hub import HfApi
from huggingface_hub.errors import HfHubHTTPError

import clustrix
from clustrix.config import ClusterConfig
from clustrix.hf_jobs import RESOURCE_GROUP_LABEL, HFJobsManager
from clustrix.hf_spending import spending_of
from clustrix.utils import serialize_function

GROUP = "0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba98"
JOB = "6b0ba8256c5d61fff18ea793"
WHOAMI = {
    "name": "student",
    "type": "user",
    "orgs": [
        {
            "name": "an-org",
            "resourceGroups": [{"id": GROUP, "name": "course", "role": "write"}],
        },
        {
            "name": "another-org",
            "resourceGroups": [{"id": OTHER, "name": "lab", "role": "write"}],
        },
    ],
}


def _job(**extra):
    return {
        "id": JOB,
        "createdAt": "2026-12-31T00:00:00.000Z",
        "owner": {"id": "1", "name": "an-org", "type": "org"},
        "status": {"stage": "RUNNING", "message": None},
        "flavor": "cpu-upgrade",
        **extra,
    }


class _Hub:
    """``answers`` maps the start of ``"METHOD /path"`` to (status, body)."""

    def __init__(self, answers):
        self.asked = []
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self):
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                what = f"{self.command} {self.path}"
                hub.asked.append((what, json.loads(sent) if sent else None))
                matching = [key for key in answers if what.startswith(key)]
                status, body = answers[max(matching, key=len)]
                body = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _answer

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def sent_to(self, start):
        return [body for what, body in self.asked if what.startswith(start)]

    def manager(self, **settings):
        settings.setdefault("hf_namespace", "an-org")
        settings.setdefault("hf_resource_group_id", GROUP)
        manager = HFJobsManager(
            ClusterConfig(cluster_type="huggingface", hf_token="t", **settings)
        )
        url = f"http://127.0.0.1:{self.server.server_address[1]}"
        manager._api = HfApi(endpoint=url, token="example-token")
        return manager


@pytest.fixture
def hub():
    started = []

    def start(answers=None):
        started.append(
            _Hub(
                {
                    "GET /api/whoami-v2": (200, WHOAMI),
                    "POST /api/buckets": (
                        200,
                        {"url": "https://huggingface.co/buckets/a/b"},
                    ),
                    "POST /api/jobs/an-org": (200, _job()),
                    **(answers or {}),
                }
            )
        )
        return started[-1]

    yield start
    for one in started:
        one.server.shutdown()
        one.server.server_close()


def _submit(manager):
    return manager.submit_job(serialize_function(len, ("abc",), {}), {})


class TestAJobIsBilledToTheGroupOrNotAtAll:
    def test_the_group_goes_with_the_job_and_its_bucket(self, hub):
        server = hub()
        assert _submit(server.manager()) == JOB
        (job,) = server.sent_to("POST /api/jobs/an-org")
        assert job["resourceGroupId"] == GROUP
        assert job["labels"][RESOURCE_GROUP_LABEL] == GROUP
        (bucket,) = server.sent_to("POST /api/buckets")
        assert bucket["resourceGroupId"] == GROUP
        # A bucket belongs to one group, and a contributor can write only to
        # a bucket of their own.
        name = f"an-org/clustrix-jobs-student-{GROUP}"
        assert job["volumes"][0]["source"] == name

    def test_without_the_setting_nothing_is_said_of_groups(self, hub):
        server = hub()
        _submit(server.manager(hf_resource_group_id=None))
        (job,) = server.sent_to("POST /api/jobs/an-org")
        assert "resourceGroupId" not in job
        assert RESOURCE_GROUP_LABEL not in (job.get("labels") or {})
        assert job["volumes"][0]["source"] == "an-org/clustrix-jobs-student"

    def test_who_is_asking_is_asked_once(self, hub):
        server = hub()
        manager = server.manager()
        for _ in range(3):
            _submit(manager)
        assert len(server.sent_to("GET /api/whoami-v2")) == 1

    def test_an_account_of_ones_own_has_one_bucket(self, hub):
        server = hub()
        manager = server.manager(hf_namespace=None, hf_resource_group_id=None)
        assert manager._job_bucket() == "student/clustrix-jobs"
        folder = {"bucket_id": "student/clustrix-jobs", "folder": "0" * 32}
        assert manager.recorded_job_problem(JOB, folder) is None

    @pytest.mark.parametrize("wrong", [OTHER, "a" * 24, "course", GROUP + "0"])
    def test_a_group_huggingface_would_ignore_is_refused(self, hub, wrong):
        """HuggingFace runs such a job, and bills the organization."""
        server = hub()
        with pytest.raises(ValueError) as refused:
            _submit(server.manager(hf_resource_group_id=wrong))
        print(refused.value)
        assert f"course ({GROUP})" in str(refused.value)
        assert "not submitted" in str(refused.value)
        assert not [what for what, _ in server.asked if what.startswith("POST")]

    def test_so_is_one_whose_organization_is_not_named(self, hub):
        server = hub()
        with pytest.raises(ValueError, match="needs hf_namespace"):
            _submit(server.manager(hf_namespace=None))
        assert server.asked == []

    def test_a_checked_group_is_checked_again_for_another_organization(self, hub):
        server = hub()
        manager = server.manager()
        _submit(manager)
        manager.config.hf_namespace = "another-org"
        with pytest.raises(ValueError, match="not a resource group of another-org"):
            _submit(manager)

    def test_and_one_that_could_not_be_checked(self, hub):
        server = hub({"GET /api/whoami-v2": (403, {"error": "Forbidden"})})
        with pytest.raises(HfHubHTTPError):
            _submit(server.manager())
        assert not [what for what, _ in server.asked if what.startswith("POST")]

    def test_a_job_is_not_taken_back_for_another_group(self):
        from clustrix.job_records import target_of

        def target(group):
            return target_of(
                ClusterConfig(
                    cluster_type="huggingface",
                    hf_namespace="an-org",
                    hf_resource_group_id=group,
                )
            )

        assert target(GROUP) != target(OTHER)
        assert "hf_resource_group_id" not in target(None)

    def test_a_large_data_package_goes_to_the_groups_own_repository(self):
        from clustrix.staging import _hf_repo

        config = ClusterConfig(hf_namespace="an-org", hf_resource_group_id=GROUP)
        assert _hf_repo(config) == f"an-org/clustrix-data-{GROUP}"
        config.hf_resource_group_id = None
        assert _hf_repo(config) == "an-org/clustrix-data"


class TestAReachedLimitIsNamed:
    @pytest.mark.parametrize("status", [402, 403])
    def test_when_a_job_is_refused(self, hub, status):
        said = "Resource group spend limit reached"
        server = hub({"POST /api/jobs/an-org": (status, {"error": said})})
        with pytest.raises(HfHubHTTPError) as refused:
            _submit(server.manager())
        print(refused.value)
        assert "reached its spending limit for this calendar month" in str(
            refused.value
        )
        assert "may not start jobs" not in str(refused.value)

    def test_when_the_refusal_does_not_say_why(self, hub):
        """HuggingFace documents only "an authorization error"."""
        server = hub({"POST /api/jobs/an-org": (403, {"error": "Forbidden"})})
        with pytest.raises(HfHubHTTPError) as refused:
            _submit(server.manager())
        assert f"Or resource group {GROUP} has reached" in str(refused.value)

    def test_when_a_running_job_is_stopped(self, hub, monkeypatch):
        monkeypatch.setattr("clustrix.hf_jobs.LOG_FETCH_ATTEMPTS", 1)
        stopped = _job(
            status={
                "stage": "CANCELED",
                "message": "Resource group spend limit reached",
            }
        )
        server = hub({f"GET /api/jobs/an-org/{JOB}": (200, stopped)})
        manager = server.manager()
        manager.track(JOB, "k" * 64)
        manager.api.fetch_job_logs = lambda **_: iter(())
        with pytest.raises(RuntimeError) as failed:
            manager.wait_for_result(JOB)
        print(failed.value)
        assert "HuggingFace stopped Job" in str(failed.value)
        assert "spending limit for this calendar month" in str(failed.value)
        assert "hf_job_timeout" not in str(failed.value)


def _usage(*rows, month=None):
    month = month or f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m}"
    return {
        "currency": "USD",
        "periods": [
            {
                "period": f"{month}-01T00:00:00.000Z",
                "resourceGroups": [
                    {
                        "id": group,
                        "name": "n",
                        "inference": {"requestCount": 1, "costCents": 50},
                        "compute": {
                            "spaces": {"uptimeSec": 1, "costCents": 25},
                            "endpoints": {"uptimeSec": 0, "costCents": 0},
                            "jobs": {"uptimeSec": 9, "costCents": jobs},
                        },
                    }
                    for group, jobs in rows
                ],
            }
        ],
    }


class TestSpending:
    GROUPS = f"GET /api/organizations/an-org/resource-groups/{GROUP}"
    USAGE = "GET /api/organizations/an-org/billing/usage-by-resource-group"

    def test_huggingfaces_own_count(self, hub):
        server = hub(
            {
                self.GROUPS: (200, {"id": GROUP, "spendLimits": {"jobs": 2500}}),
                self.USAGE: (200, _usage((None, 9999), (OTHER, 700), (GROUP, 125))),
            }
        )
        assert spending_of(server.manager()) == {
            "resource_group": "course",
            "month": f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m}",
            "limits": {"jobs": 25.0, "total": None},
            "spent": {"jobs": 1.25, "total": 2.0},
            "estimated": False,
        }

    @pytest.mark.parametrize(
        "usage", [_usage((OTHER, 5)), _usage((GROUP, 5), month="2020-01")]
    )
    def test_a_group_with_no_row_this_month_spent_nothing(self, hub, usage):
        server = hub({self.GROUPS: (200, {"id": GROUP}), self.USAGE: (200, usage)})
        spending = spending_of(server.manager())
        assert spending["spent"] == {"jobs": 0.0, "total": 0.0}
        assert spending["limits"] == {"jobs": None, "total": None}

    def test_a_member_who_may_not_see_it_gets_a_labelled_estimate(self, hub, caplog):
        now = datetime.datetime.now(datetime.timezone.utc)
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        def at(moment):
            return f"{moment:%Y-%m-%dT%H:%M:%S.000Z}"

        hour = datetime.timedelta(hours=1)
        done = {"stage": "COMPLETED", "message": None}
        jobs = [
            # Two hours, of which only the one in this month counts.
            _job(startedAt=at(month - hour), finishedAt=at(month + hour), status=done),
            _job(
                startedAt=at(month - 3 * hour), finishedAt=at(month - hour), status=done
            ),
            _job(startedAt=None),
            # Ended, and HuggingFace does not say when: not still running.
            _job(startedAt=at(month), status={"stage": "CANCELED", "message": None}),
            # Hardware with no price is left out, with a warning.
            _job(startedAt=at(month), flavor="retired"),
        ]
        price = {
            "name": "cpu-upgrade",
            "prettyName": "CPU upgrade",
            "cpu": "8 vCPU",
            "ram": "32 GB",
            "accelerator": None,
            "unitCostMicroUSD": 500,
            "unitCostUSD": 0.0005,
            "unitLabel": "minute",
        }
        refused = (403, {"error": "You don't have the required permissions"})
        server = hub(
            {
                self.GROUPS: refused,
                self.USAGE: refused,
                "GET /api/jobs/hardware": (200, [price]),
                "GET /api/jobs/an-org": (200, jobs),
            }
        )
        spending = spending_of(server.manager())
        assert spending["estimated"] is True
        assert "no price for retired" in caplog.text
        assert spending["limits"] is None
        assert spending["spent"] == {"jobs": 0.03, "total": None}
        (listing,) = [
            w for w, _ in server.asked if w.startswith("GET /api/jobs/an-org")
        ]
        assert GROUP in listing, "only this group's jobs are asked for"

    @pytest.mark.parametrize(
        "limits, spent, estimated, said",
        [
            (
                {"jobs": 25.0, "total": 40.0},
                1.25,
                False,
                "$1.25 spent on jobs in 2026-12; limit $25.00 for jobs and $40.00 for everything.",
            ),
            (
                {"jobs": None, "total": None},
                0.0,
                False,
                "$0.00 spent on jobs in 2026-12; no limit is set.",
            ),
            (
                None,
                0.03,
                True,
                "About $0.03 spent on jobs submitted by clustrix (an estimate) in 2026-12; this token may not see the limit.",
            ),
        ],
    )
    def test_in_one_sentence(self, limits, spent, estimated, said):
        from clustrix.hf_spending import spending_line

        spending = {
            "resource_group": "course",
            "month": "2026-12",
            "limits": limits,
            "spent": {"jobs": spent, "total": None},
            "estimated": estimated,
        }
        assert spending_line(spending) == said

    def test_it_needs_a_group(self):
        with pytest.raises(ValueError, match="hf_resource_group_id"):
            clustrix.huggingface_spending(ClusterConfig(hf_namespace="an-org"))


def test_a_job_canceled_without_a_reason_may_have_met_the_spending_limit():
    """HuggingFace stopped a job whose group had passed its limit as CANCELED
    with no message, so "no reason given" was all the user was told."""
    of_a_group = HFJobsManager(
        ClusterConfig(
            cluster_type="huggingface",
            hf_namespace="my-org",
            hf_resource_group_id="0123456789abcdef01234567",
        )
    )
    said = of_a_group._why_no_result("job1", "CANCELED", None, "last line")
    print(said)
    assert "clustrix did not cancel it" in said
    assert "0123456789abcdef01234567 may have reached its spending limit" in said
    assert "last line" in said

    of_none = HFJobsManager(ClusterConfig(cluster_type="huggingface"))
    said = of_none._why_no_result("job1", "CANCELED", None, "last line")
    assert "clustrix did not cancel it" in said
    assert "spending limit" not in said
    assert "canceled" not in of_a_group._why_no_result("j", "ERROR", None, "x")
