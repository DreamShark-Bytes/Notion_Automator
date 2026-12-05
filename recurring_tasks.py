"""
recurring_tasks.py
Recurring task automation: creates a new task when a recurring task is completed.

Also exports shared helpers used by automations.py.

Call init() at daemon startup before using any functions here.
"""

from __future__ import annotations
import calendar
import contextvars
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from bot_notes import (
    add_bot_note,
    mark_page_examined,
    RTD_AT_MOST_N_REACHED,
    RTD_EXACTLY_N_EXCEEDED,
    RTD_INVALID_ANCHOR_TIME,
)

if TYPE_CHECKING:
    from notion_api import NotionClient

logger = logging.getLogger(__name__)

# What the log lines being written are about, for example "page 42c3..." while a page's automations run or
# "RTD definition 42c3..." while governance handles one definition. daemon._configure_logging adds it to every line.
log_context: contextvars.ContextVar[str | None] = contextvars.ContextVar("log_context", default=None)


class LogContextFilter(logging.Filter):
    """Adds ` [<log_context>]` to a log record (empty text outside any context), so a line can be matched to its
    page. Attach it to the handlers: a handler filter sees records from every logger, a logger filter would not."""

    def filter(self, record: logging.LogRecord) -> bool:
        context = log_context.get()
        record.log_context = f" [{context}]" if context else ""
        return True


def page_data_source_id(page: dict) -> str:
    """The data source a page belongs to, as a lowercase ID without dashes ('' if the page has no parent).

    A database can hold several data sources, and a page's parent carries both `data_source_id` and `database_id`
    (API version 2025-09-03 and later), so only `data_source_id` tells the sources apart. `database_id` is the
    fallback for API versions whose pages have no `data_source_id` (a database then has one source)."""
    parent = (page or {}).get("parent") or {}
    return (parent.get("data_source_id") or parent.get("database_id") or "").replace("-", "").lower()


# ------------------------------------------------------------------ #
#  Module state — set via configure_pairs()
# ------------------------------------------------------------------ #

# Each pair dict: {definitions_data_source_id, tasks_data_source_id, closed_date_field,
#                  non_completion_statuses (frozenset|None), inherit_include_properties (list[str]|"all"),
#                  inherit_exclude_properties (list[str]), inherit_icon (bool),
#                  _task_schema (set[str]|None)}
_rtd_pairs: list[dict] = []
_pair_by_tasks_data_source: dict[str, dict] = {}  # normalized tasks_data_source_id -> pair dict

_governance_problems: dict[str, list] = {}  # kind -> [first text, count] of the current governance pass (reset at its start)


def _note_governance_problem(kind: str, text: str) -> None:
    """Remember a failure that left part of the governance pass undone (a read, a write or a task creation that
    failed). run_governance reads them with governance_problems() to show them and to schedule a retry."""
    if kind in _governance_problems:
        _governance_problems[kind][1] += 1
    else:
        _governance_problems[kind] = [text, 1]


def governance_problems() -> list[str]:
    """One message per kind of failure in the last governance pass, with how many times it happened."""
    return [f"{text}" + (f" ({count} times)" if count > 1 else "") for text, count in _governance_problems.values()]


_RETRY_FIX = "Fix: nothing if it was a timeout (the pass is tried again in a few minutes); otherwise see the log."

_week_start_day: int = 0  # 0 = Monday … 6 = Sunday; configurable via week_start in config.toml
_day_start_hour: int = 0  # Hour (0–23) when the logical day begins; midnight to this hour is "yesterday"

# Retroactive reconcile flags — set via set_reconcile_flags() before calling run_recurring_governance().
# When True, governance writes the field to ALL tasks (open, closed, cancelled) not just open ones.
_reconcile_period_key: bool = False
_reconcile_period_target: bool = False
_reconcile_occurrence_number: bool = False

# Sentinel key used by auto_recurring_tasks to return newly created pages
# back through the automation protocol so daemon.py can add them to the snapshot.
# run_automations_on_page strips this key before calling update_page_properties.
BOT_CREATED_PAGES_KEY = "__bot_created_pages__"

# Fields the user may omit from their task database. Writes to absent fields are silently skipped.
OPTIONAL_TASK_FIELDS = {
    "Period Key (Recurring Task)",
    "Occurrence # this Period (Recurring Task)",
    "Period Target (Recurring Task)",
}


def set_reconcile_flags(
    period_key: bool = False,
    period_target: bool = False,
    occurrence_number: bool = False,
) -> None:
    """Set retroactive reconcile flags before calling run_recurring_governance().

    When a flag is True, governance writes that field to ALL tasks (open, closed,
    cancelled) instead of only drift-correcting open tasks.
    Call with no arguments to reset all flags to False.
    """
    global _reconcile_period_key, _reconcile_period_target, _reconcile_occurrence_number
    _reconcile_period_key = period_key
    _reconcile_period_target = period_target
    _reconcile_occurrence_number = occurrence_number


def configure_pairs(
    pairs: list[dict],
    week_start_day: int = 0,
    day_start_hour: int = 3,
) -> None:
    """Configure all RTD pairs and timing settings. Call once at daemon startup.

    Each pair dict must contain:
        definitions_data_source_id (str), tasks_data_source_id (str), closed_date_field (str),
        non_completion_statuses (list[str] — empty uses built-in defaults),
        inherit_include_properties (list[str] or "all" — empty list = copy nothing),
        inherit_exclude_properties (list[str] — only used with "all"),
        inherit_icon (bool — copy the RTD's icon to each created task; default True).

    week_start_day: 0 = Monday (default/ISO), 6 = Sunday.
    day_start_hour: whole hour (0–23) when the logical day begins.
    """
    global _rtd_pairs, _pair_by_tasks_data_source, _week_start_day, _day_start_hour
    _week_start_day = week_start_day
    _day_start_hour = day_start_hour
    _rtd_pairs = []
    _pair_by_tasks_data_source = {}

    seen_tasks: dict[str, str] = {}
    seen_defs:  dict[str, str] = {}
    dup_tasks:  set[str] = set()
    dup_defs:   set[str] = set()

    for p in pairs:
        t_id = p["tasks_data_source_id"].replace("-", "").lower()
        d_id = p["definitions_data_source_id"].replace("-", "").lower()
        label = p.get("_row_name") or f"tasks={t_id}"
        if t_id in seen_tasks:
            logger.error(
                f"configure_pairs: tasks_data_source_id '{t_id}' shared by pairs "
                f"'{seen_tasks[t_id]}' and '{label}' — both disabled."
            )
            dup_tasks.add(t_id)
        else:
            seen_tasks[t_id] = label
        if d_id in seen_defs:
            logger.error(
                f"configure_pairs: definitions_data_source_id '{d_id}' shared by pairs "
                f"'{seen_defs[d_id]}' and '{label}' — both disabled."
            )
            dup_defs.add(d_id)
        else:
            seen_defs[d_id] = label

    for p in pairs:
        t_id = p["tasks_data_source_id"].replace("-", "").lower()
        d_id = p["definitions_data_source_id"].replace("-", "").lower()
        if t_id in dup_tasks or d_id in dup_defs:
            continue
        raw_statuses = p.get("non_completion_statuses") or []
        norm_statuses: frozenset[str] | None = (
            frozenset(re.sub(r'[^a-z]', '', s.lower()) for s in raw_statuses)
            if raw_statuses else None
        )
        pair: dict = {
            "definitions_data_source_id":       d_id,
            "tasks_data_source_id":             t_id,
            "closed_date_field":       p.get("closed_date_field") or "Closed Date",
            "non_completion_statuses": norm_statuses,  # None = use built-in NON_COMPLETION_STATUSES
            "inherit_include_properties": "all" if p.get("inherit_include_properties") == "all" else list(p.get("inherit_include_properties") or []),
            "inherit_exclude_properties": list(p.get("inherit_exclude_properties") or []),
            "inherit_icon":            p.get("inherit_icon", True) is not False,
            "_task_schema":            None,
        }
        _rtd_pairs.append(pair)
        _pair_by_tasks_data_source[t_id] = pair

    logger.info(
        f"configure_pairs: {len(_rtd_pairs)} RTD pair(s) active "
        f"(week_start_day={week_start_day}, day_start_hour={day_start_hour})."
    )


def init(definitions_data_source_id: str, tasks_data_source_id: str, week_start_day: int = 0, day_start_hour: int = 3) -> None:
    """Backward-compat wrapper for single-pair setups. Prefer configure_pairs()."""
    configure_pairs(
        [{
            "definitions_data_source_id":       definitions_data_source_id,
            "tasks_data_source_id":             tasks_data_source_id,
            "closed_date_field":       "Closed Date",
            "non_completion_statuses": [],
        }],
        week_start_day=week_start_day,
        day_start_hour=day_start_hour,
    )


def _load_task_db_schema(client: "NotionClient", pair: dict) -> None:
    """Query the task database schema for this pair and cache it in pair["_task_schema"].

    Called lazily on the first governance/automation run. Subsequent calls are no-ops.
    If the query fails, optional fields are written unconditionally (safe fallback).
    """
    if pair.get("_task_schema") is not None or not pair.get("tasks_data_source_id"):
        return
    try:
        db = client.get_schema(pair["tasks_data_source_id"])
        pair["_task_schema"] = set(db.get("properties", {}).keys())
        pair["_task_types"] = {name: (p or {}).get("type") for name, p in db.get("properties", {}).items()}
        logger.info(f"Task DB schema loaded for {pair['tasks_data_source_id']}: {len(pair['_task_schema'])} properties.")
    except Exception as e:
        logger.warning(f"Could not load task DB schema for {pair['tasks_data_source_id']}: {e}")
        pair["_task_schema"] = set()


def _cannot_copy(label: str, key: str, names: list[str], why: str) -> str:
    quoted = ", ".join(f"'{n}'" for n in names)
    return (f"{label}: {key}: {quoted} cannot be copied ({why}), so "
            f"{'it is' if len(names) == 1 else 'they are'} ignored. Fix: remove {'it' if len(names) == 1 else 'them'} from {key}.")


