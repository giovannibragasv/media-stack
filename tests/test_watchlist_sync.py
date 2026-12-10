import csv
import dataclasses
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import import_letterboxd_to_radarr as importer
import watchlist_sync as ws

from tests.test_import_letterboxd_to_radarr import FakeRadarr, lookup_result


class WatchlistSyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "watchlists"
        self.dir.mkdir()
        self.state = Path(tmp.name) / "config" / "imported.json"
        self.state.parent.mkdir()
        self.fake = FakeRadarr(lookups={"Mirror 1975": lookup_result(1, "Mirror", 1975)})

    def drop(self, name, rows):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["Date", "Name", "Year", "Letterboxd URI"])
            w.writeheader()
            for title, year in rows:
                w.writerow({"Date": "", "Name": title, "Year": year, "Letterboxd URI": ""})

    def sync(self, dry_run=False):
        cfg = dataclasses.replace(
            importer.config_from_env(dry_run),
            radarr_url="http://radarr.test",
            api_key="test",
            quality_profile_id=1,
            sleep=0,
        )
        radarr = importer.Radarr(cfg.radarr_url, cfg.api_key, sleep=0, session=self.fake)
        with self.assertLogs(level="INFO"):
            return ws.sync_once(self.dir, self.state, cfg, radarr)

    def added(self):
        return [w for w in self.fake.writes if w[:2] == ("POST", "/movie")]

    def test_preview_adds_nothing_and_remembers_nothing(self):
        self.drop("WL_26_12/watchlist.csv", [("Mirror", "1975")])
        self.assertTrue(self.sync(dry_run=True))
        self.assertEqual(self.added(), [])
        self.assertFalse(self.state.exists())

    def test_apply_imports_a_new_export_once(self):
        self.drop("WL_26_12/watchlist.csv", [("Mirror", "1975")])
        self.assertTrue(self.sync())
        self.assertEqual(len(self.added()), 1)
        self.assertFalse(self.sync())
        self.assertEqual(len(self.added()), 1)

    def test_only_the_newest_export_counts(self):
        self.fake.lookups["Stalker 1979"] = lookup_result(2, "Stalker", 1979)
        self.drop("old/watchlist.csv", [("Stalker", "1979")])
        self.drop("new/watchlist.csv", [("Mirror", "1975")])
        os.utime(self.dir / "old/watchlist.csv", (1, 1))
        self.sync()
        self.assertEqual([w[2]["title"] for w in self.added()], ["Mirror"])

    def test_other_csvs_of_the_export_are_never_imported(self):
        for name in ("watched.csv", "ratings.csv", "WL/watchlist.unmatched.csv"):
            self.drop(name, [("Mirror", "1975")])
        self.assertFalse(self.sync())
        self.assertEqual(self.added(), [])

    def test_unreadable_state_means_import_again(self):
        self.drop("watchlist.csv", [("Mirror", "1975")])
        self.state.write_text("{trunc")
        self.assertTrue(self.sync())
        self.assertEqual(json.loads(self.state.read_text()).keys(), {"imported"})

    def test_unmatched_rows_are_kept_per_export(self):
        self.drop("watchlist.csv", [("Nowhere", "1900")])
        self.sync()
        self.assertEqual(len(list((self.state.parent / "unmatched").iterdir())), 1)

    def test_a_failed_lookup_is_retried_next_pass(self):
        self.drop("watchlist.csv", [("Mirror", "1975")])
        with mock.patch.object(
            importer.Radarr, "lookup", side_effect=importer.requests.ConnectionError
        ):
            self.assertFalse(self.sync())
        self.assertFalse(self.state.exists())
        self.assertTrue(self.sync())
        self.assertEqual(len(self.added()), 1)

    def test_a_damaged_export_is_skipped_not_fatal(self):
        (self.dir / "watchlist.csv").write_bytes(b"Name,Year\n\xff\xfe,1975\n")
        self.assertFalse(self.sync())
        self.assertEqual((self.added(), self.state.exists()), ([], False))

    def test_dry_run_flag_beats_apply(self):
        env = {"WATCHLIST_SYNC": "apply", "RADARR_API_KEY": "k", "WATCHLIST_DIR": str(self.dir)}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(sys, "argv", ["watchlist_sync.py", "--dry-run"]),
            mock.patch.object(ws, "sync_once") as sync_once,
        ):
            ws.main()
        self.assertTrue(sync_once.call_args.args[2].dry_run)


if __name__ == "__main__":
    unittest.main()
