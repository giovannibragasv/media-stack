# scripts/

Helper scripts for the media stack.

## `bootstrap.sh`

First-run setup. Idempotent — run it any time:

```bash
./scripts/bootstrap.sh
```

Seeds `.env` from `.env.example` if you don't have one yet, then creates the
`config/` + `data/` folder layout the compose file expects. It resolves
`CONFIG_ROOT` / `DATA_ROOT` through `docker compose config` (via `lib/env.sh`),
so it makes the folders exactly where compose will mount them, shell overrides
included.

## `verify.sh`

Proves the running stack is healthy. Rerun it after any change to the stack:

```bash
./scripts/verify.sh
```

It prints one `PASS`/`FAIL` line per check and exits non-zero if any fail:

- every compose service is running and answers HTTP on its published port
  (2xx, 3xx or 401 counts as up)
- `/data/downloads` and `/data/movies` are one filesystem inside Radarr: it
  hardlinks a probe file as the app user, compares inodes, then deletes both
- no stale qBittorrent `lockfile` while qBittorrent is down (the crash-loop
  from `planning/architecture.md`)

It finds the stack by the `media-stack` compose project, so it works from any
checkout. Ports come from `docker compose config`, so shell variables override
`.env` (or `.env.example` in a checkout without one), e.g. `RADARR_PORT=1
./scripts/verify.sh` shows a `FAIL`. The lockfile check reads qBittorrent's live
`/config` mount, or the compose config when it has none. It needs `jq`. Nothing
is changed apart from the two probe files.

## `backup_config.sh`

