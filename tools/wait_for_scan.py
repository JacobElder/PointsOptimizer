"""Wait while another Deal Finder run is already scanning.

Scheduled runs go to the Mac runner and the others to GitHub's cloud runner, in two
concurrency groups, so the two can overlap: a Mac that wakes at 16:05 UTC starts the
morning's queued job while the 16:00 backup run is scanning in the cloud. Each job runs
this before its "Already ran today?" check: if another Deal Finder job started earlier
and is still running, wait for it (it will usually publish today's digest, and the check
then skips). A job still queued (the Mac asleep) doesn't count.

Needs gh, GH_TOKEN with actions: read, GITHUB_REPOSITORY, GITHUB_RUN_ID. Standard library
only: it runs before setup-python.
"""
from __future__ import annotations

import json
import os
import sys
import time
import subprocess

WORKFLOW = "deal_finder.yml"
MAX_WAIT_MIN = 35
POLL_S = 60


def _get(path: str) -> dict:
    # Through the gh CLI (on GitHub's runners and the Mac): Apple's system Python failed
    # certificate checks inside the Mac runner's service (Dec 18).
    out = subprocess.run(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"],
                         capture_output=True, text=True, timeout=60, check=True)
    return json.loads(out.stdout)


def blocking_jobs(my_run_id: int, my_started: str, jobs_by_run: dict[int, list[dict]]) -> list[dict]:
    """Jobs of OTHER runs that are running and started before this job (ISO times compare as
    strings). Ties go to the lower run id, so two jobs never wait for each other."""
    out = []
    for run_id, jobs in jobs_by_run.items():
        if run_id == my_run_id:
            continue
        for j in jobs:
            if j.get("status") != "in_progress" or not j.get("started_at"):
                continue
            if (j["started_at"], run_id) < (my_started, my_run_id):
                out.append(j)
    return out


def main() -> int:
    my_run = int(os.environ["GITHUB_RUN_ID"])
    mine = _get(f"actions/runs/{my_run}/jobs")["jobs"]
    my_started = min((j["started_at"] for j in mine if j.get("started_at")), default="9999")
    deadline = time.time() + MAX_WAIT_MIN * 60
    while True:
        runs = _get(f"actions/workflows/{WORKFLOW}/runs?status=in_progress&per_page=20")["workflow_runs"]
        jobs = {r["id"]: _get(f"actions/runs/{r['id']}/jobs")["jobs"] for r in runs if r["id"] != my_run}
        busy = blocking_jobs(my_run, my_started, jobs)
        if not busy:
            return 0
        if time.time() > deadline:
            print(f"::warning::Another Deal Finder job is still running after {MAX_WAIT_MIN} min; going ahead.")
            return 0
        print(f"Waiting: Deal Finder job on {busy[0].get('runner_name') or '?'} started "
              f"{busy[0]['started_at']} is still running.", flush=True)
        time.sleep(POLL_S)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # never block the run on this check
        print(f"::warning::Couldn't check for another running Deal Finder job ({e}); going ahead.")
        sys.exit(0)
