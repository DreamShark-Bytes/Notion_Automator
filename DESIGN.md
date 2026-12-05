# Notion Automator — Design Document

> **Status:** Living document. Edit freely — implementation will follow this doc.
> Sections marked `[YOUR INPUT NEEDED]` are placeholders for you to fill in.

---

## Quick Reference

_Orientation only. Use `grep -n "^## " DESIGN.md` for full TOC with line numbers. Read specific sections with `Read offset/limit`._

**What it does:** Polling daemon that reads Notion databases, applies rule-based automations on changed pages, and writes results back to Notion. No local database — write-back only.

**Components:**

| Module | Role |
|---|---|
| `daemon.py` | Orchestrator — poll loop, startup, governance cron |
| `notion_api.py` | Thin REST wrapper (from Notion_API package — never call REST directly) |
| `recurring_tasks.py` | All recurring task logic + shared helpers |
| `automations.py` | AUTOMATIONS and GOVERNANCE registries |
| `bot_notes.py` | Bot Notes accumulator (flushed after each governance run) |
| `hub.py` | Configuration Hub — in progress (feature/automation-hub branch) |

**Design principles (never re-debated per feature):**
- Minimum surprise — bot never takes an action the user wouldn't expect
- Least-destructive — inform > archive > cancel > delete
- Consequential decisions go to the user via Bot Notes, not silent bot action
- Bot-managed fields (Period Key, Occurrence #, Closed Date, Bot Notes) are owned exclusively by the bot — user edits are overwritten on next poll

**Key decisions (one line each):**
- Period membership always derived from dates (Due Date / Closed Date), never from stored Period Key
- Cleanup uses `archive_page()`, never Cancellation — Cancellation triggers re-creation
- Deleted/archived task → bot creates replacement + Bot Note; user decides whether to continue series
- `auto_recurring_tasks` must remain last in AUTOMATIONS registry
- RTD Type empty/None → skip silently; unrecognized → WARNING; no default type applied
- Hub owns behavioral config; config.toml keeps token/IDs/poll_interval/week_start/day_start_hour
- `config.toml` remains a supported developer escape hatch: it owns operational/workspace settings and may also carry ad hoc or experimental automation configuration. The Configuration Hub is the promoted, user-friendly configuration surface once a feature has a stable schema; Hub adoption must not make short-lived developer experiments require Hub schema changes.

### Configuration and automation extensibility

The Configuration Hub is not intended to replace the extension model. A developer adds an automation in code following the existing registries (`AUTOMATIONS` for per-page behavior and `GOVERNANCE` for cross-page behavior), then may expose stable user-facing settings in the Hub. The implementation should remain useful before that Hub integration exists: experimental or project-specific settings may be read from `config.toml`, with clear defaults and validation. Once an automation's configuration is stable and intended for non-technical users, its supported settings should be represented by typed Hub properties rather than an opaque JSON/TOML blob.

> **Direction changed 2026-11-13 (not yet implemented):** the user decided Hub configuration will be one config database with a TOML code block in each row's page body, validated by code, with problems reported in the row's Warnings and Errors columns. The sentence above and the typed-column Hub layout are superseded once that is built. See PLANNED.md "Configuration Hub" > "Redesign". This note is removed and the decision log updated at implementation.

This gives the project two deliberate configuration tiers:

1. **`config.toml`** — required workspace identity and operational settings (token, database IDs, Hub page ID, polling interval, week start, and day-start hour), plus an allowed fallback for developer-owned or ad hoc automation settings. File changes that affect daemon initialization require a restart.
2. **Configuration Hub** — the preferred interface for stable behavioral configuration, validation, health reporting, and runtime changes that the daemon explicitly supports.

Hub configuration takes precedence when a feature has a defined Hub schema. A feature that has no Hub integration may continue to use its documented `config.toml` section. The daemon must not silently merge conflicting values; precedence and fallback behavior must be documented per feature.

### Cross-datasource relationship automations

Cross-datasource automation is a separate design track, not an implicit extension of the current per-database automation flags. A rule may use an actual Relation path, but it must also support an explicit query against another configured database when no Relation property exists. Candidate examples include:

- when a task becomes Complete, close an open linked Timebox session and stamp its close date/time;
- when a parent task becomes Complete, optionally close linked child tasks.
- when an Application page receives an Applied Date, find the open `Apply to Jobs` recurring task whose Due Date matches today or a configured period, then close the task without requiring the user to open the Task database.

The likely configuration model is a dedicated **Relationship Automations** Hub data source, analogous to RTD Config: one row per rule, with source database/property, trigger transition, target database, relation path or relation-free match predicate, target selection/filter/sort, and one or more actions. The rule must explicitly state whether a child action mirrors the parent's state or applies a named target state; destructive propagation should require an opt-in policy and should produce Bot Notes/audit information.

The general execution model is **source event → target query → target mutation**. For relation-free matching, the target query should combine a stable recurring-definition ID (preferably the Task page's Recurring Series relation), an open-status predicate, and a Due Date period predicate. A Pursuit relation may provide useful context, but it should not be the primary identity when the automation is specifically intended for one RTD. Visible names may be shown in the Hub for usability, but IDs should be the durable identity wherever available.

An RTD is designed to maintain **one open task at a time by default**, but users may intentionally override that behavior by opening or creating additional tasks. The RTD relation therefore identifies a series, not a unique task. Multiple open task pages may legitimately share the same RTD, particularly with multi-occurrence cadences or manual duplicates. The safe default is therefore **unique match required**: zero matches or multiple matches produce no automatic write and instead create a Bot Note or relationship-rule warning for user resolution. Choosing the nearest Due Date or acting on all matches must be explicit opt-in behavior.

Do not make the first version an arbitrary JSON/TOML interpreter. Prefer a typed library of triggers, selectors, and actions, with validation against live schemas. A structured escape hatch may be added later for developer experiments, but it must be isolated from the stable Hub rows and must not permit unrestricted writes by accident. The design still needs to settle cycle prevention, previous-state detection, relationship traversal, target filtering/sorting, batching, permissions, and failure/retry behavior.

Notion's own database automation terminology is a useful conceptual reference—trigger → action—but this project should use its own implementation and configuration vocabulary. Notion database automations currently support multiple triggers/actions, editing pages in another database, and variables derived from a trigger page, but they cannot be triggered by another database automation; these constraints are relevant when deciding which cross-datasource behavior belongs in Notion versus this daemon. See the official [Notion database automations documentation](https://www.notion.com/help/database-automations).

### Hub layout and multiple data sources

Notion now supports multiple data sources in one database, including linked sources, and can display views from different sources as tabs. That is a presentation/convenience feature, not a reason to collapse the Hub's logical configuration tables into one source. Keep Task Databases, RTD Config, Hub Status, and any future Relationship Automations as distinct data sources with distinct schemas. They may be surfaced together through a Hub page, linked views, or tabs.

If sources are hidden behind tabs or nested pages, the setup must make their ownership and deletion risk obvious. The daemon should cache and validate source IDs, detect missing/trashed sources, and provide a recovery path rather than recreating a replacement silently.

**Section map:**

| Section | Line | Content |
|---|---|---|
| §1 Purpose | ~18 | What the daemon does |
| §1.1 Design Principles | ~26 | Governing rules |
| §2 Architecture | ~40 | Diagram + startup sequence + CLI flags |
| §3 Components | ~60 | daemon.py, notion_api.py, recurring_tasks.py, automations.py, bot_notes.py |
| §4 In-Memory Snapshot | ~225 | Snapshot structure and behavior |
| §5 Governance System | ~245 | GOVERNANCE registry, cron, Bot Notes flush |
| §6 Current Automations | ~261 | auto_closed_date, auto_recurring_tasks detail |
| §7 Recurring Tasks | ~343 | Full design: cadences, period detection, RTD fields, governance |
| §8 Adding Automation | ~593 | How to add a new automation function |
| §9 Known Limitations | ~606 | Documented constraints |
| §10 Decision Log | ~616 | Resolved decisions — never re-litigate |

---

## 1. Purpose

Notion Automator is a background daemon that watches one or more Notion databases and applies rule-based automations whenever pages change. It runs on a schedule, compares each page against a stored snapshot of its previous state, and writes property updates back to Notion.

It is intentionally write-back only: the daemon reads from Notion and writes to Notion. It does not maintain a permanent local database (that is the job of `Notion_Analytics`).

---

## 1.1 Design Principles

These principles take precedence when individual decisions conflict. They are not re-debated per-feature — reference them in the Decision Log when a decision follows or deliberately departs from them.

**Minimum surprise.** The bot should never take an action the user would not expect given what they just did. Changing an RTD field should not silently delete a task. Closing a task should not silently alter the RTD.

**Least-destructive intervention.** Prefer informing over acting. When the bot must intervene, prefer the reversible action over the irreversible one: a bot note over an archive, an archive over a delete, a cancel over a hard delete. If a consequential action must be taken (e.g. auto-cancel on grace period expiry), it is always part of an explicitly designed and documented behavior the user opted into by configuring the RTD.

**Put consequential decisions in the user's hands.** The bot flags, warns, and suggests via Bot Notes and logs. It does not make permanent decisions on behalf of the user unless the feature explicitly requires it and the user has configured it. Example: when a task is deleted, the bot creates a replacement with a visible note rather than silently deactivating the series — the user decides whether to continue or stop.

**Bot-managed fields are owned exclusively by the bot.** Users should not need to manually edit fields the bot writes (Period Key, Occurrence #, Closed Date, Bot Notes). If a field drifts, governance corrects it. If a user edits a bot field, the bot will overwrite it at the next poll — this is documented as a known limitation, not a supported workflow.

---

## 2. High-Level Architecture

```
┌─────────────────────────────────────────────────┐
│                   daemon.py                     │
│                                                 │
│  startup                                        │
│  ├── run_automations_init_pass()  ← all pages         │
│  │     └── run_automations_on_page(page, page)  │  ← governance only, stored as snapshot baseline
│  └── set last_polled = startup_time             │
│                                                 │
│  loop (every POLL_INTERVAL seconds)             │
│  └── poll_database()  ← pages edited since last │
│        └── run_automations_on_page(page, prev)  │  ← change detection + governance
│              └── NotionClient.update_page_...   │  ← writes back to Notion
└─────────────────────────────────────────────────┘
```

---

## 3. Components

### 3.1 `daemon.py` — Orchestrator

| Function                      | Purpose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| -------------------------------| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `run_automations_init_pass()` | Fetches ALL pages from a database on startup. Runs every function in `AUTOMATIONS` with `prev_page=page` (per-page governance only — no change detection fires). Returns all pages, which are stored as the initial snapshot baseline so the first poll has correct `prev_page` values for all pages.                                                                                                                                                                                                                                                                                                                                 |
| `run_governance()`            | Iterates `GOVERNANCE` and calls each function with `client`. Runs once at startup after all per-page governance passes are complete. This is the cross-page extension point — each function sees the full database state and acts on patterns that span multiple pages. After all GOVERNANCE functions complete, flushes the `Bot Notes` accumulator — writes `Bot Notes` to every affected page and clears the field on pages with no current issues.                                                                                                                                                                                |
| `poll_database()`             | Fetches only pages edited since the last poll (using Notion's `last_edited_time` filter). Runs full automations (governance + change detection). Returns updated snapshot.                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `run_automations_on_page()`   | Calls every function in `AUTOMATIONS`, collects returned update dicts, and patches Notion if anything changed. Returns `(post_edit_page, created_pages)`: `post_edit_page` is the page as returned by the Notion API after the bot write (becomes the next poll's `prev_page`, so change-detection sees the bot's own values rather than stale pre-write state); `created_pages` is a list of pages created by automations (e.g. a new recurring task), inserted into the snapshot so the next poll has a valid `prev_page` for them. Automations signal new pages via the `BOT_CREATED_PAGES_KEY` sentinel key in their return dict. |
| `_strip_files()`              | Removes `files`-type properties from a page dict before storing in the in-memory snapshot. Keeps memory footprint clean; attachments are not needed for automation logic.                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `_utcnow_iso()`               | Returns current UTC time floored to the minute, matching Notion's `last_edited_time` resolution.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

**Startup sequence:**
```
for each database_id:
    run_automations_init_pass(client, database_id)   ← per-page, all AUTOMATIONS
run_governance(client)               ← cross-page, all GOVERNANCE
begin poll loop
```

**Scheduled governance (governance cron):**

The governance cron is not a separate process — it is a time-triggered run of `run_governance` inside the poll loop. When `_is_cron_time()` returns True, the daemon runs governance before resuming polling:

```
if _is_cron_time(last_cron_run, hour=day_start_hour):
    run_governance(client)
    last_cron_run = now
```

The cron fires at `day_start_hour` (configurable in `config.toml`; default 3am). `run_automations_init_pass` is **not** re-run by the cron — it runs only at startup. Any function that needs to run at the period boundary belongs in the `GOVERNANCE` registry.

**Configuration (`config.toml`):**

All configuration is read from `config.toml` at startup. No environment variables are used. See `config_example.toml` for the full schema.

**CLI flags:**

| Flag                | Description                                                                                                                                                                                                                                                                                |
| ---------------------| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `--debug`           | Enables verbose API request/response logging. For manual runs only.                                                                                                                                                                                                                        |
| `--governance-only` | Runs the automations init pass and all GOVERNANCE functions once, then exits. Useful for testing or forcing an out-of-schedule governance run without starting the poll loop.                                                                                                              |
| `--reconcile`       | Force-writes Period Key, Occurrence #, and Period Target on ALL recurring tasks (including historical periods), then exits. Use after changing RTD config or to correct historical records. Normal governance only corrects current/future periods; `--reconcile` is the tool for history. |

---

### 3.2 `notion_api.py` — API Wrapper (shared library)

Thin wrapper around the Notion REST API (version `2022-06-28`), provided by the `Notion_API` package.

| Method | Description |
|---|---|
| `get_database(id)` | Returns database schema (property definitions, status groups, etc.) |
| `query_database(id, filter)` | Returns all pages, handling pagination automatically |
| `get_page(id)` | Returns a single page. Returns `None` on 404 (page permanently deleted) rather than raising. Also returns archived pages — caller must check `page.get("archived")`. |
| `update_page_properties(id, props)` | PATCHes one or more properties on a page |
| `create_page(database_id, props)` | Creates a new page in a database |
| `archive_page(id)` | Moves a page to Notion trash (`PATCH /v1/pages/{id}` with `{"archived": true}`). Page stops appearing in `query_database` results but remains fetchable by ID. |

Static property builders (`date_property`, `number_property`, `rich_text_property`, `checkbox_property`) are convenience constructors for building Notion property update payloads.

---

### 3.3 `recurring_tasks.py` — Recurring Task Logic and Shared Helpers

Contains all recurring task automation logic as well as helper utilities shared with `automations.py`. `automations.py` imports from this module — not the reverse.

| Export                                                                     | Description                                                                                                                                                                                                           |
| ----------------------------------------------------------------------------| -----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `init(definitions_db_id, tasks_db_id, week_start_day=0, day_start_hour=3)` | Called once at daemon startup to enable recurring task features                                                                                                                                                       |
| `run_recurring_governance(client)`                                         | Cross-page governance function registered in `GOVERNANCE`. Ensures each active definition has exactly one open task. Returns `list[dict]` of newly created pages (inserted into snapshot).                            |
| `auto_recurring_tasks(client, page, prev_page)`                            | Per-page automation function registered in `AUTOMATIONS`                                                                                                                                                              |
| `FIELDS_NOT_INHERITED`                                                     | Set of field names excluded from new-task field copying                                                                                                                                                               |
| Shared helpers                                                             | `_get_prop`, `_get_select`, `_get_status`, `_get_status_group`, `_get_date`, `_get_due_end_or_start`, `_get_number`, `_get_text`, `_get_title`, `_get_relation_ids`, `_now_iso`, `_now_local_iso`, `_parse_closed_dt` |

---

### 3.4 `bot_notes.py` — Bot Notes Accumulator

Module-level accumulator for surfacing issues to the user via a `Bot Notes` field on Notion pages. GOVERNANCE functions call `add_bot_note()` during their run; `run_governance()` flushes all accumulated notes to Notion after every function has completed.

**Structure:**
```python
_bot_notes: dict[str, dict[str, str]] = {}  # {page_id: {issue_code: message}}
```

| Function                               | Description                                                                                                                       |
| ----------------------------------------| -----------------------------------------------------------------------------------------------------------------------------------|
| `add_bot_note(page_id, code, message)` | Sets or overwrites the message for `code` on `page_id`. Idempotent — calling twice with the same code just refreshes the message. |
| `clear_bot_notes()`                    | Resets the accumulator. Called by the daemon before each governance run.                                                          |
| `get_bot_notes()`                      | Returns the current accumulator snapshot for the daemon to flush.                                                                 |

**Issue code constants** (defined in `bot_notes.py`):

| Code                      | Raised by                  | Description                                 |
| ---------------------------| ----------------------------| ---------------------------------------------|
| `RTD_DUPLICATE_NAME`      | `run_recurring_governance` | Two or more active RTDs share the same name |
| `RTD_MULTIPLE_OPEN_TASKS` | `run_recurring_governance` | More than one open task exists for this RTD |

**Flush semantics:**
- Pages with one or more active codes → `Bot Notes` written as a bulleted list of current messages
- Pages with no active codes → `Bot Notes` cleared (field set to empty)
- Full rewrite every governance run — `Bot Notes` always reflects the current state, never accumulates history. Self-healing: resolved issues disappear at the next run.

**Write scope:** Only GOVERNANCE (uppercase) functions write to `Bot Notes` via the accumulator. Per-record governance (lowercase, inline in AUTOMATIONS) never writes to `Bot Notes` — it fixes issues silently. This may be revisited if a per-record check surfaces a user-visible issue that cannot be auto-corrected.

---

### 3.5 `automations.py` — Automation and Governance Registries

This file is the **user-facing extension point** for the daemon. It exposes two registries:

---

#### `AUTOMATIONS` — per-page functions

Runs on every page the daemon processes (governance pass + poll loop).

```python
def my_automation(client: NotionClient, page: dict, prev_page: dict | None) -> dict:
    ...
    return {"Property Name": <notion_property_value>}  # or {} to do nothing
```

| Parameter | Description |
|---|---|
| `client` | `NotionClient` instance. Use `_client` by convention if your function does not call the API. |
| `page` | Current page dict as returned by the Notion API |
| `prev_page` | Previous snapshot of the same page. During governance pass, equals `page` — so no field appears "changed" and change-detection logic stays silent while governance checks still fire. |

Return a dict of Notion property updates. Return `{}` to make no changes. All automation return values are merged and applied in a single API call.

**To enable**, add to `AUTOMATIONS`. **To disable**, remove it.

---

#### `GOVERNANCE` — cross-page functions

Runs **once at startup** after all per-page governance passes are complete. Use for checks that require seeing all pages before acting (e.g. "does every active definition have an open task?").

```python
def my_governance(client: NotionClient) -> None:
    # fetch whatever databases you need, act on cross-page patterns
    ...
```

| Parameter | Description |
|---|---|
| `client` | `NotionClient` instance — governance functions fetch their own data |

No return value. Governance functions write directly to Notion via `client` as needed.

**To enable**, add to `GOVERNANCE`. **To disable**, remove it.

---

**Why two registries?**
- `AUTOMATIONS` — page scope: acts on one page at a time, called with every changed page
- `GOVERNANCE` — global scope: sees the full database state, called once at startup

Per-page governance (initializing missing fields, stamping dates) belongs in `AUTOMATIONS` — the function receives the page and can check and fix it inline. Cross-page governance (ensuring referential integrity across many pages) belongs in `GOVERNANCE`.

---

## 4. In-Memory Snapshot

The snapshot is a `dict[database_id, dict[page_id, page_dict]]` held in RAM. It is **pre-loaded at startup** by `run_automations_init_pass` and then updated on every poll cycle.

**Why pre-load at startup?**
- Change detection compares each page against `prev_page`. Without a baseline, the first poll would have `prev_page=None` for every page, causing change-detection automations to miss all transitions that occurred while the daemon was down.
- Storing the init-pass result means the first poll only surfaces changes that happened after daemon startup, not a flood of historical re-triggers.

**Why in-memory only?**
- Avoids stale state between restarts.
- The daemon's job is to react to *changes*; it doesn't need historical data (that is `Notion_Analytics`'s job).

**Implications:**
- A daemon restart resets the snapshot. The startup governance pass re-applies missing field initialization.
- The first change to a page after a restart will have `prev_page=None` if the page was not returned by any prior poll. Change-detection automations will skip it; governance automations will still fire.
- Durable state that must survive restarts (e.g. "has this page ever had a due date?") is stored as a Notion property, not in the snapshot.

---

## 5. Governance System

Governance checks run on **every** page the daemon processes, including the startup pass. They are embedded in each automation function and fire independently of change detection.

The key pattern: during the startup governance pass, `prev_page=page` is passed to every automation. Change-detection logic compares `prev_page` to `page` — since they're the same object, nothing appears changed. Governance checks look only at the current page's field values (are they `None`? are they missing?) and are not affected by `prev_page`.

### Current governance rules

| Field | Rule |
|---|---|
| `[Field] Update Count` | If `None`, initialize to `0` for each field listed in `update_count_fields` |
| `First [Field]` | If empty and the source field is set, stamp with the current value. Does not increment the counter. Applies to each field in `first_value_fields`. |
| `Closed Date` | If status is in the `Complete` group and `Closed Date` is empty, backfill with `last_edited_time` |
| `Reopen Count` | If `None`, initialize to `0` |

---

## 6. Current Automations

### 6.1 `auto_closed_date`

**Triggers:**
- Status transitions **into** the `Complete` group (close)
- Status transitions **out of** the `Complete` group (reopen)

**On close (non-Complete → Complete):**
- Stamp `Closed Date` with `now()` only if `Closed Date` is currently empty. If the user has already set it, leave it unchanged. This applies to all task types — there is no distinction between recurring and non-recurring tasks. A pre-filled `Closed Date` is treated as intentional (e.g. retroactive dating, or data entered while the field was misnamed). For recurring tasks, `Closed Date` additionally feeds period counting and `_create_next_task` period key derivation.

**On reopen (Complete → non-Complete):**
- Clear `Closed Date` (set to null) — ensures the next close gets a fresh, accurate stamp.
- Increment `Reopen Count` by 1.

**Governance:**
- If status is `Complete` and `Closed Date` is empty: backfill with `last_edited_time`. Applies to both recurring and non-recurring tasks.
- If `Reopen Count` is null: initialize to `0`.
- If status is NOT in the `Complete` group and `Closed Date` is set, and the daemon has been running (governance pass: daily cron, config apply, retry): clear `Closed Date`; do NOT increment `Reopen Count`. The poll does not do this: it clears the date only on a `Complete` → non-`Complete` transition (existing logic), never on an open task that merely has a date, because the user may set the date a moment before closing the task. Implemented by `governance_clear_open_closed_dates` (GOVERNANCE): one query per data source, filter `and` of [Closed Date not empty, Status is none of the options of the `Complete` group] (the group operators of the API need a beta header). A daemon restart is different: its init pass treats the same state as a missed reopen (increment, then clear) and runs before the startup governance pass.

**Notion fields required:**

| Field              | Type                                                                     |
| --------------------| --------------------------------------------------------------------------|
| `Status`           | Status                                                                   |
| `Closed Date`      | Date                                                                     |
| `Reopen Count`     | Number                                                                   |
| `Recurring Series` | Relation (read-only check — bot never writes this in `auto_closed_date`) |

---

### 6.2 `auto_first_value`

**Trigger:** A field listed in `first_value_fields` is non-empty and its `First [Field Name]` target column is not yet stamped.

**Action:** Stamps `First [Field Name]` with the current value of the source field. Write-once: never overwrites. If cleared manually, re-stamps on the next poll.

**Config:** `first_value_fields = ["Due Date", "Status"]` in the `[[databases]]` block.

**Naming convention:** The bot looks for a column named `First [Field Name]` in the database schema. Missing columns are skipped silently — no config needed beyond listing the source field name.

**Supported source types:** date, select, status, number, rich_text, url, email, phone_number.

**Target column types:** date source to date target preserves start and end (handles date ranges). All other types write to a rich_text target as the option name or string value.

**Backward compat:** `due_date_tracking = true` is treated as `first_value_fields = ["Due Date"]` with a one-time deprecation warning logged per database.

---

### 6.3 `auto_update_count`

**Trigger:** A field listed in `update_count_fields` changes value between two polls.

**Does NOT fire when:**
- The field is set for the first time (no previous snapshot to compare)
- The field is cleared
- The value is unchanged
- For date fields: only the time component changed (date portion must differ)

**Governance:** initializes the `[Field Name] Update Count` column to `0` if it is null.

**Config:** `update_count_fields = ["Due Date", "Status"]` in the `[[databases]]` block.

**Naming convention:** same as `auto_first_value` — the bot looks for `[Field Name] Update Count` (Number type) in the schema. Missing columns are skipped.

**Supported source types:** same as `auto_first_value`. Date fields compare the `YYYY-MM-DD` prefix only.

**Backward compat:** `due_date_tracking = true` is treated as `update_count_fields = ["Due Date"]` with a one-time deprecation warning.

---

### 6.4 `auto_last_edited_note` *(disabled)*

**Trigger:** Any property on the page changes.

**Action:** Writes a human-readable UTC timestamp to a `Last Edited (Bot)` rich text field.

Disabled by default. Enable by adding it to the `AUTOMATIONS` list.

---

## 7. Recurring Tasks

Recurring tasks enable habit and responsibility tracking by creating a new task whenever the current one is completed or cancelled. This preserves a full history of completions and supports trend reporting — unlike simply re-opening a task.

#### Design goals

- One open task per series at all times
- New task creation triggered by the current task entering the **Complete** status group (Done or Cancelled), including bot-initiated cancellations
- Due dates flexible enough to handle delayed action, missed deadlines, and shifting schedules
- Field values inherited from the closed task (not the definition) to preserve user customisations
- Governance on every startup to correct any out-of-sync state (e.g. tasks deleted by the user)

#### Recurring Task Definitions database

The definitions database is created manually by the user (see README §6). Automated creation via the Project Page is planned (see STATUS.md Planned Features).

| Field                  | Type                   | Notes                                                                                                                                                                                                                                                                                        |
| ------------------------| ------------------------| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Name                   | Title                  |                                                                                                                                                                                                                                                                                              |
| Type                   | Select                 | `Habit`, `Bad Habit`, `Responsibility`. See Task type behaviour below.                                                                                                                                                                                                                       |
| Active                 | Status                 | Set to `Active` to enable; any other value pauses the series without deleting. Bot filters via `{"property": "Status", "status": {"equals": "Active"}}` — group membership is irrelevant.                                                                                                    |
| Cadence Type           | Select                 | `Once per period`, `Exactly N per period`, `Maximum N per period`, `Minimum N per period`, `Unlimited`. **Bad Habit ignores this field — always treated as Unlimited.**                                                                                                                      |
| N Cadence              | Number                 | Used by `Exactly N per period`, `Maximum N per period`, and `Minimum N per period`; blank for others. **Bad Habit: ignored.**                                                                                                                                                                |
| Period                 | Select                 | `Day`, `Week`, `Month`, `Year`. **Bad Habit: used for Instance # reset cadence only — no effect on due dates or cadence limits.**                                                                                                                                                            |
| Anchor Day             | Number                 | Mon=1 … Sun=7 for weekly; 1–31 for monthly (overflows to last day of month); 1–365 for yearly (day of year, overflows to Dec 31). **Bad Habit: ignored.**                                                                                                                                    |
| Anchor Time            | Text                   | e.g. `13:00`; blank = no specific time. **Bad Habit: ignored.**                                                                                                                                                                                                                              |
| Grace Period (days)    | Number                 | Responsibilities: auto-cancelled this many days past due. Habits: rolled forward to the current period this many days past due (never cancelled). Blank = 0 (acts on the first logical day after the due date). Use `Do Not Autoclose` to suppress cancellation entirely. **Bad Habit: ignored.**                                                                            |
| Do Not Autoclose       | Checkbox               | Default: False. When True, suppresses grace-period auto-cancellation for this RTD regardless of Type or Grace Period value. Intended for Responsibilities the user never wants auto-cancelled.                                                                                               |
| Tasks Done This Period | Number                 | **Bot-managed display field.** Incremented by the bot each time a task closes in the current period. Reset to 0 by the governance cron at period boundary. User should not edit. **Bad Habit and Unlimited: not tracked.**                                                                   |
| Current Period         | Date (start + end)     | **Bot-managed display field.** Updated by the governance cron to show the current period's date range (e.g. Apr 1 → Apr 30). **Bad Habit and Unlimited: not tracked.**                                                                                                                       |
| Notes                  | Rich Text              |                                                                                                                                                                                                                                                                                              |
| Last Completed         | Rollup                 | Max of `Closed Date` from related tasks (Notion-computed)                                                                                                                                                                                                                                    |
| Number of Open Tasks   | Rollup                 | Count of related tasks where `Is Open` = true (Notion-computed via checkbox formula workaround — see §7.1 Is Open field)                                                                                                                                                                     |
| Bot Notes              | Rich Text              | **Bot-managed.** Written by GOVERNANCE functions via the Bot Notes accumulator. Contains a bulleted list of current issues (e.g. duplicate name warning). Cleared automatically when all issues are resolved. User should not edit — content is overwritten each governance run.             |
| Current Open Tasks     | Relation → MT Database | **Notion field not yet created — see PLANNED.md.** Bot tracks open tasks per RTD in memory; this Relation field exposes that tracking as a Notion property. Planned to hold all current bot-tracked open tasks (multi-relation). Required for deletion detection and one-click close button. |
| Description            | Rich Text              |                                                                                                                                                                                                                                                                                              |


#### Main task database additions

Fields specific to recurring task functionality are named with the suffix `(Recurring Task)` so users can distinguish them from general task fields.

| Field                                     | Type               | Notes                                                                                                                                                                                                                                                                                                                 |
| -------------------------------------------| --------------------| -----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Recurring Series                          | Relation           | Points to the RTD database                                                                                                                                                                                                                                                                                            |
| Occurrence # this Period (Recurring Task) | Number             | Set by bot at creation; see counting rules below                                                                                                                                                                                                                                                                      |
| Period Key (Recurring Task)               | Text               | **Display-only label** set by bot (e.g. `2026-04`, `W-2026-05-25`). Weekly format is `W-YYYY-MM-DD` using the week-start date. Never read by bot logic for period comparisons — period membership is always derived from Due Date (open tasks) or Closed Date (closed tasks).                                         |
| Period Target (Recurring Task)            | Text               | Human-readable goal set by bot (e.g. `Minimum 3 per Week`)                                                                                                                                                                                                                                                            |
| Ignore Grace Period (Recurring Task)      | Checkbox           | Default: False. Bot sets to True when a user re-opens a Responsibility task from the Complete group. **Users may also set this manually** on any Responsibility task instance to prevent auto-cancellation for that specific task — useful when a task has been customized (e.g. renamed, due date adjusted) and should not be cancelled by the grace period cron. Once True, **never reset by the bot** — that task instance is permanently ignored by grace period auto-close. The user owns closure entirely. New tasks created from this task's closure start fresh with False. |
| Is Open                                   | Formula → Checkbox | `prop("Status") == "Not started" or prop("Status") == "In progress" or prop("Status") == "On hold"`. Used as rollup target for "Number of Open Tasks" on the RTD. User-created Notion formula — bot never writes it.                                                                                                  |
| Manual Created Date                       | Date               | User-managed only — bot never writes this. For retroactively created tasks; provides accurate dates for reporting. No effect on bot logic.                                                                                                                                                                            |

> **Referencing previous tasks:** No bot logic or dedicated relation field is needed. In any RT page, create a filtered view of the Recurring Series relation sorted by: Created Date (tertiary) → Due Date (secondary) → Closed Date (primary, descending). The most recently closed task surfaces at the top.

#### Due date range logic

| Anchor Day | Anchor Time | Due Date on new task                       |
| ------------| -------------| --------------------------------------------|
| empty      | empty       | Full period span (e.g. April 1 → April 30) |
| set        | empty       | That day only, no time (e.g. April 15)     |
| set        | set         | That day + time (e.g. Monday 1:00 PM)      |

`Unlimited` cadence: no due date ever.
`Maximum N per period` cadence: no due date ever — tracks occurrences, not scheduled events.
`Bad Habit` type: no due date ever, regardless of any anchor settings.

#### Instance # counting rules

Instance # is assigned at task creation by counting existing tasks, not by reading the prior task's Instance # value. This makes the sequence resilient to user edits — if a user changes Instance # values directly, the count is unaffected.

**Assignment rule at `_create_next_task` time:**

| Cadence type         | Instance # assigned to new task                           |
| ----------------------| -----------------------------------------------------------|
| Once per period      | Count of all tasks for this RTD in the current period + 1 |
| Maximum N per period | Count of all tasks for this RTD in the current period + 1 |
| Minimum N per period | Count of all tasks for this RTD in the current period + 1 |
| Unlimited            | Count of all tasks for this RTD in the current period + 1 |

"Tasks for this RTD in the current period" is determined per-task by `_task_in_period`:

- **Open tasks** (no `Closed Date`): period derived from **Due Date**. If Due Date is absent, falls back to `now()` — an undated open task always counts as belonging to the current period.
- **Closed tasks**: period derived from **Closed Date** (ground truth). `auto_closed_date` governance backfills `last_edited_time` as Closed Date for any Complete task missing it, so this is always available. Handles retroactive Closed Date edits correctly.
- **Non-completion statuses** (Cancelled, Skipped, Missed, etc.): always excluded from counts — they represent missed/skipped attempts, not completions.
- The `Period Key (Recurring Task)` field is **never read** for period comparisons — it is a display label only.

`query_database` is used, so archived and permanently deleted tasks are excluded from the count — if tasks were deleted, the sequence restarts from the remaining count (acceptable; deleted tasks remove their slot).

**At the governance cron (period boundary carry-over):** Instance # on the carried-over open task is updated to: count of all tasks for this RTD in the new period + 1 (which will be 1 if no tasks exist yet for the new period).

**Maximum N per period alert**: when the count for the current period reaches N, the bot creates the next task normally but flags the RTD (mechanism TBD — depends on Status Page / notification design).

**Re-opened tasks:** Instance # is left unchanged. A re-open is the same task instance returning — its original sequence position stands. No renumbering occurs.

#### Field inheritance

When creating a new task, all properties from the closed task are copied **except**:

- Fields the bot sets explicitly: `Due Date`, `Status`, `Instance #`, `Period Key`, `Period Target`, `Recurring Series`
- Fields managed by governance automations: `Closed Date`, `Reopen Count`, `First Due Date`, `Due Date Update Count`
- Read-only Notion property types: `formula`, `rollup`, `created_time`, `last_edited_time`, `created_by`, `last_edited_by`, `unique_id`, `verification`, `button`

Governance automations initialize the excluded fields correctly on the new task.

#### Task type behaviour

**Habits** — can be missed. A Habit is never cancelled. When it is overdue by the same day rule as a Responsibility (below; blank Grace Period = 0) governance rolls the same task forward to the current period (new Due Date, Occurrence # 1, `Due Date Update Count` 0, `First Due Date` cleared, Period Key) instead of cancelling it. A Habit still inside its Grace Period lingers where it is, untouched, exactly like a Responsibility: it does not cover the current period, so governance still creates the current period's task (several open tasks are acceptable; the user removes extras).

**Bad Habits** — tracks incidents of behavior the user wants to reduce. No due dates, no grace period, no anchor settings, no cadence type or limit. `Period` is used for Instance # reset cadence only — it gives the user at-a-glance context (e.g. "picked my nose 4 times this week"). Instance # resets to 1 at each period boundary the same as other types. A closed task represents one logged incident; the bot immediately creates a new open task ready for the next. Note: users may want a custom status option (e.g. "Logged") in the Complete group rather than "Done" — this is a Notion configuration choice, not a bot concern.

**Responsibilities** — commitments that should be called out when missed. If `Do Not Autoclose` is False and `Grace Period (days)` is set, the bot cancels the task when `now() > due date end (or start) + Grace Period (days)` and `Ignore Grace Period (Recurring Task)` on the task is False. Cancellation triggers normal next-task creation. If `Do Not Autoclose` is True, the task stays open indefinitely like a Habit — the user handles closure manually.

Grace period evaluation runs in a GOVERNANCE function (startup, config applied, RTD activated and the daily governance cron), never during the regular poll loop. It compares **days, not clock times** (2026-11-28): a task is overdue when the current logical day (shifted by `day_start_hour`) is more than `Grace Period` days after the logical day of its Due Date (the end of a range, else the start; a Due Date without a time is its own logical day). A task due today at 06:00 is never cancelled by a midday run, only by the first run of the next logical day, so a restart cannot cancel a task the user still has the day to finish. Blank Grace Period = 0. The same check triggers the Habit roll-forward (above) with the same Grace Period. The roll-forward runs before the step that creates a task when none covers the current period, so an overdue Habit's existing page, with anything the user added to it, is reused and no new task is made for it. A Due Date change naturally shifts the window: `now() > new_due_date + grace_period` is re-evaluated at the next cron run. No special event handling for Due Date changes.

**Grace period cap when grace period exceeds the period length:**

If a task's Due Date falls in a past period and the stated Grace Period would keep it open indefinitely, a hard cap applies: cancel the task if `now >= current_period_start + 1 day`. This means:
- At the first governance cron of a new period: new task is created; old carry-over task is not yet cancelled (given 1 day of grace)
- At the second governance cron (Day 2 of new period): cap fires; old task cancelled regardless of stated Grace Period value

Result: at most 2 open tasks simultaneously for at most 1 day. `Period=Day, Grace=9999` cleans up in 1 day. Normal grace period still fires first — if grace expires within the same period, the cap never activates.

**Minimum N per period — stale task handling (cron-only):**

When a "Minimum N per period" task's Due Date falls in a past period, governance checks how many completions occurred in that past period:

- **Minimum not met:** Cancel the task (records the failure). Create a fresh task for the current period using existing task-creation logic.
- **Minimum met:** Archive the task (`archive_page()`) — not cancel. Cancellation implies failure; archiving removes it silently. Create a fresh task for the current period. The archived task is used as the field inheritance source for the replacement.

Archive rather than cancel is used because cancellation triggers `auto_recurring_tasks` and implies the user failed. Archiving removes the page from `query_database` results immediately, allowing the standard duplicate guard and task-creation flow to run cleanly. Creating fresh (rather than patching the stale task's Due Date) avoids incrementing Due Date Update Count.

**Minimum N per period — completion trigger behavior:**

When a "Minimum N per period" task is closed, the bot always creates the next task in the **current period**, regardless of how many completions have occurred. Reaching N does not close the period — more completions are always welcome. The period only advances at the cron (when the calendar period ends).

#### Bot re-trigger prevention

When the bot cancels a task or creates a new one, the Notion API updates `last_edited_time` on the affected pages. These pages will reappear in the next poll. Re-triggering is prevented by the in-memory snapshot: after processing, the snapshot stores the post-update state. On the next poll, `prev_group == current_group == Complete` — no transition detected, no trigger.

#### Governance invariant

> **Note:** The logic below that references `Current Open Tasks` is planned but not yet implemented — the Notion field does not exist yet. See PLANNED.md.

On every daemon startup, `run_recurring_governance()` checks that each active definition has exactly one open task:

- **One open task** → no action (update `Current Open Tasks` on RTD if it doesn't match)
- **Multiple open tasks** → log warning; user must resolve manually
- **Zero open tasks** → consult `Current Open Tasks` on the RTD to determine cause:

```
Current Open Tasks = empty AND no related tasks exist
  → True first run → create task normally

Current Open Tasks = empty AND related tasks exist (all Complete)
  → Field was cleared (by bot after close, or by user) → create normally

Current Open Tasks = set → fetch page directly via GET /v1/pages/{id}:

  → 404 (permanently deleted from trash)
      → treat as deleted → create replacement task (see Deletion Reaction below)

  → archived: true (moved to trash — includes UI Delete and Del key)
      → treat as deleted → create replacement task (see Deletion Reaction below)

  → archived: false, status in Complete group
      → task completed while daemon was down → create normally

  → archived: false, status NOT Complete, not in full task query
      → Recurring Series relation was removed from task
      → log warning, create normally (not a deletion)

  → archived: false, status NOT Complete, IS in full task query
      → data inconsistency (should not reach here if open tasks == 0)
      → log warning, do nothing
```

#### Deletion reaction

> **Note:** Not yet implemented — depends on `Current Open Tasks` field. See PLANNED.md.

When governance determines a task was deleted or archived, the bot creates a replacement task with:

- **Name**: `{original series name} (see note from bot in content)`
- **Status**: `On Hold` (draws user attention)
- **Page content** (prepended to top): `"Previous task in this Recurring Task Definition series was Deleted. If you wish to stop the creation of new tasks, please Deactivate the Definition itself."`
- All other fields follow normal task creation logic (Due Date, Instance #, Period Key, etc.)

To stop a series: set `Status` to any non-Active value on the RTD. Governance will no longer create tasks for inactive definitions.

#### Scheduled governance (governance cron)

Runs daily at `day_start_hour` (configurable; default 3am) server timezone. Fires at the logical day boundary so the new period's first task is created immediately when the day turns over. Server timezone used because the program is self-hosted.

The governance cron is **not a separate process** — it is a time-triggered run of the full governance suite (both `AUTOMATIONS` per-page pass and `GOVERNANCE` cross-page pass) within the daemon's poll loop. See §3.1 for the implementation pattern.

Functions that need to run at the period boundary belong in the existing registries — no new infrastructure is needed:

| Responsibility               | Where it lives           | Called via       | Status |
| ------------------------------| --------------------------| ------------------| --------|
| Grace period auto-close      | function in `GOVERNANCE` | `run_governance` | ✓ Implemented |
| Future-period task promotion | function in `GOVERNANCE` | `run_governance` | ✗ Not implemented — depends on `Current Open Tasks` field (see PLANNED.md) |
| Tasks Done This Period reset | function in `GOVERNANCE` | `run_governance` | ✗ Dropped — use Notion rollup on Current Period field instead |
| Current Period field update  | function in `GOVERNANCE` | `run_governance` | ✗ Not implemented — see PLANNED.md |

#### Period boundary behavior

The governance cron runs the full governance suite. At period boundary it performs two distinct checks:

**1. Carry-over: open task from the previous period**

If the current open task's **Due Date** falls in a previous period (i.e. the task was never closed and carried over), it is stale. For Responsibilities, the grace-period-cap auto-cancel handles this. For other types, governance updates the display fields:

- Update `Period Key (Recurring Task)` (display label) to the current period key
- Update `Occurrence # this Period (Recurring Task)` per the cadence rules: reset to 1 for `Once per period`, `Maximum N per period`, `Minimum N per period`; continue incrementing for `Unlimited`; never reset for `Bad Habit`

This keeps the open task's bot-managed fields accurate without closing or replacing it.

**2. User-created future task: promotion at period start**

If the cron finds an open task with a `Due Date` that fell in a future period that has now become the current period (i.e. a user created or edited a task with a forward due date):

- Assign it the next `Instance #` in sequence and the current `Period Key`
- If the cadence limit for the current period has **not** been reached (e.g. `Minimum N per period`, `Unlimited`):
  - Keep the existing bot-created `Current Open Tasks` as-is; the user's task coexists
- If the cadence limit **has** been reached (e.g. `Once per period`, `Maximum N per period` where N is met):
  - Archive the bot-created task (`archive_page()`) — preserves data, removes from queries, prevents automation re-trigger
  - Set `Current Open Tasks` on the RTD to the user-created task
  - The user-created task becomes the authoritative current task

**Period Key and Instance # are owned exclusively by the bot — never updated by the per-page automation in response to user field changes.**

- **Due Date changes** do not affect Period Key or Instance #. Moving Due Date into the past means the task is overdue — it still belongs to the current period's count. Moving Due Date into a future period creates the user-created future task scenario handled by check 2 above. In all cases the cron corrects any Period Key drift at the next run.
- **Closed Date changes** affect two things differently:
  - *`Tasks Done This Period` counting* — uses `Closed Date` date as ground truth. A retroactively set Closed Date (e.g. user marks a task closed and sets Closed Date to last week) automatically counts toward the correct past period. No special handling needed.
  - *Next task creation (Instance # and Period Key)* — `_create_next_task` must determine whether a new period has started by computing the period key from the closed task's `Closed Date` date, **not** from its `Period Key` field. If it used `Period Key` field, a retroactive Closed Date would leave Period Key pointing to the current period → `new_period = False` → Instance # increments instead of resetting. Closed Date date is the ground truth for which period a completion belongs to.

    **Same-poll-cycle note:** `auto_closed_date` and `auto_recurring_tasks` run in the same poll cycle. Automations collect their updates in-memory and write them to Notion together at the end of the cycle, so `Closed Date` stamped by `auto_closed_date` may not yet be in the page object when `_create_next_task` runs. `_create_next_task` upserts `closed_task` (the current page object) into its fetched task list before calling `_task_in_period`. If the user pre-filled `Closed Date` before marking Done, `_task_in_period` uses it directly. If `Closed Date` is absent (will be stamped by `auto_closed_date` after the poll), `_task_in_period` takes the open-task branch and uses the task's `Due Date` (or `now()` if absent). A task completed by the user in the current period will have a `Due Date` in the current period, so the period count is correct regardless. No `Period Key` fallback is used.

**3. Reset `Tasks Done This Period` on the RTD**

After the carry-over and promotion checks, the cron recomputes `Tasks Done This Period` for each RTD from scratch: count all related MT tasks where `Closed Date` falls within the current period's date range. This value overwrites whatever was stored, correcting any drift from daemon downtime or missed events. `Closed Date` is used as ground truth (not `Period Key` matching on the task). No extra queries needed — task data is already fetched by `run_recurring_governance`.

#### Known gaps

- Deleted/archived tasks: detected via `Current Open Tasks` field + direct `GET /v1/pages/{id}` call during governance. Both "Move to Trash" (`archived: true`) and permanent deletion (404) are treated identically — replacement task created with note and On Hold status. See Governance Invariant and Deletion Reaction above.
- Task naming with cadence suffix (e.g. `Weekly Therapy — Apr 2026`): deferred — depends on Project Page / configuration design (see STATUS.md Planned Features).

---




## 8. Adding a New Automation

1. Write a function in `automations.py` following the signature in §3.3
2. Add any governance checks inside the same function
3. Register it in `AUTOMATIONS` at the bottom of `automations.py`
4. Add the required Notion fields to your database if they don't exist

No changes to `daemon.py` or `notion_client.py` are needed for new automations.

---

## 9. Known Limitations

- **Notion's `last_edited_time` is floored to the minute.** Pages edited within the same minute as the poll window boundary may occasionally be missed or double-processed. In practice this is rare and self-correcting on the next poll.
- **No change history.** The daemon only knows "what it was last time I looked." If a field changes twice between polls, only the final value is seen. For a 60-second poll interval this is unlikely to matter.
- **Single-threaded.** Databases are polled sequentially, not in parallel. With multiple large databases the effective poll interval may be longer than `POLL_INTERVAL`.
- **No retry logic.** If a Notion API call fails, the error is logged and that page is skipped until the next poll.
- **File/attachment properties are excluded from the snapshot** but are still visible in Notion. Automations cannot act on file contents.
- **Archived pages are invisible to `query_database`** but remain fetchable by ID via `get_page()`. When `Current Open Tasks` is implemented, the bot will check `page.get("archived")` whenever fetching relation targets directly.
- **User edits to bot-managed fields made mid-poll are silently overwritten.** If a user edits a field (e.g. `Closed Date`, `Period Key`) between when the daemon fetched the page and when it writes its computed values, the bot's write wins. The daemon has no mechanism to detect or merge concurrent edits. This is an inherent limitation of polling-based automation without optimistic locking.

---

## 10. Decision Log

Resolved design decisions. Each entry states the rule and the reason so future contributors don't re-litigate them. All entries are final — open decisions live in STATUS.md.

---

**[Icon inheritance] When creating a recurring task, the bot copies the RTD's icon to the new task.**
- `emoji` and `external` icon types are copied. `file` type (Notion-hosted uploads) is skipped — the hosted URL is not reliably writable via API.
- If the RTD has no icon, the task is created without one (no change to current behavior).
- Icon is passed via the `icon` param added to `create_page` in `notion_api.py`. Applied to both the primary create call and the fallback retry (no inherited fields).
- Always-on; not config-controlled. Configurable field inheritance belongs in the Configuration Hub.

**[RTD optional field defaults] Empty or unrecognized RTD field values use safe defaults rather than erroring.**
- `Type` empty, `"None"`, or unrecognized → skip the RTD silently (debug log for empty/"None"; WARNING for unrecognized values). No default type is applied — an unconfigured RTD creates no tasks until Type is set.
- `Anchor Time` empty → no time constraint; Due Date is a date range covering the full period.
- `Anchor Day` empty → full period range. (Previously produced an end-of-period anchor for non-Day periods; changed to full range for consistency with the Due Date Sort formula pattern.)
- `Grace Period` empty or None → treat as 0 (cancelled by the first run on the logical day after the due date, no buffer).
- `Anchor Time` set without `Anchor Day` on non-Day periods → Anchor Time is ignored, full period range returned, WARNING logged. Anchor Time is only meaningful paired with an Anchor Day target day.
- All three Type guard sites in `recurring_tasks.py` apply this behavior: `_create_next_task`, `run_recurring_governance`, and the init block of `auto_recurring_tasks`.

---

### Task & Series Behavior

**[Q1] When a recurring task is deleted or archived, the bot creates a replacement — not deactivates the RTD.**
- Reason: the bot cannot distinguish intentional deletion from accidental deletion. Creating a replacement with a visible note puts the decision in the user's hands. To stop a series, the user sets `Active = False` on the RTD.

**[Q1] Deletion detection uses `Current Open Tasks` + a direct `GET /v1/pages/{id}` call.**
- Reason: `query_database` never returns archived pages. A direct fetch distinguishes "archived" (`archived: true`) from "permanently deleted" (404) from "Recurring Series link removed" (page found, not in relation query). Both archived and 404 are treated as deletion.
- Assumption: "Move to Trash" in the Notion UI and the Del key both result in `archived: true` via the API. Permanent deletion from trash results in a 404.

**[Q1] `Current Open Tasks` on the RTD always points to the last bot-created open task.**
- Reason: tracking "most recent" by Due Date or Created Date is unreliable — some tasks have bot-assigned Due Dates, some don't, and users can remove them. The bot sets this field at creation time, making it authoritative without any comparison logic.
- The bot does NOT update this field for user-created or user-reopened tasks (except the manually-linked task promotion case — see Q-C below).

**[Q1-B] When a user re-opens a Responsibility task from Complete, `Current Open Tasks` is left unchanged.**
- Reason: the re-opened task is a deliberate user override. `Ignore Grace Period` is set to True on it. The bot-created task remains the authoritative open task for the series.

**[Q1-C] A manually-created task linked to an RTD is initialized by the bot on the next poll.**
- No grace window is given before initialization — the bot sets Instance #, Period Key, Period Target on first poll. **Implemented.**
- If Due Date is empty or within the current period → becomes `Current Open Tasks` immediately. *(Requires `Current Open Tasks` field — not yet implemented.)*
- If Due Date is in a future period → initialized but not set as `Current Open Tasks`; the governance cron promotes it when the period arrives. *(Promotion logic not yet implemented — see PLANNED.md: Current Open Tasks Field.)*
- If the cadence limit is already met when the period arrives → archive the bot-created task, set `Current Open Tasks` to the user-created task. *(Not yet implemented.)*

**[Q1] Archiving uses `archive_page()` (Notion trash), not Cancellation.**
- Reason: Cancelling a task triggers `auto_recurring_tasks` (status → Complete group), which would create another new task. Archiving removes the page from all `query_database` results immediately, preventing re-triggering, while preserving the data for reporting.

**[Status groups] "On Hold" belongs to the In Progress group.**
- Reason: "On Hold" means the task has been acknowledged but paused — it's started, not unstarted. This ensures `Is Open` formula and In Progress group filters include it correctly.

**[Fields] `Is Open` formula is user-created in Notion, not bot-managed.**
- Value: `prop("Status") == "Not started" or prop("Status") == "In progress" or prop("Status") == "On hold"`
- Reason: rollup fields in Notion cannot filter by condition; a checkbox formula is the workaround to count only open tasks. The bot never writes this field.

**[Fields] `Manual Created Date` is user-managed only — bot never writes it.**
- Reason: used for retroactively created tasks where the user wants accurate reporting dates. No bot logic depends on it.

**[Fields] Recurring task Name always comes from the RTD title, not the previous task.**
- Reason: `base_props` (which includes the RTD-derived Name) wins the `_copy_task_fields` merge. This is intentional — the RTD title is the canonical series name. Users who want a one-off rename can edit the task instance; the change does not carry forward to the next task.

**[RTD Start Date] Automated RTD activation via a Start Date field is not implemented.**
- User activates RTDs manually by setting Status to Active. The manual step is lightweight.
- The motivating use cases (returning from vacation, seasonal responsibilities) are better served by reminder tasks the user already creates.
- Adding a Start Date field would introduce a second activation mechanism alongside Status, complicate governance logic, and require RTD monitoring for real-time response — complexity not justified by the benefit.

### Governance Behavior

**[Q2a] Cadence type formerly called "N per period" is renamed "Maximum N per period".**
- Reason: "N per period" implied exactly N. "Maximum N" correctly frames it as a soft cap — the bot continues creating tasks past N but alerts the user. Instance # increments within the period and resets at period boundary via the governance cron.
- No due dates for this cadence type — occurrence tracking only. Enforced in `_calc_due_date`: `Maximum N per period` returns `None` alongside `Unlimited`.
- Alert mechanism when N is reached: `RTD_AT_MOST_N_REACHED` Bot Note on the RTD (see [Q12]).

**[Q2a-ii] "Exactly N per period" is the canonical name for the hard-quota cadence type. The legacy Notion select option "N per period" must be renamed.**
- Behavior: governance counts completions in the current period (excluding cancelled/skipped). When count ≥ N, the next task is routed to the next period (`force_next=True`). If completions somehow exceed N, `RTD_EXACTLY_N_EXCEEDED` Bot Note is added to the RTD.
- Differs from "Maximum N per period": "Maximum N" is a soft cap (bot keeps creating, just warns). "Exactly N" is a hard quota (bot routes to next period once N is met).
- The legacy code normalization (`"N per period" → "Exactly N per period"`) remains in the code as a backward-compatibility shim. Renaming the Notion select option to `"Exactly N per period"` is recommended but not required.

**[Q2b] Three RTD types: Habit, Bad Habit, Responsibility — all in one RTD database.**
- Reason: user wants Habits and Bad Habits conceptually unified. Habits and Responsibilities share 12/15 fields — separating them gains little and doubles config burden.
- Bad Habit field clutter (6/15 fields used) is accepted; unused fields are documented as "Bad Habit: ignored."
- All task instances (all three types) live in the same MT database.
- Bot logic stays in `recurring_tasks.py` (one module); split only when file size demands it.

**[Q2b] Bad Habit type forces Unlimited cadence regardless of RTD configuration. Period IS used for Instance # reset cadence.**
- Reason: bad habit incidents are reactive (logged after the fact), not scheduled. No due dates, no anchor, no grace period, no cadence type or limit. Period determines when Instance # resets — giving the user at-a-glance context per period (e.g. "4 times this week") rather than a growing lifetime number that loses meaning.

**[Q2b-i / Grace Period] `Do Not Autoclose` checkbox added to RTD.**
- Reason: Responsibilities with empty Grace Period previously defaulted to 0 days (immediate auto-cancel on due date). `Do Not Autoclose = True` overrides all auto-cancel logic for that RTD, making the Responsibility behave like a Habit for closure purposes.
- Option A (empty Grace Period = never cancel) was rejected in favour of Option B (explicit checkbox) for UI clarity.

**[Appointments] Appointments require pre-scheduling of multiple future occurrences — fundamentally different from one-at-a-time recurring task creation. Flagged for separate design.**

**[Q3] `Ignore Grace Period (Recurring Task)` never resets once set to True.**
- Reason: the user re-opening a task signals they want to own its closure. Resetting on close would fight the user if they re-open it again. Bot backs off permanently on that task instance.
- New tasks created when the task eventually closes start with `False` (default) — fresh slate.
- Trigger: bot sets True on **all** Responsibility re-opens (Complete → non-Complete transition), regardless of whether Grace Period is currently set or Do Not Autoclose is True on the RTD.
- Reason for universal trigger: if the RTD later gains a Grace Period or Do Not Autoclose is changed, an already-reopened task would be unexpectedly auto-cancelled. The re-open is a fact about the task instance, not about the RTD's configuration at that moment. Keeping the flag clean at the cost of a True-when-unnecessary checkbox is far preferable to a surprising bot cancellation.
- **Users may also set this manually.** Checking it directly on a specific task instance has the same effect — the grace period cron skips that task. Useful when a task has been customized (e.g. renamed, due date adjusted for a one-off) and should not be auto-cancelled.

**[`auto_closed_date`] Renamed from `auto_last_closed`. Field renamed from `Last Closed` to `Closed Date`.**
- On close: recurring tasks respect a user-set `Closed Date`; non-recurring tasks always stamp with `now()`.
- On reopen: bot clears `Closed Date` and increments `Reopen Count`. Guarantees the next close always sees an empty `Closed Date` and stamps correctly — no stale dates persist across reopen cycles.
- Reason for reopen clear: Notion does not clear date fields on status change. Without explicit clearing, a stale `Closed Date` would cause `auto_closed_date` to skip stamping on the next close (recurring task path: "already set → leave it").
- **Missed reopen during daemon downtime:** if a task was closed while the daemon was running (Closed Date stamped), then the user reopened it while the daemon was down, the daemon will see a non-Complete task with `Closed Date` still set on the next startup. `auto_closed_date` treats this as a missed reopen: it increments `Reopen Count` first (using `Closed Date` as the signal), then clears `Closed Date`. No transition detection (`prev_page`) needed — the field state alone is sufficient.
- **Open task with a Closed Date while the daemon runs (2026-12-05, issue #13):** the date may come from the user, a Notion button or a template (the 2026-12-04 prod log shows a page first seen as To-do with Closed Date and no bot write). The poll must not clear it (the user may be about to close the task); the next governance pass clears it without touching Reopen Count, because the daemon was running and a real reopen would have been seen by the poll as a transition. `recurring_tasks._is_open` treats "no Closed Date" as open, which is why a left-over date matters. A config apply runs the init pass only for data sources new to the daemon; the in-memory snapshots of the others are kept.
- `Reopen Count` is NOT inherited when a new recurring task is created — new tasks start at 0.

**[Q11] Appointments: explicitly not being designed or implemented in this project.**
- Notion Automator is the wrong tool for appointment scheduling. Reliable appointment management requires push notifications, calendar sharing (iCal/CalDAV), and conflict detection — none of which Notion provides reliably, particularly on mobile (iOS/Android notification behaviour is inconsistent and platform-dependent).
- Sharing appointments via Notion pages is not equivalent to a calendar invite and has not been tested for multi-person scheduling.
- Platform migration (e.g. iOS → Android) is a concern for any calendar-adjacent tooling; native calendar apps handle this better, and paid migration tools exist if needed.
- If calendar integration is ever needed, the recommended path is a Notion → Google Calendar sync via an external automation tool (e.g. Make, Zapier) rather than logic in this daemon.
- Classified as "not ever" for practical purposes — not due to lack of interest, but because it sits below items that don't yet have names on the priority list, and the fundamental platform mismatch (Notion ≠ calendar app) makes this the wrong place to solve it regardless of priority. This entry exists to record the decision so it is not re-litigated.

**[Q12] "Maximum N per period" limit reached: surfaced via `Bot Notes` on the RTD.**
- Issue code: `RTD_AT_MOST_N_REACHED`. Written by `run_recurring_governance` when the count of tasks for the current period meets or exceeds N. Cleared when the period rolls over.
- The bot continues creating tasks past N — the note is informational, not a hard stop.

**[Q10] Task name suffix / period progress indicator: user-built Notion formula, no bot involvement.**
- Reason: consistent with the policy of not modifying user content fields. Bot-managed name suffixes would conflict with user edits, require updates as other fields change, and add complexity for no benefit over a native Notion formula.
- User formula example: `format(prop("Occurrence # this Period (Recurring Task)")) + " of " + prop("Period Target (Recurring Task)")` — displays "2 of Minimum 3 per Week" using fields already written by the bot. No new fields needed.
- Period Progress as a rollup: users can surface `Tasks Done This Period` from the RTD back to the task via the `Recurring Series` relation rollup. Fully Notion-native, zero bot work.

**[Q9] RTD Name uniqueness: warn via `Bot Notes` field, do not enforce or auto-rename.**
- Reason: auto-renaming the RTD Title is too invasive — it's user content. Warn-in-logs-only is too invisible. `Bot Notes` on the RTD is the middle ground: visible in Notion, user decides what to do.
- Duplicate detection runs in `run_recurring_governance` (GOVERNANCE). Both duplicate RTDs get the `RTD_DUPLICATE_NAME` note. Note clears automatically when resolved.
- Auto-rename with `(N)` suffix (OS-style) was considered and rejected as invasive.

**[Q7] Grace period > period length: hard cap at "1 day after the start of the new period."**
- Reason: without a cap, an arbitrarily large grace period (e.g. 9999 days) leaves a stale task open indefinitely alongside an ever-growing chain of new tasks. The cap limits overlap to at most 2 open tasks for at most 1 day.
- "Close" means Cancelled — same as normal grace period expiry, which triggers next-task creation.
- Enforced at runtime by the cron, not at task creation time. The stated Grace Period value is not modified.
- Implementation: if task's `Due Date` falls in a past period (derived via `_period_key`) AND `now >= current_period_start + 1 day` → cancel, regardless of grace period value. `Due Date` is used as ground truth; the stored `Period Key (Recurring Task)` field is never read for this comparison.

**[day_start_hour] Configurable logical day boundary — times before this hour count as "yesterday."**
- `day_start_hour` (global config, default 3) sets the hour when the logical day begins. Any datetime between midnight and `day_start_hour` is attributed to the previous calendar day for all period calculations: period key, occurrence #, quota counting, and governance cron trigger.
- Replaces `governance_hour`. Both purposes (when governance runs, when the day turns over) are intentionally unified under one variable — users who ask "when does my day reset?" have a single answer.
- Default 3am: statistical nadir of human activity; minimizes accidental day crossovers for night-owl users without affecting early risers.
- Implementation: `_period_dt(dt)` in `recurring_tasks.py` returns `dt - timedelta(hours=_day_start_hour)`. `_period_key` applies `_period_dt` before any strftime call. No callers of `_period_key` change — the offset is invisible to them.
- Period label convention: the period key uses the calendar date of the logical day start. A period key of "2026-05-29" covers midnight May 29 + day_start_hour through midnight May 30 + day_start_hour (exclusive). For default day_start_hour=3: "2026-05-29" covers 3am May 29 – 2:59am May 30.
- Extreme circadian case (e.g. active 6pm–11am): set `day_start_hour` to shortly after waking (e.g. 14 for 2pm). The period label will be the calendar date of waking, not sleeping. Users should reframe tasks as belonging to the day they woke up in.

**[Q6] Grace period auto-close is evaluated by governance only — not during the regular poll loop.** (2026-11-28: the check compares logical days, not clock times, so a startup run mid-day no longer cancels a task due earlier that day; see Responsibilities above. An earlier version compared exact times, which cancelled such a task at a mid-day restart and gave it a Closed Date before its own day.)
- Reason: the user may be mid-edit when the condition becomes true. Firing within 60 seconds would cancel a task the user is actively working on. The cron gives the full day to react.
- Implementation: moves from `auto_recurring_tasks` (AUTOMATIONS) to a dedicated GOVERNANCE function.
- Due Date changes require no special handling — the cron re-evaluates `now() > due_date + grace_period` at the next run. Moving the due date forward extends the window naturally; moving it to the past brings the condition forward. Same logic either way.

**[Period Target sync] `Period Target (Recurring Task)` is synced on every task poll, not only at task creation.**
- Reason: if the user changes Cadence Type or Cadence N on the RTD, existing open tasks would display a stale target until they were manually touched or the daemon restarted.
- Implementation: at the end of `auto_recurring_tasks`, for any initialized non-Complete task, the expected target is computed from the live RTD and compared to the task's current field value. If they differ, the field is updated in the same poll cycle.
- **Limitation:** the RTD database is not in the `database_ids` poll list — the daemon does not watch RTD pages for changes. Period Target sync fires the next time the *task itself* is edited, or at daemon restart (init pass). If the RTD changes but no task edits occur, the sync is delayed until one of those triggers. This is an acceptable trade-off — RTD config changes are infrequent and the drift is cosmetic only.

**[Period field change] Changing `Period`, `Cadence Type`, or `N Cadence` on an RTD mid-series takes effect on the next governance run.**
- Governance drift-corrects Period Key, Occurrence #, and Period Target on all tasks in the current and future periods on every pass. An RTD config change is fully reflected after the next startup, governance cron, or RTD activation trigger — no `--reconcile` needed for current/future tasks.
- Historical closed tasks (periods before the current period) are not corrected by normal governance. Use `--reconcile` if historical records also need correction.
- Due Dates on existing open tasks are not rewritten — only newly created tasks get Due Dates computed from the new settings. An open task may retain a Due Date from the old period granularity; it will close normally and the replacement task will have the correct Due Date.
- **Workaround for immediate application:** set RTD Status → inactive, wait one poll cycle, set back to Active. The Status → Active transition triggers an immediate governance run. A dedicated Force Governance checkbox on the Configuration Hub is planned — see PLANNED.md.

**[Instance #] Assigned by COUNT of existing tasks, not MAX+1.**
- Reason: MAX+1 creates gaps or inflated numbers if a user edits Instance # values directly. COUNT of related tasks for this RTD in the current period is resilient to user edits — the value of Instance # on existing tasks is irrelevant, only the count matters.
- Bad Habit: period-based count (same as other types) — Period field determines reset cadence.
- Deleted/archived tasks are excluded from `query_database` results and therefore from the count. Their slot in the sequence is lost; this is acceptable.
- Re-opened tasks keep their original Instance # — a re-open is not a new instance.

**[Q5] `Tasks Done This Period` is recomputed from scratch at each governance pass — not maintained in memory.**
- Reason: real-time increments would go stale during any daemon downtime. Computing from `Closed Date` dates in Notion at startup and governance cron guarantees accuracy regardless of restarts or missed events.
- Count: related MT tasks where `Closed Date` falls within the current period's date range. `Closed Date` is used as ground truth — not `Period Key` field matching.
- No extra queries needed: task data is already fetched inside `run_recurring_governance`.
- The governance cron also updates `Period Key (Recurring Task)` and `Occurrence # this Period (Recurring Task)` on any open task that carried over from a previous period (see §7.1 Period boundary behavior).

**[Q4] `Previous Task (Recurring Task)` field and `Link Previous Tasks` RTD checkbox removed — no bot logic needed.**
- Reason: the original intent (easy reference to the prior instance, e.g. to copy a car mileage reading) is fully achievable via a Notion sorted view of the Recurring Series relation: sort by Closed Date (primary, descending) → Due Date (secondary) → Created Date (tertiary). The most recently closed task surfaces at the top. No bot work required; no schema overhead.

**[Fields] MT database recurring task fields use `(Recurring Task)` suffix in their names.**
- Reason: distinguishes bot-managed recurring task fields from general task fields at a glance in the Notion UI.

### Architecture

**[Architecture] The governance cron is a time-triggered run of the full governance suite — not a separate process or registry.**
- Reason: the governance suite (per-page AUTOMATIONS pass + cross-page GOVERNANCE pass) already does exactly what the cron needs. Adding a separate cron system would duplicate infrastructure for no benefit.

**[Architecture] Webhook-based event delivery is not used — polling is the delivery mechanism.**
- Notion webhooks require a publicly reachable HTTPS endpoint. On a home server behind NAT, this means port forwarding + SSL cert management, or a tunnel service (e.g. Cloudflare Tunnel) that requires a domain and a second daemon. Either option meaningfully raises the setup bar for semi-technical users.
- More importantly, the edge cases and workaround logic in the bot are not caused by polling — they stem from Notion's loose data model (missing fields, renameable columns, no push on deletion). Webhooks would not simplify any of that logic. The correct mitigations are Project Page (surface errors to the user) and field names as config (catch renames at a single point).
- On daemon downtime, a governance/catch-up poll on restart already recovers missed events — the same safety net webhooks would need anyway.
- Implementation: `_is_cron_time()` check inside the poll loop triggers the same two-phase sequence as startup. Any function needing period-boundary execution belongs in the existing registries.

**[Architecture] `GOVERNANCE` registry added alongside `AUTOMATIONS` in `automations.py`.**
- Reason: `run_recurring_governance()` was hardcoded in `daemon.py::main()`, making cross-page governance invisible to users and requiring them to edit `daemon.py` to add their own. The `GOVERNANCE` list follows the same pattern as `AUTOMATIONS` and gives users a consistent, documented extension point.
- Governance function signature: `fn(client: NotionClient) -> None`. Each function fetches its own data.
- Runs globally (once at startup, not per-database) — per-database governance is not supported; complexity without a demonstrated need.
- `daemon.py` calls `run_governance(client)` (formerly `run_governance_functions`) which iterates `GOVERNANCE`, replacing the hardcoded `run_recurring_governance(client)` call.

**[Due Date range] Due Dates are datetime ranges spanning the full logical period, adjusted for day_start_hour.**
- start: period_start @ day_start_hour (e.g. June 3 @ 3:00am for a daily task)
- end: next_period_start @ day_start_hour − 1 minute (e.g. June 4 @ 2:59am)
- AnchorTime overrides to a single point-in-time (no end). AnchorDay (Week/Month) narrows the range to that single day within the period. Period=Day + AnchorTime = point-in-time for that logical day. AnchorDay + AnchorTime = point-in-time on that anchor day.
- `_calc_due_date` applies `_period_dt()` offset before computing the target date, so tasks created between midnight and day_start_hour receive the previous logical period's date, not the calendar date.
- `_is_overdue_by` uses timedelta comparison (not `.days`) so period-range end times (e.g. 2:59am) are correctly seen as overdue at the next governance run (3:00am).
- This also makes tasks visible in Notion "today" views throughout their full active period (Option A from the pre-design — the open question about Notion filter behavior was resolved by implementation: Notion matches date ranges where today falls within the range).
- Transition: existing tasks with old date-only Due Dates self-correct on the next governance run. Responsibility tasks may briefly have one extra open task; auto-cancelled immediately.

**[Manual cancel trigger] Manually cancelling a recurring task now immediately creates a replacement.**
- Previous behavior: `auto_recurring_tasks` skipped task creation for `NON_COMPLETION_STATUSES` (cancelled, skipped, etc.) to prevent duplicate creation when governance auto-cancelled. This also silently suppressed user-initiated cancellations.
- Fix: removed the `NON_COMPLETION_STATUSES` guard. The duplicate guard in `_create_next_task` (which queries fresh tasks and skips if an open task already exists for the target period) prevents double-creation when governance already created a replacement in the same pass.

### Bug Fixes & Code Changes

**[Network failures] A failed read never loses work; three layers retry.**
- Reason (prod log 2026-12-03: read timeouts and connection resets): a failed data source query used to advance the poll pointer, a failed governance fetch was only logged and the day's pass was marked done, and a failed automation or write on a page was dropped with the change that triggered it. Issue #11 is the first.
- Poll pointer: `poll_data_sources` moves a data source's `last_polled` only when its query succeeded (as the RTD poll already did). The next poll asks for the same window; the existing same-timestamp-and-content check absorbs the overlap.
- Governance: a failed read, write or task creation inside `run_recurring_governance` is a governance problem (`recurring_tasks.governance_problems()`): an Error on the config row, no `Last verified time`, and a retry of the whole pass after `GOVERNANCE_RETRY_SECONDS` (300), at most `GOVERNANCE_MAX_RETRIES` (3) times, then the next trigger (daily cron, config change, RTD activation). A pass is safe to run again.
- Pages: `poll_database` keeps a retry list per data source (`RuntimeState.page_retries`) of pages whose automation raised or whose write was refused, with the previous snapshot entry they were compared with, and runs them again at the next poll, `PAGE_RETRY_MAX` (3) times at most. A page edited again meanwhile runs once with its fresh content and the stored previous entry. A pass that already created pages is never retried (no duplicates).
- Contract for automation authors (also in AI_AGENT_INSTRUCTIONS.md and docs/create_your_own_automations.md): raise on failure, never swallow; be safe to run twice on the same (page, previous page) pair.
- Not built (PLANNED.md "Network Failure Resilience"): POST read retries and a connect/read timeout split in Notion_API, a retry of a timed-out page of a paginated query.

**[No default template] Creating a recurring task without a default template falls back to no template.**
- Reason: found by the live sandbox 2026-12-03. The bot always asked Notion for the data source's default template; a data source without one answers `400 No default template is configured for this data source. Please specify a template_id or use type 'none'.` and no recurring task could be created. `_create_next_task` now retries once with `{"type": "none"}` when it sees that message. Creation errors also carry Notion's own message (`_error_text`), because a bare "400 Bad Request" says nothing.

**[Habit grace period, issue #10] A Habit rolls forward on the trigger Responsibilities use for auto-cancel.**
- Rule: overdue by the logical-day rule with Grace Period (blank = 0); then the existing roll-forward (user decision 2026-12-03: the Habit design stays as it is, only the trigger changes). It is tested in `tests/test_habit_grace.py`.
- A Habit lingering in its grace period is left untouched and does not cover the current period (same as a Responsibility, user rule 2026-12-03): a task is created for the current period. When the old one later rolls to the current period, two tasks may be open; that is accepted.
- User decision 2026-12-03: when the user changes a definition's Period, Cadence Type or N Cadence, a period can suddenly hold more open tasks than its quota (or several open tasks). The bot never cancels, archives or merges them; the user removes the extras. The bot only stops creating tasks for a period that already has its quota or an open task.
- Edge, unverified: a Habit with `Exactly N per period` whose Anchor Day passed inside the period is rolled with Occurrence # reset to 1; the governance Occurrence # correction pass is expected to renumber it.

**[Z16] Post-edit snapshot: `run_automations_on_page` stores the post-write page as `prev_page` for the next poll.**
- Reason: before this fix, the snapshot stored the pre-edit page state. On the next poll, the bot's own writes appeared as "user changes" and could trigger spurious re-runs of change-detection automations.
- Implementation: `update_page_properties` returns the updated page from the Notion API. This `post_edit_page` is stored as the snapshot entry, so the next poll's `prev_page` already reflects the bot's values. Bot-created pages (new recurring tasks) are returned via the `BOT_CREATED_PAGES_KEY` sentinel key in the automation's return dict, inserted into the snapshot immediately so the next poll has a valid `prev_page` for them.

**[Z17] `_period_dates` anchor-day bug: weekly anchor-day tasks were computing the wrong week on days past the anchor.**
- Root cause: an `elif not use_next and days_ahead < 0: days_ahead += 7` branch added 7 days when governance ran on a day after the anchor, pushing the target date into next week.
- Fix: removed the `elif` branch. `days_ahead` is now allowed to be negative for current-period lookups. The resulting `target_date` falls in the correct ISO week because negative offsets from Saturday still land in W20 (not W21).
- Impact: Occurrence # and period boundary detection now use the correct week for any governance run after the anchor day within the same week.

**[Z18] Period Key corruption: stale-check false-cancels from trailing whitespace in the stored `Period Key` field.**
- Root cause: Notion's rich-text editor sometimes appends a newline when a user closes a page. A stored value of `"2026-W19\n"` compared lexicographically as less than `"2026-W20"`, triggering the stale check and auto-cancelling an active task.
- Fix (part 1): the stale check now derives the task's period from `Due Date` (or `now()` if absent) instead of reading the stored `Period Key` field. A corrupted Period Key field cannot affect cancel decisions.
- Fix (part 2): all remaining reads of the stored `Period Key` field now call `.strip()` before comparison to guard against latent whitespace in any code path that still reads the field.

**[Z19] Period Key removed from all period-membership logic — derived from dates in memory.**
- Reason: the stored `Period Key (Recurring Task)` field was a repeated failure point. Users accidentally introduced trailing newlines (Z18); bot stamps could land on the wrong week (Z17); manual edits could corrupt it. Removing it from logic eliminates the entire class of field-corruption bugs.
- Rule: open tasks → period determined by `Due Date` (fallback: `now()`, meaning no-Due-Date open tasks always count as current period); closed tasks → period determined by `Closed Date` (backfilled from `last_edited_time` by `auto_closed_date` governance for any Complete task missing it).
- `Period Key (Recurring Task)` field is retained as a display-only label written by the bot for human readability in Notion. It is never read by bot logic for period comparisons anywhere in the codebase.
- Initialization gate changed from `period_key is None and instance_num is None` to just `instance_num is None` — removes the last read of the stored Period Key field from governance initialization.

**[Field rename] `Instance # (Recurring Task)` → `Occurrence # this Period (Recurring Task)`.**
- Reason: "Instance #" was ambiguous — it sounded like a global sequence number across all periods rather than a within-period count. "Occurrence # this Period" is self-documenting.
- Bot writes use the new field name. The old field name must be retired in the Notion database before deploying updated code (bot writes to a non-existent field fail silently).

**[Per-database automation config] Automations are enabled per-database via `[[databases]]` blocks in `config.toml` (replaces flat `database_ids` list).**
- Flags: `closed_date`, `reopen_count`, `first_value_fields`, `update_count_fields`. Absent = disabled (opt-in). `due_date_tracking = true` is a deprecated alias for `first_value_fields = ["Due Date"]` plus `update_count_fields = ["Due Date"]`; logs a one-time warning per database.
- Rationale: prevents batch-poisoning — if a flag's column doesn't exist, that flag is simply disabled rather than causing a 400 error that silently rejects the entire update batch (including writes to other columns like Closed Date).
- Implementation: `automations.py` holds `_db_configs: dict[str, dict]`. `register_db(db_id, cfg)` is called once per database at startup. Each automation reads `page["parent"]["database_id"]` to look up its flags — no signature changes to automation functions.
- Closed Date is required for recurring tasks to function. If absent from the task database schema, a CRITICAL error is logged at governance startup.

**[Optional task fields] `Period Key`, `Occurrence # this Period`, and `Period Target` are optional columns in the task database.**
- Users who do not want these columns in Notion can omit them. The bot will not crash and will not produce 400 API errors — writes to absent optional fields are silently skipped.
- Required fields (Status, Due Date, Recurring Series, etc.) are not filtered — a 400 on those still surfaces correctly.
- Implementation: on first governance or automation run, the bot queries the task database schema via `GET /v1/databases/{id}` and caches the property set for the session (`_task_db_properties`). `_filter_optional(props)` strips absent optional fields from every write payload. Schema is loaded once at startup; a restart is required to detect newly added columns.
- `OPTIONAL_TASK_FIELDS` constant in `recurring_tasks.py` defines the set. Adding a field to this set makes it optional without any other code changes.

**[RTD Series State] The `Active` checkbox on RTD pages is replaced by a `Status` field.**
- Bot logic checks `Status == "Active"` only. Group membership (To-do / In Progress / Done) is irrelevant to the bot — new statuses added in Notion are safe by default (ignored unless explicitly coded).
- Governance queries only Active RTDs via Notion API filter: `{"property": "Status", "status": {"equals": "Active"}}`.
- `auto_recurring_tasks` checks the fetched definition's Status value before creating a next task on close.
- Constants: `RTD_STATUS_FIELD = "Status"`, `RTD_ACTIVE_STATUS = "Active"` in `recurring_tasks.py`.
- No destructive action on open tasks when an RTD goes inactive — least-destructive-intervention principle. Open tasks remain; user closes them when ready.

**[RTD Monitoring / Z1] The RTD database is polled in the main loop; governance triggers only when an RTD is activated.**
- Problem: governance only ran at startup and the daily cron. A new RTD or an RTD toggled to Active mid-session got no task until the next governance pass.
- Fix: `_poll_rtd_for_changes()` runs each loop iteration (same interval as task DB polls). It triggers `run_governance()` only when an RTD's Status transitions to Active (including newly created RTDs already set to Active). Other field changes (Grace Period, N Cadence, Anchor Time, etc.) update the snapshot but do not trigger governance — they take effect at the next scheduled governance run.
- Rationale for trigger scope: field changes like Grace Period do not require an immediate governance run; triggering on every RTD edit caused spurious governance runs and race conditions where governance fired before Notion propagated the edit.
- After governance fires (whether from RTD activation or governance cron), the RTD snapshot is fully refreshed from the API. This ensures bot-written Bot Notes become the new baseline and do not re-trigger governance on the next poll.
- `rt_defs_id` is hoisted to function scope so the poll loop can access it regardless of whether recurring tasks were fully initialized.

**[Governance drift correction scope] Normal governance corrects Period Key, Occurrence #, and Period Target on all tasks in the current and future periods — not open tasks only.**
- Rationale: correcting only open tasks left closed tasks in the current period with stale fields after an RTD config change (e.g. Period changed from Daily to Weekly). The next governance pass now fixes all current+future tasks regardless of status.
- Occurrence # uses oldest-first sort (by Closed Date if set, else Due Date; no-date tasks last) starting at 1, incrementing only for non-cancelled tasks. Cancelled tasks share the slot number of the next non-cancelled task (same slot = failed attempt at that occurrence).
- Historical periods (period key < current period key) are not touched by normal governance. Use `--reconcile` to correct historical records.
- Tasks cancelled in the current governance pass are treated as cancelled for Occurrence # purposes (via the `cancelled_ids` set) even though `all_tasks` still shows them as open.
- `--reconcile` remains for force-writing all periods including history; normal governance is drift-only (writes only when value has changed).

**[week_start] The first day of the week is configurable via `week_start` in `config.toml` (global key).**
- Default: `"Sunday"` — matches Notion's default week view. Set to `"Monday"` for ISO/work-week convention. Accepts any full day name ("Sunday"–"Saturday").
- Global config key (not under `[recurring_tasks]`) — treated as a workspace-wide calendar preference, consistent with `day_start_hour`.
- Parsed in `daemon.py`, passed to `recurring_tasks.init(week_start_day)` as a 0–6 integer (0 = Monday, 6 = Sunday).
- `_week_start_day` module variable in `recurring_tasks.py`; affects `_week_start_date()` helper, `_period_key()`, `_period_dates()` (no-anchor span), `_period_start()`, and `_period_end()`.
- Period key format change: weekly period keys changed from ISO `"YYYY-Www"` to date-based `"W-YYYY-MM-DD"` (date of week-start day). Existing open recurring tasks with old-format period keys should have their `Period Key (Recurring Task)` field cleared before deploying, or the display value will show the old format until the next bot write.

---

### Rejected Features

Features that were investigated and will not be implemented. Kept here so the rationale is not re-litigated.

**[Rejected] "Create Next Task" trigger (button or number field on RTD)**
- A button or number field to trigger creation of N future-period tasks was considered as a lightweight alternative to full Lookahead.
- Rejected because: (a) implementation cost is nearly identical to full Lookahead; (b) a "Copy Task" button in the user's Notion template already achieves the same outcome — user copies task, sets future Due Date, bot initializes it; (c) number field has a race condition during polling; (d) creates setup complexity for non-technical users; (e) manual creation via the template workaround is more precise and already works.
- Workaround: create a task manually with a future Due Date; bot initializes Period Key, Occ#, and Period Target on the next poll (Q1-C).

**[Rejected] Clear Reminders on Close**
- The only effective mechanism (clearing the Due Date) is destructive — it destroys the date value and breaks `auto_closed_date`, `First Due Date`, and analytics data.
- Clearing the `reminder` sub-field via API does not remove the Inbox entry (user-tested).
- No Notion API endpoint exists for dismissing Inbox entries directly.
- Cross-device behavior is broken regardless: clearing on desktop/web does not clear the iPhone app notification.
- Workaround: "Archive All" button in the Inbox. Revisit only if Notion exposes an Inbox API.

**[Rejected Approach] Current Open Tasks Field**
- A bot-written Relation field on the RTD tracking all currently open tasks for the series.
- Rejected because: (a) bot logs already provide adequate visibility into which tasks the bot considers active; (b) requires 5 distinct governance behaviors plus Notion_API changes for Relation property writes — high complexity for a debug-visibility feature; (c) the two features it was intended to unblock (One-click Close, Deletion Detection) have better alternative designs that don't require this field.
- Alternatives: deletion detection can catch 404s when fetching task pages directly without a relation index on the RTD; One-click Close is better served by Siri Shortcuts (see PLANNED.md Companion section).

---

### Deferred & Undeveloped Ideas

Ideas raised but deliberately not pursued in the near term. Kept here to preserve context and prevent re-litigating the same decision.

**[Deferred] One-click Close Button**
- A Notion Button field on the RTD marking the current period's open task as Done in one tap.
- Deferred because: Notion has no native widget to display database rows with embedded action buttons outside of a full page view. The "Edit pages in relation" button action targets all linked pages, not just the current period's task — period filtering is not expressible in Notion Buttons. Siri Shortcuts (see PLANNED.md) cover the same need with better UX: voice-triggered, system-wide, works from lock screen and Apple Watch.
- Revisit only if Notion adds per-row button filtering or a widget API.

**[Undeveloped] Lookahead (Future Task Pre-creation)**
- Auto-create tasks for N future periods so they appear on the calendar in advance.
- Deferred: the manual workaround (create a task with a future Due Date → bot initializes it) already serves the need and is more precise. Revisit if manual creation becomes burdensome at scale.

**[Undeveloped] Specific Days (Recurring Tasks, multi-day per week)**
- One RTD creates tasks on specific weekdays (e.g., Tuesday AND Thursday club meetings).
- Currently handled by two RTDs (one per day), which is clean and keeps tracking streams separate. Implementing this would require governance to create N tasks per week — a significant change to the governance loop. Two-RTD workaround is the current recommendation.

**[Undeveloped] New Anchor Types (Recurring Tasks)**
- Apple Calendar-style rules: "First Monday of the month", "Last weekday of the month", "Second Tuesday".
- Depends on Extended Cadence landing first. Supporting ordinal weekday logic ("nth weekday within a period") would require a new anchor type field and additional calendar math.

---


**[Field tracking generalized] `auto_due_date_update_count` replaced by `auto_first_value` and `auto_update_count`.**
- `first_value_fields` and `update_count_fields` are list-typed config keys that replace the boolean `due_date_tracking`.
- Naming convention auto-associates source and target columns: `First [Field Name]` and `[Field Name] Update Count`. No explicit field mapping in config.
- Supported types: date, select, status, number, rich_text, url, email, phone_number. Checkbox, multi-select, relation, formula, rollup excluded.
- Date fields compare only the date portion for update count; time-only changes are ignored.
- Schema for the target database is fetched once per daemon run via `_get_db_schema()` in `automations.py` and cached. Missing target columns are skipped silently.
- `due_date_tracking = true` is a deprecated alias; it logs a one-time warning per database and maps to `first_value_fields = ["Due Date"]` plus `update_count_fields = ["Due Date"]`.
