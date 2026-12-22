from datetime import datetime, timezone

from tools import start_on_mac as som


def at(hour, day=22):
    return datetime(2026, 12, day, hour, 5, tzinfo=timezone.utc)


def test_starts_once_when_the_lid_is_open():
    assert som.why_not(at(14), lid_open=True, last_start="2026-12-21") is None


def test_waits_for_the_morning_the_lid_and_the_next_day():
    assert som.why_not(at(8), lid_open=True, last_start="")
    assert som.why_not(at(14), lid_open=False, last_start="")
    assert som.why_not(at(14), lid_open=True, last_start="2026-12-22")


def test_lid_state_is_read_from_ioreg():
    assert not som.lid_is_open('  "AppleClamshellState" = Yes\n')
    assert som.lid_is_open('  "AppleClamshellState" = No\n')


def test_a_failed_start_is_tried_again_and_a_good_one_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(som, "STAMP", str(tmp_path / "last_start"))
    monkeypatch.setattr(som, "_ioreg", lambda: '"AppleClamshellState" = No')
    results, calls = [False, True], []
    monkeypatch.setattr(som, "_dispatch", lambda: calls.append(1) or results.pop(0))
    assert som.main(at(14)) == 1  # offline, say
    assert som.main(at(14)) == 0
    assert som.main(at(15)) == 0
    assert len(calls) == 2


def test_the_run_goes_to_the_mac_and_respects_an_existing_digest():
    assert "runner=mac" in som.COMMAND and "backup=true" in som.COMMAND
