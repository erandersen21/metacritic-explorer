import asyncio
from datetime import date, datetime, timedelta

import pandas as pd
import streamlit as st
from sqlalchemy.engine import Engine

from metacritic.database import (
    LetterboxdFilm,
    LetterboxdImport,
    MovieRecord,
    SeasonRecord,
    SessionLocal,
    ShowRecord,
    init_db,
)

from metacritic.show_stats import aggregate_shows, filter_and_sort_shows
from metacritic.letterboxd import import_zip, confirm_match, reconcile, matching_diagnostics, MAX_ZIP

from stats import (
    calculate_distribution_stats,
    get_benchmark_population,
    filter_date_range,
    review_quintile_label,
    score_quintile_label,
)

from sync import refresh_movies, refresh_tv


# =========================================================
# Page setup
# =========================================================

st.set_page_config(
    page_title="Metacritic Explorer",
    page_icon="🎬",
    layout="wide",
)

st.title("Metacritic Explorer")

current_year = datetime.now().year


# =========================================================
# Data loading
# =========================================================

@st.cache_resource(hash_funcs={Engine: id})
def initialize_schema(bind):
    init_db(bind)
    return True


with SessionLocal() as schema_session:
    database_bind = schema_session.get_bind()
    initialize_schema(database_bind)


@st.cache_data(hash_funcs={Engine: id})
def load_seasons(bind: Engine) -> pd.DataFrame:
    with SessionLocal(bind=bind) as session:
        rows = (
            session.query(
                ShowRecord.id.label('show_id'),
                ShowRecord.slug.label('canonical_show_slug'),
                ShowRecord.title,
                SeasonRecord.show_slug,
                SeasonRecord.season_number,
                SeasonRecord.season_slug,
                SeasonRecord.premiere_date,
                SeasonRecord.metascore,
                SeasonRecord.review_count,
                SeasonRecord.positive_count,
                SeasonRecord.neutral_count,
                SeasonRecord.negative_count,
            )
            .join(
                SeasonRecord,
                SeasonRecord.show_id == ShowRecord.id,
            )
            .filter(
                SeasonRecord.season_number != 0
            )
            .all()
        )

    data = []

    for row in rows:
        premiere = row.premiere_date

        year = None

        if premiere and len(premiere) >= 4:
            try:
                year = int(premiere[:4])
            except ValueError:
                pass

        if row.season_slug:
            url = (
                f"https://www.metacritic.com/tv/"
                f"{row.show_slug}/"
                f"{row.season_slug}/"
            )
        else:
            url = (
                f"https://www.metacritic.com/tv/"
                f"{row.show_slug}/"
            )

        data.append(
            {
                "Show ID": row.show_id,
                "Show slug": row.canonical_show_slug,
                "Title": row.title,
                "Season": row.season_number,
                "Premiere": premiere,
                "Year": year,
                "Metascore": row.metascore,
                "Reviews": row.review_count,
                "Positive": row.positive_count,
                "Mixed": row.neutral_count,
                "Negative": row.negative_count,
                "Metacritic": url,
            }
        )

    return pd.DataFrame(data)


@st.cache_data(max_entries=2, hash_funcs={Engine: id})
def load_show_stats(bind: Engine, as_of: date) -> pd.DataFrame:
    """Build lifetime stats, including coverage of known review counts."""
    return aggregate_shows(load_seasons(bind), as_of)


@st.cache_data
def load_movies() -> pd.DataFrame:
    with SessionLocal() as session:
        reconcile(session)
        session.commit()
        personal = {f.movie_id: f for f in session.query(LetterboxdFilm).filter_by(active=True).all()
                    if f.movie_id is not None}
        rows = session.query(MovieRecord).all()

    data = []

    for movie in rows:
        film = personal.get(movie.id)
        data.append(
            {
                "Title": movie.title,
                "Release": movie.release_date,
                "Watched": bool(film and film.watched),
                "Your rating": float(film.rating) if film and film.rating else None,
                "Watchlist": bool(film and film.watchlist),
                "Letterboxd": film.url if film else None,
                "Year": movie.release_year,
                "Metascore": movie.metascore,
                "Reviews": movie.review_count,
                "Positive": movie.positive_count,
                "Mixed": movie.neutral_count,
                "Negative": movie.negative_count,
                "Metacritic": (
                    f"https://www.metacritic.com/"
                    f"movie/{movie.slug}/"
                ),
            }
        )

    return pd.DataFrame(data)