def inherit_warnings() -> list[str]:
    """Warnings about the copy settings of the active pairs, checked against the loaded task schemas (a pair whose
    schema is not loaded yet is skipped). Names that cannot be copied are a Warning, not an Error: the setting then
    simply copies less (least destructive)."""
    out: list[str] = []
    for pair in _rtd_pairs:
        types = pair.get("_task_types")
        if not types:
            continue
        include, exclude = pair.get("inherit_include_properties") or [], pair.get("inherit_exclude_properties") or []
        label = f"recurring_tasks {pair['definitions_data_source_id']}"
        fixed = FIELDS_NOT_INHERITED | {pair.get("closed_date_field", "Closed Date"), pair.get("reopen_count_field", "Reopen Count")}
        for key, names in (("inherit_include_properties", include if include != "all" else []), ("inherit_exclude_properties", exclude)):
            missing = [n for n in names if n not in types]
            if missing:
                quoted = ", ".join(f"'{n}'" for n in missing)
                subject = f"'{missing[0]}' is not a property" if len(missing) == 1 else f"{quoted} are not properties"
                hint = ' To copy every property use the string "all" without brackets.' if "all" in missing else ""
                out.append(f"{label}: {key}: {subject} of the tasks data source, so {'it is' if len(missing) == 1 else 'they are'} ignored.{hint} "
                           "Fix: correct the name to match a column, or remove it.")
            if key != "inherit_include_properties":
                continue
            managed = [n for n in names if n in types and n in fixed]
            if managed:
                out.append(_cannot_copy(label, key, managed, "managed by the bot"))
            for type_name in dict.fromkeys(types[n] for n in names if n in types and n not in fixed and types[n] in _READONLY_PROP_TYPES):
                found = [n for n in names if n in types and n not in fixed and types[n] == type_name]
                out.append(_cannot_copy(label, key, found, f"a {type_name} property, which Notion does not let the bot write"))
    return out


def property_warnings(skip: set[str] = frozenset()) -> list[str]:
    """Warnings for an active pair whose closed-date column is not in the tasks data source (a pair whose schema is
    not loaded yet is skipped). Period counting needs it. Tasks data sources in `skip` (those with a
    [[property_automations]] block, whose own check names the column) are left out so a problem is shown once."""
    out: list[str] = []
    for pair in _rtd_pairs:
        types = pair.get("_task_types")
        if not types or pair["tasks_data_source_id"].replace("-", "").lower() in skip:
            continue
        label = f"recurring_tasks {pair['definitions_data_source_id']}"
        closed = pair.get("closed_date_field", "Closed Date")
        if closed not in types:
            out.append(f"{label}: closed_date_property: '{closed}' is not a property of the tasks data source, so periods cannot be counted. "
                       "Fix: add a Date column with that name, or add a [[property_automations]] block for the tasks data source with closed_date_property set to your column.")
    return out


def _filter_optional(props: dict, pair: dict) -> dict:
    """Remove optional task fields not present in the task database schema.

    Required fields always pass through. If the schema hasn't been loaded yet,
    all fields pass through (safe fallback — avoids masking bugs on first run).
    """
    schema = pair.get("_task_schema")
    if not schema:
        return props
    return {k: v for k, v in props.items() if k not in OPTIONAL_TASK_FIELDS or k in schema}


# ------------------------------------------------------------------ #
#  Fields never inherited from the closed task
# ------------------------------------------------------------------ #

FIELDS_NOT_INHERITED = {
    "Name",
    "Closed Date",
    "Reopen Count",
    "First Due Date",
    "Due Date Update Count",
    "Due Date",
    "Status",
    "Occurrence # this Period (Recurring Task)",
    "Period Key (Recurring Task)",
    "Period Target (Recurring Task)",
    "Ignore Grace Period (Recurring Task)",
    "Recurring Series",
    "Primary Tasks (Relationship)",
    "Secondary Tasks (Relationship)",
}

# RTD Status field — replaces the Active checkbox. Only RTDs with this status create tasks.
RTD_STATUS_FIELD  = "Status"
RTD_ACTIVE_STATUS = "Active"

# Statuses in the Complete group that do NOT count as completions.
# Tasks with these statuses are treated as "skipped/missed" by governance —
# they do not advance Instance # or trigger force_next.
# Compared after lowercasing and stripping all non-letter characters, so
# "Cancelled", "cancelled", "canceled", and "Canceled" all match "cancelled"/"canceled".
NON_COMPLETION_STATUSES: frozenset[str] = frozenset({
    "cancelled", "canceled",
    "skipped", "missed",
    "ignored", "abandoned",
    "destroyed", "disintegrated", "vaporized", "yeeted", "evaporated", "banished", "purchased", "bought"
})

# Property types that are read-only and cannot be set via the API.
# "files" is included because Notion does not support setting file attachments
# via the API on create or update — including them causes a 400 error.
_READONLY_PROP_TYPES = {
    "formula", "rollup", "created_time", "last_edited_time",
    "created_by", "last_edited_by", "unique_id", "verification",
    "button", "files",
}


# ------------------------------------------------------------------ #
#  Shared helpers (imported by automations.py)
# ------------------------------------------------------------------ #

def _get_prop(page: dict, name: str) -> dict | None:
    return page.get("properties", {}).get(name) if page else None


def _get_select(page: dict, name: str) -> str | None:
    prop = _get_prop(page, name)
    if prop and prop.get("select"):
        return prop["select"]["name"]
    return None


def _get_status(page: dict, name: str) -> str | None:
    prop = _get_prop(page, name)
    if prop and prop.get("status"):
        return prop["status"]["name"]
    return None


def _get_date(page: dict, name: str) -> str | None:
    prop = _get_prop(page, name)
    if prop and prop.get("date"):
        return prop["date"]["start"]
    return None


def _get_number(page: dict, name: str) -> float | None:
    prop = _get_prop(page, name)
    if prop:
        return prop.get("number")
    return None


def _get_text(page: dict, name: str) -> str | None:
    """Read a rich_text property as a plain string."""
    prop = _get_prop(page, name)
    if not prop:
        return None
    parts = prop.get("rich_text", [])
    return "".join(p.get("plain_text", "") for p in parts) or None


def _get_title(page: dict) -> str:
    """Return the title of a page as a plain string."""
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return "".join(p.get("plain_text", "") for p in prop.get("title", []))
    return ""


def _get_relation_ids(page: dict, name: str) -> list[str]:
    prop = _get_prop(page, name)
    if not prop:
        return []
    return [r["id"] for r in prop.get("relation", [])]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_local_iso() -> str:
    """Current local datetime as a full ISO string with timezone offset.
    Use this for Closed Date stamps so the stored datetime reflects the local
    timezone rather than UTC."""
    return datetime.now().astimezone().isoformat()


# Cache: data source ID -> {option_id: group_name}
_status_group_cache: dict[str, dict[str, str]] = {}


def _get_status_group(client: "NotionClient", page: dict | None, status_field: str) -> str | None:
    """Return the group name (e.g. 'To-do', 'In Progress', 'Complete') for a status option."""
    if not page:
        return None
    prop = _get_prop(page, status_field)
    if not prop or not prop.get("status"):
        return None

    option_id = prop["status"]["id"]
    db_id = page_data_source_id(page)
    if not db_id:
        return None

    if db_id not in _status_group_cache:
        db = client.get_schema(db_id)
        status_schema = db.get("properties", {}).get(status_field, {})
        mapping: dict[str, str] = {}
        for group in status_schema.get("status", {}).get("groups", []):
            for oid in group.get("option_ids", []):
                mapping[oid] = group["name"]
        _status_group_cache[db_id] = mapping

    return _status_group_cache[db_id].get(option_id)


# ------------------------------------------------------------------ #
#  Period key
# ------------------------------------------------------------------ #

def _period_dt(dt: datetime) -> datetime:
    """Shift dt back by day_start_hour so times before the logical day boundary
    are attributed to the previous calendar day.

    Example: day_start_hour=3, dt=01:30am → returns 10:30pm the previous night.
    Callers pass the result to _period_key; they do not call _period_dt themselves.
    """
    return dt - timedelta(hours=_day_start_hour)


def _week_start_date(dt: datetime) -> datetime:
    """Return midnight on the week-start day (per _week_start_day) that contains dt."""
    days_since_start = (dt.weekday() - _week_start_day) % 7
    return (dt - timedelta(days=days_since_start)).replace(hour=0, minute=0, second=0, microsecond=0)


def _period_key(period: str, dt: datetime) -> str:
    """Canonical string identifying the period a datetime falls in.

    Applies the day_start_hour offset before any date math so times between
    midnight and day_start_hour are treated as belonging to the previous period.
    """
    dt = _period_dt(dt)
    if period == "Day":
        return dt.strftime("%Y-%m-%d")
    if period == "Week":
        return _week_start_date(dt).strftime("W-%Y-%m-%d")  # date of week-start day (configurable)
    if period == "Month":
        return dt.strftime("%Y-%m")
    if period == "Year":
        return dt.strftime("%Y")
    return dt.strftime("%Y-%m-%d")


# ------------------------------------------------------------------ #
#  Due date calculation
# ------------------------------------------------------------------ #

