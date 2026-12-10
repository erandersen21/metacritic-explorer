"""Audit and repair verified TV premiere dates on SQLite or PostgreSQL."""

import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import sqlite3
from urllib.parse import unquote, urlsplit
from time import monotonic

import httpx
from sqlalchemy import select, update
from sqlalchemy.engine import URL

from metacritic.aliases import canonicalize_slug
from metacritic.client import BASE_URL, MetacriticClient
from metacritic.database import DATABASE_URL, SeasonRecord, ShowRecord, create_database_engine
from metacritic.show_stats import premiere_period_end
from sync import RETRYABLE_STATUS_CODES, date_precision, dates_conflict, extract_season_release_date, is_full_date


REPORT_VERSION = 1
CONCURRENCY = 4
REQUEST_INTERVAL = 0.4
MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class SeasonDate:
    id: int
    show_id: int
    slug: str
    number: int
    premiere: str | None


def read_seasons(db):
    return [SeasonDate(*row) for row in db.execute(select(
        SeasonRecord.id, ShowRecord.id, ShowRecord.slug, SeasonRecord.season_number,
        SeasonRecord.premiere_date,
    ).join(ShowRecord, ShowRecord.id == SeasonRecord.show_id)
     .where(SeasonRecord.season_number > 0)
     .order_by(ShowRecord.slug, SeasonRecord.season_number, SeasonRecord.id))]


def audit_dates(seasons):
    """Return overlapping record-level indicators for valid date periods."""
    shows = defaultdict(list)
    for row in seasons:
        if date_precision(row.premiere):
            shows[row.show_id].append(row)
    categories = {"Matches season 1": [], "Shared full date": [], "Earlier than a lower season": []}
    for rows in shows.values():
        first_dates = {row.premiere for row in rows if row.number == 1 and is_full_date(row.premiere)}
        full_counts = Counter(row.premiere for row in rows if is_full_date(row.premiere))
        for row in rows:
            if row.number > 1 and row.premiere in first_dates:
                categories["Matches season 1"].append(row)
            if full_counts[row.premiere] > 1:
                categories["Shared full date"].append(row)
            if any(previous.number < row.number and previous.premiere > row.premiere
                   and dates_conflict(previous.premiere, row.premiere) for previous in rows):
                categories["Earlier than a lower season"].append(row)
    return categories


def separate_listing_candidates(seasons):
    """Catch a later season and another title's season 1 with a shared slug prefix and date."""
    premieres = defaultdict(list)
    for row in seasons:
        if row.number == 1 and is_full_date(row.premiere):
            premieres[row.premiere].append(row)
    return [(row, other) for row in seasons if row.number > 1
            for other in premieres.get(row.premiere, ())
            if other.slug.startswith(row.slug + "-")]


class VerificationRequests:
    """Pace API calls and checkpoint each successful result independently."""

    def __init__(self, checkpoint, interval=REQUEST_INTERVAL):
        self.checkpoint = checkpoint
        self.interval = interval
        self.lock = asyncio.Lock()
        self.next_request = 0.0
        self.attempts = Counter()
        self.cached = Counter()
        self.failed = []

    async def fetch(self, kind, url, request):
        key = f"v{REPORT_VERSION} {kind} {url}"
        hit = self.checkpoint.execute("SELECT payload FROM responses WHERE key = ?", (key,)).fetchone()
        if hit is not None:
            self.cached[kind] += 1
            return json.loads(hit[0]), None

        for attempt in range(MAX_ATTEMPTS):
            async with self.lock:
                while (wait := self.next_request - monotonic()) > 0:
                    await asyncio.sleep(wait)
                self.next_request = monotonic() + self.interval
            self.attempts[kind] += 1
            with self.checkpoint:
                self.checkpoint.execute("INSERT INTO requests (kind) VALUES (?)", (kind,))
            try:
                result = await request()
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                message = f"HTTP {status}"
                retryable = status in RETRYABLE_STATUS_CODES
                delay = retry_delay(error.response.headers.get("Retry-After"), attempt)
                if status == 429 or error.response.headers.get("Retry-After"):
                    self.next_request = max(self.next_request, monotonic() + delay)
            except httpx.RequestError as error:
                message, retryable, delay = type(error).__name__, True, 2 ** attempt
            except ValueError as error:
                message, retryable, delay = type(error).__name__, False, 0
            else:
                with self.checkpoint:
                    self.checkpoint.execute("INSERT INTO responses VALUES (?, ?)", (key, json.dumps(result)))
                return result, None

            self.failed.append({"kind": kind, "url": url, "attempt": attempt + 1,
                                "error": message, "will_retry": retryable and attempt + 1 < MAX_ATTEMPTS})
            if not retryable or attempt + 1 == MAX_ATTEMPTS:
                return None, message
            await asyncio.sleep(delay)


