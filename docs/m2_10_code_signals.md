# M2.10 Python code signals

`app/services/deep/code_signals.py` turns the added lines of one Python patch into
codes from a fixed list. **It is not connected to anything yet**: no sync, endpoint
or table uses it.

## Limits

| Scope | Limit | Over it |
|---|---|---|
| File | 1,500 added lines, 64 KB of added text, 1 MB of patch | `oversized` |
| Line | 500 characters | read as blank |
| Commit | 100 files, 20,000 added lines, 1 MB of patch text | `budget_skipped` |

Work grows in proportion to the input; `tests/test_code_signals.py` counts
operations to check it. That bounds the work, not the time.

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

1. Run extraction in a worker thread, never on the event loop.
2. Confirm the CPU and memory limits of the production plan, and repeat this
   benchmark in a container held to them, with `/livez` requests during it.
3. Stop extracting for the rest of a job after one file takes over 1 second or the
   job has spent 30 seconds. The check runs between files, so it cannot interrupt a
   file that is already being scanned.
4. Record `/livez` latency with the flag off, then during one approved sync. Turn the
   flag off if any file takes over 1 second, commits average over 250 ms, the 95th
   percentile of `/livez` doubles, or any health check fails.

If the container benchmark misses these limits, do not activate. Lower the limits
first; a separate process would be a new decision.
