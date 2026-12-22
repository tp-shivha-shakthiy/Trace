# M2.4: controlled real-data validation of deep sync

This procedure runs one deep sync of one GitHub account in production and
checks the result through TRACE's own owner-only endpoints and GitHub. It
needs no database access, no owner (migration) credential and no new
infrastructure. Each production change it lists needs the project owner's
approval first.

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
| Account not named; GitHub not signed in | **Open**: owner actions (below) |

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
