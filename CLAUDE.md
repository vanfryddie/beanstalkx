# LDIS — Learning & Development Intelligence Systems

A Flask console for Amazon's EU12 fulfillment-centre network, built around
site SCN2. It tracks training compliance, cross-training coverage, indirect
roles, floor staffing and ambassador programmes for a site's management
chain (AM → OM → SOM), on data uploaded as CSV/XLSX exports.

Three files hold nearly all of it: `application.py` (~8k lines, routes and
view-building), `db.py` (~10.5k lines, schema and every query), and
`static/style.css` (~5k lines). 46 Jinja templates. There is no build step
and no front-end framework.

## Running it

```bash
python3 application.py                   # dev server, SQLite under data/
python3 perf/run_all.py                  # seed, then every suite, on SQLite
DATABASE_URL=postgresql:///scratch python3 perf/run_all.py    # same, on Postgres
python3 perf/test_<name>.py              # one suite
```

`perf/run_all.py` seeds first on purpose: several suites compare counts
against the seed, so running one against a database a previous pass has
already written to fails for reasons that have nothing to do with the code.

Production is Elastic Beanstalk behind an ALB doing OIDC.
- `oidc_auth.py` verifies the ALB-injected claims, and with `LDIS_ALB_ARN`
  set, that this site's ALB signed them. Every ALB in a region signs with
  the same key, so the signature alone proves nothing about whose ALB it
  was.
- In production (`RDS_HOSTNAME`, `LDIS_ENV=production` or `LDIS_ALB_ARN`)
  the manual login is off, and old manual sessions are cleared.
  `LDIS_ALLOW_MANUAL_LOGIN=1` reopens it deliberately.
- Sessions are signed with `SECRET_KEY`, else a key derived from the
  database password. The development default is never used there.
- Admins see a banner for any of these left unset.
- Switching site needs a role there (`_may_use_site`).
- `perf/test_security.py` covers all of it, each case in its own process.

## The two engines

SQLite locally, PostgreSQL (RDS) in production, switched on `DATABASE_URL`
or `RDS_HOSTNAME` — `db.USE_POSTGRES` is the flag. `PGConnection` /
`PGCursor` wrap psycopg2 so the ~120 call sites written against sqlite3's
API work unchanged: they translate `?` → `%s`, append `RETURNING id` for
the tables in `_TABLES_WITH_ID_PK`, and force autocommit.

**Anything you touch in `get_db()`, `get_global_db()` or the connection
pool needs reasoning about a real pooled Postgres connection, not just
what SQLite does — say so explicitly in your explanation.** Pooled
connections are reused across requests and sites, which is why
`search_path` is re-set on every checkout rather than once.

Hazards that have each cost a production incident or a long debugging
session:

- **Never put a `--` comment inside a script passed to `executescript`.**
  The compatibility layer splits on `;`, so a comment containing one is
  torn in half.
- **A literal `%` in SQL is psycopg2's placeholder marker.** `LIKE 'x%'`
  inline raises `IndexError: tuple index out of range`; bind the pattern
  as a parameter instead — `LIKE ?` with `("x%",)`.
- **Postgres accepts a `search_path` naming a schema that does not
  exist** and silently resolves to the next entry. That is why `init_db()`
  creates a site's schema under the advisory lock before creating tables:
  without it every non-default site read and wrote the default site's data.
- **A new column goes in the migration list** in `init_db()`
  (`[("table", "column", "TYPE"), ...]`), not only in the `CREATE TABLE`,
  or existing deployments never get it.
- **A new table with an `id` primary key goes in `_TABLES_WITH_ID_PK`**,
  or `lastrowid` is wrong on Postgres. Tables with natural keys must not.

## Multi-site

A site is a separate database: its own file on SQLite, its own schema on
Postgres. `set_current_site()` / `get_current_site()` drive it per request
(`establish_site`, a `before_request`). A site must be **registered** via
`create_site()` to be switchable — a request resolves its site from the
registry and silently falls back to the default for anything it does not
find there, so an unregistered scratch site sends writes at the real one.

**Anything that loops across sites — Regional Overview does — must restore
the original site in a `finally`, even if one site's computation raises.**

## Performance

Pages were slow from round trips, not slow SQL: the overview issued 736
statements. Two mechanisms fixed it, and new code should use them rather
than reintroducing per-row queries.

- `request_memoize` caches a read-only lookup for one request, keyed by
  site plus arguments. Only for slowly-changing org/profile data that
  callers do not mutate. `_memo_key()` normalises list/set/dict arguments —
  without it, calls with list arguments silently miss the cache.
- `bulk_read_after(name, loader, threshold=None)` answers the first N calls
  with a targeted query and reads the whole table after. `BULK_READ_AFTER`
  is read at call time so a test can force either path.

