"""drive_sync tests. Radarr and qBittorrent are faked at the HTTP session, so the real clients run."""

import json
import subprocess
import sys
import tempfile
import types
import unittest
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import drive_sync as ds

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
OLD = (NOW - timedelta(hours=1)).isoformat()
SEED = ds.SeedPolicy(ratio=1.0, days=7, auto_seeders=50)


class Resp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self.text = text if text is not None else ("" if body is None else json.dumps(body))
        self.content = self.text.encode()

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


class FakeServers:
    """Radarr at http://radarr and qBittorrent at http://qbit, behind one fake requests.Session."""

    def __init__(
        self, movies=(), tags=None, history=None, torrents=None, rescan="always", accepts=True
    ):
        self.headers = {}
        self.movies = list(movies)
        self.tags = dict(tags or {})
        self.history = history or {}
        self.torrents = torrents or {}
        self.mm = {"id": 1, "rescanAfterRefresh": rescan}
        self.unmonitored, self.deleted_files, self.deleted_torrents = [], [], []
        self.qbit_session_valid = False
        self.qbit_logins = 0
        self.accepts = accepts  # whether a rescan imports what it finds
        self.seen_on_rescan = []

    def request(self, method, url, params=None, json=None, data=None, timeout=None):
        u = urlsplit(url)
        if u.hostname == "radarr":
            return self.radarr(method, u.path.removeprefix("/api/v3"), params, json)
        return self.qbit(method, u.path.removeprefix("/api/v2"), params, data)

    def radarr(self, method, path, params, body):
        if (method, path) == ("GET", "/movie"):
            return Resp(body=self.movies)
        if method == "GET" and path.startswith("/movie/"):
            return Resp(body=next(m for m in self.movies if m["id"] == int(path.rsplit("/", 1)[1])))
        if (method, path) == ("POST", "/command"):
            # movieId, not movieIds: real Radarr ignores movieIds and rescans everything.
            movie = next(m for m in self.movies if m["id"] == body["movieId"])
            folder = Path(movie["path"])
            files = (
                [(f.name, f.stat().st_size) for f in folder.iterdir()] if folder.exists() else []
            )
            self.seen_on_rescan += files
            if files and self.accepts:
                movie["hasFile"], movie["movieFile"] = (
                    True,
                    {"id": 99, "relativePath": files[0][0], "dateAdded": OLD},
                )
            return Resp(body={"id": 1})
        if (method, path) == ("GET", "/command/1"):
            return Resp(body={"status": "completed"})
        if (method, path) == ("GET", "/tag"):
            return Resp(body=[{"id": i, "label": label} for i, label in self.tags.items()])
        if (method, path) == ("POST", "/tag"):
            self.tags[100 + len(self.tags)] = body["label"]
            return Resp(body={})
        if (method, path) == ("GET", "/history/movie"):
            return Resp(body=self.history.get(params["movieId"], []))
        if (method, path) == ("PUT", "/movie/editor"):
            self.unmonitored += body["movieIds"]
            return Resp(body={})
        if method == "DELETE" and path.startswith("/moviefile/"):
            self.deleted_files.append(int(path.rsplit("/", 1)[1]))
            return Resp()
        if (method, path) == ("GET", "/config/mediamanagement"):
            return Resp(body=dict(self.mm))
        if (method, path) == ("PUT", "/config/mediamanagement/1"):
            self.mm = body
            return Resp(body=body)
        raise AssertionError(f"unexpected Radarr call {method} {path}")

    def qbit(self, method, path, params, data):
        if path == "/auth/login":
            self.qbit_logins += 1
            self.qbit_session_valid = data["password"] == "right"
            return Resp(204 if self.qbit_session_valid else 401, text="")
        if not self.qbit_session_valid:
            return Resp(403, text="Forbidden")
        if path == "/torrents/info":
            t = self.torrents.get(params["hashes"])
            return Resp(body=[t] if t else [])
        if path == "/torrents/delete":
            self.deleted_torrents.append(data["hashes"])
            return Resp(text="")
        raise AssertionError(f"unexpected qBittorrent call {method} {path}")


class FakeDrive:
    """Drive as folder names (None: unlistable), each holding files[name] or one small film,
    with free bytes on the account (None: unknown); an upload adds the folder's name."""

    def __init__(self, folders=frozenset(), files=None, upload_code=0, free=None):
        self.free = free
        self.names = folders
        self.files = files if files is not None else {}
        self.upload_code = upload_code
        self.uploads = []
        self.downloads = []
        self.download_code = 0

    def listing(self):
        if self.names is None:
            raise ds.DriveError("couldn't list gdrive:Filmes")
        return {
            d.casefold(): ds.DriveFolder(d, *self.files.get(d, ("film.mkv", 1))) for d in self.names
        }

    def free_bytes(self):
        return self.free

    def upload(self, folder):
        self.uploads.append(folder.name)
        if self.upload_code == ds.RCLONE_FATAL:
            raise ds.DriveLimitReached("limit")
        if self.upload_code:
            raise ds.DriveError(f"upload failed (rclone exit {self.upload_code})")
        self.names = {*self.names, folder.name}

    def download(self, folder_name, folder):
        self.downloads.append(folder_name)
        if self.download_code == ds.RCLONE_FATAL:
            raise ds.DriveLimitReached("limit")
        if self.download_code:
            raise ds.DriveError(f"copying failed (rclone exit {self.download_code})")
        folder.mkdir(exist_ok=True)
        (folder / self.files.get(folder_name, ("film.mkv", 1))[0]).write_bytes(b"x")


