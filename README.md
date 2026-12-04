# GitHub Location Scraper

Discover public GitHub profiles by their declared location, then validate the
existing account-age, achievement, and matching Telegram criteria and save
qualified contacts to CSV. Every saved contact requires a Telegram username
matching the GitHub username. Discovered candidates stay internal and are never
exported as an unfiltered CSV. The interactive runner uses Ray to process several
unique locations concurrently.

## Setup

Python 3.10 or newer is required.

```bash
python -m pip install -r requirements.txt
copy .env.example .env
python check_env.py
```

Set `GITHUB_TOKEN` in `.env`. Authenticated requests have substantially higher
GitHub API quotas than anonymous requests.

## Interactive Ray runner

```bash
python gscraper.py
```

Region runs **replace existing CSV data by default**, using ten Ray profile
workers per location. No replacement argument is needed.
Select one location and choose **19 (Minneapolis, MN)** for the Minneapolis rerun.
This reuses `new_output/19_minneapolis_mn_1.csv` when that is the existing file.
It revalidates previously accepted and rejected accounts, stages results in an
internal SQLite journal, and replaces the CSV only after discovery and validation
complete. An interrupted or incomplete scan leaves the current CSV available;
rerun the same command to continue the staged work. After a completed replacement,
the next run starts a fresh check.

If Windows denies a progress JSON update (for example, `WinError 5` while
replacing `region_20.json`), the writer retries with a delay capped at 30 seconds.
Completed decisions and qualified contacts are already saved in SQLite before
the checkpoint advances. `Ctrl+C` stops the wait; rerunning the same location
resumes that journal. Failure summaries read the journal directly and distinguish
preserved contacts awaiting replacement from rows already published to CSV.
Keep `new_output/.scraper-state/` to retain unfinished work.

Replacement mode reuses all existing filenames, clears stale rows, and creates
no additional CSVs for an existing location. If results grow, the last existing
file can exceed 500 rows. If a file is locked, the writer waits for that file
instead of creating another. Empty results produce a header-only CSV.
The direct region CLI has the same default: `python github_scraper.py region 19`.

On Linux and macOS, an interactive run automatically opens or attaches to a
`tmux` session named `gscraper`. Detach without stopping the workers by pressing
`Ctrl-b`, then `d`, and reconnect later with:

```bash
tmux attach -t gscraper
```

Install `tmux` before the first run. To intentionally run in the current
terminal instead, use `GSCRAPER_NO_TMUX=1 python gscraper.py`. Windows runs in
the current terminal because native `tmux` is unavailable.

On startup the runner:

1. Asks how many locations to run.
2. Shows the full location list for the first selection.
3. Removes that selection before showing the next location list, and repeats.
4. Starts a Ray coordinator per selected location. It queries GitHub's location
   search total, then enumerates the matching accounts into an internal queue.
5. Starts ten Ray profile worker processes per location after discovery. The
   coordinator gives each idle worker one distinct account to check through
   the account-type, profile-age, achievement, and Telegram filters.
6. Writes location-named CSVs under `new_output/` and an independent resume-state
   file per location. Interrupted results stay in the internal staging journal
   until the replacement scan is complete.
7. Reports the saved contact count. Runs do not merge into `contacts.csv`.

Profile workers never write CSV files directly. Their region coordinator assigns
each GitHub account ID once (with case-insensitive links as a legacy fallback),
including when different search pages return renamed logins for the same ID.
It serializes and atomically replaces the region CSV.
An identity journal under `new_output/.scraper-state/` records each successful
validation after its contact is durable in the staging journal. Resume uses GitHub account IDs (or
profile links for legacy candidates), so changed search ordering cannot skip
profiles. Ray does not automatically replay failed worker tasks. Request failures
and work interrupted before its decision was saved remain retryable on the next
run; completed decisions from an unfinished scan are skipped. A new run after
completion rechecks all candidates. Independent runs targeting the same output are serialized
with a region run lock. If another process already owns that region, the new
worker waits without a timeout, reports the owner's last saved coverage every
30 seconds, and resumes from the journal when the lock is released. The active
worker continues scanning. `Ctrl+C` cancels the waiting run. A process exit also
releases its OS lock; the remaining `.lock` file does not mean it is busy, and
must not be deleted to bypass an active worker. Waiting workers do not modify
the active worker's CSVs, journal, or status.

Each region reuses its existing CSV filenames, for example:

```text
new_output/04_seattle_wa_1.csv
new_output/04_seattle_wa_2.csv
new_output/04_seattle_wa_3.csv
```

