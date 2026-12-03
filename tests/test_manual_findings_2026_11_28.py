"""
Tests for the second round of manual-testing findings (2026-11-28, STATUS.md "Manual test findings 2026-11-28").

  1. A property named in [[property_automations]] that is not a column gives a Warning (it used to be skipped silently).
  2. Deleting the config row is noticed by the poll within a few minutes, with no restart and no governance pass.
  3. A failed apply (the last working config keeps running) is an Error, not a Warning.
  4. Each message source has its own tag color (no red or orange, the same color every time).
"""
import pytest

import automations
import daemon
import hub
from tests.test_hub_recreate import LiveClient, OLD, _state  # noqa: F401  (deleted_row's base class)
from tests.test_hub_reader import CFG, TASKS, TASKS_BLOCK, _client_with, _row, ready  # noqa: F401
from tests.test_hub_versions import V1, V2, _load, _vrow


# ---- 1. property names that are not columns ---------------------------------------------------

class SchemaClient:
    def __init__(self, columns):
        self.columns = columns

    def get_schema(self, ds_id):
        return {"properties": {name: {"type": kind} for name, kind in self.columns.items()}}


@pytest.fixture
def registered(monkeypatch):
    monkeypatch.setattr(automations, "_data_source_configs", {})
    monkeypatch.setattr(automations, "_schema_cache", {})

    def register(**cfg):
        automations.register_data_source(TASKS, {"data_source_id": TASKS, "closed_date_field": None, "reopen_count_field": None,
                                                 "first_value_fields": [], "update_count_fields": [], **cfg})
    return register


def test_a_closed_date_property_that_is_not_a_column_is_a_warning(registered):
    registered(closed_date_field="Done On", reopen_count_field="Reopens")
    out = automations.property_warnings(SchemaClient({"Name": "title", "Done On": "date"}))
    assert len(out) == 1
    assert out[0].startswith(f"property_automations {TASKS}: reopen_count_property: 'Reopens' is not a property")
    assert "Fix:" in out[0]


def test_several_missing_names_in_one_list_are_one_message(registered):
    registered(first_value_fields=["Due Date", "Start", "End"])
    out = automations.property_warnings(SchemaClient({"Name": "title"}))
    assert len(out) == 1 and "'Due Date', 'Start', 'End' are not properties" in out[0]


def test_a_missing_derived_column_is_named_so_the_user_can_add_it(registered):
    registered(first_value_fields=["Due Date"], update_count_fields=["Due Date", "Status"])
    columns = {"Due Date": "date", "Status": "status", "First Due Date": "date", "Due Date Update Count": "number"}
    out = automations.property_warnings(SchemaClient(columns))
    assert len(out) == 1
    assert out[0].startswith(f"property_automations {TASKS}: update_count_properties: the column 'Status Update Count' does not exist")


def test_nothing_is_reported_when_every_name_is_a_column(registered):
    registered(closed_date_field="Done On", first_value_fields=["Due Date"])
    columns = {"Done On": "date", "Due Date": "date", "First Due Date": "date"}
    assert automations.property_warnings(SchemaClient(columns)) == []


def test_a_data_source_whose_schema_cannot_be_read_is_skipped(registered):
    registered(closed_date_field="Done On")

    class Broken:
        def get_schema(self, ds_id):
            raise RuntimeError("no access")
    assert automations.property_warnings(Broken()) == []


def test_the_schema_is_read_fresh_so_a_column_added_since_counts(registered):
    registered(closed_date_field="Done On")
    assert automations.property_warnings(SchemaClient({"Name": "title"}))
    assert automations.property_warnings(SchemaClient({"Name": "title", "Done On": "date"})) == []


# ---- 2. a deleted config row is noticed by the poll --------------------------------------------

@pytest.fixture
def deleted_row(ready, monkeypatch):
    monkeypatch.setattr(hub, "_config_row_ids", [OLD])
    monkeypatch.setattr(hub, "_max_recreations", 2)
    monkeypatch.setattr(hub, "_baseline", hub._NO_BASELINE)
    clock = [1000.0]
    monkeypatch.setattr(hub, "_now", lambda: clock[0])
    client = LiveClient(rows={CFG: []})
    client.clock = clock
    return client


