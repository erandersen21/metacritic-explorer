import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import sync
from metacritic.database import Base, SeasonRecord


def page(date, season_id=1):
    return {"components": [
        {"data": {"item": {"type": "show", "id": 999, "releaseDate": "1980-01-01"}}},
        {"data": {"item": {"type": "season", "id": season_id, "premiereDate": date}}},
    ]}


class BackfillTests(unittest.IsolatedAsyncioTestCase):
    async def test_selection_concurrency_precision_and_resume(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        dates = ["2021", "2022-03", "2022-03-04", "2020", None,
                 "2023", "2021", "2021", "2021", "2021", "2021"]
        with sessions() as session:
            for i, date in enumerate(dates, 1):
                session.add(SeasonRecord(
                    id=i, show_id=1, show_slug="miss-scarlet-the-duke",
                    season_slug=f"season-{i}" if i != 6 else None,
                    season_number=i, premiere_date=date, review_count=99,
                ))
            session.commit()
        active = peak = 0
        calls = []

        async def fetch(show, season):
            nonlocal active, peak
            calls.append((show, season))
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            # Simulate a newer precise date written while the request was pending.
            if season == "season-2":
                with sessions() as session:
                    session.get(SeasonRecord, 2).premiere_date = "2022-03-05"
                    session.commit()
            return page("2021-04-05", int(season.rsplit("-", 1)[1]))

        client = AsyncMock()
        client.get_season_page.side_effect = fetch
        with patch.object(sync, "SessionLocal", sessions), patch.object(
            sync, "init_db"
        ), patch.object(sync, "MetacriticClient", return_value=client):
            counts = await sync.backfill_dates(2021, 2023)
            self.assertEqual(counts, {"updated": 6, "unchanged": 1, "failed": 0})
            self.assertEqual(peak, sync.TV_REFRESH_CONCURRENCY)
            self.assertTrue(all(show == "miss-scarlet" for show, _ in calls))
            calls.clear()
            await sync.backfill_dates(2021, 2023)
            self.assertEqual(calls, [])
        with sessions() as session:
            self.assertEqual(session.get(SeasonRecord, 2).premiere_date, "2022-03-05")
            self.assertEqual(session.get(SeasonRecord, 3).premiere_date, "2022-03-04")
            self.assertEqual(session.get(SeasonRecord, 1).review_count, 99)
        self.assertEqual(client.close.await_count, 2)
        engine.dispose()

    async def test_retry_and_permanent_failure(self):
        request = httpx.Request("GET", "https://example.test")
        client = AsyncMock()
        error = httpx.HTTPStatusError("busy", request=request,
                                      response=httpx.Response(429, request=request))
        client.get_season_page.side_effect = [error, page("2021-01-02")]
        with patch.object(sync.asyncio, "sleep", new_callable=AsyncMock):
            result = await sync.fetch_backfill_date(client, 1, "show", "season-1")
        self.assertEqual(result, (1, "2021-01-02", None))
        client.get_season_page.side_effect = httpx.HTTPStatusError(
            "missing", request=request, response=httpx.Response(404, request=request))
        result = await sync.fetch_backfill_date(client, 1, "show", "season-1")
        self.assertIsNotNone(result[2])

    async def test_client_endpoint(self):
        from metacritic.client import MetacriticClient

        def respond(request):
            self.assertEqual(request.url.path,
                "/composer/metacritic/pages/shows-seasons/show/season/season-2/web")
            self.assertEqual(request.url.params["contentOnly"], "true")
            return httpx.Response(200, json=page("2021-02-03"))

        client = MetacriticClient()
        await client.client.aclose()
        client.client = httpx.AsyncClient(
            base_url="https://backend.metacritic.com",
            transport=httpx.MockTransport(respond),
        )
        try:
            self.assertEqual(await client.get_season_page("show", "season-2"),
                             page("2021-02-03"))
        finally:
            await client.close()

    def test_cli(self):
        with patch("sys.argv", ["sync.py", "--backfill-dates", "2021", "2025"]):
            self.assertEqual(sync.parse_args().backfill_dates, [2021, 2025])
        for arguments in [
            ["2025", "2021"], ["0", "2025"], ["2021", "2025", "--refresh"],
        ]:
            with patch("sys.argv", ["sync.py", "--backfill-dates", *arguments]):
                with self.assertRaises(SystemExit) as error:
                    sync.parse_args()
                self.assertEqual(error.exception.code, 2)

    async def test_invalid_range(self):
        with self.assertRaises(ValueError):
            await sync.backfill_dates(2025, 2021)

    def test_extraction(self):
        for value in ["2021-02-03", "2021", "2021-02"]:
            self.assertEqual(sync.extract_season_release_date(page(value), 1), value)
        for value in [None, 123, "2021-02-30"]:
            self.assertIsNone(sync.extract_season_release_date(page(value), 1))
        self.assertIsNone(sync.extract_season_release_date(page("2021", 2), 1))
        self.assertIsNone(sync.extract_season_release_date({"components": [None, {"data": None}]}, 1))
        self.assertIsNone(sync.extract_season_release_date({"components": 1}, 1))

        payload = page("2021-02")
        season = payload["components"][1]["data"]["item"]
        season["episodes"] = [{"episodeNumber": 2, "releaseDate": "2021-02-10"}]
        self.assertEqual(sync.extract_season_release_date(payload, 1), "2021-02")
        season["episodes"].append({"episodeNumber": 1, "releaseDate": "2021-02-03"})
        self.assertEqual(sync.extract_season_release_date(payload, 1), "2021-02-03")
        season["episodes"] = 1
        self.assertEqual(sync.extract_season_release_date(payload, 1), "2021-02")


if __name__ == "__main__":
    unittest.main()
