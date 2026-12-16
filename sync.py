import argparse
import asyncio
import re
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from threading import Lock
from time import perf_counter

import httpx
from sqlalchemy import and_, case, event, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from metacritic.client import MetacriticClient
from metacritic.aliases import SLUG_ALIASES, canonicalize_slug
from metacritic.discovery import SEASON_URL_PATTERN, discover_calendar_shows
from metacritic.database import (
    DateEnrichmentRecord,
    SessionLocal,
    SeasonRecord,
    ShowRecord,
    init_db,
    refresh_now,
    MovieRecord
)

TV_REFRESH_CONCURRENCY = 5
TV_REFRESH_RETRIES = 2
TV_WRITE_BATCH = 20
LOOKUP_BATCH = 500
UPSERT_BATCH = 75
TV_REFRESH_FRESHNESS_HOURS = 6

active_refresh_metrics = ContextVar("active_refresh_metrics", default=None)
refresh_listener_lock = Lock()


def database_counter(name):
    def record(*args):
        metrics = active_refresh_metrics.get()
        if metrics is not None:
            metrics.database[name] += 1
    return record


DATABASE_EVENTS = (
    ("before_cursor_execute", database_counter("statements")),
    ("commit", database_counter("commits")),
    ("rollback", database_counter("rollbacks")),
    ("checkout", database_counter("checkouts")),
    ("connect", database_counter("connects")),
)
RETRYABLE_STATUS_CODES = {
    429,
    500,
    502,
    503,
    504,
}

FULL_DATE_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}$"
)

MONTH_DATE_PATTERN = re.compile(
    r"^\d{4}-\d{2}$"
)

YEAR_DATE_PATTERN = re.compile(
    r"^\d{4}$"
)


class RefreshMetrics:
    """Request timings are cumulative service time, not parallel wall time."""
    def __init__(self):
        self.seconds = defaultdict(float)
        self.requests = defaultdict(int)
        self.started = perf_counter()
        self.originals = {}
        self.database = dict(statements=0, commits=0, rollbacks=0, checkouts=0, connects=0)

    @contextmanager
    def stage(self, name):
        started = perf_counter()
        try:
            yield
        finally:
            self.seconds[name] += perf_counter() - started

    @contextmanager
    def track_database(self, bind):
        # Keep the listeners installed so overlapping refreshes never remove
        # a callback while another thread is dispatching database events.
        with refresh_listener_lock:
            for name, callback in DATABASE_EVENTS:
                if not event.contains(bind, name, callback):
                    event.listen(bind, name, callback)
        token = active_refresh_metrics.set(self)
        try:
            yield
        finally:
            active_refresh_metrics.reset(token)

    async def call(self, stage, function, *args, **kwargs):
        started = perf_counter()
        self.requests[stage] += 1
        try:
            return await function(*args, **kwargs)
        finally:
            self.seconds[stage] += perf_counter() - started

    def instrument(self, client):
        for name, stage in [("get_article", "calendar"), ("get_show", "show_discovery"),
                            ("get_seasons", "season_lists"), ("get_season_page", "enrichment")]:
            original = getattr(client, name)
            self.originals[name] = original
            async def wrapped(*args, _stage=stage, _original=original, **kwargs):
                return await self.call(_stage, _original, *args, **kwargs)
            setattr(client, name, wrapped)


def date_precision(
    value: str | None,
) -> int:
    if not isinstance(value, str):
        return 0
    for precision, pattern, suffix in (
        (3, FULL_DATE_PATTERN, ""), (2, MONTH_DATE_PATTERN, "-01"), (1, YEAR_DATE_PATTERN, "-01-01"),
    ):
        if pattern.fullmatch(value):
            try:
                date.fromisoformat(value + suffix)
            except ValueError:
                return 0
            return precision
    return 0


def is_full_date(value: str | None) -> bool:
    return date_precision(value) == 3


def dates_conflict(left: str | None, right: str | None) -> bool:
    """Two valid date periods conflict if they do not overlap."""
    return bool(date_precision(left) and date_precision(right)
                and not left.startswith(right) and not right.startswith(left))


