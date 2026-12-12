"""Grok, Codex, Antigravity, and pi usage rows for the TUI watcher.

Claude accounts stay in the switcher. This module only reads the logins
already on disk (``~/.grok``, ``~/.codex``, ``~/.pi/agent``, and the
``~/.grok-*`` / ``~/.codex-*`` / ``~/.pi-*`` profiles) and asks each
provider for the same quota its own CLI shows.
An access token lasts about six hours. When a Grok file has a
``refresh_token`` and the access token is inside five minutes of expiry,
the refresh token is spent and the new access token is written back to
that file. A file with no refresh token is left untouched.

The pi row reads pi's own ``google-ai-ultra`` OAuth credential and calls
the same ``RetrieveUserQuota`` endpoint the official Google clients use.
Google binds that credential to a DPoP key, so an expired token is
refreshed through a short ``node`` helper (pi ships with node); the
refresh token is not rotated by Google, and the new access token is
written back into pi's ``auth.json``. A sign-in that predates the quota
scope answers 403 and the row says to run ``/login`` in pi again.

Antigravity (``agy``) keeps the default login in the OS keychain. That
row runs ``agy usage`` and does not read or write the keychain. A home
at ``~/.gemini/antigravity-cli`` is that row. Each ``~/.gemini-*``
profile (or an absolute ``ANTIGRAVITY_GEMINI_DIR``) is another row.
Those rows run ``agy --gemini_dir`` with file token storage, so they
stay off the keychain login.

The results are :class:`AccountSnapshot` rows with ``watched_only`` set, so
the watch screen can draw them with the Claude cards and switching ignores
them. Set ``CSWAP_WATCH_EXTERNAL=0`` to hide the rows.

A Grok login's weekly pool comes from ``/v1/billing?format=credits``. The
same login's team API allowance is the monthly dollar cap from ``/v1/billing``
(``monthlyLimit`` / ``used``), or the on-demand cap when that is the only
dollar limit the billing document reports.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from claude_swap.fsutil import write_private_atomic
from claude_swap.locking import FileLock
from claude_swap.models import AccountSnapshot
from claude_swap.usage_store import UsageEntry

_logger = logging.getLogger("claude-swap")

TTL_S = 60.0
_EXPIRY_MARGIN_S = 60.0
_REFRESH_MARGIN_S = 300.0
_TIMEOUT_S = 12.0
_AGY_TIMEOUT_S = 20.0
# ``agy usage`` reports an unused window with a reset of 1970-01-01.
_EPOCH_CUTOFF_S = 24 * 3600.0

SESSION_EXPIRED = "session expired"

_PI_QUOTA_URL = "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota"
_PI_TOKEN_URL = "https://oauth2.googleapis.com/token"
_PI_CREDENTIAL_KEY = "google-ai-ultra"
_PI_REFRESH_TIMEOUT_S = 20.0

_GROK_BILLING = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
_GROK_ALLOWANCE = "https://cli-chat-proxy.grok.com/v1/billing"
_GROK_SETTINGS = "https://cli-chat-proxy.grok.com/v1/settings"
_DEFAULT_GROK_ISSUER = "https://auth.x.ai"
_CODEX_USAGE = "https://chatgpt.com/backend-api/wham/usage"

_SHORT_WINDOW_S = 8 * 3600
_WEEK_LO_S = 5 * 86400
_WEEK_HI_S = 8 * 86400

_PLAN_LABELS = {
    "self_serve_business_prolite": "prolite",
    "self_serve_business": "business",
    "plus": "Plus",
    "pro": "Pro",
    "team": "Team",
    "free": "free",
    "prolite": "prolite",
    "business": "business",
}


@dataclass(frozen=True)
class _Loaded:
    """One provider login, before it is given a display slot."""

    provider: str  # "grok" | "codex" | "agy"
    email: str
    org_name: str
    org_uuid: str
    usage: UsageEntry


def discover_auth_files(home: Path | None = None) -> tuple[tuple[str, Path], ...]:
    """``(provider, auth.json)`` for every Grok and Codex login under ``home``.

    ``GROK_HOME`` / ``CODEX_HOME`` are included when set. Real paths are
    de-duplicated, so an env var pointing at ``~/.grok`` is one login.
    """
    root = home or Path.home()
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def add(provider: str, path: Path) -> None:
        if not path.is_file():
            return
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            return
        seen.add(key)
        found.append((provider, path))

    grok_env = os.environ.get("GROK_HOME")
    if grok_env:
        add("grok", Path(grok_env) / "auth.json")
    add("grok", root / ".grok" / "auth.json")
    codex_env = os.environ.get("CODEX_HOME")
    if codex_env:
        add("codex", Path(codex_env) / "auth.json")
    add("codex", root / ".codex" / "auth.json")
    try:
        children = list(root.iterdir())
    except OSError:
        children = []
    for child in children:
        name = child.name
        if name.startswith(".grok-") and child.is_dir():
            add("grok", child / "auth.json")
        elif name.startswith(".codex-") and child.is_dir():
            add("codex", child / "auth.json")
    return tuple(found)


def discover_agy_homes(home: Path | None = None) -> tuple[Path, ...]:
    """Antigravity data dirs under ``home``.

    ``~/.gemini/antigravity-cli`` is the keychain login. Each
    ``~/.gemini-*/antigravity-cli`` profile is a separate file login.
    ``ANTIGRAVITY_GEMINI_DIR`` is included when it is an absolute directory
    that already contains ``antigravity-cli``. Real paths are de-duplicated.
    """
    root = home or Path.home()
    found: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        if not path.is_dir():
            return
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            return
        seen.add(key)
        found.append(path)

    env = os.environ.get("ANTIGRAVITY_GEMINI_DIR")
    if env:
        env_path = Path(env)
        if env_path.is_absolute():
            add(env_path / "antigravity-cli")
    add(root / ".gemini" / "antigravity-cli")
    try:
        children = list(root.iterdir())
    except OSError:
        children = []
    for child in children:
        if child.name.startswith(".gemini-") and child.is_dir():
            add(child / "antigravity-cli")
    found.sort(key=lambda path: str(path))
    return tuple(found)


def discover_pi_auth(home: Path | None = None) -> tuple[Path, ...]:
    """``auth.json`` paths of every pi agent directory under ``home``.

    ``PI_CODING_AGENT_DIR`` is included when it is an absolute directory.
    Each ``~/.pi-*/agent`` profile is another pi install. Real paths are
    de-duplicated.
    """
    root = home or Path.home()
    found: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        if not path.is_file():
            return
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            return
        seen.add(key)
        found.append(path)

    env = os.environ.get("PI_CODING_AGENT_DIR")
    if env:
        env_path = Path(env)
        if env_path.is_absolute():
            add(env_path / "auth.json")
    add(root / ".pi" / "agent" / "auth.json")
    try:
        children = list(root.iterdir())
    except OSError:
        children = []
    for child in children:
        if child.name.startswith(".pi-") and child.is_dir():
            add(child / "agent" / "auth.json")
    found.sort(key=lambda path: str(path))
    return tuple(found)


def grok_windows(
    body: dict, billing: dict | None = None, *, team_managed: bool = False
) -> dict | None:
    """Map Grok billing bodies onto cswap's usage dict.

    ``body`` is ``/v1/billing?format=credits``. ``billing`` is the optional
    ``/v1/billing`` allowance document. A missing ``creditUsagePercent`` stays
    missing. Some unified-billing responses omit it even when the weekly
    period is present (notably Team logins where xAI's own CLI reports
    ``Usage limits are managed by your team.``), and a bar at 0% would claim
    a measurement the API did not make. The reset time is still kept, so the
    row can show when the window ends. A monthly period is not labelled ``7d``.
    """
    config = _grok_config(body)
    if config is None and _grok_config(billing) is None:
        return None
    config = config or {}
    period = config.get("currentPeriod")
    period = period if isinstance(period, dict) else {}
    end = period.get("end") or config.get("billingPeriodEnd")
    end_s = end if isinstance(end, str) and end else None
    period_type = str(period.get("type") or "").upper()
    weekly = "WEEK" in period_type or not period_type

    window: dict = {}
    pct = config.get("creditUsagePercent")
    if isinstance(pct, (int, float)) and not isinstance(pct, bool):
        window["pct"] = float(pct)
    elif team_managed and end_s is not None:
        window["note"] = "managed by team"
    if end_s is not None:
        window["resets_at"] = end_s

    result: dict = {}
    scoped: list[dict] = []
    if window and weekly:
        result["seven_day"] = window
    elif window:
        label = "1d" if "DAY" in period_type else "30d"
        scoped.append({"name": label, "pace": False, **window})

    products = config.get("productUsage")
    if isinstance(products, list):
        for product in products:
            if not isinstance(product, dict):
                continue
            name = product.get("product")
            share = product.get("usagePercent")
            if not isinstance(name, str) or not name:
                continue
            if isinstance(share, bool) or not isinstance(share, (int, float)):
                continue
            item: dict = {"name": name, "pct": float(share)}
            if end_s is not None:
                item["resets_at"] = end_s
            scoped.append(item)
    if scoped:
        result["scoped"] = scoped
    _apply_team_api(result, billing, body)
    return result or None


def _grok_config(body: object) -> dict | None:
    if not isinstance(body, dict):
        return None
    config = body.get("config")
    if isinstance(config, dict):
        return config
    return body if "monthlyLimit" in body or "creditUsagePercent" in body else None


def _money_cents(value: object) -> float | None:
    """xAI money fields are USD cents: a number, a string, or ``{"val": ...}``."""
    if isinstance(value, dict):
        value = value.get("val")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _spend(used_cents: float, limit_cents: float, resets_at: str | None) -> dict:
    spend = {
        "used": used_cents / 100.0,
        "limit": limit_cents / 100.0,
        "pct": min(100.0, max(0.0, used_cents / limit_cents * 100.0)),
    }
    if resets_at:
        spend["resets_at"] = resets_at
    return spend


def _apply_team_api(result: dict, *bodies: object) -> None:
    """Dollar quota for the signed-in team: monthly allowance, else on-demand.

    When both exist, the monthly allowance is the ``$$`` row and on-demand
    spend is an ``extra`` bar. Prepaid balance alone is not a quota.
    """
    monthly_limit: float | None = None
    monthly_used: float | None = None
    month_end: str | None = None
    on_cap: float | None = None
    on_used: float | None = None
    for body in bodies:
        config = _grok_config(body)
        if config is None:
            continue
        if monthly_limit is None:
            limit = _money_cents(config.get("monthlyLimit", config.get("monthly_limit")))
            if limit is not None:
                monthly_limit = limit
                monthly_used = _money_cents(config.get("used"))
                end = config.get("billingPeriodEnd") or config.get("billing_period_end")
                if isinstance(end, str) and end:
                    month_end = end
        if on_cap is None:
            cap = _money_cents(config.get("onDemandCap", config.get("on_demand_cap")))
            if cap is not None:
                on_cap = cap
                on_used = _money_cents(config.get("onDemandUsed", config.get("on_demand_used")))
    if monthly_limit and monthly_limit > 0 and monthly_used is not None:
        result["spend"] = _spend(monthly_used, monthly_limit, month_end)
    if on_cap and on_cap > 0:
        used = 0.0 if on_used is None else on_used
        if "spend" not in result:
            result["spend"] = _spend(used, on_cap, None)
        else:
            result.setdefault("scoped", []).append(
                {
                    "name": "extra",
                    "pct": min(100.0, max(0.0, used / on_cap * 100.0)),
                    "pace": False,
                }
            )


def codex_windows(body: dict, now: float) -> dict | None:
    """Map a ``/wham/usage`` body onto cswap's usage dict.

    Codex names its windows primary and secondary. The slot comes from
    ``limit_window_seconds``: about five hours, about seven days, or a
    labeled longer window.
    """
    rate = body.get("rate_limit")
    if not isinstance(rate, dict):
        return None
    result: dict = {}
    scoped: list[dict] = []
    for key, fallback in (
        ("primary_window", "five_hour"),
        ("secondary_window", "seven_day"),
    ):
        parsed = _codex_window(rate.get(key), now, fallback)
        if parsed is None:
            continue
        slot, entry = parsed
        if slot == "scoped":
            scoped.append(entry)
        elif slot not in result:
            result[slot] = entry
        else:
            entry = dict(entry)
            entry.setdefault("name", slot)
            scoped.append(entry)
    if scoped:
        result["scoped"] = scoped
    return result or None


_AGY_GROUP_LABELS = {
    "gemini models": "Gemini",
    "claude and gpt models": "Claude",
}
_AGY_EMAIL = re.compile(r"applyAuthResult: email=([^,\s]+)")


def agy_windows(body: dict) -> dict | None:
    """Map an ``agy usage --output-format json`` body onto cswap's usage dict.

    Each group shares a 5-hour bucket and a weekly bucket. ``remaining_fraction``
    is how much is left; the bars show how much is used. The first group fills
    the 5h and 7d rows. Further groups are named bars (``Claude 5h``). A reset
    of 1970-01-01 means the window has no scheduled refresh.
    """
    data = _agy_data(body)
    if data is None:
        return None
    groups = data.get("groups")
    if not isinstance(groups, list):
        return None
    parsed: list[tuple[str, list[tuple[str, str, dict]]]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        label = _agy_group_label(_str(group.get("name")) or "agy")
        buckets: list[tuple[str, str, dict]] = []
        raw = group.get("buckets")
        if not isinstance(raw, list):
            continue
        for bucket in raw:
            item = _agy_bucket(bucket)
            if item is not None:
                buckets.append(item)
        if buckets:
            parsed.append((label, buckets))
    if not parsed:
        return None
    multi = len(parsed) > 1
    result: dict = {}
    scoped: list[dict] = []
    for index, (label, buckets) in enumerate(parsed):
        for slot, short, entry in buckets:
            shown = dict(entry)
            primary = (
                index == 0
                and slot in ("five_hour", "seven_day")
                and slot not in result
            )
            if primary:
                if multi:
                    shown["name"] = f"{label} {short}"
                result[slot] = shown
            else:
                shown["name"] = f"{label} {short}"
                if slot != "seven_day":
                    shown["pace"] = False
                scoped.append(shown)
    if scoped:
        result["scoped"] = scoped
    return result or None


def _agy_data(body: object) -> dict | None:
    if not isinstance(body, dict):
        return None
    if isinstance(body.get("groups"), list):
        return body
    command = body.get("command")
    if isinstance(command, dict) and isinstance(command.get("data"), dict):
        return command["data"]
    return None


def _agy_group_label(name: str) -> str:
    mapped = _AGY_GROUP_LABELS.get(name.strip().lower())
    if mapped:
        return mapped
    return name.strip() or "agy"


def _agy_bucket(bucket: object) -> tuple[str, str, dict] | None:
    if not isinstance(bucket, dict):
        return None
    window = _str(bucket.get("window"))
    if window is None:
        return None
    key = window.lower()
    if key in ("5h", "five_hour", "five-hour"):
        slot, short = "five_hour", "5h"
    elif key in ("weekly", "7d", "seven_day"):
        slot, short = "seven_day", "7d"
    else:
        slot, short = "scoped", window
    entry: dict = {}
    pct = _used_percent(bucket.get("remaining_fraction"))
    if pct is not None:
        entry["pct"] = pct
    reset = _agy_reset(bucket.get("reset_time"))
    if reset is not None:
        entry["resets_at"] = reset
    if "pct" not in entry and "resets_at" not in entry:
        return None
    return slot, short, entry


def _used_percent(remaining: object) -> float | None:
    """Used percent from a remaining fraction in ``[0, 1]``."""
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
        return None
    left = min(1.0, max(0.0, float(remaining)))
    return (1.0 - left) * 100.0


def _agy_reset(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    stamp = _iso_stamp(value)
    if stamp is None or stamp < _EPOCH_CUTOFF_S:
        return None
    return value


def plan_label(plan: str | None) -> str | None:
    """Short plan name for the card tag. Unknown values pass through."""
    if not plan:
        return None
    if plan in _PLAN_LABELS:
        return _PLAN_LABELS[plan]
    return plan.replace("_", " ")


class PeerUsageSource:
    """Cached Grok, Codex, Antigravity, and pi snapshots.

    Network, or one ``agy usage`` run, at most once per ``TTL_S``.

    ``full=True`` (the watch screen's refresh key) fetches immediately.
    A failed collect keeps the previous rows and waits out the same TTL
    before trying again.
    """

    def __init__(self, home: Path | None = None) -> None:
        self._home = home
        self._lock = threading.Lock()
        self._accounts: tuple[AccountSnapshot, ...] = ()
        self._fetched_at: float | None = None

    def take(self, *, full: bool = False) -> tuple[AccountSnapshot, ...]:
        """Blocking. Call from the TUI's refresh worker, not the UI thread."""
        if os.environ.get("CSWAP_WATCH_EXTERNAL", "1") == "0":
            return ()
        with self._lock:
            now = time.time()
            if (
                not full
                and self._fetched_at is not None
                and now - self._fetched_at < TTL_S
            ):
                return _reage(self._accounts, now)
            try:
                self._accounts = self._collect(now)
            except Exception:
                _logger.exception("peer usage collect failed")
            self._fetched_at = now
            return self._accounts

    def _collect(self, now: float) -> tuple[AccountSnapshot, ...]:
        previous = {(acc.kind, acc.org_uuid): acc for acc in self._accounts}
        loaded: list[_Loaded] = []
        logins = list(discover_auth_files(self._home))
        logins.extend(("agy", path) for path in discover_agy_homes(self._home))
        logins.extend(("pi", path) for path in discover_pi_auth(self._home))
        for provider, path in logins:
            try:
                if provider == "grok":
                    loaded.extend(_load_grok(path, now, previous))
                elif provider == "codex":
                    loaded.extend(_load_codex(path, now, previous))
                elif provider == "pi":
                    loaded.extend(_load_pi(path, now, previous))
                else:
                    loaded.extend(_load_agy(path, now, previous))
            except Exception:
                _logger.exception("peer usage failed for %s", path)
                loaded.append(
                    _Loaded(
                        provider=provider,
                        email=provider,
                        org_name=provider,
                        org_uuid=str(path),
                        usage=_error_usage(now, "usage fetch failed"),
                    )
                )
        return _number(loaded)


def _load_grok(
    path: Path, now: float, previous: dict[tuple[str, str], AccountSnapshot]
) -> list[_Loaded]:
    data = _read_json(path)
    if not isinstance(data, dict):
        return []
    entries = _grok_entries(data)
    version = _grok_version(path.parent)
    loaded: list[_Loaded] = []
    for entry in entries:
        entry = _maybe_refresh_grok(path, data, entry, now)
        email = _str(entry.get("email")) or "grok"
        org_uuid = _str(entry.get("user_id")) or email
        token = _str(entry.get("key"))
        if not token:
            continue
        if _iso_expired(entry.get("expires_at"), now):
            loaded.append(
                _Loaded(
                    "grok", email, "grok", org_uuid, _expired_usage(now)
                )
            )
            continue
        headers = {
            "Authorization": f"Bearer {token}",
            "X-XAI-Token-Auth": "xai-grok-cli",
            "x-userid": org_uuid,
            "x-grok-client-version": version,
            "x-grok-client-mode": "headless",
            "x-grok-client-surface": "grok-build",
            "Accept": "application/json",
            "User-Agent": f"grok/{version}",
        }
        status, body = _get_json(_GROK_BILLING, headers)
        kept = _keep_previous(previous, "grok", org_uuid, status, now)
        if kept is not None:
            loaded.append(kept)
            continue
        if status != 200 or body is None:
            loaded.append(
                _Loaded(
                    "grok",
                    email,
                    "grok",
                    org_uuid,
                    _status_usage(status, now),
                )
            )
            continue
        allowance_status, allowance = _get_json(_GROK_ALLOWANCE, headers)
        windows = grok_windows(
            body,
            allowance if allowance_status == 200 else None,
            team_managed=_str(entry.get("principal_type")) == "Team",
        )
        tier = _grok_tier(token, org_uuid, version)
        org_name = _grok_label(entry, tier)
        loaded.append(
            _Loaded(
                "grok",
                email,
                org_name,
                org_uuid,
                _measured_usage(windows, now),
            )
        )
    return loaded


def _load_codex(
    path: Path, now: float, previous: dict[tuple[str, str], AccountSnapshot]
) -> list[_Loaded]:
    data = _read_json(path)
    if not isinstance(data, dict):
        return []
    tokens = data.get("tokens")
    tokens = tokens if isinstance(tokens, dict) else {}
    token = _str(tokens.get("access_token"))
    account_id = _str(tokens.get("account_id")) or str(path)
    # Older Codex builds write no ``auth_mode``; a file with tokens and no
    # API key is a ChatGPT login there (same rule as codex_accounts.identify).
    chatgpt = data.get("auth_mode") == "chatgpt" or (
        "auth_mode" not in data and bool(tokens) and not data.get("OPENAI_API_KEY")
    )
    if not chatgpt or not token:
        if data.get("OPENAI_API_KEY"):
            return [
                _Loaded(
                    "codex",
                    "codex",
                    "codex · api key",
                    account_id,
                    UsageEntry(sentinel="api key", fetched_at=now, age_s=0.0),
                )
            ]
        return []
    if _jwt_expired(token, now):
        return [
            _Loaded("codex", "codex", "codex", account_id, _expired_usage(now))
        ]
    status, body = _get_json(
        _CODEX_USAGE,
        {
            "Authorization": f"Bearer {token}",
            "ChatGPT-Account-Id": account_id,
            "Accept": "application/json",
            "User-Agent": "codex-cli",
        },
    )
    kept = _keep_previous(previous, "codex", account_id, status, now)
    if kept is not None:
        return [kept]
    if status != 200 or body is None:
        return [
            _Loaded("codex", "codex", "codex", account_id, _status_usage(status, now))
        ]
    email = _str(body.get("email")) or "codex"
    label = plan_label(_str(body.get("plan_type")))
    org_name = f"codex · {label}" if label else "codex"
    return [
        _Loaded(
            "codex",
            email,
            org_name,
            account_id,
            _measured_usage(codex_windows(body, now), now),
        )
    ]


_token_endpoints: dict[str, str] = {}


def _maybe_refresh_grok(path: Path, data: dict, entry: dict, now: float) -> dict:
    """Mint a new access token when this file's token is near expiry.

    The entry dict is the object stored in ``data``. Under a lock beside
    ``path`` the file is read again: if another writer already rotated this
    entry's refresh token, that newer entry is adopted and no refresh is
    sent (refresh tokens are single-use). Otherwise the refreshed entry is
    merged into the freshly read file and written atomically at 0600.
    """
    if not _refresh_due(entry.get("expires_at"), now):
        return entry
    if not _str(entry.get("refresh_token")) or not _str(entry.get("oidc_client_id")):
        return entry
    slot = None if entry is data else next(
        (name for name, value in data.items() if value is entry), None
    )
    if entry is not data and slot is None:
        return entry
    lock = FileLock(path.with_name(f".{path.name}.cswap.lock"), timeout=_TIMEOUT_S)
    if not lock.acquire():
        _logger.info("grok auth %s is locked by another refresher; skipping", path)
        return entry
    try:
        fresh = _read_json(path)
        if not isinstance(fresh, dict):
            return entry
        current = fresh if slot is None else fresh.get(slot)
        if not isinstance(current, dict):
            return entry
        if current.get("refresh_token") != entry.get("refresh_token"):
            # Someone else refreshed (or re-logged in) since we read it.
            entry.clear()
            entry.update(current)
            return entry
        updated = _request_grok_refresh(current, now)
        if updated is None:
            return entry
        current.update(updated)
        try:
            _write_json_atomic(path, fresh)
        except OSError:
            _logger.warning("grok auth write failed for %s", path)
            return entry
        entry.update(updated)
        return entry
    finally:
        lock.release()


def _refresh_due(expires_at: object, now: float) -> bool:
    stamp = _iso_stamp(expires_at)
    if stamp is None:
        return False
    return stamp <= now + _REFRESH_MARGIN_S


def _request_grok_refresh(entry: dict, now: float) -> dict | None:
    refresh = _str(entry.get("refresh_token"))
    client_id = _str(entry.get("oidc_client_id"))
    if not refresh or not client_id:
        return None
    issuer = _str(entry.get("oidc_issuer")) or _DEFAULT_GROK_ISSUER
    token_url = _token_endpoint(issuer)
    if token_url is None:
        return None
    form = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
        }
    ).encode()
    request = urllib.request.Request(
        token_url,
        data=form,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    status, body = _read_json_response(request)
    if status != 200 or body is None:
        _logger.info("grok token refresh failed: http %s", status)
        return None
    access = _str(body.get("access_token"))
    if not access:
        return None
    expires_in = body.get("expires_in")
    lifetime = float(expires_in) if isinstance(expires_in, (int, float)) and expires_in > 0 else 6 * 3600
    updated = {
        "key": access,
        "expires_at": _iso(now + lifetime),
        "create_time": _iso(now),
    }
    rotated = _str(body.get("refresh_token"))
    if rotated:
        updated["refresh_token"] = rotated
    return updated


def _token_endpoint(issuer: str) -> str | None:
    cached = _token_endpoints.get(issuer)
    if cached:
        return cached
    well_known = issuer.rstrip("/") + "/.well-known/openid-configuration"
    status, body = _get_json(well_known, {"Accept": "application/json"})
    endpoint = _str(body.get("token_endpoint")) if status == 200 and body else None
    if endpoint is None:
        endpoint = issuer.rstrip("/") + "/oauth2/token"
    _token_endpoints[issuer] = endpoint
    return endpoint


def _read_json_response(request: urllib.request.Request) -> tuple[int | None, dict | None]:
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
            status = getattr(response, "status", 200)
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None, None
    if not isinstance(payload, dict):
        return status, None
    return status, payload


def _write_json_atomic(path: Path, payload: dict) -> None:
    """0600 from creation, unique temp name, fsync, rename; follows a symlink."""
    text = json.dumps(payload, indent=2) + "\n"
    write_private_atomic(path, text.encode("utf-8"), follow_symlink=True)


def _grok_entries(data: dict) -> list[dict]:
    """One file's logins. An interactive session wins over an API key."""
    if isinstance(data.get("key"), str):
        entries = [data]
    else:
        entries = [
            entry
            for entry in data.values()
            if isinstance(entry, dict) and isinstance(entry.get("key"), str)
        ]
    interactive = [
        entry
        for entry in entries
        if entry.get("auth_mode") not in ("api_key", "web_login")
    ]
    if interactive:
        return interactive
    return [entry for entry in entries if entry.get("auth_mode") == "api_key"]


def _grok_label(entry: dict, tier: str | None) -> str:
    """Tell a personal login from a team login when both are on one machine."""
    principal = _str(entry.get("principal_type"))
    team = _str(entry.get("team_name"))
    if principal == "Team" and team:
        who = team
    elif principal == "User":
        who = "personal"
    else:
        who = "grok"
    return f"{who} · {tier}" if tier else who


def _grok_tier(token: str, user_id: str, version: str) -> str | None:
    status, body = _get_json(
        _GROK_SETTINGS,
        {
            "Authorization": f"Bearer {token}",
            "X-XAI-Token-Auth": "xai-grok-cli",
            "x-userid": user_id,
            "x-grok-client-version": version,
            "Accept": "application/json",
            "User-Agent": f"grok/{version}",
        },
    )
    if status != 200 or body is None:
        return None
    return _str(body.get("subscription_tier_display"))


def _grok_version(home: Path) -> str:
    payload = _read_json(home / "version.json")
    if isinstance(payload, dict):
        version = _str(payload.get("version"))
        if version:
            return version
    return "0.0.0"


def _load_agy(
    path: Path, now: float, previous: dict[tuple[str, str], AccountSnapshot]
) -> list[_Loaded]:
    """One Antigravity login. ``agy usage`` owns the credential read."""
    org_uuid = str(path)
    email, body, status = _query_agy(path)
    email = email or "agy"
    if status == 127:
        return [
            _Loaded(
                "agy",
                email,
                "agy",
                org_uuid,
                _error_usage(now, "agy is not installed"),
            )
        ]
    kept = _keep_previous(previous, "agy", org_uuid, status, now)
    if kept is not None:
        return [kept]
    if status == 401:
        return [_Loaded("agy", email, "agy", org_uuid, _expired_usage(now))]
    if status != 200 or body is None:
        return [
            _Loaded("agy", email, "agy", org_uuid, _status_usage(status, now))
        ]
    return [
        _Loaded(
            "agy",
            email,
            "agy",
            org_uuid,
            _measured_usage(agy_windows(body), now),
        )
    ]


def pi_windows(body: dict) -> dict | None:
    """Map a ``RetrieveUserQuota`` body onto cswap's usage dict.

    The endpoint answers with flat buckets whose ids name the group and the
    window (``gemini-weekly``, ``gemini-5h``, ``3p-weekly``, ...). The
    buckets are regrouped into the shape ``agy_windows`` already renders, so
    a pi row gets the same 5h/7d rows and named side bars as an agy row.
    """
    raw = body.get("buckets")
    if not isinstance(raw, list):
        return None
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        bucket_id = (
            _str(item.get("bucketId"))
            or _str(item.get("id"))
            or _str(item.get("name"))
            or ""
        )
        lower = bucket_id.lower()
        if lower.startswith("gemini"):
            group = "Gemini Models"
        elif lower.startswith("3p") or "claude" in lower:
            group = "Claude and GPT models"
        else:
            group = bucket_id or "pi"
        window = _str(item.get("window"))
        if window is None:
            if "week" in lower or "7d" in lower or "seven" in lower:
                window = "weekly"
            elif "5h" in lower or "five" in lower or "hour" in lower:
                window = "5h"
            else:
                window = bucket_id
        bucket: dict = {"window": window}
        fraction = item.get("remainingFraction", item.get("remaining_fraction"))
        if isinstance(fraction, (int, float)) and not isinstance(fraction, bool):
            bucket["remaining_fraction"] = fraction
        reset = item.get("resetTime", item.get("reset_time"))
        if isinstance(reset, str) and reset:
            bucket["reset_time"] = reset
        if len(bucket) == 1:  # no fraction and no reset: nothing to draw
            continue
        if group not in groups:
            groups[group] = []
            order.append(group)
        groups[group].append(bucket)
    if not order:
        return None
    synthesized = {
        "groups": [{"name": name, "buckets": groups[name]} for name in order]
    }
    return agy_windows(synthesized)


def _load_pi(
    path: Path, now: float, previous: dict[tuple[str, str], AccountSnapshot]
) -> list[_Loaded]:
    """One pi ``google-ai-ultra`` login. Quota via ``RetrieveUserQuota``."""
    org_uuid = str(path)
    data = _read_json(path)
    if not isinstance(data, dict):
        return [_Loaded("pi", "pi", "pi", org_uuid, _error_usage(now, "pi auth.json unreadable"))]
    credential = data.get(_PI_CREDENTIAL_KEY)
    if not isinstance(credential, dict) or not _str(credential.get("access")):
        return [
            _Loaded(
                "pi", "pi", "pi", org_uuid, _error_usage(now, "pi: no Google AI Ultra login")
            )
        ]
    expires = credential.get("expires")
    if isinstance(expires, (int, float)) and not isinstance(expires, bool):
        if expires / 1000.0 <= now + _REFRESH_MARGIN_S:
            if not _refresh_pi_token(path):
                return [
                    _Loaded(
                        "pi",
                        "pi",
                        "pi",
                        org_uuid,
                        _error_usage(now, "pi token expired and refresh failed"),
                    )
                ]
            refreshed = _read_json(path)
            if isinstance(refreshed, dict) and isinstance(
                refreshed.get(_PI_CREDENTIAL_KEY), dict
            ):
                credential = refreshed[_PI_CREDENTIAL_KEY]
    status, payload = _pi_quota_request(str(credential["access"]), now)
    kept = _keep_previous(previous, "pi", org_uuid, status, now)
    if kept is not None:
        return [kept]
    if status == 200 and isinstance(payload, dict):
        return [
            _Loaded("pi", "pi", "pi", org_uuid, _measured_usage(pi_windows(payload), now))
        ]
    if status == 401:
        return [_Loaded("pi", "pi", "pi", org_uuid, _expired_usage(now))]
    if status == 403:
        if isinstance(payload, str):
            text = payload
        else:
            try:
                text = json.dumps(payload)
            except (TypeError, ValueError):
                text = ""
        if "scope" in text.lower():
            return [
                _Loaded(
                    "pi",
                    "pi",
                    "pi",
                    org_uuid,
                    _error_usage(now, "pi sign-in lacks quota scope; /login in pi"),
                )
            ]
        return [_Loaded("pi", "pi", "pi", org_uuid, _expired_usage(now))]
    return [_Loaded("pi", "pi", "pi", org_uuid, _status_usage(status, now))]


def _pi_quota_request(access: str, now: float) -> tuple[int | None, object]:
    """``(status, body)`` from ``RetrieveUserQuota``; status None on transport."""
    request = urllib.request.Request(
        _PI_QUOTA_URL,
        data=b"{}",
        method="POST",
        headers={"Authorization": f"Bearer {access}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
            text = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        try:
            text = error.read().decode("utf-8", errors="replace")
        except OSError:
            text = ""
        try:
            return error.code, json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return error.code, text
    except (urllib.error.URLError, OSError, TimeoutError):
        return None, None
    try:
        return 200, json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return 200, text


_PI_REFRESH_JS = r"""
const fs = require("fs"), crypto = require("crypto");
const [authPath, clientId, clientSecret] = process.argv.slice(1);
const TOKEN_URL = "https://oauth2.googleapis.com/token";
const b64u = (b) => Buffer.from(b).toString("base64url");
(async () => {
  let doc;
  try { doc = JSON.parse(fs.readFileSync(authPath, "utf8")); }
  catch { console.error("read failed"); process.exit(1); }
  const cred = doc["google-ai-ultra"];
  if (!cred || !cred.refresh || !cred.dpopKey) { console.error("no refresh credential"); process.exit(1); }
  const { kty, crv, x, y, d } = cred.dpopKey;
  const key = { kty, crv, x, y, d };
  const proof = (extra, nonce) => {
    const header = b64u(JSON.stringify({ typ: "dpop+jwt", alg: "ES256", jwk: { kty, crv, x, y } }));
    const payload = b64u(JSON.stringify({ htm: "POST", htu: TOKEN_URL,
      iat: Math.floor(Date.now() / 1000), jti: crypto.randomBytes(18).toString("base64url"),
      ...extra, ...(nonce ? { nonce } : {}) }));
    const sig = crypto.createSign("SHA256").update(header + "." + payload)
      .sign(crypto.createPrivateKey({ key, format: "jwk" }));
    return header + "." + payload + "." + b64u(sig);
  };
  const post = (dpopHeader) => fetch(TOKEN_URL, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded", Accept: "application/json", DPoP: dpopHeader },
    body: new URLSearchParams({ grant_type: "refresh_token", refresh_token: cred.refresh, client_id: clientId, client_secret: clientSecret }),
  }).then(async (r) => {
    const text = await r.text();
    let body; try { body = JSON.parse(text); } catch { body = { error: "HTTP " + r.status }; }
    return { status: r.status, body, nonce: r.headers.get("dpop-nonce") || undefined };
  });
  let result = await post(proof({}, cred.dpopNonce));
  for (let i = 0; i < 2 && result.body.error === "use_dpop_nonce" && result.nonce; i++) {
    result = await post(proof({}, result.nonce));
  }
  if (result.status !== 200 || !result.body.access_token) {
    console.error("refresh failed", result.status, result.body.error || "");
    process.exit(1);
  }
  cred.access = result.body.access_token;
  cred.expires = Date.now() + (result.body.expires_in ?? 3599) * 1000;
  if (result.nonce) cred.dpopNonce = result.nonce;
  doc["google-ai-ultra"] = cred;
  const tmp = authPath + ".cswap-tmp";
  fs.writeFileSync(tmp, JSON.stringify(doc, null, 2));
  fs.renameSync(tmp, authPath);
  console.log("ok");
})().catch((e) => { console.error(String((e && e.message) || e)); process.exit(1); });
"""


def _refresh_pi_token(path: Path) -> bool:
    """Refresh pi's Google AI Ultra access token through ``node``.

    Google binds pi's credential to a DPoP key, and the standard library
    has no ECDSA, so the proof is signed by a short node script. Google
    does not rotate the refresh token, and pi keeps using whichever access
    token it holds in memory, so a cswap refresh never invalidates pi.
    """
    node = shutil.which("node")
    if node is None:
        return False
    client_id, client_secret = _pi_oauth_client()
    if client_id is None or client_secret is None:
        return False
    try:
        completed = subprocess.run(
            [node, "-e", _PI_REFRESH_JS, str(path), client_id, client_secret],
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=_PI_REFRESH_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return completed.returncode == 0


def _pi_oauth_client() -> tuple[str | None, str | None]:
    """pi's embedded Google OAuth client, read from the installed bundle.

    ``(None, None)`` when that bundle is not on disk. This repo does not
    embed a client id or secret.
    """
    client_id = re.compile(r'clientId:"(\d{6,}-[a-z0-9]+\.apps\.googleusercontent\.com)"')
    client_secret = re.compile(r'clientSecret:"([^"]+)"')
    for chunks in _pi_bundle_chunk_dirs():
        try:
            files = sorted(chunks.glob("*.js"))
        except OSError:
            continue
        for js in files:
            try:
                text = js.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            found = client_id.search(text)
            if found is None:
                continue
            secret = client_secret.search(text)
            if secret is not None:
                return found.group(1), secret.group(1)
    return None, None


def _pi_bundle_chunk_dirs() -> list[Path]:
    roots: list[Path] = []
    npm_root = os.environ.get("NPM_PREFIX")
    if npm_root:
        roots.append(Path(npm_root))
    roots.append(Path("/opt/homebrew"))
    roots.append(Path("/usr/local"))
    roots.append(Path.home() / ".npm-global")
    relative = Path("lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/chunks")
    return [root / relative for root in roots]


def _agy_file_login(path: Path | None) -> bool:
    """True when this home is not the default keychain profile.

    ``~/.gemini/antigravity-cli`` is the keychain login. Any other home
    is a file login, queried with ``--gemini_dir`` so it does not reuse
    that keychain item.
    """
    return path is not None and path.parent.name != ".gemini"


def _query_agy(path: Path | None = None) -> tuple[str | None, dict | None, int | None]:
    """``(email, usage body, status)`` from ``agy usage``.

    Status is 200, 401 when the CLI is signed out, 127 when ``agy`` is
    not on ``PATH``, or None when the run failed and the last row should stay.
    The default home uses the keychain login. Any other home is passed as
    ``--gemini_dir`` and read from that directory's file token.
    """
    if shutil.which("agy") is None:
        return None, None, 127
    fd, name = tempfile.mkstemp(prefix="cswap-agy-", suffix=".log")
    os.close(fd)
    log_path = Path(name)
    argv = ["agy"]
    env = None
    if _agy_file_login(path):
        assert path is not None
        argv.extend(["--gemini_dir", str(path.parent)])
        env = os.environ.copy()
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    argv.extend(
        ["--log-file", str(log_path), "usage", "--output-format", "json"]
    )
    try:
        try:
            completed = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=_AGY_TIMEOUT_S,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError):
            return _agy_email(log_path), None, None
        email = _agy_email(log_path)
        body = _parse_json_object(completed.stdout)
        if (
            completed.returncode == 0
            and isinstance(body, dict)
            and body.get("status") == "SUCCESS"
        ):
            return email, body, 200
        blob = f"{completed.stdout}\n{completed.stderr}".lower()
        if "not logged" in blob:
            return email, None, 401
        return email, None, None
    finally:
        try:
            log_path.unlink()
        except OSError:
            pass


def _agy_email(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _AGY_EMAIL.search(text)
    if match is None:
        return None
    email = match.group(1)
    if email in ("null", "<nil>"):
        return None
    return email


def _parse_json_object(text: str) -> dict | None:
    start = text.find("{")
    if start < 0:
        return None
    try:
        payload, _end = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _keep_previous(
    previous: dict[tuple[str, str], AccountSnapshot],
    provider: str,
    org_uuid: str,
    status: int | None,
    now: float,
) -> _Loaded | None:
    """On a transport or server failure, keep the last measurement."""
    # 401/403 is the session itself. A transport error or a 5xx keeps the
    # last bars; an auth failure must not keep looking like a live reading.
    if status == 200 or status in (401, 403):
        return None
    old = previous.get((provider, org_uuid))
    if old is None or old.usage.last_good is None:
        return None
    return _Loaded(
        provider,
        old.email,
        old.org_name,
        old.org_uuid,
        replace(old.usage, age_s=_age(old.usage, now)),
    )


def _number(loaded: list[_Loaded]) -> tuple[AccountSnapshot, ...]:
    grouped: dict[str, list[_Loaded]] = {"grok": [], "codex": [], "agy": [], "pi": []}
    for item in loaded:
        grouped.setdefault(item.provider, []).append(item)
    accounts: list[AccountSnapshot] = []
    for provider, prefix in (("grok", "G"), ("codex", "C"), ("agy", "A"), ("pi", "P")):
        rows = sorted(grouped.get(provider, []), key=lambda row: (row.email, row.org_uuid))
        width = len(rows)
        for index, row in enumerate(rows, start=1):
            number = prefix if width == 1 else f"{prefix}{index}"
            accounts.append(
                AccountSnapshot(
                    number=number,
                    email=row.email,
                    org_name=row.org_name,
                    org_uuid=row.org_uuid,
                    is_active=False,
                    kind=provider,
                    switchable=False,
                    usage=row.usage,
                    watched_only=True,
                )
            )
    return tuple(accounts)


def _measured_usage(windows: dict | None, now: float) -> UsageEntry:
    if not windows:
        return _error_usage(now, "usage not reported")
    return UsageEntry(last_good=windows, fetched_at=now, age_s=0.0)


def _expired_usage(now: float) -> UsageEntry:
    return UsageEntry(sentinel=SESSION_EXPIRED, fetched_at=now, age_s=0.0)


def _status_usage(status: int | None, now: float) -> UsageEntry:
    if status in (401, 403):
        return _expired_usage(now)
    return _error_usage(now, "usage fetch failed")


def _error_usage(now: float, note: str) -> UsageEntry:
    return UsageEntry(last_error=note, fetched_at=now, age_s=0.0)


def _reage(
    accounts: tuple[AccountSnapshot, ...], now: float
) -> tuple[AccountSnapshot, ...]:
    return tuple(
        replace(acc, usage=replace(acc.usage, age_s=_age(acc.usage, now)))
        for acc in accounts
    )


def _age(usage: UsageEntry, now: float) -> float | None:
    if usage.fetched_at is None:
        return usage.age_s
    return max(0.0, now - usage.fetched_at)


def _codex_window(
    window: object, now: float, fallback: str
) -> tuple[str, dict] | None:
    if not isinstance(window, dict):
        return None
    entry: dict = {}
    pct = window.get("used_percent")
    if isinstance(pct, (int, float)):
        entry["pct"] = float(pct)
    reset_at = window.get("reset_at")
    if isinstance(reset_at, (int, float)) and reset_at > 0:
        entry["resets_at"] = _iso(float(reset_at))
    else:
        after = window.get("reset_after_seconds")
        if isinstance(after, (int, float)):
            entry["resets_at"] = _iso(now + float(after))
    if "pct" not in entry and "resets_at" not in entry:
        return None
    seconds = window.get("limit_window_seconds")
    slot = _window_slot(seconds) or fallback
    if slot == "scoped":
        days = 1
        if isinstance(seconds, (int, float)) and seconds > 0:
            days = max(1, round(float(seconds) / 86400))
        entry["name"] = f"{days}d"
    return slot, entry


def _window_slot(seconds: object) -> str | None:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    if seconds <= _SHORT_WINDOW_S:
        return "five_hour"
    if _WEEK_LO_S <= seconds <= _WEEK_HI_S:
        return "seven_day"
    return "scoped"


def _get_json(url: str, headers: dict[str, str]) -> tuple[int | None, dict | None]:
    request = urllib.request.Request(url, headers=headers, method="GET")
    return _read_json_response(request)


def _read_json(path: Path) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _jwt_expired(token: str, now: float) -> bool:
    exp = _jwt_exp(token)
    if exp is None:
        return False
    return exp <= now + _EXPIRY_MARGIN_S


def _jwt_exp(token: str) -> float | None:
    try:
        payload = token.split(".")[1]
    except IndexError:
        return None
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload))
    except (json.JSONDecodeError, ValueError):
        return None
    exp = data.get("exp") if isinstance(data, dict) else None
    if isinstance(exp, (int, float)):
        return float(exp)
    return None


def _iso_stamp(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso_expired(value: object, now: float) -> bool:
    stamp = _iso_stamp(value)
    if stamp is None:
        return False
    return stamp <= now + _EXPIRY_MARGIN_S


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()


def _str(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None