def torrent(seeders=5, ratio=0.2, seeding_time=100):
    return {"num_complete": seeders, "ratio": ratio, "seeding_time": seeding_time}


class Harness(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "movies"
        self.root.mkdir()
        self.drive_files = {}

    def movie(self, mid, title, on_disk=True, added=OLD, tags=()):
        folder = self.root / title
        if on_disk:
            folder.mkdir()
            (folder / "film.mkv").write_bytes(b"x")
        return {
            "id": mid,
            "hasFile": True,
            "path": str(folder),
            "tags": list(tags),
            "movieFile": {"id": mid * 10, "relativePath": "film.mkv", "dateAdded": added},
        }

    def sync(
        self,
        server,
        drive=frozenset(),
        upload_code=0,
        mode=ds.Mode.APAGAR,
        dry_run=False,
        free=None,
        min_free=0,
        bazarr=None,
        drive_library=None,
    ):
        cfg = ds.Config(
            radarr_url="http://radarr",
            radarr_key="k",
            qbit_url="http://qbit",
            qbit_user="admin",
            qbit_pass="right",
            dest="gdrive:Filmes",
            mode=mode,
            seed=SEED,
            dry_run=dry_run,
            min_free_bytes=min_free,
            bazarr_url="http://bazarr",
            bazarr_key="k" if bazarr else "",
            subtitle_wait_hours=6,
            drive_library=drive_library,
            drive_http_url="http://drive-http:8080",
        )

        self.drive = FakeDrive(drive, self.drive_files, upload_code, free)
        return ds.Sync(
            cfg,
            ds.Radarr(cfg.radarr_url, cfg.radarr_key, session=server),
            ds.QBittorrent(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass, session=server),
            self.drive,
            bazarr,
            library_root=self.root,
        )

    def exists(self, title):
        return (self.root / title).exists()


class Decisions(unittest.TestCase):
    def test_tag_overrides_default_and_least_destructive_wins(self):
        self.assertEqual(ds.resolve_mode(set(), ds.Mode.APAGAR), ds.Mode.APAGAR)
        self.assertEqual(ds.resolve_mode({"auto"}, ds.Mode.APAGAR), ds.Mode.AUTO)
        self.assertEqual(ds.resolve_mode({"apagar", "semear"}, ds.Mode.APAGAR), ds.Mode.SEMEAR)

    def test_apagar_frees_even_while_seeding(self):
        self.assertTrue(ds.should_free(ds.Mode.APAGAR, ds.Torrent(1, 0.1, 60), SEED)[0])

    def test_semear_keeps_until_ratio_or_days(self):
        self.assertFalse(ds.should_free(ds.Mode.SEMEAR, ds.Torrent(500, 0.4, 3600), SEED)[0])
        self.assertTrue(ds.should_free(ds.Mode.SEMEAR, ds.Torrent(1, 1.0, 0), SEED)[0])
        self.assertTrue(ds.should_free(ds.Mode.SEMEAR, ds.Torrent(1, 0.1, 7 * 86400), SEED)[0])

    def test_auto_frees_popular_and_seeds_rare(self):
        self.assertTrue(ds.should_free(ds.Mode.AUTO, ds.Torrent(50, 0.0, 0), SEED)[0])
        self.assertFalse(ds.should_free(ds.Mode.AUTO, ds.Torrent(3, 0.0, 0), SEED)[0])

    def test_no_torrent_means_nothing_to_seed(self):
        self.assertTrue(ds.should_free(ds.Mode.SEMEAR, None, SEED)[0])


class Pass(Harness):
    def test_apagar_uploads_then_frees_both_copies_and_keeps_radarr_record(self):
        server = FakeServers(
            [self.movie(1, "Mirror (1975)")],
            history={1: [{"downloadId": "ABC"}]},
            torrents={"abc": torrent()},
        )
        out = self.sync(server).run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["Mirror (1975)"])
        self.assertEqual(server.deleted_torrents, ["abc"])
        self.assertFalse(self.exists("Mirror (1975)"))
        self.assertEqual(server.unmonitored, [1])
        self.assertEqual(server.deleted_files, [])  # Radarr still lists it as downloaded
        self.assertEqual(out[ds.Outcome.FREED], 1)

    def test_semear_verifies_every_pass_and_keeps_seeding(self):
        server = FakeServers(
            [self.movie(1, "Happiness (1998)", tags=[7])],
            tags={7: "semear"},
            history={1: [{"downloadId": "H"}]},
            torrents={"h": torrent(seeders=2)},
        )
        sync = self.sync(server)
        sync.run_pass(NOW)
        out = sync.run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["Happiness (1998)"] * 2)  # copy+check is idempotent
        self.assertEqual(server.deleted_torrents, [])
        self.assertTrue(self.exists("Happiness (1998)"))
        self.assertEqual(out[ds.Outcome.KEPT], 1)

    def test_newest_grab_decides_the_torrent(self):
        server = FakeServers(
            [self.movie(1, "Magnolia (1999)")],
            history={
                1: [
                    {"date": "2026-01-01T00:00:00Z", "downloadId": "OLD"},
                    {"date": "2026-06-01T00:00:00Z", "downloadId": "NEW"},
                ]
            },
            torrents={"new": torrent()},
        )
        self.sync(server).run_pass(NOW)
        self.assertEqual(server.deleted_torrents, ["new"])

    def test_failed_upload_never_frees(self):
        server = FakeServers(
            [self.movie(1, "La Chinoise (1967)")],
            history={1: [{"downloadId": "Z"}]},
            torrents={"z": torrent(seeders=90, ratio=2.0)},
        )
        out = self.sync(server, upload_code=1).run_pass(NOW)
        self.assertEqual(server.deleted_torrents, [])
        self.assertTrue(self.exists("La Chinoise (1967)"))
        self.assertEqual(out[ds.Outcome.FAILED], 1)

    def test_fatal_rclone_error_stops_the_pass(self):
        server = FakeServers([self.movie(1, "A (2001)"), self.movie(2, "B (2002)")])
        self.sync(server, upload_code=ds.RCLONE_FATAL).run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["A (2001)"])

    def test_fresh_import_waits(self):
        fresh = self.movie(1, "Primetime (2026)", added=(NOW - timedelta(minutes=2)).isoformat())
        out = self.sync(FakeServers([fresh])).run_pass(NOW)
        self.assertEqual(self.drive.uploads, [])
        self.assertEqual(out[ds.Outcome.WAITING], 1)

    def test_gone_from_disk_but_on_drive_stays_downloaded(self):
        server = FakeServers([self.movie(1, "Punch-Drunk Love (2002)", on_disk=False)])
        out = self.sync(server, drive={"Punch-drunk LOVE (2002)"}).run_pass(
            NOW
        )  # case differs on Drive
        self.assertEqual((server.deleted_files, server.unmonitored), ([], []))
        self.assertEqual(out[ds.Outcome.ON_DRIVE], 1)

    def test_gone_from_disk_and_drive_is_missing_and_unmonitored(self):
        server = FakeServers([self.movie(1, "Backrooms (2026)", on_disk=False)])
        self.sync(server, drive={"Other (1999)"}).run_pass(NOW)
        self.assertEqual(server.deleted_files, [10])
        self.assertEqual(server.unmonitored, [1])

    def test_unlistable_drive_does_nothing(self):
        server = FakeServers(
            [self.movie(1, "Mirror (1975)"), self.movie(2, "Gone (2000)", on_disk=False)]
        )
        with self.assertRaises(ds.DriveError):
            self.sync(server, drive=None).run_pass(NOW)
        self.assertEqual((self.drive.uploads, server.deleted_files, server.tags), ([], [], {}))

    def test_one_bad_movie_doesnt_stop_the_others(self):
        outside = self.movie(1, "Evil (2000)")
        outside["path"] = str(self.root.parent)  # a corrupt record pointing above the library
        outside["movieFile"]["relativePath"] = "movies/Evil (2000)/film.mkv"
        server = FakeServers([outside, self.movie(2, "Mirror (1975)")])
        out = self.sync(server).run_pass(NOW)
        self.assertTrue(self.root.exists())
        self.assertFalse(self.exists("Mirror (1975)"))
        self.assertEqual((out[ds.Outcome.FAILED], out[ds.Outcome.FREED]), (1, 1))

    def test_dry_run_changes_nothing(self):
        server = FakeServers(
            [self.movie(1, "Mirror (1975)"), self.movie(2, "Gone (2000)", on_disk=False)],
            history={1: [{"downloadId": "ABC"}]},
            torrents={"abc": torrent()},
        )
        self.sync(server, dry_run=True).run_pass(NOW)
        self.assertEqual(self.drive.uploads, [])
        self.assertEqual(
            (server.deleted_torrents, server.deleted_files, server.unmonitored, server.tags),
            ([], [], [], {}),
        )
        self.assertEqual(server.mm["rescanAfterRefresh"], "always")
        self.assertTrue(self.exists("Mirror (1975)"))

    def test_sets_up_tags_and_stops_rescans_once(self):
        server = FakeServers([], tags={1: "semear"})
        sync = self.sync(server)
        sync.run_pass(NOW)
        sync.run_pass(NOW)
        self.assertEqual(sorted(server.tags.values()), ["apagar", "auto", "local", "semear"])
        self.assertEqual(server.mm["rescanAfterRefresh"], "never")