def extract_season_release_date(page: dict, season_id: int) -> str | None:
    """Use only the requested season item and its explicitly numbered first episode."""
    components = page.get("components")
    if not isinstance(components, list):
        return None
    for component in components:
        if not isinstance(component, dict):
            continue
        data = component.get("data")
        item = data.get("item") if isinstance(data, dict) else None
        if not isinstance(item, dict) or item.get("type") != "season" or str(item.get("id")) != str(season_id):
            continue
        premiere = item.get("premiereDate")
        if not date_precision(premiere):
            premiere = item.get("releaseDate")
        episodes = item.get("episodes")
        if not isinstance(episodes, list):
            return premiere if date_precision(premiere) else None
        for episode in episodes:
            if not isinstance(episode, dict) or str(episode.get("episodeNumber")) != "1":
                continue
            episode_date = episode.get("releaseDate")
            if date_precision(episode_date) > date_precision(premiere) and not dates_conflict(premiere, episode_date):
                return episode_date
        return premiere if date_precision(premiere) else None
    return None


def batches(values, size):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def bulk_upsert(session, model, rows, overrides=None):
    table = model.__table__
    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    key = list(table.primary_key.columns)
    for chunk in batches(rows, UPSERT_BATCH):
        statement = insert(table).values(chunk)
        updates = {name: statement.excluded[name] for name in chunk[0]
                   if name not in table.primary_key.columns}
        if overrides:
            updates.update(overrides(table, statement.excluded, chunk))
        changed = or_(*(table.c[name].is_distinct_from(value) for name, value in updates.items()))
        session.execute(statement.on_conflict_do_update(
            index_elements=key, set_=updates, where=changed,
        ))


def keep_precise_date(table, excluded, chunk, corrections):
    def precision(column):
        return case(
            (and_(func.length(column) == 10, column.regexp_match(FULL_DATE_PATTERN.pattern)), 3),
            (and_(func.length(column) == 7, column.regexp_match(MONTH_DATE_PATTERN.pattern)), 2),
            (and_(func.length(column) == 4, column.regexp_match(YEAR_DATE_PATTERN.pattern)), 1),
            else_=0,
        )
    expected = {row["id"]: corrections[row["id"]] for row in chunk if row["id"] in corrections}
    replace = [(table.c.premiere_date == case(expected, value=table.c.id), excluded.premiere_date)] if expected else []
    return {"premiere_date": case(
        *replace,
        (precision(table.c.premiere_date) > precision(excluded.premiere_date),
         table.c.premiere_date),
        else_=excluded.premiere_date,
    )}


def write_season_rows(session, results, now):
    seasons = {}
    attempts = {}
    corrections = {}
    for show_id, slug, result, enriched, checked, expected_dates in results:
        corrections.update(expected_dates)
        for season in result.data.items:
            score = season.critic_score_summary
            date = enriched.get(season.id) or season.premiere_date
            if not date_precision(date):
                date = None
            previous = seasons.get(season.id)
            if previous and date_precision(previous["premiere_date"]) > date_precision(date):
                date = previous["premiere_date"]
            seasons[season.id] = dict(
                id=season.id, show_id=show_id, show_slug=slug, season_number=season.season_number,
                season_slug=season.season_slug, premiere_date=date,
                metascore=score.score if score else None,
                review_count=score.review_count if score else None,
                positive_count=score.positive_count if score else None,
                neutral_count=score.neutral_count if score else None,
                negative_count=score.negative_count if score else None,
            )
        attempts.update({season_id: dict(season_id=season_id, source_date=date, checked_at=now)
                         for season_id, date in checked.items()})
    # A deterministic key order reduces lock conflicts between overlapping refreshes.
    bulk_upsert(session, SeasonRecord, [seasons[key] for key in sorted(seasons)],
                lambda table, excluded, chunk: keep_precise_date(table, excluded, chunk, corrections))
    bulk_upsert(session, DateEnrichmentRecord, [attempts[key] for key in sorted(attempts)])


def save_show_seasons(session, show, result, enriched_dates=None,
                      enrichment_attempts=None, mark_refreshed=True):
    now = refresh_now()
    write_season_rows(session, [(show.id, show.slug, result, enriched_dates or {},
                                 enrichment_attempts or {}, {})], now)
    if mark_refreshed:
        show.seasons_fetched = True
        show.seasons_last_fetched = now
    session.commit()
    # Core upserts bypass the ORM identity map, including for legacy callers.
    for record in list(session.identity_map.values()):
        if isinstance(record, (SeasonRecord, DateEnrichmentRecord)):
            session.expire(record)
    return len(result.data.items)


