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

**Open. Nothing in this section authorizes turning `CODE_SIGNALS_ENABLED` on in
production.** That needs its own approval, after every blocker below is closed.

The scanner is pure Python and holds the interpreter lock (GIL) while it runs. A
worker thread lets the server take turns with it, but does not free the server from
it: both share one interpreter.

### Measured: the scanner alone

On a development computer (Ryzen AI 7 350, Python 3.13), with the costliest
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

### Measured: whole syncs in a small container

On 2027-01-01 and 02, on the same computer: the application of `684b00b`, PostgreSQL and
a simulated GitHub in containers, the application held to 512 MB. 95 syncs of 80 commits
each, at least 945 `/livez` requests per sync, three rounds (four for the largest commits
at 0.05 CPU). "Largest" is 80 of the 400 largest of 3,875 real commits; "worst case" is
made up of the costliest known texts. The smaller file limits were set for the benchmark
only. The image was three weeks old, so its libraries may differ from production's.

These are local results. They say nothing certain about production: Render's processor
may be slower, and the database, the network and GitHub were all simulated or nearby.

`/livez` is the 95th percentile of all rounds, compared with the same sync with the flag
off. The other columns give the range or the highest of the rounds. **Bold** misses a
limit of the original gate: 1 second for a file, 250 ms for the commit average.

| CPU | Commits | File limit | `/livez` p95, off → on | Commit average | Slowest file |
|---|---|---|---|---|---|
| 0.1 | Ordinary | 64 KB | 282 → 288 ms | 12–18 ms | 197 ms |
| 0.1 | Largest | 64 KB | 310 → 305 ms | 124–137 ms | 380 ms |
| 0.1 | Worst case | 64 KB | 284 → 308 ms | **3,204–3,899 ms** | **3,899 ms** |
| 0.1 | Worst case | 32 KB | 284 → 288 ms | **1,494–1,703 ms** | **1,702 ms** |
| 0.1 | Worst case | 16 KB | 284 → 290 ms | **1,111–1,176 ms** | **1,293 ms** |
| 0.1 | Worst case | 8 KB | 284 → 308 ms | **326–348 ms** | 598 ms |
| 0.05 | Ordinary | 64 KB | 471 → 450 ms | 38–47 ms | 500 ms |
| 0.05 | Largest | 64 KB | 580 → 519 ms | **232–305 ms** | 702 ms |
| 0.05 | Largest | 32 KB | 580 → 516 ms | **206–297 ms** | 599 ms |
| 0.05 | Largest | 16 KB | 580 → 540 ms | 179–203 ms | 702 ms |
| 0.05 | Largest | 8 KB | 580 → 517 ms | 99–121 ms | 602 ms |
| 0.05 | Worst case | 64 KB | 479 → 543 ms | **7,101–8,002 ms** | **8,002 ms** |
| 0.05 | Worst case | 32 KB | 479 → 461 ms | **3,197–3,705 ms** | **3,705 ms** |
| 0.05 | Worst case | 16 KB | 479 → 436 ms | **1,399–1,698 ms** | **1,502 ms** |
| 0.05 | Worst case | 8 KB | 479 → 491 ms | **901–1,051 ms** | **1,302 ms** |

- **The original gate failed.** It held every input to the same limits, and worst-case
  files miss them at every file limit tested.
- **Unresolved at 0.05 CPU:** the largest real commits averaged over 250 ms in 3 of 4
  syncs at 64 KB, and in 2 of 4 at 32 KB.
- **Safety stop:** each file over 1 second ended scanning for its job, and the sync went on
  to complete. The file itself was not interrupted, for up to 8 seconds.
- **Health checks:** none failed. At 0.1 CPU none took over 5 seconds; at 0.05 CPU 0.6% did
  with the flag on and 0.7% with it off.
- **Against an idle server:** its 95th percentile was 204 to 207 ms at 0.1 CPU and 118 to
  148 ms at 0.05. At 0.05 CPU a sync more than triples that, with the flag on or off.
- **Memory:** 97 MB at most.
- **Sync time at 64 KB:** at 0.1 CPU about 4% longer for ordinary commits and 15% for the
  largest; at 0.05 CPU about 36% and 47%.
- **Not seen to the end:** five syncs of the largest commits at 0.05 CPU were still running
  when the observation ended after 7 minutes. That group was run once more with a longer
  one, and every sync in it completed.
- **An earlier trial failed too.** It scanned almost without a pause, without a sync, and
  compared with an idle server: at 0.1 CPU the 95th percentile of `/livez` rose from 31 to
  92 ms for ordinary files and to 234 ms for the worst case.

**Why the file limit stays at 64 KB.** A lower one does not make the worst case pass, and
leaves out real evidence. Of 14,878 real Python files:

