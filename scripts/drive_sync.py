#!/usr/bin/env python3
"""
Upload every movie Radarr imports to Google Drive, then free the local copy.

Each pass, for every Radarr movie with a file:
  - File on disk: `rclone copy` + `rclone check` its folder to DRIVE_DEST/<folder>
    (Radarr's `{Movie Title} ({Release Year})` folder is the Drive layout). Both
    are idempotent, so a film already on Drive costs one quick comparison. Once
    verified, the local copy's fate depends on the mode:
       apagar  free it right away (default)
       semear  keep seeding until SEED_RATIO or SEED_DAYS, then free it
       auto    free it right away if the swarm has AUTO_SEEDERS+ seeders,
               otherwise behave like semear
    DRIVE_SYNC_MODE is the default; a Radarr tag `apagar`, `semear` or `auto`
    on a movie overrides it. The tags are created if missing.
  - File gone from disk but its folder is on Drive: nothing to do, it lives there.
  - No file in Radarr, but its folder is on Drive (put there by hand): Radarr is
    shown a stand-in file with the Drive file's name and size (sparse: it takes
    no disk) so it lists the movie as downloaded, then the stand-in is deleted
    and the movie unmonitored.
  - File gone from disk and from Drive: tell Radarr it's missing and unmonitor
    it, so it is never grabbed again on its own.

Freeing = unmonitor in Radarr (no re-grab, no upgrade), remove the torrent *with
its data* in qBittorrent, and delete the movie folder. Library and download are
hardlinks of one file: both must go or no space comes back.

Radarr keeps freed movies listed as downloaded, because Drive is the library
now. That needs Radarr's "Rescan Movie Folder after Refresh" set to Never (this
script sets it), or Radarr would notice the empty folder and call the film
missing. If Drive can't be listed, the pass does nothing.

Usage:
    python drive_sync.py --dry-run       # show what one pass would do
    python drive_sync.py                 # do one pass
    python drive_sync.py --every 900     # keep doing it
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

import requests

log = logging.getLogger("drive_sync")

LIBRARY_ROOT = Path("/data/movies")
MIN_AGE_MINUTES = 10  # Radarr may still be copying a fresh import
RCLONE_FATAL = 7  # rclone's fatal-error exit code; --drive-stop-on-upload-limit uses it


class Mode(StrEnum):
    APAGAR = "apagar"
    SEMEAR = "semear"
    AUTO = "auto"


# When a movie carries several mode tags, the one that deletes least wins.
MODE_PRIORITY = (Mode.SEMEAR, Mode.AUTO, Mode.APAGAR)


class Outcome(StrEnum):
    ADOPTED = "adopted"
    FREED = "freed"
    KEPT = "kept"
    ON_DRIVE = "on_drive"
    MISSING = "missing"
    WAITING = "waiting"
    FAILED = "failed"
    STOP = "stop"


@dataclass(frozen=True)
class SeedPolicy:
    ratio: float
    days: float
    auto_seeders: int


@dataclass(frozen=True)
class Config:
    radarr_url: str
    radarr_key: str
    qbit_url: str
    qbit_user: str
    qbit_pass: str
    dest: str
    mode: Mode
    seed: SeedPolicy
    dry_run: bool


@dataclass(frozen=True)
class Torrent:
    seeders: int  # seeders in the swarm, not counting us
    ratio: float
    seeding_seconds: int


# ── decisions (pure) ────────────────────────────────────────────────────────


def resolve_mode(tag_labels: set[str], default: Mode) -> Mode:
    return next((m for m in MODE_PRIORITY if m in tag_labels), default)


def should_free(mode: Mode, torrent: Torrent | None, seed: SeedPolicy) -> tuple[bool, str]:
    """Whether the local copy can go now that the film is verified on Drive."""
    if torrent is None:
        return True, "no torrent to seed"
    if mode is Mode.APAGAR:
        return True, "mode apagar"
    if mode is Mode.AUTO and torrent.seeders >= seed.auto_seeders:
        return True, f"auto: {torrent.seeders} seeders, the swarm doesn't need us"
    days = torrent.seeding_seconds / 86400
    if torrent.ratio >= seed.ratio:
        return True, f"{mode}: ratio {torrent.ratio:.2f} reached {seed.ratio}"
    if days >= seed.days:
        return True, f"{mode}: seeded {days:.1f} days"
    return (
        False,
        f"{mode}: still seeding (ratio {torrent.ratio:.2f}/{seed.ratio}, {days:.1f}/{seed.days} days)",
    )


# ── clients ─────────────────────────────────────────────────────────────────


class Radarr:
    def __init__(self, base_url: str, api_key: str, session=None):
        self.base = base_url.rstrip("/") + "/api/v3"
        self.session = session or requests.Session()
        self.session.headers.update({"X-Api-Key": api_key})

    def _req(self, method: str, path: str, **kw):
        r = self.session.request(method, self.base + path, timeout=30, **kw)
        r.raise_for_status()
        return r.json() if r.content else None

    def movies(self) -> list[dict]:
        return self._req("GET", "/movie")

    def tags(self) -> dict[int, str]:
        return {t["id"]: t["label"] for t in self._req("GET", "/tag")}

    def create_tag(self, label: str) -> None:
        self._req("POST", "/tag", json={"label": label})

    def download_id(self, movie_id: int) -> str | None:
        """The torrent hash of the movie's most recent grab, if Radarr knows it."""
        events = self._req("GET", "/history/movie", params={"movieId": movie_id})
        events = sorted(events, key=lambda e: e.get("date", ""), reverse=True)
        return next((e["downloadId"] for e in events if e.get("downloadId")), None)

    def unmonitor(self, movie_id: int) -> None:
        self._req("PUT", "/movie/editor", json={"movieIds": [movie_id], "monitored": False})

    def delete_file(self, file_id: int) -> None:
        self._req("DELETE", f"/moviefile/{file_id}")

    def has_file(self, movie_id: int) -> bool:
        return self._req("GET", f"/movie/{movie_id}")["hasFile"]

    def rescan(self, movie_id: int, timeout: float = 120) -> None:
        """Make Radarr scan one movie folder now, and wait until it has."""
        # movieId, not movieIds: Radarr ignores movieIds and rescans the whole library.
        cmd = self._req("POST", "/command", json={"name": "RescanMovie", "movieId": movie_id})
        deadline = time.monotonic() + timeout
        while self._req("GET", f"/command/{cmd['id']}")["status"] not in (
            "completed",
            "failed",
            "aborted",
        ):
            if time.monotonic() > deadline:
                raise RuntimeError("Radarr's rescan didn't finish in time")
            time.sleep(1)

    def rescans_folders(self) -> bool:
        return self._req("GET", "/config/mediamanagement").get("rescanAfterRefresh") != "never"

    def stop_rescanning_folders(self) -> None:
        mm = self._req("GET", "/config/mediamanagement")
        mm["rescanAfterRefresh"] = "never"
        self._req("PUT", f"/config/mediamanagement/{mm['id']}", json=mm)


