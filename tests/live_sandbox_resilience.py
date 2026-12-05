"""Live check of the 2026-12-03 changes against a real Notion sandbox page. It connects to Notion.

Run it yourself, only when you want it (pytest does not collect it), after tests/live_sandbox.py's settings are in place:

    venv/bin/python tests/live_sandbox_resilience.py

Same settings and safety rules as live_sandbox.py (sandbox page, separate sandbox token, only its own objects are
trashed). It uses that module's helpers. No token is written to any file: the daemon run below gets the already-built
sandbox client.

Scenarios:
- network failures: a query that fails once (an injected TimeoutError on the real client) does not skip a page edited
  meanwhile, and a write that fails once is run again at the next poll and then lands in Notion (issue #11, page retry);
- Habit Grace Period (issue #10): a Habit task due yesterday is rolled to today with a blank Grace Period and left
  alone with a Grace Period of 1 (a task is created for today's period, like a Responsibility with a grace period);
- the real daemon loop: daemon.main() runs against the sandbox for three cycles with a failed first poll and a failed
  first governance pass injected; the page edited during the failed poll is processed, and the loop runs the failed
  governance pass again, which rolls the Habit and creates today's task for the lingering one;
- the same run, issue #13 and #12: that governance pass clears the Closed Date of an open task (a poll in between
  did not) and keeps the Closed Date of a Done task, and the log written by the real daemon._configure_logging names
  the page on the automation lines and the definition on the recurring-governance lines (issue #12).
"""
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import automations  # noqa: E402
import daemon  # noqa: E402
import hub  # noqa: E402
import recurring_tasks  # noqa: E402
import live_sandbox as sb  # noqa: E402


class FlakyClient:
    """The real client, except for injected one-shot failures that raise a timeout like prod did on 2026-12-03:
    the first query (or the first query for which fail_query_when(data_source_id, filter_payload) is true) and the
    first page write. on_query_fail() runs at the moment the injected query failure happens."""
    def __init__(self, client, fail_query=False, fail_write=False, fail_query_when=None, on_query_fail=None):
        self._client, self.fail_write = client, fail_write
        self._fail_query_when = (lambda ds, f: True) if fail_query else fail_query_when
        self._on_query_fail = on_query_fail

    def __getattr__(self, name):
        return getattr(self._client, name)

    def query_database(self, data_source_id, filter_payload=None):
        if self._fail_query_when and self._fail_query_when(data_source_id, filter_payload):
            self._fail_query_when = None
            if self._on_query_fail:
                self._on_query_fail()
            raise TimeoutError("Read timed out. (read timeout=30) [injected by the live check]")
        return self._client.query_database(data_source_id, filter_payload)

    def update_page_properties(self, *args, **kwargs):
        if self.fail_write:
            self.fail_write = False
            raise TimeoutError("Read timed out. (read timeout=30) [injected by the live check]")
        return self._client.update_page_properties(*args, **kwargs)


def _title(text: str) -> dict:
    return {"title": [{"text": {"content": text}}]}


def _closed_date(client, page_id: str):
    return ((client.get_page(page_id)["properties"].get("Closed Date") or {}).get("date") or {}).get("start")


def scenario_network_failures(client, page_id: str, created: list, res: sb.Results) -> None:
    ds = sb.create_tasks_source(client, page_id, created)
    automations.clear_data_sources()
    automations.register_data_source(ds, {"data_source_id": ds, "closed_date_field": "Closed Date", "reopen_count_field": None,
                                          "first_value_fields": [], "update_count_fields": []})
    since = daemon._utcnow_iso()
    page = client.create_page(ds, {"Name": _title("edited during the failed poll"), "Status": {"status": {"name": "Done"}}})
    created.append(("page", page["id"]))

    # 1. A failed query leaves the pointer and snapshot; the same window is asked for again and the page is processed.
    state = daemon.RuntimeState()
    state.data_source_ids = [ds]
    state.snapshots[ds] = {}
    state.last_polled[ds] = since
    daemon.poll_data_sources(FlakyClient(client, fail_query=True), state)
    res.check(state.last_polled[ds] == since and state.snapshots[ds] == {}, "a failed query leaves the poll pointer and the snapshot as they were")
    for _ in range(6):                                   # a query right after a create may lag behind
        daemon.poll_data_sources(client, state)
        if page["id"] in state.snapshots[ds]:
            break
        state.last_polled[ds] = since                    # keep the window: an empty lagging poll must not skip the page
        time.sleep(2)
    res.check(page["id"] in state.snapshots[ds], "the next poll asks for the same window and finds the page edited meanwhile")
    res.check(_closed_date(client, page["id"]) is not None, "the page is processed: Closed Date is stamped in Notion")

    # 2. A refused write is run again at the next poll, with no query result needed.
    page2 = client.create_page(ds, {"Name": _title("write fails once"), "Status": {"status": {"name": "Done"}}})
    created.append(("page", page2["id"]))
    retries: dict = {}
    flaky = FlakyClient(client, fail_write=True)
    pages = []
    for _ in range(6):
        pages = [p for p in client.query_database(ds) if p["id"] == page2["id"]]
        if pages:
            break
        time.sleep(2)
    res.check(bool(pages), "the second page is visible to a query")
    if not pages:
        return
    daemon.poll_database(flaky, ds, {}, since, retries)
    res.check(page2["id"] in retries and _closed_date(client, page2["id"]) is None, "a refused write is kept for a retry and nothing was written")
    future = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:00.000Z")
    daemon.poll_database(client, ds, {}, future, retries)  # the query returns nothing: only the retry list drives this run
    res.check(retries == {} and _closed_date(client, page2["id"]) is not None, "the next poll runs the page again and the write lands in Notion")


