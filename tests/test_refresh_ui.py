from datetime import date
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from streamlit import cache_data
from streamlit.testing.v1 import AppTest

from metacritic.database import Base, MovieRecord, SeasonRecord, ShowRecord


class RefreshUITests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        with self.sessions() as session:
            session.add(ShowRecord(id=1, title='Example', slug='example'))
            for year in range(2020, 2027):
                session.add(SeasonRecord(id=year, show_id=1, show_slug='example',
                    season_number=year-2019, premiere_date=f'{year}-01-19', metascore=80,
                    review_count=10))
                session.add(MovieRecord(id=year, title=f'Movie {year}', slug=f'movie-{year}',
                    release_year=year, release_date=f'{year}-01-19', metascore=80,
                    review_count=10))
            session.commit()
        async def refresh(**kwargs):
            kwargs['progress']('Refreshing selected years')
            return dict(years=kwargs['years'], successes=2, skipped_shows=3,
                        movies_updated=4, failures=0, total_duration=1.2)
        self.refresh = AsyncMock(side_effect=refresh)
        self.movies = AsyncMock(side_effect=refresh)
        self.patches = [patch('metacritic.database.SessionLocal', self.sessions),
                        patch('sync.refresh_tv', self.refresh),
                        patch('sync.refresh_movies', self.movies),
                        patch('httpx.AsyncClient.send', side_effect=AssertionError('Network forbidden'))]
        for p in self.patches: p.start()
        self.app_path = str(Path(__file__).resolve().parents[1] / 'app.py')
        self.app = AppTest.from_file(self.app_path).run()
        self.assertFalse(self.app.exception)

    def tearDown(self):
        cache_data.clear()
        for p in reversed(self.patches): p.stop()
        self.engine.dispose()

    def assert_refresh(self, years, force=False, key="tv"):
        self.assertFalse(self.app.exception)
        call = (self.refresh if key == "tv" else self.movies).call_args.kwargs
        self.assertEqual(call['years'], years)
        if key == 'tv':
            self.assertEqual(call['force'], force)
        else:
            self.assertNotIn('force', call)
        self.assertTrue(callable(call['progress']))

    def test_tab_bookmarks_and_invalid_default(self):
        labels = ['TV Seasons', 'Movies', 'TV Shows']
        self.assertEqual([tab.label for tab in self.app.tabs], labels)
        self.assertEqual(self.app.session_state['tab'], 'TV Seasons')
        for label in [*labels, 'unknown']:
            with self.subTest(label=label):
                app = AppTest.from_file(self.app_path)
                app.query_params = {'tab': label, 'source': 'saved'}
                app.run()
                self.assertFalse(app.exception)
                expected = label if label in labels else 'TV Seasons'
                self.assertEqual(app.session_state['tab'], expected)
                self.assertEqual(app.query_params.get('tab', 'TV Seasons'), expected)
                self.assertEqual(app.query_params['source'], 'saved')
        self.refresh.assert_not_called()
        self.movies.assert_not_called()

    def test_tab_persists_across_refresh_and_reload(self):
        app = self.app
        app.query_params = {'source': 'saved'}
        app.run()
        # AppTest has no tab click method. Change the bound widget state.
        app.session_state['tab'] = 'Movies'
        app.run()
        self.refresh.assert_not_called()
        self.movies.assert_not_called()
        for action in ['movie_refresh', 'movie_reload']:
            app.button(key=action).click().run()
            self.assertFalse(app.exception)
            self.assertEqual(app.session_state['tab'], 'Movies')
            self.assertEqual(app.query_params, {'tab': 'Movies', 'source': 'saved'})
        self.movies.assert_awaited_once()
        self.refresh.assert_not_called()

    def test_single_year_and_independent_tab_actions(self):
        app = self.app
        self.assertNotIn('Refresh year', [n.label for n in app.number_input])
        self.assertFalse(app.checkbox(key='tv_full_refresh').value)
        self.assertNotIn('movie_full_refresh', [c.key for c in app.checkbox])
        app.selectbox(key='tv_year').set_value(2026)
        app.selectbox(key='movie_year').set_value(2023)
        app.text_input(key='tv_search').set_value('Example')
        app.number_input(key='tv_min_reviews').set_value(5)
        app.run()
        self.assertEqual(app.button(key='tv_refresh').label, 'Refresh TV 2026')
        app.button(key='tv_refresh').click().run()
        self.assert_refresh([2026])
        self.assertEqual(app.text_input(key='tv_search').value, 'Example')
        self.assertEqual(app.number_input(key='tv_min_reviews').value, 5)
        self.assertEqual(app.selectbox(key='movie_year').value, 2023)
        self.assertTrue(any('TV shows updated: 2' in message.value for message in app.success))
        self.movies.assert_not_awaited()
        app.button(key='movie_refresh').click().run()
        self.assert_refresh([2023], key="movie")
        self.assertEqual(self.refresh.await_count, 1)
        app.checkbox(key="tv_full_refresh").check().run()
        app.button(key='tv_refresh').click().run()
        self.assert_refresh([2026], force=True)
        count = self.refresh.await_count
        app.button(key='movie_reload').click().run()
        self.assertEqual(self.refresh.await_count, count)

    def test_inclusive_ranges_invalid_range_and_state(self):
        app = self.app
        app.radio(key='tv_date_mode').set_value('Date range').run()
        app.date_input(key='tv_start_date').set_value(date(2025,1,19))
        app.date_input(key='tv_end_date').set_value(date(2026,10,25))
        app.run()
        self.assertEqual(app.button(key='tv_refresh').label, 'Refresh TV 2025–2026')
        app.button(key='tv_refresh').click().run()
        self.assert_refresh([2025,2026])
        self.assertEqual(app.date_input(key='tv_start_date').value, date(2025,1,19))
        self.assertEqual(app.date_input(key='tv_end_date').value, date(2026,10,25))
        self.assertEqual(app.radio(key='tv_date_mode').value, 'Date range')
        app.radio(key='movie_date_mode').set_value('Date range').run()
        app.date_input(key='movie_start_date').set_value(date(2023,1,1))
        app.date_input(key='movie_end_date').set_value(date(2025,12,31))
        app.run()
        app.button(key='movie_refresh').click().run()
        self.assert_refresh([2023,2024,2025], key="movie")
        app.date_input(key='movie_start_date').set_value(date(2026,1,1)).run()
        self.assertTrue(app.button(key='movie_refresh').disabled)
        self.assertFalse(app.button(key='tv_refresh').disabled)

    def test_refresh_reloads_cached_database_reads(self):
        async def update(**kwargs):
            with self.sessions() as session:
                session.get(SeasonRecord,2026).review_count = 88
                session.commit()
            return dict(years=kwargs['years'], successes=1, skipped_shows=0,
                        movies_updated=1, failures=0, total_duration=.1)
        self.refresh.side_effect = update
        self.assertEqual(self.app.radio(key="shows_date_mode").value, "All time")
        self.assertEqual(self.app.selectbox(key="shows_sort").value, "Total reviews")
        self.assertEqual(self.app.tabs[2].dataframe[0].value["Total reviews"].tolist(), [70])
        self.app.button(key='tv_refresh').click().run()
        self.assertFalse(self.app.exception)
        self.assertEqual(self.app.dataframe[0].value['Reviews'].tolist(), [88])
        self.assertEqual(self.app.dataframe[1].value['Reviews'].tolist(), [10])
        self.assertEqual(self.app.tabs[2].dataframe[0].value["Total reviews"].tolist(), [148])
        with self.sessions() as session:
            session.get(SeasonRecord, 2020).review_count = 12
            session.commit()
        self.app.button(key="shows_reload").click().run()
        self.assertFalse(self.app.exception)
        self.assertEqual(self.app.tabs[2].dataframe[0].value["Total reviews"].tolist(), [150])
        self.refresh.assert_awaited_once()
        self.movies.assert_not_awaited()

    def test_show_premiere_filters_keep_later_seasons(self):
        app = self.app
        app.radio(key="shows_date_mode").set_value("Single year").run()
        app.selectbox(key="shows_year").set_value(2020).run()
        self.assertEqual(app.tabs[2].dataframe[0].value["Total reviews"].tolist(), [70])
        app.radio(key="shows_date_mode").set_value("Date range").run()
        app.date_input(key="shows_start_date").set_value(date(2021, 1, 1))
        app.date_input(key="shows_end_date").set_value(date(2021, 12, 31))
        app.run()
        self.assertTrue(app.tabs[2].dataframe[0].value.empty)
        app.date_input(key="shows_start_date").set_value(date(2020, 1, 19))
        app.date_input(key="shows_end_date").set_value(date(2020, 1, 19))
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.tabs[2].dataframe[0].value["Total reviews"].tolist(), [70])
        app.number_input(key="shows_min_average_reviews").set_value(10.1).run()
        self.assertTrue(app.tabs[2].dataframe[0].value.empty)
        self.refresh.assert_not_awaited()
        self.movies.assert_not_awaited()

    def test_optional_review_count_coverage_and_lower_bound_filter(self):
        app = self.app
        with self.sessions() as session:
            session.get(SeasonRecord, 2020).review_count = None
            session.commit()
        app.button(key="shows_reload").click().run()
        self.assertNotIn("Missing review counts", app.tabs[2].dataframe[0].value)
        app.checkbox(key="shows_show_missing_counts").check().run()
        app.number_input(key="shows_min_average_reviews").set_value(8.5).run()
        self.assertFalse(app.exception)
        row = app.tabs[2].dataframe[0].value.iloc[0]
        self.assertEqual(row["Missing review counts"], 1)
        self.assertAlmostEqual(row["Reviews per released season"], 60 / 7)
        self.assertEqual(row["Reviews per reviewed season"], 10)
        app.number_input(key="shows_min_average_reviews").set_value(8.6).run()
        self.assertTrue(app.tabs[2].dataframe[0].value.empty)

    def test_errors_and_partial_failures_are_visible(self):
        self.refresh.side_effect = RuntimeError('Backend unavailable')
        self.app.button(key='tv_refresh').click().run()
        self.assertFalse(self.app.exception)
        self.assertTrue(any('Backend unavailable' in e.value for e in self.app.error))
        self.refresh.side_effect = None
        self.refresh.return_value = dict(years=[2026], successes=1, skipped_shows=2,
            movies_updated=3, failures=1, total_duration=.5)
        self.app.button(key='tv_refresh').click().run()
        self.assertFalse(self.app.exception)
        self.assertTrue(any('Failures: 1' in e.value for e in self.app.warning))
        self.assertFalse(self.app.error)

    def test_tab_errors_and_results_remain_independent(self):
        self.refresh.side_effect = RuntimeError('TV unavailable')
        self.app.button(key='tv_refresh').click().run()
        self.movies.assert_not_awaited()
        self.app.button(key='movie_refresh').click().run()
        self.assert_refresh([2026], key='movie')
        self.assertTrue(any('Movies updated: 4' in m.value for m in self.app.success))
        self.assertTrue(any('TV unavailable' in m.value for m in self.app.error))
        self.movies.side_effect = RuntimeError('Movies unavailable')
        self.app.button(key='movie_refresh').click().run()
        self.refresh.side_effect = None
        self.refresh.return_value = dict(years=[2026], successes=1, skipped_shows=2,
                                        failures=0, total_duration=.1)
        self.app.button(key='tv_refresh').click().run()
        self.assertTrue(any('TV shows updated: 1' in m.value for m in self.app.success))
        self.assertTrue(any('Movies unavailable' in m.value for m in self.app.error))
        self.assertFalse(any('TV unavailable' in m.value for m in self.app.error))

    def test_movie_status_uses_full_dates_and_intersects_range(self):
        from datetime import timedelta
        today = date.today()
        tomorrow = today + timedelta(days=1)
        with self.sessions.begin() as session:
            for i, day in enumerate([today, tomorrow, None]):
                session.add(MovieRecord(id=3000+i, title=f'Boundary {i}', slug=f'b-{i}',
                    release_year=(day or today).year, release_date=day.isoformat() if day else None,
                    metascore=70, review_count=41))
        app = self.app
        app.button(key='movie_reload').click().run()
        app.text_input(key='movie_search').set_value('Boundary').run()
        def titles():
            self.assertFalse(app.exception)
            return set(app.tabs[1].dataframe[0].value['Title'])
        self.assertEqual(app.selectbox(key='movie_release_status').value, 'All movies')
        self.assertIn('Boundary 2', titles())
        app.selectbox(key='movie_release_status').set_value('Released only').run()
        self.assertEqual(titles(), {'Boundary 0'})
        app.radio(key='movie_date_mode').set_value('Date range').run()
        app.date_input(key='movie_start_date').set_value(today)
        app.date_input(key='movie_end_date').set_value(tomorrow)
        app.selectbox(key='movie_release_status').set_value('Upcoming only').run()
        self.assertEqual(titles(), {'Boundary 1'})
        app.date_input(key='movie_end_date').set_value(today).run()
        self.assertEqual(titles(), set())
        self.movies.assert_not_awaited()