def _period_dates(period: str, anchor_day: int | None, use_next: bool, now: datetime) -> tuple[datetime, datetime | None]:
    """
    Return (target_date, end_date) for either the current or next period.
    end_date is None for single-day targets; set for full-span targets.
    """
    if period == "Day":
        target = now + timedelta(days=1) if use_next else now
        return target.replace(hour=0, minute=0, second=0, microsecond=0), None

    if period == "Week":
        if anchor_day:
            target_weekday = anchor_day - 1  # Python: 0=Mon, 6=Sun
            days_ahead = target_weekday - now.weekday()
            if use_next and days_ahead <= 0:
                days_ahead += 7
            target = now + timedelta(days=days_ahead)
            return target.replace(hour=0, minute=0, second=0, microsecond=0), None
        else:
            start = _week_start_date(now)
            if use_next:
                start = start + timedelta(days=7)
            end = start + timedelta(days=6)
            return start, end

    if period == "Month":
        if use_next:
            month = now.month + 1 if now.month < 12 else 1
            year = now.year if now.month < 12 else now.year + 1
        else:
            month, year = now.month, now.year
        max_day = calendar.monthrange(year, month)[1]
        if anchor_day:
            day = min(anchor_day, max_day)
            return datetime(year, month, day).astimezone(), None
        else:
            start = datetime(year, month, 1).astimezone()
            end = datetime(year, month, max_day).astimezone()
            return start, end

    if period == "Year":
        year = now.year + 1 if use_next else now.year
        if anchor_day:
            # Anchor day = day of year (1-365)
            base = datetime(year, 1, 1).astimezone()
            target = base + timedelta(days=min(anchor_day, 365) - 1)
            return target, None
        else:
            start = datetime(year, 1, 1).astimezone()
            end = datetime(year, 12, 31).astimezone()
            return start, end

    # Fallback
    return now + timedelta(days=1), None


