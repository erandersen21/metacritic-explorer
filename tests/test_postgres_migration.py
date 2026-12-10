import asyncio
from datetime import datetime
import io
import os
from pathlib import Path
import tempfile
from threading import get_ident
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import sessionmaker
from streamlit.testing.v1 import AppTest

from metacritic.database import (
    Base, DateEnrichmentRecord, LetterboxdFilm, LetterboxdImport, LetterboxdSource,
    MovieRecord, SeasonRecord, ShowRecord, create_database_engine, database_url,
    refresh_now,
)
from metacritic.letterboxd import import_zip
from metacritic.models import SeasonListResponse
from migrate_sqlite_to_postgres import MigrationError, migrate, verify_rows
import sync


METACRITIC_SEASON_ID = 5_017_363_767


class DatabaseConfigurationTests(unittest.TestCase):
    def test_neon_url_retains_credentials_and_query_options(self):
        for scheme in ("postgres", "postgresql", "postgresql+psycopg"):
            with self.subTest(scheme=scheme):
                url = database_url(f"{scheme}://user:a%40b@host/db?sslmode=require&channel_binding=require")
                self.assertEqual(url.drivername, "postgresql+psycopg")
                self.assertEqual(url.password, "a@b")
                self.assertEqual(dict(url.query), {"sslmode": "require", "channel_binding": "require"})
        self.assertEqual(database_url("sqlite:///metacritic.db").get_backend_name(), "sqlite")
        with self.assertRaises(ValueError):
            database_url("mysql://host/db")

    def test_refresh_clock_preserves_naive_wall_time(self):
        with patch.dict(os.environ, {"METACRITIC_REFRESH_TIMEZONE": "America/New_York"}):
            with patch("metacritic.database.datetime") as clock:
                clock.now.return_value = datetime(2025, 3, 9, 4)
                self.assertEqual(refresh_now(), datetime(2025, 3, 9, 4))
                self.assertEqual(clock.now.call_args.args[0].key, "America/New_York")

    def test_sqlite_generates_ids_after_large_explicit_season_id(self):
        with create_engine("sqlite://").begin() as connection:
            Base.metadata.create_all(connection)
            seasons = SeasonRecord.__table__
            values = dict(show_id=40, show_slug="example-tv", season_number=2)
            connection.execute(seasons.insert().values(id=METACRITIC_SEASON_ID, **values))
            generated = connection.execute(seasons.insert().values(**values))
            self.assertEqual(generated.inserted_primary_key[0], METACRITIC_SEASON_ID + 1)