Timestamped, consistent backup of `config/` while the stack runs. See
[Backups and restore](../README.md#backups-and-restore) for options, the restore
steps and the optional launchd schedule.

## `import_letterboxd_to_radarr.py`

Bulk-import a [Letterboxd](https://letterboxd.com) watchlist into Radarr.

### 1. Export your watchlist
Letterboxd ▸ Settings ▸ **Import & Export** ▸ *Export your data*. Unzip it; the
file you want is `watchlist.csv` (columns: `Date,Name,Year,Letterboxd URI`).

Put it under `scripts/watchlists/` — that folder is gitignored, so your personal
lists never get committed:

```bash
mkdir -p scripts/watchlists
cp ~/Downloads/letterboxd-export/watchlist.csv scripts/watchlists/watchlist.csv
```

### 2. Set up Python
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r scripts/requirements.txt
```

### 3. Give it your Radarr API key
Radarr ▸ Settings ▸ General ▸ Security ▸ **API Key**. Then either export it or
add it to `.env` and source it:

```bash
export RADARR_API_KEY=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
# or:  set -a; source .env; set +a
```

### 4. Dry-run first, then import
```bash
# See exactly what WOULD happen — adds nothing:
python scripts/import_letterboxd_to_radarr.py --csv scripts/watchlists/watchlist.csv --dry-run

# Do it for real:
python scripts/import_letterboxd_to_radarr.py --csv scripts/watchlists/watchlist.csv
```

### Options
| Flag | Default | Meaning |
|------|---------|---------|
| `--csv` | *(required)* | Path to the Letterboxd `watchlist.csv` |
| `--url` | `http://localhost:7878` | Radarr base URL (or env `RADARR_URL`) |
| `--root-folder` | `/data/movies` | Radarr root folder (or env `RADARR_ROOT_FOLDER`) |
| `--quality-profile-id` | `7` | Quality profile id (or env `RADARR_QUALITY_PROFILE_ID`) |
| `--search` | off | Start searching each movie right after adding |
| `--sleep` | `0.5` | Seconds between API calls (be nice to Radarr) |
| `--limit` | all | Only process the first N rows (handy for testing) |
| `--dry-run` | off | Report actions, change nothing |
| `--backfill-tags` | off | Backfill-only mode: tag movies already in Radarr that appear in the CSV, add nothing |
| `-v/--verbose` | off | Debug logging |

### Provenance tags
Every movie the importer adds gets two Radarr tags: `src-letterboxd` and
`wl-YYYY-MM`, the month of the run. Radarr only allows `a-z`, `0-9` and `-` in
tag labels. A tag is created only when a run needs it, and reused after that.

For movies imported before tagging existed, `--backfill-tags` runs a separate
backfill-only mode. It adds `src-letterboxd` to every movie already in Radarr
that matches a CSV row, and adds no new movies; run without the flag to import
those. It only adds the tag, never removes one, and with `--dry-run` it reports
counts without changing anything:
```bash
python scripts/import_letterboxd_to_radarr.py --csv scripts/watchlists/watchlist.csv \
  --backfill-tags --dry-run
```

### What "unmatched" means
Anything Radarr can't confidently match (no result, or no TMDB id) is written to
`<csv>.unmatched.csv` instead of being force-added. These are usually
miniseries/TV that belong in **Sonarr**, or titles whose year/spelling differs
from TMDB. Review that file by hand.

### Finding your quality profile id
The default `7` is this setup's *Movies 1080p* profile. Yours may differ:
```bash
curl -s -H "X-Api-Key: $RADARR_API_KEY" http://localhost:7878/api/v3/qualityprofile \
  | python3 -c "import sys,json; [print(p['id'], p['name']) for p in json.load(sys.stdin)]"
```

> Note: `--root-folder` uses the in-container path (`/data/movies`), because
> that's how Radarr sees the filesystem — not the host path.

## `watchlist_sync.py`

Runs in the `watchlist` service, once a day. Drop a new Letterboxd export into
`scripts/watchlists/` (the unzipped folder is fine) and the next pass runs the
importer above on its `watchlist.csv`, so new films reach Radarr with the
`src-letterboxd` and `wl-YYYY-MM` tags. Only CSVs with "watchlist" in the name
are read, so the export's diary, ratings and watched files never become adds.
Each export is the whole watchlist, so only the newest one counts, and it is
imported again only when its content changes. Until `WATCHLIST_SYNC=apply` in
`.env` (or always with `--dry-run`) it only logs what it would add
(`docker logs media-stack-watchlist`). Unmatched rows go to
`config/watchlist/unmatched/`. Run `scripts/bootstrap.sh` once on
an existing install to create `config/watchlist`.

Issue #26 also asked for reading the public watchlist page on letterboxd.com.
That half is **not built**: the site answers automated requests with a
Cloudflare 403 and has no watchlist RSS, and getting around Cloudflare's bot
check was ruled out. Exporting by hand and dropping the file here is the way.

## `drive_sync.py`

Runs inside the `uploader` service, every `DRIVE_SYNC_EVERY` seconds (15 minutes by default). Each pass:

1. Copies each movie Radarr imported (at least 10 minutes ago) to `DRIVE_DEST`,
   keeping Radarr's `Movie Title (Year)` folder, and verifies it with
   `rclone check`. Both steps are idempotent, so a movie already there costs one
   quick comparison per pass and nothing is ever freed unverified.
2. Frees the local copy according to the mode: `apagar` (right away), `semear`
   (after `SEED_RATIO` or `SEED_DAYS`) or `auto` (right away if the torrent has
   `AUTO_SEEDERS`+ seeders, otherwise like `semear`). `DRIVE_SYNC_MODE` is the
   default; tag a movie `apagar`, `semear` or `auto` in Radarr to override it.
   The script creates the three tags.
3. Freeing removes the torrent with its data in qBittorrent and the movie folder
   from disk, and unmonitors the movie so it's never grabbed again.
   A movie that fails is logged and retried next pass; the others carry on.

**Radarr keeps freed movies as downloaded**, because Drive is the library now.
For that the script sets Radarr's *Settings ▸ Media Management ▸ Rescan Movie
Folder after Refresh* to **Never**, so Radarr no longer drops files it can't
see. Each pass checks Drive instead: a movie Radarr lists as downloaded that is
neither on disk nor on Drive is set back to missing and unmonitored (monitor it
again to re-download). If Drive can't be listed, the pass does nothing.

Movies you put on Drive yourself count too: if Radarr lists a movie as missing
but its `Movie Title (Year)` folder is on Drive (case doesn't matter), the pass
makes Radarr list it as downloaded. It writes a stand-in file with the Drive
file's name and size (sparse, so it takes no disk), has Radarr rescan that one
movie, deletes the stand-in and unmonitors the movie. Nothing is downloaded.

**Watching what's on Drive.** Freed films aren't on disk, so Jellyfin's normal
Movies library can't play them. Each pass keeps `/data/drive-library/` in step
with Drive: one folder per film that's only on Drive, with a `.strm` file
pointing at the `drive-http` service (a read-only `rclone serve http` of
`DRIVE_DEST`). A film still on disk (seeding, or tagged `local`) has no `.strm`,
so it isn't listed twice. If a film's file changes on Drive, its `.strm` follows.
The pass only writes and deletes its own `.strm` files; anything Jellyfin saves
next to them (artwork, `.nfo`) stays. In Jellyfin, add a **Movies** library with
the folder `/data/drive-library` once.

The `.strm` URLs use `http://drive-http:8080`, which only exists inside the
Docker network. If an app can't play these films, publish `drive-http`'s port
and set `DRIVE_HTTP_URL` in `.env` to an address the app can reach.

Google limits uploads to 750 GB per day. When rclone hits that (or any other
fatal error, such as lost access) the pass stops and the next one resumes.

### One-time setup

1. Fill in `QBIT_PASSWORD` (and `DRIVE_DEST` if your folder isn't `Filmes`) in `.env`.
2. Create your own Google OAuth client. rclone's built-in one is shared by every
   rclone user and often fails with `Error 403: rate_limit_exceeded`.
   In the [Google Cloud console](https://console.cloud.google.com): create a
   project, enable the **Google Drive API**, configure the OAuth consent screen
   (External) and **publish it to production** (in testing mode the login expires
   every 7 days and uploads stop), then create an **OAuth client ID** of type
   **Desktop app**.
3. Create the rclone remote `gdrive`. It opens a browser to log in to Google
   (accept the "Google hasn't verified this app" warning: the app is yours), so
   do it on the host:

   ```bash
   brew install rclone          # or your package manager
   RCLONE_CONFIG=config/uploader/rclone.conf rclone config create gdrive drive \
     scope=drive client_id=YOUR_CLIENT_ID client_secret=YOUR_CLIENT_SECRET
   ```

   If you moved `CONFIG_ROOT`, write the file to `$CONFIG_ROOT/uploader/rclone.conf`.
4. See what the first pass would do, without changing anything:

   ```bash
   docker compose run --rm uploader python /app/drive_sync.py --dry-run
   ```

5. Start it: `docker compose up -d uploader`, and follow it with
   `docker compose logs -f uploader`.

Run the tests with `python -m unittest discover -s tests`.