def render_letterboxd():
    with st.expander("Letterboxd integration", expanded=False):
        st.caption("Local imported snapshot, not live Letterboxd account data. No login or network access. "
                   "Unmatched films may be outside the local Metacritic catalog. "
                   "Unwatched means no watched record in the imported data.")
        with SessionLocal() as session:
            imported = session.get(LetterboxdImport, 1)
            st.write(f"Last successful import: {imported.imported_at:%Y-%m-%d %H:%M:%S} UTC"
                     if imported else "No Letterboxd snapshot imported yet.")
        if report := st.session_state.pop("letterboxd_import_report", None):
            st.success("Letterboxd snapshot imported.")
            if report["missing"]:
                st.warning("Missing files; previous data retained where available: " + ", ".join(report["missing"]))
        upload = st.file_uploader("Official Letterboxd account-export ZIP (maximum 50 MB)", type=["zip"],
                                  key="letterboxd_zip")
        st.caption("Supplied CSVs replace their previous snapshots. Missing CSVs retain previous data. "
                   "Use a header-only CSV to clear a category. Diary ratings are historical; "
                   "Your rating comes from ratings.csv.")
        if st.button("Import Letterboxd snapshot", disabled=upload is None, key="letterboxd_import"):
            try:
                if upload.size > MAX_ZIP:
                    raise ValueError("ZIP exceeds the 50 MB limit")
                with SessionLocal() as session:
                    missing = import_zip(session, upload.getvalue())
                load_movies.clear()
                st.session_state["letterboxd_import_report"] = {"missing": missing}
                st.rerun()
            except (ValueError, OSError) as error:
                st.error(f"Import failed; previous snapshot preserved: {error}")
        with SessionLocal() as session:
            films = session.query(LetterboxdFilm).filter_by(active=True).order_by(LetterboxdFilm.title).all()
            catalog = session.query(MovieRecord).order_by(MovieRecord.title).all()
        if not films:
            return
        st.write(f"{len(films)} imported films · {sum(f.movie_id is not None for f in films)} matched")
        diagnostics = matching_diagnostics(films, catalog)
        missing = sum(d['Category'] == 'Likely missing from catalog' for d in diagnostics)
        st.write(f"Matching diagnostics: {missing} likely missing from catalog · "
                 f"{len(diagnostics) - missing} for manual review")
        st.caption("Likely missing means no movies from that release year and no same-title candidate. "
                   "A represented year may still be incomplete. Manual review includes alternate titles, "
                   "different years, ambiguity, and saved unmatched decisions. No matching rules are changed.")
        if diagnostics and st.checkbox("Show matching diagnostics by year and film", key="letterboxd_diagnostics"):
            diagnostic_frame = pd.DataFrame(diagnostics)
            counts = diagnostic_frame.groupby(['Year', 'Category'], dropna=False).size().unstack(fill_value=0)
            st.dataframe(counts, alt="Unmatched Letterboxd films by release year and diagnostic category")
            st.dataframe(diagnostic_frame, hide_index=True,
                         alt="Unmatched Letterboxd films with reasons and same-title candidates")
        review_all = st.checkbox("Include matched films for correction", key="letterboxd_review_all")
        options = [f for f in films if review_all or f.movie_id is None]
        if not options:
            st.caption("All imported films have matches. Include matched films to review or correct them.")
            return
        by_key = {f.key: f for f in options}
        key = st.selectbox("Imported film to review", list(by_key),
            format_func=lambda k: f"{by_key[k].title} ({by_key[k].year or 'unknown year'}) · {k}",
            key="letterboxd_review")
        film = by_key[key]
        st.link_button("Open imported Letterboxd link", film.url)
        st.write(f"Current Metacritic ID: {film.movie_id or 'unmatched'} · "
                 f"{'manual decision' if film.manual else 'automatic matching'}")
        search = st.text_input("Search local Metacritic catalog for a match", value=film.title,
                               key=f"letterboxd_search_{key}")
        candidates = {m.id: m for m in catalog if search.casefold() in m.title.casefold()}
        selected = st.selectbox("Metacritic match", [None] + list(candidates),
            format_func=lambda mid: "Leave unmatched / clear match" if mid is None else
                f"{candidates[mid].title} ({candidates[mid].release_year or 'unknown year'}) · ID {mid}",
            key=f"letterboxd_candidate_{key}")
        conflict = selected is not None and film.year != candidates[selected].release_year
        allowed = st.checkbox("I confirm the different release years refer to the same film",
                              key=f"letterboxd_year_override_{key}") if conflict else False
        if conflict:
            st.warning("Release years differ. Confirm explicitly before saving this match.")
        if st.button("Save confirmed match decision", disabled=conflict and not allowed,
                     key="letterboxd_confirm"):
            try:
                with SessionLocal() as session:
                    confirm_match(session, key, selected, allow_year_conflict=allowed)
                load_movies.clear()
                st.rerun()
            except ValueError as error:
                st.error(str(error))


# =========================================================
# Distribution display helper
# =========================================================

def render_stats_column(
    heading: str,
    stats: dict,
):
    st.markdown(f"#### {heading}")

    if not stats:
        st.write("No data available.")
        return

    st.write(
        f"**Average:** "
        f"{stats['mean']:.1f}"
    )

    st.write(
        f"**Median:** "
        f"{stats['median']:.1f}"
    )

    st.write(
        f"**20th percentile:** "
        f"{stats['q20']:.1f}"
    )

    st.write(
        f"**40th percentile:** "
        f"{stats['q40']:.1f}"
    )

    st.write(
        f"**60th percentile:** "
        f"{stats['q60']:.1f}"
    )

    st.write(
        f"**80th percentile:** "
        f"{stats['q80']:.1f}"
    )


