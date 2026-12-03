"""
An open Responsibility is auto-cancelled by the day, not by the clock (2026-11-28).

It is overdue when the current logical day (shifted by day_start_hour) is more than Grace Period days after the
logical day of its Due Date (the end of a range, else the start). A task due today at 06:00 is therefore not cancelled
by an 18:00 run (a restart, a config apply); it is cancelled by the first run of the next logical day. A blank Grace
Period means 0. Habits use the same check (tests/test_habit_grace.py).
"""
from datetime import datetime
from unittest.mock import MagicMock

import pytest

import recurring_tasks
from helpers import fake_status_group, make_definition, make_task

TASKS_DS = "test-tasks-db"
DEFS_DS = "b" * 32


def local(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi).astimezone()


# ---- _is_overdue_by ---------------------------------------------------------------------------------

class TestOverdueByDay:
    def setup_method(self):
        recurring_tasks.init("fake-def-id", "fake-tasks-id", week_start_day=0, day_start_hour=3)

    def test_due_today_earlier_is_not_overdue_at_a_midday_run(self):
        assert recurring_tasks._is_overdue_by(local(2026, 11, 28, 6), 0, now=local(2026, 11, 28, 18)) is False

    def test_due_today_is_overdue_from_the_next_logical_day(self):
        due = local(2026, 11, 28, 6)
        assert recurring_tasks._is_overdue_by(due, 0, now=local(2026, 11, 29, 3)) is True
        assert recurring_tasks._is_overdue_by(due, 0, now=local(2026, 11, 29, 12)) is True

    def test_before_the_cutoff_it_is_still_the_same_logical_day(self):
        due = local(2026, 11, 28, 6)
        assert recurring_tasks._is_overdue_by(due, 0, now=local(2026, 11, 29, 2, 59)) is False

    def test_a_due_time_before_the_cutoff_belongs_to_the_day_before(self):
        due = local(2026, 11, 29, 2, 59)  # the end of a Day range: still logical Nov 28
        assert recurring_tasks._is_overdue_by(due, 0, now=local(2026, 11, 29, 2, 30)) is False
        assert recurring_tasks._is_overdue_by(due, 0, now=local(2026, 11, 29, 3, 0)) is True

    def test_grace_counts_whole_logical_days(self):
        due = local(2026, 11, 28, 6)
        assert recurring_tasks._is_overdue_by(due, 1, now=local(2026, 11, 29, 12)) is False
        assert recurring_tasks._is_overdue_by(due, 1, now=local(2026, 11, 30, 3)) is True

    def test_a_date_only_due_date_is_its_own_logical_day(self):
        due = local(2026, 11, 28)  # "2026-11-28" is parsed as midnight
        assert recurring_tasks._is_overdue_by(due, 0, now=local(2026, 11, 28, 3), date_only=True) is False
        assert recurring_tasks._is_overdue_by(due, 0, now=local(2026, 11, 28, 18), date_only=True) is False
        assert recurring_tasks._is_overdue_by(due, 0, now=local(2026, 11, 29, 3), date_only=True) is True


# ---- governance, end to end with a fake client -----------------------------------------------------------

@pytest.fixture
def governance(monkeypatch):
    """run(now, tasks, period, task_type, grace) runs recurring governance at `now` and returns the fake client."""
    monkeypatch.setattr(recurring_tasks, "_get_status_group", fake_status_group)
    recurring_tasks.configure_pairs([{
        "definitions_data_source_id": DEFS_DS,
        "tasks_data_source_id": TASKS_DS,
        "closed_date_field": "Closed Date",
        "non_completion_statuses": [],
        "inherit_include_properties": [],
    }], week_start_day=0, day_start_hour=3)

    def run(now, tasks, period="Day", task_type="Responsibility", grace=None):
        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(now.year, now.month, now.day, now.hour, now.minute)
        monkeypatch.setattr(recurring_tasks, "datetime", Frozen)
        definition = make_definition(task_type, period=period, cadence_type="Once per period")
        definition["properties"]["Grace Period (days)"] = {"type": "number", "number": grace}
        client = MagicMock()
        client.get_schema.return_value = {"properties": {}}
        client.query_database.side_effect = lambda ds, **kw: [definition] if ds == DEFS_DS else tasks
        client.update_page_properties.side_effect = lambda page_id, props, **kw: {"id": page_id}
        client.create_page.return_value = {"id": "new-task", "properties": {}}
        recurring_tasks.run_recurring_governance(client)
        return client
    return run


