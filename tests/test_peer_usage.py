"""Grok, Codex, Antigravity, and pi rows on the cswap watch screen."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap.peer_usage import (
    PeerUsageSource,
    _grok_label,
    agy_windows,
    codex_windows,
    discover_agy_homes,
    discover_auth_files,
    discover_pi_auth,
    grok_windows,
    pi_windows,
    plan_label,
)


class _Resp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


_GROK_CREDITS = {
    "config": {
        "currentPeriod": {
            "type": "USAGE_PERIOD_TYPE_WEEKLY",
            "end": "2026-11-08T05:49:08+00:00",
        },
        "billingPeriodEnd": "2026-11-08T05:49:08+00:00",
        "creditUsagePercent": 41.0,
        "productUsage": [{"product": "GrokBuild", "usagePercent": 41.0}],
        "isUnifiedBillingUser": True,
    }
}

_GROK_OMITTED = {
    "config": {
        "currentPeriod": {
            "type": "USAGE_PERIOD_TYPE_WEEKLY",
            "end": "2026-11-08T05:49:08+00:00",
        },
        "billingPeriodEnd": "2026-11-08T05:49:08+00:00",
        "isUnifiedBillingUser": True,
    }
}

_GROK_ALLOWANCE = {
    "config": {
        "monthlyLimit": {"val": 20000},
        "used": {"val": 5000},
        "billingPeriodEnd": "2026-12-01T00:00:00+00:00",
        "onDemandCap": {"val": 10000},
        "onDemandUsed": {"val": 2500},
    }
}

_CODEX = {
    "email": "isaac@example.com",
    "plan_type": "self_serve_business_prolite",
    "rate_limit": {
        "primary_window": {
            "used_percent": 56,
            "limit_window_seconds": 604800,
            "reset_at": 1793774319,
        },
        "secondary_window": None,
    },
}


@pytest.fixture(autouse=True)
def _peer_usage_enabled(monkeypatch):
    """The suite disables external rows so other tests never call the usage host."""
    monkeypatch.setenv("CSWAP_WATCH_EXTERNAL", "1")


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _grok_auth(path: Path, *, expires: str = "2099-01-01T00:00:00+00:00") -> None:
    _write(
        path,
        {
            "scope": {
                "key": "test-token",
                "email": "grok@example.com",
                "user_id": "user-1",
                "expires_at": expires,
            }
        },
    )
    _write(path.parent / "version.json", {"version": "1.0.70"})


def _codex_auth(path: Path) -> None:
    _write(
        path,
        {
            "auth_mode": "chatgpt",
            "tokens": {"access_token": "not-a-jwt", "account_id": "acc-1"},
        },
    )


def _route(request, timeout=None):  # noqa: ARG001
    url = request.full_url
    if "format=credits" in url:
        return _Resp(_GROK_OMITTED)
    if url.endswith("/v1/billing"):
        return _Resp(_GROK_ALLOWANCE)
    if url.endswith("/v1/settings"):
        return _Resp({"subscription_tier_display": "SuperGrok Plus"})
    if "wham/usage" in url:
        return _Resp(_CODEX)
    raise AssertionError(url)


def test_grok_windows_keep_percent_and_products():
    windows = grok_windows(_GROK_CREDITS)
    assert windows is not None
    assert windows["seven_day"]["pct"] == 41.0
    assert windows["seven_day"]["resets_at"] == "2026-11-08T05:49:08+00:00"
    assert windows["scoped"] == [
        {
            "name": "GrokBuild",
            "pct": 41.0,
            "resets_at": "2026-11-08T05:49:08+00:00",
        }
    ]


def test_grok_windows_include_the_team_api_allowance():
    windows = grok_windows(_GROK_CREDITS, _GROK_ALLOWANCE)
    assert windows is not None
    assert windows["spend"]["used"] == 50
    assert windows["spend"]["limit"] == 200
    assert windows["spend"]["pct"] == 25
    assert windows["spend"]["resets_at"] == "2026-12-01T00:00:00+00:00"
    assert windows["scoped"][-1] == {"name": "extra", "pct": 25.0, "pace": False}


def test_on_demand_is_the_dollar_row_when_there_is_no_monthly_cap():
    windows = grok_windows(
        {
            "config": {
                "onDemandCap": {"val": 8000},
                "onDemandUsed": {"val": 2000},
            }
        }
    )
    assert windows is not None
    assert windows["spend"]["used"] == 20
    assert windows["spend"]["limit"] == 80
    assert "scoped" not in windows


def test_monthly_period_is_not_labelled_7d():
    windows = grok_windows(
        {
            "config": {
                "creditUsagePercent": 40,
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_MONTHLY",
                    "end": "2026-12-01T00:00:00Z",
                },
            }
        }
    )
    assert windows is not None
    assert "seven_day" not in windows
    assert windows["scoped"][0]["name"] == "30d"
    assert windows["scoped"][0]["pct"] == 40
    assert windows["scoped"][0]["pace"] is False


def test_grok_windows_omit_a_percent_the_api_did_not_send():
    windows = grok_windows(_GROK_OMITTED)
    assert windows is not None
    assert "pct" not in windows["seven_day"]
    assert "note" not in windows["seven_day"]
    assert windows["seven_day"]["resets_at"].startswith("2026-11-08")


def test_grok_team_managed_omitted_percent_labels_managed_by_team():
    from claude_swap.models import AccountSnapshot
    from claude_swap.tui.widgets import account_card_text
    from claude_swap.usage_store import UsageEntry

    windows = grok_windows(_GROK_OMITTED, team_managed=True)
    assert windows is not None
    assert windows["seven_day"]["note"] == "managed by team"
    acc = AccountSnapshot(
        number="G",
        email="grok@example.com",
        org_name="Impossible · SuperGrok Heavy",
        org_uuid="u1",
        is_active=False,
        kind="grok",
        switchable=False,
        watched_only=True,
        usage=UsageEntry(last_good=windows, fetched_at=1_700_000_000, age_s=0.0),
    )
    rendered = account_card_text(acc, width=100, now=1_700_000_000).plain
    assert "managed by team" in rendered
    assert "usage unknown" not in rendered


def test_codex_weekly_primary_is_the_seven_day_row():
    windows = codex_windows(_CODEX, now=1793700000)
    assert windows is not None
    assert windows["seven_day"]["pct"] == 56.0
    assert "five_hour" not in windows
    assert windows["seven_day"]["resets_at"].startswith("2026-")


def test_codex_short_and_weekly_windows():
    body = {
        "rate_limit": {
            "primary_window": {
                "used_percent": 12,
                "limit_window_seconds": 18000,
                "reset_at": 1793703600,
            },
            "secondary_window": {
                "used_percent": 80,
                "limit_window_seconds": 604800,
                "reset_at": 1794000000,
            },
        }
    }
    windows = codex_windows(body, now=1793700000)
    assert windows is not None
    assert windows["five_hour"]["pct"] == 12
    assert windows["seven_day"]["pct"] == 80


def test_codex_long_window_is_labeled_in_days():
    body = {
        "rate_limit": {
            "primary_window": {
                "used_percent": 10,
                "limit_window_seconds": 30 * 86400,
                "reset_at": 1796000000,
            }
        }
    }
    windows = codex_windows(body, now=1793700000)
    assert windows is not None
    assert windows["scoped"][0]["name"] == "30d"
    assert windows["scoped"][0]["pct"] == 10


def test_grok_label_names_personal_and_team():
    assert _grok_label({"principal_type": "User"}, "Super") == "personal · Super"
    assert _grok_label(
        {"principal_type": "Team", "team_name": "Impossible"}, None
    ) == "Impossible"
    assert _grok_label({}, "SuperGrok Plus") == "grok · SuperGrok Plus"


_AGY = {
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "window": "weekly",
                            "remaining_fraction": 0.25,
                            "reset_time": "2026-12-14T02:52:12Z",
                        },
                        {
                            "window": "5h",
                            "remaining_fraction": 0.75,
                            "reset_time": "2026-12-08T08:52:12Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "window": "weekly",
                            "remaining_fraction": 1,
                            "reset_time": "1970-01-01T00:00:00Z",
                        },
                        {
                            "window": "5h",
                            "remaining_fraction": 0.5,
                            "reset_time": "2026-12-08T04:00:00Z",
                        },
                    ],
                },
            ]
        },
    },
}


def _agy_home(home: Path) -> Path:
    path = home / ".gemini" / "antigravity-cli"
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_agy_windows_turn_remaining_into_used_percent():
    windows = agy_windows(_AGY)
    assert windows is not None
    assert windows["seven_day"]["pct"] == 75
    assert windows["seven_day"]["name"] == "Gemini 7d"
    assert windows["seven_day"]["resets_at"] == "2026-12-14T02:52:12Z"
    assert windows["five_hour"]["pct"] == 25
    assert windows["five_hour"]["name"] == "Gemini 5h"
    assert windows["scoped"][0]["name"] == "Claude 7d"
    assert windows["scoped"][0]["pct"] == 0
    assert "resets_at" not in windows["scoped"][0]
    assert windows["scoped"][1] == {
        "name": "Claude 5h",
        "pct": 50.0,
        "resets_at": "2026-12-08T04:00:00Z",
        "pace": False,
    }


def test_agy_windows_one_group_keeps_the_5h_and_7d_labels():
    windows = agy_windows(
        {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"window": "5h", "remaining_fraction": 0.5},
                        {"window": "weekly", "remaining_fraction": 0.5},
                    ],
                }
            ]
        }
    )
    assert windows is not None
    assert "name" not in windows["five_hour"]
    assert "name" not in windows["seven_day"]
    assert windows["five_hour"]["pct"] == 50
    assert "scoped" not in windows


def test_agy_named_windows_render_with_those_names():
    from claude_swap.tui.widgets import _pace_suffix, usage_rows

    rows = usage_rows(agy_windows(_AGY), now=1_700_000_000)
    assert [label for label, _pct, _suffix, _full in rows] == [
        "Gemini 5h",
        "Gemini 7d",
        "Claude 7d",
        "Claude 5h",
    ]
    assert _pace_suffix(
        {"pct": 90, "resets_at": "2099-01-08T00:00:00+00:00", "pace": False},
        fetched_at=1_700_000_000,
    ) == ""


def test_discover_agy_home(tmp_path):
    assert discover_agy_homes(tmp_path) == ()
    path = _agy_home(tmp_path)
    assert discover_agy_homes(tmp_path) == (path,)


def test_discover_agy_profiles_and_dedupes_env(tmp_path, monkeypatch):
    default = _agy_home(tmp_path)
    extra = tmp_path / ".gemini-alt" / "antigravity-cli"
    extra.mkdir(parents=True)
    other = tmp_path / "custom-gemini"
    (other / "antigravity-cli").mkdir(parents=True)
    monkeypatch.setenv("ANTIGRAVITY_GEMINI_DIR", ".gemini")
    assert discover_agy_homes(tmp_path) == tuple(sorted((default, extra), key=str))
    monkeypatch.setenv("ANTIGRAVITY_GEMINI_DIR", str(tmp_path / ".gemini"))
    assert discover_agy_homes(tmp_path) == tuple(sorted((default, extra), key=str))
    monkeypatch.setenv("ANTIGRAVITY_GEMINI_DIR", str(other))
    assert discover_agy_homes(tmp_path) == tuple(
        sorted((default, extra, other / "antigravity-cli"), key=str)
    )


def test_extra_agy_home_is_a_separate_file_login(tmp_path, monkeypatch):
    import json as _json

    default = _agy_home(tmp_path)
    extra_dir = tmp_path / ".gemini-alt"
    extra = extra_dir / "antigravity-cli"
    extra.mkdir(parents=True)
    calls: list[tuple[list[str], dict | None]] = []

    def run(argv, **kwargs):
        argv = list(argv)
        calls.append((argv, kwargs.get("env")))
        log = Path(argv[argv.index("--log-file") + 1])
        email = "alt@example.com" if "--gemini_dir" in argv else "main@example.com"
        log.write_text(
            f"applyAuthResult: email={email}, authMethod=consumer\n",
            encoding="utf-8",
        )

        class Done:
            returncode = 0
            stdout = _json.dumps(_AGY)
            stderr = ""

        return Done()

    monkeypatch.setattr("claude_swap.peer_usage.shutil.which", lambda *_a, **_k: "agy")
    monkeypatch.setattr("claude_swap.peer_usage.subprocess.run", run)
    accounts = PeerUsageSource(tmp_path).take()
    by_email = {acc.email: acc for acc in accounts}
    assert set(by_email) == {"alt@example.com", "main@example.com"}
    assert [acc.number for acc in accounts] == ["A1", "A2"]
    assert by_email["alt@example.com"].org_uuid == str(extra)
    assert by_email["main@example.com"].org_uuid == str(default)
    default_call = next(call for call in calls if "--gemini_dir" not in call[0])
    extra_call = next(call for call in calls if "--gemini_dir" in call[0])
    assert default_call[1] is None
    assert extra_call[0][extra_call[0].index("--gemini_dir") + 1] == str(extra_dir)
    assert extra_call[1] is not None
    assert extra_call[1]["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"


def test_agy_row_is_watched_only(tmp_path, monkeypatch):
    _agy_home(tmp_path)
    monkeypatch.setattr(
        "claude_swap.peer_usage._query_agy",
        lambda *_a, **_k: ("agy@example.com", _AGY, 200),
    )
    accounts = PeerUsageSource(tmp_path).take()
    assert len(accounts) == 1
    assert accounts[0].number == "A"
    assert accounts[0].email == "agy@example.com"
    assert accounts[0].org_name == "agy"
    assert accounts[0].watched_only is True
    assert accounts[0].switchable is False
    assert accounts[0].usage.last_good["five_hour"]["pct"] == 25


def test_missing_agy_binary_does_not_spawn(tmp_path, monkeypatch):
    _agy_home(tmp_path)
    monkeypatch.setattr("claude_swap.peer_usage.shutil.which", lambda *_a, **_k: None)

    def boom(*_a, **_k):
        raise AssertionError("spawned")

    monkeypatch.setattr("claude_swap.peer_usage.subprocess.run", boom)
    accounts = PeerUsageSource(tmp_path).take()
    assert accounts[0].number == "A"
    assert accounts[0].usage.last_error == "agy is not installed"


def test_failed_agy_query_keeps_the_last_reading(tmp_path, monkeypatch):
    _agy_home(tmp_path)
    state = {"status": 200}

    def query(*_a, **_k):
        if state["status"] != 200:
            return "agy@example.com", None, state["status"]
        return "agy@example.com", _AGY, 200

    monkeypatch.setattr("claude_swap.peer_usage._query_agy", query)
    source = PeerUsageSource(tmp_path)
    assert source.take()[0].usage.last_good["seven_day"]["pct"] == 75
    state["status"] = None
    kept = source.take(full=True)
    assert kept[0].usage.last_good["seven_day"]["pct"] == 75
    state["status"] = 401
    expired = source.take(full=True)
    assert expired[0].usage.sentinel == "session expired"


def test_plan_label_shortens_the_codex_business_name():
    assert plan_label("self_serve_business_prolite") == "prolite"


def test_discover_profiles_and_dedupes_env_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    _grok_auth(home / ".grok" / "auth.json")
    _grok_auth(home / ".grok-alt" / "auth.json")
    _codex_auth(home / ".codex" / "auth.json")
    monkeypatch.setenv("GROK_HOME", str(home / ".grok"))
    found = discover_auth_files(home)
    grok = [path for provider, path in found if provider == "grok"]
    codex = [path for provider, path in found if provider == "codex"]
    assert len(grok) == 2
    assert len(codex) == 1


def test_expired_grok_session_is_refreshed_before_the_fetch(tmp_path, monkeypatch):
    from claude_swap import peer_usage as ext

    path = tmp_path / ".grok" / "auth.json"
    _write(
        path,
        {
            "https://auth.x.ai::client": {
                "key": "old-token",
                "email": "grok@example.com",
                "user_id": "user-1",
                "expires_at": "2000-01-01T00:00:00+00:00",
                "refresh_token": "old-refresh",
                "oidc_issuer": "https://auth.x.ai",
                "oidc_client_id": "client",
                "principal_type": "Team",
                "team_name": "Impossible",
                "auth_mode": "oidc",
            }
        },
    )
    _write(path.parent / "version.json", {"version": "1.0.70"})
    ext._token_endpoints.clear()
    seen: dict[str, str] = {}

    def fake(request, timeout=None):  # noqa: ARG001
        url = request.full_url
        if url.endswith("/.well-known/openid-configuration"):
            return _Resp({"token_endpoint": "https://auth.x.ai/oauth2/token"})
        if url.endswith("/oauth2/token"):
            body = request.data.decode()
            assert "grant_type=refresh_token" in body
            assert "refresh_token=old-refresh" in body
            assert "client_id=client" in body
            return _Resp(
                {
                    "access_token": "new-token",
                    "refresh_token": "new-refresh",
                    "expires_in": 21600,
                }
            )
        seen["auth"] = request.get_header("Authorization")
        return _route(request, timeout)

    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", fake)
    accounts = PeerUsageSource(tmp_path).take()
    assert accounts[0].usage.sentinel is None
    assert accounts[0].org_name.startswith("Impossible")
    assert seen["auth"] == "Bearer new-token"
    saved = json.loads(path.read_text(encoding="utf-8"))
    entry = next(iter(saved.values()))
    assert entry["key"] == "new-token"
    assert entry["refresh_token"] == "new-refresh"
    assert not entry["expires_at"].startswith("2000-")


def test_failed_refresh_leaves_the_session_expired(tmp_path, monkeypatch):
    import io
    import urllib.error

    path = tmp_path / ".grok" / "auth.json"
    _write(
        path,
        {
            "scope": {
                "key": "old-token",
                "email": "grok@example.com",
                "user_id": "user-1",
                "expires_at": "2000-01-01T00:00:00+00:00",
                "refresh_token": "old-refresh",
                "oidc_issuer": "https://auth.x.ai",
                "oidc_client_id": "client",
            }
        },
    )

    def fake(request, timeout=None):  # noqa: ARG001
        url = request.full_url
        if url.endswith("/.well-known/openid-configuration"):
            return _Resp({"token_endpoint": "https://auth.x.ai/oauth2/token"})
        raise urllib.error.HTTPError(
            url, 400, "bad", hdrs=None, fp=io.BytesIO(b"{}")
        )

    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", fake)
    accounts = PeerUsageSource(tmp_path).take()
    assert accounts[0].usage.sentinel == "session expired"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["scope"]["key"] == "old-token"


def test_expired_grok_session_does_not_call_the_network(tmp_path, monkeypatch):
    _grok_auth(tmp_path / ".grok" / "auth.json", expires="2000-01-01T00:00:00+00:00")

    def boom(*args, **kwargs):  # noqa: ARG001
        raise AssertionError("network")

    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", boom)
    accounts = PeerUsageSource(tmp_path).take()
    assert len(accounts) == 1
    assert accounts[0].number == "G"
    assert accounts[0].watched_only is True
    assert accounts[0].switchable is False
    assert accounts[0].usage.sentinel == "session expired"


def test_source_reads_both_logins_and_caches(tmp_path, monkeypatch):
    _grok_auth(tmp_path / ".grok" / "auth.json")
    _codex_auth(tmp_path / ".codex" / "auth.json")
    calls = {"n": 0}

    def counting(request, timeout=None):
        calls["n"] += 1
        return _route(request, timeout)

    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", counting)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr("claude_swap.peer_usage.time.time", lambda: clock["t"])
    source = PeerUsageSource(tmp_path)
    first = source.take()
    assert [acc.number for acc in first] == ["G", "C"]
    assert first[0].email == "grok@example.com"
    assert first[0].org_name == "grok · SuperGrok Plus"
    assert "pct" not in first[0].usage.last_good["seven_day"]
    assert first[0].usage.last_good["spend"]["pct"] == 25
    assert first[0].usage.last_good["scoped"][-1]["name"] == "extra"
    assert first[1].email == "isaac@example.com"
    assert first[1].org_name == "codex · prolite"
    assert first[1].usage.last_good["seven_day"]["pct"] == 56
    assert all(acc.watched_only and not acc.switchable for acc in first)
    billed = calls["n"]
    clock["t"] += 30
    again = source.take()
    assert calls["n"] == billed
    assert again[1].usage.age_s == 30
    clock["t"] += 60
    source.take()
    assert calls["n"] > billed


def test_failed_refresh_keeps_the_last_codex_reading(tmp_path, monkeypatch):
    _codex_auth(tmp_path / ".codex" / "auth.json")
    state = {"fail": False}

    def flaky(request, timeout=None):
        if state["fail"]:
            raise OSError("offline")
        return _route(request, timeout)

    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", flaky)
    source = PeerUsageSource(tmp_path)
    assert source.take()[0].usage.last_good["seven_day"]["pct"] == 56
    state["fail"] = True
    kept = source.take(full=True)
    assert kept[0].usage.last_good["seven_day"]["pct"] == 56


def test_window_without_a_percent_renders_unknown():
    from claude_swap.tui.widgets import usage_rows

    rows = usage_rows(
        {"seven_day": {"resets_at": "2099-01-02T00:00:00+00:00"}},
        now=1_700_000_000,
    )
    assert rows[0][0] == "7d"
    assert rows[0][1] is None
    assert rows[0][2].startswith("resets")


@pytest.mark.asyncio
async def test_watch_lists_peers_and_will_not_switch_them(tmp_path, monkeypatch):
    from tests.test_tui import FakeSwitcher, make_account, make_app, settle

    monkeypatch.setenv("CSWAP_WATCH_EXTERNAL", "1")
    home = Path.home()
    _grok_auth(home / ".grok" / "auth.json")
    _codex_auth(home / ".codex" / "auth.json")
    _agy_home(home)
    # Keep the row list deterministic on machines that have a real pi login.
    monkeypatch.setattr("claude_swap.peer_usage.discover_pi_auth", lambda *_a: ())
    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", _route)
    monkeypatch.setattr(
        "claude_swap.peer_usage._query_agy",
        lambda *_a, **_k: ("agy@example.com", _AGY, 200),
    )

    fake = FakeSwitcher(
        [make_account(1, active=True), make_account(2)], tmp_path
    )
    app = make_app(fake)
    async with app.run_test(size=(100, 40)) as pilot:
        await settle(pilot)
        await pilot.press("w")
        await settle(pilot)
        from textual.widgets import ListView

        from claude_swap.tui.dashboard import SwitchScreen, WatchScreen
        from claude_swap.tui.widgets import AccountItem

        assert isinstance(app.screen, WatchScreen)
        numbers = [
            item.number
            for item in app.screen.query_one("#accounts", ListView).query(AccountItem)
        ]
        assert numbers == ["1", "2", "G", "C", "A"]

        await pilot.press("s", "down", "down", "enter")
        await settle(pilot)
        assert not any(call[0] == "switch_to" for call in fake.calls)
        assert app.screen._selecting is True

        await pilot.press("escape", "escape")
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        assert isinstance(app.screen, SwitchScreen)
        switch_numbers = [
            item.number
            for item in app.screen.query_one("#accounts", ListView).query(AccountItem)
        ]
        assert switch_numbers == ["1", "2"]


_PI_QUOTA = {
    "buckets": [
        {
            "bucketId": "gemini-weekly",
            "remainingFraction": 0.25,
            "resetTime": "2026-12-14T02:52:12Z",
        },
        {
            "bucketId": "gemini-5h",
            "remainingFraction": 0.75,
            "resetTime": "2026-12-08T08:52:12Z",
        },
        {"bucketId": "3p-weekly", "remainingFraction": 1},
        {"bucketId": "3p-5h", "remainingFraction": 0.5},
    ]
}


def _pi_auth(path: Path, *, expires_ms: int = 4_000_000_000_000, access: str = "tok") -> None:
    _write(
        path,
        {
            "google-ai-ultra": {
                "type": "oauth",
                "access": access,
                "refresh": "refresh-token",
                "expires": expires_ms,
                "dpopKey": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "d"},
            }
        },
    )


def test_pi_windows_map_buckets_onto_the_agy_rows():
    windows = pi_windows(_PI_QUOTA)
    assert windows is not None
    assert windows["seven_day"]["pct"] == 75
    assert windows["seven_day"]["name"] == "Gemini 7d"
    assert windows["seven_day"]["resets_at"] == "2026-12-14T02:52:12Z"
    assert windows["five_hour"]["pct"] == pytest.approx(25.0)
    assert windows["five_hour"]["name"] == "Gemini 5h"
    assert windows["scoped"][0]["name"] == "Claude 7d"
    assert windows["scoped"][0]["pct"] == 0
    assert windows["scoped"][1] == {
        "name": "Claude 5h",
        "pct": 50.0,
        "pace": False,
    }


def test_pi_windows_accept_snake_case_and_unknown_groups():
    windows = pi_windows(
        {
            "buckets": [
                {
                    "id": "some-weekly",
                    "remaining_fraction": 0.5,
                    "reset_time": "2026-12-14T02:52:12Z",
                },
                {"bucketId": "", "remainingFraction": 1},  # nothing to draw
            ]
        }
    )
    assert windows is not None
    assert windows["seven_day"]["pct"] == 50
    # One group keeps the plain 7d label instead of a named side bar.
    assert "name" not in windows["seven_day"]


def test_pi_windows_without_buckets_are_none():
    assert pi_windows({}) is None
    assert pi_windows({"buckets": "nope"}) is None


def test_discover_pi_auth(tmp_path, monkeypatch):
    home = tmp_path / "home"
    default = home / ".pi" / "agent" / "auth.json"
    _pi_auth(default)
    profile = home / ".pi-alt" / "agent" / "auth.json"
    _pi_auth(profile)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(home / ".pi" / "agent"))
    assert set(discover_pi_auth(home)) == {default, profile}
    # A relative env path is ignored, like the agy discovery rule.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", ".pi")
    assert set(discover_pi_auth(home)) == {default, profile}


def test_pi_row_is_watched_only_and_numbered(tmp_path, monkeypatch):
    _pi_auth(tmp_path / ".pi" / "agent" / "auth.json")
    seen: list[str] = []

    def quota(access, now):  # noqa: ARG001
        seen.append(access)
        return 200, _PI_QUOTA

    monkeypatch.setattr("claude_swap.peer_usage._pi_quota_request", quota)
    accounts = PeerUsageSource(tmp_path).take()
    assert len(accounts) == 1
    assert accounts[0].number == "P"
    assert accounts[0].kind == "pi"
    assert accounts[0].watched_only is True
    assert accounts[0].switchable is False
    assert seen == ["tok"]
    assert accounts[0].usage.last_good["seven_day"]["pct"] == 75


def test_pi_without_a_login_reports_the_missing_sign_in(tmp_path):
    _write(tmp_path / ".pi" / "agent" / "auth.json", {"anthropic": {"type": "oauth"}})
    accounts = PeerUsageSource(tmp_path).take()
    assert accounts[0].number == "P"
    assert accounts[0].usage.last_error == "pi: no Google AI Ultra login"


def test_pi_scope_403_asks_for_a_relogin(tmp_path, monkeypatch):
    _pi_auth(tmp_path / ".pi" / "agent" / "auth.json")
    monkeypatch.setattr(
        "claude_swap.peer_usage._pi_quota_request",
        lambda *_a: (403, {"error": {"message": "Request had insufficient authentication scopes."}}),
    )
    accounts = PeerUsageSource(tmp_path).take()
    assert "quota scope" in accounts[0].usage.last_error
    assert "/login" in accounts[0].usage.last_error


def test_pi_expired_token_is_refreshed_before_the_fetch(tmp_path, monkeypatch):
    path = tmp_path / ".pi" / "agent" / "auth.json"
    _pi_auth(path, expires_ms=1_000, access="old-token")
    seen: list[str] = []

    def refresh(target):  # noqa: ARG001
        _pi_auth(path, expires_ms=4_000_000_000_000, access="new-token")
        return True

    def quota(access, now):  # noqa: ARG001
        seen.append(access)
        return 200, _PI_QUOTA

    monkeypatch.setattr("claude_swap.peer_usage._refresh_pi_token", refresh)
    monkeypatch.setattr("claude_swap.peer_usage._pi_quota_request", quota)
    accounts = PeerUsageSource(tmp_path).take()
    assert seen == ["new-token"]
    assert accounts[0].usage.last_good["seven_day"]["pct"] == 75


def test_pi_failed_refresh_reports_an_error_row(tmp_path, monkeypatch):
    _pi_auth(tmp_path / ".pi" / "agent" / "auth.json", expires_ms=1_000)

    def boom(*_a, **_k):  # noqa: ARG001
        raise AssertionError("network")

    monkeypatch.setattr("claude_swap.peer_usage._refresh_pi_token", lambda *_a: False)
    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", boom)
    accounts = PeerUsageSource(tmp_path).take()
    assert accounts[0].usage.last_error == "pi token expired and refresh failed"


def test_pi_transport_failure_keeps_the_last_reading(tmp_path, monkeypatch):
    _pi_auth(tmp_path / ".pi" / "agent" / "auth.json")
    state = {"status": 200}

    def quota(access, now):  # noqa: ARG001
        return state["status"], _PI_QUOTA if state["status"] == 200 else "offline"

    monkeypatch.setattr("claude_swap.peer_usage._pi_quota_request", quota)
    source = PeerUsageSource(tmp_path)
    assert source.take()[0].usage.last_good["seven_day"]["pct"] == 75
    state["status"] = None
    kept = source.take(full=True)
    assert kept[0].usage.last_good["seven_day"]["pct"] == 75


def _grok_entry(refresh: str) -> dict:
    return {
        "key": "old-token",
        "email": "grok@example.com",
        "user_id": "user-1",
        "expires_at": "2000-01-01T00:00:00+00:00",
        "refresh_token": refresh,
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "client",
    }


def test_grok_refresh_adopts_a_rotation_another_writer_already_saved(tmp_path, monkeypatch):
    from claude_swap import peer_usage as ext

    path = tmp_path / ".grok" / "auth.json"
    stale = {"scope": _grok_entry("used-refresh")}
    newer = _grok_entry("rotated-refresh")
    newer["key"] = "their-token"
    _write(path, {"scope": newer})

    def no_network(request, timeout=None):  # noqa: ARG001
        raise AssertionError("a spent refresh token must not be sent")

    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", no_network)
    entry = ext._maybe_refresh_grok(path, stale, stale["scope"], 1_800_000_000.0)

    assert entry["refresh_token"] == "rotated-refresh"
    assert entry["key"] == "their-token"
    assert json.loads(path.read_text())["scope"]["refresh_token"] == "rotated-refresh"


def test_grok_refresh_writes_privately_and_keeps_other_entries(tmp_path, monkeypatch):
    import stat
    import sys

    from claude_swap import peer_usage as ext

    path = tmp_path / ".grok" / "auth.json"
    data = {"scope": _grok_entry("old-refresh")}
    _write(path, {"scope": _grok_entry("old-refresh"), "other": {"key": "api", "auth_mode": "api_key"}})
    ext._token_endpoints.clear()

    def fake(request, timeout=None):  # noqa: ARG001
        if request.full_url.endswith("/.well-known/openid-configuration"):
            return _Resp({"token_endpoint": "https://auth.x.ai/oauth2/token"})
        return _Resp({"access_token": "new-token", "refresh_token": "new-refresh", "expires_in": 3600})

    monkeypatch.setattr("claude_swap.peer_usage.urllib.request.urlopen", fake)
    entry = ext._maybe_refresh_grok(path, data, data["scope"], 1_800_000_000.0)

    assert entry["refresh_token"] == "new-refresh"
    saved = json.loads(path.read_text())
    assert saved["scope"]["refresh_token"] == "new-refresh"
    assert saved["other"] == {"key": "api", "auth_mode": "api_key"}
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
