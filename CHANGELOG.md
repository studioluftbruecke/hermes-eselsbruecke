# Changelog

## 0.2.5

Update both halves: the plugin where Hermes runs and the one Hermes Desktop loads. On the
server, switch **Agent in <profile>** off and on under Capabilities → Plugins. If the page still behaves as
before, restart Hermes once.

- **Updates:** after an update, this one included, the page runs the plugin's new server code without a
  restart of Hermes.
- **Text diff:** comparing JSON or other repetitive text answers within seconds instead of holding a
  processor core for minutes. When texts are too large to compare, or the machine is too busy, the page says which.
- **Formatter:** JSON and YAML keep every number as written (`12345678901234.123456`, `1E5`). JSON with the
  same key twice, `NaN` or `Infinity` is refused with the reason instead of losing data. JSON to YAML puts
  quotes around texts like `NO`, `on` and `22:22`, which many YAML readers take for something else.
- **Alerts while Desktop is closed:** only you can switch this on, in the plugin's settings. Your agent is
  refused, because the switch starts a job that runs every minute and messages your chat apps.
- **Passwords:** the README and the agent's answer now say that a password made in a chat stays in the saved
  chat and is seen by your model provider. The page makes them on your computer.
- **Amounts:** an entry is billed by its exact time instead of hours rounded to 0.01, so 20 minutes at 90 € are
  30.00 € and not 29.70 €. The total on the page equals the sum of the CSV lines. The CSV `hours` column now has
  up to six decimals. Amounts of earlier weeks can differ by some cents from an invoice you made with an older
  version.
- **Rates:** a new hourly rate counts from today, or from the day you pick, and no longer reprices past weeks.
  A rate you already have counts for all entries before it. The page lists every rate of a client with its
  day, says from when a saved one counts, and can take one out. If you go back to an older version, it bills every
  week with the newest rate again, and it forgets the earlier rates of a client whose rate you save there. It also
  shows entries that a late click had shortened at their old length again.
- **Pomodoro with a client:** one that runs to its end is now in the time log, once, at the time its last work
  phase ended. Before, it was lost when you started the next one, or logged at the time you stopped it. After
  the end the page keeps "What did you finish?" with a "Finish" button. Runs that were lost before this version
  cannot be recovered. A pomodoro that had already ended when you updated is not logged by itself, because you
  may have entered its time by hand: the page shows it, and "Finish" logs it. A click that arrives late changes
  only the times of the entry. Your client, note and "billable" stay. A countdown, or a pomodoro without a
  client, never takes minutes from a client's pomodoro. Before you go back to an older version,
  press "Finish" on a pomodoro that has ended: stopping it there logs its time a second time.
- **Time log:** only one timer runs at a time, now also after an undo and after clicks that waited while
  Desktop could not reach Hermes. Such a click lands where it would have been online: a timer that started
  before another one ends where the other began, also when you had stopped it later by hand, so no hour is
  counted twice. When you ask the agent for a timer that began earlier and another timer has run since, it
  starts nothing and says what to do. An undo that would start a second timer is refused and says which timer runs; one that gives
  an entry its time back gives it only up to the start of the next timer. Times you typed yourself stay as
  you typed them, also when they overlap.
- **Calculator and the pad's `=` lines:** `1,200` is no longer read as 1.2. Beside a number that shows the
  decimal sign it counts as thousands (`1,200 + 3.50` is 1203.5, `1.200 € + 3,50 €` is 1203,50 €). On its
  own, `1,200` or `1.200 €` is refused with the two ways to write it. `2.125` stays a decimal, and the
  answer says so. Two or more groups (`1,200,000`, `1.200.000 €`) are thousands, a currency code can stand
  first (`CHF 1'200.50`), and `1 200 €` is refused with what to type.

## 0.2.4

Update both halves: the plugin where Hermes runs and the one Hermes Desktop loads.

- **Time log:** add manual entries on any date (for example, yesterday) using either a duration
  (`90`, `2h`, `1:30`) or start/end clock times; edit an existing entry's date, start/end times,
  duration, client, project and note in place (including moving entries to another day or week).
  The agent's `eselsbruecke_timelog` tool accepts `date` and `minutes` on both `add` and `edit`.
- **World clock:** the dashboard widget now shows all saved places (up to 12 plus home) in a
  compact scrollable list instead of stopping at 4, and the World clock page adds up/down buttons
  to reorder saved places.

## 0.2.3

- Release screenshots for the README and the catalog entry: the dashboard, a pomodoro running with
  its status-bar chip, the world clock, the time log and the settings page, rendered off-device
  against sample data. No behaviour change.

## 0.2.2

- Time-zone conversion returns the canonical spelling of a known zone on case-insensitive hosts,
  including `UTC` for `utc` and `Europe/Berlin` for `europe/berlin`. Unlisted zones still work.
- Toolbox previews now follow the same unattended-write boundary as applies and restores. A cron or
  one-shot run refuses before creating the preview file.

## 0.2.1