**Every bulk read is tested against its targeted equivalent**, with
`db.BULK_READ_AFTER` forced to 10⁹ and to 0, so both paths provably agree.
Keep that discipline — see `perf/test_bulk_reads.py` and
`perf/test_scorecard_equiv.py`.

Request-scoped connection reuse (`begin_request_scope` /
`end_request_scope`) makes `close()` a no-op inside a request so a page
that calls a hundred helpers opens one connection.

**The web workers are threaded** (Procfile: 2 gthread workers × 8
threads, recycled every ~2,000 requests). Three sync workers were all
held by requests waiting on the model, the load balancer's health check
went unanswered, and the instance was marked unhealthy and replaced; a
prepared-data cache of seven ~120 MB entries per worker ran the 2 GB
instance out of memory (3 Dec, 502s). So:
- Shared state must be thread-safe. The site and the request scope are
  per-thread already; `_XT_PREP_CACHE` is a locked LRU of
  `XT_PREP_CACHE_SIZE` (3); `_shift_code_index` swaps one tuple. A new
  module-level cache needs the same care.
- The Postgres pool is `PG_POOL_MAX` (16) per process: each thread
  holds one connection for its whole request, a request waiting on the
  model included, and the pool refuses rather than waits.
- `perf/test_request_scope.py` runs eight threads through the model tab
  and races the shift index.

**No request may run past sixty seconds.** The load balancer and nginx
both give up there, whatever gunicorn's 120 allows; the work is cut off
half done (1 Dec: the AI round, and the rename save).
- Write in sets, not rows: `_rename_rows` is three statements per table,
  `_insert_rows` a few hundred rows an INSERT. Row-by-row renaming was
  112,000 round trips for one busy process.
- `/model/standards-predict` sends one round of calls inside
  `XT_PREDICT_BUDGET` (45 s), drops what is late, halves the next batch,
  and the page asks again (`retry`). Its threads call the model only:
  the site is per-thread, so they never touch the database.
- A rename does not re-derive FCLM history: it renames the stored rows
  and the mappings, and rebuilds trained status.

## Uploads

Every ingestion function reads headers through `_ci_row()` — **CSV column
lookups are case-insensitive**, because the source exports do not agree on
casing across sheets.

The `tracked_items` imports treat a file as a **snapshot of the population
it covers**, not a list of changes. They prune rows the file no longer
contains, bounded three ways: rows whose `source` is `'manual'` are left
alone (NULL counts as import-owned, since every row written before the
column existed came from an import); only the FCs the file actually covers
are pruned; and an import that would remove more than `PRUNE_SHARE_LIMIT`
of a section above `PRUNE_FLOOR` rows is treated as the wrong file, loaded
without pruning, and says so. Every removal is reported in the upload's own
message — this is the only place the app deletes data on its own, and it is
never silent. **Anything that deletes `tracked_items` goes through `_release_items`
first.** Escalation tickets and record escalations reference those rows,
and both engines enforce the reference. A safety upload once failed on
Postgres because the prune hit a ticketed record. Ticket records are
copied onto the ticket and detached (`snap_*`, `removed_at`); record
escalations on rows that left are closed with them, and counted in the
message.

`xt_hours` and the IR tables are full-replace instead. **`xt_hours` has
one writer: `rebuild_hours_from_fclm`.** The LDMT Hours on Function
upload was removed. Every page that reads trained status, proficiency,
hours on a process or home department, ambassador readiness included,
therefore reads FCLM. Do not add another way to write it. `org_map` is a
deliberately accumulating lookup that nothing clears, so it must never be
used to answer "is this person still here" — `logins_in_current_data()`
reads only the tables an upload replaces or prunes.

**Shift codes read the SSPOT calendar** (`sspot_shift_patterns`). SSPOT
schedules cohorts (`D58F81ZO-IB`, `-OB`, `-IC`); everything else carries
the base code. Nothing read the calendar for the Shifts page, so a site
with a full export showed every code unconfigured (1 Dec).
- Inside the calendar's dates, a code works a date when any side does
  (as the replay reads it), for that day's hours.
- Beyond them, its typical week: as many days as it averaged over whole
  weeks, on the weekdays it worked most, labelled `sspot_typical`.
- No rotation is inferred: most codes' weeks repeat in no cycle fourteen
  weeks can confirm.
- Times set by hand on a code win over SSPOT for that code.
- Calendar-only codes nobody is on are kept for shift lengths (`virtual`)
  but left off the page.
- SSPOT schedules operations only. With a calendar loaded, a code it does
  not list and nobody set by hand is another function's (RME, IT, HR,
  management), shown with the roster's job titles and left out of the
  coverage figure and its warnings, not a gap.
