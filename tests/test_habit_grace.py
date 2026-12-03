"""A Habit uses Grace Period too (issue #10, 2026-12-03).

The trigger is the one Responsibilities use for auto-cancel: overdue by the day rule (blank Grace Period = 0). A Habit
is never cancelled: when overdue it is rolled to the current period exactly as before (Due Date, Occurrence # 1,
counters reset, Period Key), and that happens before the "create a task if none covers the period" step, so the existing
page is reused. A Grace Period above 0 lets it linger first, exactly like a Responsibility: it is left untouched, it does
not cover the current period, and a task is created for the current period (several open tasks are allowed)."""
from datetime import datetime
from unittest.mock import MagicMock

import pytest

import recurring_tasks
from helpers import fake_status_group, make_definition, make_task

TASKS_DS = "test-tasks-db"
DEFS_DS = "b" * 32


def local(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi).astimezone()


@pytest.fixture
def governance(monkeypatch):
    monkeypatch.setattr(recurring_tasks, "_get_status_group", fake_status_group)
    recurring_tasks.configure_pairs([{
        "definitions_data_source_id": DEFS_DS, "tasks_data_source_id": TASKS_DS, "closed_date_field": "Closed Date",
        "non_completion_statuses": [], "inherit_include_properties": [],
    }], week_start_day=0, day_start_hour=3)

    def run(now, tasks, period="Day", grace=None, cadence="Once per period", cadence_n=None, write_error=None, task_type="Habit", create_page=None):
        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(now.year, now.month, now.day, now.hour, now.minute)
        monkeypatch.setattr(recurring_tasks, "datetime", Frozen)
        definition = make_definition(task_type, period=period, cadence_type=cadence, cadence_n=cadence_n)
        definition["properties"]["Grace Period (days)"] = {"type": "number", "number": grace}
        client = MagicMock()
        client.get_schema.return_value = {"properties": {}}
        client.query_database.side_effect = lambda ds, **kw: [definition] if ds == DEFS_DS else tasks
        def write(page_id, props, **kw):
            if write_error:
                raise write_error
            return {"id": page_id}
        client.update_page_properties.side_effect = write
        client.create_page.return_value = {"id": "new-task", "properties": {}}
        if create_page:
            client.create_page.side_effect = create_page
        recurring_tasks.run_recurring_governance(client)
        return client
    yield run
    recurring_tasks.configure_pairs([], 0, 3)


def updates(client):
    return {c.args[0]: c.args[1] for c in client.update_page_properties.call_args_list}


def due_written(client, task_id):
    """The Due Date the run wrote to the task, or None (other governance steps may write other fields to it)."""
    return (updates(client).get(task_id) or {}).get("Due Date")


def habit(task_id, due_start, due_end):
    return make_task(task_id, "Not started", due_start=due_start, due_end=due_end)


# Week of Monday 2026-11-30; Wednesday 12-02's single-day range, as an Anchor Day task has it.
WED = ("2026-12-02T03:00:00", "2026-12-03T02:59:00")
THU_NOON = local(2026, 12, 3, 12)


# ---- from an earlier period ---------------------------------------------------------------------------

def test_a_habit_from_yesterday_is_rolled_to_today_with_a_blank_grace_period(governance):
    client = governance(local(2026, 11, 29, 12), [habit("h1", "2026-11-28T03:00:00", "2026-11-29T02:59:00")])
    props = updates(client)["h1"]
    assert due_written(client, "h1")["date"]["start"].startswith("2026-11-29")
    assert props["Due Date Update Count"] == {"number": 0} and props["First Due Date"] == {"date": None}


def test_a_grace_period_lets_an_earlier_habit_linger(governance):
    tasks = [habit("h1", "2026-11-28T03:00:00", "2026-11-29T02:59:00")]
    assert due_written(governance(local(2026, 11, 29, 12), tasks, grace=1), "h1") is None
    assert due_written(governance(local(2026, 11, 30, 12), tasks, grace=1), "h1") is not None


