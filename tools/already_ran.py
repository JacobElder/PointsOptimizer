"""Skip a scheduled or backup run when today's digest already exists.

One exception (Dec 22 2026): on the Mac runner, a digest that Google throttled in the cloud
is made again, once a day. Dec 20 and 21 the cloud run published first with 0 of 566 and 2 of
534 round trips priced, and the Mac, which Google doesn't throttle, then skipped.

The Mac records the day it starts a redo (REDO_STAMP) BEFORE scanning, so a redo cut short
by a closed lid isn't tried again: each costs ~340 of the 1,000 seats.aero calls a day.

Standard library only, and Python 3.9: it runs before the dependencies are installed.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone


def should_skip(digest: dict, today: str, on_mac: bool, last_redo: str) -> bool:
    if str(digest.get("generated_at", ""))[:10] != today:
        return False
    redo = (on_mac and digest.get("throttled") is True
            and digest.get("runner") != "self-hosted" and last_redo != today)
    return not redo


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def main(digest_path: str = "deal_digest.json", today: str = "") -> int:
    today = today or datetime.now(timezone.utc).date().isoformat()
    try:
        digest = json.loads(_read(digest_path))
    except ValueError:
        digest = {}
    stamp = os.environ.get("REDO_STAMP", "")
    # Without a stamp file nothing would hold it to once a day, so no redo.
    on_mac = os.environ.get("RUNNER_ENVIRONMENT") == "self-hosted" and bool(stamp)
    if should_skip(digest, today, on_mac, _read(stamp).strip() if stamp else ""):
        print(f"Today's digest already exists ({today}); nothing to do.")
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write("skip=true\n")
    elif str(digest.get("generated_at", ""))[:10] == today:
        with open(stamp, "w") as f:
            f.write(today)
        print("Today's digest was throttled by Google in the cloud; making it again on the Mac.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
