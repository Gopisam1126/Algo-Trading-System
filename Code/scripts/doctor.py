#!/usr/bin/env python
"""Pre-flight check.

Run this before every trading day and after any infrastructure change.  It
verifies the things that are cheap to check and expensive to get wrong —
particularly the SEBI compliance constraints, which are architectural
requirements rather than paperwork.

    python scripts/doctor.py

Exit code 0 = ready, 1 = problems found.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from algotrader.common.calendar import MarketCalendar

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

# Windows consoles default to cp1252; force UTF-8 so output never mangles.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
OK, FAIL, WARN = f"{GREEN}[ OK ]{RESET}", f"{RED}[FAIL]{RESET}", f"{YELLOW}[WARN]{RESET}"


@dataclass
class Report:
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def ok(self, msg: str, detail: str = "") -> None:
        print(f"  {OK} {msg}" + (f" {DIM}{detail}{RESET}" if detail else ""))

    def fail(self, msg: str, detail: str = "") -> None:
        print(f"  {FAIL} {msg}" + (f" {DIM}{detail}{RESET}" if detail else ""))
        self.failures.append(msg)

    def warn(self, msg: str, detail: str = "") -> None:
        print(f"  {WARN} {msg}" + (f" {DIM}{detail}{RESET}" if detail else ""))
        self.warnings.append(msg)


def section(title: str) -> None:
    print(f"\n{title}")
    print("-" * len(title))


#: The interpreter CI and the runtime image run (ci.yml PYTHON_VERSION, the
#: Dockerfile's python:3.11-slim-bookworm, mypy's python_version). This used to
#: recommend "3.12+" - advice that would have moved a developer onto an
#: interpreter nothing ships, so their tests described a different system.
SHIPPED_PYTHON = (3, 11)


def check_python(r: Report) -> None:
    section("Environment")
    v = sys.version_info
    shipped = ".".join(map(str, SHIPPED_PYTHON))
    if v[:2] == SHIPPED_PYTHON:
        r.ok(f"Python {v.major}.{v.minor}.{v.micro}")
    elif v[:2] > SHIPPED_PYTHON:
        r.warn(
            f"Python {v.major}.{v.minor}.{v.micro}",
            f"CI and the image run {shipped}; a newer local interpreter tests what nothing ships",
        )
    else:
        r.fail(f"Python {v.major}.{v.minor} is too old", f"{shipped} is what ships")


def check_dependencies(r: Report) -> None:
    # What the deployed code imports (pyproject `dependencies`, ENG-039).
    # TA-Lib is the TEST suite's reference implementation, never the
    # "indicator hot path" this once called it.
    required = {
        "pydantic": "core validation",
        "yaml": "config loading",
        "redis": "message fabric",
        "sqlalchemy": "persistence",
        "psycopg": "the PostgreSQL driver",
        "structlog": "logging + redaction",
        "pyarrow": "the bar archive",
        "websockets": "the market feed",
        "kiteconnect": "the broker",
        "anthropic": "the AI client",
        "fastapi": "the dashboard",
        "uvicorn": "the dashboard's server",
        "jinja2": "the dashboard's pages",
        "webauthn": "the dashboard's passkeys",
    }

    for mod, why in required.items():
        try:
            __import__(mod)
            r.ok(f"{mod}", why)
        except ImportError:
            r.fail(f"{mod} not installed", f"needed for {why} - run: make install")


def check_config(r: Report) -> None:
    section("Configuration")
    try:
        from algotrader.common.config import load_config

        cfg = load_config()
    except FileNotFoundError as exc:
        r.fail("config not found", str(exc))
        return
    except Exception as exc:
        r.fail("config failed validation", str(exc).split("\n")[0])
        return

    r.ok("config valid", f"hash={cfg.config_hash()}")
    r.ok(f"mode = {cfg.system.mode.value}")
    r.ok(f"autonomy = {cfg.autonomy.level.value}")

    print(f"\n  {DIM}Derived risk figures:{RESET}")
    print(f"    capital            Rs {cfg.risk.capital:>12,.0f}")
    print(f"    slots              {cfg.risk.position_slots:>15}")
    print(f"    capital per slot   Rs {cfg.risk.capital_per_slot:>12,.0f}")
    print(f"    risk per trade     Rs {cfg.risk.risk_per_trade_rupees:>12,.0f}")
    print(f"    daily loss limit   Rs {cfg.risk.daily_loss_limit_rupees:>12,.0f}")


def check_datastores(r: Report) -> None:
    """Report where the datastore connections actually come from.

    The point of this check is that the override is never silent. `.env` and
    `config/system.yaml` both describe a connection, and if DATABASE_URL is set
    it wins outright — so the question "which database am I actually about to
    talk to?" needs an answer you can read, not one you have to derive.

    This does NOT attempt to connect. Reachability is a separate concern and a
    connection attempt here would make `doctor` fail whenever the containers
    happen to be down, which is not what it is for.
    """
    import os

    section("Datastores")
    try:
        from algotrader.common.config import load_config

        cfg = load_config()
    except Exception:
        # check_config has already reported the reason; do not repeat it.
        r.warn("skipped — config did not load")
        return

    # --- PostgreSQL ---
    if os.environ.get("DATABASE_URL"):
        r.warn(
            "postgres: DATABASE_URL override is ACTIVE",
            "config/system.yaml database: section is being IGNORED",
        )
    elif os.environ.get("POSTGRES_PASSWORD"):
        r.ok("postgres: from system.yaml + POSTGRES_PASSWORD", cfg.database.safe_dsn())
    else:
        r.fail(
            "postgres: no password and no override",
            "set POSTGRES_PASSWORD in .env, or set DATABASE_URL",
        )

    r.ok(
        "postgres pool (configured, not yet applied — E01-S02)",
        f"size={cfg.database.pool_size} overflow={cfg.database.max_overflow} "
        f"timeout={cfg.database.statement_timeout_ms}ms",
    )

    # --- Redis ---
    if os.environ.get("REDIS_URL"):
        r.warn(
            "redis: REDIS_URL override is ACTIVE",
            "config/system.yaml redis: section is being IGNORED",
        )
    else:
        r.ok("redis: from system.yaml", cfg.redis.safe_dsn())

    r.ok("redis stream cap", f"default maxlen={cfg.redis.default_stream_maxlen:,}")

    # --- Migrations ---
    versions = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    revisions = sorted(versions.glob("*.py")) if versions.is_dir() else []
    if not (Path(__file__).resolve().parents[1] / "alembic.ini").exists():
        r.fail("alembic.ini missing", "migrations cannot run")
    elif not revisions:
        r.warn(
            "no migrations written yet",
            "expected during Sprint 1 until E01-S01 lands",
        )
    else:
        r.ok(f"{len(revisions)} migration(s) present", revisions[-1].name)


def check_compliance(r: Report) -> None:
    """SEBI constraints — architectural requirements, not paperwork."""
    section("SEBI compliance")
    try:
        from algotrader.common.config import load_config
        from algotrader.common.enums import SystemMode

        cfg = load_config()
    except Exception:
        r.fail("cannot check compliance", "config did not load")
        return

    live = cfg.system.mode is SystemMode.LIVE

    # The binding constraint is min(SEBI cap, broker API limit).
    try:
        from algotrader.broker.profiles import get_profile

        profile = get_profile(cfg.broker.primary)
    except ValueError as exc:
        r.fail("unknown broker in config", str(exc)[:80])
        return

    rate = cfg.execution.max_orders_per_second
    if rate <= profile.max_orders_per_second:
        r.ok(
            f"order rate {rate}/sec",
            f"{profile.display_name} allows {profile.max_orders_per_second}, SEBI 10",
        )
    else:
        r.fail(
            f"order rate {rate}/sec exceeds broker limit",
            f"{profile.display_name} allows only {profile.max_orders_per_second}",
        )

    # Zerodha-style redirect auth cannot complete unattended. That is an
    # operational constraint on autonomy, not a bug — surface it so it is a
    # known trade-off rather than a 07:00 surprise.
    if profile.requires_manual_daily_login:
        r.warn(
            f"{profile.display_name} needs a manual daily login",
            "redirect auth flow - unattended operation needs this solved",
        )
    else:
        r.ok(f"{profile.display_name} supports programmatic daily login")

    # The config already refused a non-India region at load; this reports it,
    # and says what it is - a self-imposed rule, not a cited SEBI one (HAL-001).
    r.ok(f"region {cfg.system.deployment_region}", "India - this system's own rule")
    if cfg.broker.algo_tagging_confirmation.strip():
        r.ok("algo tagging confirmed by the broker", cfg.broker.algo_tagging_confirmation[:60])
    elif live:
        r.fail("algo tagging not confirmed", "broker.algo_tagging_confirmation (LEG-001)")
    else:
        r.warn(
            "algo tagging not yet confirmed with the broker",
            "required before live (LEG-001, PRE_LIVE_CHECKLIST)",
        )

    if cfg.system.static_ip:
        r.ok("static IP configured", cfg.system.static_ip)
    elif live:
        r.fail("static IP required for live mode")
    else:
        r.warn("static IP not set", "required before live trading")

    # Algo-ID: registration-gated, NOT universal. Below SEBI's threshold a
    # self-developed algo is unregistered, so an empty value is the correct
    # one and must not be reported as an outstanding task. Corrected 9 Sep
    # 2026; this used to fail live mode outright, which would have blocked
    # go-live on a requirement that does not apply at 5 orders/sec.
    from algotrader.common.config import SEBI_ALGO_REGISTRATION_OPS

    registrable = cfg.execution.max_orders_per_second >= SEBI_ALGO_REGISTRATION_OPS
    if cfg.broker.algo_id:
        r.ok("Algo-ID configured", cfg.broker.algo_id)
    elif registrable and live:
        r.fail(
            f"Algo-ID required at {cfg.execution.max_orders_per_second} orders/sec",
            f"at or above SEBI's {SEBI_ALGO_REGISTRATION_OPS}/sec threshold the "
            f"algo must be registered and its Algo-ID supplied",
        )
    else:
        r.ok(
            "Algo-ID not set - correct below the registration threshold",
            f"{cfg.execution.max_orders_per_second}/sec is under SEBI's "
            f"{SEBI_ALGO_REGISTRATION_OPS}/sec; the broker tags generically",
        )

    if len(cfg.notifications.recipients) <= 1:
        r.ok("single notification recipient", "broadcasting signals can trigger RA obligations")
    else:
        r.fail("multiple notification recipients configured")


def check_egress_ip(r: Report) -> None:
    """The IP the broker sees must match what is whitelisted.

    Fails closed in LIVE mode (audit SEC-006): an unset expectation or an
    egress lookup that fails used to be a WARNING whatever the mode, so the
    go-live pre-flight could pass with the broker whitelist unverified - and a
    wrong host would surface only as order rejections at market open. Outside
    live mode both stay warnings: nothing is being sent.

    The expected address is ``EXPECTED_EGRESS_IP`` if set, else the config's
    ``system.static_ip`` (the address the broker whitelists); when both are set
    they must agree.
    """
    section("Network")
    import os

    try:
        from algotrader.common.config import load_config
        from algotrader.common.enums import SystemMode

        cfg = load_config()
        live = cfg.system.mode is SystemMode.LIVE
        configured = cfg.system.static_ip.strip()
    except Exception:
        live, configured = True, ""  # an unreadable config is judged as strictly as live
    flag = r.fail if live else r.warn

    override = os.environ.get("EXPECTED_EGRESS_IP", "").strip()
    if override and configured and override != configured:
        r.fail(
            "EXPECTED_EGRESS_IP disagrees with system.static_ip",
            f"{override} vs {configured}",
        )
        return
    expected = override or configured
    if not expected:
        flag("no expected egress IP", "set system.static_ip (or EXPECTED_EGRESS_IP)")
        return
    try:
        actual = _egress_ip()
    except Exception as exc:
        flag("could not determine egress IP", str(exc)[:60])
        return

    if actual == expected:
        r.ok("egress IP matches whitelist", actual)
    else:
        r.fail("egress IP MISMATCH", f"expected {expected}, got {actual}")


def _egress_ip() -> str:
    """The public address this host's traffic leaves from (one HTTPS call)."""
    import urllib.request

    with urllib.request.urlopen("https://api.ipify.org", timeout=5) as resp:
        return str(resp.read().decode().strip())