class DriveSpace(Harness):
    def test_too_little_room_keeps_the_local_copy_and_uploads_nothing(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        with self.assertLogs("drive_sync", "WARNING") as logs:
            out = self.sync(server, free=10, min_free=10).run_pass(NOW)  # film is 1 byte
        self.assertEqual(self.drive.uploads, [])
        self.assertTrue(self.exists("Mirror (1975)"))
        self.assertEqual(server.unmonitored, [])
        self.assertEqual(out[ds.Outcome.NO_SPACE], 1)
        self.assertEqual(len(logs.output), 1)

    def test_room_is_used_up_film_by_film_within_a_pass(self):
        server = FakeServers([self.movie(1, "Mirror (1975)"), self.movie(2, "Stalker (1979)")])
        out = self.sync(server, free=11, min_free=10).run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["Mirror (1975)"])
        self.assertEqual(out[ds.Outcome.NO_SPACE], 1)

    def test_a_failed_upload_takes_no_room(self):
        server = FakeServers([self.movie(1, "Mirror (1975)"), self.movie(2, "Stalker (1979)")])
        with self.assertLogs("drive_sync", "ERROR"):
            out = self.sync(server, free=11, min_free=10, upload_code=1).run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["Mirror (1975)", "Stalker (1979)"])
        self.assertEqual(out[ds.Outcome.NO_SPACE], 0)

    def test_dry_run_predicts_the_same_room(self):
        server = FakeServers([self.movie(1, "Mirror (1975)"), self.movie(2, "Stalker (1979)")])
        out = self.sync(server, free=11, min_free=10, dry_run=True).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.NO_SPACE], 1)

    def test_film_already_on_drive_needs_no_room(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        out = self.sync(server, drive={"Mirror (1975)"}, free=0, min_free=10).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.FREED], 1)

    def test_what_a_film_on_drive_still_lacks_needs_room(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        (self.root / "Mirror (1975)" / "Mirror.srt").write_bytes(b"s" * 20)
        out = self.sync(server, drive={"Mirror (1975)"}, free=25, min_free=10).run_pass(NOW)
        self.assertEqual((out[ds.Outcome.NO_SPACE], self.drive.uploads), (1, []))

    def test_adoption_runs_with_drive_full(self):
        server = FakeServers(
            [{"id": 1, "hasFile": False, "path": str(self.root / "Mirror (1975)")}]
        )
        self.drive_files["Mirror (1975)"] = ("m.mkv", 10)
        out = self.sync(server, drive={"Mirror (1975)"}, free=0, min_free=10).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.ADOPTED], 1)

    def test_unknown_free_space_does_not_block(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        self.assertEqual(
            self.sync(server, free=None, min_free=10).run_pass(NOW)[ds.Outcome.FREED], 1
        )


class ReadFree(unittest.TestCase):
    def about(self, code, stdout):
        done = subprocess.CompletedProcess([], code, stdout=stdout, stderr="boom")
        with mock.patch.object(ds.subprocess, "run", return_value=done) as run:
            free = ds.Drive("gdrive:Filmes/sub").free_bytes()
        self.assertEqual(run.call_args.args[0][:3], ["rclone", "about", "gdrive:"])
        return free

    def test_reads_free_bytes_of_the_remote(self):
        self.assertEqual(self.about(0, '{"total": 100, "free": 42}'), 42)

    def test_failure_or_garbage_is_unknown(self):
        with self.assertLogs("drive_sync", "WARNING"):
            self.assertIsNone(self.about(1, ""))
            self.assertIsNone(self.about(0, "not json"))
            self.assertIsNone(self.about(0, "{}"))

    def test_min_free_comes_from_env_in_gb(self):
        env = {"RADARR_API_KEY": "k", "DRIVE_MIN_FREE_GB": "1.5"}
        with mock.patch.dict(ds.os.environ, env, clear=True):
            self.assertEqual(ds.config_from_env(False).min_free_bytes, int(1.5 * 1024**3))


class Status(unittest.TestCase):
    def test_tile_counts_films_on_drive_waiting_and_failed(self):
        outcomes = Counter({"on_drive": 20, "freed": 1, "waiting": 2, "no_space": 1, "failed": 1})
        status = ds.pass_status(outcomes, 5 * 1024**3, NOW)
        self.assertEqual(
            status,
            {
                "last_pass": NOW.isoformat(timespec="seconds"),
                "on_drive": 21,
                "waiting": 3,
                "failed": 1,
                "drive_free_gb": 5.0,
                "error": None,
            },
        )

    def test_status_has_the_same_keys_before_the_first_pass(self):
        self.assertEqual(
            ds.pass_status(Counter(), None, None).keys(), ds.pass_status(Counter(), 1, NOW).keys()
        )

    def test_server_returns_the_latest_status_as_json(self):
        server = ds.serve_status(0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        self.assertIsNone(requests.get(url, timeout=5).json()["last_pass"])
        server.status = {**ds.pass_status(Counter(on_drive=3), None, NOW), "error": "radarr down"}
        body = requests.get(url, timeout=5).json()
        self.assertEqual((body["on_drive"], body["error"]), (3, "radarr down"))


class Report(Harness):
    def test_a_drive_that_cant_be_listed_shows_on_the_tile(self):
        last_good = ds.pass_status(Counter(on_drive=3), None, NOW)
        server = types.SimpleNamespace(status=last_good)
        with self.assertLogs("drive_sync", "ERROR"):
            ds.report_pass(self.sync(FakeServers([]), drive=None), server)
        self.assertEqual(server.status, {**last_good, "error": "couldn't list gdrive:Filmes"})


class FakeBazarr:
    """Bazarr's /api/movies: the radarr ids it knows, those of them missing subtitles, or down."""

    def __init__(self, missing=(), known=None, down=False):
        self.headers = {}
        self.missing, self.down = set(missing), down
        self.known = set(known) if known is not None else None

    def request(self, method, url, params=None, timeout=None):
        if self.down:
            raise requests.ConnectionError("bazarr down")
        rid = params["radarrid[]"]
        if self.known is not None and rid not in self.known:
            return Resp(body={"data": []})
        missing = ["pb"] if rid in self.missing else []
        return Resp(body={"data": [{"radarrId": rid, "missing_subtitles": missing}]})


class SubtitleWait(Harness):
    def bazarr(self, **kw):
        return ds.Bazarr("http://bazarr", "k", session=FakeBazarr(**kw))

    def test_new_film_waits_while_subtitles_are_missing(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])  # imported 1 hour ago
        out = self.sync(server, bazarr=self.bazarr(missing={1})).run_pass(NOW)
        self.assertEqual(self.drive.uploads, [])
        self.assertTrue(self.exists("Mirror (1975)"))
        self.assertEqual(out[ds.Outcome.WAITING], 1)

    def test_a_film_bazarr_has_not_synced_yet_waits_too(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        self.sync(server, bazarr=self.bazarr(known=())).run_pass(NOW)
        self.assertEqual(self.drive.uploads, [])

    def test_uploads_once_subtitles_arrive(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        out = self.sync(server, bazarr=self.bazarr()).run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["Mirror (1975)"])
        self.assertEqual(out[ds.Outcome.FREED], 1)

    def test_gives_up_waiting_after_the_window(self):
        old = (NOW - timedelta(hours=7)).isoformat()
        server = FakeServers([self.movie(1, "Mirror (1975)", added=old)])
        self.sync(server, bazarr=self.bazarr(missing={1})).run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["Mirror (1975)"])

    def test_film_already_on_drive_never_waits(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        out = self.sync(server, drive={"Mirror (1975)"}, bazarr=self.bazarr(missing={1})).run_pass(
            NOW
        )
        self.assertEqual(out[ds.Outcome.FREED], 1)

    def test_bazarr_down_does_not_block_uploads(self):
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        with self.assertLogs("drive_sync", "WARNING"):
            self.sync(server, bazarr=self.bazarr(down=True)).run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["Mirror (1975)"])

    def test_no_key_means_no_bazarr_and_no_waiting(self):
        with mock.patch.dict(ds.os.environ, {"RADARR_API_KEY": "k"}, clear=True):
            cfg = ds.config_from_env(False)
        self.assertEqual(cfg.bazarr_key, "")
        server = FakeServers([self.movie(1, "Mirror (1975)")])
        self.sync(server).run_pass(NOW)
        self.assertEqual(self.drive.uploads, ["Mirror (1975)"])


class LocalTag(Harness):
    """Tag `local` (id 7): keep the film on disk, bringing it back from Drive if it was freed."""

    TAGS = types.MappingProxyType({7: "local"})

    def freed(self, mid, title, tags=(7,)):
        movie = self.movie(mid, title, on_disk=False, tags=tags)
        self.drive_files[title] = ("film.mkv", 1)
        return movie

    def test_freed_film_comes_back_and_radarr_rescans_it(self):
        server = FakeServers([self.freed(1, "Mirror (1975)")], tags=self.TAGS)
        out = self.sync(server, drive={"Mirror (1975)"}).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.RESTORED], 1)
        self.assertEqual(self.drive.downloads, ["Mirror (1975)"])
        self.assertTrue((self.root / "Mirror (1975)" / "film.mkv").exists())
        self.assertEqual(server.seen_on_rescan, [("film.mkv", 1)])

    def test_then_it_stays_on_disk_and_on_drive(self):
        server = FakeServers([self.movie(1, "Mirror (1975)", tags=(7,))], tags=self.TAGS)
        out = self.sync(server, drive={"Mirror (1975)"}).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.KEPT], 1)
        self.assertTrue(self.exists("Mirror (1975)"))
        self.assertEqual(server.unmonitored, [])

    def test_removing_the_tag_frees_it_again(self):
        server = FakeServers([self.movie(1, "Mirror (1975)", tags=())], tags=self.TAGS)
        out = self.sync(server, drive={"Mirror (1975)"}).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.FREED], 1)
        self.assertFalse(self.exists("Mirror (1975)"))

    def test_beats_semear_and_apagar_tags(self):
        tags = {7: "local", 8: "apagar"}
        server = FakeServers([self.movie(1, "Mirror (1975)", tags=(7, 8))], tags=tags)
        self.assertEqual(
            self.sync(server, drive={"Mirror (1975)"}).run_pass(NOW)[ds.Outcome.KEPT], 1
        )

    def test_a_film_radarr_has_no_file_for_comes_back_too(self):
        movie = {"id": 1, "hasFile": False, "path": str(self.root / "Mirror (1975)"), "tags": [7]}
        self.drive_files["Mirror (1975)"] = ("film.mkv", 1)
        server = FakeServers([movie], tags=self.TAGS)
        out = self.sync(server, drive={"Mirror (1975)"}).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.RESTORED], 1)
        self.assertTrue(server.movies[0]["hasFile"])

    def test_a_failed_download_is_a_failure_and_radarr_is_not_rescanned(self):
        server = FakeServers([self.freed(1, "Mirror (1975)")], tags=self.TAGS)
        sync = self.sync(server, drive={"Mirror (1975)"})
        self.drive.download_code = 1
        out = sync.run_pass(NOW)
        self.assertEqual((out[ds.Outcome.FAILED], server.seen_on_rescan), (1, []))

    def test_drive_daily_limit_stops_the_pass(self):
        films = [self.freed(1, "Mirror (1975)"), self.freed(2, "Stalker (1979)")]
        server = FakeServers(films, tags=self.TAGS)
        sync = self.sync(server, drive={"Mirror (1975)", "Stalker (1979)"})
        self.drive.download_code = ds.RCLONE_FATAL
        out = sync.run_pass(NOW)
        self.assertEqual((out[ds.Outcome.STOP], len(self.drive.downloads)), (1, 1))

    def test_radarr_pointing_at_another_file_is_a_failure(self):
        server = FakeServers([self.freed(1, "Mirror (1975)")], tags=self.TAGS, accepts=False)
        self.drive_files["Mirror (1975)"] = ("Mirror.mkv", 1)  # Radarr's record says film.mkv
        with self.assertLogs("drive_sync", "ERROR"):
            out = self.sync(server, drive={"Mirror (1975)"}).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.FAILED], 1)

    def test_untagged_freed_film_stays_on_drive(self):
        server = FakeServers([self.freed(1, "Mirror (1975)", tags=())], tags=self.TAGS)
        out = self.sync(server, drive={"Mirror (1975)"}).run_pass(NOW)
        self.assertEqual((out[ds.Outcome.ON_DRIVE], self.drive.downloads), (1, []))

    def test_dry_run_brings_nothing_back(self):
        server = FakeServers([self.freed(1, "Mirror (1975)")], tags=self.TAGS)
        self.sync(server, drive={"Mirror (1975)"}, dry_run=True).run_pass(NOW)
        self.assertEqual(self.drive.downloads, [])

    def test_local_is_not_a_default_mode(self):
        env = {"RADARR_API_KEY": "k", "DRIVE_SYNC_MODE": "local"}
        with mock.patch.dict(ds.os.environ, env, clear=True), self.assertRaises(SystemExit):
            ds.config_from_env(False)


