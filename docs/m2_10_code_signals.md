# M2.10 Python code signals

`app/services/deep/code_signals.py` turns the added lines of one Python patch into
codes from a fixed list. Deep sync stores them in `commit_file_signals` when
`CODE_SIGNALS_ENABLED=true` (`app/services/deep/signal_store.py`), and the experimental
ML endpoint then uses them (`app/services/ml_code_assessment.py`). **It is off by
default.** Off, nothing is scanned, read or written, and the endpoint answers as in
[M2.9](m2_9_ml_assessment.md).

## Limits

| Scope | Limit | Over it |
|---|---|---|
| File | 1,500 added lines, 64 KB of added text, 1 MB of patch | `oversized` |
| Line | 500 characters | read as blank |
| Commit | 100 files, 20,000 added lines, 1 MB of patch text | `budget_skipped` |

Work grows in proportion to the input; `tests/test_code_signals.py` counts
operations to check it. That bounds the work, not the time.

## In deep sync

- **Source:** the commit detail and file tree that sync already fetches. No request
  is made for signals. Skipped or failed files are not retried, and commits stored
  before activation get none: both would need new requests.
- **Failures:** a file that fails is stored as `failed`. Budgeting has
  its own transactions, and saving and comparing each have a savepoint, so an error
  loses only signals.
- **Slice:** scanning and the pause after each scan (as long as the scan) use the
  slice's own time. With less than 5 seconds left (5% of a short slice), no scan
  starts, and the slice ends before the next commit is fetched. Files left over in a
  commit already fetched are `budget_skipped`. A scan in progress is not interrupted.
  The lost time can cost a job another slice, which checks each unfinished
  repository's branch again.

### Job budget

A job has 30 seconds of scanning, and a commit at most 5 of them. Before a commit is
scanned, everything the job has left is charged in `sync_jobs.signals_charged_ms`, the
job is marked `unfinished_scan`, and both are committed. Right after the scan the
charge is corrected to the time used and the mark is removed. So a process can die at
any moment of a scan of any length, and no time it used is granted again.

| Event | What the job, or its replacement, has left |
|---|---|
| Slice ends, or rate-limit pause | The rest of the budget |
| Process killed, cancelled or timed out during a scan | Nothing |
| Process killed between scans | The rest of the budget |
| Commit scanned but not stored | The rest. It is scanned, and charged, again |
| Scanner or budget error | Nothing |
| File over 1 second | Nothing |
| Two workers | Different owners, so separate budgets. One scanning thread serves both |

The charge can pass 30 seconds by the last file, since a file is not interrupted.
After a crash during a scan the true time is unknown; the mark says so.

Which budget a new job gets depends on the owner's latest deep job that scanned or
succeeded:

| That job | The new job |
|---|---|
| Was failed by the recovery sweep (its process died), under 24 hours ago | Is its replacement: takes over its charge |
| Failed with a scan unfinished (such as a timeout), under 24 hours ago | Is its replacement: takes over its charge |
| Failed for another reason | Is a new sync: 30 seconds |
| Succeeded, or ended over 24 hours ago | Is a new sync: 30 seconds |

Once a replacement succeeds, the next sync has 30 seconds again. Files left out
meanwhile stay `budget_skipped`.

### Files without a patch

A file moved without a change, and an empty file, have no patch because they add
nothing: `extracted`, without codes. Any other file without a patch is `no_patch`,
also with zero additions: GitHub reports those for a new 2,415-line file whose patch it
left out. Both statuses carry no codes, so the difference is one of coverage only.

### Comparison with the default branch

`head_state` is valid only if `signals_checked_at` is set and `signals_head_sha`
equals `manifests_head_sha`. Show it as "as of commit X, checked on Y", never as
current. The states and both hashes are saved in one transaction. A new pass clears
the check first, so an interrupted one leaves "unknown". Manifest rows themselves are
still saved one at a time.

## In the ML endpoint

`GET /api/v1/me/assessments/ml`, only while the flag is on: rules `m2.10-ml-1`, with one
more query and some more response fields. The backend assessment never reads signals.

**Ratings.** Metadata is rated by the M2.9 rules, unchanged. Code gives `limited`, however
much there is. A category gets the higher of the two, so code can lift `insufficient` to
`limited` and can lower nothing. A scan that finds nothing is no evidence of absence:
metadata credit stays.

**What code is credited**

| Case | Result |
|---|---|
| Codes in several of your commits to one file | Joined. Only commits that added a code the rule uses are listed |
| First commits, merges, other people's commits | Not used |
| You renamed the file | Codes follow it; it counts once, under its newest name |
| You removed or overwrote it | Not credited |
| Someone else changed or removed it | Still credited: it is what you contributed |
| No ML import in your scanned changes | Not credited. Calls that are clearly ML (`.backward()`) are listed as `ml_call_without_import`; common ones (`.predict()`) are not |
| Repository or directory named as learning material | In `learning_evidence`; in no rating or count |
| Codes of another extractor version | Not used; counted as `outdated_version` |