#: Trading days of holiday coverage left, today included, at which doctor warns
#: and then fails while next year's list is missing (owner, 23 Dec 2026, review
#: OQ-27). Code, not configuration: the owner's numbers. For the 2026 list they
#: mean WARN from 3 Dec and FAIL from 24 Dec.
CALENDAR_WARN_TRADING_DAYS = 20
CALENDAR_FAIL_TRADING_DAYS = 5


@dataclass(frozen=True)
class LeadTime:
    """How long the holiday list lasts from a given day: doctor's verdict on it."""

    level: str  # "ok" | "warn" | "fail"
    days_left: int
    message: str


def calendar_lead_time(cal: MarketCalendar, today: date) -> LeadTime:
    """Trading days the holiday list has left from ``today``, judged (E04-S14).

    The calendar refuses every date in a year it does not cover
    (``HolidayDataError``). So the day the list runs out, every date-dependent
    path stops: fail-closed, but with no notice. This gives the notice. It
    counts the calendar's own trading days from ``today``, included, to
    31 December. With next year covered there is nothing to warn about, and
    the count runs to the end of next year.
    """
    if not cal.covers(today):
        return LeadTime(
            "fail", 0, f"holiday list does not cover {today.year}: every date is refused"
        )
    nxt = today.year + 1
    if cal.covers(date(nxt, 1, 1)):
        left = len(cal.trading_days_between(today, date(nxt, 12, 31)))
        return LeadTime("ok", left, f"holiday list covers {today.year} and {nxt}")
    left = len(cal.trading_days_between(today, date(today.year, 12, 31)))
    if left > CALENDAR_WARN_TRADING_DAYS:
        return LeadTime("ok", left, f"holiday list covers {today.year}: {left} trading days left")
    level = "fail" if left <= CALENDAR_FAIL_TRADING_DAYS else "warn"
    return LeadTime(
        level,
        left,
        f"holiday list ends 31 Dec {today.year}: {left} trading days left and {nxt} not listed",
    )


