# TV season premiere-date repair

The repair script uses `DATABASE_URL` with the same SQLite and PostgreSQL configuration as the app. A positional SQLite filename overrides that variable. Dry runs open SQLite read-only or use a read-only PostgreSQL transaction. The checkpoint and JSON report are local files.

## Audit or resume a local dry run

```zsh
.venv/bin/python repair_season_dates.py metacritic.db
.venv/bin/python repair_season_dates.py metacritic.db --all-flagged \
  --checkpoint /path/to/private/local-checkpoint.sqlite3 \
  --report /path/to/private/local-report.json
```

The audit flags exact dates shared with season 1, full dates shared across regular seasons, and season numbers with definitely reversed date periods. Verification compares valid stored dates for all regular seasons of each selected show. It fetches one season list per show and calls the composer only for incompatible dates. Corrections require both API sources to exclude the stored date and agree on the replacement period. A full date within a supported year or month is compatible and needs no correction.

Rerun with the same checkpoint to reuse successful responses, including composer responses that returned no usable date. Use a new checkpoint to refresh the evidence for a later audit. The report includes invalid or unavailable comparisons and failed requests. The release-status comparison uses the same cutoff as TV Shows, including the last possible day of a partial premiere period.

## Back up and verify Neon

Run these commands from the repository root in zsh during a maintenance window. Pause the application’s TV refreshes and any scheduled sync first. Confirm the production project, branch, database, and role in the Neon console. Use the **direct** URL and preserve its connection options. Use PostgreSQL client tools that support the server’s major version. [Neon connection guide](https://neon.com/docs/get-started/connect-neon) · [PostgreSQL pg_dump](https://www.postgresql.org/docs/current/app-pgdump.html)

```zsh
umask 077
repair_dir=$(mktemp -d "$HOME/metacritic-neon-repair.XXXXXX")
read -rs 'DATABASE_URL?Paste the direct production Neon URL: '
export DATABASE_URL

pg_dump --dbname="$DATABASE_URL" --format=custom --file="$repair_dir/before.dump"
pg_restore --list "$repair_dir/before.dump" > "$repair_dir/before.contents"
pg_restore --file=/dev/null "$repair_dir/before.dump"
```

Check that all three commands succeed. Rehearse recovery by restoring the dump into a **separate, empty test database**. Use its own direct URL and check the restored catalog before continuing. [PostgreSQL pg_restore](https://www.postgresql.org/docs/current/app-pgrestore.html)

```zsh
read -rs 'METACRITIC_RESTORE_URL?Paste the direct URL for the empty test database: '
pg_restore --dbname="$METACRITIC_RESTORE_URL" --exit-on-error --single-transaction \
  --no-owner --no-acl "$repair_dir/before.dump"

for catalog_url in "$DATABASE_URL" "$METACRITIC_RESTORE_URL"; do
  psql --dbname="$catalog_url" -v ON_ERROR_STOP=1 -c \
    'SELECT (SELECT count(*) FROM shows) AS shows,
            (SELECT count(*) FROM seasons) AS seasons,
            (SELECT count(*) FROM movies) AS movies;'
done
unset METACRITIC_RESTORE_URL
```

The counts should match while sync is paused. Keep the archive private. If recovery is needed, use a verified restored database as the recovery target and repoint the app after checking it.

## Review and apply the production plan

Generate a **fresh** report from Neon because its contents may differ from the local snapshot. Resume that production run with its own checkpoint if interrupted.

```zsh
.venv/bin/python repair_season_dates.py --all-flagged \
  --checkpoint "$repair_dir/neon-checkpoint.sqlite3" \
  --report "$repair_dir/neon-dry-run.json"

jq '{verification, requests, corrections, unresolved_conflicts}' "$repair_dir/neon-dry-run.json"
.venv/bin/python repair_season_dates.py --check-report "$repair_dir/neon-dry-run.json"
```

Before applying, review each proposed date and the two evidence URLs. Resolve unexpected differences from the local audit and review the unresolved and failed rows. The preflight should report all planned rows at their original dates. The report is bound to the database endpoint used during verification.

```zsh
.venv/bin/python repair_season_dates.py --apply-report "$repair_dir/neon-dry-run.json" --require-all
.venv/bin/python repair_season_dates.py --check-report "$repair_dir/neon-dry-run.json"
unset DATABASE_URL
```

Apply runs in one transaction and updates only the premiere date of rows whose season ID, show, season number, and original date still match. The final check should report every planned row at its proposed date, with zero original or changed rows. With `--require-all`, a skipped row rolls back the entire apply transaction. Inspect any such row before generating a new plan. Reload the app’s local data after repairs, and resume refreshes once the corrected sync code is in service.
