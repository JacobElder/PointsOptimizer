from tools.wait_for_scan import blocking_jobs


def job(status, started):
    return {"status": status, "started_at": started}


def test_waits_for_an_earlier_running_job():
    jobs = {100: [job("in_progress", "2026-12-18T16:01:00Z")]}
    assert len(blocking_jobs(200, "2026-12-18T16:05:00Z", jobs)) == 1


def test_ignores_a_job_still_queued_on_a_sleeping_mac():
    jobs = {100: [job("queued", None)]}
    assert blocking_jobs(200, "2026-12-18T16:05:00Z", jobs) == []


def test_later_job_does_not_block_an_earlier_one():
    # Mac run (lower id) started first; the cloud run that started after it must not block it.
    jobs = {300: [job("in_progress", "2026-12-18T16:06:00Z")]}
    assert blocking_jobs(100, "2026-12-18T16:05:00Z", jobs) == []


def test_two_jobs_never_wait_for_each_other():
    t = "2026-12-18T16:05:00Z"
    a = blocking_jobs(100, t, {200: [job("in_progress", t)]})
    b = blocking_jobs(200, t, {100: [job("in_progress", t)]})
    assert (len(a), len(b)) == (0, 1)


def test_own_run_is_ignored():
    assert blocking_jobs(100, "2026-12-18T16:05:00Z", {100: [job("in_progress", "2026-12-18T16:00:00Z")]}) == []