async def refresh_database(function, *args):
    # SQLite in-memory databases may be scoped to the caller's thread.
    # Each PostgreSQL worker opens and closes its own Session.
    if SessionLocal.kw["bind"].dialect.name == "postgresql":
        worker = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await asyncio.gather(worker, return_exceptions=True)
            raise
    return function(*args)


async def fetch_show_seasons(
    mc: MetacriticClient,
    semaphore: asyncio.Semaphore,
    show_id: int,
    title: str,
    slug: str,
    date_cache=None,
    force=False,
):
    async with semaphore:
        for attempt in range(
            TV_REFRESH_RETRIES + 1
        ):
            try:
                result = await mc.get_seasons(
                    slug
                )

                enriched_dates = {}
                enrichment_attempts = {}
                date_corrections = {}
                enrichment_failed = False

                for season in result.data.items:
                    if is_full_date(
                        season.premiere_date
                    ):
                        continue

                    if not season.season_slug:
                        continue

                    cached = (date_cache or {}).get(season.id)
                    stored, source, checked = cached or (None, None, None)
                    conflict = dates_conflict(stored, season.premiere_date)
                    if not force and not conflict:
                        if is_full_date(stored):
                            continue
                        if source == season.premiere_date and checked and refresh_now() - checked < timedelta(days=30):
                            continue
                    try:
                        page = await mc.get_season_page(
                            slug,
                            season.season_slug,
                        )

                        enriched_date = (
                            extract_season_release_date(
                                page, season.id
                            )
                        )

                        enrichment_attempts[season.id] = season.premiere_date
                        if enriched_date and not dates_conflict(season.premiere_date, enriched_date):
                            if date_precision(enriched_date) >= date_precision(season.premiere_date):
                                enriched_dates[season.id] = enriched_date
                            if conflict and dates_conflict(stored, enriched_date):
                                date_corrections[season.id] = stored

                    except Exception as error:
                        enrichment_failed = True
                        # Save useful data, but leave the show due for retry.
                        print(
                            f"  ! Could not enrich "
                            f"{title} "
                            f"{season.season_slug}: "
                            f"{type(error).__name__}"
                        )

                return {
                    "show_id": show_id,
                    "title": title,
                    "slug": slug,
                    "result": result,
                    "enriched_dates": enriched_dates,
                    "enrichment_attempts": enrichment_attempts,
                    "date_corrections": date_corrections,
                    "enrichment_failed": enrichment_failed,
                    "status": 200,
                    "error": None,
                }

            except httpx.HTTPStatusError as error:
                status = (
                    error.response.status_code
                )

                if (
                    status
                    in RETRYABLE_STATUS_CODES
                    and attempt
                    < TV_REFRESH_RETRIES
                ):
                    await asyncio.sleep(
                        1 * (2 ** attempt)
                    )

                    continue

                return {
                    "show_id": show_id,
                    "title": title,
                    "slug": slug,
                    "result": None,
                    "status": status,
                    "error": error,
                }

            except Exception as error:
                if attempt < TV_REFRESH_RETRIES:
                    await asyncio.sleep(
                        1 * (2 ** attempt)
                    )

                    continue

                return {
                    "show_id": show_id,
                    "title": title,
                    "slug": slug,
                    "result": None,
                    "status": None,
                    "error": error,
                }


def load_date_cache(show_ids):
    cache = {}
    with SessionLocal() as session:
        for chunk in batches(show_ids, LOOKUP_BATCH):
            rows = session.execute(select(
                SeasonRecord.id, SeasonRecord.premiere_date,
                DateEnrichmentRecord.source_date, DateEnrichmentRecord.checked_at,
            ).outerjoin(DateEnrichmentRecord).where(SeasonRecord.show_id.in_(chunk)))
            cache.update({season_id: (premiere, source, checked)
                          for season_id, premiere, source, checked in rows})
    return cache


