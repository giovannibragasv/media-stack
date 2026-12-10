#!/usr/bin/env python3
"""
Import the newest Letterboxd watchlist export dropped in a folder.

Drop the export's `watchlist.csv` anywhere under WATCHLIST_DIR (default
/app/watchlists, i.e. the repo's scripts/watchlists/). Each export is the whole
watchlist, so each pass looks only at the newest one: if its content changed
since the last import, the Letterboxd importer runs on it and new movies reach
Radarr tagged `src-letterboxd` + `wl-YYYY-MM`. The export's other CSVs (diary,
ratings, watched…) are ignored.

It only reports what it would add until WATCHLIST_SYNC=apply, or with --dry-run.

Usage:
    python watchlist_sync.py --dry-run     # one pass, only show what it would add
    python watchlist_sync.py               # one pass
    python watchlist_sync.py --every 86400 # keep doing it
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import time
from pathlib import Path

import import_letterboxd_to_radarr as importer
import requests

log = logging.getLogger("watchlist_sync")


def newest_export(folder: Path) -> Path | None:
    """The most recent watchlist CSV under folder."""
    # The importer run by hand writes <csv>.unmatched.csv next to the export it read.
    found = [
        p
        for p in folder.rglob("*.csv")
        if "watchlist" in p.name.lower() and not p.name.endswith(".unmatched.csv")
    ]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


def last_imported(state_file: Path) -> str | None:
    try:
        return json.loads(state_file.read_text())["imported"]
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError):
        log.warning("%s is unreadable; treating every export as new", state_file)
        return None


def remember(state_file: Path, digest: str) -> None:
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps({"imported": digest}))
    os.replace(tmp, state_file)  # atomic: a crash never leaves half a file


def sync_once(
    folder: Path, state_file: Path, cfg: importer.Config, radarr: importer.Radarr
) -> bool:
    """Import the newest export if it changed. True if it ran (or would, in a dry run)."""
    export = newest_export(folder)
    if export is None:
        log.info("No watchlist export in %s", folder)
        return False
    digest = hashlib.sha256(export.read_bytes()).hexdigest()
    if digest == last_imported(state_file):
        log.info("%s was already imported", export)
        return False
    log.info("%s %s", "Previewing" if cfg.dry_run else "Importing", export)
    unmatched = state_file.parent / "unmatched" / f"{digest[:12]}.unmatched.csv"
    unmatched.parent.mkdir(parents=True, exist_ok=True)
    try:
        importer.read_watchlist(str(export))
    except (ValueError, csv.Error) as e:  # a damaged export mustn't crash-loop the container
        log.error("Can't read %s, retrying each pass until a new export: %s", export, e)
        return False
    if importer.run(cfg, radarr, str(export), str(unmatched)) != 0:
        return False  # Radarr unreachable or a lookup failed; retried next pass
    if not cfg.dry_run:
        remember(state_file, digest)
    return True


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--dry-run", action="store_true", help="only show what would be added")
    p.add_argument("--every", type=int, metavar="SECONDS", help="repeat forever with this pause")
    args = p.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    applying = os.environ.get("WATCHLIST_SYNC") == "apply" and not args.dry_run
    cfg = importer.config_from_env(dry_run=not applying)
    if not cfg.api_key:
        raise SystemExit("RADARR_API_KEY is not set")
    radarr = importer.Radarr(cfg.radarr_url, cfg.api_key, sleep=cfg.sleep)
    folder = Path(os.environ.get("WATCHLIST_DIR") or "/app/watchlists")
    state = Path(os.environ.get("WATCHLIST_STATE") or "/config/watchlists-imported.json")
    while True:
        try:
            sync_once(folder, state, cfg, radarr)
        except (OSError, requests.RequestException) as e:
            log.error("Pass failed, will retry: %s", e)
        if not args.every:
            break
        time.sleep(args.every)


if __name__ == "__main__":
    main()