def _habit_sources(client, page_id: str, created: list) -> tuple[str, str]:
    """A definitions data source and a tasks data source with the columns recurring-task governance uses."""
    defs = sb.create_data_source(client, page_id, "Sandbox Habit Definitions", {
        "Name": {"title": {}}, "Status": sb._status_property(),
        "Type": {"select": {"options": [{"name": "Habit"}, {"name": "Responsibility"}, {"name": "Bad Habit"}]}},
        "Cadence Type": {"select": {"options": [{"name": "Once per period"}]}},
        "Period": {"select": {"options": [{"name": "Day"}, {"name": "Week"}]}},
        "Anchor Day": {"number": {}}, "Anchor Time": {"rich_text": {}}, "Grace Period (days)": {"number": {}},
        "Bot Notes": {"rich_text": {}},
    }, created)
    tasks = sb.create_data_source(client, page_id, "Sandbox Habit Tasks", {
        "Name": {"title": {}}, "Status": sb._status_property(), "Due Date": {"date": {}}, "Closed Date": {"date": {}},
        "Recurring Series": {"relation": {"data_source_id": defs, "single_property": {}}},
        "Period Key (Recurring Task)": {"rich_text": {}}, "Period Target (Recurring Task)": {"rich_text": {}},
        "Occurrence # this Period (Recurring Task)": {"number": {}}, "First Due Date": {"date": {}},
        "Due Date Update Count": {"number": {}}, "Ignore Grace Period (Recurring Task)": {"checkbox": {}},
    }, created)
    return defs, tasks


def _yesterday_range() -> tuple[str, str, object]:
    """Yesterday's logical day (day_start_hour 3) as a Due Date range, and today's logical date."""
    logical_today = recurring_tasks._period_dt(datetime.now().astimezone()).date()
    start = datetime.combine(logical_today - timedelta(days=1), datetime.min.time()).replace(hour=3).astimezone()
    return start.isoformat(), (start + timedelta(days=1) - timedelta(minutes=1)).isoformat(), logical_today


def _make_habit(client, defs: str, tasks: str, created: list, name: str, grace) -> tuple[str, str]:
    """A Habit definition (Once per period, Day) with one open task due yesterday. Returns (definition id, task id)."""
    start, end, _ = _yesterday_range()
    definition = client.create_page(defs, {
        "Name": _title(name), "Status": {"status": {"name": "Active"}}, "Type": {"select": {"name": "Habit"}},
        "Cadence Type": {"select": {"name": "Once per period"}}, "Period": {"select": {"name": "Day"}},
        **({"Grace Period (days)": {"number": grace}} if grace is not None else {}),
    })
    created.append(("page", definition["id"]))
    task = client.create_page(tasks, {
        "Name": _title(f"{name} task"), "Status": {"status": {"name": "Not started"}},
        "Due Date": {"date": {"start": start, "end": end}},
        "Recurring Series": {"relation": [{"id": definition["id"]}]},
    })
    created.append(("page", task["id"]))
    return definition["id"], task["id"]


def _due_start(client, task_id: str) -> str:
    return client.get_page(task_id)["properties"]["Due Date"]["date"]["start"]


def _series_task_count(client, tasks: str, definition_id: str) -> int:
    return sum(1 for t in client.query_database(tasks)
               if definition_id.replace("-", "") in [r["id"].replace("-", "") for r in t["properties"]["Recurring Series"]["relation"]])


