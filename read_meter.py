#!/usr/bin/env python3
"""Read live readings from a Benetech GM1356 sound level meter.

  python3 read_meter.py                 # stream ~2/sec until Ctrl-C
  python3 read_meter.py --once          # one reading
  python3 read_meter.py --csv live.csv  # also append timestamped CSV
  python3 read_meter.py --fast --dbc --range 2   # configure first
"""
import argparse
import signal
import sys
from datetime import datetime, timezone

from gm1356 import Meter


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="take one reading and exit")
    ap.add_argument("--interval", type=float, default=0.5, help="seconds between readings")
    ap.add_argument("--csv", metavar="PATH", help="append timestamped readings to this CSV")
    ap.add_argument("--fast", action="store_true", help="configure FAST time-weighting")
    ap.add_argument("--slow", action="store_true", help="configure SLOW time-weighting")
    ap.add_argument("--dbc", action="store_true", help="configure dBC (default dBA)")
    ap.add_argument("--range", type=int, choices=range(5), metavar="0-4",
                    help="0=30-130 1=30-80 2=50-100 3=60-110 4=80-130")
    args = ap.parse_args()

    meter = Meter()
    if args.fast or args.slow or args.dbc or args.range is not None:
        meter.configure(range_idx=args.range or 0, fast=not args.slow, dbc=args.dbc)

    fh = None
    if args.csv:
        import os
        new = not os.path.exists(args.csv)
        fh = open(args.csv, "a")
        if new:
            fh.write("timestamp_utc,db,weighting,speed,range,max_hold\n")

    stop = {"v": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(v=True))
    try:
        while not stop["v"]:
            r = meter.capture()
            ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            print(f"{ts}  {r.db:6.1f} {r.weighting}  {r.speed:>4}  range {r.range:>7}"
                  f"{'  MAX' if r.max_hold else ''}", flush=True)
            if fh:
                fh.write(f"{ts},{r.db},{r.weighting},{r.speed},{r.range},{int(r.max_hold)}\n")
                fh.flush()
            if args.once:
                break
            import time
            time.sleep(args.interval)
    finally:
        if fh:
            fh.close()
        meter.close()


if __name__ == "__main__":
    sys.exit(main())
