from datetime import datetime
import os
from zoneinfo import ZoneInfo

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def database_url(value):
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise ValueError("Invalid DATABASE_URL format") from None
    if url.drivername in {"postgres", "postgresql", "postgresql+psycopg"}:
        return url.set(drivername="postgresql+psycopg")
    if url.get_backend_name() == "sqlite":
        return url
    raise ValueError("DATABASE_URL must use SQLite or PostgreSQL")


def create_database_engine(value):
    url = database_url(value)
    if url.get_backend_name() == "postgresql":
        return create_engine(
            url, pool_pre_ping=True, pool_size=3, max_overflow=2,
            connect_args={"connect_timeout": 15, "prepare_threshold": None},
            hide_parameters=True,
        )
    return create_engine(url)


DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///metacritic.db")
engine = create_database_engine(DATABASE_URL)


def refresh_now():
    """Keep existing naive refresh timestamps in the source database's local time."""
    timezone_name = os.environ.get("METACRITIC_REFRESH_TIMEZONE")
    if timezone_name:
        return datetime.now(ZoneInfo(timezone_name)).replace(tzinfo=None)
    return datetime.now()

SessionLocal = sessionmaker(
    bind=engine,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


class ShowRecord(Base):
    __tablename__ = "shows"

    # Metacritic's catalog ID
    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    title: Mapped[str] = mapped_column(String)
    slug: Mapped[str] = mapped_column(
        String,
        unique=True,
        index=True,
    )

    premiere_year: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    seasons_fetched: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
    )

    seasons_last_fetched: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
    )

class SeasonRecord(Base):
    __tablename__ = "seasons"

    id: Mapped[int] = mapped_column(
        # SQLite needs an exact INTEGER primary key to alias its 64-bit rowid.
        BigInteger().with_variant(Integer(), "sqlite"),
        primary_key=True,
    )

    show_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("shows.id"),
        index=True,
    )

    show_slug: Mapped[str] = mapped_column(
        String,
        index=True,
    )

    season_number: Mapped[int] = mapped_column(Integer)

    season_slug: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
    )

    premiere_date: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        index=True,
    )

    metascore: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    review_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    positive_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    neutral_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    negative_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

class DateEnrichmentRecord(Base):
    __tablename__ = "date_enrichment_attempts"
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), primary_key=True)
    source_date: Mapped[str | None] = mapped_column(String, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime)


class MovieRecord(Base):
    __tablename__ = "movies"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    title: Mapped[str] = mapped_column(String)

    slug: Mapped[str] = mapped_column(
        String,
        index=True,
    )

    release_year: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        index=True,
    )

    release_date: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        index=True,
    )

    metascore: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    review_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    positive_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    neutral_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    negative_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    last_fetched: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
    )

def lock_schema(connection):
    if connection.dialect.name == "postgresql":
        # Coordinate schema setup with other app processes and the migration CLI.
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(1874501219)")


def init_db(bind=None):
    if bind is None:
        bind = engine
    with bind.begin() as connection:
        lock_schema(connection)
        Base.metadata.create_all(connection)

class LetterboxdSource(Base):
    __tablename__ = 'letterboxd_sources'
    name: Mapped[str] = mapped_column(String, primary_key=True)
    rows_json: Mapped[str] = mapped_column(String)


class LetterboxdFilm(Base):
    __tablename__ = 'letterboxd_films'
    key: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str | None] = mapped_column(String, nullable=True)
    identifiers_json: Mapped[str] = mapped_column(String, default='{}')
    watched: Mapped[bool] = mapped_column(Boolean, default=False)
    watchlist: Mapped[bool] = mapped_column(Boolean, default=False)
    rating: Mapped[str | None] = mapped_column(String, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    movie_id: Mapped[int | None] = mapped_column(ForeignKey("movies.id"), nullable=True, index=True)
    manual: Mapped[bool] = mapped_column(Boolean, default=False)


class LetterboxdImport(Base):
    __tablename__ = 'letterboxd_import'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    imported_at: Mapped[datetime] = mapped_column(DateTime)
