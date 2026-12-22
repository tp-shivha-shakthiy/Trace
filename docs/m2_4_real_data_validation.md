# M2.4: controlled real-data validation of deep sync

This procedure runs one deep sync of one GitHub account in production and
checks the result through TRACE's own owner-only endpoints and GitHub. It
needs no database access, no owner (migration) credential and no new
infrastructure. Each production change it lists needs the project owner's
approval first.

The procedure was run once, on 2026-12-22. The results are in the
[production calibration report](#production-calibration-report-2026-12-22).

## The allowlist (`DEEP_SYNC_ALLOWED_GITHUB_IDS`)

Deep jobs are created and run only when **both** hold:

- `DEEP_SYNC_ENABLED=true`, and
- the account's numeric GitHub id is in `DEEP_SYNC_ALLOWED_GITHUB_IDS`
  (comma-separated). Empty, the default, means no account.

Ids, not logins: a login can be renamed or reused by another account. Find an
id at `https://api.github.com/users/<login>` (the `id` field). A value that is
not a list of positive integers stops the app at start-up.

The check runs at three points (`app/services/jobs.py`):

| Point | Not permitted |
|---|---|
| A profile sync succeeds and would queue a deep job | no deep job is created |
| A worker claims a queued deep job | the job fails with "deep sync is not enabled for this account; it was not started", before any GitHub call |
| Every recovery sweep (start-up, then every 60 s) | queued **and paused** deep jobs (any `not_before`) fail with the same message and are not re-enqueued |

## Turning deep sync off: what stops and when

Turning deep sync off (or removing an account from the allowlist) stops
**new** deep work at once, but not necessarily a slice that is already
running:

| Job state when the setting changes | What happens |
|---|---|
| Not yet created | Never created |
| Queued or paused | Fails at its next claim or the next recovery sweep (start-up, then every 60 s) |
| Running, on an instance that keeps the old settings | Finishes its current slice (at most `DEEP_TIME_SLICE_SECONDS`, 600 s by default) and may write data during it. The slice then completes the job, or re-queues it, and the re-queued job fails at its next claim or sweep |
| Running, when the instance stops gracefully (a redeploy) | Put back to queued, then failed by the new instance's start-up sweep |
| Running, when the instance is killed | Stays `running` until the sweep marks it interrupted, after the job timeout plus a grace period (about 16 minutes by default) |

Stored deep data is kept in every case; a later permitted job continues from
it.

## Applying the settings in Render

Settings are read once, when the service starts. A saved environment
variable does nothing until the service is deployed again.

1. In the service's **Environment** page, set both values **in the same
   save**: `DEEP_SYNC_ALLOWED_GITHUB_IDS=<id>` and `DEEP_SYNC_ENABLED=true`.
   One save means one deploy, and the new instance starts with both values,
   so there is never a moment when deep sync is on without the allowlist. If
   they are set in separate saves, set the allowlist first.
2. Choose the save option that **also deploys** (not "save only"). Render's
   auto-deploy is off for this service (`render.yaml`), so a commit push will
   not pick the values up later either.
3. Wait until the deploy is **live** and the previous instance has stopped.
   While both run, the old instance still has the old settings, and its
   recovery sweep can fail a deep job the new instance just created.
4. `GET /health` must still report the same `commit`: changing environment
   variables must not change the deployed code.

Turning deep sync off follows the same steps with `DEEP_SYNC_ENABLED=false`.

## Verifying the allowlist from the logs

The application never configures Python logging, so under uvicorn only
**WARNING** and higher from `trace.*` loggers reach Render's logs. What the
logs can and cannot show:

| Log output | Meaning |
|---|---|
| `deep sync is enabled but the allowlist is empty: no deep job will be created or run` at start-up | Enabled with an empty or missing allowlist. Fix the variable |
| A settings validation error naming `deep_sync_allowed_github_ids` at start-up | The value is not a list of numeric ids. The new instance does not start |
| `deep job <id> marked failed: not permitted` | The recovery sweep failed a queued or paused deep job |
| Nothing about deep sync at start-up | **Either** deep sync is off **or** it is on with a non-empty allowlist. The logs cannot tell these apart |

The start-up line `deep sync enabled for N allowlisted account(s)` is
logged at INFO and **does not appear**. So the logs only confirm the absence
of a misconfiguration. Positive confirmation comes from behaviour: after the
allowlisted account signs in, its assessment's `sync.state` becomes `queued`
or `running` (validation step 3). Nothing exposes the allowlist value itself,
so check it against the Render dashboard.

## Account isolation is not database isolation

The allowlist limits **which accounts deep sync runs for**. It does not
change **who can read stored data**:

- **Resolved by the allowlist:** deep jobs (and their GitHub calls with a
  user's stored token) run only for listed accounts, and stop for an account
  once it is removed.
- **Unchanged:** the runtime database role `trace_app` can still read, insert,
  update and delete every application table, including the stored GitHub
  OAuth tokens (`developers.github_token`) and login sessions
  (`auth_sessions`). There is no enforced read-only role. This is why the
  procedure never connects to the database: it uses the owner's own session
  through the application's owner-only endpoints. Anyone given the runtime
  `DATABASE_URL` could still read every user's token.

## M1.6 blockers

| M1.6 blocker | Status |
|---|---|
| Deep sync can't be limited to one account | **Resolved** by the allowlist |
| Turning deep sync off doesn't stop queued or paused jobs | **Resolved** for queued and paused jobs; a running slice may finish first (see above) |
| No enforced read-only database access; `trace_app` can read OAuth tokens | **Unresolved, and avoided**: this procedure never touches the database |
| No API shows deep records | **Mostly resolved since M1.6**: `GET /api/v1/me/assessments/backend` (M2.1) shows the deep job, per-stream coverage and evidence; `GET /api/v1/sync/{job_id}` shows the deep job's status to its owner |
| Account not named; GitHub not signed in | **Resolved for the 2026-12-22 run**; owner actions (below) for any later run |

## What the owner must approve (in this order)

1. Name the account to sync and confirm its numeric GitHub id.
2. Apply `DEEP_SYNC_ALLOWED_GITHUB_IDS=<id>` and `DEEP_SYNC_ENABLED=true` in
   Render as described above, and check the start-up logs show no deep-sync
   warning or settings error.
3. Sign in to TRACE in a browser as that account (this queues the profile
   sync that queues the deep job).
4. When validation is done, set `DEEP_SYNC_ENABLED=false` the same way, or
   leave it on for the allowlisted account only. A slice already running may
   finish first.

The OAuth app requests no scope, so only **public** repositories are synced.

## Validation steps (owner's own session only)

1. `GET /health`: the deployed commit includes the allowlist (PR #8,
   `ae601ef`, or later).
2. Sign in. `GET /api/v1/me` shows the intended account.
3. `GET /api/v1/me/assessments/backend` until `sync.state` is `succeeded`
   (or `paused` / `failed`, which is itself a result). Note `sync.job_id`.
   A `queued` or `running` state soon after sign-in is the positive check
   that the allowlist admits the account.
4. `GET /api/v1/sync/{sync.job_id}`: status, timestamps, error message.
5. Coverage: for each repository in `coverage[]`, check `coverage_state`,
   `selection_status` and each stream's status against GitHub:
   - selected repositories are the account's own public repositories pushed
     within `DEEP_HISTORY_DAYS`, most recent push first, at most
     `DEEP_MAX_REPOSITORIES`; the rest show `excluded_limit`;
   - `commits.resolved_to` is the default branch head on GitHub, or a
     caveat says why not.
6. Evidence: for a sample of `evidence[]` items (commit files, pull
   requests, reviews, dependencies), open each `url` and confirm the
   repository, SHA or number, path and authorship match GitHub. Every item
   should be the signed-in account's own work, and `relation` should be
   `authored`, `reviewed` or `observed` as GitHub shows.
7. Exclusions: sample `excluded[]` (merge commits, other authors, removed
   or binary files, generic paths) against GitHub.
8. Second account (optional, if one is available): sign in as an account not
   on the allowlist; its assessment shows `sync.state: none`, and no deep
   job appears.
9. Record the results against each deferred M2.3 finding: confirmed,
   refuted or not exercised.

## What these endpoints cannot show

- **Rows not used as evidence.** The assessment lists only commits and files
  that matched a rule or were excluded by one, at most 50 evidence ids per
  signal and 100 excluded records (totals are always given). Commits that
  match no rule, the full changed-file list, and PRs that are not the
  owner's are not listed, so completeness is checked from coverage and
  counts, not row by row.
- **Duplicates.** Uniqueness is enforced by database constraints; no endpoint
  lists raw rows to count them.
- **Checkpoints over time.** The endpoints show the current coverage, not
  each run's progression.
- **Rate-limit detail.** `sync.paused_reason` shows that a pause happened;
  `rate_limit_*` and `budget_postponements` are stored but not exposed.
- **That no patch or file content is stored.** This follows from the schema
  (`commit_files.patch_available` is a boolean; manifests store parsed
  dependencies only), not from production data.
- **Private repositories.** Not synced at all with the current OAuth scope.
- **The allowlist value.** No endpoint or log line shows it; only behaviour
  and the Render dashboard do.
- **Database-level access.** Endpoint checks say nothing about who else can
  read the stored data or tokens through the database role.

## Production calibration report (2026-12-22)

Results of the one controlled run of this procedure. It records what was
observed. **Nothing in it has been fixed or changed**: application code,
assessment rules and tests are as they were during the run.

How sure each statement is:

- **Confirmed**: seen in the endpoint responses, on GitHub or in Git history,
  or in the deployed rules.
- **Hypothesis**: a likely explanation that was not verified.

> **Corrected on 2026-12-22.** The statements below that NeuroBridge_'s
> `backend/adaptive/` JavaScript is missed backend work are wrong. The original
> text is kept as written; see "Amendment 1" at the end of this document.

### Verdict

What the assessment credits was accurate in every check made. What it leaves
out is not reliable: it missed real backend work in three repositories and
did not report most of it. A low or empty result must not be read as a lack
of backend work.

### The run

| Item | Observed |
|---|---|
| Account | `tp-shivha-shakthiy`, GitHub id `201417089` |
| Deployed commit, rules version | `4c0f0a7`, `m2.3-backend-3` |
| Deep job | `83016080-0753-4f19-a6c8-2747744a5554`, the only one run |
| Result | `succeeded`, `deep_incomplete: false`, no error message |
| Assessment | `assessed`, `provisional: false` |

Timeline (UTC):

| Time | Event |
|---|---|
| 10:22:52 | Job created after sign-in |
| 13:31:19 | Start of the first run seen while monitoring. Three repositories were already complete and a fourth partly done, so earlier work had been kept |
| about 13:43 | Paused with `budget_reserve` (the 40% rate-limit reserve) |
| 14:32:20 | Resumed without intervention |
| 14:37:30 | Finished |

The owner then set `DEEP_SYNC_ENABLED=false`. That is the owner's report: no
endpoint shows the setting. At 15:29 the service was healthy, the results
were intact and this was still the latest deep job.

**The gap of about three hours before 13:31.**

- Confirmed: the job was created at 10:22:52, was not finished, and its next
  observed start was 13:31:19, at about the time the TRACE page was reopened.
- Hypothesis: Render's free plan put the idle service to sleep, which stopped
  the in-process worker until a request woke it. The Render logs for that
  period were not checked, so this is a **suspected** cause.

### Coverage

All 17 selected repositories were covered. In each, the commit window and the
pull-request listing were complete, the manifest status was `ok`, and no
commit's file list was left pending, excluded or unavailable.

| Repository | Commits | Pull requests | Manifests | Commit count against Git |
|---|---|---|---|---|
| AlgoBuddy | 5 | 0 | 4 | match |
| IDS_AblationStudy | 57 | 6 | 2 | match |
| Intrusion-Detection-System | 23 | 1 | 1 | match |
| NeuroBridge_ | 115 | 0 | 3 | match |
| Neurobridge | 17 | 0 | 2 | match |
| Portfolio | 64 | 8 | 1 | match |
| ST-HF-VVI-ReID | 38 | 0 | 1 | match |
| Sieve-of-Erathosthenes | 30 | 1 | 5 | match |
| Trace | 87 | 9 | 11 | match |
| VantaAI | 19 | 0 | 4 | match |
| Vitalis | 16 | 0 | 6 | match |
| aboutcode | 0 | 0 | 5 | not compared |
| devtrack | 0 | 0 | 20 | match |
| googledeepmindhackathon-conclave | 35 | 0 | 2 | match (see below) |
| iloveAgents | 2 | 0 | 2 | not compared |
| sthf-vi-reid | 63 | 20 | 1 | match |
| tp-shivha-shakthiy | 31 | 0 | 0 | not compared |
| **Total** | **602** | **45** | **70** | 14 of 17 compared |

### Checks against GitHub

- **Commit counts.** Compared with the owner's commits on the default branch
  since 2025-12-22T10:22:52Z, selected by Git author name rather than GitHub
  id. All 14 compared repositories match. Git shows 36 commits for
  googledeepmindhackathon-conclave because one was made after the sync.
- **Attribution.** All 126 commit-file records carry one of the owner's Git
  author names, the commit does change the recorded path, and it is reachable
  from the default branch. Of the 45 stored pull requests, the 40 opened by
  the owner were listed as authored, and the 5 opened by a collaborator were
  not credited.
- **Links.** All 167 distinct links, from the 190 evidence items and the 100
  listed excluded records, returned HTTP 200 without a redirect.

### Ratings and what they rest on

| Signal | Strength | Paths | Commits | Repositories |
|---|---|---|---|---|
| API implementation | Moderate | 6 | 16 | 1 (Trace) |
| Database and persistence | Moderate | 11 | 16 | 1 (Trace) |
| Backend testing | Moderate | 49 | 38 | 1 (Trace) |

Frameworks, pull requests and ownership have no strength rating by design.

The evidence base is narrow: one account, and one repository behind all three
ratings. Moderate is plausible for Trace, but Limited and Strong never
occurred, so this run does not validate the thresholds.

### Candidate repositories

| Repository | Outcome |
|---|---|
| Trace | Credited as expected |
| VantaAI | **Missed**: `backend/server.js`, 8 commits. The Express and FastAPI dependencies were detected |
| Sieve-of-Erathosthenes | **Missed**: `backend/main.py`, 3 commits. The FastAPI dependency was detected |
| NeuroBridge_ | **Missed**: 47 JavaScript files under `backend/adaptive/` in 17 commits, 25 of them tests. Other contributors' router and model work was correctly not credited |
| sthf-vi-reid, IDS_AblationStudy | No backend credit, as expected: machine-learning projects with no backend dependency in `requirements.txt` |
| devtrack, googledeepmindhackathon-conclave | No API, persistence or testing credit, as expected |

Counts are the owner's non-merge commits in the window. Whether the 25
NeuroBridge_ tests should all count as backend tests is a judgement; they
exercise code under `backend/`.

### Findings by severity

Every finding is confirmed unless it says otherwise. None is fixed.

**High**

1. **Missed evidence is not reported (first priority).** None of the missed
   files above appears in `excluded[]`, and no exclusion reason covers them.
   Files that match no rule, and tests outside a recognised backend scope,
   are skipped without a record. The owner cannot tell "no backend work" from
   "backend work TRACE did not recognise".
2. **Common backend layouts are not recognised.**
   - `backend/server.js`, `backend/main.py` and the 22 non-test NeuroBridge_
     files match no path rule, even where the manifest declares a web
     framework.
   - The 25 NeuroBridge_ tests match the test rule but are dropped, because
     their nearest `package.json` (the repository root) declares no backend
     dependency.
   - One NeuroBridge_ Supabase migration (`supabase/migrations/...sql`) was
     not credited either, although that `package.json` declares
     `@supabase/supabase-js`. This one **was** reported, as
     `generic_path_without_dependency`.

**Medium**

3. **A sync can stall for hours.** The three-hour gap is confirmed; idle sleep
   on Render's free plan is the suspected cause, not a confirmed one.
4. **Pull requests are under-linked.** 4 of the 40 authored pull requests link
   to backend work. Trace #6, #7 and #8 changed files under `app/` and
   `tests/` but show "relevance unknown", because linking uses only the head
   commit, which in each was a documentation or frontend commit.
5. **The assessment endpoint is slow.** Two timed requests took 10.6 s and
   8.7 s (226 KB response). The cause was not investigated.

**Low**

6. **The page repeats and crowds information.** The same 6 manifest caveats
   appear on four signals and again in the coverage section. Merge commits
   take 43 of the 100 listed excluded records (88 of 209 in total).
7. **The page does not update itself.** It still said the sync was running
   after the job had finished, until it was reloaded.

### Deferred M2.3 findings

| Finding | Result |
|---|---|
| Caveats repeated on every signal | **Confirmed** on four of the six signals, and again in the coverage section |
| Test runners counted in the frameworks per-level counts | **Confirmed**: pytest, Vitest and Jest are among the 9 technologies |
| Evidence caps not shown in the page | **Refuted**: it shows, for example, "50 of 124" evidence items and "100 of 209" excluded records |
| Strength thresholds unvalidated on real data | **Partly exercised**: only Moderate occurred, in one repository |
| Gradle and Gemfile projects losing evidence | Not exercised |
| Links after a repository is renamed or recreated | Not exercised |
| Unparsed nested manifest hiding its parent | Not exercised: no manifest was reported as unparsed |
| `api.py`, `db.py`, `views.py` counting as Limited without a dependency | Not exercised |
| Ruby tests no longer counting | Not exercised |
| Shown-of-total count including corroborating pull requests | Not checked |
| Hand-written frontend test fixture | Not checked against this response |

The findings not confirmed or refuted stay deferred.

### Limitations of this validation

- One account, one run, public repositories only, 365 days, default branches
  only.
- The limits in "What these endpoints cannot show" all applied. In
  particular, duplicates, stored patches, checkpoint history, rate-limit
  figures and database access were not checked, and `trace_app` can still
  read stored tokens.
- Only 100 of the 209 excluded records are listed, so the other 109 were not
  inspected.
- Three repositories' commit counts, and the pull-request and manifest counts
  of most repositories, were not compared with GitHub.
- No review was stored, so review evidence was not exercised. No evidence
  item came from a commit shared between repositories, so fork
  de-duplication of credited work was not exercised either.
- The optional second-account check (step 8) was not done. The run shows that
  the allowlist admits the listed account, not that it refuses another one in
  production; automated tests cover refusal.
- Step 5 names `commits.resolved_to`, which the endpoint does not return. It
  gives `as_of` and `resolved_from`, so the default-branch head was not
  checked that way.
- Missed backend work was looked for only in the candidate repositories.
  Others may contain more.

## Amendment 1 (2026-12-22): NeuroBridge_ was not missed backend work

This corrects the calibration report above, which is otherwise left as it was
written. The error was in the report, not in TRACE.

**What the report says.** It lists 47 of the owner's JavaScript files under
`backend/adaptive/` in NeuroBridge_ (22 non-test files and 25 tests) as missed
backend work.

**What the repository shows** (confirmed in its Git history at `95771d3`):

- The files are frontend code. `vite.config.js` and `vitest.config.js` map the
  alias `@backend` to `./backend`, and files under `src/` import them,
  including the React component `src/components/OnboardingFlow.jsx`.
- There is no Node backend. The only `package.json` declares no server
  framework, its scripts run only Vite, Vitest and ESLint, and no JavaScript
  file under `backend/` imports one or starts a server.
- `backend/` also holds a Python backend (`routers/`, `models/`, `services/`).
  The report already says that router and model work by other contributors was
  correctly not credited. That still stands.

**Conclusion.** TRACE was right to give no backend credit for these files. The
report judged them by their folder name, which is the mistake the assessment
rules avoid.

**How to read the report now:**

| Section | Original statement | Corrected reading |
|---|---|---|
| Verdict | Missed real backend work in three repositories | Two: VantaAI (`backend/server.js`) and Sieve-of-Erathosthenes (`backend/main.py`) |
| Candidate repositories | NeuroBridge_: "Missed", 47 files; whether its 25 tests count as backend tests is a judgement | No backend credit, as expected. The tests cover frontend code |
| Finding 1 (missed evidence is not reported) | None of the missed files is reported | Stands for VantaAI and Sieve-of-Erathosthenes. The NeuroBridge_ files were also dropped without a record, but were not missed evidence |
| Finding 2 (backend layouts are not recognised) | Includes the 22 non-test files and the 25 tests | Stands for `backend/server.js` and `backend/main.py` only. Dropping the NeuroBridge_ files was correct |

The Supabase migration noted in finding 2 is a separate file and is not
affected. No rating, count or other finding in the report changes.