def commit_show_batch(fetched):
    ids = sorted({item["show_id"] for item in fetched})
    with SessionLocal.begin() as session:
        shows = dict(session.execute(select(ShowRecord.id, ShowRecord.slug)
                     .where(ShowRecord.id.in_(ids)).order_by(ShowRecord.id).with_for_update()).all())
        now = refresh_now()
        write_season_rows(session, [
            (item["show_id"], shows[item["show_id"]], item["result"],
             item["enriched_dates"], item["enrichment_attempts"], item["date_corrections"])
            for item in fetched if item["show_id"] in shows
        ], now)
        refreshed = [item["show_id"] for item in fetched
                     if item["show_id"] in shows and not item["enrichment_failed"]]
        if refreshed:
            session.execute(update(ShowRecord).where(ShowRecord.id.in_(refreshed))
                            .values(seasons_fetched=True, seasons_last_fetched=now))
    return set(shows)


def persist_show_batch(fetched):
    try:
        return commit_show_batch(fetched)
    except Exception as error:
        print(f"  ✗ Database error: {type(error).__name__}")
        if len(fetched) == 1:
            return set()
        # The failed transaction has rolled back. Keep saving valid shows, as
        # with the old per-show transactions, without spending a savepoint per show.
        saved = set()
        for item in fetched:
            saved.update(persist_show_batch([item]))
        return saved


async def refresh_show_batch(mc, shows, metrics, force=False, progress=None):
    if not shows:
        return 0, 0

    with metrics.stage("date_cache_load"):
        date_cache = await refresh_database(load_date_cache, [show.id for show in shows])
    semaphore = asyncio.Semaphore(TV_REFRESH_CONCURRENCY)
    tasks = [
        asyncio.create_task(fetch_show_seasons(
            mc, semaphore, show.id, show.title, show.slug, date_cache, force
        ))
        for show in shows
    ]

    success_count = failure_count = 0
    pending = []

    async def flush():
        nonlocal success_count, failure_count
        with metrics.stage("database_writes"):
            saved = await refresh_database(persist_show_batch, pending)
        for item in pending:
            if item["show_id"] in saved:
                metrics.requests["enriched_dates"] += len(item["enriched_dates"])
                if not item["enrichment_failed"]:
                    success_count += 1
                    continue
            failure_count += 1
        pending.clear()

    try:
        with metrics.stage("season_refresh_wall"):
            for index, task in enumerate(asyncio.as_completed(tasks), 1):
                fetched = await task
                if progress:
                    progress(f"TV shows: {index}/{len(tasks)} — {fetched['title']}")
                if fetched["status"] == 200:
                    pending.append(fetched)
                    if len(pending) == TV_WRITE_BATCH:
                        await flush()
                else:
                    failure_count += 1
                    status = fetched["status"] or type(fetched["error"]).__name__
                    print(f"  ✗ {fetched['title']}: {status}")
            if pending:
                await flush()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    return success_count, failure_count


async def sync_seasons(
    limit: int | None = None,
    refresh_year: int | None = None,
):
    init_db()
    mc = MetacriticClient()

    try:
        with SessionLocal() as session:

            if refresh_year is not None:
                # Refresh any show for which we already know about
                # at least one season in the requested year.
                #
                # LIKE is intentional because Metacritic sometimes
                # gives us partial dates such as "2026" or "2026-10".
                query = (
                    session.query(ShowRecord)
                    .join(
                        SeasonRecord,
                        SeasonRecord.show_id == ShowRecord.id,
                    )
                    .filter(
                        SeasonRecord.premiere_date.like(
                            f"{refresh_year}%"
                        )
                    )
                    .distinct()
                    .order_by(ShowRecord.id)
                )

                mode_description = (
                    f"shows with known {refresh_year} seasons"
                )

            else:
                query = (
                    session.query(ShowRecord)
                    .filter(
                        ShowRecord.seasons_fetched == False
                    )
                    .order_by(ShowRecord.id)
                )

                mode_description = "unfetched shows"

            if limit is not None:
                query = query.limit(limit)

            shows = query.all()

            print(
                f"{len(shows)} {mode_description} "
                f"to process.\n"
            )

            for index, show in enumerate(shows, start=1):
                print(
                    f"[{index}/{len(shows)}] "
                    f"{show.title} ({show.slug})"
                )

                try:
                    result = await mc.get_seasons(
                        show.slug
                    )

                    count = save_show_seasons(
                        session,
                        show,
                        result,
                    )

                    print(
                        f"  ✓ Saved/updated {count} seasons"
                    )

                except httpx.HTTPStatusError as error:
                    status = error.response.status_code

                    if status == 404:
                        show.seasons_fetched = True
                        show.seasons_last_fetched = refresh_now()

                        session.commit()

                        print("  - No season list (404)")

                    else:
                        session.rollback()
                        print(f"  ✗ HTTP {status}")

                except Exception as error:
                    session.rollback()

                    print(
                        f"  ✗ "
                        f"{type(error).__name__}: {error}"
                    )

                await asyncio.sleep(0.2)

    finally:
        await mc.close()


