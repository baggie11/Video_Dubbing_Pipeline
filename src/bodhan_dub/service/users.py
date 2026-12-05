"""Manage Basic-auth users stored in the deployment Postgres database.

Passwords are read interactively with :func:`getpass.getpass` and are never
accepted on the command line, so they do not end up in shell history or process
listings. Set ``POSTGRES_DSN`` before running this module::

    python -m bodhan_dub.service.users add alice
    python -m bodhan_dub.service.users list
    python -m bodhan_dub.service.users set-password alice
    python -m bodhan_dub.service.users remove alice
"""

from __future__ import annotations

import argparse
import getpass
import os
from collections.abc import Sequence

from .postgres import PostgresUserStore

__all__ = ["main"]


def _store() -> PostgresUserStore:
    dsn = os.environ.get("POSTGRES_DSN", "")
    if not dsn:
        raise SystemExit("POSTGRES_DSN is required")
    return PostgresUserStore(dsn)


def _read_password() -> str:
    password = getpass.getpass("Password: ")
    if not password:
        raise SystemExit("password is required")
    confirmation = getpass.getpass("Repeat password: ")
    if password != confirmation:
        raise SystemExit("passwords do not match")
    return password


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m bodhan_dub.service.users",
        description="Manage username/password users for the small deployment.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    add = commands.add_parser("add", help="create a user")
    add.add_argument("username")

    commands.add_parser("list", help="list usernames")

    remove = commands.add_parser("remove", help="delete a user")
    remove.add_argument("username")

    reset = commands.add_parser("set-password", help="set or change a user's password")
    reset.add_argument("username")

    args = parser.parse_args(argv)
    store = _store()

    try:
        if args.command == "add":
            if args.username in store.list_users():
                raise SystemExit("user already exists; use set-password instead")
            store.add_user(args.username, _read_password())
            print(f"added {args.username}")
        elif args.command == "list":
            users = store.list_users()
            if users:
                print("\n".join(users))
            else:
                print("no users")
        elif args.command == "set-password":
            store.set_password(args.username, _read_password())
            print(f"password updated for {args.username}")
        elif args.command == "remove":
            if not store.remove_user(args.username):
                raise SystemExit(f"no such user: {args.username}")
            print(f"removed {args.username}")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