@unittest.skipUnless(os.environ.get("TEST_POSTGRES_URL"), "Set TEST_POSTGRES_URL for PostgreSQL integration tests")
class PostgresMigrationTests(unittest.TestCase):
    def setUp(self):
        # Only create and drop this test's randomly named schema.
        self.admin = create_database_engine(os.environ["TEST_POSTGRES_URL"])
        self.addCleanup(self.admin.dispose)
        self.schema = f"metacritic_test_{uuid4().hex}"
        with self.admin.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {self.schema}")
        self.addCleanup(self.drop_schema)

        self.url = self.admin.url.update_query_dict({"options": f"-csearch_path={self.schema}"})
        self.target = create_database_engine(self.url)
        self.addCleanup(self.target.dispose)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "snapshot #1.sqlite3"
        self.sqlite = create_engine(f"sqlite:///{self.source}")
        self.addCleanup(self.sqlite.dispose)
        Base.metadata.create_all(self.sqlite)

    def drop_schema(self):
        with self.admin.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA {self.schema} CASCADE")

    def seed(self):
        timestamp = datetime(2025, 7, 2, 10, 20, 30, 456789)
        with self.sqlite.begin() as connection:
            for table, row in (
                (ShowRecord, dict(id=40, title="Example TV", slug="example-tv",
                                  seasons_fetched=True, seasons_last_fetched=timestamp)),
                (SeasonRecord, dict(id=METACRITIC_SEASON_ID, show_id=40, show_slug="example-tv", season_number=2,
                                    premiere_date="2025-03-10", metascore=71, review_count=12)),
                (MovieRecord, dict(id=62, title="Synthetíc Movie", slug="synthetic-movie",
                                   release_year=2025, release_date="2025-07", last_fetched=timestamp,
                                   metascore=80, review_count=20)),
                (DateEnrichmentRecord, dict(season_id=METACRITIC_SEASON_ID,
                                            source_date="2025-03", checked_at=timestamp)),
                (LetterboxdSource, dict(name="watched.csv", rows_json="[]")),
                (LetterboxdFilm, dict(key="synthetic", title="Synthetíc Movie", year=2025,
                                     movie_id=62, watched=True, rating="4.5", manual=True)),
                (LetterboxdImport, dict(id=1, imported_at=timestamp)),
            ):
                connection.execute(table.__table__.insert().values(**row))
        return timestamp

    def test_migration_and_app_workflows(self):
        timestamp = self.seed()
        snapshot = self.source.read_bytes()
        counts, absent = migrate(self.source, self.url)
        self.assertEqual(counts, dict.fromkeys(Base.metadata.tables, 1))
        self.assertEqual(absent, [])
        self.assertEqual(inspect(self.target).get_table_names(), [])
        self.assertEqual(migrate(self.source, self.url, apply=True), (counts, []))
        self.assertEqual(self.source.read_bytes(), snapshot)
        with self.assertRaisesRegex(MigrationError, "must be empty"):
            migrate(self.source, self.url, apply=True)

        sessions = sessionmaker(self.target, expire_on_commit=False)
        with sessions() as session:
            self.assertEqual(session.get(DateEnrichmentRecord, METACRITIC_SEASON_ID).checked_at, timestamp)
            self.assertEqual(session.get(MovieRecord, 62).last_fetched, timestamp)
            self.assertEqual(session.get(ShowRecord, 40).seasons_last_fetched, timestamp)
            self.assertEqual(session.get(LetterboxdImport, 1).imported_at, timestamp)
            film = session.get(LetterboxdFilm, "synthetic")
            self.assertTrue(film.manual)
            self.assertEqual(film.movie_id, 62)
            generated = (
                ShowRecord(title="Next show", slug="next-show"),
                SeasonRecord(show_id=40, show_slug="example-tv", season_number=3),
                MovieRecord(title="Next movie", slug="next-movie"),
                LetterboxdImport(imported_at=timestamp),
            )
            session.add_all(generated)
            session.flush()
            self.assertEqual([record.id for record in generated], [41, METACRITIC_SEASON_ID + 1, 63, 2])
            session.rollback()

            result = SeasonListResponse.model_validate({"data": {"items": [
                {"id": METACRITIC_SEASON_ID, "title": "Season 2",
                 "seasonNumber": 2, "premiereDate": "2025-03"}
            ]}})
            show = session.get(ShowRecord, 40)
            sync.save_show_seasons(
                session, show, result, enrichment_attempts={METACRITIC_SEASON_ID: "2025-03"}
            )
            self.assertEqual(session.get(SeasonRecord, METACRITIC_SEASON_ID).premiere_date, "2025-03-10")

            archive = io.BytesIO()
            with ZipFile(archive, "w") as zipped:
                zipped.writestr("watchlist.csv", "Date,Name,Year,Letterboxd URI\n"
                                 "2025-07-02,Next year movie,2026,https://letterboxd.com/film/example/\n")
            import_zip(session, archive.getvalue())
            self.assertTrue(session.scalar(select(LetterboxdFilm).where(LetterboxdFilm.watchlist)).active)

        with patch("metacritic.database.SessionLocal", sessions):
            app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py")).run(timeout=20)
        self.assertFalse(app.exception)
        shows = app.tabs[2].dataframe[0].value
        self.assertEqual(shows["Title"].tolist(), ["Example TV"])
        self.assertEqual(shows["Released seasons"].tolist(), [1])
        with self.assertRaises(IntegrityError):
            with self.target.begin() as connection:
                connection.execute(SeasonRecord.__table__.insert().values(
                    id=70, show_id=999, show_slug="missing", season_number=1,
                ))

    def test_corroborated_partial_replaces_full_date_on_postgres(self):
        self.seed()
        migrate(self.source, self.url, apply=True)
        sessions = sessionmaker(self.target)
        season_id = METACRITIC_SEASON_ID
        result = SeasonListResponse.model_validate({"data": {"items": [
            {"id": season_id, "title": "Season 2", "seasonNumber": 2, "premiereDate": "2030-09"}
        ]}})
        timestamp = datetime(2025, 7, 2)
        with sessions.begin() as session:
            sync.write_season_rows(session, [
                (40, "example-tv", result, {}, {}, {season_id: "2025-03-10"})
            ], timestamp)
        with sessions.begin() as session:
            self.assertEqual(session.get(SeasonRecord, season_id).premiere_date, "2030-09")
            session.get(SeasonRecord, season_id).premiere_date = "2025-03-12"
        with sessions.begin() as session:
            sync.write_season_rows(session, [
                (40, "example-tv", result, {}, {}, {season_id: "2025-03-10"})
            ], timestamp)
        with sessions() as session:
            self.assertEqual(session.get(SeasonRecord, season_id).premiere_date, "2025-03-12")

    def test_repair_plan_read_and_apply_on_postgres(self):
        from repair_season_dates import apply_proposals, read_seasons, report_rows

        self.seed()
        migrate(self.source, self.url, apply=True)
        with self.target.begin() as db:
            db.exec_driver_sql("SET TRANSACTION READ ONLY")
            row, = read_seasons(db)
        correction = dict(id=row.id, show_id=row.show_id, slug=row.slug, number=row.number,
                          premiere=row.premiere, season_list_date="2030", composer_date="2030-09",
                          proposed_date="2030-09")
        report = {"corrections": [correction]}
        with self.target.begin() as db:
            self.assertEqual(apply_proposals(db, [correction]), 1)
            self.assertEqual(report_rows(db, report), ([row.id], [], []))
            self.assertEqual(apply_proposals(db, [correction]), 0)
            self.assertEqual(db.scalar(select(SeasonRecord.review_count)), 12)

    def test_orphan_rejection_leaves_destination_empty(self):
        with self.sqlite.begin() as connection:
            connection.execute(SeasonRecord.__table__.insert().values(
                id=51, show_id=40, show_slug="missing", season_number=2,
            ))
        with self.assertRaisesRegex(MigrationError, "foreign key check"):
            migrate(self.source, self.url, apply=True)
        self.assertEqual(inspect(self.target).get_table_names(), [])

    def test_postgresql_database_work_uses_a_worker_and_records_metrics(self):
        sessions = sessionmaker(self.target)
        caller_thread = get_ident()
        metrics = sync.RefreshMetrics()

        def read():
            with sessions() as session:
                session.execute(select(1))
                return get_ident()

        async def run():
            with metrics.track_database(self.target):
                return await sync.refresh_database(read)

        with patch.object(sync, "SessionLocal", sessions):
            self.assertNotEqual(asyncio.run(run()), caller_thread)
        self.assertEqual(metrics.database["statements"], 1)
        self.assertEqual(metrics.database["checkouts"], 1)

    def test_legacy_schema_and_transaction_failure(self):
        self.seed()
        with self.sqlite.begin() as connection:
            for table in (DateEnrichmentRecord, LetterboxdFilm, LetterboxdImport, LetterboxdSource):
                table.__table__.drop(connection)
            connection.exec_driver_sql("UPDATE movies SET title = 'bad' || char(0) || 'value'")
            connection.exec_driver_sql("UPDATE movies SET review_count = 5017363767")
        with self.assertRaises(MigrationError) as result:
            migrate(self.source, self.url, apply=True)
        self.assertIn("movies.title: 1 row(s) text contains a NUL", str(result.exception))
        self.assertIn("movies.review_count: 1 row(s) outside the PostgreSQL signed 32-bit", str(result.exception))
        self.assertNotIn("5017363767", str(result.exception))
        self.assertEqual(inspect(self.target).get_table_names(), [])
        with self.sqlite.begin() as connection:
            connection.exec_driver_sql("UPDATE movies SET title = 'Restored', review_count = 20")

        class DriverError(Exception):
            sqlstate = "22003"

        private_data = "value that must remain private"
        def fail_movie_verification(connection, table, rows):
            if table.name == "movies":
                raise DataError("INSERT", {"private": private_data}, DriverError(private_data))
            return verify_rows(connection, table, rows)

        with patch("migrate_sqlite_to_postgres.verify_rows", side_effect=fail_movie_verification):
            with self.assertRaisesRegex(MigrationError, r"movies \(SQLSTATE 22003\)") as result:
                migrate(self.source, self.url, apply=True)
        self.assertNotIn(private_data, str(result.exception))
        self.assertEqual(inspect(self.target).get_table_names(), [])
        counts, absent = migrate(self.source, self.url, apply=True)
        self.assertEqual(absent, ["date_enrichment_attempts", "letterboxd_films",
                                  "letterboxd_import", "letterboxd_sources"])
        self.assertTrue(all(counts[name] == 0 for name in absent))


if __name__ == "__main__":
    unittest.main()
