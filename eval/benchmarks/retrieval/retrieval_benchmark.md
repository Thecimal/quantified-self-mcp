# read_health_data retrieval benchmark

Generated 2026-12-18T17:48:48Z by `scripts/benchmark_retrieval.py` at commit `f75eaaf1260e` (package 0.10.1). Every number below was measured in that run.

**Overall: PASS.** MCP tool latency over stdio for a 30-day range: **median 10.408 ms, p95 11.569 ms** (100 successful of 100 measured calls). 220 of 220 responses matched the independent SQLite ground truth exactly.

## 1. Methodology

- **Fixture.** A fresh SQLite file in a new temporary directory, seeded with `init_db.py --demo --db-path <tmp>` (seed 42, the 60 days ending the day before the run). The server and init_db.py get an explicit environment whose `HEALTH_DB_PATH` is that file; default personal-database paths are only `stat()`-ed, before and after, to show they did not change. The directory is deleted afterwards.
- **Range.** 30 days, 2026-11-03 to 2026-12-02, centred in the dataset so there is data outside both ends (a leak past either boundary would show).
- **Transport.** `fastmcp.Client` starts `server.py` as a subprocess on the same interpreter and speaks MCP over stdio, as local desktop clients do. Per session: initialize, `tools/list`, 10 warm-up calls, then 100 measured calls, one at a time, same arguments each time.
- **Timed interval.** `time.perf_counter_ns()` (monotonic) around `Client.call_tool_mcp()` only: request serialization, the stdio pipes, server dispatch and argument validation, middleware, the tool body (database bootstrap check, read-only connection, query, result model), result serialization, and parsing into `CallToolResult`. Responses are checked after the clock stops.
- **Failures.** Each call is recorded as ok, tool_error, timeout or exception (per-call timeout 30.0 s). None is dropped: section 4 gives statistics over successful calls and over every measured attempt, and the JSON lists every call.
- **Percentiles.** linear interpolation between closest ranks (Hyndman & Fan type 7, numpy's default).
- **Not measured.** No language model is involved, so no figure here includes LLM inference, prompting, tool routing, or an assistant's end-to-end response time. Server startup is reported on its own and excluded from tool latency.

Three latencies are kept apart:

1. **MCP tool latency** (headline): the client-observed stdio round trip, server in its default configuration.
2. **Server-side handler time**: from a second, separate session with the project's `QS_TOOL_TELEMETRY_PATH` sink on. `ToolTelemetryMiddleware` times each call inside the server, without transport or JSON-RPC framing. The sink appends a line per call, so that session's round trips are shown separately and not mixed into (1).
3. **SQLite execution time**: the independent ground-truth query, timed in the benchmark process on the same file. A lower bound for the database share of a call, not the server's own code path.

## 2. Environment

| | |
|---|---|
| CPU | Intel(R) Core(TM) i7-8750H CPU @ 2.20GHz (12 logical cores, x86_64) |
| RAM | 14.990 GiB (16095838208 bytes) |
| CPU frequency governor (cpu0) | powersave |
| Load average at start (1/5/15 min) | [1.11, 0.99, 0.79] |
| OS / kernel | Ubuntu 26.04.1 LTS / Linux 7.0.0-48-generic |
| Python | CPython 3.14.4 |
| SQLite | 3.46.1 |
| FastMCP / mcp / pydantic | 4.2.7 / 2.3.0 / 2.14.4 |
| Package version (pyproject.toml) | 0.10.1 |
| MCP serverInfo (name / version) | Quantified Self / 4.2.7 (equals the FastMCP version: server.py passes no version of its own) |
| Git commit | `f75eaaf1260ebc896db8ef3e1a3932b076fe3edb` (main; uncommitted tracked changes: False) |
| MCP protocol version | 2026-07-28 |
| Clock | time.perf_counter_ns (clock_gettime(CLOCK_MONOTONIC), monotonic: True, resolution 1e-09 s) |

## 3. Dataset

| | |
|---|---|
| Date range | 2026-10-19 to 2026-12-17 (60 dates with data, 60 calendar days) |
| measurements rows | 402 |
| daily_metrics rows | 402 |
| daily_metrics rows per metric | mood: 57, resting_heart_rate: 60, sleep_hours: 60, steps: 60, water_ml: 52, weight_kg: 55, workout_minutes: 58 |
| Database file size | 208896 bytes after seeding; 208896 bytes (+ 0 bytes WAL) after the run |
| Benchmark range | 2026-11-03 to 2026-12-02: 30 dates with data |
| Seeded values match the demo generator | True (402 of 402 values) |
| Dataset fingerprint (SHA-256 by day index) | `fc408cc5de76adae0d8dbb2ae909fcb62bdee61c7b4ca46e3bdb0c6e5ec39911` |

The fingerprint hashes (day index, metric, value) rather than calendar dates, so it stays the same on every run while the demo generator and its seed are unchanged.

## 4. Latency

All values in milliseconds.

| Measurement | n | median | p95 | min | max | mean | stdev |
|---|---:|---:|---:|---:|---:|---:|---:|
| **MCP tool latency**, successful measured calls | 100 | 10.408 | 11.569 | 10.150 | 12.456 | 10.571 | 0.441 |
| MCP tool latency, every measured attempt | 100 | 10.408 | 11.569 | 10.150 | 12.456 | 10.571 | 0.441 |
| MCP tool latency, warm-up calls (excluded above) | 10 | 10.416 | 49.609 | 10.128 | 81.193 | 17.546 | 22.365 |
| Server-side handler time (instrumented session) | 100 | 4.849 | 5.409 | 4.616 | 6.823 | 4.928 | 0.315 |
| Round trip in the instrumented session | 100 | 10.544 | 11.418 | 9.994 | 14.354 | 10.650 | 0.563 |
| SQLite ground-truth query, open connection | 100 | 0.139 | 0.201 | 0.138 | 0.253 | 0.148 | 0.023 |
| SQLite connect + query + close | 100 | 0.933 | 1.021 | 0.896 | 1.400 | 0.948 | 0.071 |

Measured-call outcomes, headline session: {'ok': 100}; instrumented session: {'ok': 100}. Every call's latency is in the JSON report.

| Server startup (excluded from tool latency) | headline session | instrumented session |
|---|---:|---:|
| Spawn to MCP initialized (process start, imports, initialize handshake) | 920.142 ms | 886.237 ms |
| First tools/list | 247.075 ms | 246.196 ms |
| Shutdown | 245.490 ms | 234.750 ms |

## 5. SQLite ground-truth comparison

Reference: `SELECT date, metric, value FROM daily_metrics WHERE date >= ? AND date <= ? ORDER BY date, metric` on a `mode=ro` connection, pivoted to one row per date. It does not use the tool's own query helper. Only serialization is normalized (an int and a float of equal value are equal); there is no tolerance, rounding or null coalescing.

- Responses checked (warm-up and measured, both sessions): 220; matched exactly: 220.
- Detail for the first measured call of the headline session: **PASS**

| Check | Result |
|---|---|
| Records expected / returned | 30 / 30 |
| Exact row matches | 30 |
| Missing records | 0 |
| Unexpected records | 0 |
| Dates outside the requested range | 0 |
| Duplicate dates | 0 |
| Value mismatches | 0 |
| Range echoes request | yes |
| Not truncated | yes |
| Summary days with data matches | yes |
| Text content equals structured content | yes |

| Metric | dates compared | matched | DB has a value | DB null and response null |
|---|---:|---:|---:|---:|
| heart_rate | 30 | 30 | 0 | 30 of 30 |
| hrv_ms | 30 | 30 | 0 | 30 of 30 |
| mood | 30 | 30 | 29 | 1 of 1 |
| **resting_heart_rate** | 30 | 30 | 30 | 0 of 0 |
| **sleep_hours** | 30 | 30 | 30 | 0 of 0 |
| steps | 30 | 30 | 30 | 0 of 0 |
| water_ml | 30 | 30 | 26 | 4 of 4 |
| weight_kg | 30 | 30 | 26 | 4 of 4 |
| workout_minutes | 30 | 30 | 29 | 1 of 1 |

## 6. Errors and limitations

Errors in this run: none. No call failed or timed out, and no check failed.

Isolation: personal database paths unchanged: True; temporary directory removed: True.

Limitations:

- One machine, one run, one client making sequential calls: no concurrency and no run-to-run variance estimate. Background load is not controlled; the load average at start is recorded.
- The dataset is the small 60-day demo. Latency on a multi-year personal database will differ, and this report does not extrapolate to one.
- The OS page cache is warm (the database was just written, and warm-up calls come first). Cold-cache disk reads are not measured.
- Each read_health_data call runs the server's database bootstrap (a writable connection and ensure_schema) before its read-only query. That is real per-call cost and is part of the measured tool latency.
- Server-side handler time comes from a separate, instrumented session, so it cannot be subtracted call-by-call from the headline round trips.
- The SQLite figures time the benchmark's own reference query in the benchmark process, not the server's query helper in the server process.
- fastmcp's client-side hydration of result.data is excluded (call_tool_mcp is used); a client that builds it spends extra time on top of these figures.
- No LLM is involved: none of these numbers is an assistant's end-to-end response time.
- server.py and init_db.py work out their default data directory at import time even when HEALTH_DB_PATH is set, which probes (and may create) the checkout's data/ directory. No database there is opened; the stat() check above covers the database files.
- Calendar dates depend on the run day (init_db.py --demo seeds the 60 days ending yesterday); the values are deterministic, as the fingerprint shows.