class QBittorrent:
    def __init__(self, base_url: str, user: str, password: str, session=None):
        self.base = base_url.rstrip("/") + "/api/v2"
        self.session = session or requests.Session()
        self.user, self.password = user, password
        self.logged_in = False

    def _login(self) -> None:
        r = self.session.request(
            "POST",
            self.base + "/auth/login",
            timeout=15,
            data={"username": self.user, "password": self.password},
        )
        # qBittorrent 5 answers 204 (or 401); 4.x answers 200 with "Ok." or "Fails.".
        if r.status_code == 401 or r.text.strip() == "Fails.":
            raise RuntimeError("qBittorrent rejected QBIT_USERNAME/QBIT_PASSWORD")
        r.raise_for_status()
        self.logged_in = True

    def _req(self, method: str, path: str, **kw):
        if not self.logged_in:
            self._login()
        r = self.session.request(method, self.base + path, timeout=15, **kw)
        if r.status_code == 403:  # the WebUI session expired (default: after an hour)
            self._login()
            r = self.session.request(method, self.base + path, timeout=15, **kw)
        r.raise_for_status()
        return r

    def torrent(self, info_hash: str) -> Torrent | None:
        found = self._req("GET", "/torrents/info", params={"hashes": info_hash.lower()}).json()
        if not found:
            return None
        t = found[0]
        return Torrent(
            seeders=t.get("num_complete", 0),
            ratio=t.get("ratio", 0.0),
            seeding_seconds=t.get("seeding_time", 0),
        )

    def delete(self, info_hash: str) -> None:
        self._req(
            "POST", "/torrents/delete", data={"hashes": info_hash.lower(), "deleteFiles": "true"}
        )


# ── rclone and disk ─────────────────────────────────────────────────────────


def drive_path(dest: str, folder_name: str) -> str:
    return f"{dest.rstrip('/')}/{folder_name}"


def rclone_upload(folder: Path, dest: str) -> int:
    """Copy one movie folder to Drive and verify it. Returns rclone's exit code."""
    target = drive_path(dest, folder.name)
    # --size-only: a film already on Drive (uploaded by hand) has another mtime but is the same file.
    copy = subprocess.run(
        [
            "rclone",
            "copy",
            str(folder),
            target,
            "--size-only",
            "--drive-stop-on-upload-limit",
            "--transfers",
            "2",
            "--stats-one-line",
            "--stats",
            "1m",
            "-v",
        ],
        check=False,
    )
    if copy.returncode != 0:
        return copy.returncode
    return subprocess.run(
        ["rclone", "check", str(folder), target, "--one-way", "--size-only"], check=False
    ).returncode