def check_market_calendar(r: Report, *, today: date) -> None:
    """An incomplete holiday list is a SILENT failure.

    The system would treat a market holiday as a normal trading day, run the
    pre-market pipeline against data that never arrives, and potentially
    compute indicators across a phantom session. Nothing errors — it just
    quietly does the wrong thing. Hence an explicit check.

    BR-20 requires this to BLOCK live trading, not merely warn about it. An
    incomplete list warns in development, where trading against a phantom
    session costs nothing, and fails in live mode, where it means real orders
    on a day the exchange is shut.

    ``today`` is the IST date, and it is required. It used to default to
    "now": three tests that never passed it read the real clock and turned
    red on 24 Dec 2026, the first day the lead-time check FAILs (E04-S07).
    A required date makes such a test fail on any day, not only in the last
    weeks of December. ``main`` passes the IST date.
    """
    section("Market calendar")

    from algotrader.common.calendar import DEFAULT_HOLIDAY_FILE, load_holidays_with_status
    from algotrader.common.config import load_config
    from algotrader.common.enums import SystemMode

    try:
        live = load_config().system.mode is SystemMode.LIVE
    except Exception:
        live = False

    path = Path(__file__).parents[1] / DEFAULT_HOLIDAY_FILE
    status = load_holidays_with_status(str(path) if path.exists() else None)

    if status.is_trustworthy:
        r.ok(f"holiday list verified ({status.count} dates)", status.source)
    elif status.count == 0:
        r.fail(
            "NO holiday list loaded",
            "every weekday will be treated as a trading day",
        )
    elif live:
        r.fail(
            f"holiday list INCOMPLETE ({status.count} dates) and mode is LIVE",
            "BR-20: verify against the NSE circular and set "
            "verified_against_nse_circular: true before trading real capital",
        )
    else:
        r.warn(
            f"holiday list INCOMPLETE ({status.count} dates)",
            "fixed-date only; lunar festivals missing - populate from the NSE circular",
        )

    from algotrader.common.calendar import MarketCalendar

    if not status.count:
        return
    # With its years (audit ENG-024): built without them it answered for any
    # year, and an undeclared calendar now refuses every date.
    cal = MarketCalendar(status.dates, covers_years=status.covers_years)

    # Lead time first: in a year the list does not cover, nothing below can run.
    lead = calendar_lead_time(cal, today)
    missing = today.year if not cal.covers(today) else today.year + 1
    fix = f"add NSE's {missing} holidays to {DEFAULT_HOLIDAY_FILE}"
    if lead.level == "fail":
        r.fail(lead.message, fix)
        return
    if lead.level == "warn":
        r.warn(lead.message, fix)
    else:
        r.ok(lead.message)

    # Sanity: a known fixed holiday must actually be excluded. This year's
    # 26 January (it was 2026's in every year until E04-S14). In a year where
    # it falls on a weekend the check passes without proving anything.
    republic_day = date(today.year, 1, 26)
    if cal.is_trading_day(republic_day):
        r.fail("Republic Day treated as a trading day", "holiday list is not applied")
    else:
        r.ok("holiday exclusion works", f"26 Jan {today.year} correctly excluded")


