from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from contextlib import closing
from unittest.mock import AsyncMock

import json

import httpx
from sqlalchemy import create_engine, select

from metacritic.database import Base, SeasonRecord, ShowRecord

from metacritic.models import SeasonListResponse
from repair_season_dates import (
    SeasonDate, VerificationRequests, apply_proposals, audit_dates, database_engine,
    main, open_checkpoint, protect_output_paths, report_rows, separate_listing_candidates,
    target_identity, verify_dates,
)


class SeasonDateRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_verify_only_conflicts_and_apply_dates_with_compare_and_swap(self):
        copied = SeasonDate(2, 1, "example", 2, "2020-01-01")
        unconfirmed = SeasonDate(3, 1, "example", 3, "2021-01-01")
        precise = SeasonDate(4, 1, "example", 4, "2025-05-15")
        rows = [copied, unconfirmed, precise]
        client = AsyncMock()
        client.get_seasons.return_value = SeasonListResponse.model_validate({"data": {"items": [
            {"id": row.id, "title": "Example", "seasonNumber": row.number,
             "seasonSlug": f"season-{row.number}", "premiereDate": premiere}
            for row, premiere in zip(rows, ["2030-09", "2031", "2025-05"], strict=True)
        ]}})
        client.get_season_page.side_effect = [
            {"components": [{"data": {"item": {"type": "season", "id": 2, "premiereDate": "2030-09"}}}]},
            {"components": [{"data": {"item": {"type": "show", "id": 1, "releaseDate": "2031-01-01"}}}]},
        ]

        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        with engine.begin() as db:
            db.execute(ShowRecord.__table__.insert().values(id=1, slug="example", title="Example"))
            db.execute(SeasonRecord.__table__.insert(), [
                dict(id=row.id, show_id=row.show_id, show_slug=row.slug, season_number=row.number,
                     premiere_date=row.premiere, review_count=11) for row in rows
            ])
        with TemporaryDirectory() as directory:
            checkpoint_path = Path(directory) / "checkpoint.sqlite3"
            with closing(open_checkpoint(checkpoint_path)) as checkpoint:
                requests = VerificationRequests(checkpoint, interval=0)
                checked = await verify_dates(client, rows, requests)
            fresh_client = AsyncMock()
            with closing(open_checkpoint(checkpoint_path)) as checkpoint:
                requests = VerificationRequests(checkpoint, interval=0)
                self.assertEqual(await verify_dates(fresh_client, rows, requests), checked)
                self.assertEqual(sum(requests.cached.values()), 3)
            fresh_client.get_seasons.assert_not_called()
            fresh_client.get_season_page.assert_not_called()

        proposals = [row for row in checked if row["status"] == "confirmed correction"]
        self.assertEqual([row["proposed_date"] for row in proposals], ["2030-09"])
        self.assertEqual([row["status"] for row in checked],
                         ["confirmed correction", "unresolved conflict", "compatible"])
        client.get_seasons.assert_awaited_once_with("example")
        self.assertEqual(client.get_season_page.await_count, 2)
        with engine.begin() as db:
            self.assertEqual(report_rows(db, {"corrections": proposals}), ([], [2], []))
            self.assertEqual(apply_proposals(db, proposals), 1)
            self.assertEqual(apply_proposals(db, proposals), 0)
            self.assertEqual(report_rows(db, {"corrections": proposals}), ([2], [], []))
            self.assertEqual(db.execute(select(SeasonRecord.premiere_date, SeasonRecord.review_count)
                                        .where(SeasonRecord.id == 2)).one(), ("2030-09", 11))

    async def test_retries_and_request_logging(self):
        rate_limit = httpx.HTTPStatusError("rate limited", request=httpx.Request("GET", "https://example.com"),
                                          response=httpx.Response(429, headers={"Retry-After": "0"}))
        request = AsyncMock(side_effect=[rate_limit, {"ok": True}])
        with closing(open_checkpoint(":memory:")) as checkpoint:
            requests = VerificationRequests(checkpoint, interval=0)
            self.assertEqual(await requests.fetch("season list", "example", request), ({"ok": True}, None))
            self.assertEqual(requests.attempts["season list"], 2)
            self.assertEqual(requests.failed[0]["error"], "HTTP 429")
            self.assertTrue(requests.failed[0]["will_retry"])
            self.assertEqual(checkpoint.execute("SELECT count(*) FROM requests").fetchone()[0], 2)

    def test_explicit_sqlite_path_is_read_only_for_verification(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "catalog with spaces.sqlite3"
            source = create_engine(f"sqlite:///{path}")
            Base.metadata.create_all(source)
            source.dispose()
            args = Namespace(database=path, apply=False, apply_report=None, verify=True,
                             checkpoint=path, report=path.with_suffix(".json"))
            engine = database_engine(args)
            self.addCleanup(engine.dispose)
            with self.assertRaisesRegex(ValueError, "separate"):
                protect_output_paths(engine, args)
            from sqlalchemy.exc import OperationalError
            with self.assertRaisesRegex(OperationalError, "readonly"):
                with engine.begin() as db:
                    db.execute(ShowRecord.__table__.insert().values(id=1, slug="example", title="Example"))

    async def test_require_all_rolls_back_if_one_reviewed_row_changed(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.sqlite3"
            report = Path(directory) / "report.json"
            args = Namespace(database=path, apply=False, apply_report=report, check_report=None,
                             require_all=True, verify=False)
            source = create_engine(f"sqlite:///{path}")
            Base.metadata.create_all(source)
            with source.begin() as db:
                db.execute(ShowRecord.__table__.insert().values(id=1, slug="example", title="Example"))
                db.execute(SeasonRecord.__table__.insert(), [
                    dict(id=1, show_id=1, show_slug="example", season_number=1,
                         premiere_date="2020-01-01"),
                    dict(id=2, show_id=1, show_slug="example", season_number=2,
                         premiere_date="2021-01-02"),
                ])
            apply_engine = database_engine(args)
            try:
                with apply_engine.connect() as db:
                    target = target_identity(db)
                corrections = [
                    dict(id=key, show_id=1, slug="example", number=key, premiere=original,
                         season_list_date="2030", composer_date="2030-09", proposed_date="2030-09")
                    for key, original in [(1, "2020-01-01"), (2, "2021-01-01")]
                ]
                report.write_text(json.dumps(dict(version=1, target=target, applied=None,
                                                  corrections=corrections)))
                with self.assertRaisesRegex(ValueError, "transaction was rolled back"):
                    await main(args)
                with source.connect() as db:
                    self.assertEqual(db.scalars(select(SeasonRecord.premiere_date)
                                                .order_by(SeasonRecord.id)).all(),
                                     ["2020-01-01", "2021-01-02"])
            finally:
                apply_engine.dispose()
                source.dispose()

    def test_local_indicators_and_possible_separate_listing(self):
        first = SeasonDate(1, 1, "example", 1, "2020-01-01")
        later = SeasonDate(2, 1, "example", 2, "2025")
        copied = SeasonDate(3, 1, "example", 3, "2020-01-01")
        overlaps = SeasonDate(4, 1, "example", 4, "2025-04")
        revival = SeasonDate(5, 2, "example-revival", 1, "2020-01-01")
        rows = [first, later, copied, overlaps, revival]
        self.assertEqual(audit_dates(rows), {
            "Matches season 1": [copied], "Shared full date": [first, copied],
            "Earlier than a lower season": [copied],
        })
        self.assertEqual(separate_listing_candidates(rows), [(copied, revival)])