def rclone_folders(dest: str) -> dict[str, str] | None:
    """Drive folder names keyed by their casefold, or None if Drive couldn't be listed."""
    out = subprocess.run(
        ["rclone", "lsf", dest, "--dirs-only"], check=False, capture_output=True, text=True
    )
    if out.returncode != 0:
        log.error("Couldn't list %s, so this pass does nothing: %s", dest, out.stderr.strip())
        return None
    # casefold: "On The Silver Globe" on Drive is Radarr's "On the Silver Globe".
    names = (line.rstrip("/") for line in out.stdout.splitlines() if line.strip())
    return {name.casefold(): name for name in names}


def rclone_largest_file(path: str) -> tuple[str, int] | None:
    """Name and size of the biggest file in a Drive folder (the movie itself), if any."""
    out = subprocess.run(
        ["rclone", "lsjson", path, "--files-only"], check=True, capture_output=True, text=True
    )
    files = json.loads(out.stdout)
    return max(((f["Name"], f["Size"]) for f in files), key=lambda f: f[1], default=None)


def free_local(folder: Path, library_root: Path = LIBRARY_ROOT) -> None:
    # The path comes from Radarr's database: refuse anything that isn't one movie folder
    # directly under the library, so a bad record can never delete the library itself.
    if folder.resolve().parent != library_root.resolve():
        raise RuntimeError(
            f"refusing to delete {folder}: not a folder directly under {library_root}"
        )
    shutil.rmtree(folder)


# ── one pass ────────────────────────────────────────────────────────────────


@dataclass
class Sync:
    cfg: Config
    radarr: Radarr
    qbit: QBittorrent
    upload: Callable[[Path, str], int] = rclone_upload
    list_drive: Callable[[str], dict[str, str] | None] = rclone_folders
    drive_movie_file: Callable[[str], tuple[str, int] | None] = rclone_largest_file
    library_root: Path = LIBRARY_ROOT

    def act(self, what: str, do: Callable[[], object]) -> None:
        """Run a change, or only describe it in a dry run."""
        if self.cfg.dry_run:
            log.info("[dry-run] would %s", what)
            return
        do()
        log.info("did %s", what)

    def run_pass(self, now: datetime | None = None) -> Counter:
        now = now or datetime.now(UTC)
        on_drive = self.list_drive(self.cfg.dest)
        if on_drive is None:
            return Counter()
        tags = self.prepare_radarr()
        outcomes = Counter()
        for movie in self.radarr.movies():
            drive_name = on_drive.get(Path(movie["path"]).name.casefold())
            has_file = movie.get("hasFile") and movie.get("movieFile")
            if not has_file and not drive_name:
                continue
            try:
                if has_file:
                    outcome = self.sync_downloaded(movie, tags, drive_name, now)
                else:
                    outcome = self.adopt(movie, drive_name)
            except (requests.RequestException, RuntimeError, OSError) as e:
                log.error("%s: failed, will retry next pass: %s", Path(movie["path"]).name, e)
                outcome = Outcome.FAILED
            outcomes[outcome.value] += 1  # plain strings, for readable logs
            if outcome is Outcome.STOP:
                log.warning(
                    "rclone hit a fatal error (Drive's daily upload limit, or lost access); "
                    "stopping until the next pass"
                )
                break
        return outcomes

    def prepare_radarr(self) -> dict[int, str]:
        """Create the mode tags and stop folder rescans, once. Returns the tags by id."""
        tags = self.radarr.tags()
        for mode in Mode:
            if mode not in tags.values():
                self.act(f"create Radarr tag '{mode}'", lambda m=mode: self.radarr.create_tag(m))
        if self.radarr.rescans_folders():
            self.act(
                "set Radarr 'Rescan Movie Folder after Refresh' to Never",
                self.radarr.stop_rescanning_folders,
            )
        return self.radarr.tags()

    def adopt(self, movie: dict, drive_name: str) -> Outcome:
        """A movie on Drive that Radarr calls missing: show Radarr a stand-in file so it lists it as downloaded.

        The stand-in has the Drive file's name and size but is sparse, so it takes no disk space.
        Radarr imports it on a rescan, then it's deleted; with rescans off, Radarr keeps the record.
        """
        folder = Path(movie["path"])
        if folder.parent != self.library_root:
            raise RuntimeError(
                f"its Radarr path {folder} isn't directly under {self.library_root}; fix it in Radarr"
            )
        if folder.exists() and any(folder.iterdir()):
            raise RuntimeError(f"{folder} has files Radarr didn't import; leaving it alone")
        found = self.drive_movie_file(drive_path(self.cfg.dest, drive_name))
        if not found:
            raise RuntimeError(f"the Drive folder {drive_name!r} is empty")
        name, size = found

        def show_radarr():
            folder.mkdir(exist_ok=True)
            with open(folder / name, "wb") as stand_in:
                stand_in.truncate(size)
            try:
                self.radarr.rescan(movie["id"])
            finally:
                free_local(folder, self.library_root)
            if not self.radarr.has_file(movie["id"]):
                raise RuntimeError("Radarr didn't import the stand-in file")
            self.radarr.unmonitor(movie["id"])

        self.act(f"list {folder.name} as downloaded in Radarr (it's on Drive)", show_radarr)
        return Outcome.ADOPTED

    def sync_downloaded(
        self, movie: dict, tags: dict[int, str], drive_name: str | None, now: datetime
    ) -> Outcome:
        """A movie Radarr has a file for: upload it, then free or keep the local copy."""
        mf, folder = movie["movieFile"], Path(movie["path"])
        title = folder.name

        if not (folder / mf["relativePath"]).exists():
            if drive_name:
                return Outcome.ON_DRIVE

            def mark_missing():
                self.radarr.unmonitor(movie["id"])
                self.radarr.delete_file(mf["id"])

            self.act(
                f"mark {title} missing (not on disk, not on Drive) and unmonitor it", mark_missing
            )
            return Outcome.MISSING

        added = datetime.fromisoformat(mf["dateAdded"])
        if (now - added).total_seconds() < MIN_AGE_MINUTES * 60:
            return Outcome.WAITING

        if self.cfg.dry_run:
            log.info("[dry-run] would upload and verify %s", title)
        else:
            code = self.upload(folder, self.cfg.dest)
            if code == RCLONE_FATAL:
                return Outcome.STOP
            if code != 0:
                log.error("%s: upload failed (rclone exit %s), will retry next pass", title, code)
                return Outcome.FAILED

        mode = resolve_mode({tags.get(t, "") for t in movie.get("tags", [])}, self.cfg.mode)
        info_hash = self.radarr.download_id(movie["id"])
        torrent = self.qbit.torrent(info_hash) if info_hash else None
        free, why = should_free(mode, torrent, self.cfg.seed)
        if not free:
            log.info("%s: keeping local copy (%s)", title, why)
            return Outcome.KEPT

        def free_it():
            self.radarr.unmonitor(
                movie["id"]
            )  # first, so nothing can re-grab or upgrade it in between
            if torrent:
                self.qbit.delete(info_hash)
            if folder.exists():
                free_local(folder, self.library_root)

        self.act(f"free the local copy of {title} ({why})", free_it)
        return Outcome.FREED