A review round on security and correctness before the catalog's next review. Update both halves: the plugin where Hermes runs and the one Hermes Desktop loads.

- A pad line whose calculation has no finite answer (`0 ^ -1 =`, a huge duration) shows as an error; the rest of the pad, its Markdown and `@pad:` keep working, also for such lines saved by 0.2.0. Markdown and `@pad:` now add the reason to a calculation without an answer (`1 / 0 = (no answer: division by zero)`); a note that only ends in `=` stays as written.
- The calculator computes with the same precision in every Hermes process.
- The time log refuses new entry ids that are not text of up to 64 characters, and rates that are not an amount from 0 to under 1,000,000,000. Entries 0.2.0 stored under a number or a longer id keep working (stop, edit, delete, and a new start stops them); a week-file line or rate 0.2.0 stored that cannot be read at all is skipped and counted instead of breaking the time log.
- A time-log start never replaces an existing entry (also from the agent with "Agent edits to time-log entries: never").
- One malformed op in Desktop's outbox is refused alone; the rest still land.
- Clearing an entry's end while another timer runs is refused, so only one timer runs.
- Time-log CSV cells that start with = + - @ get a leading ' so spreadsheets do not run them.
- During a break the timer draws one Unblockbrücke card per break, not one per page refresh.
- While the plugin is disabled in a profile, the alert job sends nothing (one notice the first time). It reads the profile's config the way Hermes does, managed scope (`/etc/hermes`) included. The README says how to remove the job.
- The alert ledger `alerts_sent.jsonl` keeps its newest 500 rows.
- Tool arguments of the wrong type, and dates or timestamps out of range, get a clear refusal instead of an internal error. Whole numbers sent as `3.0` and booleans sent as `1`/`0` still work as in 0.2.0.
- A regex test answers at most about 50,000 characters of match text (`clipped`, `truncated`).
- Desktop clicks that set up the alert job or make a kanban card run Hermes' own CLI for their profile (`hermes -p <profile> cron`, `hermes -p <profile> kanban create`) instead of importing Hermes' tool modules; the `-p` keeps the default profile's job in the default profile after `hermes profile use <other>`.
- When Hermes does not say whether a person is present in a turn, agent writes are refused everywhere, with one sentence saying so.
- A GitHub Actions job rebuilds the Desktop bundle, the vocabulary and the notices and fails when they differ from the committed files.
- README: install by the catalog name; disclosures for the regex worker, the vocabulary escape and the Hermes packages used.
- The status-bar chip is listed as "Eselsbrücke" in Desktop's right-click menu on the status bar, so it can be hidden there too. "Show in status bar" in the settings now removes the chip from the status bar instead of leaving an empty item, and brings it back when switched on; a change the agent makes shows within a minute or when the window gains focus.

## 0.2.0

Update both halves: the plugin where Hermes runs and the one Hermes Desktop loads. An existing
`toolbox.json` is carried over on first load.

- **Dashboard.** The page opens on a dashboard of the tools you pinned: world clock, open pad lines,
  pomodoro, time-log timer, UUID and colour as live widgets, the other tools as one-click tiles.
  "Edit" moves, removes and adds them. A paste field recognises JSON, a Unix timestamp, a colour,
  Base64, a cron line or a link and opens the matching tool with it.
- **World clock** replaces "Time zones". Search a city to add a place (no zone names to type), see
  each place's time, offset and working hours, move all rows with a slider, copy the result as one
  line. The agent takes city names too and answers "what time is it" for your saved places.
- **No presets.** Every tool is on by default; the first visit shows one card that names each tool
  with a switch.
- **Status-bar chip** is at most 60 px wide (an icon while idle, a ring and minutes while a pomodoro
  runs) and has a "Show in status bar" switch.
- **Today's pad:** the line menu is Desktop's own menu (solid, closes on Escape and on a click
  outside). Click a line to edit it.
- **Time log:** finished entries can be edited in place; a client's rate has a currency, and totals
  and the CSV carry it.
- **Settings page** rebuilt in sections with space between them; tool ids moved into tooltips.
- **Sidebar row:** "Eselsbrücke" sits first in the plugin block below Kanban (position 51). The
  settings page has a "Sidebar" section with a switch "Show in the sidebar" and a position; both
  are kept per Desktop. With the row hidden, the command palette's "Open Eselsbrücke" opens the page.
- What you typed into a tool survives a look at another tool (in memory only).
- The page and the settings say so when Desktop and the Hermes backend run different versions.
- The agent's `eselsbruecke_toolbox` gained `set_clock` and `set_pin` and lost `preset`.

## 0.1.1

- The cards plugin is spelled **Unblockbrücke** (pomodoro break note, docstrings). No behaviour change.
- The sidebar row, page header, beside-chat tab, settings page and status chip read **Eselsbrücke** instead of "Toolbox".

## 0.1.0

- First release: the toolbox with a switch per tool, today's pad, the self-running pomodoro, the time
  log, the formatter, the colour picker and eight small tools, all usable by the agent too.