def check_broker_sdk(r: Report) -> None:
    """Verify the installed Kite SDK can actually place compliant orders.

    Two parameters on ``place_order()`` are checked, and both are regulatory
    rather than cosmetic:

    - ``market_protection`` — MARKET and SL-M orders are rejected without it
      from 1 Apr 2026, so an SDK lacking it cannot square off a position.
      pykiteconnect 5.1.0 omitted it (zerodha/pykiteconnect#225); 5.2.1 has it.
    - ``algo_id`` — optional, and its being optional is the point. SEBI
      requires a registered Algo-ID only above the order-rate threshold; the
      SDK documents this parameter as "an optional algo ID to associate with
      the order" and defaults it to ``None``, which is what a sub-threshold
      account sends. Checked so that an SDK change removing it is noticed.
    """
    section("Broker SDK")

    try:
        import kiteconnect
    except ImportError:
        r.warn("kiteconnect not installed", "required before any broker work")
        return

    # NOTE: `kiteconnect.__version__` is a SUBMODULE, not a string, so
    # getattr(kiteconnect, "__version__") returns a module object and prints as
    # "<module 'kiteconnect.__version__' from '...'>". Read the installed
    # distribution metadata instead.
    try:
        from importlib.metadata import version as _dist_version

        version = _dist_version("kiteconnect")
    except Exception:
        version = "unknown"

    try:
        import inspect

        params = inspect.signature(kiteconnect.KiteConnect.place_order).parameters
    except Exception as exc:
        r.warn(f"kiteconnect {version} - could not inspect place_order", str(exc)[:60])
        return

    if "market_protection" in params:
        r.ok(f"kiteconnect {version} supports market_protection")
    else:
        r.fail(
            f"kiteconnect {version} LACKS market_protection",
            "MARKET/SL-M orders will be rejected - upgrade to 5.2.1 or later "
            "(zerodha/pykiteconnect#225)",
        )

    if "algo_id" in params:
        r.ok(
            f"kiteconnect {version} accepts algo_id per order",
            "optional; omitted below the registration threshold",
        )
    else:
        r.ok(
            f"kiteconnect {version} has no algo_id parameter",
            "not needed below the registration threshold",
        )


