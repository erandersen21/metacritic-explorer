from calendar import monthrange
from datetime import date

import pandas as pd

from stats import filter_date_range


def premiere_period_end(value: str) -> date | None:
    """Return the last possible premiere day, preserving the source precision."""
    try:
        if len(value) == 4:
            end = date.fromisoformat(f"{value}-12-31")
            return end if end.isoformat()[:4] == value else None
        if len(value) == 7:
            start = date.fromisoformat(f"{value}-01")
            if start.isoformat()[:7] == value:
                return start.replace(day=monthrange(start.year, start.month)[1])
        if len(value) == 10:
            end = date.fromisoformat(value)
            return end if end.isoformat() == value else None
    except ValueError:
        pass
    return None


def aggregate_shows(seasons: pd.DataFrame, as_of: date) -> pd.DataFrame:
    """Aggregate the regular seasons whose premiere period has ended."""
    if seasons.empty:
        return pd.DataFrame()

    regular = seasons.loc[seasons["Season"].gt(0)].copy()
    period_ends = {
        value: premiere_period_end(value) for value in regular["Premiere"].dropna().unique()
    }
    released_dates = {value for value, end in period_ends.items() if end is not None and end <= as_of}
    released = regular.loc[regular["Premiere"].isin(released_dates)].copy()
    if released.empty:
        return pd.DataFrame()

    numeric_columns = ["Reviews", "Metascore", "Positive", "Mixed", "Negative"]
    released[numeric_columns] = released[numeric_columns].astype("float64")
    counts = released["Reviews"].where(released["Reviews"].ge(0))
    scores = released["Metascore"].where(released["Metascore"].between(0, 100))
    released["Reviews"] = counts
    released["Metascore"] = scores
    released["Reviewed"] = counts.gt(0)
    released["Weight"] = counts.where(counts.gt(0) & scores.notna())
    released["Weighted points"] = scores * released["Weight"]

    groups = released.groupby("Show ID", sort=False)
    shows = groups.agg(**{
        "Title": ("Title", "first"),
        "Show slug": ("Show slug", "first"),
        "Latest season premiere": ("Premiere", "max"),
        "Released seasons": ("Season", "size"),
        "Reviewed seasons": ("Reviewed", "sum"),
        "Scored seasons": ("Metascore", "count"),
        "Average Metascore": ("Metascore", "mean"),
    })
    valid_dates = {value for value, end in period_ends.items() if end is not None}
    first_seasons = regular.loc[regular["Season"].eq(1) & regular["Premiere"].isin(valid_dates)]
    shows["Original premiere"] = first_seasons.groupby("Show ID")["Premiere"].min()

    totals = groups[["Reviews", "Positive", "Mixed", "Negative", "Weight", "Weighted points"]].sum(min_count=1)
    shows["Total reviews"] = totals["Reviews"]
    shows["Reviews per released season"] = totals["Reviews"].div(shows["Released seasons"])
    shows["Missing review counts"] = shows["Released seasons"] - groups["Reviews"].count()
    shows["Reviews per reviewed season"] = totals["Reviews"].div(
        shows["Reviewed seasons"].where(shows["Reviewed seasons"].gt(0))
    )
    shows["Derived weighted Metascore"] = totals["Weighted points"].div(totals["Weight"])
    shows[["Positive", "Mixed", "Negative"]] = totals[["Positive", "Mixed", "Negative"]]
    shows["Metacritic"] = "https://www.metacritic.com/tv/" + shows["Show slug"] + "/"
    return shows[[
        "Title", "Total reviews", "Reviews per released season", "Average Metascore",
        "Derived weighted Metascore", "Released seasons", "Original premiere",
        "Latest season premiere", "Reviewed seasons", "Scored seasons",
        "Reviews per reviewed season", "Missing review counts", "Positive", "Mixed", "Negative", "Metacritic",
    ]]


def filter_and_sort_shows(
    shows: pd.DataFrame,
    *,
    search: str = "",
    year: int | None = None,
    premiere_range: tuple[date, date] | None = None,
    minimums: dict[str, int | float | None] | None = None,
    sort_by: str = "Total reviews",
) -> pd.DataFrame:
    """Apply inclusive premiere and metric filters to the lifetime aggregates."""
    if shows.empty:
        return shows

    if year is not None:
        shows = shows.loc[shows["Original premiere"].str[:4].eq(f"{year:04d}")]
    if premiere_range is not None:
        shows, _ = filter_date_range(shows, "Original premiere", *premiere_range)
    if search.strip():
        shows = shows.loc[shows["Title"].str.contains(search.strip(), case=False, regex=False)]
    for metric, minimum in (minimums or {}).items():
        if minimum is not None:
            shows = shows.loc[shows[metric].ge(minimum)]
    return shows.sort_values([sort_by, "Title"], ascending=[False, True], na_position="last")
