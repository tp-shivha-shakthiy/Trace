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

### Scan summary

While the flag is on, every deep-sync slice ends with one line on standard error
(`app/services/deep/scan_summary.py`). Off, there is no line, counter or handler. The
line only observes: nothing about scanning, budgets, storage or the job depends on it.

```text
INFO: code_signals_scan {"v":1,"result":"normal","outcome":"completed","scan_stop":"none","stopped_here":false,"commits":{"eligible":40,"scanned":37,"unreadable":2,"skipped":1,"unfinished":0},"files":{"eligible":112,"attempted":108,"scanned":101,"unreadable":7,"failed":0,"skipped":4,"unfinished":0},"skipped_by":{"commit_size":0,"commit_time":0,"job_stopped":0,"slice_time":4},"scan_ms":212.4,"avg_commit_ms":5.7,"slowest_file_ms":9.1,"errors":{"scan":0,"budget":0,"save":0,"compare":0}}
```

The numbers above are made up. The line has counts, times and fixed words only: no
source, path, repository, account, token, commit or job ID, and no error text.

| Field | Meaning |
|---|---|
| `outcome` | How the slice ended: `completed`, `sliced` (goes on in another), `paused` (rate limit), `interrupted` (shutdown or job timeout), `error` |
| `scan_stop` | Why the job no longer scans: `none`, `budget_exhausted`, `slow_file`, `unfinished` (a scan was cut off or failed) |
| `stopped_here` | Whether that happened in this slice, not an earlier one or a replaced job |
| `commits` | Commits with an eligible Python file: `scanned` if at least one file was `extracted`, `unreadable` if files were given to the scanner but none was `extracted` (also if they failed), `skipped` if none was given, `unfinished` if cut off |
| `files.eligible` | Python files, without tests and vendored code; a path listed twice counts once |
| `files.attempted` | Given to the scanner |
| `files.scanned` | `extracted` |
| `files.unreadable` | `no_patch`, `incomplete_patch` or `oversized` |
| `files.failed` | `failed` |
| `files.skipped` | Left out on purpose, for the reason in `skipped_by` |
| `files.unfinished` | Without a result, because the scan was cut off or failed |
| `errors` | Failures around the scan: the scan of a commit, correcting the charge, saving, comparing |

In each line, for files `eligible = scanned + unreadable + failed + skipped + unfinished`,
and for commits `eligible = scanned + unreadable + skipped + unfinished`. Skipped
and unfinished files are both stored as `budget_skipped`, if their commit is stored. The
line counts scanning, not storing: a commit scanned but not stored is scanned, and
counted, again. If listing a commit's files fails, only `errors.scan` shows it.

| `result` | When (first that applies) | Level |
|---|---|---|
| `failure` | `outcome` is `error`, or any of `errors` is not 0 | `ERROR` |
| `limit_breach` | A file over 1 second, or `avg_commit_ms` over 250 | `WARNING` |
| `interrupted` | `outcome` is `interrupted` | `WARNING` if it cut off a scan, else `INFO` |
| `budget_exhausted` | The job's 30 seconds are used up: a normal end | `INFO` |
| `normal` | Anything else | `INFO` |

A few failed files are not a `failure`: look at `files.failed`.

**How the limits are measured.** All times are elapsed time on the scanning thread, not
CPU time. On a busy or throttled server they include waiting, so they are at least the
CPU time used, and a breach can mean a slow server rather than a costly file.

| Limit | In the line | Measured |
|---|---|---|
| File over 1 second | `slowest_file_ms`; `scan_stop` is `slow_file` | After the file: it is not interrupted. Scanning stops for the job |
| Commits average over 250 ms | `avg_commit_ms` | Per slice, as below. Nothing stops by itself |
| Job at 30 seconds | `scan_stop` is `budget_exhausted` | Across slices. `scan_ms` is this slice's only |
| `/livez` and health checks | Not in the line | Outside the process, as in the activation gate below |

`avg_commit_ms` is the scanning time of all completed commits divided by
`commits.scanned`. It is made to detect a breach and is **not the average time of a
successful scan**: commits that extracted nothing add their time but are not divided by,
so they can only raise it. It is `null` without a scanned commit; `scan_ms`,
`slowest_file_ms` and `files` still show the work. An average over few commits says little
about the next ones, but counts as a breach.

What it leaves out:

- **Unfinished commits** are not in it. The time of their finished files is in `scan_ms`
  and `slowest_file_ms`. A file still being scanned when the slice is cut off is in no
  time at all, so a very slow file that makes the job time out shows as `interrupted`,
  not `limit_breach`. After a job timeout, treat `files.unfinished` as a possible breach.
- **Partly scanned commits** count as whole ones. A commit cut short by the slice's time
  can lower the average, at most once per slice; `skipped_by.slice_time` shows it.

**What to do.** Search the logs for `code_signals_scan`.

| Seen | Do |
|---|---|
| `limit_breach` | Turn the flag off, keep the line, and repeat the container benchmark before trying again |
| `failure` | Turn the flag off if it repeats. Warnings starting with `code signals:` name the stage and the type of error |
| `interrupted` at `WARNING` | Expected on a deploy or restart during a scan. Otherwise look for a job timeout |
| `budget_exhausted` | Nothing. The files left out stay `budget_skipped` |
| No line | See below. It never means success |

**When there is no line.** A killed process (out of memory, forced restart) cannot write
one; the recovery sweep's warning `job … marked failed` and the job's status remain. A
slice that fails before scanning is set up has none either. If writing the summary
itself fails, `code signals: summary failed` is logged and the sync goes on.

**Turning it off.** Unset `CODE_SIGNALS_ENABLED` in Render and let it redeploy. The restart
interrupts a slice in progress; its job is queued again and goes on without scanning.
Stored signals stay but are no longer read, and the endpoint answers as in M2.9. Do not
downgrade the database.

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
   percentile of `/livez` doubles, or any health check fails. The
   [scan summary](#scan-summary) reports the first two.

If the container benchmark misses these limits, do not activate. Lower the limits
first; a separate process would be a new decision.
