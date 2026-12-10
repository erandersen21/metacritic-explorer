from datetime import date
import unittest

import pandas as pd

from metacritic.show_stats import aggregate_shows, filter_and_sort_shows


def season(show_id, number, premiere, reviews=None, score=None, positive=None, mixed=None, negative=None):
    return {
        "Show ID": show_id, "Show slug": f"show-{show_id}",
        "Title": "Show [A]" if show_id in (1, 4) else f"Show {show_id}",
        "Season": number, "Premiere": premiere, "Reviews": reviews, "Metascore": score,
        "Positive": positive, "Mixed": mixed, "Negative": negative,
    }


class ShowStatsTests(unittest.TestCase):
    def setUp(self):
        self.shows = aggregate_shows(pd.DataFrame([
            season(1, 1, "2020-03-01", 100, 80, 80, 15, 5),
            season(1, 2, "2021", 40, 60, 20, 15, 5),
            season(1, 3, "2022-03", 25),
            season(1, 4, "2022-04", 6, 101),
            season(1, 5, "2023-01", 0, 100, 0, 0, 0),
            season(1, 6, "2023-02", 0),
            season(1, 7, "2024-02", 0),
            season(1, 8, "2024-03-15", 0),
            season(1, 0, "2019", 999, 90),
            season(1, 9, "2024-03-16", 999, 90),
            season(1, 10, "2024-03", 999, 90),
            season(1, 11, "2024", 999, 90),
            season(1, 12, "2024-04", 999, 90),
            season(1, 13, None, 999, 90),
            season(1, 14, "2023-02-29", 999, 90),
            season(2, 1, "2020", None, 50),
            season(2, 2, "2021", 45, 90),
            season(3, 2, "2021"),
            season(4, 1, "2020-01-01", 0),
            season(5, 1, "2030-01-01", 100),
        ]), as_of=date(2024, 3, 15))

    def test_lifetime_metrics_and_release_cutoff(self):
        self.assertEqual(set(self.shows.index), {1, 2, 3, 4})
        show = self.shows.loc[1]
        self.assertEqual(show["Original premiere"], "2020-03-01")
        self.assertEqual(show["Latest season premiere"], "2024-03-15")
        self.assertEqual(show["Released seasons"], 8)
        self.assertEqual(show["Reviewed seasons"], 4)
        self.assertEqual(show["Scored seasons"], 3)
        self.assertEqual(show["Total reviews"], 171)
        self.assertEqual(show["Reviews per released season"], 21.375)
        self.assertEqual(f'{show["Reviews per released season"]:.1f}', "21.4")
        self.assertEqual(show["Reviews per reviewed season"], 42.75)
        self.assertEqual(show["Average Metascore"], 80)
        self.assertAlmostEqual(show["Derived weighted Metascore"], (80 * 100 + 60 * 40) / 140)
        self.assertEqual(show[["Positive", "Mixed", "Negative"]].tolist(), [100, 30, 10])
        self.assertEqual(show["Metacritic"], "https://www.metacritic.com/tv/show-1/")

    def test_missing_review_counts_and_scores(self):
        partial = self.shows.loc[2]
        self.assertEqual(partial["Total reviews"], 45)
        self.assertEqual(partial["Reviews per released season"], 22.5)
        self.assertEqual(partial["Missing review counts"], 1)
        self.assertEqual(partial["Reviews per reviewed season"], 45)
        self.assertEqual(partial["Average Metascore"], 70)
        self.assertEqual(partial["Derived weighted Metascore"], 90)

        unknown = self.shows.loc[3]
        for column in ["Original premiere", "Total reviews", "Positive", "Average Metascore",
                       "Derived weighted Metascore", "Reviews per reviewed season", "Reviews per released season"]:
            self.assertTrue(pd.isna(unknown[column]), column)

        self.assertEqual(unknown["Missing review counts"], 1)

        zero = self.shows.loc[4]
        self.assertEqual(zero["Total reviews"], 0)
        self.assertEqual(zero["Reviews per released season"], 0)
        self.assertEqual(zero["Reviewed seasons"], 0)
        self.assertEqual(zero["Missing review counts"], 0)
        self.assertTrue(pd.isna(zero["Reviews per reviewed season"]))

    def test_entirely_missing_columns(self):
        as_of = date(2024, 3, 15)
        self.assertTrue(aggregate_shows(pd.DataFrame([season(1, 1, None)]), as_of).empty)
        shows = aggregate_shows(pd.DataFrame([season(1, 2, "2020")]), as_of)
        self.assertTrue(pd.isna(shows.loc[1, "Total reviews"]))
        self.assertTrue(filter_and_sort_shows(shows, year=2020).empty)

    def test_premiere_date_filter_keeps_lifetime_metrics(self):
        self.assertEqual(filter_and_sort_shows(self.shows, year=2020).index.tolist(), [1, 2, 4])
        self.assertTrue(filter_and_sort_shows(self.shows, year=2021).empty)
        results = filter_and_sort_shows(self.shows, premiere_range=(date(2020, 1, 1), date(2020, 3, 1)))
        self.assertEqual(results.index.tolist(), [1, 4])
        self.assertEqual(results.loc[1, "Total reviews"], 171)

    def test_sort_and_filters(self):
        for metric, expected in [
            ("Total reviews", [1, 2, 4, 3]),
            ("Reviews per released season", [2, 1, 4, 3]),
            ("Average Metascore", [1, 2, 3, 4]),
            ("Derived weighted Metascore", [2, 1, 3, 4]),
            ("Released seasons", [1, 2, 3, 4]),
        ]:
            with self.subTest(metric=metric):
                self.assertEqual(filter_and_sort_shows(self.shows, sort_by=metric).index.tolist(), expected)
        results = filter_and_sort_shows(self.shows, search="[a]", minimums={
            "Released seasons": 2, "Reviewed seasons": 2, "Total reviews": 50,
            "Reviews per released season": 21.37, "Average Metascore": 79,
        })
        self.assertEqual(results.index.tolist(), [1])
        self.assertEqual(filter_and_sort_shows(
            self.shows, minimums={"Reviews per released season": 22}
        ).index.tolist(), [2])
        self.assertEqual(filter_and_sort_shows(self.shows, minimums={"Total reviews": 0}).index.tolist(),
                         [1, 2, 4])
