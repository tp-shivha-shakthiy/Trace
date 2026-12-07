# Proposal: persist exact sync coverage (migration 0003)

Status: **implemented** as `migrations/versions/20261207_1200_0003_sync_job_coverage.py`
(with a short `lock_timeout`, as in 0002). The limits snapshot was not added.

## Problem

A sync reads at most `per_page × max_pages` repositories and events. The
worker knows *exactly* whether a sync stopped at that limit with more data
remaining (`IngestionResult.repositories_truncated` / `events_truncated`,
computed from the raw GitHub pages). That fact is thrown away when the job
finishes, because `sync_jobs` has nowhere to keep it.

`GET /api/v1/sync/{id}` and profile `sync_coverage` therefore *re-derive*
truncation from the stored counts and the limits configured at read time
(`app/services/sync_coverage.py`). Two cases are wrong:

1. **Duplicates hide truncation.** Pages shift while GitHub is paged, so a
   full last page can repeat an item from the previous page. The client keeps
   one copy: 4 items fetched, 3 stored, limit 4. The sync was truncated, but
   `3 >= 4` is false, so it reads as complete.
2. **Config changes rewrite history.** A sync that stored 200 repositories
   under a 200 limit was truncated. After the limit is raised to 1000, the same
   job reads as complete.

Both are pinned by `strict` xfail tests in
`tests/test_repo_visibility_and_coverage.py`
(`test_duplicate_on_full_last_page_does_not_hide_truncation`,
`test_raising_limits_later_does_not_rewrite_historical_coverage`). They XPASS,
and so fail the suite, once exact flags are persisted.

## Why a migration is required

Exact coverage is a per-job fact recorded when the sync finishes. Every
existing `sync_jobs` column already has a meaning in the API:

| Column | Why it cannot carry the flags |
|---|---|
| `status` | Clients poll for `succeeded`/`failed`; a new value would leave the SPA polling forever. |
| `error_message` | A non-null value on a succeeded job reads as an error to API consumers. |
| count columns | Encoding flags in counts (e.g. negative values) corrupts public numbers. |

No other table is keyed per job. Storing coverage anywhere else (an in-memory
map, a file) is not durable across restarts or instances. So there is no
honest place for these facts without a new column.

## Smallest safe migration

```python
"""0003: persist exact sync coverage on sync_jobs."""

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.add_column("sync_jobs", sa.Column("repositories_truncated", sa.Boolean(), nullable=True))
    op.add_column("sync_jobs", sa.Column("events_truncated", sa.Boolean(), nullable=True))


def downgrade() -> None:
    raise RuntimeError("0003 is not reversible; restore from backup instead")
```

* **Two nullable booleans, no default.** `NULL` means unknown: jobs from
  before 0003, and jobs that never succeeded. The worker writes the exact
  flags when it marks a job succeeded.
* **Instant and lock-light.** On PostgreSQL 11+, `ADD COLUMN` that is nullable
  and has no default only changes the catalog: no table rewrite, no scan. It
  takes a brief `ACCESS EXCLUSIVE` lock, bounded by the existing migration
  `lock_timeout`.
* **No grant changes.** The runtime role's table-level grants cover new
  columns. `scripts/db_roles audit` already rejects column-level grants.
* **Deploy order is already safe.** The release workflow migrates before it
  deploys. Old code ignores unmapped columns. New code only starts serving
  once `/health` sees revision 0003 (the read-only schema check).
* **Irreversible downgrade**, matching the 0001 and 0002 policy.
* **Limits snapshot is optional.** Storing `repositories_limit` and
  `events_limit` too (two nullable integers) would let the API show the
  limits in force *at sync time*. The two booleans alone fix both defects.

## Code changes that would follow

1. `SyncJob`: two `Mapped[bool | None]` columns.
2. `IngestionJobWorker`: store `result.repositories_truncated` and
   `result.events_truncated` when marking a job succeeded.
3. `sync_coverage.job_coverage`: use the stored flags. For legacy rows
   (`NULL` on a succeeded job), keep the count-derived fallback or report
   `None`.
4. Remove the `xfail` markers from the two tests above, and add migration
   tests (fresh upgrade to 0003, legacy upgrade through 0002 then 0003, ORM
   matches head).