def check_strategies(r: Report) -> None:
    section("Strategies")
    try:
        from algotrader.strategy import primitives  # noqa: F401
        from algotrader.strategy.dsl import REGISTRY, load_strategy_yaml

        r.ok(f"{len(REGISTRY.names())} primitives registered")
    except Exception as exc:
        r.fail("primitive registry failed to load", str(exc)[:80])
        return

    strategy_dir = Path(__file__).parents[1] / "config" / "strategies"
    files = sorted(strategy_dir.glob("*.yaml")) if strategy_dir.exists() else []
    if not files:
        r.warn("no strategy files found", str(strategy_dir))
        return

    from algotrader.strategy.dsl import compile_strategy
    from algotrader.strategy.runtime import StrategyEvaluator

    for path in files:
        try:
            doc = load_strategy_yaml(path.read_text(encoding="utf-8"))
            compile_strategy(doc)
        except Exception as exc:
            r.fail(f"{path.name} failed to compile", str(exc)[:80])
            continue
        # Compiling is not running. orb_classic compiled and reported OK here
        # while asking for 1d/1w agreement the indicator engine does not carry,
        # so it could never be evaluated (found 3 Nov 2026, E12-S01). A WARN,
        # not a FAIL: a shipped file registers as DRAFT and arms nothing; the
        # registry refuses it by name if it is ever made runnable.
        try:
            StrategyEvaluator(doc)
        except ValueError as exc:
            r.warn(f"{path.name} compiles but cannot run here", str(exc)[:80])
            continue
        r.ok(f"{path.name}", f"{doc.id} v{doc.version}")


