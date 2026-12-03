"""A governance pass that fails on a timeout or a reset connection is run again after a few minutes (2026-12-03, prod).

Before this, the daily 03:00 pass was marked done as soon as it started: a failed fetch was only logged, no recurring
task was created that day, and the Hub showed the pass as clean."""
import pytest

import daemon
import hub
import recurring_tasks

DEFS, TASKS = "d" * 32, "e" * 32


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    daemon._governance_retry.update(due=None, retries=0)
    recurring_tasks._governance_problems.clear()
    clock = [1000.0]
    monkeypatch.setattr(daemon.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(daemon, "flush_bot_notes", lambda client: None)
    monkeypatch.setattr(hub, "check_unapplied", lambda client: None)
    monkeypatch.setattr(hub, "record_governance", lambda failures, trigger: None)
    monkeypatch.setattr(hub, "flush", lambda client: None)
    monkeypatch.setattr(hub, "mark_verified", lambda client, ok: None)
    yield clock
    daemon._governance_retry.update(due=None, retries=0)
    recurring_tasks._governance_problems.clear()
    recurring_tasks.configure_pairs([], 0, 3)


class TimeoutClient:
    """Reads the definitions fine and times out on the tasks, like the prod log at 03:01."""
    def get_schema(self, ds_id):
        return {"properties": {}}

    def query_database(self, ds_id, filter_payload=None):
        if ds_id == TASKS:
            raise TimeoutError("Read timed out. (read timeout=30)")
        return []


def _configure():
    recurring_tasks.configure_pairs([{"definitions_data_source_id": DEFS, "tasks_data_source_id": TASKS,
                                      "closed_date_field": "Closed Date", "non_completion_statuses": [],
                                      "inherit_include_properties": []}], 0, 3)


def test_a_timeout_reading_the_tasks_is_a_governance_problem_with_a_fix_line():
    _configure()
    recurring_tasks.run_recurring_governance(TimeoutClient())
    problems = recurring_tasks.governance_problems()
    assert len(problems) == 1 and "Read timed out" in problems[0] and TASKS in problems[0] and "Fix:" in problems[0]


def test_the_problems_are_reset_at_the_start_of_each_pass():
    _configure()
    recurring_tasks.run_recurring_governance(TimeoutClient())
    recurring_tasks.configure_pairs([], 0, 3)
    recurring_tasks.run_recurring_governance(TimeoutClient())
    assert recurring_tasks.governance_problems() == []


def test_a_failed_pass_reaches_the_hub_failures_and_schedules_a_retry(monkeypatch, reset):
    recorded = []
    monkeypatch.setattr(hub, "record_governance", lambda failures, trigger: recorded.append((failures, trigger)))
    monkeypatch.setattr(daemon, "GOVERNANCE", [recurring_tasks.run_recurring_governance])
    _configure()
    daemon.run_governance(TimeoutClient(), "daily 03:00 cron")
    assert len(recorded[0][0]) == 1 and "Read timed out" in recorded[0][0][0]
    assert not daemon.governance_retry_due()
    reset[0] += daemon.GOVERNANCE_RETRY_SECONDS
    assert daemon.governance_retry_due()


def test_a_clean_pass_after_a_failed_one_cancels_the_retry(monkeypatch, reset):
    monkeypatch.setattr(daemon, "GOVERNANCE", [lambda client: 1 / 0])
    daemon.run_governance(None, "daily 03:00 cron")
    assert daemon._governance_retry["due"] is not None
    monkeypatch.setattr(daemon, "GOVERNANCE", [lambda client: None])
    daemon.run_governance(None, "RTD activated")
    assert daemon._governance_retry == {"due": None, "retries": 0}


def test_the_retry_gives_up_after_the_maximum_and_waits_for_the_next_trigger(monkeypatch, reset):
    monkeypatch.setattr(daemon, "GOVERNANCE", [lambda client: 1 / 0])
    daemon.run_governance(None, "daily 03:00 cron")                       # fails, retry 1 scheduled
    runs = 0
    while daemon._governance_retry["due"] is not None and runs < 10:
        reset[0] += daemon.GOVERNANCE_RETRY_SECONDS
        assert daemon.governance_retry_due()
        daemon.run_governance(None, daemon.GOVERNANCE_RETRY_TRIGGER)
        runs += 1
    assert runs == daemon.GOVERNANCE_MAX_RETRIES
    assert daemon._governance_retry == {"due": None, "retries": 0}


def test_a_new_trigger_starts_the_retry_count_again(monkeypatch, reset):
    monkeypatch.setattr(daemon, "GOVERNANCE", [lambda client: 1 / 0])
    daemon.run_governance(None, "daily 03:00 cron")
    reset[0] += daemon.GOVERNANCE_RETRY_SECONDS
    daemon.run_governance(None, daemon.GOVERNANCE_RETRY_TRIGGER)
    assert daemon._governance_retry["retries"] == 1
    daemon.run_governance(None, "config applied")                          # fails too; counted from zero
    assert daemon._governance_retry["retries"] == 0 and daemon._governance_retry["due"] is not None