def _wait_out_the_grace_period(client):
    client.clock[0] += hub._MISSING_RETRY_SECONDS


def test_the_poll_waits_five_minutes_before_asking_for_a_read_when_the_config_row_is_gone(deleted_row):
    assert hub.poll_for_changes(deleted_row, {})[1] is False
    deleted_row.clock[0] += hub._MISSING_RETRY_SECONDS - 1
    assert hub.poll_for_changes(deleted_row, {})[1] is False
    deleted_row.clock[0] += 2
    assert hub.poll_for_changes(deleted_row, {})[1] is True


def test_that_read_creates_the_new_row(deleted_row):
    hub._write_stored_config(TASKS_BLOCK)
    hub.poll_for_changes(deleted_row, {})
    _wait_out_the_grace_period(deleted_row)
    assert hub.poll_for_changes(deleted_row, {})[1] is True
    cfg = hub.read_config(deleted_row)
    assert len(deleted_row.created) == 1 and [d["data_source_id"] for d in cfg["databases"]] == [TASKS]


def test_a_row_restored_from_the_trash_within_the_wait_is_not_recreated(deleted_row):
    hub.poll_for_changes(deleted_row, {})
    deleted_row.rows[CFG] = [_row(OLD)]
    deleted_row.clock[0] += hub._MISSING_RETRY_SECONDS + 1
    hub.poll_for_changes(deleted_row, {})
    assert hub._missing_check_at is None
    hub.read_config(deleted_row)
    assert not deleted_row.created


def test_a_row_that_stays_missing_is_looked_into_only_every_five_minutes(deleted_row):
    hub.poll_for_changes(deleted_row, {})
    _wait_out_the_grace_period(deleted_row)
    assert hub.poll_for_changes(deleted_row, {})[1] is True
    assert hub.poll_for_changes(deleted_row, {})[1] is False
    deleted_row.clock[0] += hub._MISSING_RETRY_SECONDS - 1
    assert hub.poll_for_changes(deleted_row, {})[1] is False
    deleted_row.clock[0] += 2
    assert hub.poll_for_changes(deleted_row, {})[1] is True


def test_no_read_is_asked_for_once_the_recreation_limit_is_used_up(deleted_row, monkeypatch):
    monkeypatch.setattr(hub, "_load_recreation", lambda: {"count": 2, "chain": [], "warning_level": "", "warning_text": "", "warned_at": ""})
    hub.poll_for_changes(deleted_row, {})
    _wait_out_the_grace_period(deleted_row)
    assert hub.poll_for_changes(deleted_row, {})[1] is False


def test_a_present_row_resets_the_wait(deleted_row):
    hub.poll_for_changes(deleted_row, {})
    deleted_row.rows[CFG] = [_row(OLD)]
    hub.poll_for_changes(deleted_row, {})
    assert hub._missing_check_at is None


# ---- 3. a failed apply is an Error ----------------------------------------------------------------

def test_a_failed_apply_and_its_problems_are_errors_while_the_old_config_runs(ready):
    _load(_vrow(version=V1))
    client = _client_with((_vrow(version=V2), "[[property_automations\n"))
    hub.read_config(client)
    errors = hub._messages[("config", "r1")]["errors"]
    assert any(m.startswith("Apply failed: still running") for m in errors) and any("Invalid TOML" in m for m in errors)
    assert hub._messages[("config", "r1")]["warnings"] == []


# ---- 4. a color per source --------------------------------------------------------------------------

SOURCES = ("config", "config-edit", "config.toml", "inheritance", "properties", "governance", "recreation", "poll")


def test_every_known_source_has_its_own_color():
    colors = [hub._source_color(s) for s in SOURCES]
    assert len(set(colors)) == len(SOURCES)


