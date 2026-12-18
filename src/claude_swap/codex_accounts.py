"""Saved Codex CLI logins, and the swap of the one live ``auth.json``.

Codex keeps a single ChatGPT login in ``<CODEX_HOME>/auth.json`` (default
``~/.codex/auth.json``). This module stores a copy of each login under the
cswap backup root and puts one of them back into that live file.

What Codex itself does with ``auth.json`` (codex-rs ``login/src/auth``,
checked against the 0.174 and 0.177 binaries):

- A refresh first reloads ``auth.json`` from disk. If the account id on disk
  is no longer the one the process holds, it refuses to refresh ("signed in
  to another account. Please sign in again") and writes nothing.
- The refreshed tokens are persisted under an exclusive ``flock`` on
  ``<CODEX_HOME>/auth.lock`` with a compare-and-swap: the file is only
  written if it still holds the exact tokens the process refreshed from.
  So a current Codex never writes the old account back over a new login.
- Its refresh network call happens before that lock. If the live file is
  replaced while a refresh is in flight, Codex discards the rotated tokens
  and the refresh token cswap saved for that account is already spent.

How this module copes:

- Refresh tokens are single-use. Before the live file is replaced, its bytes
  are captured onto the slot they belong to, so a refresh Codex wrote is
  kept. A capture never replaces a newer saved credential with an older one
  (``compare_freshness``); when it cannot tell, it keeps both and refuses.
- Writes to the live file hold Codex's own ``auth.lock`` (and the newer
  ``auth.json.lock``), so they never interleave with a Codex commit.
- A switch is deferred while a Codex process on the live home is inside its
  refresh window (access token within ``REFRESH_WINDOW_S`` of expiry), the
  only time a refresh can be in flight. Processes on a private
  ``CODEX_HOME`` (the app's other homes, benchmark clients) are ignored.
- ``reconcile`` runs on every auto tick and ``cswap codex status``. An older
  Codex that does write back unconditionally can put the previous account
  into the live file after a switch; reconcile saves that newer file into
  its own slot and re-applies the selected one.
- ``codex logout`` revokes the refresh token at the server. Nothing here
  invokes it.
- Modern Codex (0.174+) routes interactive sessions through a shared
  ``codex app-server --managed-daemon`` on ``<CODEX_HOME>``. That daemon
  keeps the previous login in memory until restarted, so after swapping the
  live file cswap restarts the running managed daemon for ``live_home``
  (outside the auth locks) and tracks stale daemons in ``live_state.json``.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.fsutil import write_private_atomic
from claude_swap.locking import FileLock
from claude_swap.settings import atomic_write_json

_logger = logging.getLogger("claude-swap")

SCHEMA_VERSION = 2

# Codex refreshes proactively when its access token is within 5 minutes of
# expiry (CHATGPT_ACCESS_TOKEN_REFRESH_WINDOW_MINUTES). Around that moment a
# refresh may be in flight, and replacing the file then loses its rotation.
REFRESH_WINDOW_S = 10 * 60
# Without a parseable access-token expiry Codex refreshes 8 days after
# last_refresh (TOKEN_REFRESH_INTERVAL).
_SCHEDULED_REFRESH_S = 8 * 24 * 3600
_CODEX_LOCK_TIMEOUT_S = 5.0
_DAEMON_RESTART_TIMEOUT_S = 30.0
_DAEMON_CLOCK_SKEW_S = 1.0


class CodexAccountError(ClaudeSwitchError):
    """A Codex roster or swap could not be completed."""


class CodexBusy(CodexAccountError):
    """The live auth file cannot be replaced safely right now."""


class CodexStaleCredential(CodexAccountError):
    """A write would replace a newer credential, or which is newer is unknown."""


@dataclass(frozen=True)
class CodexIdentity:
    account_id: str
    email: str
    auth_mode: str  # "chatgpt" or "api"
    user_id: str = ""

    @property
    def key(self) -> str:
        return f"{self.account_id}|{self.user_id}" if self.user_id else self.account_id


@dataclass(frozen=True)
class CodexSlot:
    number: int
    email: str
    account_id: str
    auth_mode: str
    disabled: bool
    auth_path: Path
    user_id: str = ""

    @property
    def key(self) -> str:
        return f"{self.account_id}|{self.user_id}" if self.user_id else self.account_id


@dataclass(frozen=True)
class ReconcileResult:
    """What ``reconcile`` did. ``action`` is one of:

    ``none`` (no live file or nothing selected), ``in-sync``, ``unmanaged``
    (live login is not saved; left alone), ``reapplied`` (a write-back of
    ``captured`` was saved and ``selected`` put back), ``adopted`` (another
    saved login was put live on purpose and is now the selection).
    """

    action: str
    selected: CodexSlot | None = None
    captured: CodexSlot | None = None
    capture: str = ""  # "saved", "kept-saved", "same", or "" when nothing captured


@dataclass(frozen=True)
class CodexProcess:
    pid: int
    home: str | None  # resolved CODEX_HOME, None when it cannot be read
    uses_live: bool


@dataclass
class ProcessScan:
    processes: list[CodexProcess] = field(default_factory=list)
    unknown: bool = False  # the process list itself could not be read

    @property
    def live_users(self) -> int:
        count = sum(1 for proc in self.processes if proc.uses_live)
        return count + (1 if self.unknown else 0)

    @property
    def private(self) -> int:
        return sum(1 for proc in self.processes if not proc.uses_live)


@dataclass(frozen=True)
class CodexDaemonInfo:
    """Running managed ``codex app-server`` daemon for one ``CODEX_HOME``."""

    pid: int
    started_at: float | None = None


@dataclass(frozen=True)
class DaemonRestartResult:
    """Outcome of syncing the managed ``codex app-server`` daemon.

    ``status`` is one of ``not-running``, ``current``, ``restarted``, or
    ``failed``.
    """

    status: str
    previous_pid: int | None = None
    pid: int | None = None
    started_at: float | None = None
    detail: str = ""


LiveUsers = Callable[[], int]
InspectDaemon = Callable[[Path], CodexDaemonInfo | None]
RestartDaemon = Callable[[Path], DaemonRestartResult]


class CodexStore:
    """Roster of Codex logins plus the live ``auth.json`` they swap into."""

    def __init__(
        self,
        root: Path,
        auth_path: Path,
        *,
        inspect_daemon: InspectDaemon | None = None,
        restart_daemon: RestartDaemon | None = None,
    ):
        self.root = root
        self.auth_path = auth_path
        self._inspect_daemon = inspect_daemon or inspect_codex_daemon
        self._restart_daemon = restart_daemon or restart_codex_daemon
        self.last_daemon_result: DaemonRestartResult | None = None

    @property
    def live_home(self) -> Path:
        return self.auth_path.parent

    @property
    def sequence_path(self) -> Path:
        return self.root / "sequence.json"

    @property
    def usage_path(self) -> Path:
        return self.root / "cache" / "usage.json"

    @property
    def state_path(self) -> Path:
        return self.root / "live_state.json"

    @property
    def conflicts_dir(self) -> Path:
        return self.root / "conflicts"

    def live_users(self) -> int:
        """Codex processes that use this store's live home (unknown counts)."""
        return scan_codex_processes(self.live_home).live_users

    def slots(self) -> list[CodexSlot]:
        # A missing roster is empty. Don't create the directory just to
        # answer that — `cswap auto` asks on every tick.
        if not self.sequence_path.exists():
            return []
        with self._lock():
            return self._slots_unlocked()

    def current(self) -> CodexSlot | None:
        """The slot whose login is in the live file, if it is one of ours."""
        if not self.sequence_path.exists():
            return None
        with self._lock():
            return self._current_unlocked()

    def live_identity(self) -> CodexIdentity | None:
        if not self.auth_path.is_file():
            return None
        return identify(self._read_auth(self.auth_path))

    def add_current(self) -> CodexSlot:
        """Save the live login. The same login updates its existing slot."""
        if not self.auth_path.is_file():
            raise CodexAccountError(
                f"no Codex login at {self.auth_path}. Run `codex login` first."
            )
        return self.add_auth_file(self.auth_path)

    def add_auth_file(self, path: Path, *, force: bool = False) -> CodexSlot:
        """Save ``path`` as a slot. Does not change which login is live.

        Refuses (``CodexStaleCredential``) to replace a saved credential that
        is newer, or when which is newer cannot be told. ``force`` replaces
        anyway; the replaced bytes are kept under ``conflicts/``.
        """
        raw = path.read_bytes()
        identity = identify(self._auth_from_bytes(raw, path))
        if identity is None:
            raise CodexAccountError(
                f"{path} is not a ChatGPT login or an API key Codex auth file"
            )
        with self._lock():
            return self._save_bytes_unlocked(identity, raw, force=force, source=str(path))

    def remove(self, target: str) -> CodexSlot:
        """Drop a saved slot. The live login file is left where it is."""
        with self._lock():
            slot = self._resolve_unlocked(target)
            sequence = self._read_sequence_unlocked()
            sequence["slots"] = [
                row for row in sequence["slots"] if row.get("number") != slot.number
            ]
            self._write_sequence_unlocked(sequence)
            # Loud: a failed delete would leave a saved credential on disk
            # after the roster says it is gone.
            if slot.auth_path.parent.exists():
                shutil.rmtree(slot.auth_path.parent)
            self._drop_usage_unlocked(slot.key)
            state = self._read_state_unlocked()
            if state.get("selected") == slot.key:
                self._write_state_unlocked({})
            return slot

    def set_disabled(self, target: str, disabled: bool) -> CodexSlot:
        with self._lock():
            slot = self._resolve_unlocked(target)
            sequence = self._read_sequence_unlocked()
            for row in sequence["slots"]:
                if row.get("number") == slot.number:
                    row["disabled"] = disabled
            self._write_sequence_unlocked(sequence)
            return self._slot_from_row(self._row_unlocked(slot.number))

    def switch_to(self, target: str, *, live_users: LiveUsers) -> CodexSlot:
        """Make ``target`` the live login.

        Running Codex processes do not block this. It refuses when the live
        file holds a login that is not saved (that write would discard it),
        when capturing the live file hits a freshness conflict, and while a
        process on the live home may have a refresh in flight. After releasing
        locks, any running managed ``app-server`` daemon on ``live_home`` is
        restarted so new sessions load the new login immediately.
        """
        with self._lock():
            slot = self._resolve_unlocked(target)
            changed = self._install_unlocked(slot, live_users=live_users)
        self.sync_daemon(force=changed)
        return slot

    def rotate(self, *, live_users: LiveUsers) -> CodexSlot:
        """Switch to the next slot that is allowed into rotation."""
        with self._lock():
            slots = [slot for slot in self._slots_unlocked() if not slot.disabled]
            if not slots:
                raise CodexAccountError("no Codex accounts to rotate")
            current = self._current_unlocked()
            if current is None or current not in slots:
                chosen = slots[0]
            else:
                index = slots.index(current)
                chosen = slots[(index + 1) % len(slots)]
                if chosen.number == current.number:
                    raise CodexAccountError(
                        f"slot {current.number} is the only Codex account in rotation"
                    )
            changed = self._install_unlocked(chosen, live_users=live_users)
        self.sync_daemon(force=changed)
        return chosen

    def stale_daemon(self) -> CodexDaemonInfo | None:
        """Return the running managed daemon if it predates the active switch."""
        if not self.sequence_path.exists():
            return None
        daemon = self._inspect_daemon(self.live_home)
        if daemon is None:
            return None
        with self._lock():
            state = self._read_state_unlocked()
        return daemon if _daemon_is_stale(daemon, state) else None

    def sync_daemon(self, *, force: bool = False) -> DaemonRestartResult:
        """Restart the managed ``app-server`` daemon if it holds an old login.

        Always runs outside ``_codex_lock`` and ``_lock`` so the restarted
        daemon can read ``auth.json`` without deadlocking and roster reads
        stay responsive during graceful drain.
        """
        daemon = self._inspect_daemon(self.live_home)
        if daemon is None:
            if self.sequence_path.exists():
                with self._lock():
                    state = self._read_state_unlocked()
                    if state.get("daemonNeedsRestart"):
                        state["daemonNeedsRestart"] = False
                        state.pop("daemonStalePid", None)
                        self._write_state_unlocked(state)
            result = DaemonRestartResult("not-running")
            self.last_daemon_result = result
            return result

        with self._lock():
            state = self._read_state_unlocked() if self.sequence_path.exists() else {}
            before_at = state.get("at")
            if not force and not _daemon_is_stale(daemon, state):
                if state.get("daemonNeedsRestart"):
                    state["daemonNeedsRestart"] = False
                    state["daemonSyncedPid"] = daemon.pid
                    if daemon.started_at is not None:
                        state["daemonSyncedAt"] = daemon.started_at
                    state.pop("daemonStalePid", None)
                    self._write_state_unlocked(state)
                result = DaemonRestartResult(
                    "current", pid=daemon.pid, started_at=daemon.started_at
                )
                self.last_daemon_result = result
                return result

        result = self._restart_daemon(self.live_home)
        if self.sequence_path.exists():
            with self._lock():
                current_state = self._read_state_unlocked()
                # Only update daemon-sync flags if no concurrent switch moved `at`.
                if current_state.get("at") == before_at:
                    if result.status == "restarted":
                        current_state["daemonNeedsRestart"] = False
                        current_state.pop("daemonStalePid", None)
                        if result.pid is not None:
                            current_state["daemonSyncedPid"] = result.pid
                        if result.started_at is not None:
                            current_state["daemonSyncedAt"] = result.started_at
                    elif result.status == "not-running":
                        current_state["daemonNeedsRestart"] = False
                        current_state.pop("daemonStalePid", None)
                    elif result.status == "failed":
                        current_state["daemonNeedsRestart"] = True
                        current_state["daemonStalePid"] = (
                            result.previous_pid if result.previous_pid is not None else daemon.pid
                        )
                    self._write_state_unlocked(current_state)
        self.last_daemon_result = result
        return result

    def stash_live(self) -> CodexSlot | None:
        """Capture the live file onto its slot, if the login is one we saved.

        Never writes the live file. Never replaces a newer saved credential;
        an undecidable one is kept under ``conflicts/`` and raises.
        """
        if not self.sequence_path.exists():
            return None
        with self._lock(), self._codex_lock():
            if not self.auth_path.is_file():
                return None
            raw = self.auth_path.read_bytes()
            identity = identify(self._auth_from_bytes(raw, self.auth_path))
            if identity is None:
                return None
            slot = self._owner_unlocked(identity)
            if slot is None:
                return None
            self._capture_unlocked(slot, identity, raw)
            return slot

    def reconcile(self, *, dry_run: bool = False) -> ReconcileResult:
        """Bring the live file back in line with the selected slot.

        Captures the live file onto its own slot (freshness-guarded). If it
        is the previous account written back by a running Codex after a
        switch, the selected slot is put back. If it is another saved login
        put there on purpose (a fresh ``codex login``, or a switch made
        outside cswap), that login becomes the selection.
        """
        if not self.sequence_path.exists():
            return ReconcileResult("none")
        with self._lock(), self._codex_lock():
            return self._reconcile_unlocked(dry_run=dry_run)

    def detach_live_for_login(self, *, live_users: LiveUsers) -> int | None:
        """Remove the live auth file so ``codex login`` can write a new one.

        The previous login stays in its slot. This does not call
        ``codex logout``. Refuses when the live login has never been saved,
        and when a Codex process uses the live home (``cswap codex login``
        then logs in beside it instead).
        """
        with self._lock():
            if live_users() > 0:
                raise CodexBusy(
                    "a Codex process uses the live home. Quit it before "
                    "detaching the live login."
                )
            with self._codex_lock():
                if not self.auth_path.is_file():
                    return None
                raw = self.auth_path.read_bytes()
                identity = identify(self._auth_from_bytes(raw, self.auth_path))
                if identity is None:
                    raise CodexAccountError(
                        f"{self.auth_path} is not a saved Codex login. "
                        "cswap will not delete it."
                    )
                slot = self._owner_unlocked(identity)
                if slot is None:
                    raise CodexAccountError(
                        "the live Codex login is not saved. Run `cswap codex add` "
                        "first. cswap will not delete an unsaved login, and it "
                        "does not run `codex logout`."
                    )
                self._capture_unlocked(slot, identity, raw)
                self.auth_path.unlink()
                self._write_state_unlocked({})
                return slot.number

    def cached_usage(self, key: str) -> dict | None:
        with self._lock():
            row = self._read_usage_unlocked().get(key)
        if not isinstance(row, dict):
            return None
        usage = row.get("usage")
        return usage if isinstance(usage, dict) else None

    def save_usage(
        self, key: str, usage: dict, *, fetched_at: float | None = None
    ) -> None:
        with self._lock():
            cache = self._read_usage_unlocked()
            cache[key] = {
                "usage": usage,
                "fetchedAt": time.time() if fetched_at is None else fetched_at,
            }
            self._write_usage_unlocked(cache)

    def usage_fetched_at(self, key: str) -> float | None:
        with self._lock():
            row = self._read_usage_unlocked().get(key)
        if not isinstance(row, dict):
            return None
        stamp = row.get("fetchedAt")
        return float(stamp) if isinstance(stamp, (int, float)) else None

    def update_email(self, number: int, email: str) -> None:
        with self._lock():
            sequence = self._read_sequence_unlocked()
            for row in sequence["slots"]:
                if row.get("number") == number:
                    row["email"] = email
            self._write_sequence_unlocked(sequence)

    # -- internals ----------------------------------------------------------

    def _lock(self) -> FileLock:
        return FileLock(self.root / ".lock")

    @contextmanager
    def _codex_lock(self) -> Iterator[None]:
        """Hold Codex's own commit locks on the live home.

        Codex 0.174+ takes ``auth.lock`` around every read-compare-write of
        ``auth.json``; newer builds also take ``auth.json.lock``, in that
        order. Holding both means a Codex commit is never half-seen.
        """
        home = self.live_home
        if sys.platform == "win32" or not home.is_dir():
            yield
            return
        import fcntl

        fds: list[int] = []
        try:
            for name in ("auth.lock", "auth.json.lock"):
                fd = os.open(str(home / name), os.O_RDWR | os.O_CREAT, 0o600)
                fds.append(fd)
                deadline = time.monotonic() + _CODEX_LOCK_TIMEOUT_S
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() > deadline:
                            raise CodexBusy(
                                f"Codex holds {home / name}; try again shortly"
                            ) from None
                        time.sleep(0.02)
            yield
        finally:
            for fd in reversed(fds):
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _slots_unlocked(self) -> list[CodexSlot]:
        rows = []
        for row in self._read_sequence_unlocked()["slots"]:
            if isinstance(row, dict) and isinstance(row.get("number"), int):
                rows.append(self._slot_from_row(row))
        return sorted(rows, key=lambda slot: slot.number)

    def _slot_from_row(self, row: dict) -> CodexSlot:
        number = row["number"]
        return CodexSlot(
            number=number,
            email=row["email"] if isinstance(row.get("email"), str) else "",
            account_id=row.get("accountId") if isinstance(row.get("accountId"), str) else "",
            auth_mode=row.get("authMode") if isinstance(row.get("authMode"), str) else "chatgpt",
            disabled=row.get("disabled") is True,
            auth_path=self.root / "accounts" / str(number) / "auth.json",
            user_id=row.get("userId") if isinstance(row.get("userId"), str) else "",
        )

    def _row_unlocked(self, number: int) -> dict:
        for row in self._read_sequence_unlocked()["slots"]:
            if isinstance(row, dict) and row.get("number") == number:
                return row
        raise CodexAccountError(f"no Codex slot {number}")

    def _owner_unlocked(self, identity: CodexIdentity) -> CodexSlot | None:
        """The slot holding ``identity``'s login.

        Account id and user id must both match. A slot without a user id
        (a legacy row whose saved file is gone) matches on the account only
        when it is the only candidate. More than one candidate raises.
        """
        slots = self._slots_unlocked()
        exact = [
            slot
            for slot in slots
            if slot.account_id == identity.account_id and slot.user_id == identity.user_id
        ]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            raise CodexAccountError(
                f"Codex slots {', '.join(str(s.number) for s in exact)} hold the "
                "same login. Remove the duplicate with `cswap codex remove`."
            )
        loose = [
            slot
            for slot in slots
            if slot.account_id == identity.account_id
            and (not slot.user_id or not identity.user_id)
        ]
        if len(loose) == 1:
            return loose[0]
        if len(loose) > 1:
            raise CodexAccountError(
                "the login cannot be told apart from Codex slots "
                f"{', '.join(str(s.number) for s in loose)} (same workspace, "
                "no user id in the token). cswap will not guess."
            )
        return None

    def _current_unlocked(self) -> CodexSlot | None:
        if not self.auth_path.is_file():
            return None
        identity = identify(self._read_auth(self.auth_path))
        if identity is None:
            return None
        return self._owner_unlocked(identity)

    def _resolve_unlocked(self, target: str) -> CodexSlot:
        text = target.strip()
        slots = self._slots_unlocked()
        if not text:
            raise CodexAccountError("missing Codex account")
        if text.isdigit():
            number = int(text)
            for slot in slots:
                if slot.number == number:
                    return slot
            raise CodexAccountError(f"no Codex slot {text}")
        folded = text.lower()
        matches = [
            slot
            for slot in slots
            if slot.email.lower() == folded or slot.account_id == text or slot.key == text
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise CodexAccountError(f"no Codex account matches {target}")
        raise CodexAccountError(
            f"{target} matches more than one Codex slot; use the slot number"
        )

    def _save_bytes_unlocked(
        self,
        identity: CodexIdentity,
        raw: bytes,
        *,
        force: bool = False,
        source: str = "",
    ) -> CodexSlot:
        sequence = self._read_sequence_unlocked()
        owner = self._owner_unlocked(identity)
        if owner is None:
            numbers = [
                row["number"]
                for row in sequence["slots"]
                if isinstance(row, dict) and isinstance(row.get("number"), int)
            ]
            row = {
                "number": max(numbers, default=0) + 1,
                "email": identity.email,
                "accountId": identity.account_id,
                "userId": identity.user_id,
                "authMode": identity.auth_mode,
                "disabled": False,
            }
            sequence["slots"].append(row)
            slot = self._slot_from_row(row)
            # Secret first, roster second: a crash between them leaves an
            # orphan file, never a roster row pointing at nothing.
            self._write_secret(slot.auth_path, raw)
            self._write_sequence_unlocked(sequence)
            return slot
        if not force:
            self._capture_unlocked(owner, identity, raw, source=source)
        else:
            if owner.auth_path.is_file():
                self._keep_conflict(owner, owner.auth_path.read_bytes())
            self._write_secret(owner.auth_path, raw)
            self._update_row_unlocked(owner.number, identity)
        return self._slot_from_row(self._row_unlocked(owner.number))

    def _update_row_unlocked(self, number: int, identity: CodexIdentity) -> None:
        sequence = self._read_sequence_unlocked()
        for row in sequence["slots"]:
            if isinstance(row, dict) and row.get("number") == number:
                if identity.email:
                    row["email"] = identity.email
                if identity.user_id:
                    row["userId"] = identity.user_id
                row["authMode"] = identity.auth_mode
        self._write_sequence_unlocked(sequence)

    def _capture_unlocked(
        self,
        slot: CodexSlot,
        identity: CodexIdentity,
        raw: bytes,
        *,
        source: str = "",
    ) -> str:
        """Put ``raw`` into ``slot`` unless the saved copy is newer.

        Returns ``saved`` (written), ``same`` (identical tokens), or
        ``kept-saved`` (the saved copy is newer; ``raw`` was older and is
        dropped). Undecidable keeps ``raw`` under ``conflicts/`` and raises.
        """
        saved = slot.auth_path.read_bytes() if slot.auth_path.is_file() else None
        verdict = "newer"
        if saved is not None:
            if saved == raw:
                verdict = "same"
            else:
                verdict = compare_freshness(
                    self._auth_from_bytes(raw, Path(source or "live auth.json")),
                    self._auth_from_bytes(saved, slot.auth_path),
                )
        if verdict == "older":
            where = source or str(self.auth_path)
            if source:
                raise CodexStaleCredential(
                    f"{where} is older than the login saved in Codex slot "
                    f"{slot.number}. Saving it would bring back a used refresh "
                    "token; the saved one was kept."
                )
            _logger.info("Codex slot %s already holds a newer login than %s", slot.number, where)
            return "kept-saved"
        if verdict == "unknown":
            kept = self._keep_conflict(slot, raw)
            raise CodexStaleCredential(
                f"cannot tell whether {source or self.auth_path} or the login saved in "
                f"Codex slot {slot.number} is newer (no usable last_refresh / token "
                f"times). Both are kept: the saved one in the slot, the other at "
                f"{kept}. Check which works, then `cswap codex import --force <file>`."
            )
        if verdict != "same" or saved != raw:
            self._write_secret(slot.auth_path, raw)
        if verdict == "newer" or not slot.user_id:
            self._update_row_unlocked(slot.number, identity)
        return "same" if verdict == "same" else "saved"

    def _keep_conflict(self, slot: CodexSlot, raw: bytes) -> Path:
        digest = hashlib.sha256(raw).hexdigest()[:16]
        path = self.conflicts_dir / f"slot{slot.number}-{digest}.json"
        if not path.exists():
            self.conflicts_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform != "win32":
                os.chmod(self.conflicts_dir, 0o700)
            self._write_secret(path, raw)
        return path

    def _install_unlocked(self, slot: CodexSlot, *, live_users: LiveUsers) -> bool:
        if not slot.auth_path.is_file():
            raise CodexAccountError(
                f"slot {slot.number} has no saved auth file. Run `cswap codex add` "
                "again while logged in as that account."
            )
        with self._codex_lock():
            live = self.auth_path.read_bytes() if self.auth_path.is_file() else None
            owner: CodexSlot | None = None
            live_doc: dict | None = None
            if live is not None:
                live_doc = self._auth_from_bytes(live, self.auth_path)
                identity = identify(live_doc)
                if identity is None:
                    raise CodexAccountError(
                        f"{self.auth_path} is not a Codex login cswap understands. "
                        "It was left unchanged."
                    )
                owner = self._owner_unlocked(identity)
                if owner is None:
                    raise CodexAccountError(
                        "the live Codex login is not saved. Run `cswap codex add` "
                        "before switching, or this login would be overwritten."
                    )
                if (
                    owner.number != slot.number
                    and refresh_due(live_doc, time.time())
                    and live_users() > 0
                ):
                    raise CodexBusy(
                        "a Codex process on the live home is due to refresh its "
                        "token (access token within "
                        f"{REFRESH_WINDOW_S // 60} min of expiry). Switching now "
                        "could lose that refresh; the next tick will retry."
                    )
                self._capture_unlocked(owner, identity, live)
            raw = slot.auth_path.read_bytes()
            if live == raw:
                state = self._read_state_unlocked()
                if state.get("selected") != slot.key:
                    self._write_state_unlocked(
                        {
                            "selected": slot.key,
                            "selectedNumber": slot.number,
                            "previous": None,
                            "at": time.time(),
                        }
                    )
                return False
            # Intent first: if the live write below never happens, reconcile
            # sees the previous login with this selection and finishes it.
            self._write_state_unlocked(
                {
                    "selected": slot.key,
                    "selectedNumber": slot.number,
                    "previous": owner.key if owner and owner.number != slot.number else None,
                    "at": time.time(),
                    "daemonNeedsRestart": True,
                }
            )
            self._write_secret(self.auth_path, raw, follow_symlink=True)
            return True

    def _reconcile_unlocked(self, *, dry_run: bool) -> ReconcileResult:
        state = self._read_state_unlocked()
        selected = None
        if isinstance(state.get("selected"), str):
            selected = next(
                (s for s in self._slots_unlocked() if s.key == state["selected"]), None
            )
        if not self.auth_path.is_file():
            return ReconcileResult("none", selected=selected)
        raw = self.auth_path.read_bytes()
        doc = self._auth_from_bytes(raw, self.auth_path)
        identity = identify(doc)
        if identity is None:
            raise CodexAccountError(
                f"{self.auth_path} is not a Codex login cswap understands"
            )
        owner = self._owner_unlocked(identity)
        if owner is None:
            return ReconcileResult("unmanaged", selected=selected)
        saved_before = (
            self._auth_from_bytes(owner.auth_path.read_bytes(), owner.auth_path)
            if owner.auth_path.is_file()
            else None
        )
        if dry_run:
            capture = ""
        else:
            capture = self._capture_unlocked(owner, identity, raw)
        if selected is None or owner.number == selected.number:
            if selected is None and not dry_run:
                self._write_state_unlocked(
                    {"selected": owner.key, "selectedNumber": owner.number,
                     "previous": None, "at": time.time()}
                )
            return ReconcileResult("in-sync", selected=owner, captured=owner, capture=capture)

        live_owner = _owner_digest(doc)
        fresh_login = (
            live_owner is not None
            and saved_before is not None
            and _owner_digest(saved_before) is not None
            and _owner_digest(saved_before) != live_owner
        )
        write_back = state.get("previous") == owner.key and not fresh_login
        if not write_back:
            if not dry_run:
                self._write_state_unlocked(
                    {"selected": owner.key, "selectedNumber": owner.number,
                     "previous": None, "at": time.time()}
                )
            return ReconcileResult("adopted", selected=owner, captured=owner, capture=capture)
        if not selected.auth_path.is_file():
            raise CodexAccountError(
                f"Codex slot {selected.number} is selected but its saved file is gone"
            )
        if not dry_run:
            target = selected.auth_path.read_bytes()
            # The file we read under the lock is the one we captured; nothing
            # newer can have landed since (Codex commits need auth.lock).
            self._write_state_unlocked(
                {
                    "selected": selected.key,
                    "selectedNumber": selected.number,
                    "previous": owner.key,
                    "at": time.time(),
                    "daemonNeedsRestart": True,
                }
            )
            self._write_secret(self.auth_path, target, follow_symlink=True)
        return ReconcileResult("reapplied", selected=selected, captured=owner, capture=capture)

    def _read_state_unlocked(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise CodexAccountError(
                f"Codex state {self.state_path.name} is unreadable ({type(error).__name__})"
            ) from error
        return data if isinstance(data, dict) else {}

    def _write_state_unlocked(self, state: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.state_path, {"schemaVersion": 1, **state})

    def _read_sequence_unlocked(self) -> dict:
        path = self.sequence_path
        if not path.exists():
            return {"schemaVersion": SCHEMA_VERSION, "slots": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise CodexAccountError(
                f"Codex roster {path.name} is unreadable ({type(error).__name__})"
            ) from error
        if not isinstance(data, dict) or not isinstance(data.get("slots"), list):
            raise CodexAccountError(f"Codex roster {path.name} is not a slot list")
        version = data.get("schemaVersion", 1)
        if isinstance(version, bool) or not isinstance(version, int) or version < 2:
            data = self._migrate_v1_unlocked(data)
        return data

    def _migrate_v1_unlocked(self, data: dict) -> dict:
        """v1 keyed slots by workspace only. Add each slot's user id.

        The user id is read from the slot's own saved file. A slot whose
        file is missing or carries no user id keeps an empty one and still
        matches its workspace while it is the only such slot. Usage cached
        under the bare account id moves to the new key when exactly one
        slot has that account. Nothing is deleted.
        """
        moves: dict[str, str] = {}
        counts: dict[str, int] = {}
        for row in data["slots"]:
            if isinstance(row, dict) and isinstance(row.get("accountId"), str):
                counts[row["accountId"]] = counts.get(row["accountId"], 0) + 1
        for row in data["slots"]:
            if not isinstance(row, dict) or not isinstance(row.get("number"), int):
                continue
            if row.get("userId"):
                continue
            path = self.root / "accounts" / str(row["number"]) / "auth.json"
            identity = None
            try:
                identity = identify(json.loads(path.read_bytes()))
            except (OSError, ValueError):
                identity = None
            if identity is not None and identity.user_id:
                row["userId"] = identity.user_id
                account = row.get("accountId")
                if isinstance(account, str) and counts.get(account) == 1:
                    moves[account] = identity.key
        data["schemaVersion"] = SCHEMA_VERSION
        self._write_sequence_unlocked(data)
        if moves:
            usage = self._read_usage_unlocked()
            changed = False
            for old, new in moves.items():
                if old in usage and new not in usage:
                    usage[new] = usage.pop(old)
                    changed = True
            if changed:
                self._write_usage_unlocked(usage)
        return data

    def _write_sequence_unlocked(self, sequence: dict) -> None:
        sequence["schemaVersion"] = SCHEMA_VERSION
        self.root.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(self.root, 0o700)
        atomic_write_json(self.sequence_path, sequence)

    def _read_usage_unlocked(self) -> dict:
        path = self.usage_path
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            _logger.warning("Codex usage cache is unreadable; ignoring it")
            return {}
        accounts = data.get("accounts") if isinstance(data, dict) else None
        return accounts if isinstance(accounts, dict) else {}

    def _write_usage_unlocked(self, accounts: dict) -> None:
        self.usage_path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(self.usage_path.parent, 0o700)
        atomic_write_json(
            self.usage_path,
            {"schemaVersion": SCHEMA_VERSION, "accounts": accounts},
        )

    def _drop_usage_unlocked(self, key: str) -> None:
        accounts = self._read_usage_unlocked()
        if key not in accounts:
            return
        del accounts[key]
        self._write_usage_unlocked(accounts)

    def _read_auth(self, path: Path) -> dict:
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise CodexAccountError(
                f"cannot read {path} ({type(error).__name__})"
            ) from error
        return self._auth_from_bytes(raw, path)

    def _auth_from_bytes(self, raw: bytes, path: Path) -> dict:
        try:
            data = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError) as error:
            raise CodexAccountError(
                f"cannot read {path} ({type(error).__name__})"
            ) from error
        if not isinstance(data, dict):
            raise CodexAccountError(f"{path} is not a JSON object")
        return data

    def _write_secret(self, path: Path, data: bytes, *, follow_symlink: bool = False) -> None:
        """Write ``data`` as mode 0600, atomically, inside a private slot dir.

        A rename onto a symlink replaces the link. ``follow_symlink`` writes
        the target instead, which is what the live ``auth.json`` needs when
        a dotfiles setup points it elsewhere. Directories under the roster
        are made 0700; the live home's directory is left as it is.
        """
        if self.root in path.parents:
            path.parent.mkdir(parents=True, exist_ok=True)
            if sys.platform != "win32":
                os.chmod(path.parent, 0o700)
        write_private_atomic(path, data, follow_symlink=follow_symlink, prefix=".auth-")


def open_store(backup_dir: Path) -> CodexStore:
    """Roster under ``backup_dir / codex``, live file from ``CODEX_HOME``."""
    return CodexStore(backup_dir / "codex", live_codex_home() / "auth.json")


def live_codex_home() -> Path:
    env = os.environ.get("CODEX_HOME")
    return Path(env).expanduser() if env else Path.home() / ".codex"


def identify(data: dict) -> CodexIdentity | None:
    """Account identity from an auth document. Never returns token material.

    The user id comes from the id_token claims Codex itself reads
    (``https://api.openai.com/auth`` ``chatgpt_user_id`` or ``user_id``),
    falling back to the access token. Two logins in one ChatGPT workspace
    share the account id and differ here.
    """
    if data.get("auth_mode") == "chatgpt" or (
        isinstance(data.get("tokens"), dict) and not data.get("OPENAI_API_KEY")
    ):
        tokens = data.get("tokens")
        tokens = tokens if isinstance(tokens, dict) else {}
        account_id = _text(tokens.get("account_id"))
        email = ""
        user_id = ""
        for token in (tokens.get("id_token"), tokens.get("access_token")):
            payload = _jwt_payload(token)
            if account_id is None:
                account_id = _nested_text(payload, "chatgpt_account_id")
            if not email:
                email = _nested_email(payload) or ""
            if not user_id:
                user_id = (
                    _nested_text(payload, "chatgpt_user_id")
                    or _nested_text(payload, "user_id")
                    or ""
                )
        if not account_id:
            return None
        return CodexIdentity(
            account_id=account_id, email=email, auth_mode="chatgpt", user_id=user_id
        )
    key = data.get("OPENAI_API_KEY")
    if isinstance(key, str) and key.strip():
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        return CodexIdentity(account_id=f"api:{digest}", email="", auth_mode="api")
    return None


@dataclass(frozen=True)
class Freshness:
    last_refresh: float | None
    issued_at: float | None
    expires_at: float | None


def freshness(data: dict) -> Freshness:
    """When this credential was minted, from fields Codex writes.

    ``last_refresh`` is set by Codex on every login and refresh; the access
    token's ``iat``/``exp`` move with every refresh. No token text leaves
    this function.
    """
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    payload = _jwt_payload(tokens.get("access_token"))
    return Freshness(
        last_refresh=_rfc3339(data.get("last_refresh")),
        issued_at=_number(payload.get("iat")),
        expires_at=_number(payload.get("exp")),
    )


def compare_freshness(candidate: dict, existing: dict) -> str:
    """``same``, ``newer``, ``older`` or ``unknown`` for ``candidate`` vs ``existing``.

    Same tokens are ``same``. Otherwise every available signal (last_refresh,
    access-token iat, access-token exp) must point the same way; signals that
    disagree, or none at all, are ``unknown``.
    """
    if _token_pair(candidate) == _token_pair(existing):
        return "same"
    a, b = freshness(candidate), freshness(existing)
    signs = set()
    for x, y in (
        (a.last_refresh, b.last_refresh),
        (a.issued_at, b.issued_at),
        (a.expires_at, b.expires_at),
    ):
        if x is None or y is None or x == y:
            continue
        signs.add(1 if x > y else -1)
    if signs == {1}:
        return "newer"
    if signs == {-1}:
        return "older"
    return "unknown"


def refresh_due(data: dict, now: float, window: float = REFRESH_WINDOW_S) -> bool:
    """Could a Codex holding ``data`` be refreshing it about now?

    Codex refreshes 5 minutes before access-token expiry (or 8 days after
    ``last_refresh`` when there is no expiry). Past ``window`` beyond that
    point, an active process would already have refreshed, so an idle one
    does not hold the switch forever.
    """
    if not isinstance(data.get("tokens"), dict):
        return False
    point = freshness(data).expires_at
    if point is None:
        refreshed = freshness(data).last_refresh
        if refreshed is None:
            return False
        point = refreshed + _SCHEDULED_REFRESH_S
    return point - window <= now <= point + window


def _token_pair(data: dict) -> tuple:
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    return (
        tokens.get("refresh_token"),
        tokens.get("access_token"),
        data.get("OPENAI_API_KEY"),
    )


def _owner_digest(data: dict | None) -> str | None:
    """Digest of Codex's ``login_owner_id`` (kept across refreshes, new per login)."""
    if not data:
        return None
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    owner = _text(tokens.get("login_owner_id"))
    if owner is None:
        return None
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()[:16]


# -- process detection -------------------------------------------------------


def scan_codex_processes(
    live_home: Path,
    *,
    list_processes: Callable[[], list[tuple[int, str]] | None] | None = None,
    read_env: Callable[[int], dict[str, str] | None] | None = None,
) -> ProcessScan:
    """Running ``codex`` processes, split by whether they use ``live_home``.

    A process uses the live home when its ``CODEX_HOME`` (or ``$HOME/.codex``
    when unset) resolves to it. A process whose environment cannot be read
    counts as using it, and so does a process list that cannot be read.
    Only the current user's processes are listed: no other user can write
    this user's 0600 ``auth.json``.
    """
    lister = list_processes or _list_codex_processes
    reader = read_env or _read_process_env
    listed = lister()
    if listed is None:
        return ProcessScan(unknown=True)
    live = _resolved(live_home)
    scan = ProcessScan()
    for pid, _name in listed:
        if pid == os.getpid():
            continue
        env = reader(pid)
        home = _process_codex_home(env)
        uses_live = home is None or _resolved(Path(home)) == live
        scan.processes.append(CodexProcess(pid=pid, home=home, uses_live=uses_live))
    return scan


def live_home_users(live_home: Path) -> int:
    return scan_codex_processes(live_home).live_users


def codex_is_running() -> bool:
    """True when a Codex process uses the live ``CODEX_HOME``, or that is unknown."""
    return live_home_users(live_codex_home()) > 0


def _process_codex_home(env: dict[str, str] | None) -> str | None:
    if env is None:
        return None
    value = env.get("CODEX_HOME")
    if value:
        if value.startswith("~"):
            home = env.get("HOME")
            if not home:
                return None
            value = home + value[1:]
        # Relative to that process's working directory, which we do not know.
        return value if os.path.isabs(value) else None
    home = env.get("HOME") or str(Path.home())
    return str(Path(home) / ".codex")


def _resolved(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def _list_codex_processes() -> list[tuple[int, str]] | None:
    """(pid, executable) of this user's processes named ``codex``, or None."""
    try:
        if sys.platform == "win32":
            completed = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq codex.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if completed.returncode != 0:
                return None
            found = []
            for line in completed.stdout.splitlines():
                cells = [c.strip('"') for c in line.split('","')]
                if len(cells) > 1 and cells[0].lower() == "codex.exe" and cells[1].isdigit():
                    found.append((int(cells[1]), cells[0]))
            return found
        completed = subprocess.run(
            ["ps", "-ax", "-o", "pid=,uid=,comm="],
            capture_output=True, text=True, timeout=5, check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    me = os.getuid()
    found = []
    for line in completed.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        if int(parts[1]) != me:
            continue
        if os.path.basename(parts[2].strip()).lower() == "codex":
            found.append((int(parts[0]), parts[2].strip()))
    return found


_ENV_KEYS = ("CODEX_HOME", "HOME")


def _read_process_env(pid: int) -> dict[str, str] | None:
    """``CODEX_HOME`` and ``HOME`` from another process, or None if unreadable.

    Only those two variables are kept; the rest of the environment (which
    may hold API keys) is dropped without being logged or returned.
    """
    if sys.platform == "darwin":
        blob = _darwin_procargs(pid)
        return None if blob is None else _env_from_procargs(blob)
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            return None
        return _pick_env(raw.split(b"\0"))
    return None


def _darwin_procargs(pid: int) -> bytes | None:
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        argmax = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(argmax))
        mib = (ctypes.c_int * 2)(1, 8)  # CTL_KERN, KERN_ARGMAX
        if libc.sysctl(mib, 2, ctypes.byref(argmax), ctypes.byref(size), None, 0) != 0:
            return None
        buffer = ctypes.create_string_buffer(argmax.value)
        size = ctypes.c_size_t(argmax.value)
        mib3 = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        if libc.sysctl(mib3, 3, buffer, ctypes.byref(size), None, 0) != 0:
            return None
        return buffer.raw[: size.value]
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _env_from_procargs(blob: bytes) -> dict[str, str] | None:
    """Parse KERN_PROCARGS2: argc, exec path, padding, argv, then envp."""
    if len(blob) < 4:
        return None
    argc = int.from_bytes(blob[:4], sys.byteorder)
    rest = blob[4:]
    end = rest.find(b"\0")
    if end < 0:
        return None
    position = end
    while position < len(rest) and rest[position] == 0:
        position += 1
    strings = rest[position:].split(b"\0")
    if len(strings) < argc:
        return None
    return _pick_env(strings[argc:])


def _pick_env(items: list[bytes]) -> dict[str, str]:
    found: dict[str, str] = {}
    for item in items:
        if not item:
            break
        name, sep, value = item.partition(b"=")
        if not sep:
            continue
        key = name.decode("utf-8", "replace")
        if key in _ENV_KEYS:
            found[key] = value.decode("utf-8", "replace")
    return found


def find_codex() -> str:
    binary = shutil.which("codex")
    if not binary:
        raise CodexAccountError("codex was not found on PATH")
    return binary


def find_codex_for_home(live_home: Path) -> str | None:
    """Locate a ``codex`` executable for ``live_home``, even under launchd's PATH."""
    binary = shutil.which("codex")
    if binary:
        return binary
    candidates = (
        live_home / "packages" / "standalone" / "current" / "bin" / "codex",
        live_home / "packages" / "app-server-daemon" / "current" / "bin" / "codex",
        Path.home() / ".local" / "bin" / "codex",
    )
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _daemon_pid_files(live_home: Path) -> tuple[Path, ...]:
    daemon_dir = live_home / "app-server-daemon"
    return (
        daemon_dir / "daemon.pid",
        daemon_dir / "app-server.pid",
    )


def _read_daemon_pid_record(path: Path) -> CodexDaemonInfo | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        _logger.warning("Codex daemon pid file %s is unreadable (%s)", path, type(error).__name__)
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    started_at: float | None = None
    identity = data.get("processIdentity")
    if isinstance(identity, dict):
        secs = _number(identity.get("startSeconds"))
        if secs is not None:
            micros = _number(identity.get("startMicroseconds")) or 0.0
            started_at = secs + micros / 1_000_000.0
    return CodexDaemonInfo(pid=pid, started_at=started_at)


def _pid_is_alive(
    pid: int,
    *,
    list_processes: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> bool:
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
    lister = list_processes or _list_codex_processes
    listed = lister()
    if listed is not None:
        return any(proc_pid == pid for proc_pid, _name in listed)
    return sys.platform != "win32"


def inspect_codex_daemon(
    live_home: Path,
    *,
    list_processes: Callable[[], list[tuple[int, str]] | None] | None = None,
    pid_alive: Callable[[int], bool] | None = None,
) -> CodexDaemonInfo | None:
    """Return the live managed ``app-server`` daemon for ``live_home``, or None."""
    for path in _daemon_pid_files(live_home):
        info = _read_daemon_pid_record(path)
        if info is None:
            continue
        alive = (
            pid_alive(info.pid)
            if pid_alive is not None
            else _pid_is_alive(info.pid, list_processes=list_processes)
        )
        if alive:
            return info
    return None


def codex_daemon_pids(live_home: Path) -> set[int]:
    """PIDs belonging to ``live_home``'s managed daemon and updater helper."""
    daemon_dir = live_home / "app-server-daemon"
    pids: set[int] = set()
    for name in (
        "daemon.pid",
        "app-server.pid",
        "daemon-updater.pid",
        "app-server-updater.pid",
    ):
        info = _read_daemon_pid_record(daemon_dir / name)
        if info is not None:
            pids.add(info.pid)
    return pids


def _daemon_is_stale(daemon: CodexDaemonInfo, state: dict) -> bool:
    """True when ``daemon`` still holds credentials from before ``state``."""
    synced_pid = state.get("daemonSyncedPid")
    synced_at = _number(state.get("daemonSyncedAt"))
    if isinstance(synced_pid, int) and not isinstance(synced_pid, bool) and daemon.pid == synced_pid:
        if synced_at is None or daemon.started_at is None or abs(daemon.started_at - synced_at) <= 0.01:
            return False

    switched_at = _number(state.get("at"))
    needs_restart = state.get("daemonNeedsRestart") is True
    stale_pid = state.get("daemonStalePid")

    if daemon.started_at is not None and switched_at is not None:
        if daemon.started_at > switched_at + _DAEMON_CLOCK_SKEW_S:
            return False
        if daemon.started_at < switched_at - _DAEMON_CLOCK_SKEW_S:
            return needs_restart or state.get("previous") is not None
        return needs_restart

    if not needs_restart:
        return False
    if isinstance(stale_pid, int) and not isinstance(stale_pid, bool) and daemon.pid != stale_pid:
        return False
    return True


def restart_codex_daemon(
    live_home: Path,
    *,
    inspect: InspectDaemon | None = None,
    find_binary: Callable[[Path], str | None] | None = None,
    run: Callable[..., subprocess.CompletedProcess] | None = None,
    timeout: float = _DAEMON_RESTART_TIMEOUT_S,
) -> DaemonRestartResult:
    """Restart the running managed ``codex app-server`` daemon for ``live_home``.

    Does nothing when no managed daemon is running (never starts a new one).
    Uses ``codex app-server daemon restart`` with ``CODEX_HOME=live_home`` so
    Codex performs its own graceful restart drain and reloads ``auth.json``.
    """
    inspector = inspect or inspect_codex_daemon
    before = inspector(live_home)
    if before is None:
        return DaemonRestartResult("not-running")
    finder = find_binary or find_codex_for_home
    binary = finder(live_home)
    if not binary:
        return DaemonRestartResult(
            "failed",
            previous_pid=before.pid,
            detail="codex was not found on PATH",
        )
    runner = run or subprocess.run
    env = dict(os.environ)
    env["CODEX_HOME"] = str(live_home)
    try:
        completed = runner(
            [binary, "app-server", "daemon", "restart"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return DaemonRestartResult(
            "failed",
            previous_pid=before.pid,
            detail=f"`codex app-server daemon restart` timed out after {int(timeout)}s",
        )
    except OSError as error:
        return DaemonRestartResult(
            "failed",
            previous_pid=before.pid,
            detail=str(error),
        )
    if completed.returncode != 0:
        detail = _last_line(completed.stderr) or _last_line(completed.stdout) or (
            f"exited {completed.returncode}"
        )
        return DaemonRestartResult(
            "failed",
            previous_pid=before.pid,
            detail=detail,
        )
    after = inspector(live_home)
    return DaemonRestartResult(
        "restarted",
        previous_pid=before.pid,
        pid=after.pid if after is not None else None,
        started_at=after.started_at if after is not None else None,
    )


def _last_line(text: object) -> str:
    if not isinstance(text, str):
        return ""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _jwt_payload(token: object) -> dict:
    if not isinstance(token, str) or token.count(".") < 2:
        return {}
    segment = token.split(".")[1]
    segment += "=" * (-len(segment) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(segment))
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _rfc3339(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python < 3.11 accepts at most 6 fractional digits; Codex writes 9.
    if "." in text:
        head, _, tail = text.partition(".")
        digits = ""
        for ch in tail:
            if ch.isdigit():
                digits += ch
            else:
                break
        text = head + "." + digits[:6] + tail[len(digits):]
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _nested_text(payload: dict, key: str) -> str | None:
    found = _walk(payload, lambda item: _text(item.get(key)) if isinstance(item, dict) else None)
    return found


def _nested_email(payload: dict) -> str | None:
    def pick(item: dict) -> str | None:
        for field_name, value in item.items():
            if "email" not in field_name.lower():
                continue
            text = _text(value)
            if text and "@" in text and " " not in text:
                return text
        return None

    return _walk(payload, pick)


def _walk(payload: dict, pick: Callable[[dict], str | None]) -> str | None:
    direct = pick(payload)
    if direct:
        return direct
    for value in payload.values():
        if isinstance(value, dict):
            found = pick(value)
            if found:
                return found
    return None


def _text(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None
