"""Every log line written while a page's automations run names the page (2026-12-05).

Prod log 2026-12-04/05: `auto_closed_date` logged "Compare groups ..." and "respecting user date" with no page id, so
two pages handled in one poll could not be told apart and a user-reported bug could not be traced to its page."""
import io
import logging

import daemon
import recurring_tasks

PAGE_ID = "42c326b7-c770-8023-bfb3-f5a687301526"
FMT = "%(levelname)s - [%(funcName)s]%(log_context)s - %(message)s"


def capture():
    """A handler built like the daemon's: the same filter and the same page placeholder in the format."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter(FMT))
    handler.addFilter(recurring_tasks.LogContextFilter())
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return stream, handler


def test_a_line_from_an_automation_names_its_page(monkeypatch):
    stream, handler = capture()
    other = logging.getLogger("automations")   # not the daemon's logger: the filter must work on any logger

    def closed_date(client, current, previous):
        other.info("Compare groups: current_group='To-do'")
        return {}

    monkeypatch.setattr(daemon, "AUTOMATIONS", [closed_date])
    try:
        daemon.run_automations_on_page(None, {"id": PAGE_ID, "properties": {}}, {"id": PAGE_ID, "properties": {}})
    finally:
        logging.getLogger().removeHandler(handler)
    assert f"[closed_date] [page {PAGE_ID}] - Compare groups" in stream.getvalue()


def test_a_line_outside_a_page_pass_has_no_page_text_and_the_id_is_cleared_after_a_failure(monkeypatch):
    stream, handler = capture()

    def boom(client, current, previous):
        raise RuntimeError("x")

    monkeypatch.setattr(daemon, "AUTOMATIONS", [boom])
    try:
        daemon.run_automations_on_page(None, {"id": PAGE_ID, "properties": {}}, None)
        daemon.logger.info("after the pass")
    finally:
        logging.getLogger().removeHandler(handler)
    last = stream.getvalue().strip().splitlines()[-1]
    assert last.endswith("after the pass") and "[page" not in last


def test_the_daemon_log_format_has_the_page_placeholder():
    import inspect
    assert "%(log_context)s" in inspect.getsource(daemon._configure_logging)
    assert "addFilter(LogContextFilter())" in inspect.getsource(daemon._configure_logging)


def test_recurring_governance_lines_name_the_definition_and_the_tag_does_not_leak(monkeypatch):
    from unittest.mock import MagicMock
    from helpers import fake_status_group, make_definition, make_task

    tasks_ds, defs_ds = "test-tasks-db", "b" * 32
    monkeypatch.setattr(recurring_tasks, "_get_status_group", fake_status_group)
    recurring_tasks.configure_pairs([{
        "definitions_data_source_id": defs_ds, "tasks_data_source_id": tasks_ds, "closed_date_field": "Closed Date",
        "non_completion_statuses": [], "inherit_include_properties": [],
    }], week_start_day=0, day_start_hour=3)
    definition = make_definition("Habit", period="Day")
    client = MagicMock()
    client.get_schema.return_value = {"properties": {}}
    client.query_database.side_effect = lambda ds, **kw: [definition] if ds == defs_ds else [make_task("t1", "Not started")]
    client.create_page.return_value = {"id": "new-task", "properties": {}}
    stream, handler = capture()
    try:
        recurring_tasks.run_recurring_governance(client)
    finally:
        logging.getLogger().removeHandler(handler)
        recurring_tasks.configure_pairs([], 0, 3)
    lines = stream.getvalue().strip().splitlines()
    assert any(f"[RTD definition {definition['id']}]" in line and "correcting Period Key" in line for line in lines), lines
    assert lines[-1].endswith("Recurring task governance complete.") and "[RTD" not in lines[-1]
    assert recurring_tasks.log_context.get() is None