def reload_local_data(key=None):
    if key in (None, "tv"):
        load_seasons.clear()
        load_show_stats.clear()
    if key in (None, "movie"):
        load_movies.clear()


def run_period_refresh(key, years):
    """Run before the next script pass so cached reads and widget state stay aligned."""
    try:
        period = str(years[0]) if len(years) == 1 else f"{years[0]}–{years[-1]}"
        content = "TV" if key == "tv" else "Movies"
        with st.status(f"Refreshing {content} for {period}…", expanded=True) as status:
            progress = st.empty()
            if key == "tv":
                result = asyncio.run(refresh_tv(years=years,
                    force=st.session_state[f"{key}_full_refresh"], progress=progress.write))
            else:
                result = asyncio.run(refresh_movies(years=years, progress=progress.write))
            status.update(label=f"{content} refresh finished for {period}", state="complete")
        reload_local_data(key)
        st.session_state[f"{key}_refresh_result"] = result
        st.session_state.pop(f"{key}_refresh_error", None)
    except Exception as error:
        # A later stage can fail after earlier stages committed useful updates.
        reload_local_data(key)
        st.session_state.pop(f"{key}_refresh_result", None)
        st.session_state[f"{key}_refresh_error"] = str(error)


def render_period_refresh(key, label, years):
    st.markdown(f"**Viewing: {label}**")
    period = (str(years[0]) if len(years) == 1 else f"{years[0]}–{years[-1]}") if years else "selected period"
    content = "TV" if key == "tv" else "Movies"
    if key == "tv":
        refresh_col, full_col, reload_col = st.columns([3, 1, 2])
    else:
        refresh_col, reload_col = st.columns([3, 2])
    if key == "tv":
        with full_col:
            st.checkbox("Full Refresh", value=False, key=f"{key}_full_refresh",
                help="Bypasses the TV freshness and date-enrichment caches and may take considerably longer.")
    with refresh_col:
        st.button(f"Refresh {content} {period}", type="primary",
            key=f"{key}_refresh", disabled=not years,
            on_click=run_period_refresh, args=(key, years))
    with reload_col:
        st.button("Reload local data", key=f"{key}_reload", on_click=reload_local_data, args=(key,),
            help="Read the local database again without fetching from Metacritic.")
    st.caption(f"Refresh updates {'TV seasons' if key == 'tv' else 'movies'} for every selected calendar year.")
    if error := st.session_state.get(f"{key}_refresh_error"):
        st.error(f"{content} refresh failed: {error}")
    if result := st.session_state.get(f"{key}_refresh_result"):
        refreshed = ", ".join(map(str, result["years"]))
        counts = (f"TV shows updated: {result['successes']} · TV shows skipped: {result['skipped_shows']}"
                  if key == "tv" else f"Movies updated: {result['movies_updated']}")
        message = (f"Years refreshed: {refreshed} · {counts} · "
            f"Failures: {result['failures']} · Total elapsed: {result['total_duration']:.1f}s")
        (st.warning if result["failures"] else st.success)(message)
        with st.expander("Refresh measurements"):
            st.json(result)


def select_date_population(df, date_column, key):
    """Use the same period for local filtering and the tab's refresh action."""
    mode = st.radio(
        "Date mode", ["Single year", "Date range"],
        horizontal=True, key=f"{key}_date_mode",
    )
    years = sorted(set(df["Year"].dropna().astype(int).unique()) | {current_year}, reverse=True)
    default_year = current_year
    if mode == "Single year":
        selected_year = st.selectbox(
            "Year", years or [default_year],
            index=years.index(default_year) if years else 0,
            key=f"{key}_year",
        )
        render_period_refresh(key, str(selected_year), [int(selected_year)])
        return df[df["Year"] == selected_year].copy(), selected_year, str(selected_year), False

    start_col, end_col = st.columns(2)
    with start_col:
        start = st.date_input(
            "Start date", value=date(default_year, 1, 1),
            min_value=date(1, 1, 1), max_value=date(9999, 12, 31),
            key=f"{key}_start_date",
        )
    with end_col:
        end = st.date_input(
            "End date", value=date(default_year, 12, 31),
            min_value=date(1, 1, 1), max_value=date(9999, 12, 31),
            key=f"{key}_end_date",
        )
    label = f"{start:%b} {start.day}, {start.year} – {end:%b} {end.day}, {end.year}"
    if start > end:
        st.error("Start date must not be after end date.")
        render_period_refresh(key, label, [])
        return df.iloc[:0].copy(), start.year, label, True
    render_period_refresh(key, label, list(range(start.year, end.year + 1)))
    population, excluded = filter_date_range(df, date_column, start, end)
    if excluded:
        st.caption(
            f"Excluded {excluded} row(s) from the local {date_column.lower()} "
            "date data without valid full YYYY-MM-DD dates; "
            "their inclusion in this range cannot be determined."
        )
    return population, start.year, label, True


