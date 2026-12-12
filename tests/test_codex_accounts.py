"""Codex roster, swap, and the auto-switch tick."""

from __future__ import annotations

import base64
import json
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import time

import pytest

from claude_swap.autoswitch import TickOutcome
from claude_swap.codex_accounts import (
    CodexAccountError,
    CodexBusy,
    CodexStore,
    identify,
)
from claude_swap.codex_auto import CodexAutoEngine, CodexEvent, Measurement, combine_outcomes
from claude_swap.codex_cli import _list, _login
from claude_swap.codex_ui import (
    codex_snapshots,
    omit_saved_codex_peers,
    switch_codex_slot,
)
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.settings import AutoSwitchSettings
from claude_swap.snapshot_source import SnapshotSource
from claude_swap.usage_store import UsageEntry


def _jwt(payload: dict) -> str:
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).decode().rstrip("=")
    return f"e30.{body}.sig"


_MINTED = [1_800_000_000]


def _auth(
    account_id: str,
    email: str,
    refresh: str,
    *,
    with_id: bool = True,
    user: str | None = None,
    minted: int | None = None,
    owner: str | None = None,
) -> dict:
    """A fake Codex auth.json. Each call is minted later than the last,
    the way successive refreshes are, unless ``minted`` pins it."""
    if minted is None:
        _MINTED[0] += 60
        minted = _MINTED[0]
    user_id = user if user is not None else f"user-{email}"
    auth_claims = {
        "chatgpt_account_id": account_id,
        "chatgpt_user_email": email,
    }
    if user_id:
        auth_claims["chatgpt_user_id"] = user_id
    tokens = {
        "id_token": _jwt({"email": email, "https://api.openai.com/auth": dict(auth_claims)}),
        "access_token": _jwt({
            "iat": minted,
            "exp": minted + 10 * 24 * 3600,
            "https://api.openai.com/auth": dict(auth_claims),
        }),
        "refresh_token": refresh,
    }
    if with_id:
        tokens["account_id"] = account_id
    if owner is not None:
        tokens["login_owner_id"] = owner
    stamp = datetime.fromtimestamp(minted, tz=timezone.utc)
    return {
        "auth_mode": "chatgpt",
        "tokens": tokens,
        "last_refresh": stamp.isoformat().replace("+00:00", ".123456789Z"),
    }


def _write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


def _store(tmp_path: Path) -> CodexStore:
    root = tmp_path / "roster"
    auth = tmp_path / "home" / "auth.json"
    return CodexStore(root, auth)


def _windows(five: float, seven: float = 1.0, reset: str | None = None) -> dict:
    weekly: dict = {"pct": seven}
    if reset is not None:
        weekly["resets_at"] = reset
    return {"five_hour": {"pct": five}, "seven_day": weekly}


def _measure(levels: dict[str, tuple[float, float]]):
    def measure(path, now):
        document = json.loads(Path(path).read_text())
        identity = identify(document)
        assert identity is not None
        five, seven = levels[identity.account_id]
        return Measurement(_windows(five, seven), identity.email, None)

    return measure


class Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _engine(store: CodexStore, measure, **settings):
    events: list[CodexEvent] = []
    engine = CodexAutoEngine(
        store,
        AutoSwitchSettings(**settings),
        events.append,
        clock=Clock(),
        live_users=lambda: 0,
        measure=measure,
    )
    return engine, events


def test_identify_reads_the_jwt_and_not_the_refresh_token():
    identity = identify(_auth("acct-9", "ada@example.com", "rt-secret", with_id=False))
    assert identity is not None
    assert identity.account_id == "acct-9"
    assert identity.email == "ada@example.com"
    assert "rt-secret" not in identity.account_id


def test_api_key_identity_is_a_fingerprint():
    identity = identify({"OPENAI_API_KEY": "sk-test-secret"})
    assert identity is not None
    assert identity.auth_mode == "api"
    assert identity.email == ""
    assert "sk-test-secret" not in identity.account_id


