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

A slice that is already running finishes its slice (at most
`DEEP_TIME_SLICE_SECONDS`, 600 s by default) and stops at its next claim.
Changing a Render environment variable restarts the service, which puts a
running slice back to queued, and the start-up sweep then fails it. Stored
deep data is kept; a later permitted job continues from it.

## M1.6 blockers

| M1.6 blocker | Status |
|---|---|
| Deep sync can't be limited to one account | **Resolved** by the allowlist |
| Turning deep sync off doesn't stop queued or paused jobs | **Resolved**: claim and sweep checks fail them |
| No enforced read-only database access; `trace_app` can read OAuth tokens | **Avoided, not resolved**: this procedure never touches the database. Still true for anyone who does |
| No API shows deep records | **Mostly resolved since M1.6**: `GET /api/v1/me/assessments/backend` (M2.1) shows the deep job, per-stream coverage and evidence; `GET /api/v1/sync/{job_id}` shows the deep job's status to its owner |
| Production URL and `/health` unchecked; GitHub not signed in; account not named | **Open**: owner actions (below) |

## What the owner must approve (in this order)

1. Name the account to sync and confirm its numeric GitHub id.
2. Merge and deploy this branch. The release job migrates nothing new.
3. In Render, set `DEEP_SYNC_ALLOWED_GITHUB_IDS=<that id>`, then
   `DEEP_SYNC_ENABLED=true`. Setting the allowlist first means there is no
   moment when deep sync is on for everyone.
4. Sign in to TRACE in a browser as that account (this queues the profile
   sync that queues the deep job).
5. When validation is done, set `DEEP_SYNC_ENABLED=false`, or leave it on for
   the allowlisted account only.

The OAuth app requests no scope, so only **public** repositories are synced.

## Validation steps (owner's own session only)

1. `GET /health`: the deployed commit is this branch's merge.
2. Sign in. `GET /api/v1/me` shows the intended account.
3. `GET /api/v1/me/assessments/backend` until `sync.state` is `succeeded`
   (or `paused` / `failed`, which is itself a result). Note `sync.job_id`.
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
