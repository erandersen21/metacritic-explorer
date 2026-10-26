import argparse
import asyncio
import re
from datetime import datetime, timedelta

import httpx

from metacritic.client import MetacriticClient
from metacritic.aliases import canonicalize_slug
from metacritic.discovery import discover_calendar_shows
from metacritic.database import (
    SessionLocal,
    SeasonRecord,
    ShowRecord,
    init_db,
    MovieRecord
)

TV_REFRESH_CONCURRENCY = 5
TV_REFRESH_RETRIES = 2
TV_REFRESH_FRESHNESS_HOURS = 6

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


def date_precision(
    value: str | None,
) -> int:
    if not isinstance(value, str) or not value:
        return 0

    if FULL_DATE_PATTERN.fullmatch(value):
        return 3

    if MONTH_DATE_PATTERN.fullmatch(value):
        return 2

    if YEAR_DATE_PATTERN.fullmatch(value):
        return 1

    return 0


def is_full_date(
    value: str | None,
) -> bool:
    return date_precision(value) == 3


def extract_season_release_date(
    page: dict,
) -> str | None:
    components = page.get("components") or []
    if not isinstance(components, list):
        return None

    def component_item(component):
        if not isinstance(component, dict):
            return {}
        data = component.get("data")
        if not isinstance(data, dict):
            return {}
        item = data.get("item")
        return item if isinstance(item, dict) else {}

    if components:
        release_date = component_item(components[0]).get("releaseDate")
        if is_full_date(release_date):
            return release_date

    # Only episode one is evidence of the premiere; later episodes are not.
    for component in components:
        episodes = component_item(component).get("episodes")
        if not isinstance(episodes, list) or not episodes:
            continue
        episode = episodes[0]
        if not isinstance(episode, dict):
            continue
        release_date = episode.get("releaseDate")
        if is_full_date(release_date):
            return release_date
    return None


def save_show_seasons(
    session,
    show: ShowRecord,
    result,
    enriched_dates: dict[int, str]
    | None = None,
) -> int:
    if enriched_dates is None:
        enriched_dates = {}

    for season in result.data.items:
        score = season.critic_score_summary

        premiere_date = (
            enriched_dates.get(season.id)
            or season.premiere_date
        )

        # Never overwrite a precise date we already
        # discovered with a less precise value from
        # /seasons/web on a future refresh.
        if not is_full_date(
            premiere_date
        ):
            existing = session.get(
                SeasonRecord,
                season.id,
            )

            if (
                existing is not None
                and date_precision(
                    existing.premiere_date
                )
                > date_precision(
                    premiere_date
                )
            ):
                premiere_date = (
                    existing.premiere_date
                )

        record = SeasonRecord(
            id=season.id,
            show_id=show.id,
            show_slug=show.slug,
            season_number=season.season_number,
            season_slug=season.season_slug,
            premiere_date=premiere_date,
            metascore=(
                score.score
                if score else None
            ),
            review_count=(
                score.review_count
                if score else None
            ),
            positive_count=(
                score.positive_count
                if score else None
            ),
            neutral_count=(
                score.neutral_count
                if score else None
            ),
            negative_count=(
                score.negative_count
                if score else None
            ),
        )

        session.merge(record)

    show.seasons_fetched = True
    show.seasons_last_fetched = datetime.now()

    session.commit()

    return len(result.data.items)


