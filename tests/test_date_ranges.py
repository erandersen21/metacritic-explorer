from datetime import date
from pathlib import Path
import unittest
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from streamlit.testing.v1 import AppTest

from metacritic.database import Base, MovieRecord, SeasonRecord, ShowRecord
from stats import filter_date_range, get_benchmark_population


class DateRangeTests(unittest.TestCase):
    def test_exact_dates_inclusive_and_invalid(self):
        for column in ["Premiere", "Release"]:
            df = pd.DataFrame({column: ["2025-10-16", "2026-10-16", "2025-10-15",
                                       "2026-10-17", "2025", "2025-10", None,
                                       "2025-02-30", "20251016"], "Year": [2025]*9})
            result, excluded = filter_date_range(df, column, date(2025, 10, 16), date(2026, 10, 16))
            self.assertEqual(result.index.tolist(), [0, 1])
            self.assertEqual(excluded, 5)
            result, _ = filter_date_range(df, column, date(2025, 10, 16), date(2025, 10, 16))
            self.assertEqual(result.index.tolist(), [0])
            with self.assertRaises(ValueError):
                filter_date_range(df, column, date(2026, 1, 1), date(2025, 1, 1))

    def test_benchmark_years_and_missing(self):
        df = pd.DataFrame({"Year": [2020, 2021, 2023, 2024, 2025, 2026]})
        _, years, missing = get_benchmark_population(df, 2025)
        self.assertEqual(years, [2020, 2021, 2022, 2023, 2024])
        self.assertEqual(missing, [2022])
        _, years, missing = get_benchmark_population(df, 2026)
        self.assertEqual(years, [2021, 2022, 2023, 2024, 2025])
        self.assertEqual(missing, [2022])


class DateRangeUITests(unittest.TestCase):
    def test_both_tabs_filters_statistics_and_no_network(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                               poolclass=StaticPool)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        with sessions() as session:
            session.add(ShowRecord(id=1, title="Example", slug="example"))
            # Include complete benchmark years plus boundary, partial, and outside rows.
            dates = [f"{year}-01-01" for year in range(2020, 2025)] + [
                "2025-10-16", "2026-10-16", "2025", "2026-10-17"]
            for i, value in enumerate(dates, 1):
                session.add(SeasonRecord(id=i, show_id=1, show_slug="example",
                    season_slug=f"season-{i}", season_number=i, premiere_date=value,
                    metascore=70+i, review_count=i))
                session.add(MovieRecord(id=i, title=f"Movie {i}", slug=f"movie-{i}",
                    release_date=value, release_year=int(value[:4]), metascore=70+i,
                    review_count=i))
            session.commit()
        try:
            with patch("metacritic.database.SessionLocal", sessions), patch(
                "sync.refresh_tv"
            ) as refresh, patch("sync.refresh_movies") as movies_refresh, patch("httpx.AsyncClient.send", side_effect=AssertionError("Unexpected network")):
                app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py")).run()
                self.assertFalse(app.exception)
                for prefix in ["tv", "movie"]:
                    app.radio(key=f"{prefix}_date_mode").set_value("Date range")
                app.run()
                for prefix in ["tv", "movie"]:
                    app.date_input(key=f"{prefix}_start_date").set_value(date(2025, 10, 16))
                    app.date_input(key=f"{prefix}_end_date").set_value(date(2026, 10, 16))
                app.run()
                self.assertFalse(app.exception)
                for table in [app.tabs[0].dataframe[0], app.tabs[1].dataframe[0]]:
                    self.assertEqual(len(table.value), 2)
                    self.assertEqual(table.value["Reviews"].tolist(), [7, 6])
                    self.assertTrue(table.value["Metacritic"].str.startswith("https://www.metacritic.com/").all())
                    self.assertTrue(table.value["Score Quintile"].notna().all())
                self.assertTrue(any("Oct 16, 2025 – Oct 16, 2026" in h.value for h in app.subheader))
                self.assertTrue(any("Excluded 1" in c.value for c in app.caption))
                self.assertTrue(any("2020–2024" in c.value for c in app.caption))
                # Stats describe the range population before optional user filters.
                self.assertTrue(any("Average:** 76.5" in m.value for m in app.markdown))
                app.number_input(key="tv_min_reviews").set_value(7)
                app.text_input(key="movie_search").set_value("Movie 6")
                app.run()
                self.assertFalse(app.exception)
                self.assertEqual(app.dataframe[0].value["Reviews"].tolist(), [7])
                self.assertEqual(app.dataframe[1].value["Reviews"].tolist(), [6])
                app.selectbox(key="tv_season_type").set_value("New shows")
                app.multiselect(key="movie_score_quintiles").set_value(["Bottom 20%"])
                app.run()
                self.assertFalse(app.exception)
                self.assertTrue(app.dataframe[0].value.empty)
                self.assertTrue(app.dataframe[1].value.empty)
                app.selectbox(key="tv_season_type").set_value("Returning shows")
                app.multiselect(key="movie_score_quintiles").set_value(["Top 20%"])
                app.multiselect(key="tv_review_quintiles").set_value(["Most reviewed 20%"])
                app.number_input(key="movie_min_score").set_value(77)
                app.run()
                self.assertFalse(app.exception)
                self.assertEqual(app.dataframe[0].value["Reviews"].tolist(), [7])
                self.assertTrue(app.dataframe[1].value.empty)
                app.number_input(key="movie_min_score").set_value(0)
                app.multiselect(key="tv_review_quintiles").set_value([])
                app.multiselect(key="movie_score_quintiles").set_value([])
                app.date_input(key="tv_start_date").set_value(date(2027, 1, 1))
                app.run()
                self.assertFalse(app.exception)
                self.assertTrue(any("Start date" in e.value for e in app.error))
                self.assertTrue(app.dataframe[0].value.empty)
                # Single year retains partial dates and its original benchmark anchor.
                app.radio(key="tv_date_mode").set_value("Single year")
                app.radio(key="movie_date_mode").set_value("Single year")
                app.run()
                app.selectbox(key="tv_year").set_value(2025)
                app.selectbox(key="movie_year").set_value(2025)
                app.number_input(key="tv_min_reviews").set_value(0)
                app.selectbox(key="tv_season_type").set_value("All")
                app.text_input(key="movie_search").set_value("")
                app.run()
                self.assertFalse(app.exception)
                self.assertIn("2025", app.dataframe[0].value["Premiere"].tolist())
                self.assertIn("2025", app.dataframe[1].value["Release"].tolist())
                app.selectbox(key="tv_year").set_value(2026)
                app.run()
                self.assertTrue(any("2021–2025" in c.value for c in app.caption))
                app.radio(key="tv_date_mode").set_value("Date range")
                app.run()
                app.date_input(key="tv_start_date").set_value(date(2024, 1, 1))
                app.run()
                self.assertFalse(app.exception)
                self.assertTrue(any("Missing: 2019" in w.value for w in app.warning))
                refresh.assert_not_called()
                movies_refresh.assert_not_called()
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
