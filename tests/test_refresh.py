import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import httpx
import sync
from metacritic.database import Base, DateEnrichmentRecord, ShowRecord, SeasonRecord
from metacritic.models import SeasonListResponse


class FreshnessTests(unittest.TestCase):
    def test_boundaries(self):
        now = datetime(2026, 10, 25, 12)
        for days, hours in [(0,6),(30,6),(31,24),(90,24),(91,168),(365,168),(366,720),(-40,6)]:
            premiere = (now - timedelta(days=days)).strftime('%Y-%m-%d')
            self.assertEqual(sync.freshness_window(premiere, now), timedelta(hours=hours))
            show = SimpleNamespace(seasons_fetched=True,
                seasons_last_fetched=now-timedelta(hours=hours)+timedelta(seconds=1))
            self.assertFalse(sync.needs_refresh(show, premiere, now))
            show.seasons_last_fetched -= timedelta(seconds=1)
            self.assertTrue(sync.needs_refresh(show, premiere, now))
            show.seasons_last_fetched = now
            self.assertTrue(sync.needs_refresh(show, premiere, now, force=True))
        self.assertEqual(sync.freshness_window(None, now), timedelta(hours=6))
        self.assertEqual(sync.freshness_window('2026', now), timedelta(hours=6))
        show.seasons_fetched = False
        self.assertTrue(sync.needs_refresh(show, '2020-01-01', now))


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        with self.sessions() as s:
            s.add(ShowRecord(id=1, title='Example', slug='example'))
            for i, date in enumerate(['2024', '2025'], 1):
                s.add(SeasonRecord(id=i, show_id=1, show_slug='example',
                    season_number=i, season_slug=f'season-{i}', premiere_date=date))
            s.commit()
        self.client = AsyncMock()
        self.client.get_seasons.return_value = SeasonListResponse.model_validate({'data':{'items':[
            dict(id=i, title='', seasonNumber=i, seasonSlug=f'season-{i}', premiereDate=date)
            for i,date in enumerate(['2024','2025'],1)]}})
        self.client.get_season_page.return_value = {}
        self.patches = [patch.object(sync,'SessionLocal', self.sessions),
            patch.object(sync,'init_db'), patch.object(sync,'MetacriticClient', return_value=self.client),
            patch.object(sync,'discover_calendar_shows', new=AsyncMock(return_value={
                'show_slugs':set(), 'current_urls':set(), 'archive_urls':set()}))]
        for p in self.patches: p.start()

    async def asyncTearDown(self):
        for p in reversed(self.patches): p.stop()
        self.engine.dispose()

    async def test_dedup_unresolved_cache_and_force(self):
        result = await sync.refresh(2024, years=[2024,2025])
        self.assertEqual(result['candidate_shows'],1)
        self.assertEqual(result['duplicate_year_memberships'],1)
        self.assertEqual(self.client.get_seasons.await_count,1)
        self.assertEqual(self.client.get_season_page.await_count,2)
        result = await sync.refresh(2024, years=[2024,2025])
        self.assertEqual(result['skipped_shows'],1)
        with self.sessions() as s:
            s.get(ShowRecord,1).seasons_last_fetched = datetime.now()-timedelta(days=40)
            s.commit()
        await sync.refresh(2024, years=[2024,2025])
        self.assertEqual(self.client.get_season_page.await_count,2)
        await sync.refresh(2024, years=[2024,2025],force=True)
        self.assertEqual(self.client.get_season_page.await_count,4)

    async def test_failure_does_not_mark_refreshed(self):
        request = httpx.Request('GET','https://example.test')
        self.client.get_seasons.side_effect = httpx.HTTPStatusError('missing',request=request,
            response=httpx.Response(404,request=request))
        result = await sync.refresh(2024)
        self.assertEqual(result['failures'],1)
        with self.sessions() as s:
            self.assertIsNone(s.get(ShowRecord,1).seasons_last_fetched)
            self.assertFalse(s.get(ShowRecord,1).seasons_fetched)

    async def test_enrichment_failure_remains_due_and_precise_dates_are_reused(self):
        self.client.get_season_page.side_effect = RuntimeError('offline')
        result = await sync.refresh(2024)
        self.assertEqual(result['failures'], 1)
        with self.sessions() as s:
            self.assertIsNone(s.get(ShowRecord, 1).seasons_last_fetched)
            s.get(SeasonRecord, 1).premiere_date = '2024-01-01'
            s.get(SeasonRecord, 2).premiere_date = '2025-01-01'
            s.commit()
        self.client.get_season_page.reset_mock()
        result = await sync.refresh(2024)
        self.assertEqual(result['successes'], 1)
        self.client.get_season_page.assert_not_awaited()

    async def test_corroborated_future_partial_replaces_copied_premiere(self):
        from metacritic.database import DateEnrichmentRecord
        from test_backfill_dates import page

        with self.sessions.begin() as session:
            for season_id in (1, 2):
                session.get(SeasonRecord, season_id).premiere_date = "2024-01-01"
            session.add(DateEnrichmentRecord(season_id=2, source_date="2030-09",
                                             checked_at=sync.refresh_now()))
        self.client.get_seasons.return_value.data.items[1].premiere_date = "2030-09"

        # A response without the requested season identity leaves the precise date alone.
        self.client.get_season_page.return_value = page("2030-09", 99)
        await sync.refresh(2024)
        with self.sessions.begin() as session:
            self.assertEqual(session.get(SeasonRecord, 2).premiere_date, "2024-01-01")
            session.get(ShowRecord, 1).seasons_last_fetched = None

        self.client.get_season_page.return_value = page("2030-09", 2)
        await sync.refresh(2024)
        with self.sessions() as session:
            self.assertEqual(session.get(SeasonRecord, 1).premiere_date, "2024-01-01")
            self.assertEqual(session.get(SeasonRecord, 2).premiere_date, "2030-09")

    async def test_advertised_season_uses_recent_window(self):
        with self.sessions() as s:
            show = s.get(ShowRecord, 1)
            show.seasons_fetched = True
            show.seasons_last_fetched = datetime.now() - timedelta(hours=7)
            s.commit()
        calendar = {'show_slugs': {'example'},
                    'current_urls': {'/tv/example/season-3/'}, 'archive_urls': set()}
        with patch.object(sync, 'discover_calendar_shows', new=AsyncMock(return_value=calendar)):
            result = await sync.refresh(2024)
        self.assertEqual(result['successes'], 1)

    async def test_batch_counts_and_skipped_refresh_avoids_cache_and_commits(self):
        with self.sessions.begin() as session:
            for show_id in range(2, 7):
                session.add(ShowRecord(id=show_id, slug=f"example-{show_id}", title="Example"))
                session.add(SeasonRecord(id=show_id * 100, show_id=show_id, show_slug=f"example-{show_id}",
                                         season_number=1, premiere_date="2024"))

        async def seasons_for(slug):
            show_id = 1 if slug == "example" else int(slug.split("-")[-1])
            return SeasonListResponse.model_validate({"data": {"items": [
                dict(id=show_id * 100, title="", seasonNumber=1, premiereDate="2024")
            ]}})

        self.client.get_seasons.side_effect = seasons_for
        first = await sync.refresh(2024)
        self.assertEqual(first["successes"], 6)
        self.assertEqual(first["database"]["commits"], 1)
        self.assertLessEqual(first["database"]["statements"], 7)
        self.assertEqual(first["requests"]["season_lists"], 6)

        repeat = await sync.refresh(2024)
        self.assertEqual(repeat["skipped_shows"], 6)
        self.assertEqual(repeat["database"]["commits"], 0)
        self.assertNotIn("date_cache_load", repeat["timings"])

    async def test_batch_write_failure_isolates_the_bad_show(self):
        with self.sessions.begin() as session:
            session.add(ShowRecord(id=2, slug="bad", title="Bad"))
            session.add(SeasonRecord(id=100, show_id=2, show_slug="bad", season_number=1,
                                     premiere_date="2024"))
        good = self.client.get_seasons.return_value
        bad = SeasonListResponse.model_validate({"data": {"items": [
            dict(id=2**63, title="", seasonNumber=1, premiereDate="2024")
        ]}})

        async def seasons_for(slug):
            return good if slug == "example" else bad

        self.client.get_seasons.side_effect = seasons_for
        result = await sync.refresh(2024)
        self.assertEqual((result["successes"], result["failures"]), (1, 1))
        self.assertEqual(result["requests"]["season_lists"], 2)
        self.assertEqual(result["database"]["commits"], 1)
        self.assertGreaterEqual(result["database"]["rollbacks"], 2)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(ShowRecord, 1).seasons_last_fetched)
            self.assertIsNotNone(session.get(DateEnrichmentRecord, 1))
            self.assertIsNone(session.get(ShowRecord, 2).seasons_last_fetched)


class CombinedRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_combines_tv_once_and_movies_once_per_unique_year(self):
        progress = []
        with patch.object(sync, 'refresh', new_callable=AsyncMock,
                          return_value={'successes': 3, 'skipped_shows': 4, 'failures': 0}) as tv, patch.object(
                sync, 'sync_movies', new_callable=AsyncMock, side_effect=[5, 6, 7]) as movies:
            summary = await sync.refresh_all(2023, years=[2025,2023,2024,2023],
                                             force=True, progress=progress.append)
        tv.assert_awaited_once_with(year=2023, years=[2023,2024,2025], limit=None,
                                   force=True, progress=progress.append)
        self.assertEqual([c.args[0] for c in movies.await_args_list], [2023,2024,2025])
        self.assertEqual(summary['movies_updated'], 18)
        self.assertEqual(summary['years'], [2023,2024,2025])
        self.assertGreaterEqual(summary['total_duration'], 0)
        self.assertEqual(len(progress), 3)

    async def test_single_year_default_and_movie_failure_propagation(self):
        with patch.object(sync, 'refresh', new_callable=AsyncMock, return_value={}) as tv, patch.object(
                sync, 'sync_movies', new_callable=AsyncMock, return_value=8) as movies:
            result = await sync.refresh_all(2026)
            self.assertEqual(result['years'], [2026])
            self.assertEqual(result['movies_updated'], 8)
            self.assertFalse(tv.call_args.kwargs['force'])
            movies.assert_awaited_once_with(2026, upcoming_cache={})
            movies.side_effect = RuntimeError('movie request failed')
            with self.assertRaisesRegex(RuntimeError, 'movie request failed'):
                await sync.refresh_all(2026)


class SeparateRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_tv_entry_point_deduplicates_years_and_keeps_force(self):
        with patch.object(sync, 'refresh', new_callable=AsyncMock,
                          return_value={'successes': 1, 'failures': 0}) as tv, patch.object(
                sync, 'sync_movies', new_callable=AsyncMock) as movies:
            result = await sync.refresh_tv([2026,2025,2025], force=True, limit=10)
        tv.assert_awaited_once_with(year=2025, years=[2025,2026], force=True,
                                   limit=10, progress=None)
        movies.assert_not_awaited()
        self.assertEqual(result['years'], [2025,2026])

    async def test_movie_entry_point_deduplicates_years_without_tv(self):
        with patch.object(sync, 'sync_movies', new_callable=AsyncMock,
                          side_effect=[3,4]) as movies, patch.object(
                sync, 'refresh', new_callable=AsyncMock) as tv:
            result = await sync.refresh_movies([2026,2025,2026])
        self.assertEqual([c.args[0] for c in movies.await_args_list], [2025,2026])
        tv.assert_not_awaited()
        self.assertEqual(result['movies_updated'], 7)
        self.assertEqual(result['movies_by_year'], {2025:3,2026:4})

    async def test_movie_range_reuses_movie_entry_point(self):
        with patch.object(sync, 'refresh_movies', new_callable=AsyncMock) as movies:
            await sync.sync_movie_range(2025,2026)
        self.assertEqual(list(movies.call_args.args[0]), [2025,2026])
        with self.assertRaises(ValueError):
            await sync.sync_movie_range(2026,2025)

    async def test_empty_years_make_no_requests(self):
        with patch.object(sync, 'MetacriticClient') as client:
            for entry in [sync.refresh_tv, sync.refresh_movies]:
                with self.assertRaises(ValueError):
                    await entry([])
        client.assert_not_called()


class CLIDispatchTests(unittest.TestCase):
    def test_existing_commands_dispatch_without_network(self):
        import runpy
        from pathlib import Path
        cases = [
            (['--refresh','--year','2026','--force'], 'refresh_all', {'year':2026,'force':True}),
            (['--movies-year','2025'], 'sync_movies', {'year':2025}),
            (['--movies-range','2025','2026'], 'sync_movie_range', {'start_year':2025,'end_year':2026}),
            (['--refresh-year','2026'], 'sync_seasons', {'refresh_year':2026}),
            (['--backfill-dates','2021','2025'], 'backfill_dates', {'start_year':2021,'end_year':2025}),
        ]
        for arguments, expected, values in cases:
            with self.subTest(arguments=arguments):
                calls = []
                def capture(coroutine):
                    calls.append((coroutine.cr_code.co_name, dict(coroutine.cr_frame.f_locals)))
                    coroutine.close()
                with patch('sys.argv', ['sync.py', *arguments]), patch('asyncio.run', side_effect=capture), patch(
                        'httpx.AsyncClient.send', side_effect=AssertionError('Unexpected network')):
                    runpy.run_path(str(Path(sync.__file__)), run_name='__main__')
                self.assertEqual(len(calls),1)
                self.assertEqual(calls[0][0],expected)
                for key, value in values.items():
                    self.assertEqual(calls[0][1][key],value)