async def fetch_show_seasons(
    mc: MetacriticClient,
    semaphore: asyncio.Semaphore,
    show_id: int,
    title: str,
    slug: str,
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

                for season in result.data.items:
                    if is_full_date(
                        season.premiere_date
                    ):
                        continue

                    if not season.season_slug:
                        continue

                    try:
                        page = await mc.get_season_page(
                            slug,
                            season.season_slug,
                        )

                        enriched_date = (
                            extract_season_release_date(
                                page
                            )
                        )

                        if enriched_date:
                            enriched_dates[
                                season.id
                            ] = enriched_date

                    except Exception as error:
                        # A failed enrichment should not make
                        # the entire show's refresh fail.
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


async def refresh_show_batch(
    session,
    mc: MetacriticClient,
    shows: list[ShowRecord],
) -> tuple[int, int]:
    semaphore = asyncio.Semaphore(
        TV_REFRESH_CONCURRENCY
    )

    tasks = [
        asyncio.create_task(
            fetch_show_seasons(
                mc=mc,
                semaphore=semaphore,
                show_id=show.id,
                title=show.title,
                slug=show.slug,
            )
        )
        for show in shows
    ]

    success_count = 0
    failure_count = 0

    total = len(tasks)

    for index, task in enumerate(
        asyncio.as_completed(tasks),
        start=1,
    ):
        fetched = await task

        print(
            f"[{index}/{total}] "
            f"{fetched['title']}"
        )

        show = session.get(
            ShowRecord,
            fetched["show_id"],
        )

        if show is None:
            failure_count += 1

            print(
                "  ✗ Show disappeared "
                "from local database"
            )

            continue

        if fetched["status"] == 200:
            try:
                count = save_show_seasons(
                    session,
                    show,
                    fetched["result"],
                    fetched["enriched_dates"],
                )

                success_count += 1

                print(
                    f"  ✓ Saved/updated "
                    f"{count} seasons"
                )

                enriched_count = len(
                    fetched["enriched_dates"]
                )

                if enriched_count:
                    print(
                        f"  + Enriched "
                        f"{enriched_count} "
                        f"partial premiere date(s)"
                    )

            except Exception as error:
                session.rollback()
                failure_count += 1

                print(
                    f"  ✗ Database error: "
                    f"{type(error).__name__}: "
                    f"{error}"
                )

        elif fetched["status"] == 404:
            show.seasons_fetched = True
            show.seasons_last_fetched = (
                datetime.now()
            )

            session.commit()

            success_count += 1

            print(
                "  - No season list (404)"
            )

        else:
            failure_count += 1

            if fetched["status"] is not None:
                print(
                    f"  ✗ HTTP "
                    f"{fetched['status']}"
                )

            else:
                error = fetched["error"]

                print(
                    f"  ✗ "
                    f"{type(error).__name__}: "
                    f"{error}"
                )

    return (
        success_count,
        failure_count,
    )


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
                        show.seasons_last_fetched = datetime.now()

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


async def ensure_show_exists(
    session,
    mc: MetacriticClient,
    slug: str,
) -> ShowRecord | None:
    slug = canonicalize_slug(slug)

    existing = (
        session.query(ShowRecord)
        .filter(ShowRecord.slug == slug)
        .one_or_none()
    )

    if existing:
        return existing

    try:
        data = await mc.get_show(slug)
        item = data["data"]["item"]

        show = ShowRecord(
            id=item["id"],
            title=item["title"],
            slug=item["slug"],
            premiere_year=item.get("premiereYear"),
        )

        session.merge(show)
        session.commit()

        return session.get(ShowRecord, item["id"])

    except Exception as error:
        session.rollback()

        print(
            f"  ✗ Could not add {slug}: "
            f"{type(error).__name__}: {error}"
        )

        return None


async def refresh(
    year: int,
    limit: int | None = None,
    force: bool = False,
):
    init_db()
    mc = MetacriticClient()

    try:
        with SessionLocal() as session:
            print("Discovering current TV calendar...")

            discovery = await discover_calendar_shows(mc)

            calendar_slugs = discovery["show_slugs"]

            print(
                f"Found {len(discovery['current_urls'])} "
                f"current calendar season URLs."
            )

            print(
                f"Found {len(discovery['archive_urls'])} "
                f"archive season URLs."
            )

            print(
                f"Found {len(calendar_slugs)} "
                f"unique calendar shows.\n"
            )

            # -------------------------
            # Make sure every calendar
            # show exists locally.
            # -------------------------

            before_count = session.query(
                ShowRecord
            ).count()

            calendar_shows = {}

            for slug in sorted(calendar_slugs):
                show = await ensure_show_exists(
                    session,
                    mc,
                    slug,
                )

                if show is not None:
                    calendar_shows[show.id] = show


            after_count = session.query(
                ShowRecord
            ).count()

            print(
                f"New shows added from calendar: "
                f"{after_count - before_count}"
            )

            # -------------------------
            # Find every show for which
            # we already know about a
            # season in the requested year.
            # -------------------------

            year_shows = (
                session.query(ShowRecord)
                .join(
                    SeasonRecord,
                    SeasonRecord.show_id
                    == ShowRecord.id,
                )
                .filter(
                    SeasonRecord.premiere_date.like(
                        f"{year}%"
                    )
                )
                .distinct()
                .all()
            )

            # Union calendar discoveries
            # with known shows from this year.
            shows_to_refresh = {
                show.id: show
                for show in year_shows
            }

            shows_to_refresh.update(
                calendar_shows
            )

            all_shows = list(
                shows_to_refresh.values()
            )

            if force:
                shows = all_shows
                skipped_count = 0
            else:
                fresh_cutoff = (
                    datetime.now()
                    - timedelta(
                        hours=TV_REFRESH_FRESHNESS_HOURS
                    )
                )

                shows = [
                    show
                    for show in all_shows
                    if (
                        show.seasons_last_fetched is None
                        or show.seasons_last_fetched
                        < fresh_cutoff
                    )
                ]

                skipped_count = (
                    len(all_shows) - len(shows)
                )

            shows = sorted(
                shows,
                key=lambda show: show.id,
            )

            if limit is not None:
                shows = shows[:limit]

            print(
                f"Known {year} shows: "
                f"{len(year_shows)}"
            )

            print(
                f"Total unique candidate shows: "
                f"{len(all_shows)}"
            )

            if force:
                print(
                    "Force refresh enabled; "
                    "freshness window ignored."
                )
            else:
                print(
                    f"Skipping {skipped_count} shows "
                    f"refreshed in the last "
                    f"{TV_REFRESH_FRESHNESS_HOURS} hours."
                )

            print(
                f"Shows to refresh: "
                f"{len(shows)}\n"
            )

            # -------------------------
            # Refresh seasons
            # -------------------------

            print(
                f"Fetching up to "
                f"{TV_REFRESH_CONCURRENCY} "
                f"shows concurrently...\n"
            )

            (
                success_count,
                failure_count,
            ) = await refresh_show_batch(
                session=session,
                mc=mc,
                shows=shows,
            )

            print()
            print("Refresh complete.")
            print(
                f"Successful: {success_count}"
            )
            print(
                f"Failed:     {failure_count}"
            )

    finally:
        await mc.close()


async def sync_movies(year: int):
    init_db()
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

        with SessionLocal() as session:
            for movie in combined.values():
                score = movie.critic_score_summary

                record = MovieRecord(
                    id=movie.id,
                    title=movie.title,
                    slug=movie.slug,
                    release_year=movie.premiere_year,
                    release_date=movie.release_date,
                    metascore=(
                        score.score
                        if score else None
                    ),
                    review_count=(
                        score.review_count
                        if score else None
                    ),
                    positive_count=(
                        score.positive_count
                        if score else None
                    ),
                    neutral_count=(
                        score.neutral_count
                        if score else None
                    ),
                    negative_count=(
                        score.negative_count
                        if score else None
                    ),
                    last_fetched=datetime.now(),
                )

                session.merge(record)

            session.commit()

        print(
            f"\nSaved {len(combined)} "
            f"{year} movies."
        )

    finally:
        await mc.close()

async def refresh_all(
    year: int,
    limit: int | None = None,
    force: bool = False,
):
    print("=" * 60)
    print(f"REFRESHING TV DATA FOR {year}")
    print("=" * 60)
    print()

    await refresh(
        year=year,
        limit=limit,
        force=force,
    )

    print()
    print("=" * 60)
    print(f"REFRESHING MOVIE DATA FOR {year}")
    print("=" * 60)
    print()

    await sync_movies(year)

    print()
    print("=" * 60)
    print("FULL REFRESH COMPLETE")
    print("=" * 60)

async def sync_movie_range(
    start_year: int,
    end_year: int,
):
    if start_year > end_year:
        raise ValueError(
            "Start year must be before end year."
        )

    for year in range(
        start_year,
        end_year + 1,
    ):
        print()
        print("=" * 60)
        print(f"SYNCING MOVIES FOR {year}")
        print("=" * 60)
        print()

        await sync_movies(year)

async def fetch_backfill_date(mc, season_id, show_slug, season_slug):
    """Fetch one season date, retrying transient backend failures."""
    for attempt in range(TV_REFRESH_RETRIES + 1):
        try:
            page = await mc.get_season_page(
                canonicalize_slug(show_slug), season_slug,
            )
            return season_id, extract_season_release_date(page), None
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
        default=datetime.now().year,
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