def retry_delay(header, attempt):
    if header:
        try:
            return max(0, float(header))
        except ValueError:
            try:
                return max(0, (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError):
                pass
    return 2 ** attempt


def open_checkpoint(path):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS responses (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS requests (kind TEXT NOT NULL)")
    return db


async def verify_dates(client, rows, requests):
    by_show = defaultdict(list)
    for row in rows:
        by_show[canonicalize_slug(row.slug)].append(row)
    semaphore = asyncio.Semaphore(CONCURRENCY)
    completed = 0

    async def verify_show(slug, candidates):
        nonlocal completed
        async with semaphore:
            list_url = (f"{BASE_URL}/shows/metacritic/{slug}/seasons/web"
                        "?componentName=seasons&componentDisplayName=All%20Seasons&componentType=SeasonList")

            async def fetch_list():
                result = await client.get_seasons(slug)
                return {str(item.id): [item.season_number, item.season_slug, item.premiere_date]
                        for item in result.data.items}

            season_list, list_error = await requests.fetch("season list", list_url, fetch_list)
            checked = []
            for row in candidates:
                evidence = {**asdict(row), "season_list_url": list_url}
                if list_error:
                    checked.append({**evidence, "status": "season list failed", "reason": list_error})
                    continue
                item = season_list.get(str(row.id))
                if not item or item[0] != row.number or not date_precision(item[2]):
                    checked.append({**evidence, "status": "unverified",
                                    "reason": "Missing matching season ID, number, or valid API date"})
                    continue
                _, season_slug, listed = item
                evidence["season_list_date"] = listed
                if not dates_conflict(row.premiere, listed):
                    checked.append({**evidence, "status": "compatible"})
                    continue

                composer, error = None, "Missing API season slug"
                if season_slug:
                    composer_url = (f"{BASE_URL}/composer/metacritic/pages/shows-seasons/{slug}"
                                    f"/season/{season_slug}/web?contentOnly=true")

                    async def fetch_composer():
                        page = await client.get_season_page(slug, season_slug)
                        return extract_season_release_date(page, row.id)

                    composer, error = await requests.fetch(f"composer:{row.id}", composer_url, fetch_composer)
                    evidence["composer_url"] = composer_url
                evidence["composer_date"] = composer
                if error or not dates_conflict(row.premiere, composer) or dates_conflict(listed, composer):
                    checked.append({**evidence, "status": "unresolved conflict",
                                    "reason": error or "Composer date does not corroborate the season list"})
                    continue

                checked.append({**evidence, "status": "confirmed correction",
                                "proposed_date": max((listed, composer), key=date_precision)})

            completed += 1
            if completed % 25 == 0 or completed == len(by_show):
                print(f"Verified {completed:,}/{len(by_show):,} shows", flush=True)
            return checked

    results = await asyncio.gather(*(verify_show(slug, candidates) for slug, candidates in sorted(by_show.items())))
    return [row for result in results for row in result]


def released(value, as_of):
    end = premiere_period_end(value) if value else None
    return end is not None and end <= as_of


def apply_proposals(db, proposals):
    applied = 0
    for row in proposals:
        original = row["premiere"]
        listed, composer, value = row["season_list_date"], row["composer_date"], row["proposed_date"]
        if (not dates_conflict(original, listed) or not dates_conflict(original, composer)
                or dates_conflict(listed, composer) or value != max((listed, composer), key=date_precision)):
            raise ValueError(f"Invalid correction evidence for season {row['id']}")
        applied += db.execute(update(SeasonRecord).where(
            SeasonRecord.id == row["id"], SeasonRecord.show_id == row["show_id"],
            SeasonRecord.season_number == row["number"], SeasonRecord.premiere_date == original,
            SeasonRecord.show_id.in_(select(ShowRecord.id).where(ShowRecord.slug == row["slug"])),
        ).values(premiere_date=value)).rowcount
    return applied


def choose_candidates(seasons, flagged, args):
    slugs = sorted({row.slug for row in flagged})
    if args.show:
        slugs = args.show
    elif not args.all_flagged:
        slugs = slugs[:args.limit_shows]
    selected = set(slugs)
    return [row for row in seasons if row.slug in selected and date_precision(row.premiere)]


def target_identity(db):
    url = db.engine.url
    target = {"backend": url.get_backend_name(), "host": url.host, "port": url.port,
              "database": url.database, "socket": url.query.get("host")}
    if db.dialect.name == "postgresql":
        database, schema = db.exec_driver_sql("SELECT current_database(), current_schema()").one()
        target.update(database=database, schema=schema)
    return target


def report_rows(db, report):
    proposed = {row["id"]: row for row in report["corrections"]}
    actual = {row.id: row for row in read_seasons(db) if row.id in proposed}
    matches, pending, other = [], [], []
    for season_id, row in proposed.items():
        season = actual.get(season_id)
        if season and (season.show_id, season.slug, season.number) == (row["show_id"], row["slug"], row["number"]):
            if season.premiere == row["proposed_date"]:
                matches.append(season_id)
                continue
            if season.premiere == row["premiere"]:
                pending.append(season_id)
                continue
        other.append(season_id)
    return matches, pending, other


def load_report(path, target):
    report = json.loads(path.read_text())
    if report["version"] != REPORT_VERSION or report["target"] != target or report["applied"] is not None:
        raise ValueError("Use a compatible dry-run report generated against this database.")
    return report


def protect_output_paths(engine, args):
    if not args.verify:
        return
    checkpoint, report = args.checkpoint.resolve(), args.report.resolve()
    paths = {checkpoint, report, report.with_suffix(report.suffix + ".tmp")}
    if len(paths) != 3:
        raise ValueError("Choose different paths for the checkpoint and report.")
    if engine.dialect.name == "sqlite":
        database = Path(unquote(urlsplit(engine.url.database).path)).resolve()
        if any(path in paths for path in (database, Path(f"{database}-wal"),
                                          Path(f"{database}-shm"), Path(f"{database}-journal"))):
            raise ValueError("Keep audit output separate from the database and its SQLite sidecars.")


def database_engine(args):
    engine = create_database_engine(
        URL.create("sqlite", database=str(args.database.resolve())) if args.database else DATABASE_URL
    )
    if engine.dialect.name == "sqlite":
        # SQLite mode=ro also prevents creating a database at a mistyped path.
        database = Path(engine.url.database).resolve()
        mode = "rw" if args.apply or args.apply_report else "ro"
        engine.dispose()
        return create_database_engine(URL.create("sqlite", database=database.as_uri(),
                                                query={"mode": mode, "uri": "true"}))
    return engine


def write_report(path, report):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n")
    temporary.replace(path)


async def main(args):
    start = monotonic()
    engine = database_engine(args)
    try:
        protect_output_paths(engine, args)
        if path := args.apply_report or args.check_report:
            with engine.begin() as db:
                if args.check_report and engine.dialect.name == "postgresql":
                    db.exec_driver_sql("SET TRANSACTION READ ONLY")
                report = load_report(path, target_identity(db))
                if args.apply_report:
                    applied = apply_proposals(db, report["corrections"])
                    if args.require_all and applied != len(report["corrections"]):
                        raise ValueError(
                            f"Applied {applied:,} of {len(report['corrections']):,} proposed updates; "
                            "the transaction was rolled back."
                        )
                matches, pending, other = report_rows(db, report)
            if args.apply_report:
                print(f"Applied {applied:,} corrections in this transaction.")
            print(f"Matches proposed date: {len(matches):,}; still original: {len(pending):,}; "
                  f"missing, reassigned, or changed: {len(other):,}.")
            if pending:
                print("Original dates remain on season IDs:", *pending)
            if other:
                print("Missing, reassigned, or changed season IDs:", *other)
            return

        with engine.begin() as db:
            if engine.dialect.name == "postgresql":
                db.exec_driver_sql("SET TRANSACTION READ ONLY")
            target = target_identity(db)
            seasons = read_seasons(db)
        categories = audit_dates(seasons)
        flagged = {row for rows in categories.values() for row in rows}
        print(f"Audited {len(seasons):,} regular season rows. "
              f"Flagged {len(flagged):,} rows across {len({row.show_id for row in flagged}):,} shows.")
        for name, rows in categories.items():
            print(f"{name}: {len(rows):,} rows")
        if not args.verify:
            return

        candidates = choose_candidates(seasons, flagged, args)
        print(f"Verifying {len(candidates):,} dated rows across {len({row.slug for row in candidates}):,} shows.",
              flush=True)
        with closing(open_checkpoint(args.checkpoint)) as checkpoint:
            requests = VerificationRequests(checkpoint)
            client = MetacriticClient()
            try:
                checked = await verify_dates(client, candidates, requests)
            finally:
                await client.close()
            checkpoint_total = checkpoint.execute("SELECT count(*) FROM requests").fetchone()[0]

        as_of = date.today()
        counts = Counter(row["status"] for row in checked)
        corrections = [row for row in checked if row["status"] == "confirmed correction"]
        for row in corrections:
            row["was_released"] = released(row["premiere"], as_of)
            row["will_be_released"] = released(row["proposed_date"], as_of)
        report = {
            "version": REPORT_VERSION, "target": target, "as_of": as_of.isoformat(), "applied": None,
            "audit": {"regular_seasons": len(seasons), "flagged_seasons": len(flagged),
                      "flagged_shows": len({row.show_id for row in flagged}),
                      "indicators": {key: len(rows) for key, rows in categories.items()},
                      "separate_listing_candidates": len(separate_listing_candidates(seasons))},
            "verification": {"shows_examined": len({row["show_id"] for row in checked}),
                             "seasons_examined": len(checked), "status_counts": dict(counts),
                             "season_list_conflicts": len(corrections) + counts["unresolved conflict"],
                             "confirmed_incorrect_dates": len(corrections),
                             "release_status_changes": sum(row["was_released"] != row["will_be_released"]
                                                           for row in corrections)},
            "requests": {"attempts_this_run": sum(requests.attempts.values()),
                         "attempts_by_endpoint": {kind: sum(count for name, count in requests.attempts.items()
                                                           if name.startswith(kind))
                                                  for kind in ("season list", "composer")},
                         "checkpoint_lifetime_attempts": checkpoint_total,
                         "cache_hits_this_run": sum(requests.cached.values()),
                         "failed_attempts": requests.failed},
            "runtime_seconds": round(monotonic() - start, 3),
            "corrections": corrections,
            "unresolved_conflicts": [row for row in checked if row["status"] == "unresolved conflict"],
            "unverified_seasons": [row for row in checked if row["status"] in ("unverified", "season list failed")],
        }
        if args.apply:
            with engine.begin() as db:
                report["applied"] = apply_proposals(db, corrections)
        write_report(args.report, report)
        print(f"{len(corrections):,} corrections; {counts['unresolved conflict']:,} unresolved conflicts; "
              f"{sum(requests.attempts.values()):,} API requests this run. Report: {args.report}", flush=True)
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, nargs="?", help="Local SQLite path; otherwise use DATABASE_URL")
    parser.add_argument("--verify", action="store_true", help="Compare dates with Metacritic in a dry run")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--show", action="append", help="Verify a specific slug (repeatable)")
    selection.add_argument("--all-flagged", action="store_true", help="Verify all shows flagged by the local audit")
    parser.add_argument("--limit-shows", type=int, default=10, help="Default cap for an untargeted check")
    parser.add_argument("--checkpoint", type=Path, default=Path("season-date-checkpoint.sqlite3"))
    parser.add_argument("--report", type=Path, default=Path("season-date-report.json"))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="Write the freshly verified corrections")
    action.add_argument("--apply-report", type=Path, help="Apply an already reviewed dry-run report without API calls")
    action.add_argument("--check-report", type=Path, help="Compare dates to a dry-run report without writing or calling the API")
    parser.add_argument("--require-all", action="store_true",
                        help="Roll back --apply-report if any proposed row cannot be updated")
    args = parser.parse_args()
    if args.require_all and not args.apply_report:
        parser.error("--require-all requires --apply-report.")
    args.verify = args.verify or args.all_flagged or bool(args.show)
    if args.limit_shows < 1 or (args.apply and not args.verify) or ((args.apply_report or args.check_report) and args.verify):
        parser.error("--apply requires verification; report actions run separately from verification.")
    asyncio.run(main(args))