def calendar_shows(slugs):
    with SessionLocal() as session:
        return {
            show.slug: show
            for chunk in batches(slugs, LOOKUP_BATCH)
            for show in session.scalars(select(ShowRecord).where(ShowRecord.slug.in_(chunk)))
        }


def store_discovered_show(item):
    with SessionLocal.begin() as session:
        bulk_upsert(session, ShowRecord, [dict(
            id=item["id"], title=item["title"], slug=item["slug"],
            premiere_year=item.get("premiereYear"),
        )])
        return session.get(ShowRecord, item["id"])


def select_refresh_shows(years, candidates, calendar_urls, limit, force):
    candidates = candidates.copy()
    year_show_ids = set()
    memberships = 0
    with SessionLocal() as session:
        prefix = func.substr(SeasonRecord.premiere_date, 1, 4)
        queries = [
            select(ShowRecord, prefix).join(SeasonRecord).where(prefix.in_(chunk)).distinct()
            for chunk in batches([str(year) for year in years if len(str(year)) == 4], LOOKUP_BATCH)
        ]
        # Retain the legacy prefix match for unusual, non-four-digit CLI years.
        queries.extend(
            select(ShowRecord, func.min(SeasonRecord.premiere_date)).join(SeasonRecord)
            .where(SeasonRecord.premiere_date.like(f"{year}%")).group_by(ShowRecord.id)
            for year in years if len(str(year)) != 4
        )
        for query in queries:
            for show, _ in session.execute(query):
                memberships += 1
                year_show_ids.add(show.id)
                candidates[show.id] = show

        latest = {}
        advertised = set()
        if not force and candidates:
            for chunk in batches(sorted(candidates), LOOKUP_BATCH):
                latest.update(session.execute(select(
                    SeasonRecord.show_id, func.max(SeasonRecord.premiere_date),
                ).where(SeasonRecord.show_id.in_(chunk)).group_by(SeasonRecord.show_id)).all())

            advertised_keys = {
                (canonicalize_slug(match[1]), match[2])
                for url in calendar_urls
                if (match := SEASON_URL_PATTERN.fullmatch(url))
            }
            slugs = {slug for slug, _ in advertised_keys}
            slugs.update(alias for alias in SLUG_ALIASES if canonicalize_slug(alias) in slugs)
            for chunk in batches(sorted(slugs), LOOKUP_BATCH):
                known = session.execute(select(SeasonRecord.show_slug, SeasonRecord.season_slug)
                                        .where(SeasonRecord.show_slug.in_(chunk)).distinct())
                advertised_keys.difference_update((canonicalize_slug(slug), season) for slug, season in known)
            advertised = {slug for slug, _ in advertised_keys}

        now = refresh_now()
        shows = sorted(
            (show for show in candidates.values() if needs_refresh(
                show, None if show.slug in advertised else latest.get(show.id), now, force
            )), key=lambda show: show.id,
        )
    available = len(shows)
    if limit is not None:
        shows = shows[:limit]
    return shows, len(candidates), len(candidates) - available, available - len(shows), memberships - len(year_show_ids)


