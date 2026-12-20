"""
quantified-self-sync: live sync of wearable and health data into the local health database.

    quantified-self-sync connect oura            # OAuth2 in the browser; tokens go to the OS keychain
    quantified-self-sync connect listen          # create the Apple Health webhook token
    quantified-self-sync sync [--source oura] [--days 30]
    quantified-self-sync listen [--host 127.0.0.1] [--port 8787]
    quantified-self-sync schedule install --every 6h
    quantified-self-sync schedule uninstall
    quantified-self-sync status
    quantified-self-sync disconnect oura

Everything is loaded through the same pipeline as quantified-self-init-db (see connectors/base.py), into the
database at HEALTH_DB_PATH (or --db-path). Only `connect` and `sync` contact a provider; the MCP server itself
never does. Credentials are kept in the OS keychain (or QS_* environment variables), never in the database.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from connectors import credentials, get_connector, list_connectors
from connectors import schedule as scheduling
from connectors.base import ConnectorError, list_sync_states, reset_sync_state, run_sync
from connectors.credentials import CredentialError
from init_db import DEFAULT_DB_PATH
from logic import connect_writable, db_error_types, ensure_schema


def _db_conn(db_path: Path):
    db_path = db_path.expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect_writable(db_path)
    ensure_schema(conn)
    return conn


# ---- connect / disconnect --------------------------------------------------------------------------------------------


def _connect_oura(args: argparse.Namespace) -> int:
    from connectors.oura import OuraConnector

    connector = OuraConnector()
    if args.access_token:
        token = getpass.getpass("Oura bearer token (input hidden): ").strip()
        if not token:
            print("No token entered.", file=sys.stderr)
            return 1
        connector.connect_access_token(token)
        print("Oura token stored in the OS keychain and verified.")
        return 0
    client_id = args.client_id or credentials.get_secret("oura", "client_id") or input("Oura client ID: ").strip()
    # The secret is never accepted as an argument: it would end up in shell history and the process list.
    client_secret = (
        credentials.get_secret("oura", "client_secret")
        or getpass.getpass("Oura client secret (input hidden): ").strip()
    )
    if not client_id or not client_secret:
        print("A client ID and secret are required (register an app at cloud.ouraring.com).", file=sys.stderr)
        return 1
    connector.connect_oauth(
        client_id, client_secret, redirect_port=args.redirect_port, open_browser=not args.no_browser
    )
    print("Oura connected: tokens stored in the OS keychain and verified. Run `quantified-self-sync sync`.")
    return 0


def _connect_listen(args: argparse.Namespace) -> int:
    from connectors.listen import generate_listen_token

    location = credentials.credential_location("listen", "token")
    if location == "env":
        print("QS_LISTEN_TOKEN is set; the listener uses it. Unset it to use a keychain token instead.")
        return 0
    if location == "keychain" and not args.rotate:
        print(
            "A listener token is already in the keychain. It is never printed again: if you lost it, run "
            "`quantified-self-sync connect listen --rotate` and update the phone."
        )
        return 0
    # A new token is printed exactly once so it can be typed into the phone, and only to a person at a terminal:
    # never into a log file, a pipe, a service journal or CI output, where it would outlive this moment.
    if not sys.stdout.isatty():
        print(
            "Refusing to print a new listener token to a non-interactive output (a log, a pipe or CI). Run this in "
            "a terminal, or set QS_LISTEN_TOKEN to a random value of 24+ characters yourself.",
            file=sys.stderr,
        )
        return 1
    token = generate_listen_token()
    credentials.set_secret("listen", "token", token)
    print("Listener token stored in the OS keychain. Configure the phone to send this header:")
    print(f"  Authorization: Bearer {token}")
    print("It is shown only this once. If you lose it, run `quantified-self-sync connect listen --rotate`.")
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    if args.provider == "oura":
        return _connect_oura(args)
    if args.provider == "listen":
        return _connect_listen(args)
    print(f"Unknown provider {args.provider!r}; available: listen, {', '.join(list_connectors())}", file=sys.stderr)
    return 2


def cmd_disconnect(args: argparse.Namespace) -> int:
    if args.provider == "listen":
        removed = ["token"] if credentials.delete_secret("listen", "token") else []
    else:
        removed = get_connector(args.provider).disconnect()
    print(f"Removed from the keychain: {', '.join(removed)}" if removed else "Nothing stored in the keychain.")
    return 0


# ---- sync / status ---------------------------------------------------------------------------------------------------


def cmd_sync(args: argparse.Namespace) -> int:
    names = [args.source] if args.source else list_connectors()
    connectors = [get_connector(name, lookback_days=args.days) for name in names]
    if not args.source:
        connectors = [c for c in connectors if c.is_configured()]
    if not connectors:
        print("Nothing to sync: no provider is connected. Run `quantified-self-sync connect oura`.", file=sys.stderr)
        return 1
    failed = False
    conn = _db_conn(args.db_path)
    try:
        for connector in connectors:
            if args.reset:
                reset_sync_state(conn, connector.name, args.stream or None)
            try:
                results = run_sync(conn, connector, args.stream or None)
            except ConnectorError as exc:
                print(f"{connector.name}: {exc}", file=sys.stderr)
                failed = True
                continue
            for result in results:
                label = f"{result.provider}/{result.stream}"
                if not result.ok:
                    failed = True
                    print(f"{label}: FAILED: {result.error}", file=sys.stderr)
                    continue
                if result.stats:
                    s = result.stats
                    change = f"{s['added']} added, {s['updated']} updated, {s['unchanged']} unchanged"
                else:
                    change = "nothing new"
                print(f"{label}: {result.fetched} record(s) fetched; {change}; cursor {result.cursor or '-'}")
    finally:
        conn.close()
    return 1 if failed else 0


def cmd_status(args: argparse.Namespace) -> int:
    conn = _db_conn(args.db_path)
    try:
        states = list_sync_states(conn)
    finally:
        conn.close()
    for name in ["listen", *list_connectors()]:
        source = credentials.credential_location(name, "token")
        print(f"{name}: credentials {'from ' + source if source else 'not configured'}")
    if not states:
        print("No sync has run yet.")
    for s in states:
        error = f" ({s.last_error})" if s.last_error else ""
        cursor, last_ok = s.last_cursor or "-", s.last_synced_at or "-"
        print(f"{s.provider}/{s.stream}: {s.status}{error}; cursor {cursor}; last ok {last_ok}")
    return 0


# ---- listen ----------------------------------------------------------------------------------------------------------


def cmd_listen(args: argparse.Namespace) -> int:
    from connectors.listen import INGEST_PATH, is_loopback, load_listen_token, make_server

    token = load_listen_token()
    db_path = args.db_path.expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    server = make_server(
        args.host,
        args.port,
        db_path=db_path,
        token=token,
        max_body_bytes=int(args.max_body_mb * 1024 * 1024),
    )
    host, port = args.host, server.server_address[1]
    if not is_loopback(args.host):
        print(
            f"Warning: listening on {host}:{port} over plain HTTP. The bearer token and your health data are "
            "unencrypted on this network unless it encrypts traffic itself (e.g. Tailscale) or a TLS proxy is "
            "in front. Anyone who has the token can write to your database.",
            file=sys.stderr,
        )
    print(f"Listening on http://{host}:{port}{INGEST_PATH} (Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# ---- schedule --------------------------------------------------------------------------------------------------------


def cmd_schedule(args: argparse.Namespace) -> int:
    platform = args.platform or scheduling.default_platform()
    interval = scheduling.parse_interval(args.every) if args.action == "install" else scheduling.MIN_INTERVAL_S
    schedule_plan = scheduling.plan(platform, interval)
    if args.action == "install":
        if args.print_only:
            for path, content in schedule_plan.files.items():
                print(f"# {path}\n{content.decode('utf-8')}")
            return 0
        written = scheduling.install(schedule_plan, activate=not args.no_activate)
        for path in written:
            print(f"Wrote {path}")
        if args.no_activate:
            print("Not activated. Run: " + " && ".join(" ".join(c) for c in schedule_plan.activate[-1:]))
        else:
            print(f"Scheduled `quantified-self-sync sync` every {args.every} via {platform}.")
        return 0
    removed = scheduling.uninstall(schedule_plan)
    print("Removed: " + ", ".join(str(p) for p in removed) if removed else "No scheduled sync was installed.")
    return 0


# ---- parser ----------------------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quantified-self-sync",
        description="Sync wearable and health data into the local Quantified Self database.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    db_help = f"database path (default: HEALTH_DB_PATH, currently {DEFAULT_DB_PATH})"

    p = sub.add_parser("connect", help="store and verify credentials for a provider")
    p.add_argument("provider", help=f"one of: listen, {', '.join(list_connectors())}")
    p.add_argument("--client-id", help="Oura: your API application's client ID (or QS_OURA_CLIENT_ID)")
    p.add_argument("--access-token", action="store_true", help="Oura: store an existing bearer token instead of OAuth2")
    p.add_argument("--redirect-port", type=int, default=8789, help="Oura: loopback redirect port (default 8789)")
    p.add_argument("--no-browser", action="store_true", help="print the authorization URL without opening it")
    p.add_argument("--rotate", action="store_true", help="listen: replace the existing token (printed once)")
    p.set_defaults(func=cmd_connect)

    p = sub.add_parser("disconnect", help="delete a provider's credentials from the keychain")
    p.add_argument("provider")
    p.set_defaults(func=cmd_disconnect)

    p = sub.add_parser("sync", help="pull new data from connected providers")
    p.add_argument("--source", choices=list_connectors(), help="sync one provider (default: every connected one)")
    p.add_argument("--stream", action="append", help="sync only this stream (repeatable)")
    p.add_argument("--days", type=int, default=30, help="look-back window for a stream's first sync (default 30)")
    p.add_argument("--reset", action="store_true", help="forget stored cursors first, so --days applies again")
    p.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help=db_help)
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("listen", help="receive Apple Health data pushed from the phone")
    p.add_argument("--host", default="127.0.0.1", help="interface to bind (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--max-body-mb", type=float, default=16.0, help="largest accepted payload in MiB (default 16)")
    p.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help=db_help)
    p.set_defaults(func=cmd_listen)

    p = sub.add_parser("schedule", help="run sync periodically with launchd (macOS) or systemd (Linux)")
    p.add_argument("action", choices=["install", "uninstall"])
    p.add_argument("--every", default="6h", help="interval such as 30m, 6h or 1d (default 6h)")
    p.add_argument("--platform", choices=["launchd", "systemd"], help="override the detected scheduler")
    p.add_argument("--print", dest="print_only", action="store_true", help="print the files instead of installing")
    p.add_argument("--no-activate", action="store_true", help="write the files but do not load them")
    p.set_defaults(func=cmd_schedule)

    p = sub.add_parser("status", help="show credentials and the state of every synced stream")
    p.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help=db_help)
    p.set_defaults(func=cmd_status)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=os.environ.get("QS_SYNC_LOG_LEVEL", "INFO"), format="%(message)s")
    args = build_parser().parse_args(argv)
    if getattr(args, "days", 1) < 1:
        print("--days must be at least 1", file=sys.stderr)
        return 2
    try:
        return args.func(args)
    except (ConnectorError, CredentialError, scheduling.ScheduleError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except db_error_types() as exc:
        print(f"Error: could not open or update the database ({type(exc).__name__})", file=sys.stderr)
        return 1
    except OSError as exc:  # e.g. the listen or OAuth redirect port is already in use
        print(f"Error: {exc.strerror or type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
