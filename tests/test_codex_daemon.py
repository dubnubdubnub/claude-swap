"""Automatic restart and stale-state tracking for Codex's managed app-server daemon."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from claude_swap.autoswitch import TickOutcome
from claude_swap.codex_accounts import (
    CodexDaemonInfo,
    CodexStore,
    DaemonRestartResult,
    inspect_codex_daemon,
    restart_codex_daemon,
)
from claude_swap.codex_auto import CodexAutoEngine, CodexEvent
from claude_swap.codex_cli import _status
from claude_swap.codex_ui import switch_codex_slot
from claude_swap.settings import AutoSwitchSettings

from tests.test_codex_accounts import _auth, _measure, _windows, _write


def _write_daemon_pid(live_home: Path, pid: int, started_at: float | None = None) -> Path:
    path = live_home / "app-server-daemon" / "daemon.pid"
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict = {"pid": pid}
    if started_at is not None:
        secs = int(started_at)
        micros = int(round((started_at - secs) * 1_000_000))
        record["processIdentity"] = {
            "bootId": "boot-1",
            "uniqueId": pid,
            "startSeconds": secs,
            "startMicroseconds": micros,
        }
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _store_with_daemon(tmp_path: Path, inspect, restart) -> CodexStore:
    store = CodexStore(
        tmp_path / "roster",
        tmp_path / "home" / "auth.json",
        inspect_daemon=inspect,
        restart_daemon=restart,
    )
    _write(store.auth_path, _auth("acct-a", "a@example.com", "rt-a1", owner="login-a"))
    store.add_current()
    _write(tmp_path / "b.json", _auth("acct-b", "b@example.com", "rt-b1", owner="login-b"))
    store.add_auth_file(tmp_path / "b.json")
    return store


# -- daemon inspection & restart primitive -----------------------------------


def test_inspect_daemon_reads_pid_and_start_time_when_alive(tmp_path):
    live_home = tmp_path / ".codex"
    assert inspect_codex_daemon(live_home, pid_alive=lambda _pid: True) is None

    _write_daemon_pid(live_home, 41217, 1797140529.351604)
    info = inspect_codex_daemon(live_home, pid_alive=lambda pid: pid == 41217)
    assert info == CodexDaemonInfo(pid=41217, started_at=1797140529.351604)

    # Dead or non-codex PID is treated as not running.
    assert inspect_codex_daemon(live_home, pid_alive=lambda _pid: False) is None


def test_inspect_daemon_ignores_corrupt_pid_file(tmp_path):
    live_home = tmp_path / ".codex"
    pid_file = live_home / "app-server-daemon" / "daemon.pid"
    pid_file.parent.mkdir(parents=True)
    pid_file.write_text("{not-json", encoding="utf-8")
    assert inspect_codex_daemon(live_home, pid_alive=lambda _pid: True) is None


def test_restart_daemon_is_a_noop_when_not_running(tmp_path):
    called = []
    result = restart_codex_daemon(
        tmp_path,
        inspect=lambda _home: None,
        run=lambda *a, **kw: called.append((a, kw)),
    )
    assert result == DaemonRestartResult("not-running")
    assert called == []


def test_restart_daemon_passes_codex_home_and_reports_new_pid(tmp_path):
    inspections = iter([
        CodexDaemonInfo(pid=100, started_at=1000.0),
        CodexDaemonInfo(pid=200, started_at=2000.0),
    ])
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    result = restart_codex_daemon(
        tmp_path,
        inspect=lambda _home: next(inspections),
        find_binary=lambda _home: "/usr/local/bin/codex",
        run=fake_run,
    )
    assert result == DaemonRestartResult(
        "restarted", previous_pid=100, pid=200, started_at=2000.0
    )
    assert seen["cmd"] == ["/usr/local/bin/codex", "app-server", "daemon", "restart"]
    assert seen["kwargs"]["env"]["CODEX_HOME"] == str(tmp_path)
    assert seen["kwargs"]["stdin"] is subprocess.DEVNULL


def test_restart_daemon_reports_nonzero_exit_timeout_and_missing_binary(tmp_path):
    running = lambda _home: CodexDaemonInfo(pid=100, started_at=1000.0)  # noqa: E731

    missing = restart_codex_daemon(tmp_path, inspect=running, find_binary=lambda _h: None)
    assert missing.status == "failed"
    assert missing.previous_pid == 100
    assert "PATH" in missing.detail

    failed = restart_codex_daemon(
        tmp_path,
        inspect=running,
        find_binary=lambda _h: "/bin/codex",
        run=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", "boom: socket busy\n"),
    )
    assert failed.status == "failed"
    assert failed.detail == "boom: socket busy"

    def raise_timeout(cmd, **_kw):
        raise subprocess.TimeoutExpired(cmd, 30)

    timed_out = restart_codex_daemon(
        tmp_path,
        inspect=running,
        find_binary=lambda _h: "/bin/codex",
        run=raise_timeout,
        timeout=15.0,
    )
    assert timed_out.status == "failed"
    assert "timed out" in timed_out.detail


# -- CodexStore & CodexAutoEngine daemon sync --------------------------------


def test_switch_restarts_running_daemon_outside_all_locks(tmp_path):
    now = time.time()
    daemon = [CodexDaemonInfo(pid=111, started_at=now - 3600)]
    restarts: list[Path] = []
    locks_were_free = []

    def fake_restart(home: Path) -> DaemonRestartResult:
        # Verify neither roster lock nor Codex auth lock is held during restart.
        with store._lock(), store._codex_lock():
            locks_were_free.append(True)
        restarts.append(home)
        daemon[0] = CodexDaemonInfo(pid=222, started_at=time.time() + 2.0)
        return DaemonRestartResult(
            "restarted", previous_pid=111, pid=222, started_at=daemon[0].started_at
        )

    store = _store_with_daemon(tmp_path, lambda _h: daemon[0], fake_restart)
    store.switch_to("2", live_users=lambda: 1)

    assert restarts == [store.live_home]
    assert locks_were_free == [True]
    assert store.last_daemon_result is not None
    assert store.last_daemon_result.status == "restarted"
    assert store.last_daemon_result.pid == 222
    assert store.stale_daemon() is None

    # A follow-up sync sees the already-restarted daemon and does not restart again.
    again = store.sync_daemon()
    assert again.status == "current"
    assert len(restarts) == 1


def test_rotate_also_restarts_running_daemon(tmp_path):
    daemon = [CodexDaemonInfo(pid=10, started_at=time.time() - 600)]
    restarts = []

    def fake_restart(home: Path) -> DaemonRestartResult:
        restarts.append(home)
        daemon[0] = CodexDaemonInfo(pid=20, started_at=time.time() + 2.0)
        return DaemonRestartResult(
            "restarted", previous_pid=10, pid=20, started_at=daemon[0].started_at
        )

    store = _store_with_daemon(tmp_path, lambda _h: daemon[0], fake_restart)
    slot = store.rotate(live_users=lambda: 1)
    assert slot.number == 2
    assert len(restarts) == 1
    assert store.last_daemon_result.status == "restarted"


def test_failed_restart_retries_on_next_auto_tick_and_stops_once_manual_restart_occurs(tmp_path):
    now = time.time()
    daemon = [CodexDaemonInfo(pid=111, started_at=now - 3600)]
    fail_once = [True]
    restarts = []

    def fake_restart(home: Path) -> DaemonRestartResult:
        restarts.append(daemon[0].pid)
        if fail_once[0]:
            return DaemonRestartResult("failed", previous_pid=daemon[0].pid, detail="busy")
        daemon[0] = CodexDaemonInfo(pid=222, started_at=time.time() + 2.0)
        return DaemonRestartResult(
            "restarted", previous_pid=111, pid=222, started_at=daemon[0].started_at
        )

    store = _store_with_daemon(tmp_path, lambda _h: daemon[0], fake_restart)
    store.switch_to("2", live_users=lambda: 1)
    assert store.last_daemon_result.status == "failed"
    assert store.stale_daemon() == daemon[0]

    # Next auto tick retries and succeeds.
    fail_once[0] = False
    events: list[CodexEvent] = []
    engine = CodexAutoEngine(
        store,
        AutoSwitchSettings(threshold=95),
        events.append,
        live_users=lambda: 1,
        measure=_measure({"acct-a": (10, 1), "acct-b": (10, 1)}),
    )
    assert engine.tick() is TickOutcome.NO_ACTION
    assert any(e.kind == "daemon-restarted" for e in events)
    assert restarts == [111, 111]
    assert store.stale_daemon() is None

    # A second tick does not restart again.
    events.clear()
    assert engine.tick() is TickOutcome.NO_ACTION
    assert not any(e.kind == "daemon-restarted" for e in events)
    assert restarts == [111, 111]


def test_manual_daemon_restart_clears_pending_flag_without_double_restart(tmp_path):
    now = time.time()
    daemon = [CodexDaemonInfo(pid=111, started_at=now - 3600)]
    restarts = []

    def fake_restart(_home: Path) -> DaemonRestartResult:
        restarts.append(daemon[0].pid)
        return DaemonRestartResult("failed", previous_pid=daemon[0].pid, detail="timed out")

    store = _store_with_daemon(tmp_path, lambda _h: daemon[0], fake_restart)
    store.switch_to("2", live_users=lambda: 1)
    assert len(restarts) == 1

    # User manually runs `codex app-server daemon restart`.
    daemon[0] = CodexDaemonInfo(pid=999, started_at=time.time() + 5.0)
    result = store.sync_daemon()
    assert result.status == "current"
    assert result.pid == 999
    assert len(restarts) == 1
    assert store.stale_daemon() is None


def test_legacy_stale_daemon_predating_switch_is_caught_by_auto_and_status(tmp_path, capsys):
    switch_time = time.time()
    old_daemon = [CodexDaemonInfo(pid=41217, started_at=switch_time - 75_000)]
    restarts = []

    def fake_restart(_home: Path) -> DaemonRestartResult:
        restarts.append(old_daemon[0].pid)
        old_daemon[0] = CodexDaemonInfo(pid=55555, started_at=time.time() + 2.0)
        return DaemonRestartResult(
            "restarted", previous_pid=41217, pid=55555, started_at=old_daemon[0].started_at
        )

    store = _store_with_daemon(tmp_path, lambda _h: old_daemon[0], fake_restart)
    # Simulate an older cswap that wrote auth.json & live_state.json without daemon fields.
    _write(store.auth_path, _auth("acct-b", "b@example.com", "rt-b1", owner="login-b"))
    state = {
        "schemaVersion": 1,
        "selected": store.slots()[1].key,
        "selectedNumber": 2,
        "previous": store.slots()[0].key,
        "at": switch_time,
    }
    store.state_path.write_text(json.dumps(state), encoding="utf-8")

    # `cswap codex status` detects and warns about the stale daemon.
    _status(store)
    out = capsys.readouterr().out
    assert "41217" in out
    assert "codex app-server daemon restart" in out

    # `--dry-run` reports it without restarting.
    dry_events: list[CodexEvent] = []
    dry_engine = CodexAutoEngine(
        store,
        AutoSwitchSettings(threshold=95),
        dry_events.append,
        dry_run=True,
        live_users=lambda: 1,
        measure=_measure({"acct-a": (95, 1), "acct-b": (2, 1)}),
    )
    dry_engine.tick()
    assert restarts == []
    assert any(e.fields.get("reason") == "stale-codex-daemon" for e in dry_events)

    # Real auto tick restarts it automatically.
    events: list[CodexEvent] = []
    engine = CodexAutoEngine(
        store,
        AutoSwitchSettings(threshold=95),
        events.append,
        live_users=lambda: 1,
        measure=_measure({"acct-a": (95, 1), "acct-b": (2, 1)}),
    )
    engine.tick()
    assert restarts == [41217]
    assert any(e.kind == "daemon-restarted" and e.fields.get("pid") == 55555 for e in events)
    assert store.stale_daemon() is None


def test_switch_codex_slot_reports_daemon_restart_outcome(tmp_path):
    daemon = [CodexDaemonInfo(pid=300, started_at=time.time() - 500)]

    def fake_restart(_home: Path) -> DaemonRestartResult:
        daemon[0] = CodexDaemonInfo(pid=400, started_at=time.time() + 2.0)
        return DaemonRestartResult(
            "restarted", previous_pid=300, pid=400, started_at=daemon[0].started_at
        )

    store = _store_with_daemon(tmp_path, lambda _h: daemon[0], fake_restart)
    res = switch_codex_slot(store, 2)
    assert res["daemon"]["status"] == "restarted"
    assert res["daemon"]["pid"] == 400
    assert "Restarted Codex daemon" in res["note"]
