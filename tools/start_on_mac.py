"""Start the day's Deal Finder on the Mac runner, the first time the Mac can finish it that day.

launchd (com.jacobelder.pointsoptimizer.start) runs this every 10 minutes. It is the only
thing that sends a run to the Mac by itself: GitHub can't tell whether the Mac is awake, and
jobs it scheduled there on Dec 20 and 22 2026 died. It starts a run at most once a UTC day,
with backup=true so a run stops if today's digest exists (tools/already_ran.py decides).

Shut and on battery is skipped: the Mac then wakes for seconds at a time, and a run begun
then dies when it sleeps again. Shut but plugged in is fine: the workflow's caffeinate keeps
it up (Dec 23 2026: a full 21-minute scan with the lid shut). Standard library only (Apple's Python 3.9).
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone

# After midnight UTC it is still the evening before in New York; wait for the morning.
START_HOUR_UTC = 9
STAMP = os.path.expanduser("~/actions-runner/_work/last_start")
COMMAND = ["/usr/local/bin/gh", "workflow", "run", "deal_finder.yml", "--repo", "JacobElder/PointsOptimizer",
           "--ref", "main", "-f", "backup=true", "-f", "runner=mac"]


def lid_is_open(ioreg: str) -> bool:
    return '"AppleClamshellState" = Yes' not in ioreg


def is_plugged_in(pmset: str) -> bool:
    return "'AC Power'" in pmset


def why_not(now: datetime, lid_open: bool, plugged_in: bool, last_start: str) -> str | None:
    if last_start == now.date().isoformat():
        return "already started today"
    if now.hour < START_HOUR_UTC:
        return "too early"
    if not (lid_open or plugged_in):
        return "lid closed, on battery"
    return None


def _ioreg() -> str:
    return subprocess.run(["/usr/sbin/ioreg", "-r", "-k", "AppleClamshellState", "-d", "1"],
                          capture_output=True, text=True, timeout=30).stdout


def _power() -> str:
    return subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=30).stdout


def _dispatch() -> bool:
    r = subprocess.run(COMMAND, capture_output=True, text=True, timeout=60)
    if r.returncode:
        print(f"Could not start the run: {r.stderr.strip()}")
    return r.returncode == 0


def main(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    try:
        with open(STAMP) as f:
            last = f.read().strip()
    except OSError:
        last = ""
    if why_not(now, lid_is_open(_ioreg()), is_plugged_in(_power()), last):
        return 0
    if not _dispatch():
        return 1  # tried again in 10 minutes
    with open(STAMP, "w") as f:
        f.write(now.date().isoformat())
    print(f"{now:%Y-%m-%d %H:%M} UTC: started the Deal Finder on the Mac.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
