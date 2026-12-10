# Metacritic Explorer

Personal local Streamlit application for exploring Metacritic movie and TV data.

## Goals

- Sort movies and TV seasons by critic review count.
- Browse returning TV seasons, not just first seasons.
- Compare Metascores and review counts using statistically derived quintiles.
- Support historical and arbitrary date-range browsing.
- Keep refresh workflows efficient and resumable.

## Architecture

- Python
- Streamlit frontend
- SQLite + SQLAlchemy
- Pydantic models
- httpx async Metacritic backend client

Important files:

- `app.py` — Streamlit UI
- `sync.py` — refresh/sync workflows
- `stats.py` — quintile/distribution logic
- `metacritic/client.py` — backend HTTP client
- `metacritic/database.py` — SQLAlchemy models
- `metacritic/models.py` — Pydantic response models
- `metacritic/discovery.py` — TV calendar discovery
- `metacritic/aliases.py` — legacy slug aliases

## Current behavior

### TV

TV catalog was initially built from Metacritic Finder.

Routine refresh:

- Reads current and archived Metacritic TV premiere calendars.
- Resolves aliases.
- Adds newly discovered shows.
- Refreshes known shows for the selected year.
- Fetches up to 5 show season lists concurrently.
- Retries 429/5xx responses.
- Writes SQLite updates sequentially.
- Normal refresh skips shows refreshed in the last 6 hours.
- `--force` bypasses the freshness window.

TV season dates may be incomplete in `/seasons/web`.

For partial dates, use the individual season composer endpoint:

`/composer/metacritic/pages/shows-seasons/{show_slug}/season/{season_slug}/web?contentOnly=true`

Match the composer item to the requested season ID and require its type to be `season`.
Use its premiere date or a compatible date from its explicitly numbered first episode.
Keep an existing full date when it fits the season-specific partial date. Allow a partial date to
replace a conflicting full date only when the season list and the matching composer season both
exclude the stored date and agree on the replacement period. Guard the write against concurrent
date changes. Preserve the stored full date when the evidence is incomplete or disagrees.

Normal TV refresh can make this correction when it revisits the show, including shows outside
the original audit. For historical shows that routine refresh does not revisit, use the targeted
audit and dry run in [SEASON_DATE_REPAIR.md](SEASON_DATE_REPAIR.md).

### Movies

Movie data comes from Finder with `mcoTypeId=2`.

Movie year sync crawls both:

- newest → oldest
- oldest → newest

and deduplicates by Metacritic ID.

Historical movie years 2021–2025 have been synced for benchmark calculations.

### Quintiles

Main-table score and critic-review quintiles use the five completed years preceding the selected year.

Example:

- 2026 uses 2021–2025
- 2027 uses 2022–2026

Review-count quintiles are calculated only from titles that have Metascores.

Selected-year distribution statistics are still shown separately.

## Coding preferences

- Prefer incremental changes over broad rewrites.
- Preserve existing working functionality.
- Keep Metacritic backend request volume conservative.
- Use limited concurrency rather than unbounded async requests.
- Do not share one SQLAlchemy Session across concurrent tasks.
- Test changes before considering them complete.
- Keep the app suitable for personal/local use.