def scenario_habit_grace(client, page_id: str, created: list, res: sb.Results) -> None:
    defs, tasks = _habit_sources(client, page_id, created)
    recurring_tasks.configure_pairs([{
        "definitions_data_source_id": defs, "tasks_data_source_id": tasks, "closed_date_field": "Closed Date",
        "non_completion_statuses": [], "inherit_include_properties": [],
    }], week_start_day=0, day_start_hour=3)
    start, _, logical_today = _yesterday_range()
    rolled_def, rolled = _make_habit(client, defs, tasks, created, "Habit, blank grace", None)
    lingering_def, lingering = _make_habit(client, defs, tasks, created, "Habit, grace 1", 1)
    time.sleep(3)                                                # let the queries see the new pages
    recurring_tasks.run_recurring_governance(client)
    problems = recurring_tasks.governance_problems()
    res.check(not problems, f"the governance pass has no problems ({problems})")
    res.check(_due_start(client, rolled)[:10] == logical_today.isoformat(), "a Habit due yesterday with a blank Grace Period is rolled to today")
    res.check(client.get_page(rolled)["properties"]["Due Date Update Count"]["number"] == 0, "its Due Date Update Count is reset")
    res.check(_due_start(client, lingering)[:10] == start[:10], "a Habit due yesterday with Grace Period 1 keeps its date")
    res.check(_series_task_count(client, tasks, rolled_def) == 1, "the rolled Habit's series has no new task (the existing page was reused)")
    res.check(_series_task_count(client, tasks, lingering_def) == 2, "the lingering Habit's series gets a task for today's period (like a Responsibility with a grace period)")


class _Stop(Exception):
    pass


def scenario_daemon_loop(client, page_id: str, created: list, res: sb.Results) -> None:
    """The real daemon.main() for three cycles against the sandbox, with a failed first poll and a failed first
    governance pass injected on the real client."""
    real_sleep = time.sleep
    cfg_ds = sb.create_config_source(client, page_id, "Sandbox Config (daemon loop)", created)
    defs, tasks = _habit_sources(client, page_id, created)
    rolled_def, rolled = _make_habit(client, defs, tasks, created, "Loop habit, blank grace", None)
    lingering_def, lingering = _make_habit(client, defs, tasks, created, "Loop habit, grace 1", 1)
    row = client.create_page(cfg_ds, {"Name": _title(hub._EXAMPLE_ROW_NAME), "Status": {"status": {"name": "Active"}}, **sb._version(0)})
    created.append(("page", row["id"]))
    client.append_blocks(row["id"], [sb._code_block(
        f'[[property_automations]]\nname = "loop tasks"\ndata_source_id = "{tasks}"\nclosed_date_property = "Closed Date"\n\n'
        f'[[recurring_tasks]]\ndefinitions_data_source_id = "{defs}"\ntasks_data_source_id = "{tasks}"\n')])
    _, _, logical_today = _yesterday_range()
    edited = {}

    def poll_of_tasks(ds, flt):                      # the first poll query of the task data source
        return hub._normalize_uuid(ds) == hub._normalize_uuid(tasks) and bool(flt) and "timestamp" in flt

    def governance_definitions(ds, flt):             # the first governance read of the definitions
        return hub._normalize_uuid(ds) == hub._normalize_uuid(defs) and bool(flt) and flt.get("property") == "Status"

    def edit_during_failed_poll():                   # a page is edited while the poll fails
        page = client.create_page(tasks, {"Name": _title("edited during the failed poll"), "Status": {"status": {"name": "Done"}}})
        created.append(("page", page["id"]))
        edited["id"] = page["id"]

    poll_flaky = FlakyClient(client, fail_query_when=poll_of_tasks, on_query_fail=edit_during_failed_poll)
    loop_client = FlakyClient(poll_flaky, fail_query_when=governance_definitions)

    def after_cycle_1():                             # five minutes later: the retry of the failed governance pass is due
        res.check(daemon._governance_retry["due"] is not None, "the failed startup governance pass scheduled a retry")
        # An open task with a Closed Date and a Done task with one, created while the daemon runs: polling must leave
        # both alone; the governance retry must clear only the open one.
        for key, status in (("open_with_date", "Not started"), ("done_with_date", "Done")):
            page = client.create_page(tasks, {"Name": _title(f"{key} governance check"), "Status": {"status": {"name": status}},
                                              "Closed Date": {"date": {"start": "2026-12-01"}}})
            created.append(("page", page["id"]))
            edited[key] = page["id"]
        real_sleep(4)                                # let Notion's query index see the page edited during the failed poll
        daemon._governance_retry["due"] = time.monotonic() - 1

    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "config.toml"), "w", encoding="utf-8") as f:
            f.write(f'config_hub_data_source_id = "{cfg_ds}"\npoll_interval = 60\nday_start_hour = 3\n')
        callbacks = iter([after_cycle_1, lambda: None])
        saved = (os.getcwd(), sys.argv[:], daemon.NotionClient, daemon._configure_logging, time.sleep, hub.resolve_token)
        root_logger = logging.getLogger()
        saved_handlers, saved_level = root_logger.handlers[:], root_logger.level
        root_logger.handlers.clear()                 # so the real _configure_logging installs its handlers

        def fake_sleep(seconds):
            try:
                next(callbacks)()
            except StopIteration:
                raise _Stop()

        try:
            os.chdir(tmp)
            sys.argv = ["daemon.py", "--config", os.path.join(tmp, "config.toml")]
            daemon.NotionClient = lambda *a, **k: loop_client      # the sandbox client; main() never needs the token
            hub.resolve_token = lambda cfg, secrets=None: "unused"
            daemon._governance_retry.update(due=None, retries=0)
            time.sleep = fake_sleep
            try:
                daemon.main()
            except _Stop:
                pass
        finally:
            time.sleep = saved[4]
            hub.resolve_token = saved[5]
            daemon._configure_logging, daemon.NotionClient = saved[3], saved[2]
            sys.argv = saved[1]
            os.chdir(saved[0])
            for handler in root_logger.handlers[:]:
                handler.close()
            root_logger.handlers[:] = saved_handlers
            root_logger.setLevel(saved_level)
        with open(os.path.join(tmp, "notion_daemon.log"), encoding="utf-8") as f:
            log_text = f.read()
    res.check(any(f"[auto_closed_date] [page {edited.get('id')}]" in line for line in log_text.splitlines()),
              "the real log names the page on an auto_closed_date line")
    res.check(any("[RTD definition " in line for line in log_text.splitlines()),
              "the real log names the definition on a recurring-governance line")
    res.check(_closed_date(client, edited.get("open_with_date", "")) is None, "the governance retry cleared the Closed Date of the open task")
    res.check(_closed_date(client, edited.get("done_with_date", "")) is not None, "the governance retry kept the Closed Date of the Done task")
    res.check("id" in edited, "the failed poll happened (a page was edited during it)")
    res.check("id" in edited and _closed_date(client, edited["id"]) is not None, "the page edited during the failed poll is processed by a later poll: Closed Date stamped")
    res.check(_due_start(client, rolled)[:10] == logical_today.isoformat(), "the loop's retry of the failed governance pass rolled the Habit")
    res.check(_series_task_count(client, tasks, lingering_def) == 2, "the retried pass created today's task for the lingering Habit")
    res.check(daemon._governance_retry["due"] is None, "the retry schedule is cleared after the clean pass")
    automations.clear_data_sources()