def _calc_due_date(
    cadence_type: str | None,
    period: str | None,
    anchor_day: int | None,
    anchor_time: str | None,
    use_next_period: bool,
    task_type: str | None = None,
    def_id: str | None = None,
    cadence_n: float | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Return a Notion date property dict for the new task's Due Date, or None.

    Due Dates are date ranges that span the task's full logical period, adjusted
    for day_start_hour, so tasks are visible in Notion throughout their active period:
      start: period_start @ day_start_hour
      end:   next_period_start @ day_start_hour − 1 minute

    AnchorTime overrides to a single point-in-time (no end). AnchorDay narrows
    the range to that specific day within a Week/Month period. For Period=Day,
    AnchorTime alone sets the due time with no end.
    """
    if cadence_type == "Unlimited" or not period:
        return None
    if task_type == "Bad Habit":
        return None

    # "Maximum N per period" is a restriction cadence — no due date by design.
    # (Bad Habit is the intended type; other types are a misconfiguration.)
    if cadence_type == "Maximum N per period":
        if task_type != "Bad Habit":
            logger.warning(
                f"RTD {def_id}: 'Maximum per period' cadence used with "
                f"Task Type='{task_type}' — this cadence is intended for Bad Habit only. "
                "No due date will be set."
            )
        return None

    # Anchor Day/Time has no meaningful target when N>1 — all N tasks would share
    # the same date. Suppress it (with a warning) for all multi-N cadences.
    # "Once per period" is always N=1 and is exempt.
    n = int(cadence_n) if cadence_n is not None else None
    if n is not None and n > 1 and cadence_type in (
        "Exactly N per period", "Minimum N per period"
    ):
        if anchor_day is not None:
            logger.warning(
                f"RTD {def_id}: Anchor Day is set but N Cadence={n} (>1) — "
                "Anchor Day ignored for multi-task cadences."
            )
        anchor_day = None
        anchor_time = None

    if now is None:
        now = datetime.now().astimezone()

    # Shift 'now' back by day_start_hour so times between midnight and day_start_hour
    # are attributed to the previous logical period (the same offset used by _period_key).
    adjusted_now = _period_dt(now)

    # Get the period-start date (midnight-anchored) for the target period.
    target, _ = _period_dates(period, anchor_day, use_next_period, adjusted_now)

    # If anchor day has already passed in the current period, fall back to a full
    # period range — the task remains visible for the rest of the period and won't
    # appear immediately overdue. (The past-period case is handled upstream in
    # _create_next_task by advancing use_next_period=True before we reach here.)
    if anchor_day and not use_next_period and target.date() < adjusted_now.date():
        anchor_day = None
        target, _ = _period_dates(period, None, False, adjusted_now)

    # start_dt: first moment of the period (or anchor day) at day_start_hour.
    # target is always midnight-anchored from _period_dates, so this is exact.
    start_dt = target + timedelta(hours=_day_start_hour)

    def _parse_anchor_time(s: str) -> tuple[int, int]:
        h, m = (int(p) for p in s.strip().split(":"))
        return h, m

    if anchor_day:
        if anchor_time:
            # Rule 5: specific anchor day + specific time → single point-in-time
            try:
                h, m = _parse_anchor_time(anchor_time)
                due_dt = target.replace(hour=h, minute=m, second=0, microsecond=0)
                if not use_next_period and due_dt < now and now.date() == adjusted_now.date():
                    target, _ = _period_dates(period, anchor_day, True, adjusted_now)
                    due_dt = target.replace(hour=h, minute=m, second=0, microsecond=0)
                return {"date": {"start": due_dt.isoformat(), "end": None}}
            except Exception:
                logger.warning(f"Could not parse anchor_time '{anchor_time}' — falling back to single-day range.")
                if def_id:
                    add_bot_note(def_id, RTD_INVALID_ANCHOR_TIME,
                                 f"Anchor Time '{anchor_time}' could not be parsed (expected HH:MM). Due Date set to day range.")
        # Rule 4: anchor day, no anchor time → single-day range spanning that anchor day
        end_dt = start_dt + timedelta(days=1) - timedelta(minutes=1)
        return {"date": {"start": start_dt.isoformat(), "end": end_dt.isoformat()}}

    if anchor_time:
        if period == "Day":
            # Rule 3: Period=Day + anchor time → point-in-time on the logical day (no end)
            try:
                h, m = _parse_anchor_time(anchor_time)
                due_dt = target.replace(hour=h, minute=m, second=0, microsecond=0)
                if not use_next_period and due_dt < now and now.date() == adjusted_now.date():
                    due_dt += timedelta(days=1)
                return {"date": {"start": due_dt.isoformat(), "end": None}}
            except Exception:
                logger.warning(f"Could not parse anchor_time '{anchor_time}' — falling back to full-day range.")
                if def_id:
                    add_bot_note(def_id, RTD_INVALID_ANCHOR_TIME,
                                 f"Anchor Time '{anchor_time}' could not be parsed (expected HH:MM). Due Date set to day range.")
        else:
            # Anchor Time without Anchor Day for non-Day periods: meaningless without a target day.
            # Fall through to full period range.
            logger.warning(f"RTD {def_id}: Anchor Time is set but Anchor Day is not for a non-Day period — Anchor Time ignored. Due Date set to full period range.")

    # Rule 1 / Rule 2: full period range — start at day_start_hour, end at next period start − 1 min.
    next_target, _ = _period_dates(period, None, True, target)
    next_start_dt = next_target + timedelta(hours=_day_start_hour)
    end_dt = next_start_dt - timedelta(minutes=1)
    return {"date": {"start": start_dt.isoformat(), "end": end_dt.isoformat()}}


# ------------------------------------------------------------------ #
#  Period target text
# ------------------------------------------------------------------ #

def _build_period_target(cadence_type: str | None, cadence_n: float | None, period: str | None) -> str:
    n = int(cadence_n) if cadence_n is not None else "N"
    if isinstance(n, int) and n < 1:
        n = 1
    p = period or "period"
    if cadence_type == "Once per period":
        return f"1 per {p}"
    if cadence_type == "Maximum N per period":
        return f"Maximum {n} per {p}"
    if cadence_type == "Exactly N per period":
        return f"Exactly {n} per {p}"
    if cadence_type == "Minimum N per period":
        return f"Minimum {n} per {p}"
    if cadence_type == "Unlimited":
        return "Unlimited"
    return ""


# ------------------------------------------------------------------ #
#  Field copying
# ------------------------------------------------------------------ #

def _copy_task_fields(closed_task: dict, pair: dict) -> dict:
    """Copy properties from a closed task using the pair's whitelist and dynamic exclusions.

    pair["inherit_include_properties"] is a list of names (empty = copy nothing) or "all". With "all", every property
    is copied except the names in pair["inherit_exclude_properties"] (the exclude list means nothing for a list).
    Hardcoded FIELDS_NOT_INHERITED, the closed-date and reopen-count columns and _READONLY_PROP_TYPES always apply.
    """
    closed_date_field  = pair.get("closed_date_field", "Closed Date")
    reopen_count_field = pair.get("reopen_count_field", "Reopen Count")
    dynamic_exclusions = {closed_date_field, reopen_count_field}
    all_exclusions = FIELDS_NOT_INHERITED | dynamic_exclusions

    include = pair.get("inherit_include_properties") or []
    exclude = set(pair.get("inherit_exclude_properties") or []) if include == "all" else set()

    props = {}
    for name, prop in closed_task.get("properties", {}).items():
        if name in all_exclusions:
            continue
        prop_type = prop.get("type")
        if not prop_type or prop_type in _READONLY_PROP_TYPES:
            continue
        if name in exclude or (include != "all" and name not in include):
            continue  # a list copies only what it names; "all" copies the rest
        if prop_type == "people":
            props[name] = {"people": [{"id": u["id"]} for u in (prop.get("people") or []) if u.get("id")]}
        else:
            props[name] = {prop_type: prop.get(prop_type)}
    return props


# ------------------------------------------------------------------ #
#  Instance # counting helpers
# ------------------------------------------------------------------ #

def _parse_closed_dt(closed_date_str: str) -> datetime | None:
    """Parse a Closed Date string into a local-timezone-aware datetime, or return None."""
    try:
        if "T" in closed_date_str:
            return datetime.fromisoformat(closed_date_str.replace("Z", "+00:00")).astimezone()
        return datetime.strptime(closed_date_str, "%Y-%m-%d").astimezone()
    except Exception:
        return None


def _normalize_status(s: str | None) -> str:
    """Normalize a status string for comparison: lowercase, letters only.

    Strips whitespace, dashes, punctuation, etc. so that "Cancelled",
    "cancelled", "CANCELLED", and "cancel led" all normalize to "cancelled".
    """
    if not s:
        return ""
    return re.sub(r'[^a-z]', '', s.lower())


def _is_non_completion(status: str | None, pair: dict | None = None) -> bool:
    """Return True if the status represents a non-completion (cancelled, skipped, etc.).

    When pair is provided and has a non_completion_statuses frozenset, uses that list.
    Falls back to the built-in NON_COMPLETION_STATUSES frozenset otherwise.
    """
    normalized = _normalize_status(status)
    if pair is not None:
        configured = pair.get("non_completion_statuses")
        if configured is not None:
            return normalized in configured
    return normalized in NON_COMPLETION_STATUSES


def _is_open(task: dict) -> bool:
    """Return True if a task has no Closed Date and is not a non-completion status.

    Used for period-tracking logic where a "still open" task is one the user
    has not yet completed or explicitly cancelled.  Note: tasks that were just
    completed in the current poll cycle may not yet have a Closed Date stamped
    (auto_closed_date writes it in the same update), so callers that need to
    distinguish truly-open from just-completed should use _get_status_group
    instead (requires a client call to look up the status group schema).
    """
    if _is_non_completion(_get_status(task, "Status")):
        return False
    return _get_date(task, "Closed Date") is None


def _task_in_period(
    task: dict,
    period: str | None,
    current_period_key: str | None,
) -> bool:
    """Return True if a task belongs to the current period.

    Closed tasks: determined by Closed Date (ground truth). auto_closed_date governance
    backfills last_edited_time as Closed Date for any Complete task missing it, so this
    field is always populated before this function is called. The Period Key field is
    never read — it is a display-only label.
    Open tasks:   determined by Due Date. Falls back to now() if Due Date is absent —
    an open task with no Due Date always counts as belonging to the current period.

    Auto-cancelled tasks are correctly attributed to their due period because
    governance stamps Closed Date = _cancel_close_date(period, due, now): the last minute of the due
    period (the minute before day_start_hour starts the next one) — or the end of the last finished day
    if that period hasn't ended yet — rather than the moment governance ran.
    """
    if not current_period_key:
        return False
    # Non-completion statuses (cancelled, skipped, missed, etc.) do not count —
    # they represent missed/skipped attempts, not completions.
    if _is_non_completion(_get_status(task, "Status")):
        return False
    closed_date_str = _get_date(task, "Closed Date")
    if closed_date_str:
        dt = _parse_closed_dt(closed_date_str)
        if dt and period:
            return _period_key(period, dt) == current_period_key
        return False
    # Open task (no Closed Date): use Due Date end (or start); fall back to now.
    # Closed tasks always have Closed Date set by auto_closed_date governance before this runs.
    now = datetime.now().astimezone()
    if period:
        due_dt = _get_due_end_or_start(task) or now
        return _period_key(period, due_dt) == current_period_key
    return False


def _count_tasks_in_period(
    client: "NotionClient",
    definition_id: str,
    period: str | None,
    current_period_key: str | None,
    pair: dict,
) -> int:
    """Count tasks for this RTD in the current period via API call.

    Used at task creation time when a pre-fetched task list is unavailable.
    """
    tasks_data_source_id = pair.get("tasks_data_source_id")
    if not tasks_data_source_id or not current_period_key:
        return 0
    try:
        tasks = client.query_database(
            tasks_data_source_id,
            filter_payload={"property": "Recurring Series", "relation": {"contains": definition_id}},
        )
    except Exception as e:
        logger.warning(f"Could not count tasks for {definition_id}: {e}")
        return 0
    return sum(1 for t in tasks if _task_in_period(t, period, current_period_key))


def _count_tasks_in_period_from_list(
    tasks: list[dict],
    definition_id: str,
    period: str | None,
    current_period_key: str | None,
) -> int:
    """Count tasks for this RTD in the current period from an already-fetched list.

    Used inside run_recurring_governance where all_tasks is already available.
    """
    if not current_period_key:
        return 0
    return sum(
        1 for t in tasks
        if definition_id in _get_relation_ids(t, "Recurring Series")
        and _task_in_period(t, period, current_period_key)
    )


# ------------------------------------------------------------------ #
#  Grace period check
# ------------------------------------------------------------------ #

def _get_due_end_or_start(page: dict) -> datetime | None:
    """Return the due date end (if set) or start as a local-timezone-aware datetime, or None."""
    prop = _get_prop(page, "Due Date")
    if not prop:
        return None
    date = prop.get("date")
    if not date:
        return None
    date_str = date.get("end") or date.get("start")
    if not date_str:
        return None
    try:
        if "T" in date_str:
            return datetime.fromisoformat(date_str.replace("Z", "+00:00")).astimezone()
        return datetime.strptime(date_str, "%Y-%m-%d").astimezone()
    except Exception:
        return None


def _due_is_date_only(page: dict) -> bool:
    """True when the Due Date has no time of day (its end, or start when there is no end)."""
    date = ((_get_prop(page, "Due Date") or {}).get("date")) or {}
    return "T" not in (date.get("end") or date.get("start") or "")


def _is_overdue_by(due: datetime, grace_days: float, now: datetime | None = None, date_only: bool = False) -> bool:
    """True when the current logical day is more than grace_days after the logical day of `due`.

    Times of day are ignored: a task due today at 06:00 is not overdue at an 18:00 run (a restart, a config apply),
    only from the next logical day on, and `day_start_hour` decides where a day starts (02:59 is still yesterday).
    `due` is the Due Date's end, or its start when it has no end, so a range is overdue only after its last day.
    date_only: the Due Date has no time, so its own date is the logical day (midnight would count as the day before)."""
    if now is None:
        now = datetime.now().astimezone()
    now_day = _period_dt(now.astimezone()).date()
    due_day = due.date() if date_only else _period_dt(due.astimezone()).date()
    return (now_day - due_day).days > grace_days


def _period_start(period: str | None, now: datetime) -> datetime:
    """Return the UTC start of the current period (calendar boundary, ignoring anchor day)."""
    if period == "Week":
        return _week_start_date(now)
    if period == "Month":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if period == "Year":
        return now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    # Day (or unknown): today's midnight UTC
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _period_end(period: str | None, dt: datetime) -> datetime:
    """The last minute of the logical period that `dt` falls in: one minute before the next period starts at
    day_start_hour (02:59 the next morning when day_start_hour is 3; 23:59 when it is 0). Same end as a Due Date range.

    Used to set Closed Date on auto-cancelled tasks so the cancellation is
    attributed to the period the task was *due* in, not the day governance ran.
    """
    logical = _period_dt(dt)   # a time before day_start_hour belongs to the previous day
    if period == "Week":
        last = _week_start_date(logical) + timedelta(days=6)
    elif period == "Month":
        last = logical.replace(day=calendar.monthrange(logical.year, logical.month)[1])
    elif period == "Year":
        last = logical.replace(month=12, day=31)
    else:   # Day (or unknown): end of that day
        last = logical
    return last.replace(hour=23, minute=59, second=0, microsecond=0) + timedelta(hours=_day_start_hour)


def _cancel_close_date(period: str | None, due: datetime, now: datetime) -> str:
    """Closed Date for an auto-cancelled task: the end of the period its Due Date falls in, but no later than the
    end of the last finished logical day (a Closed Date in the future would be wrong while the period is still running)."""
    last_finished_end = _period_dt(now).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=_day_start_hour, minutes=-1)
    return min(_period_end(period, due), last_finished_end).isoformat()


# ------------------------------------------------------------------ #
#  Task creation
# ------------------------------------------------------------------ #

def _error_text(e: Exception) -> str:
    """The error as text, with Notion's own message when the response has one (a bare '400 Bad Request' says nothing)."""
    message = ""
    if getattr(e, "response", None) is not None:
        try:
            message = e.response.json().get("message", "")
        except Exception:
            pass
    return f"{e} (Notion: {message})" if message else str(e)


def _create_next_task(
    client: "NotionClient",
    closed_task: dict | None,
    definition: dict,
    pair: dict,
    force_next_period: bool = False,
) -> None:
    """Create the next recurring task based on the closed task and its definition."""
    cadence_type = _get_select(definition, "Cadence Type")
    if cadence_type == "N per period":  # legacy name
        cadence_type = "Exactly N per period"
    if cadence_type == "At most N per period":  # legacy name
        cadence_type = "Maximum N per period"
    definition_id = definition["id"]
    def_name = _get_title(definition) or "Recurring Task"
    task_type    = _get_select(definition, "Type")
    if task_type not in {"Habit", "Responsibility", "Bad Habit"}:
        if task_type and task_type != "None":
            logger.warning(f"RTD '{def_name}': Type '{task_type}' is unrecognized — skipping task creation.")
        else:
            logger.debug(f"RTD '{def_name}': Type is not configured — skipping task creation.")
        return
    period = _get_select(definition, "Period")
    anchor_day_raw = _get_number(definition, "Anchor Day")
    anchor_day = int(anchor_day_raw) if anchor_day_raw is not None else None
    anchor_time = _get_text(definition, "Anchor Time")
    cadence_n = _get_number(definition, "N Cadence")

    now = datetime.now().astimezone()
    current_period_key = _period_key(period, now) if period else None

    # Fetch all tasks for this definition first — used for use_next_period determination,
    # the duplicate guard, and Instance # count.
    fetched_tasks: list[dict] = []
    tasks_data_source_id = pair.get("tasks_data_source_id")
    if tasks_data_source_id:
        try:
            fetched_tasks = client.query_database(
                tasks_data_source_id,
                filter_payload={"property": "Recurring Series", "relation": {"contains": definition_id}},
            )
        except Exception as e:
            logger.warning(f"Could not fetch tasks for {definition_id} before creation: {e}")

    # Upsert closed_task into fetched_tasks so it reflects its current (just-closed) state.
    # The API query above may have captured it before the status change propagated.
    # If no Closed Date yet (auto_closed_date hasn't written it), inject now so
    # _task_in_period attributes this task to the correct period (closure time, not Due Date).
    if closed_task is not None:
        ct = closed_task
        if not _get_date(ct, "Closed Date"):
            ct = {**closed_task, "properties": {
                **closed_task.get("properties", {}),
                "Closed Date": {"type": "date", "date": {"start": now.isoformat(), "end": None}},
            }}
        fetched_tasks = [t for t in fetched_tasks if t["id"] != ct["id"]]
        fetched_tasks.append(ct)

    # Determine whether the new task targets the current period or the next one.
    if closed_task is None:
        # Governance path: caller already computed force_next_period from all_tasks.
        use_next_period = force_next_period
    else:
        # Completion trigger path: count completions in the current period from fetched_tasks
        # (which now includes the just-closed task in its final state). The pre-filled
        # Closed Date on closed_task correctly places it in its actual period via
        # _task_in_period — so a 1991 or 2078 date won't incorrectly affect this period's count.
        if cadence_type == "Once per period":
            n_threshold = 1
        elif cadence_n is not None and cadence_type in (
            "Exactly N per period", "Maximum N per period"
        ):
            n_threshold = int(cadence_n)
            if n_threshold < 1:
                logger.warning(
                    f"RTD '{def_name}': N Cadence={cadence_n} for '{cadence_type}' is < 1 — treating as 1."
                )
                n_threshold = 1
        else:
            n_threshold = None  # Unlimited / Minimum N — always stay in current period
        if n_threshold is not None:
            current_completions = sum(
                1 for t in fetched_tasks
                if _task_in_period(t, period, current_period_key)
                and not _is_open(t)
                and not _is_non_completion(_get_status(t, "Status"), pair)
            )
            use_next_period = current_completions >= n_threshold
        else:
            use_next_period = False

    # Compute the Period Key of the period we're targeting for the new task.
    if period:
        target_date, _ = _period_dates(period, anchor_day, use_next_period, now)
        # If anchor day is set and its date has already passed, handle based on
        # whether the anchor fell in a past period or the current one.
        if anchor_day and not use_next_period and target_date.date() < now.date():
            if _period_key(period, target_date) < current_period_key:
                # Anchor day was in a past period (e.g. Mon 5/18 in prev week with
                # Tue-start). Advance to next occurrence so the task lands in the
                # current period.
                use_next_period = True
                target_date, _ = _period_dates(period, anchor_day, True, now)
            # else: anchor day was in the current period but has already passed
            # (e.g. Wed 5/20 when today is Sat 5/23). Keep current period;
            # _calc_due_date will fall back to a full period range in this case.
        # _period_dates returns midnight-anchored dates. Passing midnight to _period_key
        # shifts it back by day_start_hour into the previous period. Use now directly
        # for the current period; add day_start_hour+1min to target_date for next period
        # so _period_key lands firmly inside the correct logical day.
        if use_next_period:
            target_period_key = _period_key(period, target_date + timedelta(hours=_day_start_hour, minutes=1))
        else:
            target_period_key = _period_key(period, now)
    else:
        target_period_key = current_period_key

    # Compute Due Date before the duplicate guard so target_period_key can be corrected
    # if _calc_due_date advances the date independently (e.g. anchor-time past-check for
    # Period=Day advances the due time to the next day while target_period_key still
    # reflects the current period — leaving them inconsistent without this correction).
    due_date = _calc_due_date(cadence_type, period, anchor_day, anchor_time, use_next_period, task_type, def_id=definition_id, cadence_n=cadence_n)
    if due_date and period:
        due_start_str = due_date.get("date", {}).get("start")
        if due_start_str:
            try:
                actual_pk = _period_key(period, datetime.fromisoformat(due_start_str))
                if actual_pk != target_period_key:
                    target_period_key = actual_pk
            except Exception:
                pass

    # Guard: skip creation if an open task already exists for the target period.
    # Uses _get_status_group (not _is_open) so that a just-completed task whose
    # Closed Date hasn't been written yet is correctly seen as Complete, not open.
    # Also excludes NON_COMPLETION_STATUSES (cancelled, skipped, etc.) — those are
    # retry candidates and must not block creation of a new task for the same period.
    if target_period_key:
        for t in fetched_tasks:
            if _get_status_group(client, t, "Status") == "Complete":
                continue  # completed — not a duplicate
            if _is_non_completion(_get_status(t, "Status"), pair):
                continue  # cancelled/skipped — not a duplicate
            due_dt = _get_due_end_or_start(t)
            if due_dt and period:
                t_pk = _period_key(period, due_dt)
            else:
                t_pk = _period_key(period, now) if period else ""
            if t_pk == target_period_key:
                logger.info(
                    f"Skipping task creation for definition {definition_id}: "
                    f"open task already exists for period {target_period_key}."
                )
                return

    # Instance # = completions in target period (non-cancelled) + 1.
    new_instance = sum(1 for t in fetched_tasks if _task_in_period(t, period, target_period_key)) + 1

    # Build bot-managed fields (always safe to write).
    base_props: dict = {}
    base_props["Name"] = {"title": [{"type": "text", "text": {"content": def_name}}]}
    base_props["Recurring Series"] = {"relation": [{"id": definition_id}]}
    base_props["Occurrence # this Period (Recurring Task)"] = {"number": new_instance}

    if target_period_key:
        base_props["Period Key (Recurring Task)"] = {"rich_text": [{"type": "text", "text": {"content": target_period_key}}]}

    period_target = _build_period_target(cadence_type, cadence_n, period)
    if period_target:
        base_props["Period Target (Recurring Task)"] = {"rich_text": [{"type": "text", "text": {"content": period_target}}]}

    if due_date:
        base_props["Due Date"] = due_date

    # Merge inherited fields under base_props (base_props wins on conflict).
    if closed_task is not None:
        props = {**_copy_task_fields(closed_task, pair), **base_props}
    else:
        props = base_props

    # Resolve target database
    db_id = tasks_data_source_id
    if not db_id and closed_task:
        db_id = page_data_source_id(closed_task)
    if not db_id:
        logger.error("Cannot create recurring task: no tasks data source ID available.")
        return

    rtd_icon = definition.get("icon") if pair.get("inherit_icon", True) else None
    if rtd_icon and rtd_icon.get("type") == "file":
        rtd_icon = None  # file URLs are not reliably writable via API

    def _create_with(page_props: dict, template: dict) -> object:
        """Call create_page with icon, degrading gracefully if Notion_API is pre-v1.1.2."""
        if rtd_icon:
            try:
                return client.create_page(db_id, page_props, icon=rtd_icon, template=template)
            except TypeError:
                logger.warning(
                    f"Notion_API does not support the 'icon' parameter — upgrade to v1.1.2+. "
                    f"Task created without icon for '{def_name}'."
                )
        return client.create_page(db_id, page_props, template=template)

    def _do_create(page_props: dict) -> object:
        """Create the task from the data source's default template; a data source with no default template (Notion
        answers 400 'No default template is configured') gets the task without a template (live sandbox, 2026-12-03)."""
        try:
            return _create_with(page_props, {"type": "default"})
        except Exception as e:
            if "No default template" not in _error_text(e):
                raise
            logger.info(f"Data source {db_id} has no default template: creating '{def_name}' task without a template.")
            return _create_with(page_props, {"type": "none"})

    try:
        new_page = _do_create(_filter_optional(props, pair))
        logger.info(f"Created recurring task for definition {definition_id}, instance #{new_instance}.")
        return new_page
    except Exception as e:
        notion_msg = ""
        if hasattr(e, "response") and e.response is not None:
            try:
                notion_msg = e.response.json().get("message", "")
            except Exception:
                pass
        if closed_task is not None:
            logger.warning(
                f"Recurring task creation failed with inherited fields for '{def_name}' "
                f"({notion_msg or e}). Retrying without inherited fields."
            )
            try:
                new_page = _do_create(_filter_optional(base_props, pair))
                logger.info(f"Created recurring task for definition {definition_id}, instance #{new_instance} (no inherited fields).")
                return new_page
            except Exception as e2:
                logger.error(f"Failed to create recurring task for definition {definition_id}: {_error_text(e2)}")
                _note_governance_problem("create", f"recurring tasks: a task could not be created: {_error_text(e2)}. {_RETRY_FIX}")
                return None
        logger.error(f"Failed to create recurring task for definition {definition_id}: {_error_text(e)}")
        _note_governance_problem("create", f"recurring tasks: a task could not be created: {_error_text(e)}. {_RETRY_FIX}")
        return None


# ------------------------------------------------------------------ #
#  Startup governance
# ------------------------------------------------------------------ #

def _grace_days(definition: dict, def_name: str) -> float:
    """The RTD's Grace Period (days): blank is 0, a negative value is a Warning and 0."""
    grace = _get_number(definition, "Grace Period (days)")
    if grace is None:
        return 0
    if grace < 0:
        logger.warning(f"RTD '{def_name}': Grace Period is negative ({grace}) — defaulting to 0.")
        return 0
    return grace


def _period_quota(cadence_type: str | None, cadence_n: float | None, def_name: str) -> int | None:
    """How many tasks fill a period for these cadences (Once = 1; Maximum/Exactly N = N, at least 1); None = no quota."""
    if cadence_type == "Once per period":
        n_threshold = 1
    elif cadence_n is not None and cadence_type in ("Maximum N per period", "Exactly N per period"):
        n_threshold = int(cadence_n)
    else:
        return None
    if n_threshold < 1:
        logger.warning(f"RTD '{def_name}': N Cadence={n_threshold} for '{cadence_type}' is < 1 — treating as 1.")
        n_threshold = 1
    return n_threshold


def run_recurring_governance(client: "NotionClient") -> list[dict]:
    """Governance pass for recurring task definitions (see _run_recurring_governance); the log lines of each
    definition carry its ID."""
    token = log_context.set(None)
    try:
        return _run_recurring_governance(client)
    finally:
        log_context.reset(token)


def _run_recurring_governance(client: "NotionClient") -> list[dict]:
    """
    Governance pass for recurring task definitions.

    For each active definition:
      - Ensures at least one open task covers the current period; creates one if not.
        Multiple open tasks across different periods is explicitly allowed — the user
        may pre-create future-period tasks with their Due Dates set in advance.
      - Corrects Period Key and Instance # drift on every open task.
      - Auto-cancels overdue Responsibility tasks (past grace period or period cap).
      - Alerts on At-most-N cap breaches.

    Returns a list of pages created during this governance pass so that daemon.py
    can run an automations init pass on them immediately (populating fields like
    Reopen Count and Due Date Update Count that are only written during init).
    """
    _governance_problems.clear()
    if not _rtd_pairs:
        return []

    logger.info("Running recurring task governance ...")
    created_pages: list[dict] = []

    for pair in _rtd_pairs:
        log_context.set(None)   # the previous pair's last definition must not label this pair's lines
        _load_task_db_schema(client, pair)
        closed_date_field = pair.get("closed_date_field", "Closed Date")
        schema = pair.get("_task_schema") or set()
        if schema and closed_date_field not in schema:
            logger.error(
                f"CRITICAL: '{closed_date_field}' property not found in task database "
                f"{pair['tasks_data_source_id']}. Period logic requires this field."
            )

        try:
            definitions = client.query_database(
                pair["definitions_data_source_id"],
                filter_payload={"property": RTD_STATUS_FIELD, "status": {"equals": RTD_ACTIVE_STATUS}},
            )
        except Exception as e:
            logger.error(f"Failed to fetch recurring definitions for pair {pair['definitions_data_source_id']}: {e}")
            _note_governance_problem(f"definitions {pair['definitions_data_source_id']}", f"recurring tasks: could not read the definitions {pair['definitions_data_source_id']}: {e}. {_RETRY_FIX}")
            continue

        try:
            all_tasks = client.query_database(pair["tasks_data_source_id"])
        except Exception as e:
            logger.error(f"Failed to fetch tasks for pair {pair['tasks_data_source_id']}: {e}")
            _note_governance_problem(f"tasks {pair['tasks_data_source_id']}", f"recurring tasks: could not read the tasks {pair['tasks_data_source_id']}: {e}. {_RETRY_FIX}")
            continue

        # Register all RTD pages as examined so Bot Notes are cleared on resolved issues
        for defn in definitions:
            mark_page_examined(defn["id"])

        # --- Build map: definition_id -> [open task pages] ---
        # Excludes completed tasks (status group "Complete") and already-cancelled/skipped tasks.
        # Cancelled tasks are not "open" — they should not be re-processed by auto-cancel.
        open_tasks_by_def: dict[str, list] = {}
        for task in all_tasks:
            series = _get_relation_ids(task, "Recurring Series")
            if not series:
                continue
            if _get_status_group(client, task, "Status") == "Complete":
                continue
            if _is_non_completion(_get_status(task, "Status"), pair):
                continue
            open_tasks_by_def.setdefault(series[0], []).append(task)

        # --- Per-definition checks ---
        now = datetime.now().astimezone()
        for definition in definitions:
            def_id = definition["id"]
            log_context.set(f"RTD definition {def_id}")   # stays until the next definition or pair (the body has many `continue`s)
            def_name = _get_title(definition)
            cadence_type = _get_select(definition, "Cadence Type")
            if cadence_type == "N per period":  # legacy name
                cadence_type = "Exactly N per period"
            if cadence_type == "At most N per period":  # legacy name
                cadence_type = "Maximum N per period"
            cadence_n = _get_number(definition, "N Cadence")
            period = _get_select(definition, "Period")
            current_period_key = _period_key(period, now) if period else None
            open_tasks = open_tasks_by_def.get(def_id, [])
            anchor_time = _get_text(definition, "Anchor Time")
            anchor_day_raw = _get_number(definition, "Anchor Day")
            anchor_day = int(anchor_day_raw) if anchor_day_raw is not None else None

            # --- Anchor Time validation ---
            # Runs for every RTD so the note appears/clears regardless of whether a task is created.
            if anchor_time:
                try:
                    _h, _m = (int(p) for p in anchor_time.strip().split(":"))
                except Exception:
                    add_bot_note(def_id, RTD_INVALID_ANCHOR_TIME,
                                 f"Anchor Time '{anchor_time}' could not be parsed (expected HH:MM). Due Date set to date only.")

            # --- Grace period: auto-cancel overdue Responsibility tasks ---
            # Runs before the 0/multiple-open check so cancelled tasks don't count.
            task_type = _get_select(definition, "Type")
            if task_type not in {"Habit", "Responsibility", "Bad Habit"}:
                if task_type and task_type != "None":
                    logger.warning(f"RTD '{def_name}': Type '{task_type}' is unrecognized — skipping.")
                else:
                    logger.debug(f"RTD '{def_name}': Type is not configured — skipping.")
                continue
            cancelled_ids: set[str] = set()
            cancelled_tasks: list[dict] = []
            carried_over_ids: set[str] = set()
            reconcile_active = _reconcile_period_key or _reconcile_period_target or _reconcile_occurrence_number
            if task_type == "Responsibility" and not reconcile_active:
                do_not_autoclose = bool((_get_prop(definition, "Do Not Autoclose") or {}).get("checkbox"))
                if not do_not_autoclose:
                    grace = _grace_days(definition, def_name)  # blank = cancelled on the first logical day after the due date
                    for task in open_tasks:
                        ignore_prop = _get_prop(task, "Ignore Grace Period (Recurring Task)")
                        if ignore_prop and ignore_prop.get("checkbox"):
                            continue
                        due = _get_due_end_or_start(task)
                        if not due:
                            continue
                        # Derive task's period from Due Date end (or start) — consistent with how
                        # all other governance period attribution works. The stored Period Key field
                        # is never read here — it may be corrupted.
                        if period:
                            task_pk = _period_key(period, _get_due_end_or_start(task) or now)
                        else:
                            task_pk = None
                        if _is_overdue_by(due, grace, date_only=_due_is_date_only(task)):
                            reason = "grace period expired"
                            task_name = _get_title(task)
                            # For "Minimum N per period": if the minimum was met in the task's
                            # period, carry forward instead of cancel.
                            if cadence_type == "Minimum N per period" and task_pk and cadence_n is not None:
                                n_min = int(cadence_n)
                                completions_in_stale = sum(
                                    1 for t in all_tasks
                                    if def_id in _get_relation_ids(t, "Recurring Series")
                                    and _task_in_period(t, period, task_pk)
                                    and _get_status_group(client, t, "Status") == "Complete"
                                )
                                if completions_in_stale >= n_min:
                                    carry_updates: dict = {
                                        "Occurrence # this Period (Recurring Task)": {"number": 1},
                                        "First Due Date": {"date": None},
                                        "Due Date Update Count": {"number": 0},
                                    }
                                    new_due = _calc_due_date(cadence_type, period, anchor_day, anchor_time, use_next_period=False, task_type=task_type, def_id=def_id, cadence_n=cadence_n)
                                    if new_due:
                                        carry_updates["Due Date"] = new_due
                                    if current_period_key:
                                        carry_updates["Period Key (Recurring Task)"] = {"rich_text": [{"type": "text", "text": {"content": current_period_key}}]}
                                    try:
                                        client.update_page_properties(task["id"], _filter_optional(carry_updates, pair))
                                        carried_over_ids.add(task["id"])
                                        logger.info(
                                            f"Carrying forward task '{task_name}' ({task['id']}) for '{def_name}': "
                                            f"minimum met ({completions_in_stale}/{n_min})."
                                        )
                                    except Exception as e:
                                        logger.error(f"Failed to carry forward task {task['id']}: {e}")
                                        _note_governance_problem("carry forward", f"recurring tasks: could not carry forward a task: {e}. {_RETRY_FIX}")
                                    continue
                            logger.info(f"Auto-cancelling task '{task_name}' ({task['id']}) for '{def_name}': {reason}.")
                            # Set Closed Date to the last minute of the period the Due Date falls in
                            # (the minute before the next period starts at day_start_hour), but no later
                            # than the end of the last finished day: a future Closed Date would be wrong.
                            # A Due Date without a time is midnight, which counts as the day before: use the day's own start.
                            stamp_due = due + timedelta(hours=_day_start_hour) if _due_is_date_only(task) else due
                            close_date = _cancel_close_date(period, stamp_due, now)
                            cancel_updates = {"Status": {"status": {"name": "Cancelled"}}}
                            cancel_updates[closed_date_field] = {"date": {"start": close_date}}
                            try:
                                updated = client.update_page_properties(task["id"], cancel_updates)
                                cancelled_ids.add(task["id"])
                                cancelled_tasks.append(updated)
                            except Exception as e:
                                logger.error(f"Failed to cancel overdue task {task['id']}: {e}")
                                _note_governance_problem("cancel", f"recurring tasks: could not cancel a task: {e}. {_RETRY_FIX}")

            # --- Habit: roll overdue open tasks forward to the current period ---
            # The trigger is the one Responsibilities use for auto-cancel: overdue when the current logical day is more
            # than Grace Period (days) after the logical day of the Due Date's end (blank = 0). A Habit is never
            # cancelled; it is rescheduled (DESIGN.md "Habit Due Dates with Rolling Forward"). Runs before the "ensure a
            # task exists" step below, so the existing page, with anything the user added to it, is reused instead of a
            # new task being created. A Habit still inside its grace period is left untouched, exactly like a Responsibility:
            # it does not cover the current period, so a task is created for it (several open tasks are allowed).
            # Also bootstraps existing Habit tasks that pre-date the Due Date feature (no Due Date set).
            if task_type == "Habit" and period and current_period_key and not reconcile_active:
                habit_grace = _grace_days(definition, def_name)
                for task in open_tasks:
                    due = _get_due_end_or_start(task)
                    task_name = _get_title(task)
                    if due is None:
                        # Existing task with no Due Date — set current period Due Date without resetting counters.
                        new_due = _calc_due_date(cadence_type, period, anchor_day, anchor_time, use_next_period=False, task_type=task_type, def_id=def_id, cadence_n=cadence_n)
                        if new_due:
                            try:
                                client.update_page_properties(task["id"], _filter_optional({"Due Date": new_due}, pair))
                                logger.info(f"Setting initial Due Date on Habit task '{task_name}' ({task['id']}) for '{def_name}'.")
                            except Exception as e:
                                logger.error(f"Failed to set Due Date on Habit task {task['id']}: {e}")
                                _note_governance_problem("set the Due Date of", f"recurring tasks: could not set the Due Date of a task: {e}. {_RETRY_FIX}")
                        continue
                    if not _is_overdue_by(due, habit_grace, date_only=_due_is_date_only(task)):
                        continue  # still inside its Due Date or grace period: left as it is; the step below still creates a task for the current period if none covers it
                    roll_updates: dict = {
                        "Occurrence # this Period (Recurring Task)": {"number": 1},
                        "First Due Date": {"date": None},
                        "Due Date Update Count": {"number": 0},
                        "Period Key (Recurring Task)": {"rich_text": [{"type": "text", "text": {"content": current_period_key}}]},
                    }
                    new_due = _calc_due_date(cadence_type, period, anchor_day, anchor_time, use_next_period=False, task_type=task_type, def_id=def_id, cadence_n=cadence_n)
                    if new_due:
                        roll_updates["Due Date"] = new_due
                    try:
                        client.update_page_properties(task["id"], _filter_optional(roll_updates, pair))
                        carried_over_ids.add(task["id"])
                        logger.info(f"Rolling forward Habit task '{task_name}' ({task['id']}) for '{def_name}' to current period.")
                    except Exception as e:
                        logger.error(f"Failed to roll forward Habit task {task['id']}: {e}")
                        _note_governance_problem("roll forward", f"recurring tasks: could not roll forward a task: {e}. {_RETRY_FIX}")

            remaining_open = [t for t in open_tasks if t["id"] not in cancelled_ids]

            # --- Ensure a task exists for the current period ---
            # Multiple open tasks across different periods is explicitly allowed (e.g. the user
            # pre-creates tasks for future periods with their Due Dates filled in advance).
            # We only create a new task when NO open task covers the current period.
            if current_period_key:
                has_current_period_task = any(
                    t["id"] in carried_over_ids
                    or _period_key(period, _get_due_end_or_start(t) or now) == current_period_key
                    for t in remaining_open
                ) if period else bool(remaining_open)
            else:
                # No period defined — any open task counts.
                has_current_period_task = bool(remaining_open)

            if not has_current_period_task and not (
                _reconcile_period_key or _reconcile_period_target or _reconcile_occurrence_number
            ):
                # Skip task creation in reconcile mode — reconcile corrects existing tasks only.
                # Check whether the current period's allotment has already been consumed.
                # Uses all_tasks (fetched once at the top of this governance pass) for
                # consistent quota counting across all definitions in a single pass.
                # Tasks cancelled this pass are excluded via cancelled_ids (they still
                # appear open in all_tasks since the snapshot predates the pass).
                force_next = False
                if period and cadence_type != "Unlimited" and current_period_key:
                    n_threshold = _period_quota(cadence_type, cadence_n, def_name)
                    if n_threshold is not None:
                        # Only completions count — skipped/cancelled tasks are retried,
                        # not treated as consuming the period quota.
                        # Exclude cancelled_ids: tasks cancelled in this pass still appear
                        # open in all_tasks (snapshot taken before the pass), so they must
                        # be excluded manually to avoid a false force_next=True.
                        count_all = sum(
                            1 for t in all_tasks
                            if def_id in _get_relation_ids(t, "Recurring Series")
                            and t["id"] not in cancelled_ids
                            and _task_in_period(t, period, current_period_key)
                        )
                        if count_all >= n_threshold:
                            force_next = True
                            logger.info(
                                f"Recurring governance: '{def_name}' current period already has "
                                f"{count_all} completion(s) — targeting next period."
                            )
                logger.info(f"Recurring governance: no open task for '{def_name}' in current period — creating one.")
                # If this period's task was auto-cancelled, use it as the inheritance source.
                # Pick the cancelled task with the most recent Due Date as the reference.
                ref_task = max(cancelled_tasks, key=lambda t: _get_due_end_or_start(t) or now) if cancelled_tasks else None
                # If no auto-cancelled task is available (e.g. the task was closed Done before
                # governance ran), fall back to the most recently completed task so field
                # inheritance still occurs — consistent with the live-poll completion path.
                if ref_task is None:
                    done_tasks = [
                        t for t in all_tasks
                        if def_id in _get_relation_ids(t, "Recurring Series")
                        and not _is_open(t)
                        and not _is_non_completion(_get_status(t, "Status"), pair)
                    ]
                    if done_tasks:
                        ref_task = max(done_tasks, key=lambda t: _get_due_end_or_start(t) or now)
                new_page = _create_next_task(client, ref_task, definition, pair, force_next_period=force_next)
                if new_page:
                    created_pages.append(new_page)

            # --- Correct Period Key, Occurrence #, and Period Target ---
            expected_target = _build_period_target(cadence_type, cadence_n, period)

            if _reconcile_period_key or _reconcile_period_target or _reconcile_occurrence_number:
                # Retroactive reconcile: process ALL tasks for this definition (open, closed,
                # cancelled). Groups by period, then assigns Occurrence # using a counter that
                # only decrements for non-cancelled tasks — so cancelled tasks share the slot
                # number of the next non-cancelled task (same occurrence, failed attempt).
                all_for_def = [t for t in all_tasks if def_id in _get_relation_ids(t, "Recurring Series")]

                def _task_pk(task: dict) -> str:
                    closed = _get_date(task, "Closed Date")
                    if closed and period:
                        return _period_key(period, _parse_closed_dt(closed) or now)
                    due_dt = _get_due_end_or_start(task)
                    if due_dt and period:
                        return _period_key(period, due_dt)
                    return current_period_key or ""

                # Group ALL tasks by period.
                tasks_by_period: dict[str, list] = {}
                for task in all_for_def:
                    tasks_by_period.setdefault(_task_pk(task), []).append(task)

                for group_pk, group_tasks in tasks_by_period.items():
                    # Sort oldest-first by Closed Date (if set), otherwise Due Date end (or start).
                    # Using Due Date end ensures open tasks sort after any cancelled tasks that share
                    # the same period slot, keeping Occurrence # stable across governance passes.
                    # Tasks with neither date go at the end in arbitrary order.
                    # Occurrence # starts at 1 and increments only for non-cancelled tasks,
                    # so a cancelled task shares the same slot number as the task that follows it.
                    def _occ_sort_key(t: dict) -> tuple:
                        closed = _get_date(t, "Closed Date")
                        if closed:
                            return (0, closed)
                        due_dt = _get_due_end_or_start(t)
                        return (0, due_dt.isoformat()) if due_dt else (1, "")

                    is_cancelled_fn = lambda t: _is_non_completion(_get_status(t, "Status"), pair)
                    ordered = sorted(group_tasks, key=_occ_sort_key)
                    current_occurrence = 1

                    for task in ordered:
                        task_cancelled = is_cancelled_fn(task)
                        rec_updates: dict = {}
                        if _reconcile_period_key and group_pk:
                            rec_updates["Period Key (Recurring Task)"] = {
                                "rich_text": [{"type": "text", "text": {"content": group_pk}}]
                            }
                        if _reconcile_occurrence_number:
                            rec_updates["Occurrence # this Period (Recurring Task)"] = {"number": current_occurrence}
                        if _reconcile_period_target and expected_target:
                            rec_updates["Period Target (Recurring Task)"] = {
                                "rich_text": [{"type": "text", "text": {"content": expected_target}}]
                            }
                        rec_updates = _filter_optional(rec_updates, pair)
                        if rec_updates:
                            label = "cancelled " if task_cancelled else ""
                            logger.info(
                                f"Reconcile {label}'{def_name}' task {task['id']}: "
                                f"Period Key={group_pk!r}, Occurrence#={current_occurrence}, "
                                f"Period Target={expected_target!r}"
                            )
                            try:
                                client.update_page_properties(task["id"], rec_updates)
                            except Exception as e:
                                logger.error(f"Reconcile: failed to update task {task['id']}: {e}")
                                _note_governance_problem("update", f"recurring tasks: could not update a task: {e}. {_RETRY_FIX}")
                        if not task_cancelled:
                            current_occurrence += 1

            else:
                # Normal governance: drift-correct all tasks in the current and future periods
                # (open, closed, and cancelled). Historical periods are left untouched.
                # Uses the same oldest-first / increment-for-non-cancelled Occurrence # logic
                # as --reconcile, but only writes when a value has actually drifted.
                # This means RTD config changes (Period, Cadence Type, N) take effect on the
                # next governance run without needing --reconcile.
                # Exclude carried_over_ids: their Due Date in all_tasks is stale (pre-carry-over),
                # so _gov_task_pk would compute the old period key and overwrite the corrected fields.
                all_for_def = [
                    t for t in all_tasks
                    if def_id in _get_relation_ids(t, "Recurring Series")
                    and t["id"] not in carried_over_ids
                ]

                def _gov_task_pk(task: dict) -> str:
                    closed = _get_date(task, "Closed Date")
                    if closed and period:
                        return _period_key(period, _parse_closed_dt(closed) or now)
                    due_dt = _get_due_end_or_start(task)
                    if due_dt and period:
                        return _period_key(period, due_dt)
                    return current_period_key or ""

                tasks_by_period: dict[str, list] = {}
                for task in all_for_def:
                    pk = _gov_task_pk(task)
                    # Only include current and future periods; skip historical closed tasks.
                    if current_period_key and pk and pk < current_period_key:
                        continue
                    tasks_by_period.setdefault(pk, []).append(task)

                def _gov_sort_key(t: dict) -> tuple:
                    closed = _get_date(t, "Closed Date")
                    if closed:
                        return (0, closed)
                    due_dt = _get_due_end_or_start(t)
                    return (0, due_dt.isoformat()) if due_dt else (1, "")

                is_cancelled_fn = lambda t: (
                    t["id"] in cancelled_ids
                    or _is_non_completion(_get_status(t, "Status"), pair)
                )

                for group_pk, group_tasks in tasks_by_period.items():
                    ordered = sorted(group_tasks, key=_gov_sort_key)
                    current_occurrence = 1

                    for task in ordered:
                        task_cancelled = is_cancelled_fn(task)
                        current_instance = _get_number(task, "Occurrence # this Period (Recurring Task)")
                        current_pk = (_get_text(task, "Period Key (Recurring Task)") or "").strip() or None
                        current_target = (_get_text(task, "Period Target (Recurring Task)") or "").strip() or None

                        drift_updates: dict = {}
                        if group_pk and current_pk != group_pk:
                            logger.info(
                                f"Governance: correcting Period Key on {task['id']} for '{def_name}': "
                                f"{current_pk!r} → {group_pk!r}"
                            )
                            drift_updates["Period Key (Recurring Task)"] = {
                                "rich_text": [{"type": "text", "text": {"content": group_pk}}]
                            }
                        if current_instance != current_occurrence:
                            logger.info(
                                f"Governance: correcting Occurrence # on {task['id']} for '{def_name}': "
                                f"{current_instance} → {current_occurrence}"
                            )
                            drift_updates["Occurrence # this Period (Recurring Task)"] = {"number": current_occurrence}
                        if expected_target and current_target != expected_target:
                            logger.info(
                                f"Governance: correcting Period Target on {task['id']} for '{def_name}': "
                                f"{current_target!r} → {expected_target!r}"
                            )
                            drift_updates["Period Target (Recurring Task)"] = {
                                "rich_text": [{"type": "text", "text": {"content": expected_target}}]
                            }
                        if drift_updates:
                            try:
                                client.update_page_properties(task["id"], _filter_optional(drift_updates, pair))
                            except Exception as e:
                                logger.error(f"Failed to correct task {task['id']}: {e}")
                                _note_governance_problem("correct", f"recurring tasks: could not correct a task: {e}. {_RETRY_FIX}")

                        if not task_cancelled:
                            current_occurrence += 1

            # --- Maximum alert (breach only — count == N is the happy path) ---
            if cadence_type == "Maximum N per period" and cadence_n is not None:
                count = _count_tasks_in_period_from_list(all_tasks, def_id, period, current_period_key)
                if count > int(cadence_n):
                    add_bot_note(
                        def_id,
                        RTD_AT_MOST_N_REACHED,
                        f"'Maximum per period' cap of {int(cadence_n)} exceeded "
                        f"({count} task(s) exist this period). Manual cleanup needed.",
                    )
                    logger.info(f"At-most-N cap exceeded for '{def_name}': {count}/{int(cadence_n)}")

            # --- Exactly N alert (completions exceeded N — unexpected; force_next should prevent this) ---
            if cadence_type == "Exactly N per period" and cadence_n is not None and current_period_key:
                completion_count = sum(
                    1 for t in all_tasks
                    if def_id in _get_relation_ids(t, "Recurring Series")
                    and _task_in_period(t, period, current_period_key)
                )
                if completion_count > int(cadence_n):
                    add_bot_note(
                        def_id,
                        RTD_EXACTLY_N_EXCEEDED,
                        f"'Exactly N per period' target of {int(cadence_n)} exceeded "
                        f"({completion_count} completion(s) this period). Manual cleanup may be needed.",
                    )
                    logger.info(f"Exactly-N exceeded for '{def_name}': {completion_count}/{int(cadence_n)}")

            # --- Write Current Period to the RTD ---
            # Governance writes a Date (start + end) representing the current period boundary
            # to the `Current Period` field on the RTD, if the field exists. Enables Notion
            # formulas and Siri Shortcuts to filter tasks by period without computing boundaries.
            if period and current_period_key and "Current Period" in definition.get("properties", {}):
                adjusted_now = _period_dt(now)
                cp_start, _ = _period_dates(period, None, False, adjusted_now)
                cp_start_dt = cp_start + timedelta(hours=_day_start_hour)
                cp_next, _ = _period_dates(period, None, True, cp_start)
                cp_end_dt = cp_next + timedelta(hours=_day_start_hour) - timedelta(minutes=1)
                try:
                    client.update_page_properties(
                        def_id,
                        {"Current Period": {"date": {"start": cp_start_dt.isoformat(), "end": cp_end_dt.isoformat()}}},
                    )
                    logger.debug(f"Updated Current Period on RTD '{def_name}'.")
                except Exception as e:
                    logger.error(f"Failed to update Current Period on RTD '{def_name}': {e}")
                    _note_governance_problem("current period", f"recurring tasks: could not update Current Period on a definition: {e}. {_RETRY_FIX}")

    log_context.set(None)
    logger.info("Recurring task governance complete.")
    return created_pages


# ------------------------------------------------------------------ #
#  Automation function
# ------------------------------------------------------------------ #

def auto_recurring_tasks(client: "NotionClient", page: dict, prev_page: dict | None) -> dict:
    """
    Triggered when a recurring task enters the Complete status group (Done or Cancelled).
    Creates the next task in the series.

    Also initializes Period Key, Instance #, Period Target, and Due Date on tasks
    that are linked to a series but were never stamped by the bot.
    """
    tasks_data_source_id = page_data_source_id(page)
    pair =_pair_by_tasks_data_source.get(tasks_data_source_id)
    if pair is None:
        return {}

    _load_task_db_schema(client, pair)

    series_ids = _get_relation_ids(page, "Recurring Series")
    if not series_ids:
        return {}

    try:
        definition = client.get_page(series_ids[0])
    except Exception as e:
        logger.error(f"Could not fetch recurring definition {series_ids[0]}: {e}")
        return {}

    rtd_status = definition.get("properties", {}).get(RTD_STATUS_FIELD, {}).get("status", {}).get("name", "")
    if rtd_status != RTD_ACTIVE_STATUS:
        return {}

    current_group = _get_status_group(client, page, "Status")
    prev_group = _get_status_group(client, prev_page, "Status")

    # Transition into Complete — create the next task.
    # Applies to both normal completions and manual cancellations. The duplicate
    # guard in _create_next_task prevents double-creation when governance already
    # created a replacement in the same pass (e.g. auto-cancel of an overdue task).
    if prev_page is not None and current_group == "Complete" and prev_group != "Complete":
        action = "cancelled" if _is_non_completion(_get_status(page, "Status"), pair) else "completed"
        logger.info(f"Recurring task {page['id']} {action} — creating next task.")
        new_page = _create_next_task(client, page, definition, pair)
        created = [new_page] if new_page is not None else []
        return {BOT_CREATED_PAGES_KEY: created}

    # Initialization: task is linked to a series but Occurrence # has never been stamped.
    # Happens when a task is manually created and linked to a series, or when governance
    # creates a task but fields weren't stamped yet.
    if current_group != "Complete":
        instance_num = _get_number(page, "Occurrence # this Period (Recurring Task)")
        if instance_num is None:
            period = _get_select(definition, "Period")
            cadence_type = _get_select(definition, "Cadence Type")
            if cadence_type == "N per period":  # legacy name
                cadence_type = "Exactly N per period"
            if cadence_type == "At most N per period":  # legacy name
                cadence_type = "Maximum N per period"
            cadence_n = _get_number(definition, "N Cadence")
            anchor_day_raw = _get_number(definition, "Anchor Day")
            anchor_day = int(anchor_day_raw) if anchor_day_raw is not None else None
            anchor_time = _get_text(definition, "Anchor Time")

            now = datetime.now().astimezone()

            # Derive Period Key from the task's Due Date when available, so a manually
            # created task with a past Due Date lands in the correct period rather than
            # the current one. Fall back to now when Due Date is absent.
            existing_due_dt = _get_due_end_or_start(page)
            pk_dt = existing_due_dt or now
            current_pk = _period_key(period, pk_dt) if period else None

            task_type = _get_select(definition, "Type")
            if task_type not in {"Habit", "Responsibility", "Bad Habit"}:
                if task_type and task_type != "None":
                    logger.warning(f"RTD '{_get_title(definition)}': Type '{task_type}' is unrecognized — skipping initialization.")
                else:
                    logger.debug(f"RTD '{_get_title(definition)}': Type is not configured — skipping initialization.")
                return {}
            count = _count_tasks_in_period(client, definition["id"], period, current_pk, pair)
            updates: dict = {"Occurrence # this Period (Recurring Task)": {"number": count + 1}}
            if current_pk:
                updates["Period Key (Recurring Task)"] = {"rich_text": [{"type": "text", "text": {"content": current_pk}}]}

            period_target = _build_period_target(cadence_type, cadence_n, period)
            if period_target:
                updates["Period Target (Recurring Task)"] = {"rich_text": [{"type": "text", "text": {"content": period_target}}]}

            if not existing_due_dt:
                due_date = _calc_due_date(cadence_type, period, anchor_day, anchor_time, use_next_period=False, task_type=task_type, def_id=definition["id"], cadence_n=cadence_n)
                if due_date:
                    updates["Due Date"] = due_date

            updates = _filter_optional(updates, pair)
            logger.info(f"Initializing uninitialized recurring task {page['id']}: {list(updates.keys())}")
            return updates

        # Task is already initialized — sync Period Target in case RTD Cadence Type changed.
        period = _get_select(definition, "Period")
        cadence_type = _get_select(definition, "Cadence Type")
        if cadence_type == "N per period":  # legacy name
            cadence_type = "Exactly N per period"
        if cadence_type == "At most N per period":  # legacy name
            cadence_type = "Maximum N per period"
        cadence_n = _get_number(definition, "N Cadence")
        expected_target = _build_period_target(cadence_type, cadence_n, period)
        current_target = _get_text(page, "Period Target (Recurring Task)")
        if expected_target and expected_target != current_target:
            logger.info(f"Syncing Period Target on {page['id']}: {current_target!r} → {expected_target!r}")
            return _filter_optional({"Period Target (Recurring Task)": {"rich_text": [{"type": "text", "text": {"content": expected_target}}]}}, pair)

    return {}
