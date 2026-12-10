# 🎬 media-stack

A clean, opinionated, **fully open-source** home media stack built on Docker:
automatic movie/TV/music acquisition from your indexers straight into a
Netflix-style frontend — with **hardlink-based imports** so nothing is stored
twice and your torrents keep seeding.

> **Torrent ethics:** this stack runs a **single** torrent client and is designed
> for **long-term seeding** and healthy ratio on private trackers. It does not
> encourage leeching-and-deleting.

---

## Stack at a glance

| Service | Role | Image | Default URL |
|---|---|---|---|
| **qBittorrent** | The one torrent client (downloads + seeds) | `lscr.io/linuxserver/qbittorrent` | http://localhost:8080 |
| **Prowlarr** | Indexer manager — configure trackers once | `lscr.io/linuxserver/prowlarr` | http://localhost:9696 |
| **Radarr** | Movies automation | `lscr.io/linuxserver/radarr` | http://localhost:7878 |
| **Sonarr** | TV automation | `lscr.io/linuxserver/sonarr` | http://localhost:8989 |
| **Lidarr** | Music automation | `lscr.io/linuxserver/lidarr` | http://localhost:8686 |
| **Jellyfin** | Media server / frontend | `lscr.io/linuxserver/jellyfin` | http://localhost:8096 |
| **FlareSolverr** | Cloudflare solver for protected public indexers | `ghcr.io/flaresolverr/flaresolverr` | http://localhost:8191 |
| **Uploader** | Sends imported movies to Google Drive, then frees local space | built from `docker/uploader` | (no UI) |
| **Drive HTTP** | Serves Drive read-only so Jellyfin can stream freed films | `rclone/rclone` | (no UI) |
| **Watchlist** | Imports new Letterboxd exports dropped in `scripts/watchlists/` (daily) | built from `docker/uploader` | (no UI) |
| **Bazarr** | Subtitles for Radarr and Sonarr imports | `lscr.io/linuxserver/bazarr` | http://localhost:6767 |
| **Homepage** | One landing page with a live tile for every service | `ghcr.io/gethomepage/homepage` | http://localhost:3000 |
| **Recyclarr** | Syncs TRaSH-guide quality profiles into Radarr and Sonarr (run on demand) | `ghcr.io/recyclarr/recyclarr` | none |

All services share a private Docker bridge network `media-net` and reach each
other by name (e.g. Prowlarr → `http://flaresolverr:8191`). Containers are named
`media-stack-<service>` so `docker ps` reads as one product.

## Repository layout

```
media-stack/
├── docker-compose.yml     # the whole stack
├── .env.example           # copy to .env, fill in
├── README.md
├── config/                # per-service app state (gitignored) ── the "runtime"
│   ├── qbittorrent/  prowlarr/  sonarr/
│   ├── radarr/       lidarr/    jellyfin/
│   └── jackett/           # legacy, superseded by Prowlarr
├── data/                  # downloads + media libraries (gitignored)
│   ├── downloads/  movies/  tv/  music/
├── backups/               # config archives from backup_config.sh (gitignored)
├── scripts/               # helper tools (see scripts/README.md)
│   ├── backup_config.sh
│   ├── import_letterboxd_to_radarr.py
│   └── watchlists/        # your CSV exports (gitignored)
└── planning/              # internal notes (gitignored)
```

Only the **recipe** (compose, `.env.example`, README, scripts) is tracked in git.
Everything that a running stack regenerates — `config/`, `data/` — is gitignored.

## Architecture

```mermaid
flowchart LR
    subgraph indexers[Indexers]
      PR[Prowlarr]
      FS[FlareSolverr]
      PR -->|CF-protected| FS
    end

    RA[Radarr\nmovies]
    SO[Sonarr\nTV]
    LI[Lidarr\nmusic]

    PR -->|sync indexers| RA & SO & LI
    RA & SO & LI -->|send releases| QB[qBittorrent]

    subgraph data["/data (one shared volume — enables hardlinks)"]
      DL[/data/downloads/]
      MV[/data/movies/]
      TV[/data/tv/]
      MU[/data/music/]
    end

    QB -->|downloads to + seeds from| DL
    RA -->|hardlink import| MV
    SO -->|hardlink import| TV
    LI -->|hardlink import| MU

    JF[Jellyfin] -->|serves| MV & TV & MU
```

**The flow:** Prowlarr feeds indexers to the *arrs → the *arrs grab releases and
hand them to qBittorrent → qBittorrent downloads into `/data/downloads` and keeps
**seeding** there → the *arrs **hardlink** the finished files into
`/data/movies|tv|music` → Jellyfin serves them. One copy on disk, seeded and
served at the same time.

## Why one `/data` volume? (hardlinks)

Every media service mounts the **same** host folder (`${DATA_ROOT}`, default
`./data`) at the **same** container path `/data`:

```
data/
├── downloads/      # qBittorrent writes + seeds here
│   └── incomplete/
├── movies/         # Radarr library      → Jellyfin
├── tv/             # Sonarr library      → Jellyfin
└── music/          # Lidarr library      → Jellyfin
```