# =========================================================
# Tabs
# =========================================================

tv_tab, movies_tab, shows_tab = st.tabs(
    [
        "TV Seasons",
        "Movies",
        "TV Shows",
    ],
    key="tab",
    bind="query-params",
)


# =========================================================
# TV
# =========================================================

with tv_tab:
    seasons = load_seasons(database_bind)
    if seasons.empty:
        seasons = pd.DataFrame(columns=["Year", "Premiere"])
    year_df, selected_year, tv_date_label, tv_range_mode = select_date_population(
        seasons, "Premiere", "tv",
    )

    if seasons.empty:
        st.warning(
            "No TV season data found."
        )

    else:
        # -------------------------------------------------
        # Search
        # -------------------------------------------------

        search = st.text_input(
            "Search titles",
            key="tv_search",
        )

        # -------------------------------------------------
        # Main filters
        # -------------------------------------------------

        col1, col2, col3, col4 = (
            st.columns(4)
        )

        with col1:
            season_type = st.selectbox(
                "Season type",
                [
                    "All",
                    "New shows",
                    "Returning shows",
                ],
                key="tv_season_type",
            )

        with col2:
            scored_only = st.checkbox(
                "Only seasons with a Metascore",
                value=True,
                key="tv_scored_only",
            )

        with col3:
            min_reviews = st.number_input(
                "Minimum critic reviews",
                min_value=0,
                value=0,
                step=1,
                key="tv_min_reviews",
            )

        with col4:
            min_score = st.number_input(
                "Minimum Metascore",
                min_value=0,
                max_value=100,
                value=0,
                step=1,
                key="tv_min_score",
            )

        # -------------------------------------------------
        # Quintile filters
        # -------------------------------------------------

        quintile_col1, quintile_col2 = (
            st.columns(2)
        )

        with quintile_col1:
            selected_score_quintiles = (
                st.multiselect(
                    "Score quintiles",
                    [
                        "Top 20%",
                        "60th–80th percentile",
                        "40th–60th percentile",
                        "20th–40th percentile",
                        "Bottom 20%",
                    ],
                    key="tv_score_quintiles",
                )
            )

        with quintile_col2:
            selected_review_quintiles = (
                st.multiselect(
                    "Review-count quintiles",
                    [
                        "Most reviewed 20%",
                        "60th–80th percentile",
                        "40th–60th percentile",
                        "20th–40th percentile",
                        "Least reviewed 20%",
                    ],
                    key="tv_review_quintiles",
                )
            )

        # -------------------------------------------------
        # Selected-year population
        # -------------------------------------------------

        total_seasons = len(year_df)

        scored_seasons = (
            year_df["Metascore"]
            .notna()
            .sum()
        )

        # -------------------------------------------------
        # Current-year statistics
        # -------------------------------------------------

        tv_current_score_stats = (
            calculate_distribution_stats(
                year_df,
                "Metascore",
            )
        )

        tv_current_scored_population = (
            year_df[
                year_df["Metascore"]
                .notna()
            ]
        )

        tv_current_review_stats = (
            calculate_distribution_stats(
                tv_current_scored_population,
                "Reviews",
            )
        )

        # -------------------------------------------------
        # Five-year benchmark
        # -------------------------------------------------

        (
            tv_benchmark_df,
            tv_benchmark_years,
            tv_missing_benchmark_years,
        ) = get_benchmark_population(
            seasons,
            selected_year,
        )

        tv_benchmark_scored = (
            tv_benchmark_df[
                tv_benchmark_df[
                    "Metascore"
                ].notna()
            ]
        )

        tv_benchmark_score_stats = (
            calculate_distribution_stats(
                tv_benchmark_scored,
                "Metascore",
            )
        )

        tv_benchmark_review_stats = (
            calculate_distribution_stats(
                tv_benchmark_scored,
                "Reviews",
            )
        )


        # -------------------------------------------------
        # Assign benchmark quintile categories
        # -------------------------------------------------

        if (
            not tv_missing_benchmark_years
            and tv_benchmark_score_stats
        ):
            year_df[
                "Score Quintile"
            ] = (
                year_df["Metascore"].apply(
                    lambda score:
                    score_quintile_label(
                        score,
                        tv_benchmark_score_stats,
                    )
                )
            )

        else:
            year_df[
                "Score Quintile"
            ] = None


        if (
            not tv_missing_benchmark_years
            and tv_benchmark_review_stats
        ):
            year_df[
                "Review Quintile"
            ] = year_df.apply(
                lambda row: (
                    review_quintile_label(
                        row["Reviews"],
                        tv_benchmark_review_stats,
                    )
                    if pd.notna(
                        row["Metascore"]
                    )
                    else None
                ),
                axis=1,
            )

        else:
            year_df[
                "Review Quintile"
            ] = None

        # -------------------------------------------------
        # User filters
        # -------------------------------------------------

        if search:
            year_df = year_df[
                year_df["Title"]
                .str.contains(
                    search,
                    case=False,
                    na=False,
                )
            ]

        if season_type == "New shows":
            year_df = year_df[
                year_df["Season"] == 1
            ]

        elif (
            season_type
            == "Returning shows"
        ):
            year_df = year_df[
                year_df["Season"] > 1
            ]

        if scored_only:
            year_df = year_df[
                year_df[
                    "Metascore"
                ].notna()
            ]

        year_df = year_df[
            year_df["Reviews"]
            .fillna(0)
            >= min_reviews
        ]

        year_df = year_df[
            year_df["Metascore"]
            .fillna(0)
            >= min_score
        ]

        if selected_score_quintiles:
            year_df = year_df[
                year_df[
                    "Score Quintile"
                ].isin(
                    selected_score_quintiles
                )
            ]

        if selected_review_quintiles:
            year_df = year_df[
                year_df[
                    "Review Quintile"
                ].isin(
                    selected_review_quintiles
                )
            ]

        # -------------------------------------------------
        # Default sorting
        # -------------------------------------------------

        year_df = year_df.sort_values(
            [
                "Reviews",
                "Metascore",
            ],
            ascending=[
                False,
                False,
            ],
            na_position="last",
        )

        # -------------------------------------------------
        # Summary
        # -------------------------------------------------

        st.subheader(
            f"TV Seasons · {tv_date_label}" if tv_range_mode else f"{selected_year} TV Seasons"
        )

        st.write(
            f"Showing **{len(year_df)}** seasons. "
            f"**{scored_seasons}** scored seasons "
            f"out of **{total_seasons}** total "
            f"seasons in {tv_date_label}."
        )

        # -------------------------------------------------
        # Benchmark status
        # -------------------------------------------------

        if (
            not tv_missing_benchmark_years
            and tv_benchmark_score_stats
            and tv_benchmark_review_stats
        ):
            st.caption(
                "Quintile categories are based on "
                "scored TV seasons from "
                f"{tv_benchmark_years[0]}"
                f"–{tv_benchmark_years[-1]}."
            )

        else:
            st.warning(
                "A complete five-year benchmark "
                "is not available for this selection. "
                "Missing: "
                + ", ".join(
                    str(year)
                    for year
                    in tv_missing_benchmark_years
                )
            )

        # -------------------------------------------------
        # Distribution statistics
        # -------------------------------------------------

        with st.expander(
            f"{tv_date_label} TV season "
            "distribution statistics",
            expanded=False,
        ):
            st.subheader(
                f"{tv_date_label} distribution"
            )

            if (
                not tv_range_mode
                and selected_year == current_year
                and tv_current_score_stats
                and tv_current_score_stats[
                    "count"
                ] < 50
            ):
                st.info(
                    "Current-year percentiles "
                    "are provisional. Only "
                    f"{tv_current_score_stats['count']} "
                    "scored TV seasons are "
                    "currently available."
                )

            current_score_col, (
                current_review_col
            ) = st.columns(2)

            with current_score_col:
                render_stats_column(
                    "Metascores",
                    tv_current_score_stats,
                )

            with current_review_col:
                render_stats_column(
                    "Critic reviews "
                    "(scored titles)",
                    tv_current_review_stats,
                )

            if (
                not tv_missing_benchmark_years
                and tv_benchmark_score_stats
                and tv_benchmark_review_stats
            ):
                st.divider()

                st.subheader(
                    "Five-year category benchmark "
                    f"({tv_benchmark_years[0]}"
                    f"–{tv_benchmark_years[-1]})"
                )

                benchmark_score_col, (
                    benchmark_review_col
                ) = st.columns(2)

                with benchmark_score_col:
                    render_stats_column(
                        "Metascores",
                        tv_benchmark_score_stats,
                    )

                with benchmark_review_col:
                    render_stats_column(
                        "Critic reviews "
                        "(scored titles)",
                        tv_benchmark_review_stats,
                    )

        # -------------------------------------------------
        # TV table
        # -------------------------------------------------

        st.dataframe(
            year_df[
                [
                    "Title",
                    "Season",
                    "Premiere",
                    "Metascore",
                    "Score Quintile",
                    "Reviews",
                    "Review Quintile",
                    "Positive",
                    "Mixed",
                    "Negative",
                    "Metacritic",
                ]
            ],
            width="stretch",
            hide_index=True,
            column_config={
                "Metacritic":
                    st.column_config.LinkColumn(
                        "Metacritic",
                        display_text="Open",
                    ),
                "Metascore":
                    st.column_config.NumberColumn(
                        "Metascore",
                        format="%d",
                    ),
                "Reviews":
                    st.column_config.NumberColumn(
                        "Reviews",
                        format="%d",
                    ),
            },
        )