class DriveLibrary(Harness):
    URL = "http://drive-http:8080/Mirror%20%281975%29/Mirror%201080p%20%5Bx%5D.mkv\n"  # file text

    def setUp(self):
        super().setUp()
        self.lib = self.root.parent / "drive-library"
        self.drive_files["Mirror (1975)"] = ("Mirror 1080p [x].mkv", 5)
        self.stream = self.lib / "Mirror (1975)" / "Mirror 1080p [x].strm"

    def run_pass(self, server=None, **kw):
        sync = self.sync(
            server or FakeServers(), drive={"Mirror (1975)"}, drive_library=self.lib, **kw
        )
        return sync.run_pass(NOW)

    def test_one_strm_per_film_only_on_drive_pointing_at_drive_http(self):
        self.run_pass()
        self.assertEqual(self.stream.read_text(), self.URL)

    def test_a_film_freed_this_pass_gets_its_strm_this_pass(self):
        self.run_pass(FakeServers([self.movie(1, "Stalker (1979)")]))
        self.assertTrue((self.lib / "Stalker (1979)" / "film.strm").exists())

    def test_a_library_it_cant_write_shows_on_the_tile(self):
        self.lib.write_text("not a folder")
        server = types.SimpleNamespace(status=ds.pass_status(Counter(), None, NOW))
        sync = self.sync(FakeServers(), drive={"Mirror (1975)"}, drive_library=self.lib)
        with self.assertLogs("drive_sync", "ERROR"):
            ds.report_pass(sync, server)
        self.assertIn("drive-library", server.status["error"])

    def test_a_film_still_on_disk_gets_no_strm(self):
        self.run_pass(FakeServers([self.movie(1, "MIRROR (1975)", tags=(7,))], tags={7: "local"}))
        self.assertFalse(self.lib.exists())

    def test_a_changed_file_on_drive_moves_its_strm(self):
        self.stream.parent.mkdir(parents=True)
        (self.stream.parent / "Mirror 720p.strm").write_text("old\n")
        self.run_pass()
        self.assertEqual([p.name for p in self.stream.parent.iterdir()], [self.stream.name])
        self.assertEqual(self.stream.read_text(), self.URL)

    def test_a_film_gone_from_drive_loses_only_our_files(self):
        for name, files in {
            "Gone (2000)": ["b.strm"],
            "Art (2001)": ["c.strm", "poster.jpg"],
        }.items():
            (self.lib / name).mkdir(parents=True)
            for f in files:
                (self.lib / name / f).write_text("x")
        self.run_pass()
        self.assertFalse((self.lib / "Gone (2000)").exists())
        self.assertEqual([p.name for p in (self.lib / "Art (2001)").iterdir()], ["poster.jpg"])

    def test_up_to_date_library_writes_nothing(self):
        server = FakeServers()
        self.run_pass(server)
        with self.assertNoLogs("drive_sync", "INFO"):
            self.run_pass(server)

    def test_dry_run_writes_nothing(self):
        self.run_pass(dry_run=True)
        self.assertFalse(self.lib.exists())


