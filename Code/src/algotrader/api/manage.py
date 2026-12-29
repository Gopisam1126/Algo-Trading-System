"""What only someone with a shell on the host may do to the dashboard's login (E17-S01).

    python -m algotrader.api.manage new-secrets       make the two login secrets
    python -m algotrader.api.manage enrol             print a code that adds one passkey
    python -m algotrader.api.manage passkeys          list the passkeys
    python -m algotrader.api.manage revoke <id>       remove one, and sign everybody out
    python -m algotrader.api.manage end-sessions      sign everybody out

In compose: ``docker compose exec api-server python -m algotrader.api.manage enrol``.

Being on the host is the credential. These commands ask for nothing else, because
someone who can run them can already read the secrets they would be asked for.
There is deliberately no command that clears a lock: fifteen minutes is the cost
of five wrong answers. Whoever can reach the page can have the owner pay it again and
again, so a halt must not depend on the page. It does not when everything runs on
the host itself (``scripts/halt.py``). In compose that script cannot reach Redis yet
(E23-S03), and what the owner does then is an open question (ADR-0002).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import os
import secrets
import sys
from collections.abc import Sequence
from urllib.parse import quote

from algotrader.api.login import DATABASE_SECONDS, ENROLMENT_LIFETIME, Login, Revoked
from algotrader.api.passkeys import RelyingParty
from algotrader.api.service import (
    SESSION_SECRET,
    TOTP_SECRET,
    DashboardRefusedError,
    login_secrets,
    manage_audit_directory,
)
from algotrader.api.settings import DashboardSettings, SettingsRefusedError
from algotrader.api.totp import DIGITS, STEP_SECONDS
from algotrader.common.audit_ahead import AheadWriter, sole_user
from algotrader.common.calendar import IST
from algotrader.common.config import load_config
from algotrader.common.db.engine import create_session_factory, dispose, open_service_engine
from algotrader.common.db.eventloop import configure_event_loop_policy
from algotrader.common.db.limits import within
from algotrader.common.logging import configure_logging
from algotrader.common.secrets import build_provider

_ISSUER = "Algo Trading"
#: As for the service (``__main__.py``): alone, psycopg waits 130 s to connect,
#: and without end on a server that accepts and says nothing.
_START_SECONDS = 20.0
#: For another command. More than api-server takes for one entry.
_WAIT_SECONDS = 2 * DATABASE_SECONDS


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m algotrader.api.manage", description="The dashboard's login, from the host."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("new-secrets", help="print new values for the two login secrets")
    sub.add_parser("enrol", help="print a one-time code that adds one passkey")
    sub.add_parser("passkeys", help="list the registered passkeys")
    revoke = sub.add_parser("revoke", help="remove a passkey and end every session")
    revoke.add_argument("id", help="the passkey's id, as `passkeys` lists it")
    sub.add_parser("end-sessions", help="sign every browser out")
    return parser


def new_secrets() -> str:
    """Two fresh secrets, for ``.env`` and the authenticator app. Stored nowhere."""
    seed = base64.b32encode(secrets.token_bytes(20)).decode()  # RFC 4226: 160 bits recommended
    label = quote(f"{_ISSUER}:dashboard")
    return "\n".join(
        (
            "Put these two lines in .env (or the SOPS file), and nowhere else:",
            f"{SESSION_SECRET}={secrets.token_urlsafe(32)}",
            f"{TOTP_SECRET}={seed}",
            "",
            "Add the second to an authenticator app by typing it, or as this link:",
            f"otpauth://totp/{label}?secret={seed}&issuer={quote(_ISSUER)}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}",
            "",
            "Replacing old ones? A new session secret signs everybody out and voids every",
            "passkey. For a lost phone take only the second: its codes stop working.",
        )
    )


async def run(args: argparse.Namespace, login: Login) -> int:
    """One command against ``login``. Returns the process exit code."""
    if args.command == "enrol":
        code = await login.mint_enrolment_code()
        minutes = int(ENROLMENT_LIFETIME.total_seconds() // 60)
        print(f"{code.reveal()}\nWorks once, for {minutes} minutes, on the Passkeys page.")
    elif args.command == "passkeys":
        for key in await login.passkeys():
            used = key.last_used_at
            print(
                f"{key.fingerprint}  {key.label}  "
                f"registered {key.created_at.astimezone(IST):%d %b %Y %H:%M IST}, "
                + (f"last used {used.astimezone(IST):%d %b %Y %H:%M IST}" if used else "never used")
                + ("" if key.genuine else "  NOT REGISTERED BY api-server: revoke it")
            )
    elif args.command == "revoke":
        found = await login.revoke_passkey(args.id)
        if found is Revoked.UNKNOWN:
            print(
                f"no passkey has the id {args.id!r}, and the audit chain knows of none that had. "
                "`passkeys` lists the ids. If one was added while PostgreSQL was in trouble, "
                "the chain may hear of it later",
                file=sys.stderr,
            )
            return 1
        print(
            ("removed" if found is Revoked.REMOVED else "it is gone already")
            + "; every session has ended\n"
            f"If the device is lost: its authenticator app still signs in until {TOTP_SECRET} "
            "is replaced, and its VPN key still opens the page (DEPLOYMENT.md, section 6)."
        )
    else:
        print(f"{await login.end_all_sessions()} session(s) ended")
    return 0


def _alone(args: argparse.Namespace) -> int:
    """One command at a time: two would each land the other's audit entries."""
    with sole_user(manage_audit_directory(os.environ), wait=_WAIT_SECONDS) as alone:
        if alone:
            return asyncio.run(_with_store(args))
    print(
        "refused: another `manage` command is at work, or api-server is putting an earlier "
        "one's entry into the audit chain. Nothing was done: try again in a minute.",
        file=sys.stderr,
    )
    return 1


async def _with_store(args: argparse.Namespace) -> int:
    settings = DashboardSettings.from_environment(os.environ)
    keyring, totp_secret = login_secrets(build_provider())
    engine = await within(
        _START_SECONDS,
        open_service_engine(load_config().database, answer_within=DATABASE_SECONDS),
    )
    try:
        factory = create_session_factory(engine)
        audit = AheadWriter(
            factory,
            directory=manage_audit_directory(os.environ),
            insert_seconds=DATABASE_SECONDS,
        )
        login = Login(
            factory,
            keyring=keyring,
            totp_secret=totp_secret,
            relying_party=RelyingParty(hostname=settings.hostname, origin=settings.origin),
            audit=audit,
        )
        try:
            return await run(args, login)
        finally:
            await login.recorded()
            if not await audit.land():
                print(
                    "The audit entry is not in the audit chain yet: something holds it up. "
                    "api-server puts it there when it can, and so does the next command.",
                    file=sys.stderr,
                )
    finally:
        await dispose(engine)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "new-secrets":
        print(new_secrets())
        return 0
    configure_event_loop_policy()
    configure_logging(level="WARNING", service="api-manage")
    try:
        return _alone(args)
    except (SettingsRefusedError, DashboardRefusedError) as exc:
        print("refused: " + "\n         ".join(exc.reasons), file=sys.stderr)
        return 1
    except TimeoutError as exc:
        print(
            f"PostgreSQL: {exc}. It is not known whether the command was carried out: "
            "run it again.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