# =========================================================
# MOVIES
# =========================================================

with movies_tab:
    render_letterboxd()
    movies = load_movies()
    if movies.empty:
        movies = pd.DataFrame(columns=["Year", "Release"])
    movie_df, selected_movie_year, movie_date_label, movie_range_mode = select_date_population(
        movies, "Release", "movie",
    )

    if movies.empty:
        st.warning(
            "No movie data found. "
            "Run a movie sync first."
        )

    else:
        # -------------------------------------------------
        # Search
        # -------------------------------------------------

        release_status = st.selectbox(
            "Release status", ["All movies", "Released only", "Upcoming only"],
            key="movie_release_status",
            help="Movies opening today count as released. Only All movies includes unknown dates.",
        )
        watched_filter = st.selectbox("Letterboxd watched status", ["All", "Watched", "Unwatched"],
                                      key="movie_watched")
        watchlist_filter = st.selectbox("Letterboxd watchlist status", ["All", "On watchlist", "Not on watchlist"],
                                       key="movie_watchlist")
        movie_search = (
            st.text_input(
                "Search titles",
                key="movie_search",
            )
        )

        # -------------------------------------------------
        # Main filters
        # -------------------------------------------------

        col1, col2, col3 = (
            st.columns(3)
        )

        with col1:
            movie_scored_only = (
                st.checkbox(
                    "Only movies with a Metascore",
                    value=True,
                    key="movie_scored_only",
                )
            )

        with col2:
            movie_min_reviews = (
                st.number_input(
                    "Minimum critic reviews",
                    min_value=0,
                    value=0,
                    step=1,
                    key="movie_min_reviews",
                )
            )

        with col3:
            movie_min_score = (
                st.number_input(
                    "Minimum Metascore",
                    min_value=0,
                    max_value=100,
                    value=0,
                    step=1,
                    key="movie_min_score",
                )
            )

        # -------------------------------------------------
        # Quintile filters
        # -------------------------------------------------

        quintile_col1, quintile_col2 = (
            st.columns(2)
        )

        with quintile_col1:
            (
                selected_movie_score_quintiles
            ) = st.multiselect(
                "Score quintiles",
                [
                    "Top 20%",
                    "60th–80th percentile",
                    "40th–60th percentile",
                    "20th–40th percentile",
                    "Bottom 20%",
                ],
                key="movie_score_quintiles",
            )

        with quintile_col2:
            (
                selected_movie_review_quintiles
            ) = st.multiselect(
                "Review-count quintiles",
                [
                    "Most reviewed 20%",
                    "60th–80th percentile",
                    "40th–60th percentile",
                    "20th–40th percentile",
                    "Least reviewed 20%",
                ],
                key="movie_review_quintiles",
            )

        # -------------------------------------------------
        # Selected-year population
        # -------------------------------------------------

        total_movies = len(
            movie_df
        )

        scored_movies = (
            movie_df[
                "Metascore"
            ]
            .notna()
            .sum()
        )

        # -------------------------------------------------
        # Current-year statistics
        # -------------------------------------------------

        current_score_stats = (
            calculate_distribution_stats(
                movie_df,
                "Metascore",
            )
        )

        current_scored_population = (
            movie_df[
                movie_df[
                    "Metascore"
                ].notna()
            ]
        )

        current_review_stats = (
            calculate_distribution_stats(
                current_scored_population,
                "Reviews",
            )
        )

        # -------------------------------------------------
        # Five-year benchmark
        # -------------------------------------------------

        (
            movie_benchmark_df,
            movie_benchmark_years,
            movie_missing_benchmark_years,
        ) = get_benchmark_population(
            movies,
            selected_movie_year,
        )

        movie_benchmark_scored = (
            movie_benchmark_df[
                movie_benchmark_df[
                    "Metascore"
                ].notna()
            ]
        )

        benchmark_score_stats = (
            calculate_distribution_stats(
                movie_benchmark_scored,
                "Metascore",
            )
        )

        benchmark_review_stats = (
            calculate_distribution_stats(
                movie_benchmark_scored,
                "Reviews",
            )
        )

        # -------------------------------------------------
        # Assign benchmark quintile categories
        # -------------------------------------------------

        if (
            not movie_missing_benchmark_years
            and benchmark_score_stats
        ):
            movie_df[
                "Score Quintile"
            ] = (
                movie_df[
                    "Metascore"
                ].apply(
                    lambda score:
                    score_quintile_label(
                        score,
                        benchmark_score_stats,
                    )
                )
            )

        else:
            movie_df[
                "Score Quintile"
            ] = None


        if (
            not movie_missing_benchmark_years
            and benchmark_review_stats
        ):
            movie_df[
                "Review Quintile"
            ] = movie_df.apply(
                lambda row: (
                    review_quintile_label(
                        row["Reviews"],
                        benchmark_review_stats,
                    )
                    if pd.notna(
                        row["Metascore"]
                    )
                    else None
                ),
                axis=1,
            )

        else:
            movie_df[
                "Review Quintile"
            ] = None

        # -------------------------------------------------
        # User filters
        # -------------------------------------------------

        if release_status != "All movies":
            today = date.today()
            start, end = ((date.min, today) if release_status == "Released only"
                          else (today + timedelta(days=1), date.max))
            movie_df, _ = filter_date_range(movie_df, "Release", start, end)

        if watched_filter != "All":
            movie_df = movie_df[movie_df["Watched"] == (watched_filter == "Watched")]
        if watchlist_filter != "All":
            movie_df = movie_df[movie_df["Watchlist"] == (watchlist_filter == "On watchlist")]

        if movie_search:
            movie_df = movie_df[
                movie_df["Title"]
                .str.contains(
                    movie_search,
                    case=False,
                    na=False,
                )
            ]

        if movie_scored_only:
            movie_df = movie_df[
                movie_df[
                    "Metascore"
                ].notna()
            ]

        movie_df = movie_df[
            movie_df["Reviews"]
            .fillna(0)
            >= movie_min_reviews
        ]

        movie_df = movie_df[
            movie_df["Metascore"]
            .fillna(0)
            >= movie_min_score
        ]

        if (
            selected_movie_score_quintiles
        ):
            movie_df = movie_df[
                movie_df[
                    "Score Quintile"
                ].isin(
                    selected_movie_score_quintiles
                )
            ]

        if (
            selected_movie_review_quintiles
        ):
            movie_df = movie_df[
                movie_df[
                    "Review Quintile"
                ].isin(
                    selected_movie_review_quintiles
                )
            ]

        # -------------------------------------------------
        # Default sorting
        # -------------------------------------------------

        movie_df = movie_df.sort_values(
            [
                "Reviews",
                "Metascore",
            ],
            ascending=[
                False,
                False,
            ],
            na_position="last",
        )

        # -------------------------------------------------
        # Summary
        # -------------------------------------------------

        st.subheader(
            f"Movies · {movie_date_label}" if movie_range_mode else f"{selected_movie_year} Movies"
        )

        st.write(
            f"Showing **{len(movie_df)}** movies. "
            f"**{scored_movies}** scored movies "
            f"out of **{total_movies}** total "
            f"movies in {movie_date_label}."
        )

        # -------------------------------------------------
        # Benchmark status
        # -------------------------------------------------

        if not movie_missing_benchmark_years:
            st.caption(
                "Quintile categories are based "
                "on scored movies from "
                f"{movie_benchmark_years[0]}"
                f"–{movie_benchmark_years[-1]}."
            )

        else:
            st.warning(
                "A complete five-year benchmark "
                "is not available for this selection. "
                "Missing: "
                + ", ".join(
                    str(year)
                    for year
                    in movie_missing_benchmark_years
                )
            )

        # -------------------------------------------------
        # Distribution statistics
        # -------------------------------------------------

        with st.expander(
            f"{movie_date_label} movie "
            "distribution statistics",
            expanded=False,
        ):
            st.subheader(
                f"{movie_date_label} distribution"
            )

            if (
                not movie_range_mode
                and selected_movie_year == current_year
                and current_score_stats
                and current_score_stats[
                    "count"
                ] < 50
            ):
                st.info(
                    "Current-year percentiles "
                    "are provisional. Only "
                    f"{current_score_stats['count']} "
                    "scored movies are "
                    "currently available."
                )

            current_score_col, (
                current_review_col
            ) = st.columns(2)

            with current_score_col:
                render_stats_column(
                    "Metascores",
                    current_score_stats,
                )

            with current_review_col:
                render_stats_column(
                    "Critic reviews "
                    "(scored titles)",
                    current_review_stats,
                )

            if (
                not movie_missing_benchmark_years
                and benchmark_score_stats
                and benchmark_review_stats
            ):
                st.divider()

                st.subheader(
                    "Five-year category benchmark "
                    f"({movie_benchmark_years[0]}"
                    f"–{movie_benchmark_years[-1]})"
                )

                benchmark_score_col, (
                    benchmark_review_col
                ) = st.columns(2)

                with benchmark_score_col:
                    render_stats_column(
                        "Metascores",
                        benchmark_score_stats,
                    )

                with benchmark_review_col:
                    render_stats_column(
                        "Critic reviews "
                        "(scored titles)",
                        benchmark_review_stats,
                    )

        # -------------------------------------------------
        # Movie table
        # -------------------------------------------------

        st.dataframe(
            movie_df[
                [
                    "Title",
                    "Release",
                    "Watched",
                    "Your rating",
                    "Watchlist",
                    "Letterboxd",
                    "Metascore",
                    "Score Quintile",
                    "Reviews",
                    "Review Quintile",
                    "Positive",
                    "Mixed",
                    "Negative",
                    "Metacritic",
                ]
            ],
            width="stretch",
            hide_index=True,
            column_config={
                "Letterboxd": st.column_config.LinkColumn("Letterboxd", display_text="Open"),
                "Your rating": st.column_config.NumberColumn("Your rating", format="%.1f"),
                "Metacritic":
                    st.column_config.LinkColumn(
                        "Metacritic",
                        display_text="Open",
                    ),
                "Metascore":
                    st.column_config.NumberColumn(
                        "Metascore",
                        format="%d",
                    ),
                "Reviews":
                    st.column_config.NumberColumn(
                        "Reviews",
                        format="%d",
                    ),
            },
        )


