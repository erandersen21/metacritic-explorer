# Letterboxd account-export integration

In **Movies → Letterboxd integration**, upload the official account-export ZIP and
select **Import Letterboxd snapshot**. The app parses the export in memory and
stores the imported records in the configured database. The integration does
not contact Letterboxd or save the uploaded ZIP.

The Movies table includes watched status, personal ratings on the 0.5–5 scale,
watchlist membership, and a Letterboxd link for matched films. Watched/unwatched
and watchlist filters apply after the existing date selection and benchmark
calculations. “Unwatched” means there is no watched record in the imported data;
it cannot establish whether an unmatched film was watched on Letterboxd.

## Format and validation status

Tests use synthetic ZIP/CSV fixtures with these export headers:

- `watched.csv`, `watchlist.csv`: `Date,Name,Year,Letterboxd URI`
- `ratings.csv`: the same headers plus `Rating`
- `diary.csv`: those headers plus optional `Rating,Rewatch,Tags,Watched Date`

References: [export CSV example and diary URL caveat](https://github.com/Tetrax-10/letterboxd-csv-imdb-tmdb-mapper),
[Letterboxd CSV field documentation](https://letterboxd.com/about/importing-data/).
The latter documents import fields, not a versioned specification for account exports.

Only the four recognized top-level CSV files are read. Unrelated files, reviews,
and lists are ignored. Required headers are `Name,Year,Letterboxd URI`, plus
`Rating` for ratings.csv. UTF-8 and UTF-8 BOM are supported. Blank years are
allowed but cannot automatically match. Invalid nonblank years, URLs, ratings,
CSV row shapes, duplicate headers/files, unsafe paths, encryption, and corrupt
archives are rejected. Limits are 50 MB compressed ZIP, 20 MB per recognized
CSV, 60 MB total recognized CSVs, 200,000 rows per CSV, and 5,000 ZIP members.
Python's CSV field-size limit also applies.

## Snapshot and storage rules

Separate database tables store each recognized source snapshot, consolidated films,
and the last successful import time in UTC. Metacritic movie records are unchanged.
Available identifiers and URLs are retained, including diary-entry URLs. Diary
entries and ratings contribute watched status. Only ratings.csv supplies the current
personal rating; diary ratings describe historical viewings.

Every supplied CSV replaces its previous source snapshot, including a header-only
CSV that intentionally clears that source. Missing files retain their previous
snapshot and produce a warning. All parsing and consolidation must succeed before
an atomic commit updates films and the import timestamp. A syntactically valid CSV
cannot reveal whether its contents were manually truncated: supplied files are
assumed to be complete snapshots of that category. Use an unmodified official ZIP.

Absent films become inactive rather than being deleted, preserving manual match
decisions for future imports. Repeating the same import does not add film records.
Exports and SQLite files are ignored by Git. Keep any manually extracted account
files in the ignored `letterboxd-data/` directory. No personal export fixtures are
included in the tests.

## Matching and corrections

The current Metacritic movie model has no IMDb, TMDB, or Letterboxd identifiers.
Any identifiers supplied by the export are retained but cannot yet be compared
with Metacritic. Film URLs establish import identities. Diary URLs may refer to
viewings, so diary rows attach to a unique film with the same normalized title/year.
Diary-only records use that pair as their identity. Distinct film URLs sharing a
pair stay separate and require review; diary rows cannot disambiguate them.

Automatic matching requires a unique normalized title/year pair on both sides,
with no manual decision reserving the Metacritic movie. Normalization applies
Unicode NFKC, case folding, punctuation removal, and whitespace normalization.
There is no fuzzy matching or automatic year tolerance. Automatic matches are
recomputed when local movie data reloads, allowing newly refreshed catalog entries
to match without reimporting.

The review controls show unmatched films, with an option to include matched films
for correction. Search the full local Metacritic catalog and confirm a candidate,
or save an explicit unmatched decision to suppress automatic matching. Different
years require an explicit checkbox confirmation. A Metacritic movie cannot be
manually assigned to two imported films. Manual decisions survive snapshot changes,
including a diary-only identity gaining a unique film URL. Many unmatched films
will simply be outside the local catalog's historical coverage.

## Matching diagnostics

The integration shows read-only triage counts and optional year/film tables.
“Likely missing from catalog” means the release year has no local movie rows and
there is no same-normalized-title candidate. Other unmatched records stay under
manual review, including saved unmatched decisions and unknown years. A represented
year does not guarantee complete catalog coverage. The diagnostics are read-only.
Keep exported diagnostics alongside other private account files.