# ── cli ─────────────────────────────────────────────────────────────────────


def config_from_env(dry_run: bool) -> Config:
    def env(key: str, default: str = "") -> str:
        return os.environ.get(key) or default  # compose passes an unset variable as ""

    try:
        mode = Mode(env("DRIVE_SYNC_MODE", "apagar"))
    except ValueError:
        raise SystemExit(f"DRIVE_SYNC_MODE must be one of {[m.value for m in Mode]}") from None
    if not env("RADARR_API_KEY"):
        raise SystemExit("RADARR_API_KEY is not set")
    return Config(
        radarr_url=env("RADARR_URL", "http://radarr:7878"),
        radarr_key=env("RADARR_API_KEY"),
        qbit_url=env("QBIT_URL", "http://qbittorrent:8080"),
        qbit_user=env("QBIT_USERNAME", "admin"),
        qbit_pass=env("QBIT_PASSWORD"),
        dest=env("DRIVE_DEST", "gdrive:Filmes"),
        mode=mode,
        seed=SeedPolicy(
            ratio=float(env("SEED_RATIO", "1.0")),
            days=float(env("SEED_DAYS", "7")),
            auto_seeders=int(env("AUTO_SEEDERS", "50")),
        ),
        dry_run=dry_run,
    )


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--dry-run", action="store_true", help="only show what would change")
    p.add_argument("--every", type=int, metavar="SECONDS", help="repeat forever with this pause")
    args = p.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    cfg = config_from_env(args.dry_run)
    sync = Sync(
        cfg,
        Radarr(cfg.radarr_url, cfg.radarr_key),
        QBittorrent(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass),
    )
    while True:
        try:
            log.info("Pass done: %s", dict(sync.run_pass()))
        except requests.RequestException as e:
            log.error("Pass failed, will retry: %s", e)
        if not args.every:
            break
        time.sleep(args.every)


if __name__ == "__main__":
    main()
