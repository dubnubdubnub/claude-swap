"""Codex switching beside running Codex processes, slot identity, freshness.

Every file here is fake: a tmp roster and a tmp live CODEX_HOME.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_swap.autoswitch import TickOutcome
from claude_swap.codex_accounts import (
    CodexAccountError,
    CodexBusy,
    CodexStaleCredential,
    CodexStore,
    _env_from_procargs,
    _list_codex_processes,
    _read_process_env,
    compare_freshness,
    identify,
    scan_codex_processes,
)
from claude_swap.codex_auto import CodexAutoEngine, CodexEvent, Measurement
from claude_swap.settings import AutoSwitchSettings

from tests.test_codex_accounts import _auth, _measure, _store, _windows, _write


def _two_slots(tmp_path: Path) -> CodexStore:
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a1", owner="login-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b1", owner="login-b"))
    store.add_auth_file(tmp_path / "b.json")
    return store


def _slot_text(store: CodexStore, number: int) -> str:
    return (store.root / "accounts" / str(number) / "auth.json").read_text()


# -- process filter ----------------------------------------------------------


def test_process_filter_separates_live_home_private_home_and_unknown(tmp_path):
    home = tmp_path / "user"
    live = home / ".codex"
    live.mkdir(parents=True)
    linked = tmp_path / "linked-codex"
    linked.symlink_to(live)
    private = tmp_path / "bench" / "state"
    private.mkdir(parents=True)
    envs = {
        101: {"HOME": str(home)},                         # app-server daemon, default home
        102: {"HOME": str(home), "CODEX_HOME": str(private)},  # benchmark client
        103: {"CODEX_HOME": str(linked)},                  # live home via a symlink
        104: None,                                         # env unreadable
        105: {"CODEX_HOME": "relative/home"},              # cannot resolve
    }
    scan = scan_codex_processes(
        live,
        list_processes=lambda: [(pid, "codex") for pid in envs],
        read_env=envs.get,
    )
    by_pid = {proc.pid: proc.uses_live for proc in scan.processes}
    assert by_pid == {101: True, 102: False, 103: True, 104: True, 105: True}
    assert scan.live_users == 4
    assert scan.private == 1


def test_only_private_homes_means_no_live_users(tmp_path):
    live = tmp_path / ".codex"
    live.mkdir()
    scan = scan_codex_processes(
        live,
        list_processes=lambda: [(7, "codex"), (8, "codex")],
        read_env=lambda pid: {"CODEX_HOME": str(tmp_path / f"bench-{pid}")},
    )
    assert scan.live_users == 0


def test_unreadable_process_list_counts_as_a_live_user(tmp_path):
    scan = scan_codex_processes(tmp_path, list_processes=lambda: None)
    assert scan.unknown is True
    assert scan.live_users == 1


def test_procargs_parser_keeps_only_codex_home_and_home():
    argv = [b"/opt/codex", b"app-server", b"--listen"]
    env = [b"OPENAI_API_KEY=sk-secret", b"CODEX_HOME=/x/y", b"HOME=/Users/u", b"PATH=/bin"]
    blob = (
        len(argv).to_bytes(4, sys.byteorder)
        + b"/opt/codex\0\0\0\0"
        + b"\0".join(argv) + b"\0"
        + b"\0".join(env) + b"\0\0"
    )
    assert _env_from_procargs(blob) == {"CODEX_HOME": "/x/y", "HOME": "/Users/u"}


@pytest.mark.skipif(
    not (sys.platform == "darwin" or sys.platform.startswith("linux")),
    reason="reads another process's environment",
)
def test_real_process_environment_is_read(tmp_path):
    private = tmp_path / "private-home"
    private.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "CODEX_HOME": str(private),
           "OPENAI_API_KEY": "sk-not-returned"}
    # This Python, not /bin/sleep: macOS hides a platform binary's environment.
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env)
    try:
        deadline = time.time() + 5
        seen = None
        while time.time() < deadline:
            seen = _read_process_env(proc.pid)
            if seen:
                break
            time.sleep(0.05)
        assert seen == {"HOME": str(tmp_path), "CODEX_HOME": str(private)}
        listed = lambda: [(proc.pid, "codex")]  # noqa: E731
        mine = scan_codex_processes(tmp_path / ".codex", list_processes=listed).processes
        assert mine[0].uses_live is False
        mine = scan_codex_processes(private, list_processes=listed).processes
        assert mine[0].uses_live is True
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="ps")
def test_process_list_finds_this_users_codex_by_name(tmp_path):
    binary = tmp_path / "bin" / "codex"
    binary.parent.mkdir()
    binary.symlink_to(shutil.which("sleep"))  # a copy would be killed on macOS
    proc = subprocess.Popen([str(binary), "30"])
    try:
        deadline = time.time() + 5
        listed: list = []
        while time.time() < deadline:
            listed = _list_codex_processes() or []
            if any(pid == proc.pid for pid, _ in listed):
                break
            time.sleep(0.05)
        assert any(pid == proc.pid for pid, _ in listed)
    finally:
        proc.kill()
        proc.wait()


# -- switching beside a running Codex, and reconciliation --------------------


def test_switch_with_a_live_home_process_then_reconcile_a_write_back(tmp_path):
    store = _two_slots(tmp_path)

    store.switch_to("2", live_users=lambda: 1)
    assert "rt-b1" in store.auth_path.read_text()

    # An old Codex that writes back unconditionally refreshes account A and
    # puts it over the new login (same login, newer tokens).
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a2", owner="login-a"))

    result = store.reconcile()

    assert result.action == "reapplied"
    assert result.captured.number == 1 and result.selected.number == 2
    assert "rt-a2" in _slot_text(store, 1)  # the fresh refresh token is kept
    assert "rt-b1" in store.auth_path.read_text()  # selected login is back
    assert store.reconcile().action == "in-sync"


def test_reconcile_never_saves_an_older_write_back_over_the_slot(tmp_path):
    store = _two_slots(tmp_path)
    stale = _auth("acct-a", "a@example.com", "rt-a0", owner="login-a", minted=1_000_000_000)
    store.switch_to("2", live_users=lambda: 0)
    _write(store.auth_path, stale)

    result = store.reconcile()

    assert result.action == "reapplied"
    assert result.capture == "kept-saved"
    assert "rt-a1" in _slot_text(store, 1)
    assert "rt-a0" not in _slot_text(store, 1)
    assert "rt-b1" in store.auth_path.read_text()


def test_a_fresh_login_as_the_previous_account_is_adopted_not_undone(tmp_path):
    store = _two_slots(tmp_path)
    store.switch_to("2", live_users=lambda: 0)
    # `codex login` as A: a new login_owner_id.
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a9", owner="login-a-new"))

    result = store.reconcile()

    assert result.action == "adopted"
    assert "rt-a9" in store.auth_path.read_text()
    assert "rt-a9" in _slot_text(store, 1)
    assert store.reconcile().action == "in-sync"


def test_auto_tick_reconciles_before_deciding(tmp_path):
    store = _two_slots(tmp_path)
    store.switch_to("2", live_users=lambda: 1)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a2", owner="login-a"))
    events: list[CodexEvent] = []
    engine = CodexAutoEngine(
        store,
        AutoSwitchSettings(threshold=90),
        events.append,
        live_users=lambda: 1,
        measure=_measure({"acct-a": (10, 1), "acct-b": (10, 1)}),
    )

    assert engine.tick() is TickOutcome.NO_ACTION

    kinds = [event.kind for event in events]
    assert "reconciled" in kinds
    assert "rt-a2" in _slot_text(store, 1)
    assert "rt-b1" in store.auth_path.read_text()
    shown = json.dumps([event.to_json() for event in events])
    assert "rt-a2" not in shown and "rt-b1" not in shown


def test_switch_waits_for_codex_commit_lock(tmp_path, monkeypatch):
    import fcntl

    store = _two_slots(tmp_path)
    monkeypatch.setattr("claude_swap.codex_accounts._CODEX_LOCK_TIMEOUT_S", 0.2)
    before = store.auth_path.read_bytes()
    fd = os.open(str(store.live_home / "auth.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(CodexBusy, match="auth.lock"):
            store.switch_to("2", live_users=lambda: 0)
    finally:
        os.close(fd)
    assert store.auth_path.read_bytes() == before
    store.switch_to("2", live_users=lambda: 0)
    assert "rt-b1" in store.auth_path.read_text()


# -- slot identity -----------------------------------------------------------


def test_two_users_in_one_workspace_get_two_slots(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("team-1", "ann@example.com", "rt-ann", user="user-ann"))
    store.add_current()
    _write(tmp_path / "bob.json", _auth("team-1", "bob@example.com", "rt-bob", user="user-bob"))
    store.add_auth_file(tmp_path / "bob.json")

    slots = store.slots()
    assert [s.number for s in slots] == [1, 2]
    assert slots[0].account_id == slots[1].account_id == "team-1"
    assert "rt-ann" in _slot_text(store, 1)
    assert "rt-bob" in _slot_text(store, 2)
    assert store.current().number == 1

    store.switch_to("2", live_users=lambda: 0)
    assert store.current().number == 2
    assert "rt-ann" in _slot_text(store, 1)
    roster = (store.root / "sequence.json").read_text()
    assert "rt-" not in roster


def test_v1_roster_migrates_without_losing_slots_or_usage(tmp_path):
    store = _store(tmp_path)
    accounts = store.root / "accounts"
    _write(accounts / "1" / "auth.json", _auth("team-1", "ann@example.com", "rt-ann", user="user-ann"))
    _write(accounts / "2" / "auth.json", _auth("acct-x", "x@example.com", "rt-x", user="user-x"))
    _write(store.root / "sequence.json", {
        "schemaVersion": 1,
        "slots": [
            {"number": 1, "email": "ann@example.com", "accountId": "team-1", "authMode": "chatgpt", "disabled": False},
            {"number": 2, "email": "x@example.com", "accountId": "acct-x", "authMode": "chatgpt", "disabled": True},
            {"number": 3, "email": "gone@example.com", "accountId": "acct-gone", "authMode": "chatgpt", "disabled": False},
        ],
    })
    _write(store.usage_path, {"schemaVersion": 1, "accounts": {"team-1": {"usage": _windows(5), "fetchedAt": 1.0}}})

    slots = store.slots()

    assert [(s.number, s.user_id, s.disabled) for s in slots] == [
        (1, "user-ann", False), (2, "user-x", True), (3, "", False),
    ]
    assert json.loads((store.root / "sequence.json").read_text())["schemaVersion"] == 2
    assert store.cached_usage(slots[0].key) == _windows(5)
    assert "rt-ann" in _slot_text(store, 1)

    # Bob in the same workspace now gets his own slot instead of replacing Ann.
    _write(tmp_path / "bob.json", _auth("team-1", "bob@example.com", "rt-bob", user="user-bob"))
    bob = store.add_auth_file(tmp_path / "bob.json")
    assert bob.number == 4
    assert "rt-ann" in _slot_text(store, 1)


def test_a_login_without_a_user_id_is_not_guessed_between_two_users(tmp_path):
    store = _store(tmp_path)
    _write(tmp_path / "ann.json", _auth("team-1", "ann@example.com", "rt-ann", user="user-ann"))
    _write(tmp_path / "bob.json", _auth("team-1", "bob@example.com", "rt-bob", user="user-bob"))
    store.add_auth_file(tmp_path / "ann.json")
    store.add_auth_file(tmp_path / "bob.json")
    _write(tmp_path / "who.json", _auth("team-1", "", "rt-who", user=""))

    with pytest.raises(CodexAccountError, match="will not guess"):
        store.add_auth_file(tmp_path / "who.json")
    assert "rt-ann" in _slot_text(store, 1)
    assert "rt-bob" in _slot_text(store, 2)


def test_identity_has_the_user_id_but_no_token_text():
    identity = identify(_auth("team-1", "ann@example.com", "rt-secret", user="user-ann"))
    assert identity.user_id == "user-ann"
    assert identity.key == "team-1|user-ann"
    assert "rt-secret" not in repr(identity)


# -- freshness guard ---------------------------------------------------------


def test_compare_freshness():
    old = _auth("a", "a@x.com", "rt-1", minted=1_000)
    new = _auth("a", "a@x.com", "rt-2", minted=2_000)
    assert compare_freshness(new, old) == "newer"
    assert compare_freshness(old, new) == "older"
    assert compare_freshness(old, json.loads(json.dumps(old))) == "same"
    twin = _auth("a", "a@x.com", "rt-3", minted=1_000)
    assert compare_freshness(twin, old) == "unknown"
    mixed = json.loads(json.dumps(new))
    mixed["last_refresh"] = "1970-01-01T00:00:00Z"
    assert compare_freshness(mixed, old) == "unknown"


def test_import_refuses_an_older_credential(tmp_path):
    store = _store(tmp_path)
    _write(tmp_path / "new.json", _auth("acct-a", "a@example.com", "rt-new", minted=2_000_000_000))
    store.add_auth_file(tmp_path / "new.json")
    _write(tmp_path / "old.json", _auth("acct-a", "a@example.com", "rt-old", minted=1_900_000_000))

    with pytest.raises(CodexStaleCredential, match="older"):
        store.add_auth_file(tmp_path / "old.json")

    assert "rt-new" in _slot_text(store, 1)


def test_import_of_an_undecidable_credential_keeps_both_and_refuses(tmp_path):
    store = _store(tmp_path)
    _write(tmp_path / "one.json", _auth("acct-a", "a@example.com", "rt-one", minted=2_000_000_000))
    store.add_auth_file(tmp_path / "one.json")
    _write(tmp_path / "two.json", _auth("acct-a", "a@example.com", "rt-two", minted=2_000_000_000))

    with pytest.raises(CodexStaleCredential, match="cannot tell"):
        store.add_auth_file(tmp_path / "two.json")

    assert "rt-one" in _slot_text(store, 1)
    kept = list(store.conflicts_dir.iterdir())
    assert len(kept) == 1 and "rt-two" in kept[0].read_text()
    if sys.platform != "win32":
        assert stat.S_IMODE(kept[0].stat().st_mode) == 0o600

    store.add_auth_file(tmp_path / "two.json", force=True)
    assert "rt-two" in _slot_text(store, 1)
    assert any("rt-one" in p.read_text() for p in store.conflicts_dir.iterdir())


def test_stash_keeps_a_newer_saved_credential(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-old", minted=1_900_000_000))
    _write(tmp_path / "newer.json", _auth("acct-a", "a@example.com", "rt-newer", minted=2_000_000_000))
    store.add_auth_file(tmp_path / "newer.json")

    assert store.stash_live().number == 1

    assert "rt-newer" in _slot_text(store, 1)
    assert "rt-old" in store.auth_path.read_text()  # live file untouched


def test_switch_refuses_when_the_live_copy_is_undecidable(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-one", minted=2_000_000_000))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b"))
    store.add_auth_file(tmp_path / "b.json")
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-two", minted=2_000_000_000))

    with pytest.raises(CodexStaleCredential):
        store.switch_to("2", live_users=lambda: 0)

    assert "rt-two" in store.auth_path.read_text()
    assert "rt-one" in _slot_text(store, 1)


# -- crashes between steps ----------------------------------------------------


def test_crash_after_intent_before_live_write_is_finished_by_reconcile(tmp_path, monkeypatch):
    store = _two_slots(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a2", owner="login-a"))
    real = store._write_secret

    def crash_on_live(path, data, **kwargs):
        if Path(path) == store.auth_path:
            raise OSError("simulated crash")
        return real(path, data, **kwargs)

    monkeypatch.setattr(store, "_write_secret", crash_on_live)
    with pytest.raises(OSError, match="simulated"):
        store.switch_to("2", live_users=lambda: 0)
    monkeypatch.undo()

    assert "rt-a2" in store.auth_path.read_text()  # old login still live
    assert "rt-a2" in _slot_text(store, 1)          # and its refresh captured

    result = store.reconcile()
    assert result.action == "reapplied"
    assert "rt-b1" in store.auth_path.read_text()
    assert "rt-a2" in _slot_text(store, 1)


def test_crash_inside_an_atomic_write_leaves_the_old_file_and_no_temp(tmp_path, monkeypatch):
    store = _two_slots(tmp_path)
    before = store.auth_path.read_bytes()

    def boom(src, dst, **_kwargs):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr("claude_swap.fsutil.replace_with_retry", boom)
    with pytest.raises(OSError):
        store.switch_to("2", live_users=lambda: 0)
    monkeypatch.undo()

    assert store.auth_path.read_bytes() == before
    leftovers = [p.name for p in store.live_home.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    assert "rt-a1" in _slot_text(store, 1)


# -- target choice ------------------------------------------------------------


def test_unknown_usage_is_a_target_only_when_nothing_known_has_room(tmp_path):
    store = _store(tmp_path)
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a"))
    store.add_current()
    for name in ("b", "c"):
        _write(tmp_path / f"{name}.json", _auth(f"acct-{name}", f"{name}@example.com", f"rt-{name}"))
        store.add_auth_file(tmp_path / f"{name}.json")

    def measure(levels):
        def read(path, now):
            identity = identify(json.loads(Path(path).read_text()))
            level = levels[identity.account_id]
            if level is None:
                return Measurement(None, identity.email, "expired")
            return Measurement(_windows(*level), identity.email, None)
        return read

    events: list[CodexEvent] = []
    engine = CodexAutoEngine(
        store, AutoSwitchSettings(threshold=90, hysteresis_pct=10), events.append,
        live_users=lambda: 0,
        measure=measure({"acct-a": (100, 50), "acct-b": None, "acct-c": (95, 1)}),
    )
    # b is unknown, c is over the threshold: fall back to b, and say so.
    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-b" in store.auth_path.read_text()
    assert any(e.fields.get("reason") == "fallback-unknown-usage" for e in events)

    store.switch_to("1", live_users=lambda: 0)
    events.clear()
    engine._measure = measure({"acct-a": (100, 50), "acct-b": None, "acct-c": (5, 1)})
    assert engine.tick() is TickOutcome.SWITCHED
    assert "rt-c" in store.auth_path.read_text()
    assert not any(e.fields.get("reason") == "fallback-unknown-usage" for e in events)
