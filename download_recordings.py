#!/usr/bin/env python3
"""Download the onboard RECORDED logs from a Benetech GM1356 over USB-HID.

  python3 download_recordings.py                 # -> recordings.csv
  python3 download_recordings.py --csv out.csv

The GM1356 stores logged measurements ("REC" mode) in onboard memory. This pulls
them off over USB and writes one CSV row per sample. Read-only: it cannot erase
anything (erase is a front-panel CLR hold only).
"""
import argparse
import csv
import statistics
import sys

from gm1356 import Meter


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default="recordings.csv", help="output CSV path (default recordings.csv)")
    args = ap.parse_args()

    meter = Meter()
    try:
        print("requesting import and pulling stream...", flush=True)
        recordings = meter.download()
    finally:
        meter.close()

    total = sum(len(r.samples) for r in recordings)
    print(f"\ndownloaded {len(recordings)} recording(s), {total} samples", flush=True)

    with open(args.csv, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["recording", "timestamp", "db", "weighting", "range"])
        for ri, rec in enumerate(recordings):
            for ts, db in rec.rows():
                w.writerow([ri, ts.strftime("%Y-%m-%d %H:%M:%S"), f"{db:.2f}", rec.weighting, rec.range])

    for ri, rec in enumerate(recordings):
        n = len(rec.samples)
        if not n:
            continue
        end = list(rec.rows())[-1][0]
        print(f"  recording {ri}: {n} samples @ {rec.interval_s}s  {rec.weighting} {rec.range}dB\n"
              f"     {rec.start:%Y-%m-%d %H:%M:%S} -> {end:%Y-%m-%d %H:%M:%S}\n"
              f"     min {min(rec.samples):.1f}  mean {statistics.mean(rec.samples):.1f}  "
              f"max {max(rec.samples):.1f} dB", flush=True)
    print(f"\nwrote {total} rows -> {args.csv}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