Existing numbered files are filled in order, with remaining contacts placed in
the last existing file. Unused files become header-only CSVs. A new location
starts with `<region>_1.csv`; no additional files are created as its results grow.
Existing unnumbered CSVs also keep their names. Locked files are retried with
backoff until they become writable or you press `Ctrl+C`.

Canada and the United Kingdom can be selected country-wide. Toronto, Vancouver,
Montreal, Ottawa, Calgary, London, Manchester, Edinburgh, Bristol, and Cambridge
are also available alongside the existing U.S. cities.

There is no application-level candidate limit. Each location continues until all
supported search partitions for its location have been enumerated and checked.
Configure the delay between profile checks in `.env` when needed:

```env
SCRAPE_DELAY_SECONDS=1.0
```

The delay is applied independently by each gate after its Telegram check, so
one region can have up to ten validation requests in flight. With multiple
selected regions, total validation concurrency is `region count × 10`.

Progress is resumable. An unfinished replacement with complete discovery resumes
its saved queue directly, checking only unresolved identities instead of searching
the entire location again. Incomplete unlimited discovery is refreshed, retaining
unfinished accounts from the saved queue and skipping identities already validated
for that replacement scan and filter policy. Explicitly capped test runs reuse
a pending queue. Earlier incremental validation history does not skip candidates
in a fresh replacement scan. `--no-resume` discards unfinished staging progress
and starts revalidation from the beginning. Existing CSVs remain available until
the replacement is complete.

The worker summary reports newly qualified contacts and rejection counts for
age, achievements, Telegram availability, and request errors. The contact rules
remain 6–20 completed years of account age, more than 3 achievements, and an
available Telegram username matching the GitHub username.
Telegram confirmation requires a profile card displaying that exact username;
generic contact landing pages and cards for other usernames are rejected.
Every 100 checks, the worker reports resolved/total profiles, pending profiles,
and saved contacts. The same counters are saved to
`new_output/.scraper-state/<region>.status.json`. A completed search alone does
not mark validation complete: the full queue must be resolved, with no pending
request errors. Candidate queues and counters never become contact CSV rows.

## CSV browser

```bash
python gscraper.py ui run
```

The launcher accepts the same arguments: `gscraper ui run` when the project is
on your PATH, `.\gscraper.bat ui run` in Windows PowerShell, or
`./gscraper ui run` on Linux/macOS after `install.sh`. The UI opens your browser
at `http://127.0.0.1:8765` and runs until you press `Ctrl+C`; it does not start
a scrape or require tmux. It opens `new_output/` by default. No additional
runtime dependencies are needed.

- Select a CSV from the left sidebar, including files in subdirectories. Use
  the menu button or Settings to hide/show the sidebar.
- Existing CSVs gain an `is_read` column when opened. New contacts start with
  `is_read=false`. Opening a web, Telegram, or email link marks that row read;
  Ctrl/Cmd-click, middle-click, keyboard activation, and opening the link's
  context menu also count. Check or uncheck the box to set it manually.
- Read changes save immediately to the selected CSV as `true`/`false`. Read
  status is per file. Scraper rewrites and merges preserve the destination
  file's saved flags, including manually unchecked rows. New rows imported
  by a merge retain their source flag. Extra CSV columns are preserved.
- Every row is available in one scrolling table without pagination. Rows stay
  on one line; long values are clipped with an ellipsis. Hover to see the full
  value, drag a header edge to resize, or enter widths in Settings. Focus a
  header edge and use the arrow keys to resize with the keyboard.
- Clicking a cell copies its full value, even when clipped. Clicking a link
  also opens it in a new tab. Copying cell text marks its row as read and saves
  `is_read=true` to the CSV. This includes click copying, automatic drag copying,
  and ordinary Ctrl+C / Cmd+C or context-menu copying of selected table text.
  Selecting text without copying does not change its read status.
  Settings can disable click copying or enable
  automatic copying of text selected by dragging. Dragging text does not open
  its link. Ordinary text selection and Ctrl+C / Cmd+C remain available.
- Settings, column widths, the selected file, and sidebar visibility persist
  in this browser. Edit `githubscraper/web/state.js` to change defaults; use
  **Restore defaults** in Settings to discard saved preference overrides.
- Use **Refresh CSV** to reload scraper output, and the sidebar refresh button
  to discover new files. A changed/reordered row is rejected on save until you
  refresh, so a stale view cannot mark a different row. A locked CSV reports an
  error without replacing its contents.

