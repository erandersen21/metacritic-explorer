import csv
import io
import unittest
from zipfile import ZipFile
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from metacritic.database import Base, MovieRecord, LetterboxdFilm, LetterboxdImport
from metacritic.letterboxd import parse_zip, import_zip, confirm_match, normalize_rating, MAX_ZIP


def export(files):
    data = io.BytesIO()
    with ZipFile(data, 'w') as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return data.getvalue()


def table(rows=(), rating=False):
    text = io.StringIO(newline='')
    writer = csv.writer(text)
    writer.writerow(['Date', 'Name', 'Year', 'Letterboxd URI'] + (['Rating'] if rating else []))
    for title, year, slug, *stars in rows:
        writer.writerow(['2026-01-01', title, year, 'https://letterboxd.com/' + slug] + (stars if rating else []))
    return text.getvalue()


class LetterboxdTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.session = self.sessions()
        self.session.add_all([
            MovieRecord(id=1, title='A Movie!', slug='a', release_year=2025),
            MovieRecord(id=2, title='Ambiguous', slug='b', release_year=2024),
            MovieRecord(id=3, title='Ambiguous', slug='c', release_year=2024),
            MovieRecord(id=4, title='A Movie!', slug='d', release_year=2023),
        ])
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def films(self):
        return self.session.query(LetterboxdFilm).filter_by(active=True).all()

    def test_duplicate_sources_rating_and_reimports(self):
        row = ('A Movie!', 2025, 'film/a')
        data = export({'watched.csv': table([row]), 'watchlist.csv': table([row]),
            'ratings.csv': table([row + ('4.50',)], True),
            'diary.csv': table([('A Movie!', 2025, 'person/film/a/1', '2'),
                                ('A Movie!', 2025, 'person/film/a/2', '3')], True)})
        for _ in range(2):
            self.assertEqual(import_zip(self.session, data), [])
            film, = self.films()
            self.assertEqual(film.movie_id, 1)
            self.assertTrue(film.watched and film.watchlist)
            self.assertEqual(float(film.rating), 4.5)
        self.assertIsNotNone(self.session.get(LetterboxdImport, 1).imported_at)
        # Missing sources preserve their prior contents; present empty source clears it.
        missing = import_zip(self.session, export({'watchlist.csv': table()}))
        self.assertIn('ratings.csv', missing)
        film, = self.films()
        self.assertFalse(film.watchlist)
        self.assertEqual(float(film.rating), 4.5)

    def test_matching_and_manual_persistence(self):
        data = export({'watched.csv': table([
            (' a   movie! ', 2025, 'film/a'), ('Ambiguous', 2024, 'film/amb'),
            ('A Movie!', 2022, 'film/other'), ('Old film', 1930, 'film/old')])})
        import_zip(self.session, data)
        films = {f.title.strip(): f for f in self.films()}
        self.assertEqual(films['a   movie!'].movie_id, 1)
        self.assertIsNone(films['Ambiguous'].movie_id)
        self.assertIsNone(films['A Movie!'].movie_id)
        confirm_match(self.session, films['Ambiguous'].key, 2)
        with self.assertRaises(ValueError):
            confirm_match(self.session, films['A Movie!'].key, 4)
        confirm_match(self.session, films['A Movie!'].key, 4, allow_year_conflict=True)
        import_zip(self.session, data)
        self.assertEqual(self.session.get(LetterboxdFilm, films['Ambiguous'].key).movie_id, 2)
        import_zip(self.session, export({'watched.csv': table()}))
        self.assertEqual(len(self.films()), 0)
        import_zip(self.session, data)
        self.assertEqual(self.session.get(LetterboxdFilm, films['Ambiguous'].key).movie_id, 2)
        confirm_match(self.session, films['a   movie!'].key, None)
        import_zip(self.session, data)
        self.assertIsNone(self.session.get(LetterboxdFilm, films['a   movie!'].key).movie_id)

    def test_multiple_letterboxd_candidates_not_auto_matched(self):
        import_zip(self.session, export({'watched.csv': table([
            ('A Movie!', 2025, 'film/a'), ('A Movie!', 2025, 'film/b')])}))
        self.assertEqual(len(self.films()), 2)
        self.assertTrue(all(f.movie_id is None for f in self.films()))

    def test_invalid_imports_preserve_snapshot_and_time(self):
        import_zip(self.session, export({'watched.csv': table([('A Movie!', 2025, 'film/a')])}))
        timestamp = self.session.get(LetterboxdImport, 1).imported_at
        invalid = [b'not a zip', export({'other.csv': 'ignored'}),
            export({'watched.csv': 'Name,Year\nA,2025'}),
            export({'watched.csv': 'Name,Year,Letterboxd URI\n"unclosed'}),
            export({'watched.csv': 'Name,Year,Letterboxd URI\nA,2025,https://evil.test/a'}),
            export({'../watched.csv': table()}),
            export({'ratings.csv': table([('A', 2025, 'film/a', '6')], True)}),
            export({'watched.csv': b'\xff\xfe'}),
            export({'watched.csv': 'Name,Year,Letterboxd URI\nA,2025'}),
            export({'watched.csv': table([('Different title', 2025, 'film/a')]),
                    'ratings.csv': table([('A Movie!', 2025, 'film/a', '4')], True)})]
        for data in invalid:
            with self.subTest(data=data[:20]):
                with self.assertRaises(ValueError):
                    import_zip(self.session, data)
                self.assertEqual(len(self.films()), 1)
                self.assertEqual(self.films()[0].title, 'A Movie!')
                self.assertEqual(self.session.get(LetterboxdImport, 1).imported_at, timestamp)

    def test_optional_files_headers_identifiers_and_limits(self):
        data = export({'ratings.csv': 'Name,Year,Letterboxd URI,Rating,IMDb ID\nA Movie!,2025,https://boxd.it/abc,4,tt123\n',
                       'lists/watched.csv': 'unrelated', 'readme.txt': 'ignored'})
        self.assertIn('watched.csv', import_zip(self.session, data))
        film, = self.films()
        self.assertTrue(film.watched)
        self.assertIn('tt123', film.identifiers_json)
        with self.assertRaises(ValueError):
            parse_zip(b'x' * (MAX_ZIP + 1))
        with self.assertRaises(ValueError):
            parse_zip(export({'watched.csv': 'Name,Name,Year,Letterboxd URI\n'}))

    def test_rating_normalization(self):
        for value, expected in [('', None), (' 4.50 ', '4.5'), ('5', '5'), ('0.5', '0.5')]:
            self.assertEqual(normalize_rating(value), expected)
        for value in ['0', '6', '4.2', 'NaN', 'Infinity', 'stars']:
            with self.assertRaises(ValueError):
                normalize_rating(value)

    def test_diagnostics_are_read_only_and_distinguish_catalog_gaps(self):
        from metacritic.letterboxd import matching_diagnostics
        import_zip(self.session, export({'watched.csv': table([
            ('Old film', 1930, 'film/old'), ('A Movie!', 2022, 'film/year'),
            ('Ambiguous', 2024, 'film/amb'), ('Missing', 2025, 'film/missing'),
            ('Unknown year', '', 'film/unknown'), ('Manual', 1931, 'film/manual')])}))
        confirm_match(self.session, 'https://letterboxd.com/film/manual', None)
        films = self.films()
        before = [(f.key, f.movie_id, f.manual) for f in films]
        rows = matching_diagnostics(films, self.session.query(MovieRecord).all())
        by_title = {r['Title']: r for r in rows}
        self.assertEqual(by_title['Old film']['Category'], 'Likely missing from catalog')
        self.assertTrue(all(r['Category'] == 'Manual review' for r in rows if r['Title'] != 'Old film'))
        self.assertEqual(by_title['Ambiguous']['Reason'], 'Ambiguous title/year')
        self.assertIn('(2023)', by_title['A Movie!']['Same-title candidates'])
        self.assertEqual(before, [(f.key, f.movie_id, f.manual) for f in films])
        self.assertFalse(self.session.dirty)

    def test_diary_only_match_survives_film_url_added(self):
        import_zip(self.session, export({'diary.csv': table([('A Movie!', 2025, 'person/film/a/1')])}))
        film, = self.films()
        confirm_match(self.session, film.key, 1)
        import_zip(self.session, export({'watched.csv': table([('A Movie!', 2025, 'film/a')])}))
        film, = self.films()
        self.assertTrue(film.manual)
        self.assertEqual(film.movie_id, 1)


    def test_limits_and_duplicate_members(self):
        from unittest.mock import patch
        data = export({'watched.csv': table([('A Movie!', 2025, 'film/a')])})
        with patch('metacritic.letterboxd.MAX_CSV', 10):
            with self.assertRaises(ValueError):
                parse_zip(data)
        with patch('metacritic.letterboxd.MAX_ROWS', 0):
            with self.assertRaises(ValueError):
                parse_zip(data)
        archive = io.BytesIO()
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            with ZipFile(archive, 'w') as zipped:
                zipped.writestr('watched.csv', table())
                zipped.writestr('watched.csv', table())
        with self.assertRaises(ValueError):
            parse_zip(archive.getvalue())

    def test_database_failure_rolls_back_snapshot(self):
        from unittest.mock import patch
        import_zip(self.session, export({'watched.csv': table([('A Movie!', 2025, 'film/a')])}))
        timestamp = self.session.get(LetterboxdImport, 1).imported_at
        with patch.object(self.session, 'commit', side_effect=RuntimeError('write failure')):
            with self.assertRaises(RuntimeError):
                import_zip(self.session, export({'watched.csv': table()}))
        self.assertEqual(len(self.films()), 1)
        self.assertEqual(self.session.get(LetterboxdImport, 1).imported_at, timestamp)
        self.assertEqual(self.session.get(MovieRecord, 1).title, 'A Movie!')

    def test_new_catalog_entries_and_manual_reservations(self):
        from metacritic.letterboxd import reconcile
        import_zip(self.session, export({'watched.csv': table([
            ('Missing movie', 2026, 'film/missing'), ('Different title', 2026, 'film/different')])}))
        self.assertTrue(all(f.movie_id is None for f in self.films()))
        self.session.add(MovieRecord(id=5, title='Missing movie', slug='missing', release_year=2026))
        self.session.flush()
        reconcile(self.session)
        self.session.commit()
        self.assertEqual(self.session.get(LetterboxdFilm, 'https://letterboxd.com/film/missing').movie_id, 5)
        confirm_match(self.session, 'https://letterboxd.com/film/different', 5)
        self.assertIsNone(self.session.get(LetterboxdFilm, 'https://letterboxd.com/film/missing').movie_id)
        with self.assertRaises(ValueError):
            confirm_match(self.session, 'https://letterboxd.com/film/missing', 5)