def freshness_window(premiere, now):
    # Partial dates use the latest possible day, avoiding premature aging.
    import calendar
    try:
        if len(premiere) == 4:
            premiere += "-12-31"
        elif len(premiere) == 7:
            year, month = map(int, premiere.split("-"))
            premiere += f"-{calendar.monthrange(year, month)[1]:02d}"
        age = (now.date() - datetime.strptime(premiere, "%Y-%m-%d").date()).days
    except (ValueError, TypeError):
        age = 0
    if age <= 30:
        return timedelta(hours=6)
    if age <= 90:
        return timedelta(hours=24)
    if age <= 365:
        return timedelta(days=7)
    return timedelta(days=30)


def needs_refresh(show, premiere, now, force=False):
    return (force or not show.seasons_fetched or show.seasons_last_fetched is None
            or now - show.seasons_last_fetched >= freshness_window(premiere, now))


async def refresh(year: int, limit=None, force=False, years=None, progress=None):
    years = sorted(set(years if years is not None else [year]))
    if not years:
        raise ValueError("Select at least one year")
    metrics = RefreshMetrics()
    mc = MetacriticClient()
    metrics.instrument(mc)
    try:
        with metrics.track_database(SessionLocal.kw["bind"]):
            with metrics.stage("schema_initialization"):
                await refresh_database(init_db)
            with metrics.stage("calendar_discovery"):
                if progress:
                    progress("TV: discovering premiere calendars…")
                discovery = await discover_calendar_shows(mc)

            candidates = {}
            discovery_failures = 0
            with metrics.stage("show_discovery_total"):
                slugs = sorted({canonicalize_slug(slug) for slug in discovery["show_slugs"]})
                with metrics.stage("calendar_show_lookup"):
                    known = await refresh_database(calendar_shows, slugs)
                for slug in slugs:
                    show = known.get(slug)
                    if show is None:
                        try:
                            response = await mc.get_show(slug)
                            with metrics.stage("discovered_show_writes"):
                                show = await refresh_database(store_discovered_show, response["data"]["item"])
                            known[show.slug] = show
                        except Exception as error:
                            discovery_failures += 1
                            print(f"  ✗ Could not add {slug}: {type(error).__name__}")
                            continue
                    candidates[show.id] = show

            with metrics.stage("candidate_selection"):
                calendar_urls = discovery.get("current_urls", set()) | discovery.get("archive_urls", set())
                shows, candidate_count, skipped, deferred, duplicates = await refresh_database(
                    select_refresh_shows, years, candidates, calendar_urls, limit, force
                )
            successes, failures = await refresh_show_batch(mc, shows, metrics, force, progress)
            summary = dict(candidate_shows=candidate_count, skipped_shows=skipped,
                deferred_shows=deferred, duplicate_year_memberships=duplicates,
                successes=successes, failures=failures + discovery_failures,
                http_requests=sum(v for k, v in metrics.requests.items() if k != "enriched_dates"),
                enriched_dates=metrics.requests["enriched_dates"],
                duration=perf_counter() - metrics.started,
                requests=dict(metrics.requests), timings=dict(metrics.seconds), database=metrics.database)
            print("TV refresh summary:", summary)
            return summary
    finally:
        for name, original in metrics.originals.items():
            setattr(mc, name, original)
        await mc.close()


def save_movies(movies):
    rows = []
    now = refresh_now()
    for movie_id in sorted(movies):
        movie = movies[movie_id]
        score = movie.critic_score_summary
        rows.append(dict(
            id=movie.id, title=movie.title, slug=movie.slug,
            release_year=movie.premiere_year, release_date=movie.release_date,
            metascore=score.score if score else None,
            review_count=score.review_count if score else None,
            positive_count=score.positive_count if score else None,
            neutral_count=score.neutral_count if score else None,
            negative_count=score.negative_count if score else None,
            last_fetched=now,
        ))
    with SessionLocal.begin() as session:
        bulk_upsert(session, MovieRecord, rows)


