#!/usr/bin/env python3
"""
momo_archive.py — Move old momo bot log rows out of the live logs so scoring
(momo_score.py, kalbot_status.py, momo_chart.py) only sees recent ones.

Rows in momo_signals.csv / momo_trades.csv with time_local BEFORE the cutoff
are appended to momo_signals_archive.csv / momo_trades_archive.csv and removed
from the live file. Nothing is deleted outright: the archive keeps them.

  python3 momo_archive.py                          # preview: cutoff = today 00:00
  python3 momo_archive.py --since "2026-11-08 09:30" # preview a custom cutoff
  python3 momo_archive.py --yes                    # actually move the rows

Safe while the bot runs: each file is rewritten via temp file + atomic rename.
"""
from __future__ import annotations

import argparse
import csv
import os
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = ["momo_signals.csv", "momo_trades.csv"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", help='keep rows at/after this local time, "YYYY-MM-DD HH:MM" (default: today 00:00)')
    ap.add_argument("--yes", action="store_true", help="move the rows (otherwise just preview)")
    a = ap.parse_args()
    cutoff = a.since or datetime.now().strftime("%Y-%m-%d 00:00")
    cutoff = datetime.strptime(cutoff, "%Y-%m-%d %H:%M").strftime("%Y-%m-%d %H:%M:%S")
    print(f"Cutoff: keep rows at/after {cutoff} (server local time)")

    for name in FILES:
        path = HERE / name
        if not path.exists():
            print(f"  {name}: not found, skipping")
            continue
        with path.open(newline="") as fh:
            reader = csv.DictReader(fh)
            fields = reader.fieldnames or []
            rows = list(reader)
        old = [r for r in rows if r.get("time_local", "") < cutoff]
        keep = [r for r in rows if r.get("time_local", "") >= cutoff]
        print(f"  {name}: {len(rows)} rows -> archive {len(old)}, keep {len(keep)}")
        if not a.yes or not old:
            continue

        arch = HERE / name.replace(".csv", "_archive.csv")
        new_arch = not arch.exists()
        with arch.open("a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            if new_arch:
                w.writeheader()
            w.writerows(old)

        tmp = path.with_suffix(".tmp")
        with tmp.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(keep)
        os.replace(tmp, path)
        print(f"    moved to {arch.name}")

    if not a.yes:
        print("\nPreview only. Re-run with --yes to move the rows.")


if __name__ == "__main__":
    main()