# ---- overdue inside the current period (its Anchor Day passed) ----------------------------------------

def test_a_habit_whose_day_passed_is_rolled_the_same_way_and_stays_open_till_the_end_of_the_period(governance):
    client = governance(THU_NOON, [habit("h1", *WED)], period="Week")
    props = updates(client)["h1"]
    assert props["Occurrence # this Period (Recurring Task)"] == {"number": 1} and props["Due Date Update Count"] == {"number": 0}
    assert due_written(client, "h1")["date"]["end"] > "2026-12-03"


def test_it_is_left_alone_on_its_own_day_and_while_its_grace_period_runs(governance):
    assert due_written(governance(local(2026, 12, 2, 18), [habit("h1", *WED)], period="Week"), "h1") is None
    assert due_written(governance(THU_NOON, [habit("h1", *WED)], period="Week", grace=1), "h1") is None
    assert due_written(governance(local(2026, 12, 4, 12), [habit("h1", *WED)], period="Week", grace=1), "h1") is not None


# ---- the existing page is reused before a new task is created ----------------------------------------

def test_an_overdue_habit_is_rolled_and_no_new_task_is_created(governance):
    client = governance(local(2026, 11, 29, 12), [habit("h1", "2026-11-28T03:00:00", "2026-11-29T02:59:00")])
    assert due_written(client, "h1") is not None
    client.create_page.assert_not_called()


def test_a_habit_lingering_in_its_grace_period_is_left_alone_and_a_task_is_created_for_the_current_period(governance):
    client = governance(local(2026, 11, 29, 12), [habit("h1", "2026-11-28T03:00:00", "2026-11-29T02:59:00")], grace=1)
    assert due_written(client, "h1") is None                  # the old one stays as it is
    client.create_page.assert_called_once()                   # and today's task is created


def test_a_responsibility_with_a_grace_period_behaves_the_same_way(governance):
    """The rule the Habit follows: the Responsibility lingering in its grace period does not cover the current period."""
    client = governance(local(2026, 11, 29, 12), [habit("h1", "2026-11-28T03:00:00", "2026-11-29T02:59:00")], grace=1, task_type="Responsibility")
    assert "h1" not in {c.args[0] for c in client.update_page_properties.call_args_list if c.args[1].get("Status")}
    client.create_page.assert_called_once()


def test_a_habit_is_never_cancelled(governance):
    client = governance(local(2026, 12, 20, 12), [habit("h1", *WED)], period="Week")
    assert all(c.args[1].get("Status") != {"status": {"name": "Cancelled"}} for c in client.update_page_properties.call_args_list)


def test_a_failed_roll_forward_is_a_governance_problem_so_the_pass_is_retried(governance):
    governance(local(2026, 11, 29, 12), [habit("h1", "2026-11-28T03:00:00", "2026-11-29T02:59:00")],
               write_error=TimeoutError("Read timed out"))
    problems = recurring_tasks.governance_problems()
    assert len(problems) == 1 and "could not roll forward a task: Read timed out" in problems[0] and "Fix:" in problems[0]


def test_a_data_source_without_a_default_template_gets_the_task_without_a_template(governance):
    """Found by the live sandbox 2026-12-03: Notion answers 400 'No default template is configured' when the data
    source has none; the task is then created with template type none instead of not at all."""
    templates = []

    class NoDefaultTemplate(Exception):
        response = None
    def create_page(db_id, props, icon=None, template=None):
        templates.append(template["type"])
        if template["type"] == "default":
            raise NoDefaultTemplate("400 Bad Request (No default template is configured for this data source)")
        return {"id": "new-task", "properties": {}}
    import recurring_tasks as rt
    original = rt._error_text
    rt._error_text = lambda e: str(e)
    try:
        client = governance(local(2026, 11, 29, 12), [habit("h1", "2026-11-28T03:00:00", "2026-11-29T02:59:00")], grace=1,
                            create_page=create_page)
    finally:
        rt._error_text = original
    assert templates == ["default", "none"]
    assert recurring_tasks.governance_problems() == []
