"""A job whose agents could not reach the model must say so: failed, with the reason."""
import time

from upstream.admissions import Store
from upstream.agents import BudgetError, Network
from upstream.gateway import Gateway


class NoCredit:
    class messages:
        @staticmethod
        def create(**kw):
            raise BudgetError("Your credit balance is too low to access the model.")


def test_job_fails_loudly_when_the_model_is_unreachable():
    net = Network(Gateway(Store.seeded()), client=NoCredit())
    j = net.submit("Process the refund request from A-107.", agent="finance")
    for _ in range(50):
        if net.job(j["job_id"])["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    job = net.job(j["job_id"])
    assert job["status"] == "failed"
    assert "credit" in (job["error"] or "")
