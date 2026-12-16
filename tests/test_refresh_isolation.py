"""Exercise tab buttons through real sync/client code with an in-memory HTTP transport."""
from datetime import date
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from streamlit.testing.v1 import AppTest

from metacritic.database import Base, MovieRecord, SeasonRecord, ShowRecord


class RefreshIsolationTests(unittest.TestCase):
    def exercise_tab(self, key):
        engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                               poolclass=StaticPool)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with sessions() as session:
            session.add(ShowRecord(id=1, title='Example', slug='example'))
            for year in [2025, 2026]:
                session.add(SeasonRecord(id=year, show_id=1, show_slug='example',
                    season_number=year-2024, premiere_date=f'{year}-01-19', metascore=80,
                    review_count=10))
                session.add(MovieRecord(id=year, title=f'Movie {year}', slug=f'movie-{year}',
                    release_year=year, release_date=f'{year}-01-19', metascore=80, review_count=10))
            session.commit()
        requests, writes = [], []

        def record_write(conn, cursor, statement, parameters, context, executemany):
            sql = statement.lower().strip()
            if sql.startswith(('insert ', 'update ', 'delete ')):
                writes.append(sql)
        event.listen(engine, 'before_cursor_execute', record_write)

        def respond(request):
            requests.append(request)
            if key == 'movie':
                self.assertEqual(request.url.path, '/finder/metacritic/web')
                self.assertEqual(request.url.params['mcoTypeId'], '2')
                year = int(request.url.params['releaseYearMin'])
                items = [dict(id=year, title=f'Movie {year}', slug=f'movie-{year}',
                    premiereYear=year, releaseDate=f'{year}-01-19',
                    criticScoreSummary={'score':80, 'reviewCount':99})]
                return httpx.Response(200, json={'data': {'items': items, 'totalResults': 1}})
            self.assertNotIn('/finder/', request.url.path)
            if '/articles/' in request.url.path:
                return httpx.Response(200, json={})
            self.assertEqual(request.url.path, '/shows/metacritic/example/seasons/web')
            return httpx.Response(200, json={'data': {'items': [
                dict(id=year, title='Example', seasonNumber=year-2024,
                     premiereDate=f'{year}-01-19', criticScoreSummary={'score':80,'reviewCount':88})
                for year in [2025,2026]]}})

        client_type = httpx.AsyncClient
        def client(**kwargs):
            return client_type(**kwargs, transport=httpx.MockTransport(respond))
        try:
            with patch('metacritic.database.SessionLocal', sessions), patch('sync.SessionLocal', sessions), patch(
                    'sync.init_db'), patch('metacritic.client.httpx.AsyncClient', side_effect=client):
                app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'app.py')).run()
                app.radio(key=f'{key}_date_mode').set_value('Date range').run()
                app.date_input(key=f'{key}_start_date').set_value(date(2025,1,19))
                app.date_input(key=f'{key}_end_date').set_value(date(2026,10,25))
                app.run()
                app.button(key=f'{key}_refresh').click().run()
                self.assertFalse(app.exception)
                self.assertFalse(app.error)
                self.assertTrue(writes)
                forbidden = ['movies'] if key == 'tv' else ['shows', 'seasons', 'date_enrichment_attempts']
                for sql in writes:
                    self.assertFalse(any(table in sql for table in forbidden), sql)
                with sessions() as session:
                    for year in [2025,2026]:
                        self.assertEqual(session.get(MovieRecord,year).review_count, 99 if key == 'movie' else 10)
                        self.assertEqual(session.get(SeasonRecord,year).review_count, 88 if key == 'tv' else 10)
                if key == 'movie':
                    upcoming = [r for r in requests if 'releaseType' in r.url.params]
                    self.assertEqual(len(upcoming), int(date.today().year <= 2026))
                    self.assertEqual(len(requests) - len(upcoming), 4)
                    self.assertEqual({(int(r.url.params['releaseYearMin']), r.url.params['sortBy'])
                        for r in requests}, {(y, direction) for y in [2025,2026]
                                              for direction in ['releaseDate','-releaseDate']})
                    self.assertTrue(any('Movies updated: 2' in m.value for m in app.success))
                else:
                    self.assertEqual(sum('/seasons/web' in r.url.path for r in requests), 1)
                    app.button(key='tv_refresh').click().run()
                    self.assertEqual(sum('/seasons/web' in r.url.path for r in requests), 1)
                    app.checkbox(key='tv_full_refresh').check().run()
                    app.button(key='tv_refresh').click().run()
                    self.assertEqual(sum('/seasons/web' in r.url.path for r in requests), 2)
        finally:
            engine.dispose()

    def test_tv_button_never_requests_or_writes_movies(self):
        self.exercise_tab('tv')

    def test_movie_button_never_requests_or_writes_tv(self):
        self.exercise_tab('movie')

    def test_upcoming_pages_shared_per_refresh_and_scoped_to_selected_years(self):
        import asyncio
        import sync

        year = date.today().year
        offsets = []
        engine = create_engine('sqlite://', poolclass=StaticPool,
                               connect_args={'check_same_thread': False})
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)

        def respond(request):
            params = request.url.params
            if 'releaseType' not in params:
                return httpx.Response(200, json={'data': {'items': [], 'totalResults': 0}})
            self.assertEqual(params['releaseType'], 'coming-soon')
            offset = int(params['offset'])
            offsets.append(offset)
            items = [dict(id=i, title=str(i), slug=str(i), premiereYear=year+i,
                          releaseDate=f'{year+i}-12-31',
                          criticScoreSummary={'score':68, 'reviewCount':47+len(offsets)})
                     for i in ([2] if offset == 0 else [0,1])]
            return httpx.Response(200, json={'data': {'items': items, 'totalResults': 52}})

        client_type = httpx.AsyncClient
        def client(**kwargs):
            return client_type(**kwargs, transport=httpx.MockTransport(respond))

        with patch('sync.SessionLocal', sessions), patch('sync.init_db'), patch(
                'metacritic.client.httpx.AsyncClient', side_effect=client):
            for count in (49, 51):
                result = asyncio.run(sync.refresh_movies([year-1, year, year+1]))
                self.assertEqual(result['movies_by_year'], {year-1:0, year:1, year+1:1})
                with sessions() as session:
                    self.assertIsNone(session.get(MovieRecord, 2))
                    self.assertEqual(session.get(MovieRecord, 0).review_count, count)
                    self.assertEqual(session.get(MovieRecord, 1).metascore, 68)
        self.assertEqual(offsets, [0, 50, 0, 50])