async def sync_movies(year: int, *, upcoming_cache=None):
    await refresh_database(init_db)
    mc = MetacriticClient()

    try:
        print(
            f"Crawling {year} movies "
            f"newest → oldest..."
        )

        newest_first = await mc.get_all_movies(
            year=year,
            sort_by="-releaseDate",
        )

        print(
            f"\nCrawling {year} movies "
            f"oldest → newest..."
        )

        oldest_first = await mc.get_all_movies(
            year=year,
            sort_by="releaseDate",
        )

        newest_by_id = {
            movie.id: movie
            for movie in newest_first
        }

        oldest_by_id = {
            movie.id: movie
            for movie in oldest_first
        }

        combined = {
            **newest_by_id,
            **oldest_by_id,
        }

        # Coming-soon Finder ignores year bounds. Share its pages only within
        # this refresh, so each new run picks up pre-release review changes.
        if year >= date.today().year:
            if upcoming_cache is None:
                upcoming_cache = {}
            if "items" not in upcoming_cache:
                upcoming_cache["items"] = await mc.get_all_movies(
                    year=year, sort_by="releaseDate", upcoming=True,
                )
            for movie in upcoming_cache["items"]:
                if movie.premiere_year == year:
                    combined.setdefault(movie.id, movie)

        print()
        print(
            f"Newest-first unique: "
            f"{len(newest_by_id)}"
        )

        print(
            f"Oldest-first unique: "
            f"{len(oldest_by_id)}"
        )

        print(
            f"Combined unique:     "
            f"{len(combined)}"
        )

        await refresh_database(save_movies, combined)

        print(
            f"\nSaved {len(combined)} "
            f"{year} movies."
        )

        return len(combined)

    finally:
        await mc.close()

async def refresh_tv(years, limit=None, force=False, progress=None):
    """Refresh TV once across all selected years, preserving show deduplication."""
    started = perf_counter()
    years = sorted(set(years))
    if not years:
        raise ValueError("Select at least one year")
    summary = await refresh(year=years[0], years=years, limit=limit,
                            force=force, progress=progress)
    summary.update(years=years, total_duration=perf_counter() - started)
    return summary


async def refresh_movies(years, progress=None):
    """Sync each selected movie year once using the existing two-way Finder crawl."""
    started = perf_counter()
    years = sorted(set(years))
    if not years:
        raise ValueError("Select at least one year")
    movie_counts = {}
    upcoming_cache = {}
    for index, movie_year in enumerate(years, start=1):
        if progress:
            progress(f"Movies: refreshing {movie_year} ({index}/{len(years)} years)…")
        movie_counts[movie_year] = await sync_movies(movie_year, upcoming_cache=upcoming_cache)
    return dict(years=years, movies_updated=sum(movie_counts.values()),
                movies_by_year=movie_counts, failures=0,
                total_duration=perf_counter() - started)


async def refresh_all(
    year: int,
    limit: int | None = None,
    force: bool = False,
    years=None,
    progress=None,
):
    """Combined refresh retained for the CLI and explicit combined workflows."""
    started = perf_counter()
    years = sorted(set(years if years is not None else [year]))
    summary = await refresh_tv(years, limit=limit, force=force, progress=progress)
    movies = await refresh_movies(years, progress=progress)
    summary.update(movies_updated=movies["movies_updated"],
                   movies_by_year=movies["movies_by_year"],
                   failures=summary.get("failures", 0) + movies["failures"],
                   total_duration=perf_counter() - started)
    print("Refresh complete.")
    return summary

async def sync_movie_range(
    start_year: int,
    end_year: int,
):
    if start_year > end_year:
        raise ValueError(
            "Start year must be before end year."
        )

    return await refresh_movies(range(start_year, end_year + 1))


async def fetch_backfill_date(mc, season_id, show_slug, season_slug):
    """Fetch one season date, retrying transient backend failures."""
    for attempt in range(TV_REFRESH_RETRIES + 1):
        try:
            page = await mc.get_season_page(
                canonicalize_slug(show_slug), season_slug,
            )
            return season_id, extract_season_release_date(page, season_id), None
        except (httpx.HTTPStatusError, httpx.RequestError) as error:
            retryable = (
                isinstance(error, httpx.RequestError)
                or error.response.status_code in RETRYABLE_STATUS_CODES
            )
            if retryable and attempt < TV_REFRESH_RETRIES:
                await asyncio.sleep(2 ** attempt)
                continue
            return season_id, None, error
        except Exception as error:
            return season_id, None, error