- Break columns, where an export has them, are read by shape
  (`_sspot_breaks`: a start and an end, or a length). `hours` is the span
  less unpaid breaks, `gross_hours` the span. A column calling itself
  paid stays in. The exports seen so far have none, and the page says
  their hours still include breaks.

## Cross-training standards evaluation

The Cross Learning Model tab leads with a replay of past shifts against
every cross-training standard (`xt_planning.py`: pure arithmetic, no
Flask, no database). It reads five inputs: roster, Hours on Function, the
SSPOT shift calendar, process day (`process_volume`) and associate day.
`db.load_planning_data()` feeds it a site's tables; `xt_planning.sample_data()`
feeds it an invented site for the **Sample data** toggle.

- **Sample people are invented** (`smp00001`…). A performance figure must
  never be attached to a real login, even as a demonstration.
- **Home department comes from Hours on Function**, not the roster: the
  roster's Department ID is a cost centre spanning several departments.
- **The AI recommends; the replay checks.** Where Bedrock is configured,
  the recommendation the page leads with (grid line, blue overview target,
  Why panel, evidence page) is the model's. The replay's verdict sits under
  it as the check; a refused pick, or none yet, leaves the replay's in
  front and says so. Predictions are stored (`xt_ai_predictions`, keyed by
  basis/window/site-or-sample and standard, with a hash of the evidence),
  re-asked only when that hash moves, 16 standards a call, three calls at
  once. The page calls `/model/standards-predict` while any are pending
  and reloads once.
  `/model/standards-predict` asks the language model for its own action,
  target and source per standard. It gets the coverage curves, every
  allowed alternative with its trained-now count, the seasons, training
  hours, forecast and feedback. `xt_planning.check_prediction()` then:
  - refuses picks that break a staffing policy or name a department that
    cannot lend;
  - re-runs the replay on what is left (`evaluate_cell(..., explore=False)`)
    and shows that coverage and those training hours, never the model's;
  - flags picks below the bar.

  Reasoning goes through `_clm_vet_reasons()` like every generated
  sentence.
- **Why a shift missed is part of the verdict** (`shift_diagnosis`). Each
  replayed shift's shortfall is split exactly into units missing for want
  of hours (people) and units lost to rate (hours worked under plan). The
  bigger loser of the two groups, veterans or cross-trainees, is the
  driver, at their usual rate or below it.
  - Where half or more of the misses were rate, an increase becomes
    `fix_rate`: target kept, and the cost of buying headcount for a rate
    gap stated.
  - Scenarios check this against the past window.
- **Too few shifts keep the target** (`min_shifts`, default 8), with the
  move the replay would have made stated. No data keeps it too.
- **Shared spare** (`_shared_contention`). Standards drawing on one
  department the same day can ask for more than it has spare. That is
  shared pro rata, or in the order a manager gave, as `shared_coverage`.
  A standard that covers alone but falls below the bar shared gets the
  verdict `conflict` (`_donor_check`). The target is kept, with the
  cheapest other source named; which standard gives way is the
  lending-priority question. A replayed shift is keyed by its date and
  the past day it was played against (`as_on`): a scenario plays each
  date several times, and keyed by date alone a standard contended with
  itself.
- **"% of plan" counts only planned work** (`labour_mix`). Units from
  hours with no plan once went into the numerator and nothing into the
  denominator. `plan_cover` says what share of the hours the percentage
  rests on.
- **A date outside the loaded schedule is unknown**, not a day off
  (`Prepared.calendar_span`). Cohorts stay collapsed to their base code on
  purpose: the roster carries only the base pattern.
- **Speed**: `Prepared` indexes each person's home key, presence by
  department and work by process once. The replay had normalised names
  nine million times on a cold load. The forecast table and labour mix
  are kept with the prepared data, and the paths are built once per
  request.
- **Standards are a share of headcount** (`pct` × the sources'
  headcount on the shift, `_xt_shift_counts`). Paths carry `pct` and
  `headcount`; a recommendation on a cell resting on one such path is
  also given as the whole percentage that reaches it (`pct_for`, rounded
  up), in the grid, the evidence and the AI's labels. The model is told
  the share. Internal targets are counts and stay counts.
