"""Local-only Letterboxd export snapshots. No network requests or ZIP extraction."""
import csv
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import io
import json
from pathlib import PurePosixPath
import re
import unicodedata
import zlib
from urllib.parse import urlsplit
from zipfile import ZipFile, BadZipFile

from metacritic.database import LetterboxdFilm, LetterboxdImport, LetterboxdSource, MovieRecord

SOURCES = ('watched.csv', 'diary.csv', 'ratings.csv', 'watchlist.csv')
MAX_ZIP = 50 * 1024 * 1024
MAX_CSV = 20 * 1024 * 1024
MAX_TOTAL = 60 * 1024 * 1024
MAX_ROWS = 200_000


def normalize_title(title):
    return ' '.join(re.sub(r'[^\w\s]', '', unicodedata.normalize('NFKC', title).casefold()).split())


def normalize_rating(value):
    if not value.strip():
        return None
    try:
        rating = Decimal(value.strip())
        if not rating.is_finite() or not Decimal('.5') <= rating <= 5 or rating % Decimal('.5'):
            raise ValueError('Rating must be 0.5–5 in half-star steps')
    except InvalidOperation as exc:
        raise ValueError('Invalid rating') from exc
    return str(rating.normalize())


def safe_url(value):
    value = value.strip()
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or parsed.netloc not in ('letterboxd.com', 'www.letterboxd.com', 'boxd.it')
            or not parsed.path.strip('/') or parsed.query or parsed.fragment):
        raise ValueError('Invalid Letterboxd URI')
    return value.rstrip('/')


def parse_zip(data):
    """Validate everything before any database writes; return only recognized CSVs."""
    if len(data) > MAX_ZIP:
        raise ValueError('ZIP exceeds the 50 MB limit')
    result = {}
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > 5000:
                raise ValueError('Too many ZIP members')
            total = 0
            for info in infos:
                path = PurePosixPath(info.filename)
                if path.is_absolute() or '..' in path.parts or '\\' in info.filename:
                    raise ValueError('Unsafe ZIP member path')
                # Only top-level export files; never read lists or unrelated files.
                if info.filename not in SOURCES:
                    continue
                if info.filename in result:
                    raise ValueError('Duplicate export CSV')
                total += info.file_size
                if info.file_size > MAX_CSV or total > MAX_TOTAL or info.flag_bits & 1:
                    raise ValueError('CSV too large or encrypted')
                with archive.open(info) as stream:
                    raw = stream.read(MAX_CSV + 1)
                if len(raw) > MAX_CSV:
                    raise ValueError('CSV too large')
                reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
                headers = reader.fieldnames
                required = {'Name', 'Year', 'Letterboxd URI'}
                if info.filename == 'ratings.csv':
                    required.add('Rating')
                if not headers or len(set(headers)) != len(headers) or not required.issubset(headers):
                    raise ValueError(f'{info.filename}: missing or duplicate headers')
                rows = []
                for row in reader:
                    if len(rows) >= MAX_ROWS or None in row or any(v is None for v in row.values()):
                        raise ValueError('Malformed CSV or too many rows')
                    title = row['Name'].strip()
                    year = row['Year'].strip()
                    if not title or not normalize_title(title) or (year and (not re.fullmatch(r'\d{4}', year) or not 1800 <= int(year) <= 2200)):
                        raise ValueError('Invalid movie title or year')
                    rows.append(dict(title=title, year=int(year) if year else None,
                        url=safe_url(row['Letterboxd URI']),
                        rating=normalize_rating(row.get('Rating', '')),
                        identifiers={k: v for k, v in row.items() if v and k not in
                            {'Name', 'Year', 'Rating', 'Date', 'Rewatch', 'Tags', 'Watched Date'}}))
                result[info.filename] = rows
    except (BadZipFile, UnicodeError, csv.Error, RuntimeError, NotImplementedError, EOFError, OSError, zlib.error) as exc:
        raise ValueError('Invalid ZIP or CSV export') from exc
    if not result:
        raise ValueError('No supported export CSV files found')
    return result


def consolidate(sources):
    # Film URLs are authoritative; diary URLs may identify an individual viewing.
    by_pair = defaultdict(set)
    for name, rows in sources.items():
        if name != 'diary.csv':
            for row in rows:
                by_pair[(normalize_title(row['title']), row['year'])].add(row['url'])
    films = {}
    for name in SOURCES:
        for row in sources.get(name, []):
            pair = (normalize_title(row['title']), row['year'])
            urls = by_pair[pair]
            key = row['url']
            if name == 'diary.csv':
                if len(urls) > 1:
                    # Do not assign diary status to either of two distinct films.
                    key = 'diary:' + json.dumps(pair)
                else:
                    key = next(iter(urls)) if urls else 'diary:' + json.dumps(pair)
            film = films.setdefault(key, dict(title=row['title'], year=row['year'], url=row['url'],
                watched=False, watchlist=False, rating=None, identifiers={}))
            if film['year'] != row['year'] or normalize_title(film['title']) != pair[0]:
                raise ValueError('Conflicting titles or years for one Letterboxd URI')
            film['watched'] |= name != 'watchlist.csv'
            film['watchlist'] |= name == 'watchlist.csv'
            # ratings.csv is current account rating; diary ratings are historical.
            if name == 'ratings.csv':
                if film['rating'] is not None and film['rating'] != row['rating']:
                    raise ValueError('Conflicting current ratings')
                film['rating'] = row['rating']
            film['identifiers'].setdefault(name, []).append(row['identifiers'])
    return films


