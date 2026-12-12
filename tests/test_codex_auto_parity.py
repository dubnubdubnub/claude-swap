"""Codex auto-switch parity with Claude: threshold, hysteresis, disabled
slots, exit codes, and the shared settings in `cswap auto`."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap.autoswitch import TickOutcome
from claude_swap.codex_auto import combine_outcomes
from claude_swap.codex_cli import _list
from claude_swap.peer_usage import _load_codex
from tests.test_codex_accounts import _auth, _engine, _measure, _store, _write


def _two_slots(tmp_path: Path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    return store


# -- threshold 95 / hysteresis 10 (the owner's settings) ------------------


@pytest.mark.parametrize(
    "active, outcome",
    [(94.0, TickOutcome.NO_ACTION), (95.0, TickOutcome.SWITCHED)],
)
def test_threshold_is_inclusive_at_95(tmp_path, active, outcome):
    store = _two_slots(tmp_path)
    engine, _events = _engine(
        store,
        _measure({"acct-a": (active, 1), "acct-b": (10, 1)}),
        threshold=95,
        hysteresis_pct=10,
    )
    assert engine.tick() is outcome


def test_hysteresis_blocks_a_candidate_that_is_not_better_enough(tmp_path):
    # Active 96% (4% room). B at 90% has 10% room: under the threshold but
    # short of 4 + 10. Same as Claude: blocked, and not "all exhausted".
    store = _two_slots(tmp_path)
    engine, events = _engine(
        store,
        _measure({"acct-a": (96, 1), "acct-b": (90, 1)}),
        threshold=95,
        hysteresis_pct=10,
    )

    assert engine.tick() is TickOutcome.BLOCKED

    assert "rt-a" in store.auth_path.read_text()
    assert events[-1].kind == "no-switch"
    assert events[-1].fields["reason"] == "no-qualifying-candidate"


def test_hysteresis_margin_met_switches(tmp_path):
    store = _two_slots(tmp_path)
    engine, _events = _engine(
        store,
        _measure({"acct-a": (96, 1), "acct-b": (86, 1)}),
        threshold=95,
        hysteresis_pct=10,
    )
    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-b" in store.auth_path.read_text()


def test_at_limit_waives_hysteresis(tmp_path):
    store = _two_slots(tmp_path)
    engine, _events = _engine(
        store,
        _measure({"acct-a": (100, 1), "acct-b": (93, 1)}),
        threshold=95,
        hysteresis_pct=10,
    )
    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-b" in store.auth_path.read_text()


def test_every_candidate_spent_is_all_exhausted(tmp_path):
    store = _two_slots(tmp_path)
    engine, events = _engine(
        store,
        _measure({"acct-a": (100, 1), "acct-b": (100, 1)}),
        threshold=95,
        hysteresis_pct=10,
    )
    assert engine.tick() is TickOutcome.BLOCKED
    assert events[-1].kind == "all-exhausted"


# -- disabled slots --------------------------------------------------------


def test_a_disabled_live_slot_is_still_moved_off_at_the_threshold(tmp_path):
    # Claude parity: disabled keeps a slot from being chosen, it does not
    # pin the live login past its limit.
    store = _two_slots(tmp_path)
    store.set_disabled("1", True)
    engine, _events = _engine(
        store,
        _measure({"acct-a": (97, 1), "acct-b": (5, 1)}),
        threshold=95,
        hysteresis_pct=10,
    )

    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-b" in store.auth_path.read_text()


def test_a_disabled_live_slot_below_the_threshold_stays(tmp_path):
    store = _two_slots(tmp_path)
    store.set_disabled("1", True)
    engine, events = _engine(
        store,
        _measure({"acct-a": (40, 1), "acct-b": (5, 1)}),
        threshold=95,
    )
    assert engine.tick() is TickOutcome.NO_ACTION
    assert events[-1].fields["reason"] == "below-threshold"


def test_list_json_reports_disabled_and_active(tmp_path, capsys):
    store = _two_slots(tmp_path)
    store.set_disabled("2", True)

    _list(store, json_output=True)

    rows = {row["number"]: row for row in json.loads(capsys.readouterr().out)["accounts"]}
    assert rows[1]["active"] is True and rows[1]["disabled"] is False
    assert rows[2]["active"] is False and rows[2]["disabled"] is True


# -- exit codes and shared settings ---------------------------------------


def test_an_error_on_either_side_is_not_hidden_by_a_switch():
    assert combine_outcomes(TickOutcome.ERROR, TickOutcome.SWITCHED) is TickOutcome.ERROR
    assert combine_outcomes(TickOutcome.SWITCHED, TickOutcome.ERROR) is TickOutcome.ERROR


def test_auto_loop_gives_codex_the_same_settings_and_a_companion_tick(temp_home):
    from claude_swap import cli

    seen: dict = {}

    class Claude:
        def __init__(self, switcher, settings, *args, **kwargs):
            seen["claude"] = settings

        def set_companion_tick(self, tick, *, shorten_sleep=None):
            seen["tick"] = tick
            seen["shorten"] = shorten_sleep

        def run_loop(self):
            return 0

        def stop(self):
            pass

    class Codex:
        def __init__(self, store, settings, *args, **kwargs):
            seen["codex"] = settings
            self.store = store

        def tick(self):
            return TickOutcome.NO_ACTION

    with patch("claude_swap.autoswitch.AutoSwitchEngine", Claude), \
         patch("claude_swap.codex_auto.CodexAutoEngine", Codex), \
         patch("os.geteuid", return_value=1000, create=True), \
         patch("signal.signal"), \
         patch.object(sys, "argv", ["cswap", "auto", "--threshold", "95"]):
        with pytest.raises(SystemExit) as excinfo:
            cli.main()

    assert excinfo.value.code == 0
    assert seen["claude"] is seen["codex"]
    assert seen["codex"].threshold == 95
    assert seen["tick"].__self__.__class__ is Codex
    # No saved Codex slots: Claude's cadence is left alone.
    assert seen["shorten"]() is False


# -- usage read for legacy auth files --------------------------------------


def test_codex_usage_reads_a_legacy_auth_file_without_auth_mode(tmp_path, monkeypatch):
    document = _auth("acct-a", "a@example.com", "rt-a")
    del document["auth_mode"]
    document["OPENAI_API_KEY"] = None
    path = tmp_path / "auth.json"
    _write(path, document)
    calls = []

    def fake_get(url, headers):
        calls.append(url)
        return 200, {
            "email": "a@example.com",
            "rate_limit": {
                "primary_window": {"used_percent": 42, "limit_window_seconds": 18000},
            },
        }

    monkeypatch.setattr("claude_swap.peer_usage._get_json", fake_get)
    # Pin "now" inside the fake token's lifetime.
    rows = _load_codex(path, 1_800_000_100.0, {})

    assert len(calls) == 1
    assert rows[0].usage.last_good["five_hour"]["pct"] == 42.0