def run(client, page_id: str) -> int:
    created: list[tuple[str, str]] = []
    res = sb.Results()
    saved_paths = hub.HUB_CONFIG_PATH, hub.STORED_CONFIG_PATH
    with tempfile.TemporaryDirectory() as tmp:
        hub.HUB_CONFIG_PATH = os.path.join(tmp, "config_hub_state.toml")
        hub.STORED_CONFIG_PATH = os.path.join(tmp, "config_automations.toml")
        try:
            for scenario in (scenario_network_failures, scenario_habit_grace, scenario_daemon_loop):
                try:
                    scenario(client, page_id, created, res)
                except Exception as e:
                    res.check(False, f"{scenario.__name__} stopped with an error: {type(e).__name__}: {e}")
        finally:
            hub.HUB_CONFIG_PATH, hub.STORED_CONFIG_PATH = saved_paths
            automations.clear_data_sources()
            recurring_tasks.configure_pairs([], 0, 3)
            failures = sb.cleanup(client, created)
    print(f"Cleanup: {len(created) - len(failures)} of {len(created)} created objects trashed.")
    for line in failures:
        print(f"CLEANUP FAILED  {line}")
    print(f"{len(res.rows) - res.failed} passed, {res.failed} failed.")
    return res.failed + len(failures)


def main() -> int:
    from notion_api import NotionClient
    try:
        cfg, page_id, token = sb.load_settings(os.path.join(ROOT, "config.toml"), os.path.join(ROOT, hub.SECRETS_FILE_NAME))
    except sb.SandboxRefused as e:
        print(f"Refusing to run: {e}")
        return 2
    client = NotionClient(token=token, notion_version=hub.resolve_notion_version(cfg.get("notion_version")))
    print(f"Sandbox run on API version {client.notion_version}.")
    return 1 if run(client, page_id) else 0


if __name__ == "__main__":
    sys.exit(main())