def test_no_source_is_red_or_orange_because_the_columns_already_say_how_serious_it_is():
    assert not {hub._source_color(s) for s in SOURCES + ("rtd:Habits", "x")} & {"red", "orange", "default"}


def test_an_unknown_source_gets_the_same_color_every_time():
    assert hub._source_color("rtd:Habits") == hub._source_color("rtd:Habits")


def test_the_tags_in_one_column_are_written_with_their_own_colors(ready):
    client = _client_with((_row("r1"), TASKS_BLOCK))
    hub.report("config", warnings=["a: x."])
    hub.report("inheritance", warnings=["b: y."])
    hub.flush(client)
    segments = [p for pid, p in client.updates if pid == "r1" and "Warnings" in p][-1]["Warnings"]["rich_text"]
    color = {s["text"]["content"]: s.get("annotations", {}).get("color") for s in segments}
    assert color["[config]"] != color["[inheritance]"] and None not in (color["[config]"], color["[inheritance]"])


# ---- 5. polling problems show on the config row ---------------------------------------------------

class PollClient:
    def __init__(self, pages=None, fail_query=False):
        self.pages, self.fail_query = pages or [], fail_query

    def query_database(self, ds_id, filter_payload=None):
        if self.fail_query:
            raise RuntimeError("401 unauthorized")
        return self.pages

    def update_page_properties(self, page_id, updates):
        raise RuntimeError("write refused")


@pytest.fixture
def poll_errors(ready, monkeypatch):
    monkeypatch.setattr(daemon, "_poll_errors", {})
    return lambda: hub._messages.get(("poll", "r1"), {}).get("errors", [])


def test_a_failed_query_is_shown_as_an_error_and_clears_when_the_next_poll_works(poll_errors):
    daemon.poll_database(PollClient(fail_query=True), TASKS, {}, "2026-01-01T00:00:00.000Z")
    assert len(poll_errors()) == 1 and poll_errors()[0].startswith(f"poll {TASKS}: could not read the data source: 401 unauthorized")
    assert "Fix:" in poll_errors()[0]
    daemon.poll_database(PollClient(), TASKS, {}, "2026-01-01T00:00:00.000Z")
    assert poll_errors() == []


def test_an_automation_that_fails_on_many_pages_is_one_message_with_the_count(poll_errors, monkeypatch):
    def broken(client, page, prev):
        raise ValueError("boom")
    monkeypatch.setattr(daemon, "AUTOMATIONS", [broken])
    pages = [{"id": f"p{i}", "last_edited_time": "t", "properties": {}} for i in range(3)]
    daemon.poll_database(PollClient(pages), TASKS, {}, "2026-01-01T00:00:00.000Z")
    assert len(poll_errors()) == 1
    assert "automation 'broken' failed on page p0: boom" in poll_errors()[0] and poll_errors()[0].endswith("(3 pages)")


def test_a_refused_write_is_shown(poll_errors, monkeypatch):
    monkeypatch.setattr(daemon, "AUTOMATIONS", [lambda client, page, prev: {"Done": {"checkbox": True}}])
    daemon.poll_database(PollClient([{"id": "p1", "last_edited_time": "t", "properties": {}}]), TASKS, {}, "2026-01-01T00:00:00.000Z")
    assert any("could not write to page p1: write refused" in m for m in poll_errors())


def test_problems_of_two_data_sources_are_both_shown_and_one_clears_alone(poll_errors):
    daemon.poll_database(PollClient(fail_query=True), TASKS, {}, "t")
    daemon.poll_database(PollClient(fail_query=True), "b" * 32, {}, "t")
    assert len(poll_errors()) == 2
    daemon.poll_database(PollClient(), TASKS, {}, "t")
    assert len(poll_errors()) == 1 and "b" * 32 in poll_errors()[0]


# ---- 5b. a failed poll must not skip the changes made during it (2026-12-03, prod timeouts) ----------

