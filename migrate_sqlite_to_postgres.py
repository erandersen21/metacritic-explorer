"""Copy a SQLite snapshot into an empty PostgreSQL schema and verify the copy."""

import argparse
from datetime import datetime
import os
from pathlib import Path
import re

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, URL, create_engine, func, inspect, select, text
from sqlalchemy.exc import SQLAlchemyError

from metacritic.database import Base, create_database_engine, database_url, lock_schema


CORE_TABLES = {"shows", "seasons", "movies"}
BATCH_SIZE = 500


class MigrationError(ValueError):
    pass


def safe_error_code(error):
    code = getattr(getattr(error, "orig", None), "sqlstate", None)
    if isinstance(code, str) and re.fullmatch(r"[A-Z0-9]{5}", code):
        return f"SQLSTATE {code}"
    return type(error).__name__


def value_problem(column, value):
    if value is None:
        return None if column.nullable else "unexpected NULL"
    if isinstance(column.type, Boolean):
        if type(value) is not int or value not in (0, 1):
            return "expected a SQLite boolean (0 or 1)"
    elif isinstance(column.type, Integer):
        bits = 64 if isinstance(column.type, BigInteger) else 32
        if type(value) is not int:
            return "expected an integer"
        if not -(2 ** (bits - 1)) <= value < 2 ** (bits - 1):
            return f"outside the PostgreSQL signed {bits}-bit integer range"
    elif isinstance(column.type, DateTime):
        try:
            if datetime.fromisoformat(value).tzinfo is not None:
                return "unexpected timezone in a naive timestamp"
        except (ValueError, TypeError):
            return "invalid timestamp"
    elif isinstance(column.type, String):
        if not isinstance(value, str):
            return "expected text"
        if "\x00" in value:
            return "text contains a NUL character"
    return None


def verify_column_values(connection, names):
    problems = {}
    for table in Base.metadata.sorted_tables:
        if table.name not in names:
            continue
        # Read raw values before SQLAlchemy converts SQLite booleans and timestamps.
        query = str(select(table).compile(dialect=connection.dialect))
        try:
            for row in connection.exec_driver_sql(query):
                for column, value in zip(table.columns, row):
                    if problem := value_problem(column, value):
                        key = (table.name, column.name, problem)
                        problems[key] = problems.get(key, 0) + 1
        except SQLAlchemyError as error:
            raise MigrationError(
                f"Could not read SQLite table {table.name} ({safe_error_code(error)})."
            ) from None
    if problems:
        details = "\n".join(
            f"{table}.{column}: {count} row(s) {problem}."
            for (table, column, problem), count in sorted(problems.items())
        )
        raise MigrationError(f"SQLite values are incompatible with PostgreSQL.\n{details}")


def verify_source(connection):
    if connection.exec_driver_sql("PRAGMA integrity_check").scalars().all() != ["ok"]:
        raise MigrationError("SQLite integrity check failed.")
    if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
        raise MigrationError("SQLite foreign key check failed.")

    inspector = inspect(connection)
    names = set(inspector.get_table_names())
    if CORE_TABLES - names:
        raise MigrationError("SQLite is missing one or more core catalog tables.")
    if names - Base.metadata.tables.keys():
        raise MigrationError("SQLite contains unrecognized tables. Review its schema before copying.")
    for name in sorted(names):
        table = Base.metadata.tables[name]
        columns = {column["name"] for column in inspector.get_columns(name)}
        primary_key = inspector.get_pk_constraint(name)["constrained_columns"]
        if columns != set(table.columns.keys()) or primary_key != list(table.primary_key.columns.keys()):
            raise MigrationError(f"SQLite schema differs for {name}. Review its columns and primary key.")
        for foreign_key in inspector.get_foreign_keys(name):
            if foreign_key["options"] or not any(
                foreign_key["constrained_columns"] == [key.parent.name]
                and foreign_key["referred_table"] == key.column.table.name
                and foreign_key["referred_columns"] == [key.column.name]
                for key in table.foreign_keys
            ):
                raise MigrationError(f"SQLite has custom foreign key constraints for {name}. Review its schema.")
    return names


def verify_references(connection, names):
    for name in sorted(names):
        for key in Base.metadata.tables[name].foreign_keys:
            child, parent = key.parent, key.column
            count = connection.scalar(
                select(func.count()).select_from(
                    child.table.outerjoin(parent.table, child == parent)
                ).where(child.is_not(None), parent.is_(None))
            )
            if count:
                raise MigrationError(f"{name}.{child.name} has {count} missing references to {parent.table.name}.")