class PlanStreams(unittest.TestCase):
    def test_writes_what_differs_and_removes_what_is_no_longer_wanted(self):
        a, b, c = Path("/lib/A/a.strm"), Path("/lib/B/b.strm"), Path("/lib/C/c.strm")
        writes, removes = ds.plan_streams({a: "u1", b: "u2"}, {a: "u1", b: "old", c: "u3"})
        self.assertEqual((writes, removes), ({b: "u2"}, [c]))


class Adopt(Harness):
    """A movie on Drive that Radarr calls missing becomes downloaded, with nothing left on disk."""

    def missing(self, mid, title, path=None):
        return {
            "id": mid,
            "hasFile": False,
            "monitored": True,
            "path": path or str(self.root / title),
            "tags": [],
        }

    def test_on_drive_but_missing_becomes_downloaded(self):
        server = FakeServers([self.missing(1, "Mirror (1975)")])
        self.drive_files["MIRROR (1975)"] = ("Mirror.1975.mkv", 4_696_594_537)
        out = self.sync(server, drive={"MIRROR (1975)"}).run_pass(NOW)
        self.assertEqual(server.seen_on_rescan, [("Mirror.1975.mkv", 4_696_594_537)])
        self.assertTrue(server.movies[0]["hasFile"])
        self.assertEqual(server.unmonitored, [1])
        self.assertFalse(self.exists("Mirror (1975)"))  # the stand-in is gone
        self.assertEqual(out[ds.Outcome.ADOPTED], 1)

    def test_a_film_in_a_subfolder_gets_a_stand_in_beside_it(self):
        server = FakeServers([self.missing(1, "Stalker (1979)")])
        self.drive_files["Stalker (1979)"] = ("CD1/Stalker.mkv", 700)
        self.sync(server, drive={"Stalker (1979)"}).run_pass(NOW)
        self.assertEqual(server.seen_on_rescan, [("Stalker.mkv", 700)])

    def test_then_it_stays_downloaded(self):
        server = FakeServers([self.missing(1, "Mirror (1975)")])
        self.drive_files["Mirror (1975)"] = ("m.mkv", 10)
        sync = self.sync(server, drive={"Mirror (1975)"})
        sync.run_pass(NOW)
        out = sync.run_pass(NOW)
        self.assertEqual((out[ds.Outcome.ON_DRIVE], server.deleted_files), (1, []))

    def test_missing_and_not_on_drive_is_left_alone(self):
        server = FakeServers([self.missing(1, "Wanted (2008)")])
        self.assertEqual(self.sync(server).run_pass(NOW), {})
        self.assertEqual(server.unmonitored, [])

    def test_radarr_refusing_the_stand_in_is_a_failure_with_nothing_left(self):
        server = FakeServers([self.missing(1, "Mirror (1975)")], accepts=False)
        self.drive_files["Mirror (1975)"] = ("m.mkv", 10)
        out = self.sync(server, drive={"Mirror (1975)"}).run_pass(NOW)
        self.assertEqual((out[ds.Outcome.FAILED], server.unmonitored), (1, []))
        self.assertFalse(self.exists("Mirror (1975)"))

    def test_never_touches_a_folder_with_files(self):
        movie = self.missing(1, "Mirror (1975)")
        (self.root / "Mirror (1975)").mkdir()
        (self.root / "Mirror (1975)" / "partial.mkv").write_bytes(b"x")
        self.drive_files["Mirror (1975)"] = ("m.mkv", 10)
        out = self.sync(FakeServers([movie]), drive={"Mirror (1975)"}).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.FAILED], 1)
        self.assertTrue((self.root / "Mirror (1975)" / "partial.mkv").exists())

    def test_path_outside_the_library_is_refused(self):
        movie = self.missing(1, "Globe (1989)", path="/movies/Globe (1989)")
        out = self.sync(FakeServers([movie]), drive={"Globe (1989)"}).run_pass(NOW)
        self.assertEqual(out[ds.Outcome.FAILED], 1)

    def test_dry_run_only_says_so(self):
        server = FakeServers([self.missing(1, "Mirror (1975)")])
        self.drive_files["Mirror (1975)"] = ("m.mkv", 10)
        self.sync(server, drive={"Mirror (1975)"}, dry_run=True).run_pass(NOW)
        self.assertEqual((server.seen_on_rescan, self.exists("Mirror (1975)")), ([], False))


