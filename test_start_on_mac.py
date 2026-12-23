from datetime import datetime, timezone

from tools import start_on_mac as som


def at(hour, day=22):
    return datetime(2026, 12, day, hour, 5, tzinfo=timezone.utc)


def test_starts_when_the_lid_is_open_or_the_mac_is_plugged_in():
    assert som.why_not(at(14), lid_open=True, plugged_in=False, last_start="2026-12-21") is None
    assert som.why_not(at(14), lid_open=False, plugged_in=True, last_start="2026-12-21") is None


def test_waits_for_the_morning_the_lid_and_the_next_day():
    assert som.why_not(at(8), lid_open=True, plugged_in=True, last_start="")
    assert som.why_not(at(14), lid_open=False, plugged_in=False, last_start="")
    assert som.why_not(at(14), lid_open=True, plugged_in=True, last_start="2026-12-22")


def test_lid_state_is_read_from_ioreg():
    assert not som.lid_is_open('  "AppleClamshellState" = Yes\n')
    assert som.lid_is_open('  "AppleClamshellState" = No\n')


def test_power_is_read_from_pmset():
    assert som.is_plugged_in("Now drawing from 'AC Power'\n -InternalBattery-0 100%; charged")
    assert not som.is_plugged_in("Now drawing from 'Battery Power'\n -InternalBattery-0 87%")
    assert not som.is_plugged_in("")


def test_githubs_schedule_never_uses_the_mac():
    # Dec 20 and 22 2026: a shut Mac on battery took scheduled jobs it could not finish.
    with open(".github/workflows/deal_finder.yml") as f:
        lines = f.read().splitlines()
    routing = [x for x in lines if x.strip().startswith(("runs-on:", "group:"))]
    assert len(routing) == 2
    for line in routing:
        assert "inputs.runner == 'mac'" in line and "vars.MAC_RUNNER != 'off'" in line
        assert "schedule" not in line


def test_a_failed_start_is_tried_again_and_a_good_one_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(som, "STAMP", str(tmp_path / "last_start"))
    monkeypatch.setattr(som, "_ioreg", lambda: '"AppleClamshellState" = No')
    monkeypatch.setattr(som, "_power", lambda: "")
    results, calls = [False, True], []
    monkeypatch.setattr(som, "_dispatch", lambda: calls.append(1) or results.pop(0))
    assert som.main(at(14)) == 1  # offline, say
    assert som.main(at(14)) == 0
    assert som.main(at(15)) == 0
    assert len(calls) == 2


def test_the_run_goes_to_the_mac_and_respects_an_existing_digest():
    assert "runner=mac" in som.COMMAND and "backup=true" in som.COMMAND
