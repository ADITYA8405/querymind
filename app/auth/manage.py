"""Operator account management. The only way to create QueryMind accounts.

    python -m app.auth.manage create-user EMAIL [--display-name NAME]
    python -m app.auth.manage set-password EMAIL
    python -m app.auth.manage disable EMAIL
    python -m app.auth.manage enable EMAIL
    python -m app.auth.manage revoke-sessions EMAIL
    python -m app.auth.manage show EMAIL
    python -m app.auth.manage purge-expired

Connects as the owner role (OWNER_DB_USER / OWNER_DB_PASSWORD), like Alembic:
the running application's role cannot create accounts or change passwords.

Passwords are read with getpass (never echoed, never a command-line argument),
asked twice, and must be 15-256 characters. --password-stdin reads one line
from standard input instead, for scripted provisioning. Nothing printed by
this command contains a password or a hash.

set-password is also how an outdated hash is upgraded ("show" reports it),
and it, like disable, signs the user out everywhere.

purge-expired deletes sessions that expired or were revoked more than 7 days
ago and sign-in counters older than 1 day (see accounts.purge_expired). It is
housekeeping, not a security control: run it daily (or at least weekly) from
the host's own scheduler, for example a crontab line

    17 3 * * * cd /path/to/querymind && .venv/bin/python -m app.auth.manage purge-expired

There is no API endpoint for it and the runtime role cannot delete these rows.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Callable

from sqlalchemy.orm import sessionmaker

from app.auth import accounts
from app.auth.passwords import PASSWORD_MAX_LENGTH, PASSWORD_MIN_LENGTH, PasswordPolicyError, check_password_policy
from app.core.config import DatabaseConfigError


def _read_password(prompt_twice: bool, from_stdin: bool, stdin=None) -> str:
    if from_stdin:
        line = (stdin or sys.stdin).readline()
        return check_password_policy(line[:-1] if line.endswith("\n") else line)
    print(f"Passwords must be {PASSWORD_MIN_LENGTH}-{PASSWORD_MAX_LENGTH} characters.", file=sys.stderr)
    password = check_password_policy(getpass.getpass("New password: "))
    if prompt_twice and getpass.getpass("Repeat the password: ") != password:
        raise PasswordPolicyError("The passwords did not match.")
    return password


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.auth.manage", description="Manage QueryMind accounts.")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-user", help="create an account")
    create.add_argument("email")
    create.add_argument("--display-name")
    create.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
    password = commands.add_parser("set-password", help="set a new password and sign the user out everywhere")
    password.add_argument("email")
    password.add_argument("--password-stdin", action="store_true")
    for name, text in (("disable", "disable an account and sign it out everywhere"),
                       ("enable", "enable a disabled account"),
                       ("revoke-sessions", "sign the user out everywhere"),
                       ("show", "show an account (no password or hash)")):
        commands.add_parser(name, help=text).add_argument("email")
    commands.add_parser("purge-expired", help="delete sessions ended >7 days ago and sign-in counters >1 day old "
                                              "(housekeeping; schedule daily)")
    return parser


def main(argv: list[str] | None = None, *, session_factory: sessionmaker | None = None,
         read_password: Callable[[bool, bool], str] | None = None) -> int:
    args = _parser().parse_args(argv)
    read_password = read_password or (lambda twice, stdin: _read_password(twice, stdin))
    try:
        if session_factory is None:
            from app.database.session import create_owner_engine

            session_factory = sessionmaker(bind=create_owner_engine())
        match args.command:
            case "create-user":
                password = read_password(True, args.password_stdin)
                account = accounts.create_user(session_factory, args.email, password, args.display_name)
                print(f"Created account {account.email} (id {account.id}).")
            case "set-password":
                password = read_password(True, args.password_stdin)
                revoked = accounts.set_password(session_factory, args.email, password)
                print(f"Password changed; {revoked} session(s) signed out.")
            case "disable":
                revoked = accounts.set_active(session_factory, args.email, False)
                print(f"Account disabled; {revoked} session(s) signed out.")
            case "enable":
                accounts.set_active(session_factory, args.email, True)
                print("Account enabled.")
            case "revoke-sessions":
                print(f"{accounts.revoke_sessions(session_factory, args.email)} session(s) signed out.")
            case "show":
                account, outdated = accounts.get_account(session_factory, args.email)
                print(f"{account.email} (id {account.id}): {'active' if account.is_active else 'disabled'}"
                      + ("; password hash uses outdated parameters, run set-password" if outdated else ""))
            case "purge-expired":
                sessions, throttle = accounts.purge_expired(session_factory)
                print(f"Deleted {sessions} old session(s) and {throttle} old sign-in counter(s).")
    except (accounts.AccountError, PasswordPolicyError, DatabaseConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("cancelled", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
