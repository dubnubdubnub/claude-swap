"""Threshold auto-switch for saved Codex accounts.

Same settings as the Claude engine (``autoswitch.threshold``, cooldown,
hysteresis, strategy). The difference is the credential: Codex will not
pick up a new ``auth.json`` until the next launch, and a process that is
already running rewrites that file when it refreshes. This engine copies
the live file back onto its slot every tick (never over a newer saved
copy) and reconciles a write-back of the previous account after a switch.
Running Codex processes do not block a switch: processes on a private
``CODEX_HOME`` are ignored, and the switch only waits while a process on the
live home may have a token refresh in flight (see ``codex_accounts``).

With no saved accounts the tick is silent, so ``cswap auto`` on a machine
that only uses Claude behaves as before.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from claude_swap import oauth
from claude_swap.autoswitch import TickOutcome, pct_label
from claude_swap.codex_accounts import (
    CodexAccountError,
    CodexBusy,
    CodexSlot,
    CodexStaleCredential,
    CodexStore,
    DaemonRestartResult,
    live_home_users,
)
from claude_swap.json_output import SCHEMA_VERSION
from claude_swap.poll_policy import parse_reset_ts
from claude_swap.settings import AutoSwitchSettings, atomic_write_json

_logger = logging.getLogger("claude-swap")


@dataclass(frozen=True)
class Measurement:
    """One slot's usage read. ``usage`` is cswap's window dict, or None."""

    usage: dict | None
    email: str | None
    error: str | None


@dataclass(frozen=True)
class CodexEvent:
    """One Codex auto-switch event. ``provider`` is always ``codex``."""

    kind: str
    line: str
    fields: dict
    ts: str = field(default_factory=lambda: _now_iso())

    def to_json(self) -> dict:
        payload = {
            "schemaVersion": SCHEMA_VERSION,
            "event": self.kind,
            "ts": self.ts,
            "provider": "codex",
        }
        payload.update(self.fields)
        return payload

    def human(self) -> str:
        return self.line


def measure_auth_file(path, now: float) -> Measurement:
    """Read Codex usage for one auth file. Does not refresh or write it."""
    from claude_swap.peer_usage import SESSION_EXPIRED, _load_codex

    try:
        rows = _load_codex(path, now, {})
    except Exception:
        _logger.exception("Codex usage read failed for %s", path)
        return Measurement(None, None, "usage fetch failed")
    if not rows:
        return Measurement(None, None, "no chatgpt login")
    row = rows[0]
    email = row.email if row.email and row.email != "codex" else None
    if row.usage.last_good:
        return Measurement(row.usage.last_good, email, None)
    if row.usage.sentinel == SESSION_EXPIRED:
        return Measurement(None, email, "expired")
    return Measurement(None, email, row.usage.last_error or "usage unknown")


def combine_outcomes(first: TickOutcome, second: TickOutcome) -> TickOutcome:
    """One exit for a Claude tick and a Codex tick.

    An error wins (a switch on one side must not hide a failure on the
    other), then a switch, then a blocked switch, then no action.
    """
    pair = (first, second)
    if TickOutcome.ERROR in pair:
        return TickOutcome.ERROR
    if TickOutcome.SWITCHED in pair:
        return TickOutcome.SWITCHED
    if TickOutcome.BLOCKED in pair:
        return TickOutcome.BLOCKED
    return TickOutcome.NO_ACTION


class CodexAutoEngine:
    """One evaluation of the Codex roster. ``tick`` never raises."""

    def __init__(
        self,
        store: CodexStore,
        settings: AutoSwitchSettings,
        on_event: Callable[[CodexEvent], None],
        *,
        dry_run: bool = False,
        clock: Callable[[], float] = time.time,
        live_users: Callable[[], int] | None = None,
        measure: Callable[..., Measurement] | None = None,
    ):
        self.store = store
        self.settings = settings
        self.on_event = on_event
        self.dry_run = dry_run
        self.clock = clock
        self._live_users = (
            live_users
            if live_users is not None
            else (lambda: live_home_users(store.live_home))
        )
        self._measure = measure if measure is not None else measure_auth_file

    def tick(self) -> TickOutcome:
        try:
            return self._tick()
        except CodexBusy as error:
            self._emit("no-switch", f"codex no switch: {error}", reason="codex-busy", detail=str(error))
            return TickOutcome.BLOCKED
        except CodexStaleCredential as error:
            self._emit("error", f"codex error: {error}", message=str(error), transient=False)
            return TickOutcome.ERROR
        except CodexAccountError as error:
            self._emit("error", f"codex error: {error}", message=str(error), transient=True)
            return TickOutcome.ERROR
        except Exception as error:  # pragma: no cover - safety net
            self._emit(
                "error",
                f"codex error: {type(error).__name__}: {error}",
                message=f"{type(error).__name__}: {error}",
                transient=True,
            )
            return TickOutcome.ERROR

    def _tick(self) -> TickOutcome:
        slots = self.store.slots()
        if not slots:
            return TickOutcome.NO_ACTION

        now = self.clock()
        self._reconcile()
        current = self.store.current()
        if current is None and self.store.auth_path.is_file():
            self._emit(
                "no-switch",
                "codex no switch: the live login is not saved "
                "(run 'cswap codex add' before auto-switch can change it)",
                reason="unmanaged-active-account",
                detail="run 'cswap codex add' to include the live login",
            )
            return TickOutcome.NO_ACTION

        usages = self._usages(slots, now)
        if current is None:
            return self._install_when_logged_out(slots, usages)

        # A disabled live slot is still watched, as Claude does: disabled only
        # keeps it from being picked, so auto still moves off it at the limit.
        if current.auth_mode != "chatgpt" and not self.settings.include_api_key_accounts:
            self._emit(
                "no-switch",
                "codex no switch: the live login is an API key",
                reason="active-api-key",
                detail="API-key logins have no 5h/7d window",
            )
            return TickOutcome.NO_ACTION

        self._emit_poll(current, slots, usages)
        active = usages.get(current.number)
        active_headroom = oauth.account_headroom(active) if active else None
        if active_headroom is None:
            self._emit(
                "no-switch",
                f"codex no switch: slot {current.number} usage is unknown",
                reason="active-usage-unknown",
                detail="the access token is expired or the usage read failed; "
                "Codex refreshes it on its next launch",
            )
            return TickOutcome.NO_ACTION

        utilization = 100.0 - active_headroom
        if utilization >= self.settings.threshold:
            trigger = "at-limit" if active_headroom <= 0 else "proactive"
        elif self.settings.strategy == "consume-first":
            trigger = "consume-first"
        else:
            self._emit(
                "no-switch",
                f"codex no switch: {pct_label(utilization)}% < "
                f"{pct_label(self.settings.threshold)}%",
                reason="below-threshold",
                detail=(
                    f"{pct_label(utilization)}% < "
                    f"{pct_label(self.settings.threshold)}%"
                ),
            )
            return TickOutcome.NO_ACTION

        target = self._select(trigger, current, slots, usages, active_headroom)
        if target is None and not self._truly_exhausted(current, slots, usages):
            # Same split as Claude: a candidate that only failed the
            # hysteresis gate, or whose usage is unknown, is not "exhausted".
            self._emit(
                "no-switch",
                "codex no switch: no saved account is below the threshold and "
                "better than the active one by the hysteresis margin",
                reason="no-qualifying-candidate",
                detail=(
                    f"threshold {pct_label(self.settings.threshold)}%, "
                    f"hysteresis {pct_label(self.settings.hysteresis_pct)}%"
                ),
            )
            return TickOutcome.BLOCKED
        if target is None:
            self._emit(
                "all-exhausted",
                "codex: no saved account has room under the threshold",
                earliestResetAt=None,
            )
            return TickOutcome.BLOCKED
        if target.number == current.number:
            self._emit(
                "no-switch",
                f"codex no switch: slot {current.number} is already the one to use",
                reason="already-selected",
                detail=trigger,
            )
            return TickOutcome.NO_ACTION
        if trigger != "at-limit" and self._in_cooldown(now):
            self._emit(
                "no-switch",
                f"codex no switch: cooldown "
                f"({self.settings.cooldown_seconds:.0f}s)",
                reason="cooldown",
                detail=f"would switch to slot {target.number}",
            )
            return TickOutcome.NO_ACTION
        return self._switch(current, target, trigger, now)

    def _usages(self, slots: list[CodexSlot], now: float) -> dict[int, dict | None]:
        usages: dict[int, dict | None] = {}
        for slot in slots:
            measured = self._measure(slot.auth_path, now)
            if measured.email and measured.email != slot.email and not self.dry_run:
                self.store.update_email(slot.number, measured.email)
            if measured.usage:
                usages[slot.number] = decay_usage(measured.usage, now)
                if not self.dry_run:
                    self.store.save_usage(slot.key, measured.usage)
                continue
            cached = self.store.cached_usage(slot.key)
            usages[slot.number] = decay_usage(cached, now) if cached else None
        return usages

    def _install_when_logged_out(
        self, slots: list[CodexSlot], usages: dict[int, dict | None]
    ) -> TickOutcome:
        """No live file. Put the best saved login there. Nothing is overwritten."""
        ranked = [
            slot
            for slot in slots
            if not slot.disabled
            and (slot.auth_mode == "chatgpt" or self.settings.include_api_key_accounts)
        ]
        if not ranked:
            self._emit(
                "no-switch",
                "codex no switch: every saved account is disabled or an API key",
                reason="no-candidate",
                detail="cswap codex enable <slot> puts an account back in rotation",
            )
            return TickOutcome.NO_ACTION
        target = max(
            ranked,
            key=lambda slot: (
                _headroom_or(usages.get(slot.number), unknown=0.0),
                -slot.number,
            ),
        )
        return self._switch(None, target, "logged-out", self.clock())

    def _select(
        self,
        trigger: str,
        current: CodexSlot,
        slots: list[CodexSlot],
        usages: dict[int, dict | None],
        active_headroom: float,
    ) -> CodexSlot | None:
        settings = self.settings
        known: list[tuple[CodexSlot, float, float | None]] = []
        unknown: list[CodexSlot] = []
        for slot in slots:
            if slot.number == current.number or slot.disabled:
                continue
            if slot.auth_mode != "chatgpt" and not settings.include_api_key_accounts:
                continue
            usage = usages.get(slot.number)
            headroom = oauth.account_headroom(usage) if usage else None
            if headroom is None:
                unknown.append(slot)
                continue
            if 100.0 - headroom >= settings.threshold:
                continue
            known.append((slot, headroom, _weekly_reset(usage)))

        if trigger == "consume-first":
            active_reset = _weekly_reset(usages.get(current.number))
            sooner = [
                item
                for item in known
                if item[2] is not None
                and (active_reset is None or item[2] < active_reset)
            ]
            if sooner:
                sooner.sort(key=lambda item: (item[2], -item[1], item[0].number))
                return sooner[0][0]
            if 100.0 - active_headroom < settings.threshold:
                return current
            # Active is over the line and nobody resets sooner. Fall through
            # to most-headroom, same as `best`.

        better = [
            item
            for item in known
            if item[1] >= active_headroom + settings.hysteresis_pct
        ]
        if better:
            better.sort(key=lambda item: (-item[1], item[0].number))
            return better[0][0]
        if trigger == "at-limit" and known:
            known.sort(key=lambda item: (-item[1], item[0].number))
            return known[0][0]
        if trigger == "at-limit" and unknown:
            # Nothing with a known reading has room. A slot whose usage is
            # unknown (expired token, failed read) is a guess, so only now.
            unknown.sort(key=lambda slot: slot.number)
            self._emit(
                "note",
                f"codex: no saved account with known usage has room; trying "
                f"slot {unknown[0].number} whose usage is unknown",
                reason="fallback-unknown-usage",
                detail=", ".join(str(slot.number) for slot in unknown),
            )
            return unknown[0]
        if 100.0 - active_headroom < settings.threshold:
            return current
        return None

    def _truly_exhausted(
        self,
        current: CodexSlot,
        slots: list[CodexSlot],
        usages: dict[int, dict | None],
    ) -> bool:
        """Every rotation candidate has a known reading at its limit."""
        for slot in slots:
            if slot.number == current.number or slot.disabled:
                continue
            if slot.auth_mode != "chatgpt" and not self.settings.include_api_key_accounts:
                continue
            usage = usages.get(slot.number)
            headroom = oauth.account_headroom(usage) if usage else None
            if headroom is None or headroom > 0:
                return False
        return True

    def _switch(
        self,
        current: CodexSlot | None,
        target: CodexSlot,
        trigger: str,
        now: float,
    ) -> TickOutcome:
        source = _ref(current) if current is not None else None
        dest = _ref(target)
        if self.dry_run:
            self._emit(
                "switch",
                f"codex [dry-run] would switch slot "
                f"{_num(current)} -> slot {target.number} ({target.email}) ({trigger})",
                trigger=trigger,
                **{"from": source, "to": dest, "dryRun": True},
            )
            return TickOutcome.SWITCHED
        try:
            self.store.switch_to(str(target.number), live_users=self._live_users)
        except CodexBusy as error:
            self._emit(
                "no-switch",
                f"codex no switch: {error}",
                reason="codex-busy",
                detail=f"would switch to slot {target.number}",
            )
            return TickOutcome.BLOCKED
        self._record_switch(now)
        users = self._live_users()
        daemon = self.store.last_daemon_result
        extra: dict[str, object] = {}
        if daemon is not None and daemon.status == "restarted":
            extra["daemonRestarted"] = True
            if daemon.pid is not None:
                extra["daemonPid"] = daemon.pid
            tail = f"; restarted app-server daemon ({_daemon_pid_label(daemon)})"
        elif daemon is not None and daemon.status == "failed":
            extra["daemonRestarted"] = False
            extra["daemonRestartError"] = daemon.detail
            tail = (
                f"; WARNING: failed to restart app-server daemon ({daemon.detail}) "
                "— run `codex app-server daemon restart`"
            )
        elif users:
            tail = (
                f"; {users} Codex process(es) on the live home keep the old login "
                "until their next token refresh, then ask to sign in: restart them"
            )
        else:
            tail = ""
        self._emit(
            "switch",
            f"codex switched slot {_num(current)} -> slot {target.number} "
            f"({target.email}) ({trigger}){tail}",
            trigger=trigger,
            liveHomeProcesses=users,
            **extra,
            **{"from": source, "to": dest, "dryRun": False},
        )
        return TickOutcome.SWITCHED

    def _reconcile(self) -> None:
        result = self.store.reconcile(dry_run=self.dry_run)
        if result.action == "reapplied":
            self._emit(
                "reconciled",
                f"codex: a running Codex wrote slot {result.captured.number}'s "
                f"login back into auth.json; saved it to slot "
                f"{result.captured.number} ({result.capture or 'dry-run'}) and "
                f"{'would put' if self.dry_run else 'put'} slot "
                f"{result.selected.number} back",
                action="reapplied",
                captured=_ref(result.captured),
                selected=_ref(result.selected),
                capture=result.capture,
                dryRun=self.dry_run,
            )
        elif result.action == "adopted":
            self._emit(
                "reconciled",
                f"codex: slot {result.selected.number} was made live outside "
                "cswap; it is now the selected login",
                action="adopted",
                selected=_ref(result.selected),
                dryRun=self.dry_run,
            )
        self._sync_daemon(force=(result.action == "reapplied"))

    def _sync_daemon(self, *, force: bool) -> None:
        if self.dry_run:
            stale = (
                self.store._inspect_daemon(self.store.live_home)
                if force
                else self.store.stale_daemon()
            )
            if stale is not None:
                self._emit(
                    "note",
                    f"codex [dry-run] would restart stale app-server daemon (PID {stale.pid})",
                    reason="stale-codex-daemon",
                    daemonPid=stale.pid,
                    dryRun=True,
                )
            return
        daemon = self.store.sync_daemon(force=force)
        if daemon.status == "restarted":
            self._emit(
                "daemon-restarted",
                f"codex: restarted app-server daemon ({_daemon_pid_label(daemon)}) "
                "to load active login",
                previousPid=daemon.previous_pid,
                pid=daemon.pid,
            )
        elif daemon.status == "failed":
            self._emit(
                "error",
                f"codex error: failed to restart app-server daemon ({daemon.detail}); "
                "run `codex app-server daemon restart`",
                message=f"failed to restart app-server daemon: {daemon.detail}",
                previousPid=daemon.previous_pid,
                transient=True,
            )

    def _emit_poll(
        self,
        current: CodexSlot,
        slots: list[CodexSlot],
        usages: dict[int, dict | None],
    ) -> None:
        headroom = {
            str(slot.number): oauth.account_headroom(usages.get(slot.number))
            for slot in slots
        }
        windows = {
            str(slot.number): _window_pcts(usages.get(slot.number))
            for slot in slots
            if _window_pcts(usages.get(slot.number))
        }
        others = ", ".join(
            f"#{slot.number}: {_window_text(usages.get(slot.number))}"
            for slot in slots
            if slot.number != current.number
        )
        active_headroom = headroom.get(str(current.number))
        if active_headroom is None:
            used = "usage unknown"
        else:
            used = f"{100 - active_headroom:.0f}% used"
        tail = f" | others: {others}" if others else ""
        self._emit(
            "poll",
            f"codex slot {current.number} ({current.email or current.account_id}): "
            f"{used} (switch at {pct_label(self.settings.threshold)}%){tail}",
            active=_ref(current),
            headroomPct=headroom,
            threshold=self.settings.threshold,
            windowsPct=windows,
        )

    def _in_cooldown(self, now: float) -> bool:
        last = self._read_state().get("lastSwitchAt")
        if isinstance(last, bool) or not isinstance(last, (int, float)):
            return False
        return now - float(last) < self.settings.cooldown_seconds

    def _record_switch(self, now: float) -> None:
        atomic_write_json(
            self.store.root / "autoswitch_state.json",
            {"schemaVersion": 1, "lastSwitchAt": now},
        )

    def _read_state(self) -> dict:
        path = self.store.root / "autoswitch_state.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _emit(self, kind: str, line: str, **fields: object) -> None:
        self.on_event(CodexEvent(kind=kind, line=line, fields=fields))


def decay_usage(usage: dict, now: float) -> dict:
    """A window whose ``resets_at`` has passed is 0% used."""
    decayed: dict = {}
    for key, value in usage.items():
        if key == "scoped" and isinstance(value, list):
            decayed[key] = [
                _decay_window(item, now) if isinstance(item, dict) else item
                for item in value
            ]
        elif isinstance(value, dict):
            decayed[key] = _decay_window(value, now)
        else:
            decayed[key] = value
    return decayed


def _decay_window(window: dict, now: float) -> dict:
    copied = dict(window)
    resets = copied.get("resets_at")
    stamp = parse_reset_ts(resets) if isinstance(resets, str) else None
    if stamp is not None and stamp <= now and isinstance(copied.get("pct"), (int, float)):
        copied["pct"] = 0.0
    return copied


def _weekly_reset(usage: dict | None) -> float | None:
    if not usage:
        return None
    window = usage.get("seven_day")
    if not isinstance(window, dict):
        return None
    resets = window.get("resets_at")
    if not isinstance(resets, str):
        return None
    return parse_reset_ts(resets)


def _headroom_or(usage: dict | None, *, unknown: float) -> float:
    headroom = oauth.account_headroom(usage) if usage else None
    return unknown if headroom is None else headroom


def _window_pcts(usage: dict | None) -> dict[str, float]:
    if not usage:
        return {}
    found: dict[str, float] = {}
    for label, key in (("5h", "five_hour"), ("7d", "seven_day")):
        window = usage.get(key)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            found[label] = float(window["pct"])
    return found


def _window_text(usage: dict | None) -> str:
    pcts = _window_pcts(usage)
    if not pcts:
        return "usage unknown"
    return " ".join(f"{label} {pct:.0f}%" for label, pct in pcts.items())


def _ref(slot: CodexSlot) -> dict:
    return {"number": slot.number, "email": slot.email}


def _num(slot: CodexSlot | None) -> str:
    return str(slot.number) if slot is not None else "(none)"


def _daemon_pid_label(daemon: DaemonRestartResult) -> str:
    if daemon.previous_pid is not None and daemon.pid is not None:
        return f"PID {daemon.previous_pid} -> {daemon.pid}"
    if daemon.previous_pid is not None:
        return f"PID {daemon.previous_pid}"
    if daemon.pid is not None:
        return f"PID {daemon.pid}"
    return "restarted"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