A **hardlink** is a second name for the *same* bytes on disk — but it only works
**within one filesystem**. Because downloads and libraries live under the same
mount, the *arrs import by hardlinking instead of copying:

- ✅ **No doubled storage** — the library entry and the seeding file are one
  physical file.
- ✅ **Instant imports** (no big copy).
- ✅ **Keep seeding** the original path while Jellyfin serves the library path.

> ⚠️ If you split this back into separate `downloads` and `media` mounts,
> hardlinks silently become **copies** — storage doubles and seeding drifts.
> This layout follows the
> [TRaSH Guides folder structure](https://trash-guides.info/File-and-Folder-Structure/).
> Enable **Settings ▸ Media Management ▸ Use Hardlinks instead of Copy** in
> Radarr/Sonarr/Lidarr.

## Quick start

```bash
# 1. Clone
git clone <your-repo-url> && cd <repo>

# 2. Bootstrap — creates the config/ + data/ layout and seeds .env from the example
./scripts/bootstrap.sh

# 3. Edit .env — set PUID/PGID (macOS: 501/20, Linux: usually 1000/1000; `id -u`, `id -g`),
#    TZ, ports, RADARR_API_KEY. Optionally repoint CONFIG_ROOT / DATA_ROOT (e.g. to an HDD).
$EDITOR .env

# 4. Bring it up
docker compose up -d

# 5. Watch it start
docker compose ps
docker compose logs -f qbittorrent
```

<sub>Prefer to do it by hand instead of `bootstrap.sh`? `cp .env.example .env` and
`mkdir -p config data/{downloads,movies,tv,music}` do the same thing.</sub>

> **Moving to a dedicated server / external HDD later?** Set `DATA_ROOT`
> (and `CONFIG_ROOT`) in `.env` — e.g. `DATA_ROOT=/mnt/media/data` — and nothing
> else changes. The in-container paths (`/data`, `/config`) stay fixed, so
> hardlinks keep working. Just keep downloads + libraries on the **same** mount.

Then configure each app in its WebUI (see [Configuration](#configuration)).

**qBittorrent first login:** the LinuxServer image logs a temporary WebUI
password on first start — grab it with `docker compose logs qbittorrent | grep -i password`,
then set your own in the WebUI (Tools ▸ Options ▸ WebUI).

## Configuration

Point every service at the shared `/data` paths — these are the **in-container**
paths, not host paths:

| App | Setting | Value |
|---|---|---|
| qBittorrent | Default Save Path | `/data/downloads` |
| Radarr | Root Folder | `/data/movies` |
| Sonarr | Root Folder | `/data/tv` |
| Lidarr | Root Folder | `/data/music` |
| Jellyfin | Libraries | `/data/movies`, `/data/tv`, `/data/music` |

- In each *arr: **Settings ▸ Download Clients ▸ add qBittorrent** at host
  `qbittorrent`, port `8080`. Use qBittorrent **categories** (`movies`, `tv`,
  `music`) so downloads stay organized.
- In each *arr: **Settings ▸ Media Management ▸ Use Hardlinks instead of Copy** = on.
- **Prowlarr ▸ Settings ▸ Apps:** add Radarr/Sonarr/Lidarr so indexers sync to
  them automatically.
- **Prowlarr ▸ Settings ▸ Indexer Proxies:** add FlareSolverr at
  `http://flaresolverr:8191`, tag it `cf`, and tag Cloudflare-protected indexers
  `cf` so they route through it.

### Bazarr (subtitles)

- **Settings ▸ Radarr** and **Settings ▸ Sonarr:** enable each, host `radarr` /
  `sonarr`, ports `7878` / `8989`, and the API key from that app's
  **Settings ▸ General**. Bazarr sees the same `/data` paths, so no path mapping
  is needed.
- **Settings ▸ Providers:** add at least one subtitle provider (OpenSubtitles.com
  needs a free account).
- **Settings ▸ Languages:** create a language profile with **Portuguese (Brazil)**
  first and **English** second, then set it as the default for movies and series.
  Change the order to suit your household.
- Bazarr writes `.srt` files next to the video, so it only helps while the file
  is on disk. With the [Drive uploader](scripts/README.md#drive_syncpy) in
  `apagar` mode, a movie's folder (with any subtitle already in it) goes to
  Drive about 10 minutes after import, and Bazarr can't add subtitles after
  that. TV is not uploaded, so series are unaffected.

### Homepage (dashboard)

Open `http://<this-machine>:3000` from any device on your network. The tiles
come from `homepage/services.yaml`; edit it and Homepage reloads on its own.

- Set `HOMEPAGE_HOST` in `.env` to this machine's LAN IP or hostname. Tile links
  use it, and Homepage refuses requests addressed to any other host.
- Fill `RADARR_API_KEY`, `SONARR_API_KEY`, `LIDARR_API_KEY`, `PROWLARR_API_KEY`
  and `JELLYFIN_API_KEY` in `.env` for live stats. A tile without a key still
  shows whether the service is up, with an API error under it.
- Run `docker compose up -d homepage` after changing `.env`.
- `homepage/` is mounted read-only. Homepage refuses to start unless every
  config file it knows exists, so the unused ones (`docker.yaml`, `custom.css`
  and so on) are committed empty. Its logs go to `docker logs media-stack-homepage`.

### Recyclarr (quality profiles)

`recyclarr/recyclarr.yml` holds the [TRaSH Guides](https://trash-guides.info/)
profiles: **HD Bluray + WEB** for Radarr and **WEB-1080p** for Sonarr, with their
custom formats. It reads `RADARR_API_KEY` and `SONARR_API_KEY` from `.env`. It
does not start with `docker compose up`; run it by hand. Its cache lives in
`${CONFIG_ROOT}/recyclarr`, which `scripts/bootstrap.sh` creates (rerun it once
on an existing install):

```bash
docker compose run --rm recyclarr sync --preview   # show what would change
docker compose run --rm recyclarr sync             # apply it to Radarr and Sonarr
```

A sync creates or overwrites those profiles and custom formats in the live apps,
so read the preview first. Then pick the new profile for your movies and series.

## Scripts

- **`scripts/backup_config.sh`** backs up `config/`. See
  [Backups and restore](#backups-and-restore).
- **`scripts/import_letterboxd_to_radarr.py`** — bulk-import a Letterboxd
  watchlist into Radarr (with `--dry-run`, matching, and an unmatched-items
  report). See **[scripts/README.md](scripts/README.md)**.
- **`scripts/drive_sync.py`** — runs in the `uploader` service: uploads each
  imported movie to Google Drive with rclone, then frees the local copy
  (right away, after seeding, or depending on how popular the torrent is).
  Radarr keeps listing the movie as downloaded. See
  **[scripts/README.md](scripts/README.md#drive_syncpy)**.

## Configuration & data are **not** in git

`.gitignore` excludes `config/` (app databases, API keys), `data/` (your media),
`.env` (secrets), and personal CSVs. Cloning this repo gives you the **recipe**,
not anyone's library or credentials. Back up your `config/` folder separately —
the media is re-downloadable, the configs are not.

## Backups and restore

```bash
./scripts/backup_config.sh                    # -> backups/config-YYYYmmdd-HHMMSS.tar.gz
./scripts/backup_config.sh --dest /Volumes/usb/media-stack --keep 30
```

It archives `${CONFIG_ROOT}` while the stack keeps running. SQLite databases are
copied with sqlite3's online `.backup` and each copy must pass
`PRAGMA integrity_check`, or the run fails. Regenerable bulk is skipped: logs,
caches, poster art (`MediaCover`, Jellyfin `metadata`), transcodes, the arrs'
own `Backups` zips, and the legacy `jackett/` folder. Only the newest 14
archives are kept (`--keep N` or `BACKUP_KEEP`; `--dest DIR` or `BACKUP_DIR`).
`CONFIG_ROOT` resolves exactly as `docker compose` resolves it (an exported value
wins over `.env`), so `docker` and `sqlite3` must be on `PATH`.

Archives contain API keys, passwords and the uploader's Google Drive login
(`uploader/rclone.conf`). They are written `0600` and
`backups/` is gitignored; keep copies somewhere private.

**Off-site copy (optional):** set `BACKUP_DRIVE_DEST` in `.env` to an rclone path,
e.g. a folder next to `DRIVE_DEST` such as `gdrive:media-stack-backups`. Each run then also copies the new archive
there with the uploader's `rclone.conf` (needs `rclone` on `PATH`) and keeps
the newest N on Drive as well. The Drive copy holds the same secrets, so it is
only as private as that Google account.

**Restore:**

```bash
docker compose down
CONFIG_ROOT=config   # or the CONFIG_ROOT from your .env
# A leftover -wal from the old database would be replayed onto the restored one.
find "$CONFIG_ROOT" \( -name '*.db-wal' -o -name '*.db-shm' \) -delete
tar -xzf backups/config-YYYYmmdd-HHMMSS.tar.gz -C "$CONFIG_ROOT"
docker compose up -d
```

Extracting over `config/` replaces the backed-up files and leaves anything else
in place. For a clean restore, move the old `config/` aside first. The apps
re-fetch artwork and recreate logs on their own.

**Daily schedule on macOS (optional):**

```bash
sed "s|/path/to/media-stack|$PWD|g" scripts/launchd/media-stack.backup-config.plist.example \
  > ~/Library/LaunchAgents/media-stack.backup-config.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/media-stack.backup-config.plist
```

Run the script once by hand first so `backups/` exists. The job runs daily at
03:30 and logs to `backups/backup.log`. Remove it with
`launchctl bootout gui/$(id -u)/media-stack.backup-config`. On Linux, a cron
line does the same: `30 3 * * * /path/to/media-stack/scripts/backup_config.sh`.

## Roadmap

Actively planned in the (gitignored) `planning/` folder — VPN via Gluetun,
Tailscale remote access, CinemaZ as a private indexer, per-category seeding
rules, Recyclarr/TRaSH profiles, and a move to a dedicated
Linux server + external HDD.

## License & ethics

Open-source tooling only. Use it to manage **content you're entitled to**, and
respect your trackers' rules. You are responsible for what you download.
