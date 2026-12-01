# Private deployment on Streamlit Community Cloud and Neon

The app and its CLI commands use `DATABASE_URL` when set. With the variable unset, they use `sqlite:///metacritic.db` in the working directory. Use Python 3.12, the version used for local verification.

## Prepare the repository

Use a **private GitHub repository**. Review the staged diff before pushing. Commit the app source, including `metacritic/letterboxd.py`, and keep data and credentials outside the checkout. The ignore rules cover common SQLite files and sidecars, PostgreSQL dumps, Streamlit secrets, CSV/ZIP exports, and local Letterboxd matching reports. Keep copied data or reports with other filenames outside the repository as well. [Streamlit private repository access](https://docs.streamlit.io/deploy/streamlit-community-cloud/status)

```sh
git status --short --ignored
git diff --cached --name-only
git diff --cached
```

## Back up and migrate when ready

1. Stop the local app and refresh jobs. Use SQLite's backup command to make a consistent snapshot, including any committed changes in its write-ahead log. Choose a new path in a private local folder that is outside the checkout.

   ```sh
   umask 077
   sqlite3 -readonly metacritic.db '.backup /absolute/path/to/private-folder/metacritic-snapshot.sqlite3'
   ```

2. Create a Neon Free project and an empty database dedicated to the app. Copy the **direct** connection URL from **Connect** in the Neon console, preserving its TLS and channel-binding options. The migration role needs permission to create tables, indexes, constraints, and sequences in the default schema. The free plan currently includes 1 GB of storage per project. PostgreSQL storage usage will differ from the size of the SQLite file. [Connect to Neon](https://neon.com/docs/get-started/connect-neon) · [Neon Free storage](https://neon.com/blog/neon-free-plan-1-gb-per-project)

3. Install the dependencies and run the dry run from your Mac. This zsh example reads the URL without placing it in shell history. Paste only the URI from Neon.

   ```sh
   .venv/bin/python -m pip install -r requirements.txt
   read -rs 'DATABASE_URL?Paste the direct Neon URL: '
   export DATABASE_URL
   .venv/bin/python migrate_sqlite_to_postgres.py --source /absolute/path/to/private-folder/metacritic-snapshot.sqlite3
   ```

4. Review the verified counts. The dry run opens the snapshot read-only, writes the rows inside a PostgreSQL transaction, checks every field and relationship, sets the sequences, and rolls back. It temporarily sends the snapshot to Neon, so use your intended private database. When ready, commit the verified copy with the same command and `--apply`.

   ```sh
   .venv/bin/python migrate_sqlite_to_postgres.py --source /absolute/path/to/private-folder/metacritic-snapshot.sqlite3 --apply
   unset DATABASE_URL
   ```

The migration covers shows, seasons, movies, date enrichment attempts, and all three Letterboxd tables. It retains explicit IDs, manual matches, partial dates, and timestamps. PostgreSQL enforces the season-to-show, enrichment-to-season, and Letterboxd-to-movie references. The script reports missing optional tables in older snapshots and stops on unknown schema, invalid relationships, or a destination with existing tables. Run it **before** starting the app against Neon. Keep the SQLite snapshot for recovery and use a fresh empty database if you need to repeat a committed import.

Season IDs and enrichment references use PostgreSQL `BIGINT` to accommodate Metacritic IDs above the 32-bit range. If the preflight finds incompatible values, it reports the table, column, and affected row count. PostgreSQL failures during a copy or verification report the table and SQLSTATE when available. These messages omit row values and connection credentials.

## Deploy and check access

1. Connect Streamlit Community Cloud to GitHub, choose the private repository and branch, set the entrypoint to `app.py`, and select Python 3.12 in **Advanced settings**. Community Cloud currently allows one private app per workspace. [Deploy an app](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/deploy) · [Private app settings](https://docs.streamlit.io/deploy/streamlit-community-cloud/share-your-app)
2. Put the following **top-level** keys in **Advanced settings → Secrets**. Replace the example with the actual direct Neon URL. Use the Mac's time zone when the snapshot was refreshed so the app interprets the existing TV and movie refresh timestamps consistently. Streamlit exposes top-level secrets as environment variables. [Cloud secrets](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management) · [Top-level secret behavior](https://docs.streamlit.io/develop/concepts/connections/secrets-management)

   ```toml
   DATABASE_URL = "postgresql://ROLE:PASSWORD@HOST/DATABASE?sslmode=require&channel_binding=require"
   METACRITIC_REFRESH_TIMEZONE = "America/New_York"
   ```

3. Confirm **Settings → Sharing → Only specific people can view this app**. Keep access to yourself for personal use. App viewers can see the imported data and use write controls such as refresh, ZIP import, and manual matching. Check that a signed-out browser receives a sign-in prompt, then sign in from your phone and verify both tabs and your Letterboxd matches. [Private app settings](https://docs.streamlit.io/deploy/streamlit-community-cloud/share-your-app)
4. Bookmark the app URL. Streamlit and Neon run independently of your Mac. A hibernating app can be woken from its page by an authorized viewer. [Community Cloud hibernation](https://docs.streamlit.io/deploy/streamlit-community-cloud/manage-your-app#app-hibernation)

## Run the local tests

```sh
.venv/bin/python -m unittest discover -s tests
```

To include PostgreSQL migration and app tests, set `TEST_POSTGRES_URL` to a disposable local PostgreSQL database and rerun the same command. The test role must be able to create schemas. Each integration test creates and removes its own randomly named schema and uses synthetic SQLite data. Leave `DATABASE_URL` unset for the suite.