async def backfill_dates(start_year: int, end_year: int):
    """Enrich known partial TV dates in an inclusive year range."""
    if not 1 <= start_year <= end_year <= 9999:
        raise ValueError("Years must satisfy 1 <= START_YEAR <= END_YEAR <= 9999.")

    init_db()
    with SessionLocal() as session:
        rows = session.query(
            SeasonRecord.id,
            SeasonRecord.show_slug,
            SeasonRecord.season_slug,
            SeasonRecord.premiere_date,
        ).order_by(SeasonRecord.id).all()

    candidates = [
        (row.id, row.show_slug, row.season_slug)
        for row in rows
        if date_precision(row.premiere_date) in (1, 2)
        and start_year <= int(row.premiere_date[:4]) <= end_year
        and row.show_slug and row.season_slug
    ]
    counts = {"updated": 0, "unchanged": 0, "failed": 0}
    print(f"Backfilling {len(candidates)} partial TV season date(s).")
    mc = MetacriticClient()
    try:
        # Bounded batches also bound task creation. Workers never use a Session.
        for offset in range(0, len(candidates), TV_REFRESH_CONCURRENCY):
            results = await asyncio.gather(*(
                fetch_backfill_date(mc, *candidate)
                for candidate in candidates[offset:offset + TV_REFRESH_CONCURRENCY]
            ))
            for season_id, enriched_date, error in results:
                if error is not None:
                    counts["failed"] += 1
                    print(f"  ! Season {season_id}: {type(error).__name__}: {error}")
                    continue
                with SessionLocal() as session:
                    record = session.get(SeasonRecord, season_id)
                    if (
                        record is not None
                        and date_precision(enriched_date)
                        > date_precision(record.premiere_date)
                    ):
                        record.premiere_date = enriched_date
                        session.commit()
                        counts["updated"] += 1
                    else:
                        counts["unchanged"] += 1
            print(f"Processed {min(offset + TV_REFRESH_CONCURRENCY, len(candidates))}/{len(candidates)}")
    finally:
        await mc.close()
    print("Backfill complete: " + ", ".join(
        f"{count} {name}" for name, count in counts.items()
    ))
    return counts


def parse_args():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of shows to process",
    )

    parser.add_argument(
        "--refresh-year",
        type=int,
        default=None,
        help=(
            "Refresh shows that already have a season "
            "in this year"
        ),
    )

    parser.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "Refresh TV seasons and movies "
            "for the selected year"
        ),
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Ignore the TV freshness window and "
            "refresh all candidate shows"
        ),
    )

    parser.add_argument(
        "--year",
        type=int,
        default=refresh_now().year,
        help="Year to refresh (default: current year)",
    )

    parser.add_argument(
        "--movies-year",
        type=int,
        default=None,
        help="Sync movies released in this year",
    )

    parser.add_argument(
        "--movies-range",
        nargs=2,
        type=int,
        metavar=("START_YEAR", "END_YEAR"),
        help="Sync movies for an inclusive range of years",
    )

    parser.add_argument(
        "--backfill-dates",
        nargs=2,
        type=int,
        metavar=("START_YEAR", "END_YEAR"),
        help="Enrich partial TV season dates in an inclusive year range",
    )

    args = parser.parse_args()
    if args.backfill_dates is not None:
        start_year, end_year = args.backfill_dates
        if not 1 <= start_year <= end_year <= 9999:
            parser.error("Years must satisfy 1 <= START_YEAR <= END_YEAR <= 9999.")
        if args.refresh or args.refresh_year is not None or args.movies_year is not None or args.movies_range is not None:
            parser.error("--backfill-dates cannot be combined with other sync modes")
    return args


if __name__ == "__main__":
    args = parse_args()

    if args.backfill_dates is not None:
        asyncio.run(backfill_dates(*args.backfill_dates))

    elif args.movies_range is not None:
        start_year, end_year = args.movies_range

        asyncio.run(
            sync_movie_range(
                start_year,
                end_year,
            )
        )

    elif args.movies_year is not None:
        asyncio.run(
            sync_movies(args.movies_year)
        )

    elif args.refresh:
        asyncio.run(
            refresh_all(
                year=args.year,
                limit=args.limit,
                force=args.force,
            )
        )

    else:
        asyncio.run(
            sync_seasons(
                limit=args.limit,
                refresh_year=args.refresh_year,
            )
        )