**Counts.** `distinct_files` counts files with identical newest contents once, also across
repositories. Evidence and ownership still list every copy, so authorship and each
repository's history stay visible.

**Missing scans.** `code_scan` counts, per repository, how each of your Python changes was
scanned, and `partly_scanned` marks files with a gap. Neither affects a rating.

**The file today.** `file_state` is as of `as_of_sha`, checked at `checked_at`, and
`unknown` unless that comparison still holds. After your own rename it is
`renamed_by_you`: the comparison only looked for the old name.

### Evaluation

The rules are those of the feasibility study, frozen before its 70 authors were scored.
They have not been changed since. Python files, first commits excluded, 339 decisions:

| | Correct | False positives | Missed | Precision | Recall |
|---|---|---|---|---|---|
| Frozen result (B), and these rules | 64 | 3 | 30 | 96% | 68% |
| With an import required | 64 | 3 | 30 | 96% | 68% |
| And learning material left out: **code evidence** | 58 | 3 | 36 | 95% | 62% |
| Metadata evidence (M2.9 rules) | 15 | 0 | 79 | 100% | 16% |
| **Both, as the endpoint answers** | 58 | 3 | 36 | 95% | 62% |

This is a regression check on known data, not new evidence of accuracy. One person
labelled it, whole histories were used, and only 2 of the 94 contributions belong to
people who do not own the repository; both were missed. Commits synced before activation
have no signals, so expect much less at first.

### Rollback, and a deploy that fails after migration `0009`

To stop the feature, turn the flag off.

The release migrates first and deploys second. If the deploy fails, the database is at
`0009` and the old build, which knows `0008`, keeps serving. Tested with the build of
`2b9c098` on a database at `0009`:

| Old build | `/livez` | `/health` | Pages and syncs |
|---|---|---|---|
| Still running since before the migration | 200 | 200, `current` (checked at startup only) | Work |
| Restarted after it (crash, idle restart, settings change, dashboard rollback) | 200 | 503, `unrecognized` | Work |

Render checks `/livez`, so it keeps a restarted old build in service. `0009` only adds
to the schema, and the old build ignores it. Uptime checks on `/health` will alarm, and
the build logs the mismatch every 15 seconds; its hint to run `alembic upgrade head`
does not apply. No data is at risk, so there is no need to hurry.

Recover in this order:

1. **Do not touch the schema.** No downgrade (`0009` refuses it), no `alembic stamp`, no
   dropped table, no database restore.
2. Read the failed step of the release run.
   - *Migrate* failed: nothing changed, and the database is still at `0008`.
   - *Grant and audit* or *Deploy* failed: the database is at `0009`. Go on.
3. **Temporary cause** (Render or network): re-run the failed release job. It needs its
   commit to be the head of `main`; `upgrade head` then does nothing.
4. **The new code is at fault:** revert only the sync commit, by a pull request to
   `main`. Keep the schema commit. That build does what the old one did, knows `0009`
   and reports `current`.
5. Check that `/health` returns 200, `schema_status: "current"` and the new commit.

Do not revert the schema commit, the whole pull request or the merge: that brings back a
build that does not know `0009`, and the release fails its health check.

## Activation gate: time and the interpreter lock

**Open risk. Resolve it before `CODE_SIGNALS_ENABLED` is turned on in production.**

The scanner is pure Python and holds the interpreter lock (GIL) while it runs. A
worker thread lets the server take turns with it, but does not free the server from
it: both share one interpreter.

Measured on a development computer (Ryzen AI 7 350, Python 3.13), with the costliest
input found by a search over 65,640 repeated texts:

| | Result |
|---|---|
| Real patches (6,826) | mean 0.4 ms, 99th percentile 4 ms, slowest 9 ms |
| Costliest file | 145 ms at best, 179 ms at worst |
| Costliest commit | 2.2 s |
| Longest event-loop pause, in a worker thread | 99 ms (usually 17 to 50 ms) |
| Longest event-loop pause, on the event loop | 302 ms (usually 140 to 180 ms) |
| Event-loop turns left while a worker thread scans | under 1.5% on all cores, 15 to 45% on one |

These are not production figures. A server with less CPU will be slower, and the
search does not prove that no costlier input exists.

Before activation:

1. Run extraction in a worker thread, never on the event loop. (Done.)
2. Confirm the CPU and memory limits of the production plan, and repeat this
   benchmark in a container held to them, with `/livez` requests during it.
3. Stop extracting for the rest of a job after one file takes over 1 second or the
   job has spent 30 seconds. (Done.) The check runs between files, so it cannot
   interrupt a file that is already being scanned.
4. Record `/livez` latency with the flag off, then during one approved sync. Turn the
   flag off if any file takes over 1 second, commits average over 250 ms, the 95th
   percentile of `/livez` doubles, or any health check fails.

If the container benchmark misses these limits, do not activate. Lower the limits
first; a separate process would be a new decision.
