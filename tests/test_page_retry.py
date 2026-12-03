"""A page whose automations failed is run again at the next poll with the same previous page (2026-12-03).

Before this, a failed automation or a refused write was shown as an Error and then dropped: the poll pointer had moved
on and the snapshot held the page as the user left it, so the change that should have triggered the automation was
never seen as a difference again."""
import daemon
from recurring_tasks import BOT_CREATED_PAGES_KEY

DS = "a" * 32


def page(pid="p1", status="Done", edited="t2"):
    return {"id": pid, "last_edited_time": edited, "properties": {"Status": {"type": "status", "status": {"name": status}}}}


def status_of(p):
    return ((p or {}).get("properties", {}).get("Status") or {}).get("status", {}).get("name")


class Client:
    def __init__(self, pages=None, fail_writes=0):
        self.pages, self.fail_writes, self.writes = pages or [], fail_writes, []

    def query_database(self, ds_id, filter_payload=None):
        pages, self.pages = self.pages, []        # a page is returned by one poll only, like the real filter
        return pages

    def update_page_properties(self, page_id, updates):
        if self.fail_writes:
            self.fail_writes -= 1
            raise RuntimeError("Read timed out")
        self.writes.append((page_id, updates))
        return {"id": page_id, "last_edited_time": "t3", "properties": {}}


def stamp_when_done(calls, fail_times=0):
    """An automation that stamps Closed Date when Status changed to Done; records what it was shown."""
    state = {"fails": fail_times}

    def closed_date(client, current, previous):
        calls.append((status_of(current), status_of(previous)))
        if state["fails"]:
            state["fails"] -= 1
            raise TimeoutError("Read timed out")
        if status_of(current) == "Done" and status_of(previous) != "Done":
            return {"Closed Date": {"date": {"start": "2026-12-03"}}}
        return {}
    return closed_date


def poll(client, snapshot, retries, since="s"):
    snap, ok = daemon.poll_database(client, DS, snapshot, since, retries)
    assert ok
    return snap


def test_a_failed_automation_is_run_again_with_the_same_previous_page_and_then_stamps(monkeypatch):
    calls, retries = [], {}
    monkeypatch.setattr(daemon, "AUTOMATIONS", [stamp_when_done(calls, fail_times=1)])
    client = Client([page()])
    snap = poll(client, {"p1": page(status="Open", edited="t1")}, retries)
    assert client.writes == [] and "p1" in retries and retries["p1"]["attempts"] == 1
    snap = poll(client, snap, retries)                       # the next poll: nothing changed in Notion
    assert calls == [("Done", "Open"), ("Done", "Open")]     # the second run still sees Open -> Done
    assert client.writes == [("p1", {"Closed Date": {"date": {"start": "2026-12-03"}}})]
    assert retries == {}


def test_a_refused_write_is_run_again(monkeypatch):
    calls, retries = [], {}
    monkeypatch.setattr(daemon, "AUTOMATIONS", [stamp_when_done(calls)])
    client = Client([page()], fail_writes=1)
    snap = poll(client, {"p1": page(status="Open", edited="t1")}, retries)
    assert "p1" in retries and client.writes == []
    poll(client, snap, retries)
    assert len(client.writes) == 1 and retries == {}


def test_it_gives_up_after_the_maximum_and_the_page_is_left_until_it_changes(monkeypatch):
    calls, retries = [], {}
    monkeypatch.setattr(daemon, "AUTOMATIONS", [stamp_when_done(calls, fail_times=99)])
    client = Client([page()])
    snap = {"p1": page(status="Open", edited="t1")}
    for _ in range(1 + daemon.PAGE_RETRY_MAX):
        snap = poll(client, snap, retries)
    assert len(calls) == 1 + daemon.PAGE_RETRY_MAX and retries == {}
    poll(client, snap, retries)
    assert len(calls) == 1 + daemon.PAGE_RETRY_MAX           # no fifth run


def test_a_page_edited_again_uses_its_fresh_content_with_the_stored_previous_page(monkeypatch):
    calls, retries = [], {}
    monkeypatch.setattr(daemon, "AUTOMATIONS", [stamp_when_done(calls, fail_times=1)])
    client = Client([page(status="Done", edited="t2")])
    snap = poll(client, {"p1": page(status="Open", edited="t1")}, retries)
    client.pages = [page(status="Done", edited="t4")]         # the user touched it again
    poll(client, snap, retries)
    assert calls[-1] == ("Done", "Open") and len(calls) == 2  # one run, not two: the retry and the new edit are one pass
    assert retries == {}


def test_a_pass_that_created_pages_is_not_run_again(monkeypatch):
    retries, calls = {}, []

    def creates_then_fails_later(client, current, previous):
        calls.append(1)
        return {BOT_CREATED_PAGES_KEY: [{"id": "new1", "properties": {}, "last_edited_time": "t"}]}

    def breaks(client, current, previous):
        raise ValueError("boom")
    monkeypatch.setattr(daemon, "AUTOMATIONS", [creates_then_fails_later, breaks])
    client = Client([page()])
    poll(client, {}, retries)
    assert retries == {}


def test_a_clean_page_is_not_kept(monkeypatch):
    retries = {}
    monkeypatch.setattr(daemon, "AUTOMATIONS", [stamp_when_done([])])
    poll(Client([page()]), {}, retries)
    assert retries == {}


def test_the_retry_list_lives_in_the_state_per_data_source_and_goes_with_the_data_source(monkeypatch):
    monkeypatch.setattr(daemon, "AUTOMATIONS", [stamp_when_done([], fail_times=1)])
    state = daemon.RuntimeState()
    state.data_source_ids = [DS]
    state.snapshots[DS] = {}
    state.last_polled[DS] = "s"
    daemon.poll_data_sources(Client([page()]), state)
    assert "p1" in state.page_retries[DS]
    daemon.apply_config(Client(), state, [], [], 0, 3)
    assert DS not in state.page_retries