| File limit | Left out for their size | Of these, with ML signals |
|---|---|---|
| 64 KB | 1 (0.01%) | 0 |
| 32 KB | 65 (0.4%) | 45 |
| 16 KB | 344 (2.3%) | 213 |
| 8 KB | 1,095 (7.4%) | 562 |

### Proposed acceptance criteria

These replace the single list of limits in the original gate. They are criteria, not
results, and meeting them in a local benchmark does not show that production meets them.

**1. Normal workload performance.** Real commits, ordinary and largest, at the CPU
allocation confirmed for production:

- no file takes over 1 second
- commits average at most 250 ms in every sync
- the 95th percentile of `/livez` stays under twice that of the same sync with the flag off
- no health check fails

The same benchmark is run at 0.05 CPU as a safety margin. A failure there is reported with
the request for activation, never left out.

**If the confirmed allocation misses any of these, activation stays blocked.** That
includes an allocation of 0.05 CPU, where they are missed today. A miss cannot be accepted
as a thin margin when activation is requested: an exception needs a revision of this gate,
reviewed on its own and explicitly approved.

**2. Worst-case containment.** Made-up worst-case inputs may exceed the file and commit
times, if the damage is contained. This is not a performance pass: the limits are still
missed, and are reported as missed. Contained means:

- the first file over 1 second ends scanning for its job
- the sync completes, and the scan summary reports the breach
- `/livez` and health checks meet the limits of category 1
- memory stays within the plan's limit, without a restart

This exception is for the benchmark only. In production, a file over 1 second or a commit
average over 250 ms still means turning the flag off, whatever caused it.

| Local result at 64 KB | 0.1 CPU | 0.05 CPU |
|---|---|---|
| Normal workload performance | Met | **Not met:** commit average of the largest commits |
| Worst-case containment | Contained; file and commit limits missed | Contained; file and commit limits missed |

Which column applies to production is not known until its CPU allocation is confirmed.

### Before activation

1. Run extraction in a worker thread, never on the event loop. (Done.)
2. Repeat the benchmark in a container with the CPU and memory of the production plan, with
   `/livez` requests during it. (Done for 0.1 and 0.05 CPU with 512 MB, both assumed.)
3. **Confirm the actual CPU and memory allocation of the Render service.** (Open.) Without
   it, activation cannot be approved. If it is not 0.1 CPU, category 1 has to be met at
   the confirmed value.
4. Stop extracting for the rest of a job after one file takes over 1 second or the
   job has spent 30 seconds. (Done.) The check runs between files, so it cannot
   interrupt a file that is already being scanned.
5. Record the production `/livez` baseline, as below, then `/livez` during one approved sync
   with the flag on. (Open.) Turn the flag off if any file takes over 1 second, commits
   average over 250 ms, the 95th percentile of `/livez` doubles, or any health check
   fails. The [scan summary](#scan-summary) reports the first two.

If real commits miss the limits at the confirmed allocation, do not activate. Lower the
limits first; a separate process would be a new decision.

**The production `/livez` baseline** is a sync with the flag off, never an idle server: a
sync slows `/livez` without any scanning, so an idle figure would blame the scanner for it.
"Doubles" means twice the 95th percentile of that sync. Both syncs need:

- at least 200 `/livez` samples each, all taken while the sync runs, from the same place
  and at the same interval
- the same account, build and instance type, with no other sync or deploy meanwhile
- a comparable number of commits fetched, with Python files of a comparable amount

Commits already stored are not fetched again, so a second sync soon after the first is not
comparable. If the two differ too much, or either has too few samples, the comparison is
not valid and the criterion is not met. Each of the two syncs needs its own approval.

### Remaining blockers

| Blocker | Blocks | Closed by |
|---|---|---|
| CPU and memory allocation of the Render service not confirmed | Activation | Confirming it, and meeting category 1 at that value |
| Commit average missed at 0.05 CPU | Activation, if that is the confirmed allocation | Meeting category 1 there, or a separately approved revision of this gate |
| No production `/livez` baseline | Activation, including the one approved sync with the flag on | A comparable sync with the flag off, with at least 200 samples |
| Few new commits to scan, since stored ones are not | Activation: without a comparable pair of syncs the `/livez` criterion cannot be met | Enough new commits for both syncs, or an approved plan to scan older ones |
| Nothing alerts on a breach | Unattended use | Someone watching the logs during the trial, and an alert before unattended use |
| Accuracy for people who do not own the repository not shown | Raising the `limited` cap | The independent evaluation below |

**Accuracy is a separate question.** Passing this gate says nothing about it. Code evidence
stays at `limited`, and the endpoint stays experimental. The [evaluation](#evaluation) has
only 2 contributions by people who do not own the repository, both missed. Raising the
limit needs a new, independent evaluation with at least 20 such contributors.
