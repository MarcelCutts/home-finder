# Collection, recovery and delivery review

The main risk was a home changing in several steps. An interruption between a
portal quote, a price revision and its alert could leave a combination that a
retry would never repair. Each observation batch now commits those decisions
together. A live merge also commits the change of ownership and any newly
selected rent together. No schema migration or historical backfill is needed.

## Local measurements

These are synthetic measurements on macOS arm64, Python 3.14.7 and SQLite
3.53.1. Both revisions ran in the same environment with temporary databases.
Each row reports the median of five untraced runs. The read counts come from
one separate traced warmup. They count SELECT statements, including image
queries, and exclude statements such as transaction controls.

| Workload | Original `51dd9c6` | Updated `d3ed551` | Reads before → after |
| --- | ---: | ---: | ---: |
| Collect 200 known listings | 247.81 ms | 8.47 ms | 2,402 → 6 |
| Load 500 homes for duplicate matching | 48.21 ms | 21.00 ms | 502 → 3 |
| Load 500 pending assessments | 42.35 ms | 16.77 ms | 501 → 2 |
| Select 75 of 500 pending assessments | 41.74 ms | 2.87 ms | 501 → 3 |
| Compare 100 unrelated gallery pairs | 469.86 ms | 3.64 ms | — |
| Compare 100 half-matching gallery pairs | 297.85 ms | 2.88 ms | — |
| Compare 100 identical gallery pairs | 24.16 ms | 1.49 ms | — |

The 200 receipts arrived in one callback. Commits fell from 603 to one. Real
runs can have many callbacks. Homes each had five gallery images in the storage
checks. The comparison checks used 20 precomputed hashes per gallery and a
fixed random seed. Image downloads, decoding, model latency and paid services
are outside these timings. Use the query counts and behavioral tests as
regression checks. Wall time depends on the host and filesystem cache.

### Reproduce the comparison

Run from the repository root with the development dependencies installed.
The [benchmark](../../scripts/benchmark_pipeline.py) ignores local settings,
blocks internet sockets, uses a temporary database and replaces the scraper
response. The optional baseline command uses the same benchmark and interpreter
with the old source tree.

```sh
uv sync --locked --all-extras --python 3.14.7
base=$(mktemp -d)
git archive 51dd9c6 src | tar -xf - -C "$base"
PYTHONPATH="$base/src" .venv/bin/python scripts/benchmark_pipeline.py
.venv/bin/python scripts/benchmark_pipeline.py
```

Two additional local experiments isolated the web and filesystem work.

- A FastAPI test client requested a page with 24 cards, 1,000 map markers
  and ten cached images plus thumbnails per home. Median response time across
  ten alternating requests after warmup fell from 102.92 ms to 8.94 ms.
  Only the route module varied. Both routes used the updated storage layer.
  Chromium separately checked lazy popups, missing thumbnails and late responses.
- Restoring 75 fully cached homes with 20 gallery URLs each took 83.71 ms
  before the single-scan change and 3.61 ms after it, across seven runs.
  With thumbnails present, the medians were 96.08 ms and 4.29 ms.
  Cache entries are checked again on the next call.

## Verification on the updated branch

| Check | Result |
| --- | --- |
| Python 3.14.7 with four pytest workers | 4,332 passed in 32.84 s |
| Python 3.14.7 with one process, inline snapshots and branch coverage | 4,332 passed in 110.65 s with 91.32% coverage |
| Python 3.11.14 with four pytest workers | 4,332 passed in 34.77 s |
| Chromium and the local test dashboard | 81 passed with two upstream WebSocket deprecation warnings |
| Ruff, formatting and strict mypy | Passed for application code and the benchmark. Ruff and formatting also passed for the tests |
| Source archive and wheel | Built with a clean build cache. The installed wheel reopened a synthetic database and passed SQLite integrity and foreign-key checks |