def test_add_saves_a_private_snapshot_without_putting_tokens_in_the_roster(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    slot = store.add_current()
    assert slot.number == 1
    assert slot.email == "a@example.com"
    saved = (store.root / "accounts" / "1" / "auth.json").read_text()
    assert "rt-a" in saved
    roster = (store.root / "sequence.json").read_text()
    assert "rt-a" not in roster
    assert "access_token" not in roster
    if sys.platform != "win32":
        assert stat.S_IMODE((store.root / "accounts" / "1" / "auth.json").stat().st_mode) == 0o600


def test_adding_the_same_account_updates_its_slot(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-old"))
    store.add_current()
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-new"))
    again = store.add_current()
    assert again.number == 1
    assert len(store.slots()) == 1
    assert "rt-new" in (store.root / "accounts" / "1" / "auth.json").read_text()


def test_switch_stashes_the_rotated_token_and_installs_the_other_account(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-old"))
    store.add_current()
    side = tmp_path / "b.json"
    _write(side, _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(side)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-rotated"))

    switched = store.switch_to("b@example.com", live_users=lambda: 0)

    assert switched.number == 2
    assert "rt-rotated" in (store.root / "accounts" / "1" / "auth.json").read_text()
    assert "rt-old" not in (store.root / "accounts" / "1" / "auth.json").read_text()
    live = store.auth_path.read_text()
    assert "rt-b" in live
    assert "rt-rotated" not in live
    assert store.current().number == 2


def test_switch_waits_only_while_a_live_home_refresh_may_be_in_flight(tmp_path):
    store = _store(tmp_path)
    now = int(time.time())
    # Access token expires in 3 minutes: Codex refreshes 5 minutes ahead.
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a",
                                  minted=now + 180 - 10 * 24 * 3600))
    store.add_current()
    side = tmp_path / "b.json"
    _write(side, _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(side)
    before = store.auth_path.read_bytes()

    with pytest.raises(CodexBusy, match="refresh"):
        store.switch_to("2", live_users=lambda: 1)
    assert store.auth_path.read_bytes() == before

    # Nobody on the live home: nothing can be refreshing it.
    store.switch_to("2", live_users=lambda: 0)
    assert "rt-b" in store.auth_path.read_text()


def test_switch_refuses_to_overwrite_an_unsaved_login(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(store.auth_path, _auth("acct-c", "c@example.com", "rt-c"))

    with pytest.raises(CodexAccountError, match="not saved"):
        store.switch_to("1", live_users=lambda: 0)

    assert "rt-c" in store.auth_path.read_text()


def test_remove_forgets_the_slot_and_leaves_the_live_file(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    store.remove("1")
    assert store.slots() == []
    assert store.auth_path.is_file()
    assert "rt-a" in store.auth_path.read_text()


def test_login_detaches_without_logout_and_saves_the_new_login(tmp_path, monkeypatch):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    new_auth = tmp_path / "new.json"
    _write(new_auth, _auth("acct-b", "b@example.com", "rt-b"))
    argv_file = tmp_path / "argv"
    script = tmp_path / "codex"
    script.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$@\" > \"$ARGV_FILE\"\n"
        "cp \"$NEW_AUTH\" \"$AUTH_OUT\"\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("ARGV_FILE", str(argv_file))
    monkeypatch.setenv("NEW_AUTH", str(new_auth))
    monkeypatch.setenv("AUTH_OUT", str(store.auth_path))
    monkeypatch.setattr(store, "live_users", lambda: 0)
    monkeypatch.setattr("claude_swap.codex_cli.find_codex", lambda: str(script))

    _login(store, ["--device-auth"])

    recorded = argv_file.read_text()
    assert "logout" not in recorded
    assert "login" in recorded
    assert "--device-auth" in recorded
    assert "rt-a" in (store.root / "accounts" / "1" / "auth.json").read_text()
    assert "rt-b" in store.auth_path.read_text()
    assert store.current().number == 2


def test_login_beside_a_running_codex_saves_a_slot_and_leaves_the_live_file(tmp_path, monkeypatch):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    live_before = store.auth_path.read_bytes()
    new_auth = tmp_path / "new.json"
    _write(new_auth, _auth("acct-b", "b@example.com", "rt-b"))
    argv_file = tmp_path / "argv"
    home_file = tmp_path / "codex-home.txt"
    script = tmp_path / "codex"
    script.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$@\" > \"$ARGV_FILE\"\n"
        "printf '%s\\n' \"$CODEX_HOME\" > \"$HOME_FILE\"\n"
        "if [ -n \"$OPENAI_API_KEY\" ]; then printf '%s\\n' leaked-api-key >> \"$ARGV_FILE\"; fi\n"
        "mkdir -p \"$CODEX_HOME\"\n"
        "cp \"$NEW_AUTH\" \"$CODEX_HOME/auth.json\"\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("ARGV_FILE", str(argv_file))
    monkeypatch.setenv("NEW_AUTH", str(new_auth))
    monkeypatch.setenv("HOME_FILE", str(home_file))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret")
    monkeypatch.setattr(store, "live_users", lambda: 1)
    monkeypatch.setattr("claude_swap.codex_cli.find_codex", lambda: str(script))

    _login(store, ["--device-auth"])

    recorded = argv_file.read_text()
    home = Path(home_file.read_text().strip())
    assert "logout" not in recorded
    assert "login" in recorded
    assert "--device-auth" in recorded
    assert "leaked-api-key" not in recorded
    assert "sk-test-secret" not in recorded
    assert home != store.auth_path.parent
    assert not home.exists()
    assert store.auth_path.read_bytes() == live_before
    assert store.current() is None
    slot = store.slots()[0]
    assert slot.number == 1
    assert slot.email == "b@example.com"
    saved = (store.root / "accounts" / "1" / "auth.json").read_text()
    assert "rt-b" in saved
    assert "rt-a" not in saved
    assert "rt-b" not in (store.root / "sequence.json").read_text()


def test_login_beside_a_running_codex_keeps_the_live_file_when_login_fails(tmp_path, monkeypatch):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    live_before = store.auth_path.read_bytes()
    home_file = tmp_path / "codex-home.txt"
    script = tmp_path / "codex"
    script.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$CODEX_HOME\" > \"$HOME_FILE\"\n"
        "exit 9\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("HOME_FILE", str(home_file))
    monkeypatch.setattr(store, "live_users", lambda: 1)
    monkeypatch.setattr("claude_swap.codex_cli.find_codex", lambda: str(script))

    with pytest.raises(CodexAccountError, match="left in place"):
        _login(store, [])

    home = Path(home_file.read_text().strip())
    assert not home.exists()
    assert store.auth_path.read_bytes() == live_before
    assert store.slots() == []


def test_login_will_not_delete_an_unsaved_login(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))

    with pytest.raises(CodexAccountError, match="not saved"):
        store.detach_live_for_login(live_users=lambda: 0)

    assert "rt-a" in store.auth_path.read_text()


def test_list_json_has_usage_and_no_tokens(tmp_path, capsys):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    slot = store.add_current()
    store.save_usage(slot.key, _windows(12, 40))

    _list(store, json_output=True)

    payload = json.loads(capsys.readouterr().out)
    assert payload["accounts"][0]["email"] == "a@example.com"
    assert payload["accounts"][0]["windowsPct"] == {"5h": 12.0, "7d": 40.0}
    assert payload["accounts"][0]["active"] is True
    assert "rt-a" not in json.dumps(payload)


def test_auto_is_silent_with_no_saved_accounts(tmp_path):
    store = _store(tmp_path)
    engine, events = _engine(store, _measure({}))
    assert engine.tick() is TickOutcome.NO_ACTION
    assert events == []


def test_auto_switches_when_the_active_window_crosses_the_threshold(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-old"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-rotated"))
    engine, events = _engine(
        store,
        _measure({"acct-a": (96, 10), "acct-b": (10, 4)}),
        threshold=90,
        hysteresis_pct=10,
    )

    assert engine.tick() is TickOutcome.SWITCHED

    assert "rt-rotated" in (store.root / "accounts" / "1" / "auth.json").read_text()
    assert "rt-b" in store.auth_path.read_text()
    assert events[-1].kind == "switch"
    assert events[-1].to_json()["provider"] == "codex"
    assert events[-1].to_json()["dryRun"] is False


def test_auto_stays_under_the_threshold(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    engine, events = _engine(
        store, _measure({"acct-a": (20, 5), "acct-b": (1, 1)}), threshold=90
    )

    assert engine.tick() is TickOutcome.NO_ACTION
    assert "rt-a" in store.auth_path.read_text()
    assert events[-1].kind == "no-switch"
    assert events[-1].fields["reason"] == "below-threshold"


def test_auto_switches_while_a_live_home_codex_runs(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    engine, events = _engine(
        store, _measure({"acct-a": (96, 10), "acct-b": (10, 4)}), threshold=90
    )
    engine._live_users = lambda: 2

    assert engine.tick() is TickOutcome.SWITCHED

    assert "rt-b" in store.auth_path.read_text()
    assert events[-1].kind == "switch"
    assert events[-1].fields["liveHomeProcesses"] == 2
    assert "restart them" in events[-1].line


def test_auto_defers_while_a_live_home_refresh_is_due(tmp_path):
    store = _store(tmp_path)
    now = int(time.time())
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a",
                                  minted=now - 10 * 24 * 3600))  # expires now
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    engine, events = _engine(
        store, _measure({"acct-a": (96, 10), "acct-b": (10, 4)}), threshold=90
    )
    engine._live_users = lambda: 1
    before = store.auth_path.read_bytes()

    assert engine.tick() is TickOutcome.BLOCKED

    assert store.auth_path.read_bytes() == before
    assert events[-1].fields["reason"] == "codex-busy"


def test_auto_dry_run_does_not_write(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    engine, events = _engine(
        store, _measure({"acct-a": (96, 10), "acct-b": (10, 4)}), threshold=90
    )
    engine.dry_run = True
    before = store.auth_path.read_bytes()

    assert engine.tick() is TickOutcome.SWITCHED

    assert store.auth_path.read_bytes() == before
    assert events[-1].fields["dryRun"] is True


def test_auto_will_not_clobber_an_unsaved_live_login(tmp_path):
    store = _store(tmp_path)
    _write(tmp_path / "a.json", _auth("acct-a", "a@example.com", "rt-a"))
    store.add_auth_file(tmp_path / "a.json")
    _write(store.auth_path, _auth("acct-c", "c@example.com", "rt-c"))
    engine, events = _engine(store, _measure({"acct-a": (1, 1)}), threshold=90)

    assert engine.tick() is TickOutcome.NO_ACTION

    assert "rt-c" in store.auth_path.read_text()
    assert events[-1].fields["reason"] == "unmanaged-active-account"


def test_auto_respects_cooldown_until_the_window_is_actually_spent(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    phase = {"high": "acct-a"}

    def measure(path, now):
        identity = identify(json.loads(Path(path).read_text()))
        assert identity is not None
        pct = 96.0 if identity.account_id == phase["high"] else 10.0
        return Measurement(_windows(pct, 5), identity.email, None)

    engine, events = _engine(store, measure, threshold=90, hysteresis_pct=10, cooldown_seconds=300)
    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-b" in store.auth_path.read_text()

    phase["high"] = "acct-b"
    events.clear()
    assert engine.tick() is TickOutcome.NO_ACTION
    assert events[-1].fields["reason"] == "cooldown"
    assert "rt-b" in store.auth_path.read_text()

    engine.clock.advance(301)
    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-a" in store.auth_path.read_text()


def test_a_spent_window_bypasses_cooldown(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    engine, _events = _engine(
        store, _measure({"acct-a": (100, 100), "acct-b": (10, 4)}),
        threshold=90, cooldown_seconds=300,
    )
    engine._record_switch(engine.clock())

    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-b" in store.auth_path.read_text()


def test_decay_treats_a_passed_reset_as_empty(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")

    def measure(path, now):
        spent = {"pct": 99.0, "resets_at": "2000-01-01T00:00:00Z"}
        return Measurement(
            {"five_hour": dict(spent), "seven_day": dict(spent)},
            "a@example.com",
            None,
        )

    engine, events = _engine(store, measure, threshold=90)
    assert engine.tick() is TickOutcome.NO_ACTION
    assert "rt-a" in store.auth_path.read_text()
    assert events[-1].fields["reason"] == "below-threshold"


def test_disabled_account_is_not_a_target(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    store.set_disabled("2", True)
    engine, _events = _engine(
        store, _measure({"acct-a": (96, 10), "acct-b": (1, 1)}), threshold=90
    )

    assert engine.tick() is TickOutcome.BLOCKED
    assert "rt-a" in store.auth_path.read_text()


def test_consume_first_moves_to_the_sooner_weekly_reset(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")

    def measure(path, now):
        identity = identify(json.loads(Path(path).read_text()))
        assert identity is not None
        reset = (
            "2099-01-08T00:00:00Z"
            if identity.account_id == "acct-a"
            else "2099-01-02T00:00:00Z"
        )
        return Measurement(_windows(10, 10, reset=reset), identity.email, None)

    engine, _events = _engine(
        store, measure, threshold=90, strategy="consume-first", hysteresis_pct=10
    )
    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-b" in store.auth_path.read_text()


def test_no_live_file_installs_the_account_with_the_most_room(tmp_path):
    store = _store(tmp_path)
    _write(tmp_path / "a.json", _auth("acct-a", "a@example.com", "rt-a"))
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "a.json")
    store.add_auth_file(tmp_path / "b.json")
    engine, _events = _engine(
        store, _measure({"acct-a": (80, 10), "acct-b": (5, 1)}), threshold=90
    )

    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-b" in store.auth_path.read_text()


def test_combine_outcomes_lets_a_codex_switch_win():
    assert combine_outcomes(TickOutcome.NO_ACTION, TickOutcome.SWITCHED) is TickOutcome.SWITCHED
    assert combine_outcomes(TickOutcome.BLOCKED, TickOutcome.ERROR) is TickOutcome.ERROR
    assert combine_outcomes(TickOutcome.NO_ACTION, TickOutcome.NO_ACTION) is TickOutcome.NO_ACTION
    assert combine_outcomes(TickOutcome.NO_ACTION, TickOutcome.BLOCKED) is TickOutcome.BLOCKED


def test_auto_once_exit_code_includes_a_codex_switch(temp_home):
    from claude_swap import cli

    class Claude:
        def __init__(self, *args, **kwargs):
            pass

        def tick(self):
            return TickOutcome.NO_ACTION

        def run_loop(self):
            return 0

        def stop(self):
            pass

        def set_companion_tick(self, *args, **kwargs):
            pass

    class Codex:
        def __init__(self, *args, **kwargs):
            pass

        def tick(self):
            return TickOutcome.SWITCHED

    with patch("claude_swap.autoswitch.AutoSwitchEngine", Claude), \
         patch("claude_swap.codex_auto.CodexAutoEngine", Codex), \
         patch("os.geteuid", return_value=1000, create=True), \
         patch.object(sys, "argv", ["cswap", "auto", "--once"]):
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
    assert excinfo.value.code == 0


def test_import_does_not_replace_the_live_login(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    _write(tmp_path / "other" / "auth.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "other" / "auth.json")
    assert "rt-a" in store.auth_path.read_text()
    assert len(store.slots()) == 2


def _row(number: str, email: str, *, kind: str, active: bool, org: str = "") -> AccountSnapshot:
    return AccountSnapshot(
        number=number,
        email=email,
        org_name=kind,
        org_uuid=org,
        is_active=active,
        kind=kind,
        switchable=True,
        usage=UsageEntry(),
    )


def test_codex_snapshots_list_saved_slots_and_mark_the_live_one(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    store.add_auth_file(_written(tmp_path / "b.json", "acct-b", "b@example.com", "rt-b"))
    calls = []

    def measure(path, now):
        calls.append(path)
        return Measurement(_windows(10, 20), None, None)

    rows = codex_snapshots(store, fetch=True, now=1_700_000_000, measure=measure)
    assert [row.number for row in rows] == ["c1", "c2"]
    assert rows[0].email == "a@example.com"
    assert rows[0].is_active is True
    assert rows[0].kind == "codex"
    assert rows[0].watched_only is False
    assert rows[1].email == "b@example.com"
    assert rows[1].is_active is False
    assert rows[0].usage.last_good["five_hour"]["pct"] == 10
    assert len(calls) == 2
    again = codex_snapshots(store, fetch=True, now=1_700_000_010, measure=measure)
    assert len(calls) == 2
    assert again[0].usage.last_good["five_hour"]["pct"] == 10
    shown = json.dumps([
        {"number": row.number, "email": row.email, "usage": row.usage.last_good}
        for row in again
    ])
    assert "rt-a" not in shown
    assert "rt-b" not in shown


def _written(path: Path, account: str, email: str, refresh: str) -> Path:
    _write(path, _auth(account, email, refresh))
    return path


def test_snapshot_source_appends_codex_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "live"))
    from claude_swap.codex_accounts import open_store

    store = open_store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()

    class Switcher:
        backup_dir = tmp_path

        def accounts_snapshot(self, fetch=None):
            return AccountsSnapshot(
                active_number="1",
                accounts=(_row("1", "claude@example.com", kind="oauth", active=True),),
                taken_at=10,
            )

    snap = SnapshotSource(Switcher()).take(store_only=True)
    assert [row.number for row in snap.accounts] == ["1", "c1"]
    assert snap.accounts[1].is_active is True
    assert "rt-a" not in snap.accounts[1].email


def test_saved_codex_rows_hide_the_duplicate_disk_row():
    managed = (_row("c1", "a@example.com", kind="codex", active=True, org="acct-a"),)
    peers = (
        _row("C", "a@example.com", kind="codex", active=False, org="acct-a"),
        _row("G", "g@example.com", kind="grok", active=False, org="grok-1"),
        _row("C2", "other@example.com", kind="codex", active=False, org="acct-z"),
    )
    kept = omit_saved_codex_peers(peers, managed)
    assert [row.number for row in kept] == ["G", "C2"]


def test_menu_title_stays_on_claude_when_codex_is_also_active():
    from claude_swap.menubar import _adapt_snapshot

    class Snap:
        accounts = (
            _row("1", "claude@example.com", kind="oauth", active=True),
            _row("c1", "a@example.com", kind="codex", active=True, org="acct-a"),
        )

    adapted = _adapt_snapshot(Snap())
    assert adapted["active_email"] == "claude@example.com"
    assert adapted["accounts"][1][0] == "c1"
    assert adapted["accounts"][1][2] is True


def test_switch_codex_slot_switches_beside_a_running_codex(tmp_path, monkeypatch):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    store.add_auth_file(_written(tmp_path / "b.json", "acct-b", "b@example.com", "rt-b"))
    monkeypatch.setattr(store, "live_users", lambda: 1)
    result = switch_codex_slot(store, 2)
    assert result["to"]["number"] == "c2"
    assert "rt-b" in store.auth_path.read_text()
