"""Administrative CLI.

Implements the admin bootstrap required by Phase 1 (06-PLAN.md: "admin
bootstrap CLI (`create-admin`)") and its acceptance criterion, "A CLI-created
admin can create a squadron, invite an officer, who invites a pilot, who logs
in."

Registration is invite-only and there is no public sign-up endpoint
(`FR-AUTH-01`), so the very first account cannot be created over HTTP. It is
created here, on the host, by whoever can already reach the database — and
the creation is audited like any other privileged action (`FR-AUTH-09`).

Usage inside Compose:

    docker compose exec web python -m edbgs.cli create-admin \\
        --email you@example.com --display-name "Your Name"

The password is read from the `EDBGS_ADMIN_PASSWORD` environment variable or
prompted for; it is never accepted as a command-line argument, where it would
land in shell history and the process table.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys

from redis.asyncio import Redis

from edbgs import maintenance
from edbgs.auth import audit, queries, service
from edbgs.auth.audit import AuditAction
from edbgs.auth.passwords import hash_password, password_policy_error
from edbgs.logging import configure_logging
from edbgs.models.identity import User
from edbgs.models.session import session_scope
from edbgs.settings import get_settings

PASSWORD_ENV_VAR = "EDBGS_ADMIN_PASSWORD"


async def create_admin(email: str, display_name: str, password: str) -> int:
    """Create (or promote) a global admin account. Returns a process exit code."""
    settings = get_settings()
    normalised = service.normalise_email(email)

    policy_error = password_policy_error(password)
    if policy_error is not None:
        print(f"error: {policy_error}", file=sys.stderr)
        return 2

    async with session_scope(settings.database_url) as session:
        existing = await queries.load_user_by_email(session, normalised)
        if existing is not None:
            if existing.is_global_admin:
                print(f"{normalised} is already a global admin; nothing to do.")
                return 0
            print(
                f"error: an account already exists for {normalised}. Promote it "
                "from an existing admin account rather than recreating it.",
                file=sys.stderr,
            )
            return 3

        user = User(
            email=normalised,
            display_name=display_name.strip() or normalised,
            password_hash=hash_password(password),
            is_global_admin=True,
            # The operator running this command is the data controller
            # (`AS-16`); there is no invitation flow to acknowledge on their
            # behalf, so the current notice version is recorded here.
            privacy_notice_version=settings.privacy_notice_version,
            privacy_notice_accepted_at=service.now(),
        )
        session.add(user)
        await session.flush()

        audit.record(
            session,
            action=AuditAction.admin_bootstrapped,
            target_type="user",
            target_id=str(user.id),
            actor_user_id=user.id,
            after={"email": normalised, "is_global_admin": True},
        )

    print(f"Created global admin {normalised}. Sign in at /login.")
    return 0


def _read_password() -> str:
    from_env = os.environ.get(PASSWORD_ENV_VAR)
    if from_env:
        return from_env
    first = getpass.getpass("Password: ")
    second = getpass.getpass("Repeat password: ")
    if first != second:
        raise SystemExit("error: passwords did not match")
    return first


async def set_maintenance(enabled: bool) -> int:
    """Open or close the deployment for writes (`NFR-OPS-07`, `D-37`).

    Here rather than in a web route on purpose: the point of the mode is to
    gate a migration, and a control reachable only through the application
    would be unreachable exactly when the application is the thing being
    worked on. `redis-cli` can do this too and the runbook says so; this
    exists so the key name is in one place rather than copied into a
    procedure someone will mistype.
    """
    settings = get_settings()
    redis: Redis = Redis.from_url(settings.redis_url)
    try:
        if enabled:
            await maintenance.enable(redis)
            print("Maintenance mode ON - writes are refused, reads still served.")
        else:
            await maintenance.disable(redis)
            print("Maintenance mode OFF.")
    finally:
        await redis.aclose()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="edbgs", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser(
        "create-admin", help="create the first global admin account"
    )
    create.add_argument("--email", required=True)
    create.add_argument("--display-name", default="")

    subparsers.add_parser(
        "maintenance-on", help="refuse writes; keep serving reads (NFR-OPS-07)"
    )
    subparsers.add_parser("maintenance-off", help="resume accepting writes")
    return parser


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    configure_logging(settings.log_level, service="cli")

    args = build_parser().parse_args(argv)
    if args.command == "create-admin":
        password = _read_password()
        return asyncio.run(create_admin(args.email, args.display_name, password))
    if args.command == "maintenance-on":
        return asyncio.run(set_maintenance(True))
    if args.command == "maintenance-off":
        return asyncio.run(set_maintenance(False))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