def check_secrets(r: Report) -> None:
    """Credential presence, for the broker that is actually configured.

    The variable names come from the broker profile, not from a list here. An
    earlier version hardcoded Angel One's three variables while
    ``broker.primary`` was ``zerodha``: it would have hard-failed live mode on
    credentials this deployment never uses, and reported nothing at all about
    the Kite credentials it does. A pre-flight check that validates the wrong
    broker is worse than no check, because it reports green.
    """
    section("Secrets")
    import os

    from algotrader.broker.profiles import get_profile
    from algotrader.common.config import load_config
    from algotrader.common.enums import SystemMode

    live = False
    primary_key = fallback_key = None
    try:
        cfg = load_config()
        live = cfg.system.mode is SystemMode.LIVE
        primary_key = cfg.broker.primary
        fallback_key = cfg.broker.fallback
    except Exception as exc:
        r.warn("could not read broker config", f"{type(exc).__name__}: {exc}")

    for key in ("ANTHROPIC_API_KEY",):
        (r.ok if os.environ.get(key) else (r.fail if live else r.warn))(
            f"{key} {'set' if os.environ.get(key) else 'not set'}"
        )

    def _check(broker_key: str | None, *, role: str, blocks_live: bool) -> None:
        if not broker_key:
            return
        try:
            profile = get_profile(broker_key)
        except ValueError as exc:
            r.fail(f"{role} broker {broker_key!r} is not a known profile", str(exc))
            return
        if not profile.credential_env_vars:
            r.warn(
                f"{profile.display_name} declares no credential variables",
                f"add credential_env_vars to the {broker_key} profile before using it",
            )
            return
        for key in profile.credential_env_vars:
            if os.environ.get(key):
                r.ok(f"{key} set", f"{role}: {profile.display_name}")
            elif live and blocks_live:
                r.fail(f"{key} not set", f"required for live trading ({profile.display_name})")
            else:
                r.warn(f"{key} not set", f"{role}: {profile.display_name}")

    _check(primary_key, role="primary", blocks_live=True)
    # The fallback is data redundancy, not an order path, so a missing
    # credential there degrades coverage rather than stopping trading.
    if fallback_key and fallback_key != primary_key:
        _check(fallback_key, role="fallback", blocks_live=False)

    check_env_file_permissions(r)


def check_dashboard(r: Report) -> None:
    """The judgement api-server makes before it listens, made on THIS host.

    A container cannot see which device holds the VPN address. This can, so it is
    the one check, short of a port scan from outside, that notices a network
    card's address in DASHBOARD_WIREGUARD_ADDRESS (``api/listeners.py``). That is a
    failure in every mode: compose would publish the login page on that card, and
    a stranger does not ask what is traded behind it. The rest is a warning
    outside live mode, like every host requirement above.
    """
    section("Dashboard")
    import os
    from datetime import UTC, datetime
    from ipaddress import AddressValueError, IPv4Address

    try:
        from algotrader.api.listeners import Host
        from algotrader.api.service import DashboardRefusedError, prepare
    except ImportError as exc:
        r.fail("the dashboard cannot be checked", f"{exc} - run: make install")
        return
    from algotrader.common.config import load_config
    from algotrader.common.enums import SystemMode
    from algotrader.common.secrets import build_provider

    try:
        live = load_config().system.mode is SystemMode.LIVE
    except Exception:
        live = True  # judged as strictly as live
    flag = r.fail if live else r.warn

    if not any(value for name, value in os.environ.items() if name.startswith("DASHBOARD_")):
        flag(
            "dashboard not configured",
            "no DASHBOARD_ setting in this shell, and doctor does not read .env: DEPLOYMENT.md §6",
        )
        return
    typed = os.environ.get("DASHBOARD_WIREGUARD_ADDRESS", "").strip()
    try:
        exposed = Host().on_another_card(IPv4Address(typed))
    except AddressValueError:
        exposed = False  # prepare() says what is wrong with it
    if exposed:
        r.fail(
            "the login page would be open outside the VPN",
            f"DASHBOARD_WIREGUARD_ADDRESS is {typed}, which this host holds on a device that "
            "is not WireGuard's: compose publishes the page there",
        )
    try:
        ready = prepare(os.environ, build_provider(), Host())
    except DashboardRefusedError as exc:
        for reason in exc.reasons:
            flag("api-server would refuse to start", reason)
        return
    r.ok(
        f"dashboard at {ready.settings.origin}",
        "on " + ", ".join(str(one.address) for one in ready.listeners),
    )
    expiry = f"{ready.certificate.not_after:%d %b %Y}"
    if ready.certificate.expires_soon(datetime.now(UTC)):
        r.warn("the dashboard certificate expires soon", expiry)
    else:
        r.ok("dashboard certificate", f"until {expiry}")