def cancelled(client):
    """{task id: Closed Date start} for every task the run cancelled."""
    result = {}
    for call in client.update_page_properties.call_args_list:
        props = call.args[1]
        if props.get("Status") == {"status": {"name": "Cancelled"}}:
            result[call.args[0]] = props["Closed Date"]["date"]["start"]
    return result


def task(task_id, due_start, due_end=None):
    return make_task(task_id, "Not started", due_start=due_start, due_end=due_end)


def test_a_restart_in_the_evening_does_not_cancel_a_task_due_earlier_today(governance):
    client = governance(local(2026, 11, 28, 18), [task("t1", "2026-11-28T06:00:00")])
    assert cancelled(client) == {}


def test_the_next_mornings_run_cancels_it_and_stamps_the_end_of_its_day(governance):
    client = governance(local(2026, 11, 29, 3), [task("t1", "2026-11-28T06:00:00")])
    assert list(cancelled(client)) == ["t1"]
    assert cancelled(client)["t1"].startswith("2026-11-29T02:59")


def test_the_same_holds_for_a_run_later_that_day_such_as_a_restart(governance):
    client = governance(local(2026, 11, 29, 12), [task("t1", "2026-11-28T06:00:00")])
    assert list(cancelled(client)) == ["t1"]


def test_a_blank_grace_period_means_zero(governance):
    client = governance(local(2026, 11, 29, 12), [task("t1", "2026-11-28T06:00:00")], grace=None)
    assert "t1" in cancelled(client)


def test_a_grace_of_one_day_waits_one_more_day(governance):
    tasks = [task("t1", "2026-11-28T06:00:00")]
    assert cancelled(governance(local(2026, 11, 29, 12), tasks, grace=1)) == {}
    assert "t1" in cancelled(governance(local(2026, 11, 30, 3), tasks, grace=1))


def test_a_weekly_task_is_cancelled_the_day_after_its_due_date_not_at_the_end_of_the_week(governance):
    tasks = [task("t1", "2026-11-23T06:00:00")]  # a Monday
    assert cancelled(governance(local(2026, 11, 23, 18), tasks, period="Week")) == {}
    client = governance(local(2026, 11, 24, 12), tasks, period="Week")
    assert list(cancelled(client)) == ["t1"]
    assert cancelled(client)["t1"].startswith("2026-11-24T02:59")  # the end of the due day, not of the week


def test_several_old_tasks_are_all_judged_on_their_own_due_day(governance):
    tasks = [task("old", "2026-11-20T06:00:00"), task("mid", "2026-11-25T06:00:00"),
             task("yesterday", "2026-11-27T06:00:00"), task("today", "2026-11-28T06:00:00")]
    result = cancelled(governance(local(2026, 11, 28, 18), tasks))
    assert set(result) == {"old", "mid", "yesterday"}
    assert result["old"].startswith("2026-11-21T02:59")
    assert result["mid"].startswith("2026-11-26T02:59")
    assert result["yesterday"].startswith("2026-11-28T02:59")


def test_a_range_is_overdue_only_after_its_last_day(governance):
    tasks = [task("t1", "2026-11-28T03:00:00", "2026-11-29T02:59:00")]
    assert cancelled(governance(local(2026, 11, 28, 18), tasks)) == {}
    assert cancelled(governance(local(2026, 11, 29, 2, 30), tasks)) == {}
    assert "t1" in cancelled(governance(local(2026, 11, 29, 3)  , tasks))


def test_a_date_only_due_date_is_cancelled_the_day_after_not_at_the_start_of_its_own_day(governance):
    tasks = [task("t1", "2026-11-28")]
    assert cancelled(governance(local(2026, 11, 28, 3), tasks)) == {}
    client = governance(local(2026, 11, 29, 3), tasks)
    assert cancelled(client)["t1"].startswith("2026-11-29T02:59")


def test_a_habit_due_yesterday_is_not_cancelled(governance):
    client = governance(local(2026, 11, 28, 18), [task("t1", "2026-11-27T06:00:00")], period="Week", task_type="Habit")
    assert cancelled(client) == {}