Choose another directory or port, or suppress automatic browser opening:

```bash
python gscraper.py ui run --directory data/output --port 8766 --no-browser
```

The server listens only on this machine. CSVs must be UTF-8 (with or without a
BOM), comma-separated, with unique headers and consistent row lengths.

## Direct CLI

```bash
python github_scraper.py list
python github_scraper.py region 21
python github_scraper.py scrape "United Kingdom"
```

`--max-results N` remains available only when you intentionally want a short
manual test run. Omitting it performs the unlimited run.

Custom searches save to `new_output/<location>.csv` (for example,
`scrape "Boston, MA"` uses `new_output/boston_ma.csv`). Region runs keep their
numbered location files. Both commands still accept an explicit `--output` path.

## Data locations

- `new_output/*_1.csv`, `*_2.csv`, ...: location-specific region contacts,
  reusing existing filenames; the last file can grow beyond 500 rows
- `new_output/<location>.csv`: custom location searches
- `new_output/.scraper-state/`: internal candidate queues, validation journals,
  and coverage status JSON; these contain runtime data and must not be committed
- `data/output/`: historical exports; new runs do not update `contacts.csv`
- `data/state/regions/*.json`: latest worker progress counters (not resume offsets)
- `data/logs/github_scraper.txt`: main-process runtime log
- `data/logs/regions/region_<id>.txt`: location coordinator logs
- `data/logs/regions/region-<id>-gate-<n>.txt`: Ray profile worker logs

## API behavior

The scraper only queries public endpoints and honors GitHub rate-limit responses,
including primary and secondary limits. Interrupted responses are retried with
backoff. Discovery covers all account creation dates, including recent accounts
and pre-2008 accounts. GitHub Search exposes at most 1,000 results per query;
crowded date ranges are divided down to seconds, with follower partitions as a
fallback. Timed-out search pages are retried, and missing/duplicate pages trigger
subdivision instead of silently reporting completion. Discovery checks its unique
account count against the unpartitioned query's total before and after enumeration.
A shortfall triggers one additional discovery pass; unresolved shortfalls,
partitions, and request failures prevent a region from being marked complete.
Profile lookups returning 404 are checked by the candidate's durable GitHub ID
when available, using GitHub's [user-by-ID endpoint](https://docs.github.com/en/rest/users/users#get-a-user-using-their-id).
Renamed accounts continue through validation with their current username. Accounts
still returning 404 are recorded as unavailable public profiles for this scan,
so stale search entries cannot block CSV publication indefinitely. Authentication,
server, and network failures remain retryable; a fresh scan rechecks unavailable
accounts too.
Coverage reports distinguish GitHub's search total, discovered accounts, resolved
accounts (saved or filtered), pending accounts, and saved contacts. These counts
are also written to the internal coverage status JSON. GitHub's search index can
change during a run; this is not a snapshot or a guarantee against index omissions.

City searches use one location qualifier: Dallas, TX becomes
`location:"Dallas"`. Multiple `location:` qualifiers combine as
alternatives on GitHub: adding `location:Texas` also finds profiles elsewhere
in Texas. The single city term includes users writing Dallas alone, Dallas TX,
or Dallas Texas. Country-wide searches keep the country term. This matches a
GitHub web user search without `type:user`, so both personal and organization
accounts are enumerated. Organizations are counted and explicitly rejected by
the account-type filter; they cannot become personal Telegram contacts. For
example, a web count near 12.8k can include about 600 organizations beyond about
12.2k personal accounts. Locations are
self-reported text; the API does not establish physical residence, distinguish
every same-named city, infer missing locations, or expose private profiles.
"Complete" means the supported public search partitions were exhausted, not
that every person living in a place has been found. See GitHub's documentation
on [user search](https://docs.github.com/en/search-github/searching-on-github/searching-users)
and [search limits and incomplete results](https://docs.github.com/en/rest/search/search).

## Tests

```bash
python -m pytest -q
```

`tests/test_search.py` is a live smoke script and requires `GITHUB_TOKEN` when
run directly.

Optional UI browser checks use temporary CSVs and block external navigation.
Install Playwright (`python -m pip install playwright`) and Chromium
(`python -m playwright install chromium`); Windows checks use installed Edge.
Then run `GSCRAPER_BROWSER_TESTS=1 python -m pytest -q` on Linux/macOS, or:

```powershell
$env:GSCRAPER_BROWSER_TESTS = "1"
python -m pytest -q
```
