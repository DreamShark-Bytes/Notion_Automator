"""The governance pass clears Closed Date on tasks that are not Complete, without touching Reopen Count (2026-12-05, issue #13).

Polling clears a Closed Date only on a Complete -> non-Complete transition, so a date on an open task (set ahead of
closing, or put there by a Notion button or template) stayed for ever and recurring_tasks._is_open saw the task as closed."""
import logging

import pytest

import automations

DS = "a" * 32
STATUS_SCHEMA = {"status": {
    "options": [{"id": "o1", "name": "Not started"}, {"id": "o2", "name": "In progress"},
                {"id": "o3", "name": "Done"}, {"id": "o4", "name": "Cancelled"}],
    "groups": [{"name": "To-do", "option_ids": ["o1"]}, {"name": "In progress", "option_ids": ["o2"]},
               {"name": "Complete", "option_ids": ["o3", "o4"]}],
}}


class Client:
    def __init__(self, pages=None, properties=None, fail_on=()):
        self.pages = pages or []
        self.properties = properties if properties is not None else {"Status": STATUS_SCHEMA, "Closed Date": {"date": {}}}
        self.fail_on, self.queries, self.writes = set(fail_on), [], []

    def get_schema(self, ds):
        return {"properties": self.properties}

    def query_database(self, ds, filter_payload=None):
        self.queries.append((ds, filter_payload))
        return self.pages

    def update_page_properties(self, page_id, updates):
        if page_id in self.fail_on:
            raise RuntimeError("Read timed out")
        self.writes.append((page_id, updates))
        return {"id": page_id}


@pytest.fixture(autouse=True)
def registered():
    automations.clear_data_sources()
    automations.register_data_source(DS, {"data_source_id": DS, "closed_date_field": "Closed Date", "reopen_count_field": "Reopen Count"})
    yield
    automations.clear_data_sources()


def test_it_is_a_registered_governance_function():
    assert automations.governance_clear_open_closed_dates in automations.GOVERNANCE


def test_the_query_asks_for_a_closed_date_and_a_status_outside_the_complete_group():
    client = Client()
    automations.governance_clear_open_closed_dates(client)
    (ds, flt), = client.queries
    assert ds == DS
    assert flt == {"and": [
        {"property": "Closed Date", "date": {"is_not_empty": True}},
        {"property": "Status", "status": {"does_not_equal": "Done"}},
        {"property": "Status", "status": {"does_not_equal": "Cancelled"}},
    ]}


def test_each_returned_page_is_cleared_and_reopen_count_is_not_written():
    client = Client(pages=[{"id": "p1"}, {"id": "p2"}])
    automations.governance_clear_open_closed_dates(client)
    assert client.writes == [("p1", {"Closed Date": {"date": None}}), ("p2", {"Closed Date": {"date": None}})]


def test_the_log_line_names_the_page(caplog):
    with caplog.at_level(logging.INFO):
        automations.governance_clear_open_closed_dates(Client(pages=[{"id": "p1"}]))
    assert "page p1" in caplog.text


def test_a_data_source_without_closed_date_field_is_not_queried():
    automations.clear_data_sources()
    automations.register_data_source(DS, {"data_source_id": DS})
    client = Client()
    automations.governance_clear_open_closed_dates(client)
    assert client.queries == []


@pytest.mark.parametrize("properties", [
    {"Closed Date": {"date": {}}},                                                  # no status property
    {"Status": STATUS_SCHEMA},                                                      # no Closed Date column
    {"Status": {"status": {"options": [], "groups": []}}, "Closed Date": {}},       # no Complete group
])
def test_a_schema_that_cannot_be_filtered_is_skipped_with_a_warning(properties, caplog):
    client = Client(properties=properties)
    with caplog.at_level(logging.WARNING):
        automations.governance_clear_open_closed_dates(client)
    assert client.queries == [] and "not clearing Closed Dates" in caplog.text


def test_a_failed_write_does_not_stop_the_others_and_the_pass_raises_so_it_is_retried():
    client = Client(pages=[{"id": "p1"}, {"id": "p2"}], fail_on={"p1"})
    with pytest.raises(RuntimeError, match="p1"):
        automations.governance_clear_open_closed_dates(client)
    assert [w[0] for w in client.writes] == ["p2"]
