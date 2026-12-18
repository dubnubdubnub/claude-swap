"""`cswap codex` — save, list, and switch Codex CLI logins."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from claude_swap.autoswitch import TickOutcome
from claude_swap.codex_accounts import (
    CodexAccountError,
    CodexSlot,
    CodexStore,
    DaemonRestartResult,
    codex_daemon_pids,
    find_codex,
    open_store,
    scan_codex_processes,
)
from claude_swap.codex_auto import CodexAutoEngine, decay_usage
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.json_output import SCHEMA_VERSION
from claude_swap.paths import get_backup_root
from claude_swap.printer import accent, dimmed, error, yellowed
from claude_swap.settings import load_settings


def codex_command(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="cswap codex",
        description=(
            "Save Codex CLI logins and swap the live ~/.codex/auth.json. "
            "`cswap auto` rotates the saved logins with the same threshold "
            "as Claude. cswap never runs `codex logout`."
        ),
    )
    parser.add_argument("--debug", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("add", help="Save the Codex account that is logged in now")
    sub.add_parser("status", help="Show which saved account is the live login")

    list_parser = sub.add_parser("list", help="List saved Codex accounts")
    list_parser.add_argument("--json", action="store_true")

    switch_parser = sub.add_parser(
        "switch",
        help="Make a saved account the live login (no argument rotates)",
    )
    switch_parser.add_argument(
        "target",
        nargs="?",
        help="Slot number, email, or account id. Omit to rotate.",
    )

    remove_parser = sub.add_parser("remove", help="Forget a saved account")
    remove_parser.add_argument("target")

    for name, help_text, disabled in (
        ("disable", "Hold an account out of auto-rotation", True),
        ("enable", "Put an account back in auto-rotation", False),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("target")
        command.set_defaults(disabled=disabled)

    import_parser = sub.add_parser(
        "import",
        help="Save an existing auth.json or CODEX_HOME without changing the live login",
    )
    import_parser.add_argument("path")
    import_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Replace the saved login even if it looks newer or freshness is "
            "unknown (the replaced copy is kept under conflicts/)"
        ),
    )

    login_parser = sub.add_parser(
        "login",
        help=(
            "Log in another Codex account and save it. While a Codex process "
            "uses the live home, the login happens in a temporary home and "
            "the live auth file is left alone"
        ),
    )
    login_parser.add_argument(
        "codex_args",
        nargs=argparse.REMAINDER,
        help="Extra arguments for `codex login`, for example --device-auth",
    )

    run_parser = sub.add_parser(
        "run",
        help="Apply one auto-switch tick, then exec codex",
    )
    run_parser.add_argument("codex_args", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)
    try:
        store = open_store(get_backup_root())
        _dispatch(store, args)
    except (CodexAccountError, ClaudeSwitchError) as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _dispatch(store: CodexStore, args: argparse.Namespace) -> None:
    action = args.action
    if action == "add":
        slot = store.add_current()
        print(f"{accent('Saved')} Codex slot {slot.number} ({_label(slot)})")
        return
    if action == "list":
        _list(store, json_output=args.json)
        return
    if action == "status":
        _status(store)
        return
    if action == "switch":
        slot = (
            store.rotate(live_users=store.live_users)
            if not args.target
            else store.switch_to(args.target, live_users=store.live_users)
        )
        print(f"{accent('Codex login')} is slot {slot.number} ({_label(slot)})")
        _print_post_switch_status(store)
        return
    if action == "remove":
        slot = store.remove(args.target)
        print(f"{accent('Removed')} Codex slot {slot.number} ({_label(slot)})")
        print(dimmed("The live auth file was left in place."))
        return
    if action in ("disable", "enable"):
        slot = store.set_disabled(args.target, args.disabled)
        state = "disabled" if slot.disabled else "enabled"
        print(f"{accent(state)} Codex slot {slot.number} ({_label(slot)})")
        return
    if action == "import":
        path = _auth_path(args.path)
        slot = store.add_auth_file(path, force=args.force)
        print(f"{accent('Saved')} Codex slot {slot.number} ({_label(slot)}) from {path}")
        return
    if action == "login":
        _login(store, _forwarded(args.codex_args))
        return
    if action == "run":
        _run(store, _forwarded(args.codex_args))
        return
    raise CodexAccountError(f"unknown codex command {action}")


def _list(store: CodexStore, *, json_output: bool) -> None:
    slots = store.slots()
    current = store.current()
    active = current.number if current else None
    rows = []
    for slot in slots:
        cached = store.cached_usage(slot.key)
        usage = decay_usage(cached, time_now()) if cached else None
        rows.append((slot, usage))
    if json_output:
        print(json.dumps({
            "schemaVersion": SCHEMA_VERSION,
            "provider": "codex",
            "accounts": [
                _slot_json(slot, usage, active=slot.number == active)
                for slot, usage in rows
            ],
        }))
        return
    if not rows:
        print("No saved Codex accounts. Log in, then run `cswap codex add`.")
        return
    for slot, usage in rows:
        mark = "*" if slot.number == active else " "
        extra = []
        if slot.auth_mode == "api":
            extra.append("api key")
        text = _window_text(usage)
        if text:
            extra.append(text)
        else:
            extra.append("usage unknown")
        if slot.disabled:
            extra.append("disabled")
        print(f"{mark} {slot.number}  {_label(slot)}  {'  '.join(extra)}")


def _status(store: CodexStore) -> None:
    result = store.reconcile()
    if result.action == "reapplied":
        print(yellowed(
            f"A running Codex had written slot {result.captured.number}'s login "
            f"back into the live file. Saved it to slot {result.captured.number} "
            f"and put slot {result.selected.number} back."
        ))
    elif result.action == "adopted":
        print(dimmed(
            f"Slot {result.selected.number} was made live outside cswap; "
            "it is now the selected login."
        ))
    scan = scan_codex_processes(store.live_home)
    procs = (
        f"Codex processes: {scan.live_users} on {store.live_home}, "
        f"{scan.private} on other CODEX_HOMEs (ignored)"
    )
    current = store.current()
    if current is not None:
        print(f"Live Codex login is slot {current.number} ({_label(current)})")
        print(dimmed(procs))
        stale = store.stale_daemon()
        if stale is not None:
            print(yellowed(
                f"Codex app-server daemon (PID {stale.pid}) started before the "
                "last switch and still holds the previous login. Run "
                f"`cswap codex switch {current.number}` or "
                "`codex app-server daemon restart`."
            ))
        return
    if store.auth_path.is_file():
        print(
            "The live Codex login is not saved. "
            "Run `cswap codex add` to include it in `cswap auto`."
        )
        return
    count = len(store.slots())
    if count:
        print(f"No live Codex login. {count} saved account(s); `cswap codex switch <slot>` installs one.")
        return
    print("No live Codex login and no saved accounts.")


def _login(store: CodexStore, codex_args: list[str]) -> None:
    if store.live_users() > 0:
        slot = _login_beside_running_codex(store, codex_args)
        print(f"{accent('Saved')} Codex slot {slot.number} ({_label(slot)})")
        print(dimmed(
            "A Codex process uses the live home, so the live auth file was "
            f"left in place. `cswap codex switch {slot.number}` makes it live."
        ))
        return
    previous = store.detach_live_for_login(live_users=store.live_users)
    binary = find_codex()
    env = dict(os.environ)
    env.pop("OPENAI_API_KEY", None)
    completed = subprocess.run([binary, "login", *codex_args], env=env, check=False)
    if completed.returncode != 0:
        restore = (
            f" The previous login is still saved as slot {previous}; "
            f"`cswap codex switch {previous}` puts it back."
            if previous is not None
            else ""
        )
        raise CodexAccountError(f"`codex login` exited {completed.returncode}.{restore}")
    if not store.auth_path.is_file():
        raise CodexAccountError("`codex login` finished without writing an auth file")
    slot = store.add_current()
    print(f"{accent('Saved')} Codex slot {slot.number} ({_label(slot)})")


def _login_beside_running_codex(store: CodexStore, codex_args: list[str]) -> CodexSlot:
    """Save a new login without writing the auth file a running Codex owns.

    ``codex login`` runs with ``CODEX_HOME`` pointed at a temporary directory.
    The resulting ``auth.json`` is copied into a slot and the directory is
    removed. The live file is not read or replaced.
    """
    home = Path(tempfile.mkdtemp(prefix="cswap-codex-login-"))
    os.chmod(home, 0o700)
    failure: CodexAccountError | None = None
    slot: CodexSlot | None = None
    try:
        binary = find_codex()
        env = dict(os.environ)
        env.pop("OPENAI_API_KEY", None)
        env["CODEX_HOME"] = str(home)
        completed = subprocess.run([binary, "login", *codex_args], env=env, check=False)
        auth = home / "auth.json"
        if completed.returncode != 0:
            failure = CodexAccountError(
                f"`codex login` exited {completed.returncode}. "
                "The live Codex login was left in place."
            )
        elif not auth.is_file():
            failure = CodexAccountError(
                "`codex login` finished without writing an auth file. "
                "The live Codex login was left in place."
            )
        else:
            slot = store.add_auth_file(auth)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    if home.exists():
        raise CodexAccountError(
            f"could not remove the temporary Codex login directory {home}"
        )
    if failure is not None:
        raise failure
    if slot is None:
        raise CodexAccountError("`codex login` did not produce a saved account")
    return slot


def _run(store: CodexStore, codex_args: list[str]) -> None:
    settings = load_settings(store.root.parent)
    engine = CodexAutoEngine(store, settings, _print_event)
    outcome = engine.tick()
    if outcome is TickOutcome.ERROR:
        sys.exit(1)
    if not store.slots():
        print(
            "codex: no saved accounts; running the live login. "
            "Save it with `cswap codex add`.",
            file=sys.stderr,
        )
    binary = find_codex()
    argv = [binary, *codex_args]
    if sys.platform == "win32":
        try:
            code = subprocess.run(argv).returncode
        except KeyboardInterrupt:
            code = 130
        sys.exit(code)
    os.execvpe(binary, argv, os.environ)
    raise AssertionError("unreachable")  # pragma: no cover


def _print_post_switch_status(store: CodexStore) -> None:
    daemon = store.last_daemon_result
    if daemon is not None and daemon.status == "restarted":
        print(dimmed(
            f"Restarted Codex app-server daemon ({_daemon_pid_label(daemon)}). "
            "New Codex sessions use this login."
        ))
        scan = scan_codex_processes(store.live_home)
        daemon_pids = codex_daemon_pids(store.live_home)
        others = sum(
            1 for proc in scan.processes if proc.uses_live and proc.pid not in daemon_pids
        )
        if others:
            print(dimmed(
                f"{others} other Codex process(es) on {store.live_home} may "
                "need a restart if they do not use the managed daemon."
            ))
        return
    if daemon is not None and daemon.status == "failed":
        print(yellowed(
            f"Warning: failed to restart Codex app-server daemon ({daemon.detail}). "
            "Run `codex app-server daemon restart` so new Codex sessions pick up this login."
        ))
        return
    users = store.live_users()
    if users:
        print(yellowed(
            f"{users} Codex process(es) use {store.live_home} and keep the "
            "previous login in memory. At their next token refresh Codex "
            "refuses (\"signed in to another account\"); restart them, "
            "including the Codex app, to use this login."
        ))
    else:
        print(dimmed("New Codex sessions use it."))


def _daemon_pid_label(daemon: DaemonRestartResult) -> str:
    if daemon.previous_pid is not None and daemon.pid is not None:
        return f"PID {daemon.previous_pid} -> {daemon.pid}"
    if daemon.previous_pid is not None:
        return f"PID {daemon.previous_pid}"
    if daemon.pid is not None:
        return f"PID {daemon.pid}"
    return "restarted"


def _print_event(event) -> None:
    line = event.human()
    if event.kind in ("switch", "daemon-restarted"):
        line = accent(line)
    elif event.kind == "error":
        line = yellowed(line)
    elif event.kind in ("poll", "no-switch"):
        line = dimmed(line)
    print(line, flush=True)


def _slot_json(slot: CodexSlot, usage: dict | None, *, active: bool) -> dict:
    windows = {}
    if usage:
        for label, key in (("5h", "five_hour"), ("7d", "seven_day")):
            window = usage.get(key)
            if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
                windows[label] = float(window["pct"])
    return {
        "number": slot.number,
        "email": slot.email,
        "accountId": slot.account_id,
        "authMode": slot.auth_mode,
        "disabled": slot.disabled,
        "active": active,
        "windowsPct": windows,
    }


def _window_text(usage: dict | None) -> str:
    if not usage:
        return ""
    parts = []
    for label, key in (("5h", "five_hour"), ("7d", "seven_day")):
        window = usage.get(key)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            parts.append(f"{label} {window['pct']:.0f}%")
    return "  ".join(parts)


def _label(slot: CodexSlot) -> str:
    if slot.email:
        return slot.email
    if slot.auth_mode == "api":
        return "api key"
    return slot.account_id


def _auth_path(text: str) -> Path:
    path = Path(text).expanduser()
    if path.is_dir():
        path = path / "auth.json"
    if not path.is_file():
        raise CodexAccountError(f"no Codex auth file at {path}")
    return path


def _forwarded(args: list[str]) -> list[str]:
    if args and args[0] == "--":
        return args[1:]
    return args


def time_now() -> float:
    return time.time()