with shows_tab:
    st.button("Reload local data", key="shows_reload", on_click=reload_local_data, args=("tv",))
    shows = load_show_stats(database_bind, date.today())

    if shows.empty:
        st.info("No released TV shows found in the local data.")
    else:
        search = st.text_input("Search show titles", key="shows_search")
        sort_by = st.selectbox(
            "Sort by",
            ["Total reviews", "Reviews per released season", "Average Metascore",
             "Derived weighted Metascore", "Released seasons"],
            key="shows_sort",
        )
        with st.expander("Filters"):
            mode = st.radio("Original premiere", ["All time", "Single year", "Date range"],
                            key="shows_date_mode")
            year = None
            premiere_range = None
            if mode == "Single year":
                years = sorted(set(shows["Original premiere"].dropna().str[:4].astype(int))
                               | {current_year}, reverse=True)
                year = st.selectbox("Premiere year", years, key="shows_year")
            elif mode == "Date range":
                start_col, end_col = st.columns(2)
                with start_col:
                    start = st.date_input("Start date", date(current_year, 1, 1),
                                          min_value=date(1, 1, 1), max_value=date(9999, 12, 31),
                                          key="shows_start_date")
                with end_col:
                    end = st.date_input("End date", date(current_year, 12, 31),
                                        min_value=date(1, 1, 1), max_value=date(9999, 12, 31),
                                        key="shows_end_date")
                premiere_range = (start, end)
                st.caption("Date ranges include only shows with a full original premiere date.")

            counts_col, averages_col = st.columns(2)
            with counts_col:
                min_seasons = st.number_input("Minimum released seasons", min_value=0,
                                              value=None, key="shows_min_seasons")
                min_reviewed = st.number_input("Minimum reviewed seasons", min_value=0,
                                               value=None, key="shows_min_reviewed")
                min_reviews = st.number_input("Minimum total critic reviews", min_value=0,
                                              value=None, key="shows_min_reviews")
            with averages_col:
                min_average_reviews = st.number_input("Minimum reviews per released season",
                                                      min_value=0.0, value=None, step=0.1,
                                                      key="shows_min_average_reviews")
                min_average_score = st.number_input("Minimum average Metascore", min_value=0.0,
                                                     max_value=100.0, value=None, step=0.1,
                                                     key="shows_min_average_score")

            show_missing_counts = st.checkbox("Show missing review counts", key="shows_show_missing_counts")

        with st.expander("How show statistics are calculated"):
            st.markdown(
                "- **Total reviews** adds known critic review counts across released regular seasons. "
                "Totals and sentiment breakdowns can be partial when counts are missing. "
                "A blank count means no value is known.\n"
                "- **Reviews per released season** divides known reviews by all released regular seasons. "
                "It is a lower-bound estimate when some counts are missing and stays blank when every "
                "count is unknown. **Missing review counts** shows how many released seasons lack a count.\n"
                "- **Reviews per reviewed season** averages seasons with a known positive review count. "
                "It stays blank if there are none.\n"
                "- **Average Metascore** gives each available season score equal weight. "
                "**Derived weighted Metascore** uses the number of reviews as the weight and includes only "
                "seasons with a valid score and a known positive review count. Both averages are calculated here.\n"
                "- A season with a partial date counts once its entire premiere month or year has elapsed. "
                "Seasons with missing or invalid dates are excluded from lifetime statistics. "
                "Premiere filters use season 1 and keep the show's lifetime statistics."
            )

        if premiere_range and premiere_range[0] > premiere_range[1]:
            st.error("Start date must not be after end date.")
        else:
            filtered = filter_and_sort_shows(
                shows, search=search, year=year, premiere_range=premiere_range, sort_by=sort_by,
                minimums={
                    "Released seasons": min_seasons,
                    "Reviewed seasons": min_reviewed,
                    "Total reviews": min_reviews,
                    "Reviews per released season": min_average_reviews,
                    "Average Metascore": min_average_score,
                },
            )
            st.caption(f"{len(filtered):,} shows")
            if not show_missing_counts:
                filtered = filtered.drop(columns="Missing review counts")
            st.dataframe(
                filtered,
                hide_index=True,
                key="shows_table",
                alt="Lifetime critic statistics by TV show",
                column_config={
                    "Title": st.column_config.TextColumn(pinned=True),
                    "Total reviews": st.column_config.NumberColumn(format="%d"),
                    "Reviews per released season": st.column_config.NumberColumn(format="%.1f"),
                    "Reviews per reviewed season": st.column_config.NumberColumn(format="%.1f"),
                    "Average Metascore": st.column_config.NumberColumn(format="%.1f"),
                    "Derived weighted Metascore": st.column_config.NumberColumn(format="%.1f"),
                    "Metacritic": st.column_config.LinkColumn(display_text="Open"),
                },
            )