The original four-worker run took 247.39 s for 4,251 tests on Python 3.14.7.
The tests now track the SQLite connections they open instead of walking the
entire Python heap after each case. Source-delay tests verify the requested
intervals with a mock sleep function. Production pacing stays in place. The test timings
are single runs with the CI Hypothesis profile. They include local scheduling
and filesystem effects.

The local suites use synthetic homes and mock provider boundaries. No portal
qualification, paid analysis, owner-data migration, live Telegram send or
deployment was part of this review.

## What to check after changes

| Failure introduced in a local fixture | Expected result | Regression coverage |
| --- | --- | --- |
| Abort the alert insert during collection or consolidation | Retry preserves the original ownership and records one revision when it succeeds | [Receipts](../../tests/test_pipeline/test_observation_accounting.py), [merges](../../tests/test_pipeline/test_cross_run_consolidation.py) |
| Attach a portal that is already declared in older JSON | Keep the portal, its URL and any unexplained price bounds. Avoid a false new-platform alert | [Price history](../../tests/test_db/test_price_history.py), [merge safety](../../tests/test_db/test_merge_safety.py) |
| Archive and reopen a home while an alert is outstanding | Retain acknowledged parts and uncertain sends. A stopped event stays stopped | [Delivery recovery](../../tests/test_notifiers/test_delivery_recovery.py) |
| Mix new and interrupted assessments under a cap | Oldest pending home first, alternating while both queues have work. Count every deferral | [Queue reads](../../tests/test_db/test_assessment_batches.py), [recovery](../../tests/test_pipeline/test_recovery.py) |
| Damage a stored image or return invalid media alongside accepted details | Keep usable evidence and other homes. Leave original rows available for inspection | [Stored media](../../tests/test_db/test_assessment_batches.py), [cache](../../tests/test_utils/test_image_cache.py) |
| Load an older stringified assessment, a truncated assessment or an oversized page number | Display valid evidence consistently, hide unsupported scores and return a valid page | [Filters and navigation](../../tests/test_web/test_filter_navigation.py) |

## Implementation references

- Grouping related writes reduces commit overhead. Keeping all reads and
  writes on the owning connection gives the operation a consistent view.
  [SQLite transactions and performance](https://www.sqlite.org/faq.html#q19)
  and [SQLite isolation](https://www.sqlite.org/isolation.html) describe both
  properties. [aiosqlite](https://aiosqlite.omnilib.dev/en/stable/) queues work
  per connection, so reducing repeated queries also reduces worker round trips.
- The 500-ID groups stay below [SQLite's historical parameter limit](https://www.sqlite.org/limits.html#max_variable_number).
  [JSON table functions](https://www.sqlite.org/json1.html#jeach) let a large
  exclusion set use one parameter. [Lazy CASE expressions](https://www.sqlite.org/lang_expr.html#the_case_expression)
  protect JSON reads from malformed input.
- [Python timeout contexts](https://docs.python.org/3.14/library/asyncio-task.html#asyncio.Timeout.expired)
  distinguish an expired wall-clock allowance from a timeout raised inside the
  provider. The [uvloop release notes](https://github.com/MagicStack/uvloop/releases/tag/v0.23.0)
  document the coroutine check that replaced the deprecated Python API.
- [Integer bit counts](https://docs.python.org/3.14/library/stdtypes.html#int.bit_count)
  measure differing hash bits after XOR. [Directory entries](https://docs.python.org/3.14/library/os.html#os.DirEntry)
  provide file metadata during one scan. Both optimizations keep ordering and
  duplicate behavior covered by tests.
- [Leaflet popup callbacks](https://leafletjs.com/reference-1.9.4.html#layer-bindpopup)
  defer popup construction until needed. [DOM connection state](https://developer.mozilla.org/en-US/docs/Web/API/Node/isConnected)
  lets a dismissed or replaced card ignore a late fetch result.
- The notification path retains [Telegram's pacing guidance](https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this)
  and server-provided [retry delays](https://core.telegram.org/bots/api#responseparameters).
  A stored suppression has no outbound call to pace.