class _PointerClient:
    def __init__(self):
        self.fail, self.seen_since = False, []

    def query_database(self, ds_id, filter_payload=None):
        self.seen_since.append(filter_payload["last_edited_time"]["on_or_after"])
        if self.fail:
            raise RuntimeError("Read timed out")
        return []


def test_a_failed_query_leaves_the_poll_pointer_and_snapshot_and_the_next_poll_asks_for_the_same_window(poll_errors, monkeypatch):
    stamps = iter(["T1", "T2", "T3"])
    monkeypatch.setattr(daemon, "_utcnow_iso", lambda: next(stamps))
    state = daemon.RuntimeState()
    state.data_source_ids = [TASKS]
    state.snapshots[TASKS] = {"p1": {"id": "p1"}}
    state.last_polled[TASKS] = "T0"
    client = _PointerClient()
    client.fail = True
    daemon.poll_data_sources(client, state)
    assert state.last_polled[TASKS] == "T0" and state.snapshots[TASKS] == {"p1": {"id": "p1"}}
    client.fail = False
    daemon.poll_data_sources(client, state)
    assert client.seen_since == ["T0", "T0"]        # the failed window is asked for again
    assert state.last_polled[TASKS] == "T2"         # moves on after the successful poll
    daemon.poll_data_sources(client, state)
    assert client.seen_since[-1] == "T2"


# ---- 6. a cancelled task's Closed Date is the minute before the cutoff, not 23:59 --------------------

from datetime import datetime  # noqa: E402
import recurring_tasks as rt  # noqa: E402


@pytest.fixture
def cutoff3(monkeypatch):
    monkeypatch.setattr(rt, "_day_start_hour", 3)
    monkeypatch.setattr(rt, "_week_start_day", 0)   # Monday


def test_a_day_ends_at_0259_the_next_morning(cutoff3):
    assert rt._period_end("Day", datetime(2026, 11, 10, 3, 0)) == datetime(2026, 11, 11, 2, 59)
    assert rt._period_end("Day", datetime(2026, 11, 11, 1, 30)) == datetime(2026, 11, 11, 2, 59)   # 1:30am is still the 10th


def test_a_week_month_and_year_end_the_same_way(cutoff3):
    assert rt._period_end("Week", datetime(2026, 11, 11, 12, 0)) == datetime(2026, 11, 16, 2, 59)     # Mon 9th .. Sun 15th
    assert rt._period_end("Month", datetime(2026, 11, 3, 3, 0)) == datetime(2026, 12, 1, 2, 59)
    assert rt._period_end("Year", datetime(2026, 6, 1, 12, 0)) == datetime(2027, 1, 1, 2, 59)


def test_with_a_midnight_cutoff_nothing_changes(monkeypatch):
    monkeypatch.setattr(rt, "_day_start_hour", 0)
    monkeypatch.setattr(rt, "_week_start_day", 0)
    assert rt._period_end("Day", datetime(2026, 11, 10, 9, 0)) == datetime(2026, 11, 10, 23, 59)
    assert rt._period_end("Month", datetime(2026, 11, 10, 9, 0)) == datetime(2026, 11, 30, 23, 59)


def test_a_daily_task_cancelled_at_the_cutoff_is_closed_at_0259(cutoff3):
    due = datetime(2026, 11, 10, 3, 0)            # due range starts at the cutoff
    now = datetime(2026, 11, 11, 3, 0)            # governance at 3am the next day
    assert rt._cancel_close_date("Day", due, now) == "2026-11-11T02:59:00"


def test_the_stamp_is_never_in_the_future(cutoff3):
    due = datetime(2026, 11, 10, 3, 0)            # a Week task due on the 10th, week still running
    now = datetime(2026, 11, 12, 3, 0)
    assert rt._cancel_close_date("Week", due, now) == "2026-11-12T02:59:00"


def test_a_late_governance_run_is_capped_at_the_last_finished_day(cutoff3):
    now = datetime(2026, 11, 12, 15, 0)           # a restart in the afternoon
    assert rt._cancel_close_date("Month", datetime(2026, 11, 3, 3, 0), now) == "2026-11-12T02:59:00"