class LetterboxdUITests(unittest.TestCase):
    def test_import_filter_review_correction_and_failure(self):
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from sqlalchemy.pool import StaticPool
        from streamlit.testing.v1 import AppTest
        engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        with sessions() as session:
            session.add_all([MovieRecord(id=i, title=f'Movie {i}', slug=f'movie-{i}',
                release_year=2026, release_date='2026-01-01', metascore=80, review_count=i)
                for i in (1, 2)])
            session.commit()
        data = export({'watched.csv': table([('Movie 1', 2026, 'film/movie-1')]),
            'ratings.csv': table([('Movie 1', 2026, 'film/movie-1', '4.5')], True),
            'watchlist.csv': table([('Movie 2', 2026, 'film/movie-2')])})
        upload = SimpleNamespace(size=len(data), getvalue=lambda: data)
        try:
            with patch('metacritic.database.SessionLocal', sessions), patch('streamlit.file_uploader', return_value=upload), patch('httpx.AsyncClient.send', side_effect=AssertionError('No network')):
                app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'app.py')).run()
                app.button(key='letterboxd_import').click().run()
                self.assertFalse(app.exception)
                frame = app.tabs[1].dataframe[0].value
                self.assertEqual(frame['Watched'].tolist(), [False, True])
                self.assertEqual(frame['Watchlist'].tolist(), [True, False])
                self.assertEqual(frame['Your rating'].dropna().tolist(), [4.5])
                self.assertTrue(any('Missing files' in w.value for w in app.warning))
                self.assertTrue(any('Last successful import:' in m.value for m in app.markdown))
                app.selectbox(key='movie_watched').set_value('Watched').run()
                self.assertEqual(app.tabs[1].dataframe[0].value['Title'].tolist(), ['Movie 1'])
                app.selectbox(key='movie_watched').set_value('Unwatched').run()
                self.assertEqual(app.tabs[1].dataframe[0].value['Title'].tolist(), ['Movie 2'])
                app.selectbox(key='movie_watchlist').set_value('Not on watchlist').run()
                self.assertTrue(app.tabs[1].dataframe[0].value.empty)
                app.selectbox(key='movie_watched').set_value('All')
                app.selectbox(key='movie_watchlist').set_value('All')
                app.checkbox(key='letterboxd_review_all').check().run()
                app.selectbox(key='letterboxd_review').set_value('https://letterboxd.com/film/movie-1').run()
                app.button(key='letterboxd_confirm').click().run()
                self.assertFalse(app.exception)
                with sessions() as session:
                    film = session.get(LetterboxdFilm, 'https://letterboxd.com/film/movie-1')
                    self.assertTrue(film.manual)
                    self.assertIsNone(film.movie_id)
                upload.getvalue = lambda: b'invalid zip'
                app.button(key='letterboxd_import').click().run()
                self.assertFalse(app.exception)
                self.assertTrue(any('previous snapshot preserved' in e.value for e in app.error))
                with sessions() as session:
                    self.assertEqual(session.query(LetterboxdFilm).count(), 2)
        finally:
            engine.dispose()
