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
    The tag `local` (never a default) beats them all: the film is uploaded but
    stays on disk, and one already freed is copied back from Drive and rescanned.
    Remove the tag and the next pass frees it as usual.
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
missing. If Drive can't be listed, the pass does nothing and reports why.
Uploads stop while Drive has less than DRIVE_MIN_FREE_GB free after the next
film; the local copy stays put until there's room. With BAZARR_API_KEY set, a
new film waits (up to SUBTITLE_WAIT_HOURS after import) while Bazarr still lists
missing subtitles for it, so the .srt goes to Drive with the film.

With DRIVE_LIBRARY set, each pass also keeps one `.strm` file there for every
film that's only on Drive, pointing at the `drive-http` service (`rclone serve
http` of DRIVE_DEST). Jellyfin plays those as a library, streaming from Drive.

Usage:
    python drive_sync.py --dry-run       # show what one pass would do
    python drive_sync.py                 # do one pass
    python drive_sync.py --every 900     # keep doing it, and serve the last pass's
                                         # status as JSON on :8000 (Homepage's tile)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import requests

log = logging.getLogger("drive_sync")

LIBRARY_ROOT = Path("/data/movies")
MIN_AGE_MINUTES = 10  # Radarr may still be copying a fresh import
RCLONE_FATAL = 7  # rclone's fatal-error exit code; --drive-stop-on-upload-limit uses it


class Mode(StrEnum):
    APAGAR = "apagar"
    SEMEAR = "semear"
    AUTO = "auto"
    LOCAL = "local"  # tag only: keep the film on disk, bringing it back from Drive if needed


# When a movie carries several mode tags, the one that deletes least wins.
MODE_PRIORITY = (Mode.LOCAL, Mode.SEMEAR, Mode.AUTO, Mode.APAGAR)


class Outcome(StrEnum):
    ADOPTED = "adopted"
    RESTORED = "restored"
    FREED = "freed"
    KEPT = "kept"
    ON_DRIVE = "on_drive"
    MISSING = "missing"
    WAITING = "waiting"
    NO_SPACE = "no_space"
    FAILED = "failed"
    STOP = "stop"


# The Homepage tile's numbers, and which outcomes each one counts.
TILE_COUNTS = {
    "on_drive": (
        Outcome.ON_DRIVE,
        Outcome.FREED,
        Outcome.KEPT,
        Outcome.ADOPTED,
        Outcome.RESTORED,
    ),
    "waiting": (Outcome.WAITING, Outcome.NO_SPACE),
    "failed": (Outcome.FAILED, Outcome.STOP),
}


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
    min_free_bytes: int
    bazarr_url: str
    bazarr_key: str  # empty: no Bazarr, nothing waits for subtitles
    subtitle_wait_hours: float
    drive_library: Path | None  # None: no .strm library for Jellyfin
    drive_http_url: str


class DriveError(RuntimeError):
    """rclone couldn't do what was asked of Drive."""


class DriveLimitReached(DriveError):
    """rclone's fatal error: Drive's daily limit, or lost access. Drive copies stop for the pass."""


@dataclass(frozen=True)
class DriveFolder:
    """A movie folder on Drive and the biggest file in it (the movie itself)."""

    name: str
    file: str
    size: int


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
    if mode is Mode.LOCAL:
        return False, "tag local"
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

    def movie(self, movie_id: int) -> dict:
        return self._req("GET", f"/movie/{movie_id}")

    def has_file(self, movie_id: int) -> bool:
        return self.movie(movie_id)["hasFile"]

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


class Bazarr:
    def __init__(self, base_url: str, api_key: str, session=None):
        self.base = base_url.rstrip("/") + "/api"
        self.session = session or requests.Session()
        self.session.headers.update({"X-API-KEY": api_key})

    def missing_subtitles(self, radarr_id: int) -> bool:
        """Whether Bazarr still wants subtitles for this movie.

        A movie Bazarr doesn't list yet counts as missing: right after an import it
        hasn't synced from Radarr, and nothing has been searched for.
        """
        r = self.session.request(
            "GET", self.base + "/movies", params={"radarrid[]": radarr_id}, timeout=15
        )
        r.raise_for_status()
        found = r.json().get("data", [])
        return not found or any(m.get("missing_subtitles") for m in found)


# ── rclone and disk ─────────────────────────────────────────────────────────


class Drive:
    """The movies folder on Google Drive, through rclone."""

    def __init__(self, dest: str):
        self.dest = dest.rstrip("/")

    def free_bytes(self) -> int | None:
        """Free space on the Drive account, or None if rclone can't tell."""
        remote = self.dest.split(":", 1)[0] + ":"
        try:
            out = subprocess.run(
                ["rclone", "about", remote, "--json"], check=False, capture_output=True, text=True
            )
            if out.returncode == 0:
                return int(json.loads(out.stdout)["free"])
            why = out.stderr.strip()
        except (OSError, ValueError, KeyError, TypeError) as e:
            why = str(e)
        # Some accounts (shared drives, unlimited plans) report no free space; that mustn't stop uploads.
        log.warning("Couldn't read free space on %s, uploading without a limit: %s", remote, why)
        return None

    def path(self, folder_name: str) -> str:
        return f"{self.dest}/{folder_name}"

    def listing(self) -> dict[str, DriveFolder]:
        """Every Drive movie folder that holds a file, at any depth, keyed by its casefold.

        Its film is the biggest file directly in it, or the biggest in a subfolder if it has none.
        """
        try:
            out = subprocess.run(
                ["rclone", "lsjson", self.dest, "--recursive", "--files-only"],
                check=False,
                capture_output=True,
                text=True,
            )
            if out.returncode != 0:
                raise DriveError(f"couldn't list {self.dest}: {out.stderr.strip()}")
            files = json.loads(out.stdout)
        except (OSError, ValueError) as e:  # no rclone, or output that isn't JSON
            raise DriveError(f"couldn't list {self.dest}: {e}") from e

        def rank(name: str, size: int) -> tuple[bool, int]:
            return "/" not in name, size  # extras in a subfolder lose to the film beside them

        found: dict[str, DriveFolder] = {}
        for f in files:
            folder, _, name = f["Path"].partition("/")
            if not name:
                continue  # a loose file
            # casefold: "On The Silver Globe" on Drive is Radarr's "On the Silver Globe".
            key = folder.casefold()
            if key not in found or rank(name, f["Size"]) > rank(found[key].file, found[key].size):
                found[key] = DriveFolder(folder, name, f["Size"])
        return found

    def upload(self, folder: Path) -> None:
        """Copy one movie folder to Drive and verify it."""
        rclone_copy_verified(str(folder), self.path(folder.name), "--drive-stop-on-upload-limit")

    def download(self, folder_name: str, folder: Path) -> None:
        """Copy a movie folder back from Drive and verify it."""
        rclone_copy_verified(self.path(folder_name), str(folder))


def rclone_copy_verified(source: str, target: str, *extra: str) -> None:
    """rclone copy, then check that every source file arrived; DriveError if either fails."""
    # --size-only: a film already on Drive (uploaded by hand) has another mtime but is the same file.
    copy = subprocess.run(
        ["rclone", "copy", source, target, "--size-only", *extra, "--transfers", "2"]
        + ["--stats-one-line", "--stats", "1m", "-v"],
        check=False,
    )
    if copy.returncode == RCLONE_FATAL:
        raise DriveLimitReached(f"rclone gave up copying {source}")
    if copy.returncode != 0:
        raise DriveError(f"copying {source} failed (rclone exit {copy.returncode})")
    check = subprocess.run(
        ["rclone", "check", source, target, "--one-way", "--size-only"], check=False
    )
    if check.returncode != 0:
        raise DriveError(
            f"the copy of {source} doesn't match (rclone check exit {check.returncode})"
        )


def stream_files(
    on_drive: dict[str, DriveFolder], skip: set[str], strm_root: Path, base_url: str
) -> dict[Path, str]:
    """The .strm files the Jellyfin library should hold: path -> the URL inside it."""
    return {
        strm_root
        / d.name
        / (Path(d.file).stem + ".strm"): f"{base_url}/{quote(d.name)}/{quote(d.file)}"
        for key, d in on_drive.items()
        if key not in skip
    }


def plan_streams(
    want: dict[Path, str], have: dict[Path, str]
) -> tuple[dict[Path, str], list[Path]]:
    """What turns the .strm files we have into the ones we want: (files to write, files to remove)."""
    writes = {path: url for path, url in want.items() if have.get(path) != url}
    return writes, sorted(have.keys() - want.keys())


def sync_streams(
    want: dict[Path, str], strm_root: Path, act: Callable[[str, Callable], None]
) -> None:
    """Make strm_root hold exactly the wanted .strm files; leave anything else in it alone."""
    have = {p: p.read_text().strip() for p in strm_root.glob("*/*.strm")}
    writes, removes = plan_streams(want, have)
    for stream, url in sorted(writes.items()):

        def write(stream=stream, url=url):
            stream.parent.mkdir(parents=True, exist_ok=True)
            stream.write_text(url + "\n")

        act(f"point {stream.parent.name} in the Jellyfin library at Drive", write)
    for stream in removes:

        def remove(stream=stream):
            stream.unlink()
            if not any(stream.parent.iterdir()):
                stream.parent.rmdir()

        act(f"remove {stream.parent.name}/{stream.name} from the Jellyfin library", remove)


def folder_bytes(folder: Path) -> int:
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())


def library_folder(path: str | Path, library_root: Path = LIBRARY_ROOT) -> Path:
    """A movie folder from Radarr's database, refusing anything that isn't one folder
    directly under the library, so a bad record can never touch the library itself."""
    folder = Path(path)
    if folder.resolve().parent != library_root.resolve():
        raise RuntimeError(
            f"{folder} isn't a folder directly under {library_root}; fix it in Radarr"
        )
    return folder


def free_local(folder: Path, library_root: Path = LIBRARY_ROOT) -> None:
    shutil.rmtree(library_folder(folder, library_root))


# ── one pass ────────────────────────────────────────────────────────────────


@dataclass
class Sync:
    cfg: Config
    radarr: Radarr
    qbit: QBittorrent
    drive: Drive
    bazarr: Bazarr | None = None
    library_root: Path = LIBRARY_ROOT
    # bytes free on Drive, less this pass's uploads
    free: int | None = field(default=None, init=False)

    def act(self, what: str, do: Callable[[], object]) -> None:
        """Run a change, or only describe it in a dry run."""
        if self.cfg.dry_run:
            log.info("[dry-run] would %s", what)
            return
        do()
        log.info("did %s", what)

    def run_pass(self, now: datetime | None = None) -> Counter:
        now = now or datetime.now(UTC)
        on_drive = self.drive.listing()
        tags = self.prepare_radarr()
        self.free = self.drive.free_bytes()
        outcomes = Counter()
        for movie in self.radarr.movies():
            drive_copy = on_drive.get(Path(movie["path"]).name.casefold())
            try:
                outcome = self.sync_movie(movie, tags, drive_copy, now)
            except (requests.RequestException, RuntimeError, OSError) as e:
                log.error("%s: failed, will retry next pass: %s", Path(movie["path"]).name, e)
                outcome = Outcome.FAILED
            if outcome is None:
                continue
            outcomes[outcome.value] += 1  # plain strings, for readable logs
            if outcome is Outcome.STOP:
                log.warning(
                    "rclone hit a fatal error (Drive's daily limit, or lost access); "
                    "stopping until the next pass"
                )
                break
        if self.cfg.drive_library:
            # A film freed this pass may have gone up after the listing was taken.
            self.update_drive_library(self.drive.listing() if outcomes[Outcome.FREED] else on_drive)
        if outcomes[Outcome.NO_SPACE]:
            log.warning(
                "%d film(s) not uploaded: Drive has %.1f GB free after this pass's uploads and "
                "DRIVE_MIN_FREE_GB keeps %.0f GB spare; their local copies stay until there's room",
                outcomes[Outcome.NO_SPACE],
                self.free / 1024**3,
                self.cfg.min_free_bytes / 1024**3,
            )
        return outcomes

    def update_drive_library(self, on_drive: dict[str, DriveFolder]) -> None:
        """One .strm per film that's only on Drive; films still on disk play from there."""
        movies = self.library_root
        # The folders, not Radarr, decide: Jellyfin's local library plays whatever is in them.
        on_disk = (
            {p.name.casefold() for p in movies.iterdir() if p.is_dir() and any(p.iterdir())}
            if movies.exists()
            else set()
        )
        strm_root = self.cfg.drive_library
        sync_streams(
            stream_files(on_drive, on_disk, strm_root, self.cfg.drive_http_url), strm_root, self.act
        )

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

    def mode_of(self, movie: dict, tags: dict[int, str]) -> Mode:
        return resolve_mode({tags.get(t, "") for t in movie.get("tags", [])}, self.cfg.mode)

    def sync_movie(
        self, movie: dict, tags: dict[int, str], drive_copy: DriveFolder | None, now: datetime
    ) -> Outcome | None:
        """Pick the step by where the film is: on disk, on Drive, or neither (None: nothing to do)."""
        has_file = movie.get("hasFile") and movie.get("movieFile")
        if not has_file and not drive_copy:
            return None  # not downloaded yet: Radarr's business
        if has_file and (Path(movie["path"]) / movie["movieFile"]["relativePath"]).exists():
            return self.sync_downloaded(movie, tags, drive_copy, now)
        if drive_copy and self.mode_of(movie, tags) is Mode.LOCAL:
            return self.restore(movie, drive_copy)
        if not has_file:
            return self.adopt(movie, drive_copy)
        return self.settle_gone(movie, drive_copy)

    def adopt(self, movie: dict, drive_copy: DriveFolder) -> Outcome:
        """A movie on Drive that Radarr calls missing: show Radarr a stand-in file so it lists it as downloaded.

        The stand-in has the Drive file's name and size but is sparse, so it takes no disk space.
        Radarr imports it on a rescan, then it's deleted; with rescans off, Radarr keeps the record.
        """
        folder = library_folder(movie["path"], self.library_root)
        if folder.exists() and any(folder.iterdir()):
            raise RuntimeError(f"{folder} has files Radarr didn't import; leaving it alone")

        def show_radarr():
            folder.mkdir(exist_ok=True)
            with open(folder / Path(drive_copy.file).name, "wb") as stand_in:
                stand_in.truncate(drive_copy.size)
            try:
                self.radarr.rescan(movie["id"])
            finally:
                free_local(folder, self.library_root)
            if not self.radarr.has_file(movie["id"]):
                raise RuntimeError("Radarr didn't import the stand-in file")
            self.radarr.unmonitor(movie["id"])

        self.act(f"list {folder.name} as downloaded in Radarr (it's on Drive)", show_radarr)
        return Outcome.ADOPTED

    def restore(self, movie: dict, drive_copy: DriveFolder) -> Outcome:
        """Copy a movie back from Drive into its Radarr folder and rescan it (tag `local`);
        STOP if Drive won't give more today."""
        folder = library_folder(movie["path"], self.library_root)

        def bring_back():
            self.drive.download(drive_copy.name, folder)
            self.radarr.rescan(movie["id"])
            # A freed film keeps hasFile, so check that Radarr's file is the one now on disk.
            record = self.radarr.movie(movie["id"]).get("movieFile")
            if not record or not (folder / record["relativePath"]).exists():
                raise RuntimeError("Radarr didn't import the film brought back from Drive")

        try:
            self.act(f"bring {folder.name} back from Drive (tag '{Mode.LOCAL}')", bring_back)
        except DriveLimitReached:
            return Outcome.STOP
        return Outcome.RESTORED

    def sync_downloaded(
        self, movie: dict, tags: dict[int, str], drive_copy: DriveFolder | None, now: datetime
    ) -> Outcome:
        """A movie whose file is on disk: upload it, then free or keep the local copy."""
        folder = Path(movie["path"])
        # Bytes still to upload: for a film already on Drive, only what's beside it (subtitles).
        size = max(0, folder_bytes(folder) - (drive_copy.size if drive_copy else 0))
        # Each step returns an Outcome to stop here, or None to go on (every Outcome is truthy).
        return (
            self.upload_gate(movie, size, now)
            or self.upload(folder, size)
            or self.settle_local(movie, tags)
        )

    def settle_gone(self, movie: dict, drive_copy: DriveFolder | None) -> Outcome:
        """The file left the disk: it lives on Drive, or it's missing."""
        if drive_copy:
            return Outcome.ON_DRIVE

        def mark_missing():
            self.radarr.unmonitor(movie["id"])
            self.radarr.delete_file(movie["movieFile"]["id"])

        title = Path(movie["path"]).name
        self.act(f"mark {title} missing (not on disk, not on Drive) and unmonitor it", mark_missing)
        return Outcome.MISSING

    def upload_gate(self, movie: dict, size: int, now: datetime) -> Outcome | None:
        """Why the movie can't be uploaded yet, or None if it can."""
        age = (now - datetime.fromisoformat(movie["movieFile"]["dateAdded"])).total_seconds()
        if age < MIN_AGE_MINUTES * 60:
            return Outcome.WAITING
        # A film with nothing left to upload has nothing to wait for.
        if size and self.waits_for_subtitles(movie, age):
            return Outcome.WAITING
        if not self.has_room(size):
            return Outcome.NO_SPACE
        return None

    def waits_for_subtitles(self, movie: dict, age_seconds: float) -> bool:
        """A new film waits for Bazarr's subtitles, up to subtitle_wait_hours after import."""
        if not self.bazarr or age_seconds >= self.cfg.subtitle_wait_hours * 3600:
            return False
        title = Path(movie["path"]).name
        try:
            missing = self.bazarr.missing_subtitles(movie["id"])
        except requests.RequestException as e:
            log.warning("%s: couldn't ask Bazarr about subtitles, uploading anyway: %s", title, e)
            return False
        if missing:
            log.info("%s: waiting for Bazarr's subtitles before uploading", title)
        return missing

    def upload(self, folder: Path, size: int) -> Outcome | None:
        """Upload and verify the folder; STOP if Drive won't take more today.
        Any other DriveError fails just this movie."""
        if self.cfg.dry_run:
            log.info("[dry-run] would upload and verify %s", folder.name)
            self.reserve(size)  # so a dry run predicts what a real pass fits
            return None
        try:
            self.drive.upload(folder)
        except DriveLimitReached:
            return Outcome.STOP
        self.reserve(size)
        return None

    def has_room(self, size: int) -> bool:
        """Nothing to upload, or an unknown free space, never blocks."""
        return size == 0 or self.free is None or size + self.cfg.min_free_bytes <= self.free

    def reserve(self, size: int) -> None:
        if self.free is not None:
            self.free -= size

    def settle_local(self, movie: dict, tags: dict[int, str]) -> Outcome:
        """The film is verified on Drive: free the local copy, or keep it seeding."""
        folder, title = Path(movie["path"]), Path(movie["path"]).name
        mode = self.mode_of(movie, tags)
        info_hash = self.radarr.download_id(movie["id"])
        torrent = self.qbit.torrent(info_hash) if info_hash else None
        free, why = should_free(mode, torrent, self.cfg.seed)
        if not free:
            log.info("%s: keeping local copy (%s)", title, why)
            return Outcome.KEPT

        def free_it():
            # unmonitor first, so nothing can re-grab or upgrade it in between
            self.radarr.unmonitor(movie["id"])
            if torrent:
                self.qbit.delete(info_hash)
            if folder.exists():
                free_local(folder, self.library_root)

        self.act(f"free the local copy of {title} ({why})", free_it)
        return Outcome.FREED


# ── status for Homepage ──────────────────────────────────────────────────────


def pass_status(outcomes: Counter, free_bytes: int | None, when: datetime | None) -> dict:
    """One flat JSON object per pass, the shape Homepage's customapi widget reads."""
    return {
        "last_pass": when and when.isoformat(timespec="seconds"),
        **{name: sum(outcomes[o] for o in counted) for name, counted in TILE_COUNTS.items()},
        "drive_free_gb": None if free_bytes is None else round(free_bytes / 1024**3, 1),
        "error": None,
    }


class StatusServer(ThreadingHTTPServer):
    status: dict  # what the tile reads; replaced whole after each pass


class StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(self.server.status).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # Homepage polls every few seconds; keep the log readable
        pass


def serve_status(port: int) -> StatusServer:
    """Serve server.status as JSON from a background thread."""
    server = StatusServer(("", port), StatusHandler)
    server.status = pass_status(Counter(), None, None)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def report_pass(sync: Sync, server: StatusServer | None) -> None:
    """Run one pass, log it and publish it on the tile."""
    try:
        outcomes = sync.run_pass()
    except (requests.RequestException, DriveError, OSError) as e:  # OSError: the .strm library
        log.error("Pass failed, will retry: %s", e)
        if server:  # keep the last good pass's numbers; only the error is new
            server.status = {**server.status, "error": str(e)}
        return
    status = pass_status(outcomes, sync.free, datetime.now(UTC))
    log.info(
        "Pass done: %s (tile: on Drive %d, waiting %d, failed %d)",
        dict(outcomes),
        status["on_drive"],
        status["waiting"],
        status["failed"],
    )
    if server:
        server.status = status


# ── cli ─────────────────────────────────────────────────────────────────────


def config_from_env(dry_run: bool) -> Config:
    def env(key: str, default: str = "") -> str:
        return os.environ.get(key) or default  # compose passes an unset variable as ""

    defaults = [m.value for m in Mode if m is not Mode.LOCAL]
    if (mode := env("DRIVE_SYNC_MODE", "apagar")) not in defaults:
        raise SystemExit(f"DRIVE_SYNC_MODE must be one of {defaults}")
    if not env("RADARR_API_KEY"):
        raise SystemExit("RADARR_API_KEY is not set")
    return Config(
        radarr_url=env("RADARR_URL", "http://radarr:7878"),
        radarr_key=env("RADARR_API_KEY"),
        qbit_url=env("QBIT_URL", "http://qbittorrent:8080"),
        qbit_user=env("QBIT_USERNAME", "admin"),
        qbit_pass=env("QBIT_PASSWORD"),
        dest=env("DRIVE_DEST", "gdrive:Filmes"),
        mode=Mode(mode),
        seed=SeedPolicy(
            ratio=float(env("SEED_RATIO", "1.0")),
            days=float(env("SEED_DAYS", "7")),
            auto_seeders=int(env("AUTO_SEEDERS", "50")),
        ),
        dry_run=dry_run,
        min_free_bytes=int(float(env("DRIVE_MIN_FREE_GB", "20")) * 1024**3),
        bazarr_url=env("BAZARR_URL", "http://bazarr:6767"),
        bazarr_key=env("BAZARR_API_KEY"),
        subtitle_wait_hours=float(env("SUBTITLE_WAIT_HOURS", "6")),
        drive_library=Path(env("DRIVE_LIBRARY")) if env("DRIVE_LIBRARY") else None,
        drive_http_url=env("DRIVE_HTTP_URL", "http://drive-http:8080").rstrip("/"),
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
        Drive(cfg.dest),
        Bazarr(cfg.bazarr_url, cfg.bazarr_key) if cfg.bazarr_key else None,
    )
    server = serve_status(8000) if args.every else None
    while True:
        report_pass(sync, server)
        if not args.every:
            break
        time.sleep(args.every)


if __name__ == "__main__":
    main()