def reconcile(session):
    """Recompute automatic matches against current catalog; keep manual decisions."""
    movies = defaultdict(list)
    for movie in session.query(MovieRecord).all():
        if movie.release_year is not None:
            movies[(normalize_title(movie.title), movie.release_year)].append(movie.id)
    films = session.query(LetterboxdFilm).filter_by(active=True).all()
    pairs = defaultdict(list)
    for film in films:
        pairs[(normalize_title(film.title), film.year)].append(film)
    reserved = {f.movie_id for f in films if f.manual and f.movie_id is not None}
    for pair, group in pairs.items():
        candidates = movies[pair]
        for film in group:
            if not film.manual:
                film.movie_id = (candidates[0] if len(group) == len(candidates) == 1
                                 and candidates[0] not in reserved else None)


def matching_diagnostics(films, catalog):
    """Read-only triage; a represented year does not imply a complete catalog.

    Candidate titles are evidence for review only, never proposed assignments.
    Manual unmatched decisions take priority over catalog-gap classification.
    """
    films = [f for f in films if f.active]
    years = {m.release_year for m in catalog if m.release_year is not None}
    titles = defaultdict(list)
    pairs = defaultdict(int)
    for movie in catalog:
        titles[normalize_title(movie.title)].append(movie)
    for film in films:
        pairs[(normalize_title(film.title), film.year)] += 1
    result = []
    for film in films:
        if film.movie_id is not None:
            continue
        normalized = normalize_title(film.title)
        candidates = titles[normalized]
        same_year = [m for m in candidates if m.release_year == film.year]
        if film.manual:
            reason = 'Manual unmatched decision'
        elif film.year is None:
            reason = 'Unknown release year'
        elif len(same_year) > 1 or pairs[(normalized, film.year)] > 1:
            reason = 'Ambiguous title/year'
        elif same_year:
            reason = 'Exact candidate unavailable or matches need reload'
        elif candidates:
            reason = 'Same normalized title in another year'
        elif film.year not in years:
            reason = 'Release year absent from catalog'
        else:
            reason = 'Covered year; check alternate title or missing entry'
        result.append({'Title': film.title, 'Year': film.year,
            'Category': ('Likely missing from catalog' if reason == 'Release year absent from catalog'
                         else 'Manual review'), 'Reason': reason,
            'Same-title candidates': '; '.join(
                f'{m.title} ({m.release_year}) · ID {m.id}' for m in candidates)})
    return result


def import_zip(session, data):
    incoming = parse_zip(data)
    # Caller supplies a fresh session. One commit covers snapshots, matches and timestamp.
    try:
        sources = {s.name: json.loads(s.rows_json) for s in session.query(LetterboxdSource).all()}
        sources.update(incoming)
        consolidated = consolidate(sources)
        previous = {f.key: f for f in session.query(LetterboxdFilm).all()}
        for film in previous.values():
            film.active = False
        old_pairs = defaultdict(list)
        new_pairs = defaultdict(list)
        for old in previous.values():
            old_pairs[(normalize_title(old.title), old.year)].append(old)
        for key, values in consolidated.items():
            new_pairs[(normalize_title(values['title']), values['year'])].append(key)
        for key, values in consolidated.items():
            film = previous.get(key)
            if film is None:
                film = LetterboxdFilm(key=key)
                session.add(film)
                pair = (normalize_title(values['title']), values['year'])
                old_group = old_pairs[pair]
                # A diary-only identity can gain its film URL in a later export.
                if len(old_group) == len(new_pairs[pair]) == 1:
                    old = old_group[0]
                    if old.key.startswith('diary:') and old.manual:
                        film.manual, film.movie_id = True, old.movie_id
                        old.manual, old.movie_id = False, None
            film.active = True
            for name in ('title', 'year', 'url', 'watched', 'watchlist', 'rating'):
                setattr(film, name, values[name])
            film.identifiers_json = json.dumps(values['identifiers'])
        for name, rows in incoming.items():
            session.merge(LetterboxdSource(name=name, rows_json=json.dumps(rows)))
        session.flush()
        reconcile(session)
        session.merge(LetterboxdImport(id=1, imported_at=datetime.now(timezone.utc).replace(tzinfo=None)))
        session.commit()
    except Exception:
        session.rollback()
        raise
    return [name for name in SOURCES if name not in incoming]


def confirm_match(session, key, movie_id, allow_year_conflict=False):
    film = session.get(LetterboxdFilm, key)
    if film is None:
        raise ValueError('Unknown imported film')
    if movie_id is not None:
        movie = session.get(MovieRecord, movie_id)
        if movie is None:
            raise ValueError('Unknown Metacritic movie')
        if film.year != movie.release_year and not allow_year_conflict:
            raise ValueError('Release years differ; explicit confirmation required')
        if session.query(LetterboxdFilm).filter(LetterboxdFilm.key != key,
                LetterboxdFilm.movie_id == movie_id, LetterboxdFilm.manual.is_(True)).first():
            raise ValueError('This movie already has a confirmed match; clear it first')
    film.movie_id = movie_id
    film.manual = True
    session.flush()
    reconcile(session)
    session.commit()
