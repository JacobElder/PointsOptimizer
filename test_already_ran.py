import json

from tools.already_ran import main, should_skip

TODAY = "2026-12-22"


def digest(day=TODAY, throttled=True, runner="github-hosted"):
    return {"generated_at": f"{day}T16:02:07Z", "throttled": throttled, "runner": runner}


def test_runs_when_there_is_no_digest_today():
    assert not should_skip(digest(day="2026-12-21"), TODAY, on_mac=False, last_redo="")
    assert not should_skip({}, TODAY, on_mac=True, last_redo="")


def test_mac_redoes_a_throttled_cloud_digest():
    # Dec 20 and 21 2026: the cloud priced 0 of 566 and 2 of 534 round trips, and the Mac skipped.
    assert not should_skip(digest(), TODAY, on_mac=True, last_redo="2026-12-21")


def test_mac_redoes_at_most_once_a_day_even_if_the_redo_died():
    assert should_skip(digest(), TODAY, on_mac=True, last_redo=TODAY)


def test_skips_a_healthy_digest_the_macs_own_and_one_without_the_field():
    assert should_skip(digest(throttled=False), TODAY, on_mac=True, last_redo="")
    assert should_skip(digest(runner="self-hosted"), TODAY, on_mac=True, last_redo="")
    assert should_skip({"generated_at": f"{TODAY}T16:02:07Z"}, TODAY, on_mac=True, last_redo="")


def test_cloud_never_redoes():
    assert should_skip(digest(), TODAY, on_mac=False, last_redo="")


def test_main_stamps_the_redo_so_the_second_slot_skips(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("REDO_STAMP", str(tmp_path / "last_redo"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    path = tmp_path / "digest.json"
    path.write_text(json.dumps(digest()))
    main(str(path), TODAY)
    assert not (tmp_path / "out").exists()  # went ahead
    main(str(path), TODAY)
    assert (tmp_path / "out").read_text() == "skip=true\n"


def test_main_runs_when_the_digest_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    main(str(tmp_path / "missing.json"), TODAY)
    assert not (tmp_path / "out").exists()