class QbitSession(unittest.TestCase):
    def client(self, server, password="right"):
        return ds.QBittorrent("http://qbit", "admin", password, session=server)

    def test_logs_in_again_when_the_session_expires(self):
        server = FakeServers(torrents={"h": torrent()})
        q = self.client(server)
        self.assertIsNotNone(q.torrent("H"))
        server.qbit_session_valid = False  # an hour later
        self.assertIsNotNone(q.torrent("H"))
        self.assertEqual(server.qbit_logins, 2)

    def test_wrong_password_is_a_clear_error(self):
        with self.assertRaisesRegex(RuntimeError, "QBIT_PASSWORD"):
            self.client(FakeServers(), password="wrong").torrent("H")

    def test_accepts_qbittorrent_4_login(self):
        class V4(FakeServers):
            def qbit(self, method, path, params, data):
                if path == "/auth/login":
                    self.qbit_session_valid = True
                    return Resp(200, text="Ok.")
                return super().qbit(method, path, params, data)

        self.assertIsNone(self.client(V4()).torrent("H"))


class Listing(unittest.TestCase):
    def listing(self, returncode=0, files=()):
        out = subprocess.CompletedProcess([], returncode, json.dumps(files), "boom")
        with mock.patch.object(ds.subprocess, "run", return_value=out):
            return ds.Drive("gdrive:Filmes/").listing()

    def test_biggest_file_per_folder_by_casefold(self):
        found = self.listing(
            files=[
                {"Path": "Mirror (1975)/Mirror.mkv", "Size": 900},
                {"Path": "Mirror (1975)/Mirror.srt", "Size": 9},
                {"Path": "Mirror (1975)/Extras/making-of.mkv", "Size": 5000},
                {"Path": "loose.txt", "Size": 1},
            ]
        )
        self.assertEqual(
            found, {"mirror (1975)": ds.DriveFolder("Mirror (1975)", "Mirror.mkv", 900)}
        )

    def test_a_folder_with_only_nested_files_still_counts(self):
        found = self.listing(files=[{"Path": "Stalker (1979)/CD1/Stalker.mkv", "Size": 700}])
        self.assertEqual(
            found, {"stalker (1979)": ds.DriveFolder("Stalker (1979)", "CD1/Stalker.mkv", 700)}
        )

    def test_missing_rclone_is_a_drive_error(self):
        no_rclone = mock.patch.object(ds.subprocess, "run", side_effect=FileNotFoundError("rclone"))
        with no_rclone, self.assertRaises(ds.DriveError):
            ds.Drive("gdrive:Filmes").listing()

    def test_a_failed_listing_raises(self):
        with self.assertRaises(ds.DriveError):
            self.listing(returncode=3)


class FreeLocal(unittest.TestCase):
    def test_refuses_anything_but_a_movie_folder(self):
        root = Path(tempfile.mkdtemp()) / "movies"
        (root / "Film (2000)").mkdir(parents=True)
        for bad in (root, root.parent):
            with self.assertRaises(RuntimeError):
                ds.free_local(bad, root)
        ds.free_local(root / "Film (2000)", root)
        self.assertTrue(root.exists())


if __name__ == "__main__":
    unittest.main()
