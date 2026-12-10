import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Records each call in RCLONE_LOG; a local folder stands in for the Drive path.
FAKE_RCLONE = """#!/usr/bin/env bash
echo "RCLONE_CONFIG=$RCLONE_CONFIG $*" >> "$RCLONE_LOG"
case "$1" in
  copy) cp "$2" "$FAKE_DRIVE/" ;;
  lsf) [ -z "${FAKE_LSF_FAILS:-}" ] || exit 3; ls "$FAKE_DRIVE" ;;
  deletefile) rm "$FAKE_DRIVE/${2##*/}" ;;
esac
"""


@unittest.skipUnless(shutil.which("sqlite3"), "needs sqlite3")
class BackupDriveCopyTest(unittest.TestCase):
    """backup_config.sh copies each archive to BACKUP_DRIVE_DEST and prunes it there."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(REPO / "scripts", self.root / "scripts")
        for name in ("docker-compose.yml", ".env.example"):
            shutil.copy(REPO / name, self.root / name)
        (self.root / "config/radarr").mkdir(parents=True)
        with sqlite3.connect(self.root / "config/radarr/radarr.db") as db:
            db.execute("create table t(x)")
        self.drive = self.root / "drive"
        self.drive.mkdir()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "rclone").write_text(FAKE_RCLONE)
        (bin_dir / "rclone").chmod(0o755)
        self.log = self.root / "rclone.log"
        self.env = {
            **{
                k: v
                for k, v in os.environ.items()
                if k not in ("CONFIG_ROOT", "BACKUP_DRIVE_DEST", "RCLONE_CONFIG")
            },
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RCLONE_LOG": str(self.log),
            "FAKE_DRIVE": str(self.drive),
        }

    def backup(self, *args, check=True, **env):
        return subprocess.run(
            ["bash", "scripts/backup_config.sh", *args],
            cwd=self.root,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=check,
        )

    def test_without_drive_dest_never_calls_rclone(self):
        self.backup()
        self.assertFalse(self.log.exists())
        self.assertEqual(len(list((self.root / "backups").glob("config-*.tar.gz"))), 1)

    def test_copies_and_prunes_on_drive(self):
        for old in ("config-20200101-000000.tar.gz", "config-20200102-000000.tar.gz"):
            (self.drive / old).write_text("old")
        self.backup("--keep", "2", BACKUP_DRIVE_DEST="gdrive:backups")
        local = sorted(p.name for p in (self.root / "backups").glob("config-*.tar.gz"))
        self.assertEqual(len(local), 1)
        self.assertEqual(
            sorted(p.name for p in self.drive.iterdir()),
            ["config-20200102-000000.tar.gz", local[0]],
        )
        log = self.log.read_text()
        self.assertRegex(log, r"RCLONE_CONFIG=\S*/config/uploader/rclone.conf ")
        self.assertIn(" deletefile gdrive:backups/config-20200101-000000.tar.gz\n", log)

    def test_without_rclone_still_writes_the_local_archive(self):
        no_rclone = self.root / "no-rclone"
        no_rclone.mkdir()
        for tool in ("docker", "sqlite3"):
            (no_rclone / tool).symlink_to(shutil.which(tool))
        run = self.backup(
            check=False, BACKUP_DRIVE_DEST="gdrive:b", PATH=f"{no_rclone}:/usr/bin:/bin"
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(len(list((self.root / "backups").glob("config-*.tar.gz"))), 1)

    def test_a_failed_drive_listing_fails_the_run(self):
        (self.drive / "config-20200101-000000.tar.gz").write_text("old")
        run = self.backup(
            "--keep", "1", check=False, BACKUP_DRIVE_DEST="gdrive:b", FAKE_LSF_FAILS="1"
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertTrue((self.drive / "config-20200101-000000.tar.gz").exists())


if __name__ == "__main__":
    unittest.main()