def verify_rows(connection, table, expected):
    count = connection.scalar(select(func.count()).select_from(table))
    if count != len(expected):
        raise MigrationError(f"Row count mismatch in {table.name}.")

    # Compare by primary key so SQLite and PostgreSQL collation differences
    # do not affect the comparison for Letterboxd's text keys.
    key_columns = table.primary_key.columns.keys()
    by_key = {tuple(row[key] for key in key_columns): row for row in expected}
    for row in connection.execute(select(table)).mappings():
        key = tuple(row[column] for column in key_columns)
        if by_key.pop(key, None) != row:
            raise MigrationError(f"Row contents differ in {table.name}.")
    if by_key:
        raise MigrationError(f"Missing primary keys in {table.name}.")
    return count


def restart_sequences(connection, table, schema):
    quote = connection.dialect.identifier_preparer.quote
    relation = f"{quote(schema)}.{quote(table.name)}"
    for column in table.primary_key.columns:
        sequence = connection.execute(text("""
            SELECT n.nspname, c.relname
            FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE c.oid = pg_get_serial_sequence(:relation, :column)::regclass
        """), {"relation": relation, "column": column.name}).one_or_none()
        if sequence is not None:
            maximum = connection.scalar(select(func.max(column))) or 0
            next_value = max(1, maximum + 1)
            namespace, name = sequence
            # RESTART is transactional, including when doing a dry run.
            connection.exec_driver_sql(
                f"ALTER SEQUENCE {quote(namespace)}.{quote(name)} RESTART WITH {next_value}"
            )


def migrate(source_path, destination_url, *, apply=False):
    path = Path(source_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise MigrationError("The SQLite source must be an existing file.")
    url = database_url(destination_url)
    if url.get_backend_name() != "postgresql":
        raise MigrationError("The migration destination must be PostgreSQL.")

    source_engine = create_engine(URL.create(
        "sqlite", database=path.as_uri(), query={"mode": "ro", "uri": "true"}
    ))
    try:
        destination_engine = create_database_engine(url)
        try:
            with source_engine.connect() as source:
                # Use one consistent snapshot even if SQLite is in WAL mode.
                source.exec_driver_sql("BEGIN")
                names = verify_source(source)
                verify_references(source, names)
                verify_column_values(source, names)
                with destination_engine.connect() as target:
                    with target.begin() as transaction:
                        lock_schema(target)
                        inspector = inspect(target)
                        schema = inspector.default_schema_name
                        if inspector.get_table_names(schema=schema):
                            raise MigrationError("PostgreSQL destination schema must be empty.")
                        Base.metadata.create_all(target)
                        counts = {}
                        for table in Base.metadata.sorted_tables:
                            rows = (
                                source.execute(select(table)).mappings().all()
                                if table.name in names else []
                            )
                            try:
                                for start in range(0, len(rows), BATCH_SIZE):
                                    target.execute(table.insert(), [
                                        dict(row) for row in rows[start:start + BATCH_SIZE]
                                    ])
                                counts[table.name] = verify_rows(target, table, rows)
                                restart_sequences(target, table, schema)
                            except SQLAlchemyError as error:
                                raise MigrationError(
                                    f"PostgreSQL copy or verification failed for {table.name} "
                                    f"({safe_error_code(error)})."
                                ) from None
                        verify_references(target, Base.metadata.tables)
                        if not apply:
                            transaction.rollback()
                return counts, sorted(Base.metadata.tables.keys() - names)
        finally:
            destination_engine.dispose()
    finally:
        source_engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="Path to an existing SQLite snapshot.")
    parser.add_argument("--apply", action="store_true", help="Commit the verified copy. Default is rollback.")
    args = parser.parse_args()
    destination = os.environ.get("DATABASE_URL")
    if not destination:
        parser.error("Set DATABASE_URL to a dedicated PostgreSQL database.")
    try:
        counts, absent = migrate(args.source, destination, apply=args.apply)
    except MigrationError as error:
        parser.exit(1, f"Migration stopped. {error}\n")
    except (SQLAlchemyError, ValueError, OSError) as error:
        # Driver errors can contain connection details and personal row values.
        parser.exit(1, f"Migration failed ({safe_error_code(error)}). "
                    "Check the database connection, permissions, and source schema.\n")
    for table, count in counts.items():
        note = " (absent in older SQLite schema)" if table in absent else ""
        print(f"{table}: {count} verified rows{note}")
    print("Verified copy committed." if args.apply else "Dry run passed. PostgreSQL transaction rolled back.")


if __name__ == "__main__":
    main()