- **Rates are judged against the veterans, not the plan** (3 Dec, the
  site's standard). Cross-trainees at 90% of the veterans' rate on the
  same work are good, 80% the minimum (`XT_RATE_GOOD` / `XT_RATE_MIN`,
  shared by the replay and the workspace).
  - A shift missed when its planned volume was not done, never for
    running under plan rate.
  - `shift_diagnosis` counts units lost to rate against the veterans'
    usual pace (cross-trainees against 80% of it), so veterans steady
    under a stale plan read as hours, not rate.
  - The workspace (`xt_targets`) sizes demand at the home team's actual
    pace with room for cross-trainees at the minimum.
  - Donors' own work is converted at their measured rate before the plan
    (`xt_labour._spare`, `_replay_days`).
  - The plan is reported as context everywhere and used only where
    nothing is measured.
- **The workspace's decisions** (`xt_targets.TargetReview`):
  - No change inside 10% of the target, rounded down: 35 → 36 had been
    proposed.
  - An increase that needs nobody trained says so.
  - A small roster/Standards difference (within 10%) is a note, not a
    hold.
  - A plain-language `summary` leads the panel.
  - **Switches** (`_switch_candidates`) are offered only between
    departments on the same side as the current source
    (`_xt_department_sides`, read from the standards' inbound/outbound
    groups). They are compared on rate against the home team, the
    target needed, people already qualified, training hours and spare
    shifts. A switch leads only where the current source is under the
    minimum or cannot cover the work.
  - LDOC's brief says the same.
- **The model is called LDOC on every page**, never by the model's own
  name (2 Dec, the site's call): "Get LDOC's recommendation", "Review
  with LDOC". Pages that say "the AI" generically still do.
- **Modules added on 2 Dec** (`xt_labour`, `xt_targets`, `xt_processes`):
  the target workspace and review screens, path-level replay of
  configured standards, and the SM family rolled up as Pack Singles for
  reporting. `perf/test_xt_labour.py` and `perf/test_xt_targets.py`
  cover them.
- **A standard may name its process's own department** ("Chutings into
  AFE - Induct"). Those people are veterans and lend nothing, but they
  are who it counts: `trained_now` includes them, and a standard whose
  only source is the home team is a `home_standard`, kept, with the
  people still to train costed. Dropped as a source, it once showed
  nobody trained and was told to remove itself.
- **Hours first** (11 Dec, the site's fundamental logic; rate is not in
  it). `xt_planning.hours_cover` leads the workspace's verdict; the
  rate-based review stays in the evidence (`rate_summary`) and a missing
  UPH no longer holds a path.
  - A process's need is the hours booked on it, scaled up where its
    planned volume was not done (machine-capped shifts already count as
    done).
  - Veterans go first: the home team's available hours (SSPOT rostered
    less absence, else the hours they booked). The gap is the department's
    need past them, split over its processes by need.
  - Cross-trainees cover the gap up to `ct_max_share` of the process's
    hours (Configuration, default 25%, `CT_MAX_SHARE`), and no more than
    the sources spare on an average shift (available less their own need;
    a lending rule leaves nothing). The rest is hires.
  - Sized on a busy shift (90th percentile) over the sources' presence.
    Inside the band it is keep. Cross-trainee hours booked while veterans
    had hours unused are `avoidable_xt_hours`.
  - With weekly plans uploaded, the plan's next ten weeks scale the same
    weekday's history by the side's planned Assignments, against the
    window's own planned days or else this week's plan. That figure leads
    where it has a week of days, with history beside it.
  - Standards into one process and shift share one gap (`shared_cover`):
    sized once on all their sources, split by what each can spare. A home
    standard has nothing to lend and keeps its own review.
  - The season rules hold: inside a protected season a decrease goes no
    lower than the people trained now; before one, the pool is held.
  - LDOC gets it as the evidence's `hours` (consult) and each item's
    `hours` (predict), and `LABOUR_STRATEGY` states the logic.
- **Vet / CT share** (11 Dec): qualifications only. The home team's
  trained people against those trained from the sources, small in the
  corner of each Cross-Training Standards card (`_xt_shift_counts`,
  `home=`) and on each workspace cell and panel (`_xt_qualification_mix`).
- **Labour balance** (3 Dec, a senior's strategy, `LABOUR_STRATEGY`):
  keep every department's veteran share high and let the rate follow
  from it; the rate is the result, not the requirement. A team whose
  volume swings 50% between its busiest and quietest shift can lend
  about half its people on the quiet ones, with SSPOT saying who was
  rostered. Cross-training covers busy shifts from other teams' quiet
  ones, and no more.
  - `xt_planning.labour_balance` gives each (department, shift) owning a
    process: units low/high, swing, weekdays, people needed at the
    veterans' pace, people rostered less absence, spare on quiet shifts
    (tenth), short on busy ones, veteran share.
  - `balance_for_cell` / `balance_lines` put it on each verdict's
    evidence and the workspace's. `pool_for_busy_days` is the busy-shift
    shortfall over the sources' availability; a target above it plus the
    band is `overcapacity`.
  - `check_prediction` flags (does not refuse) an AI increase above that
    pool.
  - The strategy text goes into every LDOC prompt, and `labour_balance`
    into the predict payload.
  - The table (`_xt_balance.html`) sits under the target workspace, the
    page the model tab opens on, as well as in the standards view.
- **Questions can be asked back** ("Ask about this", no reload, outside
  the one Save). `rate_breakdown` shows the owner and how it was decided
  (`Prepared.owner_how`), cross-trainees by home department, and the
  people with their Management Area; `department_xt_index` each
  department's cross-trainees against veterans everywhere they work. A
  typed question goes to the site's own model (Bedrock, in its own AWS
  account) with that evidence and every person who worked the process
  (login, name, area, hours, units, rate; the 400 with most hours), so
  "who are the five from Ship Dock?" can be answered. Its sentences are
  vetted; the people it names are shown with LDIS's figures, never its
  own, and a login not in the evidence is ignored. The tables come back
  with each answer: an answer once quoted data that had moved since the
  tables were loaded. Sample data never reaches this: it asks nothing.
- **Questions** (`_xt_questions`, Configuration sub-tab) cover:
  - a missing owner, a policy matching nothing, contended spare, a large
    cross-trainee rate gap, a thin standard, other seasons.

  Answers live in `xt_answers`. Some are applied (`xt_process_owners`,
  `xt_lend_priority`, the policy and season text), and all go to the
  model as `site_answers`. Off on Sample data.
- **The sample must not depend on the hash seed.** It drew crews from a
  set, and two web workers showed different "sample" verdicts.
  `test_xt_planning.py` generates it under three seeds.
- **A standard's process may be called something else in FCLM.** With no
  volume on any shift the replay cannot judge it; one "name" question per
  process links it (`xt_process_aliases`, applied in `evaluate` and
  `_xt_cell_key`), instead of a "does it run?" question per shift.
- **Configuration is one form** (`xt_config_save_all`): answers, settings,
  policy rows, notes, forget/remove ticks, one save and one reload. A bad
  field is named and skipped; the rest save. Do not add a form of its own
  inside it.
- The model tab has two sub-tabs (`mview`: standards / config). `mview` is
  `VIEW_MEMORY_EPHEMERAL`: remembered as a sticky filter, it sent every
  later link to the tab back to Configuration.
- The standards path overview (`_xt_path_overview`) mirrors the Standards
  tab's paths with the recommendation in blue. It links to
  `/model/standard?cell=…`: the full argument, curve, every shift,
  alternatives and context.
- The data contract for sites is `LDIS_Day_Plan_Data_Spec.md`; templates
  are in `data_templates/` and downloadable from the Data Upload tab.

## FCLM daily sync

`static/floor_provider.user.js` (the LDIS Floor Sync userscript) also
reads yesterday's Function Rollup, Process Path Rollup and Employee
Roster in a manager's browser and posts them to `/fclm/sync/*`; the
server (`db.record_fclm_day`, `db.record_fclm_roster`) attributes and
stores them as associate day, process day and roster. The server never
holds a Midway session.

- **The live Function Rollup has a three-row header.** `gridIndex()`
  places every header cell honouring rowspan and colspan; the older
  two-row `headerIndex()` found no paid hours at all on the real report.
  Function names are in each table's `<caption>`.
- **Fixtures are cut from real reports with invented people**
  (`perf/fixtures/fclm_*.html`). Never commit a saved FCLM page as is.
- The test harness lifts top-level `var` constants line by line: keep
  each on one line.
- **The script's @match is `/*`.** It once matched only `/overview*` and
  the cross-training pages, so it never loaded beside its own Sync now
  button on L&D Settings. A test that injects the script by hand cannot
  see that; `test_fclm_sync.py` checks the served @match lines against
  the pages the sync is used from.
- **A process is a set of FCLM streams** (`fclm_streams`: process path id +
  function id → LDIS process; seeded from the site's labour-tool mapping,
  `data_templates/fclm_streams_default.csv`; edited on Data Upload, or
  replaced by a pasted CSV or the tool's SQL).
  - The name alone is not enough: "Scan Packages" is OBPS under one path
    and VRET packing under another.
  - **The stream map alone attributes hours** (`_fclm_process_for`): by
    path and function id, else by path and function name (rows read
    before the reader sent ids store the name in the id's place). Two
    older name-only maps stood behind it and still carried names like
    "Stow Each Nike", so rows the map missed by id went to processes no
    standard used and people looked untrained (2 Dec). A row with no path
    matches on a function name that means one process across the map. A
    name the map gives two processes matches neither.
  - **An unmapped stream is counted nowhere** (2 Dec, the site's call):
    not in associate day, process day or week, so in no page and not in
    trained status. Its rows stay in `fclm_stream_rows`; mapping it later
    brings its history in. The stream table lists every stream FCLM has
    given (`fclm_unmapped_streams`, all history), unmapped ones with an
    empty process; one left empty is skipped on save, one given a process
    is mapped — by its function name where it was read without an id.
    The table has a search box per column and a mapped / not mapped
    filter; hidden rows are still in the form, so a save keeps the map.
  - The sync reads every path the map names (`fclm_read_processes`). The
    built-in list had none of the Ship Dock paths, so those standards
    showed no volume.
  - Raw rows are kept per stream (`fclm_stream_rows`, `fclm_ppr_raw`).
    Associate day, process day and associate week are derived from them
    (`_derive_fclm_day` / `_derive_fclm_week`). A map change is applied to
    stored history by `reapply_fclm_streams`, without reading FCLM again.
  - **Process names are the SQL's `short_job_name`, exactly** (the site
    asked for a 100% match, 1 Dec). The map carries the job as the
    process. `adopt_sql_process_names` (once per site) renames every
    stored name that is exactly one job everywhere it is stored
    (`rename_processes`). That covers standards, internal targets,
    ambassador processes, training costs, policies, scenarios, feedback,
    stored volume and owner answers. A name that is several jobs (Pack
    Singles is four) or none waits for a manager's choice
    (`/fclm/rename`, one save). Its section on Data Upload was removed
    at the site's request (2 Dec); the route and `sql_rename_status`
    remain, and the streams card reads its background progress from the
    latter.
  - **Several streams make one process through the stream table alone**:
    give them the same "Counts as process" and their hours and units are
    summed under it (Pack Singles = SM MIX, SP - SM1, SP - SM2). Such a
    name is as valid as a job's (`process_names_allowed`). A separate
    process-groups form said the same thing a second way and was removed
    at the site's request (2 Dec); its stored setting is read by nothing.
    Saving the map re-attributes history in the background
    (`reapply_fclm_streams_async`): a season took about twenty seconds
    locally, too close to the minute on RDS. The thread sets its own site
    and uses pooled connections outside any request scope; a save during
    a run queues one more; `reapply_state` shows running / done / failed /
    interrupted on the streams card.
  - `suggest_sql_job` renames on its own only when certain. A name that
    is only the end of a job's name ("Pack" ends "VRET - Pack") counts
    only if no other job or function uses the word. Do not loosen it: a
    wrong rename is applied everywhere.
- **A read never shrinks what is stored** (`_replace_read_paths`). A read
  where paths failed replaces only the paths it read; a whole day read
  again stays whole. An empty read leaves the stored day or week as it
  was and is logged "empty", not "complete".
- **Trained status is never lowered on history not yet read.** A
  downgrade waits until the window that would prove it (60/90/180 days)
  is covered (`_held_status`); upgrades apply at once. The sync card
  counts the held ones.
- **FCLM keeps intraday detail for about five weeks.** Older days asked
  for as an intraday window came back empty, were logged "empty" and were
  read again every run, so history stopped at 26 October. Days past
  `fclm_intraday_horizon()` (30 by default, lowered by an empty intraday
  read) are planned with `span: "day"` and read with `spanType=Day`. A
  report whose header says it is a Day for another date is refused
  (`wrong_span`). An empty answer never deletes what an earlier read stored.
- Trained status is **derived from FCLM only** (`db.rebuild_hours_from_fclm`):
  the proficiency formula over 60/90/180-day hours, written in the LDMT
  layout and loaded through `ingest_xt_hours_csv`.
  - It is rebuilt whenever the FCLM data moves (`_fclm_data_mark`), after
    day, week and roster syncs.
  - It once waited for 180 days of history, during which every page read a
    stale LDMT file and looked frozen. Do not bring that wait back.
  - Insights keeps one census a day of it.
- **Scenarios** (`xt_planning.scenario_days`) are judged by the same
  rules as the replay, on future days played against past same weekdays.
  The forecast is a small graded model, not an LLM.

## Context the replay respects

Configured on the model tab's Configuration sub-tab, parsed by
`xt_planning.parse_policies` / `parse_seasons`. A setting never saved
uses `DEFAULT_POLICIES` / `DEFAULT_SEASONS`; an empty saved value means
cleared and must stay cleared.

- **Staffing policies**: `SP - Auto SLAM = Pack Singles`,
  `AFE - Rebin = Chutings`, `AFE - Induct = Chutings` (process names are
  the SQL's jobs; departments keep FCLM's area names, and AFE is Chutings),
  `dept:Ship Dock = home`. They are shown to everyone on the model tab
  (`_xt_policies.html`) and edited there by rule or as text
  (`/model/policies`). A forbidden source contributes nobody, the
  alternatives and the day plan's lenders are limited to allowed
  departments, and a home-only process gets `home_only`. That verdict
  means remove the standard; when the home team is short it also gives a
  hire figure, never a training target. Policy names that match nothing
  in the data are listed under the form.
- **Seasons**: Peak `11-20 to 01-03 protect`. Judged inside a season,
  the replay uses only that season's days; outside, it leaves season days
  out. With under a week of such dates it mixes and says so. Within
  `protect_weeks` (8) of a protected season, a `decrease` becomes
  `hold`: a pool cut before peak costs every head its training to
  rebuild.
  - **Inside the season, judged on its own shifts, the season is the
    test** (10 Dec: SCN2 shipped peak at full capacity with SNS 14
    trained against 30, and every target stayed, held). A decrease
    stands, to no fewer than the people trained now (`season_proven`);
    that untrains nobody and stops training for a gap that cost
    nothing. The workspace applies the same rule.
  - Peak shifts that mostly missed plan read as too few people, but the
    building, CPT or volume that never arrived caps them as often.
    Nothing LDIS holds tells those apart, so the cell carries
    `data_needed` (capacity per process and shift, or the capped days),
    shown in the evidence, the workspace notes and LDOC's payload.
  - LDOC is told to state the assumption its pick rests on and what data
    would settle it.
- **Machine capacity** (10 Dec, SCN2's process-path sheet,
  `DEFAULT_CAPACITY`): max units an hour per FCLM stream, written
  `FCLM process / function = max` (the sheet's "PP ID" / "PP Name" are
  the stream table's names); `+` joins streams sharing one maximum
  (Slam At Pack + SmartPaper = 6,700). Edited on Configuration
  (`xt_capacity`, `xt_capacity_share`), part of the prepared-data key.
  - `db.fclm_capacity_streams` sums the stored stream rows per shift in
    SQL; `Prepared._mark_capacity` calls a line full at
    `CAPACITY_SHARE` (85%) of max × shift hours (lines stop for breaks),
    and a process capped when full lines carried `CAPPED_UNITS_SHARE`
    (80%) of its units: work off the machines could still use people.
  - A capped shift's plan becomes what shipped, on a copy of the row
    (`capped` keeps the plan as read), so the replay, the workspace and
    the labour balance all count it met. The evidence says how many
    shifts were capped; such a process asks for no capacity data.
  - The sheet covers the pack lines only. Processes upstream of them
    (pick, stow) are not capped by it.
- **Training cost**: 40 h a person by default (`XT_DEFAULT_TRAIN_HOURS`;
  per-process hours override it). Each verdict carries `new_trainees`,
  counted per source on its share of the target against the people
  trained now. It also carries `training_hours`. A switch is proposed
  only when it trains fewer people, or as many for a clearly smaller
  target.

## Weekly operations plan

GalaxyBI's weekly plan print ("Online Print File EU", PDF; SCN2's wk49,
10 Dec) is uploaded on Data Upload, several weeks at once
(`/cross-training/ops-plan/upload`).
- `ops_plan.py` reads it with pypdf (pure, no Flask or database). Every
  page is one grid: a title, week-start dates, an optional Actual/Forecast
  row, then rows of a label and one figure a column. Continuation pages
  repeat neither, so a section never seen before is still stored.
  - Weekday rows hang under the group named on their first line
    (`Assignments / MONDAY`), matched longest key first: "Delta vs. Prior
    S&OP" also ends in "Prior S&OP".
  - Rate columns are `actual` when their week had ended by the print date,
    `avg` where a date repeats, else `plan`. Pages without that row are all
    `plan`.
  - `plan_week` is the first week of the first all-plan section.
- Stored per week (`ops_plans`, `ops_plan_rows`, natural keys, `seq` keeps
  page order). A print for a stored week replaces it; a print naming
  another site loads and says so.
- `choose()`: a week's figure comes from the latest plan made on or before
  it, never from a later one that had seen it.
- A path's department is where the rate pages print it (above "IB Total"
  is IB, and so on). Plan and FCLM names meet on `path_key`: per-word
  plurals dropped, plus `PATH_ALIASES` (Chuting = Pack Chuting).
- **No forecasting by LDIS** (11 Dec, the site's call: it has teams that
  forecast). A forward forecast LDIS built from the plan (10 Dec) was
  removed, and the learnt forecast is out of LDOC's predict payload. Week
  to week, targets rest on the last eight weeks: the window proficiency
  rests on (20 h in 60 days, `PROFICIENCY_HOURS`). The plan's own next ten
  weeks are the site's forecast, not LDIS's, and scale the hours cover
  (below); `load_planning_data(with_plan=True)` feeds the workspace, with
  `ops_plan_mark()` in the prepared data's key.
- **Quarter review** (`xt_planning.quarter_review`, `/model/quarter-review`,
  `_xt_quarter_review.html` under the workspace). Once a quarter is done,
  a manager builds it, and it is stored in `xt_quarter_reviews` (8 kept).
  - Each workspace standard gets the receiving team's busy-shift shortfall
    at its veterans' pace on the quarter's days. That is `labour_balance`
    with `keep_day`, once on planned work (`measure="demand"`) and once on
    processed (`"units"`).
  - It also gets the cross-trainees that cover it (`balance_for_cell`).
  - The recommendation is the planned-work pool: a plan missed for want
    of people understates the need. Within the band it is `keep`.
  - Machine-capped shifts count only what shipped.
  - The uploaded plans' department Assignments sit beside what that
    department's LDIS processes processed (`_plan_vs_processed`).
  - Its prepared data is built once in the request and dropped, never put
    in `_XT_PREP_CACHE`. `load_planning_data(with_plan=True)` is the only
    caller that reads the plans.
- `perf/test_ops_plan.py` prints its own PDFs. `LDIS_PLAN_PDF` points it
  at a real print, which is never committed.

## Feedback and learning

Nothing trains the language model. Feedback on a recommendation ("Your
call" in the Why panel) is used three ways, all visible and removable in
"What it has learned":

- **Lending rules** (`xt_lend_rules`): "this department cannot lend on
  these days" caps its spare people at nothing in the replay, scenarios
  and day plan (`Prepared.blocked`).
- **Outcomes**: a recommendation marked applied is scored after 14 days
  with `xt_planning.coverage_since`; three or more shortfalls against the
  predicted coverage raise that process's bar by the mean shortfall
  (capped at 5 points). Only shortfalls move it.
- **Memory**: reasons, site notes, rules and the track record go to the
  explanation model in the standards-explain payload; its sentences are
  still vetted.

Feedback is off on Sample data: it would teach the real site about
invented people.

## Front end

**No external runtime dependencies. No CDN libraries.** Charts, sparklines,
meters and "copy as image" exports are hand-built in native SVG/canvas —
`templates/_charts.html` holds the chart macros and one shared crosshair.
Apple-ish design language, `dash-*` component system, dark by default with
`html[data-theme="light"]`.

Chart rules that are settled and should not be relitigated:

- **Never a dual-axis chart.** Two measures of different scale become two
  charts, small multiples, or an indexed common base.
- Categorical slots 1–2 are `#2a78d6` / `#eb6834` (light) and
  `#3987e5` / `#d95926` (dark); the blue sequential ramp runs
  `#cde2fb` → `#0d366b`. Declared once as `--viz-*` tokens so the themes
  swap in one place.
- Status colours (red/amber/green) are reserved for status. A measurement
  that is merely above or below a line uses the categorical hues. A thing
  the model cannot judge reads neutral, not red.
- Run the palette validator before shipping a new categorical palette
  rather than eyeballing CVD separation.

A layout change needs a browser pass, not just a passing test.
`python3 perf/sweep_pages.py` opens every page at 430px and 1500px in both
themes and reports sideways scroll, elements wider than their box with
nothing able to scroll them, and console errors — 108 page loads, about a
minute. Chromium is pre-installed; `perf/browser.py` finds it.

One finding is known and left alone: Shift Pulse's 24-column hourly table
overflows a header cell by 3px at phone width. It is inside a container and
does not move the page.

## Testing

**Test before telling the user something works.** Write a script that
exercises it through `app.test_client()` or the real functions, run it, and
show it passing. The suites in `perf/` are plain Python — no pytest — each
printing `PASS`/`FAIL` lines and exiting non-zero on failure.

What makes a good suite here:

- Check conclusions, not just numbers. The point of a page is that a senior
  can argue with it, so test that the same evidence always produces the same
  verdict and that the verdict changes when the evidence does.
- Build the conditions it needs. A suite that only passes against whichever
  database it was pointed at is testing the data. Several did, and failed
  the moment they met a freshly seeded Postgres.
- Leave the database as it found it. A suite that wipes a section fails the
  suites after it; use a registered scratch site for destructive work.
- Prove a new test can fail. Break the thing deliberately once and watch it
  catch it.

## Writing code here

- Comments explain **why**, in full sentences, at the density of the
  existing files. A comment restating the line below it is noise; one
  recording the incident that shaped the line is why this codebase is
  maintainable.
- Follow the file's existing idiom rather than importing a new one.
- Say plainly what was verified and what was not. If a step was skipped or
  a test failed, say so with the output.
