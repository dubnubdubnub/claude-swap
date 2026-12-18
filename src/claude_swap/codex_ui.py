"""Saved Codex accounts on the same screens as Claude accounts.

Rows are numbered ``c1``, ``c2``, … so they never collide with Claude's
``1``, ``2``, …. Switching follows ``CodexStore.switch_to`` (running Codex
processes do not block it), and it never runs ``codex logout``.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from claude_swap.codex_accounts import (
    CodexSlot,
    CodexStore,
)
from claude_swap.codex_auto import Measurement, decay_usage, measure_auth_file
from claude_swap.models import AccountSnapshot
from claude_swap.poll_policy import SERVE_TTL_S
from claude_swap.usage_store import UsageEntry

_API_SENTINEL = "api key"
_EXPIRED = "session expired"


def codex_display_number(number: int) -> str:
    return f"c{number}"


def codex_slot_number(display: str) -> int | None:
    """Slot number behind a ``cN`` row, or None when ``display`` is Claude's."""
    if len(display) < 2 or display[0] != "c" or not display[1:].isdigit():
        return None
    return int(display[1:])


def codex_snapshots(
    store: CodexStore,
    *,
    fetch: bool,
    now: float | None = None,
    measure: Callable[..., Measurement] | None = None,
) -> tuple[AccountSnapshot, ...]:
    """One switchable row per saved Codex login. No slots is an empty tuple.

    ``fetch`` reads usage for a slot whose last reading is older than the
    shared serve TTL. The live auth file is not written.
    """
    now = time.time() if now is None else now
    slots = store.slots()
    if not slots:
        return ()
    reader = measure or measure_auth_file
    errors: dict[str, str] = {}
    if fetch:
        for slot in slots:
            if slot.auth_mode == "api":
                continue
            stamp = store.usage_fetched_at(slot.key)
            if stamp is not None and now - stamp < SERVE_TTL_S:
                continue
            measured = reader(slot.auth_path, now)
            if measured.usage is not None:
                store.save_usage(slot.key, measured.usage, fetched_at=now)
                if measured.email and measured.email != slot.email:
                    store.update_email(slot.number, measured.email)
            elif measured.error:
                errors[slot.key] = measured.error
        slots = store.slots()
    active = store.current()
    active_id = active.key if active is not None else None
    return tuple(
        _snapshot(store, slot, active_id=active_id, now=now, error=errors.get(slot.key))
        for slot in slots
    )


def append_codex_snapshots(accounts: tuple, store: CodexStore, *, fetch: bool):
    """Claude rows, then saved Codex rows. An empty roster changes nothing."""
    extra = codex_snapshots(store, fetch=fetch)
    if not extra:
        return accounts
    return accounts + extra


def omit_saved_codex_peers(peers: tuple, accounts: tuple) -> tuple:
    """Drop disk-discovered Codex rows that the roster already shows as ``cN``."""
    saved = {
        acc.org_uuid
        for acc in accounts
        if getattr(acc, "kind", "") == "codex" and acc.org_uuid
    }
    if not saved:
        return peers
    return tuple(
        row
        for row in peers
        if not (row.kind == "codex" and row.org_uuid in saved)
    )


def switch_codex_slot(store: CodexStore, number: int) -> dict:
    slot = store.switch_to(str(number), live_users=store.live_users)
    daemon = store.last_daemon_result
    if daemon is not None and daemon.status == "restarted":
        note = " Restarted Codex daemon; new sessions use it."
    elif daemon is not None and daemon.status == "failed":
        note = (
            f" Failed to restart Codex daemon ({daemon.detail}); "
            "run `codex app-server daemon restart`."
        )
    else:
        note = " Restart Codex to use it."
    result: dict = {
        "switched": True,
        "to": {
            "email": slot.email,
            "number": codex_display_number(slot.number),
        },
        "note": note,
    }
    if daemon is not None:
        result["daemon"] = {
            "status": daemon.status,
            "previousPid": daemon.previous_pid,
            "pid": daemon.pid,
            "detail": daemon.detail,
        }
    return result


def set_codex_disabled(store: CodexStore, number: int, disabled: bool) -> None:
    store.set_disabled(str(number), disabled)


def remove_codex_slot(store: CodexStore, number: int) -> None:
    store.remove(str(number))


def _snapshot(
    store: CodexStore,
    slot: CodexSlot,
    *,
    active_id: str | None,
    now: float,
    error: str | None,
) -> AccountSnapshot:
    if slot.auth_mode == "api":
        usage = UsageEntry(sentinel=_API_SENTINEL, fetched_at=now, age_s=0.0)
        org = "codex · api key"
    else:
        usage = _usage(store, slot, now, error)
        org = "codex"
    return AccountSnapshot(
        number=codex_display_number(slot.number),
        email=slot.email or slot.account_id,
        org_name=org,
        org_uuid=slot.account_id,
        is_active=slot.key == active_id,
        kind="codex",
        switchable=not slot.disabled,
        usage=usage,
        disabled=slot.disabled,
        watched_only=False,
    )


def _usage(
    store: CodexStore, slot: CodexSlot, now: float, error: str | None
) -> UsageEntry:
    cached = store.cached_usage(slot.key)
    fetched_at = store.usage_fetched_at(slot.key)
    if cached:
        age = None if fetched_at is None else max(0.0, now - fetched_at)
        return UsageEntry(
            last_good=decay_usage(cached, now),
            fetched_at=fetched_at,
            age_s=age,
        )
    if error == "expired":
        return UsageEntry(sentinel=_EXPIRED, fetched_at=now, age_s=0.0)
    return UsageEntry(last_error=error or "usage unknown", fetched_at=now, age_s=0.0)