def check_notifier(r: Report) -> None:
    """What the notifier judges before it asks Telegram anything (E19-S01)."""
    section("Notifications")
    import os

    try:
        from algotrader.common.config import load_config
        from algotrader.common.enums import SystemMode
        from algotrader.common.secrets import build_provider
        from algotrader.notifier.service import BOT_TOKEN, CHAT_ID, NotifierRefusedError, prepare
    except ImportError as exc:
        r.fail("the Telegram bot cannot be checked", f"{exc} - run: make install")
        return
    try:
        config = load_config()
    except Exception:
        r.fail("the Telegram bot cannot be checked", "the configuration is refused, above")
        return
    flag = r.fail if config.system.mode is SystemMode.LIVE else r.warn
    if not (os.environ.get(BOT_TOKEN) or os.environ.get(CHAT_ID)):
        flag(
            "Telegram not configured",
            f"{BOT_TOKEN} and {CHAT_ID} are not in this shell, and doctor does not read .env: "
            "DEPLOYMENT.md §6",
        )
        return
    try:
        prepare(config.notifications, build_provider())
    except NotifierRefusedError as exc:
        for reason in exc.reasons:
            flag("the notifier would refuse to start", reason)
        return
    r.ok("Telegram bot configured", "whether it works: python -m algotrader.notifier.setup")


#: The .env this deployment reads - beside this script's project, not in
#: whatever directory doctor happens to be run from.
ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def check_env_file_permissions(
    r: Report, path: Path = ENV_FILE, *, posix: bool | None = None
) -> None:
    """Whether the credentials file is readable by anyone but its owner.

    It used to look for ``.env`` relative to the CURRENT directory, so run from
    anywhere but Code/ it checked nothing and said nothing; and it read POSIX
    mode bits on Windows, which carry no access control there, and advised a
    ``chmod`` that cannot help (audit ENG-042). Now it checks the project's
    file, and on Windows says what it cannot check rather than passing.
    """
    import os
    import stat

    if not path.exists():
        return
    if not (os.name == "posix" if posix is None else posix):
        r.warn(
            ".env permissions not checked on this platform",
            f"{path} is protected by its ACL, not mode bits: "
            "icacls .env /inheritance:r /grant:r %USERNAME%:F",
        )
        return
    mode = path.stat().st_mode
    if mode & (stat.S_IRGRP | stat.S_IROTH):
        r.warn(".env is group/world readable", f"chmod 600 {path}")
    else:
        r.ok(".env permissions look sane")


def _today_ist() -> date:
    """Today in IST, the exchange's date. Imported late, like every
    algotrader import here, so a broken install still reaches the report."""
    from datetime import datetime

    from algotrader.common.calendar import IST

    return datetime.now(IST).date()


def main() -> int:
    print("=" * 62)
    print("  AI Algo Trading - pre-flight check")
    print("=" * 62)

    r = Report()
    check_python(r)
    check_dependencies(r)
    check_config(r)
    check_datastores(r)
    check_compliance(r)
    check_secrets(r)
    check_dashboard(r)
    check_notifier(r)
    check_broker_sdk(r)
    check_market_calendar(r, today=_today_ist())
    check_strategies(r)
    check_egress_ip(r)

    print("\n" + "=" * 62)
    if r.failures:
        print(f"  {RED}{len(r.failures)} failure(s){RESET}, {len(r.warnings)} warning(s)")
        for f in r.failures:
            print(f"    - {f}")
        print("=" * 62)
        return 1

    print(f"  {GREEN}All checks passed{RESET}, {len(r.warnings)} warning(s)")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
