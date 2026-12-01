# TV refresh investigation

Measured against a temporary SQLite backup of the local catalog, for 2024–2026.
No production data was changed and no live Metacritic crawl was performed.
The simulated httpx transport returned the stored season lists and empty calendar
and composer responses, with a 1 ms async delay per request. Thus this measures
request volume and local workflow overhead, not real network latency or current
calendar coverage. Calendar show-discovery requests were zero in this fixture;
actual discovery costs are reported by the runtime instrumentation.

| Operation | Calendar requests | Season lists | Enrichment requests | Wall seconds |
| --- | ---: | ---: | ---: | ---: |
| Legacy forced, one operation per year | 6 | 2260 | 317 | 4.95 |
| Legacy default six-hour freshness, one operation per year | 6 | 967 | 239 | 1.81 |
| Quick Refresh, combined years | 2 | 111 | 66 | 0.90 |
| Quick Refresh repeated immediately | 2 | 0 | 0 | 0.63 |

There were 1,629 unique candidate shows and 2,260 year memberships: 631
potential duplicate show fetches. The legacy freshness window suppresses some
of these unless forced, but still repeats discovery and candidate processing.
Quick Refresh skipped 1,518 shows on the original snapshot. Compared with the
legacy default, total requests fell from 1,212 to 179 (85%), with about 50% less
simulated wall time. Snapshot timestamps and real network conditions affect
these results; this is not a live-network speed guarantee.

Cumulative request service seconds (overlapping concurrent work): legacy
default season lists 6.45, enrichment 1.43, calendars 0.009. Sequential season
writes took 1.18 seconds. Quick Refresh: season lists 0.78, enrichment 0.37,
calendars 0.003, sequential writes 0.19. Show discovery took effectively zero
in this fixture because calendars were empty. No evidence warranted increasing
concurrency or changing the sequential write model.

The primary cost difference from movies is request granularity: movie Finder
pages contain up to 50 movies, while TV needs a request per show plus composer
requests for incomplete season dates. Previously composer requests also ran
when a precise date was already stored or a previous successful response had
no precise date.

Runtime TV summaries report candidate, skipped, deferred, duplicate membership,
HTTP request, enriched date, success/failure, duration, and stage timing metrics.
Request counts include retry attempts. Request times are cumulative and can
exceed wall time. Calendar and show-discovery total times include their local
processing; database_writes measures sequential season transactions.

Quick Refresh uses the most recent known premiere across all seasons. Partial
dates age from their latest possible date. Unknown dates, future dates, new
shows, and calendar-advertised seasons missing locally use six hours. The other
windows are 24 hours for 31–90 days, seven days for 91–365 days, and 30 days for
older premieres. Calendar discovery still runs every operation to find new
seasons for otherwise old shows.

Successful unresolved composer responses are cached for 30 days, invalidated
when the source date changes. Transport failures are not cached. Precise local
dates need no enrichment. Full Refresh bypasses both freshness and enrichment
caches, but never downgrades precise dates. The cache is an additive SQLite
table created by init_db; no existing columns or rows need migration.

Each tab derives its inclusive refresh years from its own viewing period. TV
buttons call refresh_tv(years, force=False); Movies buttons call
refresh_movies(years). Only TV offers Full Refresh. Both reuse the existing
fetching and persistence paths. Their summaries, cache invalidation, progress,
and errors are independent. Movie sync still uses both Finder sort directions.

refresh_all remains the combined entry point for CLI --refresh --year and
--force, composing the two content-specific functions. --movies-year,
--movies-range, --refresh-year, and --backfill-dates remain supported.

Validation: unittest discovery (28 tests), compileall, and git diff --check.
Tests cover freshness boundaries, deduplication, unresolved enrichment caching,
force bypass, calendar-advertised new seasons, precise-date reuse, failures,
CLI dispatch, and the existing movie/date-range UI and backfill behavior.
Tab-button integration tests exercise real client/sync code with an in-memory
HTTP transport and record SQL writes to verify content isolation. TV refresh
makes no movie requests or writes; movie refresh makes no TV requests or writes.
Each operation should be faster than a combined refresh because it omits the
other dataset, with no changes to per-dataset concurrency or fetching behavior.

## Remote PostgreSQL refresh benchmark

The baseline and optimized paths ran on local PostgreSQL 16 in separate
disposable schemas. The fixture modeled 240 known shows and 1,920 seasons
with 64-bit Metacritic IDs, three newly discovered calendar shows, partial
premiere dates, and TV membership in 2024–2026. A fixed clock made 120 known
shows due. Mocked Metacritic calls slept for 25 ms. The fixture overlapped the two
calendar calls. SQLAlchemy hooks added
12 ms per statement, commit, and rollback to simulate database latency.
The schema was already initialized and the pool was warm at the start of each
run. The benchmark excludes initial schema creation and pool health checks
from the counts and uses no live Metacritic requests or production database.

| Quick Refresh | Before | After |
| --- | ---: | ---: |
| Wall time | 38.51 s | 1.37 s |
| SQL statements | 2,350 | 51 |
| Commits | 126 | 10 |
| Rollbacks | 0 | 3 |
| Pool checkouts | 126 | 13 |
| New physical connections | 0 | 0 |
| HTTP requests | 152 | 152 |
| Successful shows | 123 | 123 |

On an immediate repeat, all 243 shows were skipped. Wall time fell from
3.92 s to 0.12 s and SQL statements from 250 to 4. Each version made
two calendar requests and zero commits on that repeat.

| Quick Refresh stage | Before | After |
| --- | ---: | ---: |
| Calendar fetch and parsing | 0.03 s | 0.03 s |
| Calendar show lookup, missing-show fetches, and writes | 4.00 s | 0.25 s |
| Candidate selection and freshness | 0.13 s | 0.07 s |
| Enrichment cache load | 0.04 s | 0.03 s |
| Season refresh including HTTP and writes | 34.31 s | 0.99 s |
| Season writes and commits (within season refresh) | 34.26 s | 0.86 s |

Both quick runs made two calendar requests, three show discovery requests,
123 season-list requests, and 24 enrichment requests. Cumulative season-list
and enrichment time fell from 141.02 s and 26.81 s to 3.22 s and 0.63 s.
These sums overlap across requests and include time when the event loop could
not resume a ready request. They are larger than wall time and do not measure
Metacritic server response times.

Calendar slugs and selected-year candidates are now looked up in batches. The
enrichment cache loads only for shows that will be refreshed, and a fully
skipped run avoids that query. Season and enrichment upserts use bounded
multi-row statements. Upserts keep the more precise premiere date even if a
concurrent writer improved it after the cache was loaded. The TV write path
commits up to 20 successful season-list results per transaction and retries
individual shows after a batch rollback. Enrichment transport failures still
save useful season data while leaving the show due. Movie writes use the same
bulk upsert helper through their separate refresh path.

PostgreSQL work runs off the asyncio event loop using short-lived sessions
and the existing connection pool. The three rollbacks in the optimized run
closed read transactions. HTTP concurrency stayed at five. Runtime TV
summaries include statement, commit, rollback, pool checkout, and physical
connect counts, as well as discovery, candidate, cache, write, and HTTP
timings. The wall-time improvement applies to this latency model and fixture.

Validation ran all 49 tests with PostgreSQL integration enabled. The tests
cover SQL and commit counts, the skipped path, batch failure isolation, and
off-loop PostgreSQL execution in addition to the existing freshness,
enrichment, and separate TV and movie refresh cases.
