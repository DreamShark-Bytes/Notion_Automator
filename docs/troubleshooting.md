# Troubleshooting

Start with the config row in Notion: its **Errors** and **Warnings** columns say what is wrong, each with a "Fix:" sentence, and the **Report** column shows when the program last ran. The daemon log has the detail: `notion_daemon.log` in the project folder (the last 3 rotated files are kept as `notion_daemon.log.1` to `.3`), or `journalctl -u notion-daemon -f` on Linux. A line written while a page's automations run carries the page, for example `[auto_closed_date] [page 42c326b7-...] - Compare groups ...`, and a line from the recurring-task governance pass carries the definition: `[_run_recurring_governance] [RTD definition 42c326b7-...] - ...`. Search the log for that ID to follow one page.

## Timeouts and dropped connections

Log lines such as these mean Notion did not answer in time (the read timeout is 30 seconds) or the connection was closed under the program:

```
Failed to query data source ...: HTTPSConnectionPool(host='api.notion.com', port=443): Read timed out. (read timeout=30)
Failed to query data source ...: ('Connection aborted.', ConnectionResetError(10054, 'An existing connection was forcibly closed by the remote host', ...))
Failed to poll RTD definitions ...
```

They are errors between this computer and Notion, not mistakes in your configuration. What the program does about them:

| What failed | What happens | What you do |
|---|---|---|
| A poll of a task data source | The next poll asks for the same time window again, so no edit is skipped. The config row shows a `[poll]` Error until a poll works. | Nothing, unless it keeps failing. |
| The poll of the recurring-task definitions | The same: it is asked for again at the next poll. | Nothing. |
| The daily governance pass (or a start-up or config-change pass) | The pass is run again after 5 minutes, up to 3 times. The log says `Governance pass incomplete: retry 1 of 3 in 5 minutes.` The config row shows a `[governance]` Error and does not stamp `Last verified time` until a pass is clean. | Nothing for a single failure. After 3 retries the log says `still incomplete ... waiting for the next governance trigger`: the next try is the next daily run, a config change, an RTD activation or a restart. |
| An automation or a write on one page | That page is run again at the next poll, up to 3 times, with the same earlier state, so the change that triggered it (a Status set to Done) is not lost. A `[poll]` Error names the page. | Nothing. After 3 failures the page is left until you edit it again; look at the Error text and the log for the cause. |
| A page's automations that already created a page before failing | That page is not run again (a retry could create the page twice). | Check the series for a missing or doubled task. |

If the failures are constant (many per hour), check the computer's network connection and whether Notion itself is having problems (status.notion.com).

## A recurring task was not created

1. Look at the config row: a `[governance]` Error such as `could not read the tasks ...` means the daily pass could not read Notion. Check the log around 03:00 (or your `day_start_hour`) for `Failed to fetch tasks for pair`.
2. If the log shows `retry 1 of 3`, wait: the pass is retried by itself. If it gave up, restart the daemon or set Config Version to now to run governance again.
3. If there is no Error: check that the definition's Status is `Active`, that `Period` and `Cadence Type` are set, and that the period's quota is not already used (a task is created for the next period once the current period has its tasks). The Warnings column names properties in your config that are not columns.

## A Habit or Responsibility changed on its own

- A **Responsibility** is auto-cancelled once the current logical day is more than `Grace Period (days)` after its due date's day. Check `Ignore Grace Period (Recurring Task)` on the task, or `Do Not Autoclose` on the definition, to stop it.
- A **Habit** is never cancelled. When it is overdue by the same rule it is rolled forward to the current period: the same task gets a new Due Date, `Occurrence #` 1, and its update counters are reset. A Grace Period above 0 on the definition lets it keep its old date for that many days first. See the README, "Grace Period on Habits".

## More open tasks than expected after changing a cadence

Changing a definition's `Period`, `Cadence Type` or `N Cadence` can leave a period with more open tasks than its quota. The bot never cancels or deletes them: close or delete the extras yourself. It creates no further task for a period that already has its quota or an open task.

## The daemon does not start

| Message | Cause and fix |
|---|---|
| `No Notion token: put token = "..." in config_secrets.toml` | Copy [`config_secrets_example.toml` (project folder)](../config_secrets_example.toml) to `config_secrets.toml` (same folder) and paste the integration token. |
| `Notion_API v... is below the required v1.4.0` | Run `pip install -r requirements.txt` in the project's virtual environment. |
| It stops and prints converted text | `config.toml` still has `[[databases]]` or `[recurring_tasks]`. Copy the printed text into the config row (or `config_automations.toml` without the Hub), then delete the old entries. See `docs/upgrade_steps.md`. |
| `Could not look up data source` / a data source ID warning | The ID in your config is wrong, or the integration is not shared with that database. Share it: open the database, `...` menu, **Connections**, add your integration. |

## The config row shows an Error

Each message names its source in square brackets, for example `[poll]`, `[governance]`, `[properties]`, `[config.toml]`. `docs/config_reference.md` lists every source and what it means. A broken edit never stops a config that was already running: fix the text, then set Config Version again.

## Still stuck

Collect the relevant lines of `notion_daemon.log` (only those, and no token), the config block involved, and the versions (`grep VERSION daemon.py`). Then open an issue with the Bug Report template.
