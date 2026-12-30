# DEPLOYMENT PIPELINE

How code moves from a working tree to real capital, and what stands in the way
at each step.

---

## 1. The one thing to understand first

**There are two different meanings of "deploy" in this project, and conflating
them causes bad decisions.**

| | What moves | Contains |
|---|---|---|
| **Branch promotion** | The whole source tree, by merge | Everything — code, tests, design documents, tracker |
| **Artifact deployment** | The container image | **Exactly `src/`, `config/` and an empty `data/`** |

The branch is the *record*; the image is the *thing that runs*.

**"Only ship what is necessary" is enforced on the artifact, never by promoting
a partial source tree.** If QA held a different set of files from DEV, QA would
be validating a tree that never existed on DEV — the merge would be untestable,
every subsequent promotion would conflict, and a bug found in QA could not be
reproduced on DEV. So the branch merge is complete and the *image* is minimal.

The CI `image` job asserts that minimality rather than trusting it: it fails the
build unless `/app` holds **exactly** `config`, `data` and `src` - not merely
"none of five forbidden names", which a sixth entry nobody thought of would
pass (audit ENG-048, 18 Nov 2026) - and unless `src` and `config` are owned by
root and NOT writable by the runtime user, while `data` is (ENG-031). It also
round-trips a Parquet file in the image as shipped.

---

## 2. Branches

| Branch | Purpose | Gate to enter |
|---|---|---|
| `DEV` | Active development. Work lands here first. | CI green |
| `QA` | Validation and paper-trading verification. | CI green **on the exact commit** |
| `PROD` | Real capital. | `PRE_LIVE_CHECKLIST.md` fully signed off |
| `main` | Baseline. | — |

Promotion is **`DEV → QA → PROD` only**. `DEV → PROD` is rejected by the
promotion workflow, because it would skip validation entirely.

---

## 3. Continuous integration — `.github/workflows/ci.yml`

Runs on every push to a protected branch and every PR into one. Five jobs:

| Job | What it proves | Typical time |
|---|---|---|
| `quality` | `ruff check`, `ruff format --check`, `mypy src` | ~1 min |
| `test` | The full suite, including container-backed integration tests | ~5 min |
| `security` | Safety invariants, pen-test suite, `pip-audit`, gitleaks | ~3 min |
| `image` | The runtime image builds **and ships only what it should** | ~8 min |
| `gate` | A single check for branch protection to require | instant |

**The CI commands are deliberately identical to `make check` and
`make security`.** If CI and local ever disagree, one of them is lying, and it
is whichever you did not just run.

Two design decisions worth knowing:

- **No `services:` block for Postgres/Redis.** The tests use testcontainers,
  which reads its image pins out of `ops/docker-compose.yml`. Declaring service
  containers here as well would mean CI tests a *different* version from the one
  production runs — exactly the drift that reading the pin from compose was
  designed to prevent.
- **`pip-audit` and `bandit` are HARD gates** (since 24 Aug 2026). The audit
  was advisory while blocker B7 was open — `kiteconnect` pins
  `autobahn 19.11.2` (CVE-2020-35678) and a permanently red check trains
  everyone to ignore it, which is worse than no check.

  B7 is now closed, though not the way it was first attempted. A floor of
  `>=20.12.3` in `pyproject.toml` looked like the obvious fix and is
  **unsatisfiable**: `==19.11.2` is a hard pin, so pip fails outright with
  `ResolutionImpossible` rather than warning. That broke every CI job for two
  commits, and it broke them only in CI — locally the package had been
  force-installed over an already-resolved environment, so the environment
  being verified was one `pip install` could never produce.

  The pin is *declarative* rather than a runtime requirement, so the working
  fix is to let resolution succeed and then replace the package:

  ```
  pip install -c constraints.txt -e ".[dev]"
  pip install --no-deps --upgrade "autobahn==26.10.2"
  ```

  applied in every CI install job, `ops/Dockerfile` and `make install`.
  `tests/security/test_dependency_hygiene.py` is the enforcement: it fails on
  a vulnerable autobahn and asserts every install site carries the override. With the known finding gone,
  "advisory" only means the next CVE arrives silently, so the check blocks.

  Two details worth keeping:
  - Use `--skip-editable`, **not** `--strict`. `--strict` treats a *skipped*
    dependency as an error, and the local editable `algotrader` package is
    always skipped because it is not on PyPI — so `--strict` fails every run
    for a reason unrelated to vulnerabilities.
  - **An ignored advisory is an executable claim, not a comment - and today
    there are none.** Until 3 Nov 2026 seven were accepted, all against
    Twisted 26.4.0 and all in subsystems this process never loads (IMAP4,
    XMPP, IRC, telnet, the HTTP server, the DNS client), because the only fix
    was the pre-release 26.10.0rc1/rc2. Twisted 26.10.0, the stable release of
    30 Oct 2026, fixes all seven and the HTTP/2 rapid-reset advisory of 29 Oct
    (GHSA-vpp8-g58w-m8mp); pyasn1 0.6.5 fixes four decoder DoS advisories of
    the same day. Both are pinned, the audit finds nothing, and CI and
    `make audit` ignore nothing. If an advisory ever has to be accepted again:
    ignore it by ID - never the package - in `ci.yml` and the Makefile, and
    list it in `ACCEPTED_ADVISORIES` (`tests/security/test_dependency_hygiene.py`)
    against its exact version and subsystem. `TestTheAcceptedTwistedAdvisories`
    then holds both sites to exactly that list, proves the subsystem is never
    loaded (with a control that imports the vulnerable modules), and fails the
    moment the package's version moves, so a fixed release gets the ignore
    removed instead of forgotten - which is what happened here.
  - **An audit that passed on DEV can fail on QA with no code change.**
    Advisories are published against the world, not against a commit. The
    E15-S12 promotion went red two weeks after its DEV run passed because
    three urllib3 advisories and the Twisted one were published in between.
    A red audit on promotion is a new finding, not a flaky gate.
    It happened again twelve days later: on 27 Oct 2026 certifi (a compromised
    CA still trusted - the trust store for every broker TLS connection),
    filelock, setuptools and five more Twisted advisories, none of which
    existed when the previous run passed. And within the same morning: the
    DEV run of the fix found msgpack (CVE-2026-114613) and a sixth Twisted
    advisory (`-83813`) published between the local audit and the push.
  - **Audit the environment CI builds, not the one your venv drifted to.**
    The same day showed the local venv differing from `constraints.txt` on
    17 packages, so a local audit checked versions nothing ships. Install with
    `pip install -c constraints.txt -e ".[dev]"` plus the autobahn override
    before trusting a local gate - and reproduce a CI-only finding in the
    `python:3.11-slim-bookworm` image, which is how this one was diagnosed
    (job logs need repository admin rights).
  - `bandit` is gated at **MEDIUM severity and MEDIUM confidence**. Every LOW
    in this codebase is an `assert` used for type narrowing behind an explicit
    guard, and nothing runs under `python -O`. Gating on LOW would be noise,
    and noisy gates get muted.

---

## 4. Promotion — `.github/workflows/promote.yml`

Manual, deliberate, and refuses to promote a commit whose CI is not green.
That refusal is the entire point; without it, promotion is just a merge button.

**To promote DEV → QA:**

1. GitHub → **Actions** → **Promote** → **Run workflow**
2. `from: DEV`, `to: QA`
3. Enter a reason — it goes into the merge commit and is the audit trail

The workflow then:

1. Rejects invalid paths (`DEV → PROD`, `QA → QA`)
2. Resolves the exact SHA at the tip of the source branch
3. **Queries the GitHub API for a successful `CI` run on that SHA** and fails if
   there is none, or if it concluded anything other than `success`
4. Merges with `--no-ff` so the promotion is a visible, revertible event
5. Pushes, and writes a job summary recording commit, reason and actor

**PROD promotion is blocked by a deliberate speed bump.** The workflow fails
with a message pointing at `PRE_LIVE_CHECKLIST.md`. That step is meant to be
removed only by someone who has actually read the file and can say the static
IP is whitelisted, the two written answers are in (B1 Algo-ID tagging -
closed on 9 Sep 2026 and reopened by audit LEG-001 - and B10 hosting), and
paper trading has a record across more than one market regime.

---

## 5. Branch protection — set this once, in the GitHub UI

CI cannot enforce itself, and a direct push walks around every workflow. Under
**Settings → Rules → Rulesets → New branch ruleset** (rulesets are free on a
public repository), with enforcement **Active**:

| Branch | Rules |
|---|---|
| `PROD` | ☑ Restrict updates - bypass list: the repository admin (the owner) only · ☑ Restrict deletions · ☑ Block force pushes |
| `QA` | ☑ Restrict deletions · ☑ Block force pushes |
| `DEV` | ☑ Restrict deletions · ☑ Block force pushes |

**Do not require the `CI gate` status check on a branch `scripts/promote.py`
pushes to.** A required status check refuses a push of any commit that has not
already passed it on another ref, and every promotion is a fresh commit (QA's
tree is DEV's minus the stripped paths), so QA would refuse every promotion. CI
is enforced where it can be instead: `promote.py` refuses unless CI passed DEV's
exact head commit, and QA's own CI run follows every promotion. When PROD
promotion is enabled, add the workflow's actor to PROD's bypass list.

(Corrected 23 Nov 2026. This section asked for the status check, "up to date
before merging" and "no bypass" on QA and PROD - rules written for pull-request
merges, which this pipeline does not use.)

Without this, someone can still push directly to `PROD`. **This is the single
highest-value five minutes of setup in this document** — everything else is
automation that a direct push walks around.

---

## 6. Running the QA environment

There is **no QA server yet.** Blocker **B6** — a static IP — is open (B10,
whether the algo must be hosted on the broker's cloud, was researched on 21 Nov
2026 and supports a self-hosted VPS), and SEBI requires order endpoints to
originate from a whitelisted address.
So today "the QA environment" is the container stack, run wherever you are
running it.

> **What the stack runs (E23-S08, first run 10 Dec 2026; E17-S01, 24 Dec; E19-S01,
> 30 Dec).** Three application services run. `api-server` (`python -m algotrader.api`)
> serves the dashboard's login and shell once "The dashboard" below is done, and until
> then refuses, naming what is missing. `notifier` (`python -m algotrader.notifier`) is
> the Telegram bot; it refuses until "The Telegram bot" below is done. `execution-svc` (`python -m algotrader.execution`) builds the
> execution service from `config/system.yaml`, beats READY to
> `control:health:execution-svc`, consumes `stream:signals` and trades the paper
> broker. It refuses LIVE, naming what is missing: the `KITE_*` credentials and a
> broker session the process can reach (E02-S01). The other six - and the
> image's own `CMD` - exit with **69** and one line naming the story that builds
> them; they are `restart: "no"`, so `docker compose ps -a` shows
> `Exited (69)`. A refusal is **78** (configuration, database login, Redis
> policy, an unreadable paper account), a wiring fault **70**.
> `tests/unit/test_service_commands.py` classifies every command and fails when
> one changes kind, so this paragraph changes in the same commit.
>
> Nothing feeds it yet - no feed, no signal loop process (E23-S10), no
> orchestrator (E23-S09) - and its health gate waits for services that only refuse,
> and for a notifier that says DEGRADED because no alert is sent yet (E19-S03). So
> every signal is rejected, by name. That is the honest state.

```bash
cd Code
cp .env.example .env        # fill in POSTGRES_PASSWORD, ALGOTRADER_APP_DB_PASSWORD
                            # (a DIFFERENT one) and GRAFANA_PASSWORD
docker compose --env-file .env -f ops/docker-compose.yml up -d redis timescaledb
# migrate as the OWNER - NOT from the host: see "From the host" in section 9
# the instrument master must hold instruments - execution refuses an empty one; the
# sync (broker/kite/instruments.py, E02-S06) needs Kite credentials (B5)
docker compose --env-file .env -f ops/docker-compose.yml up -d
make doctor                 # config, compliance and datastore posture
```

**What the first run found (E23-S08, 10 Dec 2026).** It was the first time
anyone had run `docker compose up`, and nothing had been running the file:

| Found | State |
|---|---|
| **Neither datastore could start.** The shared anchor's `cap_drop: ALL` reached the upstream Redis and PostgreSQL images, whose entrypoints start as root and switch to their own user: both restarted forever, since the first commit (4 Aug 2026). Every container-backed test ran the same images through testcontainers, which drops nothing | **Fixed:** exactly `DAC_OVERRIDE`, `SETGID`, `SETUID` back for those two, measured on a first start and a restart; the running servers hold none of them (CapEff 0, as uid 999 and 70). `tests/security/test_compose_capabilities.py` holds the policy; `tests/integration/test_compose_stack.py` starts and restarts both through the file |
| **Prometheus had no configuration** - `ops/prometheus/` was an empty, untracked directory - and exited at start | **Fixed:** `ops/prometheus/prometheus.yml` scrapes Prometheus itself. No service serves `/metrics` yet (E20-S01's remaining work) |
| **The refusals restarted every few seconds** under `restart: unless-stopped`, and mid-restart `ps` read exit 0 | **Fixed:** `restart: "no"` on each service not built, held to the command's kind by `test_service_commands.py` |
| **A published port on a `core`-only service is unreachable from the host.** Grafana ran, and `127.0.0.1:3000` refused the connection; so would 9090 and 8080. Docker publishes no port from an `internal: true` network | **Dashboard: fixed (E17-S01).** `api-server` is on a second network of its own, `dashboard`, and its port is published from there. That network is not internal, so address translation is off to close the way out: on a Linux engine no connection leaves, though names still resolve; Docker Desktop ignores the setting (both tried, 27 Dec 2026). **Grafana and Prometheus: open - E23-S03** |
| **The core network has no internet, by attempt.** From a container on `core` alone: TCP to `1.1.1.1:443` *Network is unreachable*, `api.kite.trade` does not resolve, Redis and TimescaleDB reachable. The control, from `execution-svc`'s networks (`core` + `broker-egress`): connected, resolved | Holds (AC3) |
| **The image `HEALTHCHECK` only imports the package**, so a refusing container reads "healthy" between restarts | **Open - E23-S03.** The heartbeat is the real signal |
| `docker compose stop execution-svc` | Exit 0 in 10 s and 24 s on two runs - the loops finish their iteration - inside its 60 s grace, after judging the day's book flat |

**Two database logins, on purpose (audit SEC-002, 18 Nov 2026).** The owner
(`POSTGRES_USER`) initialises the database and runs `make migrate`; it can
UPDATE and DELETE the audit trail. The services connect as
`ALGOTRADER_APP_DB_USER` (`algotrader_svc`), a member of `algotrader_app` that
owns nothing, created on the database's first start by
`ops/postgres/initdb/10-app-login.sh`. A service handed the owner's DSN refuses
to start (`open_service_engine`). A database initialised **before** 18 Nov
2026 has no such login; create it once, as the owner, with a generated
password:

```sql
CREATE ROLE algotrader_svc LOGIN PASSWORD '<generated>' IN ROLE algotrader_app;
```

**No container reads `.env` whole (audit SEC-001).** `ops/docker-compose.yml`
interpolates each value into the one service whose job uses it - every Kite
value into `execution-svc` alone - and `tests/security/test_compose_secrets.py`
checks both the file and what `docker compose config` renders from it. A new
variable reaches no container until compose names it.

**The pre-commit barrier is the owner's to install** (audit SEC-010): from the
repository root, `pip install pre-commit && pre-commit install`. It refuses a
`.env` at any depth, scans for secrets with gitleaks, and runs CI's ruff. It
cannot be installed for you - it lives in your git directory and your Python.

`make doctor` is the readiness check. It reports which datastore configuration
source is in effect, whether the broker SDK supports `market_protection` and
`algo_id`, and what remains before live trading. It reports an unset `algo_id`
as **OK** rather than outstanding: below SEBI's registration threshold there is
none to set.

### The dashboard

`api-server` serves `https://<DASHBOARD_HOSTNAME>:8080` on `127.0.0.1` and on this
host's WireGuard address, and on nothing else (E17-S01, ADR-0002). Without its name,
its certificate, its two secrets or a VPN address it exits **78** and names each one.
Once per host:

1. **A rule in the WireGuard configuration.** Linux answers for any of its addresses on
   any of its network cards, and Docker forwards a published port the same way. So a
   machine on this host's own network segment can open the login page without the VPN,
   by sending the VPN address to the host's card. Under `[Interface]` in
   `/etc/wireguard/wg0.conf`, with this host's VPN address in both lines:

   ```ini
   PostUp = iptables -t mangle -I PREROUTING ! -i %i -d <VPN address> -m addrtype ! --src-type LOCAL -m conntrack --ctstate NEW -j DROP
   PostDown = iptables -t mangle -D PREROUTING ! -i %i -d <VPN address> -m addrtype ! --src-type LOCAL -m conntrack --ctstate NEW -j DROP
   ```

   `ufw` does not do this: Docker's ports pass it by. Use Docker Engine 28.0.0 or
   later; before it, that neighbour reached ports published on `127.0.0.1` as well.
2. **WireGuard first, then Docker.** Docker cannot publish a port on an address that
   does not exist yet, and never tries again. In a drop-in for `docker.service`:
   `[Unit]`, `Wants=wg-quick@wg0.service`, `After=wg-quick@wg0.service`. (Steps 1 and 2
   were tried on a Linux Docker engine on 27 Dec 2026, except the drop-in: E23-S03.)
3. **A certificate from your own CA**, made on your own computer. Whoever holds
   `ca.key` can sign a page your phone will believe, so it never goes to the server
   or into the repository; the name constraint limits it to this one name.

   ```bash
   NAME=<DASHBOARD_HOSTNAME>
   openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -sha256 -days 3650 \
     -subj "/CN=Algo Trading private CA" -addext "keyUsage=critical,keyCertSign,cRLSign" \
     -addext "nameConstraints=critical,permitted;DNS:$NAME" -keyout ca.key -out ca.crt
   openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -noenc \
     -subj "/CN=$NAME" -keyout server.key -out server.csr
   printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=critical,CA:FALSE\n' \
     "$NAME" > server.ext
   openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
     -sha256 -days 397 -extfile server.ext -out server.crt
   ```

   Copy `server.crt`, `server.key` and `ca.crt` - not `ca.key`, which is refused if it
   is there - into a directory outside the repository, then `sudo chown "$USER":1001 server.key && chmod 640 server.key`: the
   container runs as group 1001. It must be able to list the directory, too: that is
   how it knows `ca.key` is not there. Trust `ca.crt` on the phone and on your computer.
4. **Settings.** Fill in the `DASHBOARD_` block of `.env`. `python -m
   algotrader.api.manage new-secrets` prints the two secrets; the second also goes into
   an authenticator app. None of this is in `config/system.yaml`: the repository is
   public, and a typing error there would stop every service (`api/settings.py`).
5. **Check, then start.** `make doctor` makes the service's own judgement, and asks this
   host's kernel whether the address is WireGuard's - the container cannot. It reads the
   settings from the shell, not from `.env`, so load them there first:
   `set -a; . ./.env; set +a`. **Run it after every change of the address.** With the
   network card's own private address typed in place of the VPN's, `api-server` starts
   and compose publishes the login page on that card. Doctor fails on that in every
   mode, and nothing runs it for you. Until the settings are right `api-server` keeps
   trying and refusing, up to a minute apart.
6. **Sign in** at `https://<DASHBOARD_HOSTNAME>:8080` with the app's code. Each device has
   to find that name at the VPN address first. On a computer a line in its hosts file
   does it (`127.0.0.1` on this host itself). A phone's cannot be edited, so there it
   takes a DNS server named in its WireGuard settings, or a public record for a real
   domain. Which one is the owner's choice, with the name. To add a passkey, open
   Passkeys and type the code this prints (ten minutes, one use):

   ```bash
   docker compose --env-file .env -f ops/docker-compose.yml exec api-server \
     python -m algotrader.api.manage enrol
   ```

The same command with `passkeys`, `revoke <id>` or `end-sessions` lists the passkeys,
removes one, or signs every browser out. Thirty days before the certificate expires the
log and `make doctor` start saying so. An expired one stops new entries: replace the
files and restart `api-server`.

**A lost phone** has three ways in, and `revoke` ends one of them:

1. Its VPN key: remove the phone's `[Peer]` from the WireGuard configuration and
   restart WireGuard. The page is then out of its reach.
2. Its passkey: `revoke <id>`, with the id that `passkeys` shows. Every session ends too.
3. Its authenticator app, whose codes still sign in. Put a **new
   `DASHBOARD_TOTP_SECRET`** in `.env`, `up -d api-server` (a restart keeps the old
   value), and add it to the app on the new phone. `new-secrets` prints two secrets:
   take only that one. A new `DASHBOARD_SESSION_SECRET` voids every passkey, the
   other devices' as well.

**Five wrong answers in a row lock login for fifteen minutes,** for everybody. Nothing
clears that early, and open sessions are not affected. So anyone who can reach the page
can keep you out with five requests every fifteen minutes. **`scripts/halt.py` is no way
round it yet:** it cannot reach this stack's Redis (E23-S03). What stops the trading
while login is locked is an open question (ADR-0002).

**From one address, 32 connections may be open** (`api/connections.py`). A stranger who
holds them shuts out whoever shares that address, and nobody else. With Docker on Linux
the phone has an address of its own. **On Docker Desktop every browser, the phone's too,
arrives with the bridge's address,** so there one machine that reaches the page can keep
everybody from it.

**The host's clock must be right.** A code is good for its own half minute and the next,
by this host's clock: behind the phone's it refuses fresh ones, and more than a minute
ahead it refuses all. A passkey does not need the clock. If the clock was *ahead* and a
code was used then, every code is refused until that time comes round, because a code
works once and never after a later one. Sign in with a passkey. Without one, put the
clock right and forget the last code, from the host:

```bash
docker compose --env-file .env -f ops/docker-compose.yml exec timescaledb \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -c "UPDATE dashboard_login_guard SET last_totp_step = NULL"'
```

Sessions begun by a clock that was ahead are ended within seconds of putting it right,
and a lock it set then ends fifteen minutes later.

**When a command says that it is not known whether it was carried out, or the page that
the dashboard could not answer,** the database did not answer in time, and may have done
it all the same. If the change had been handed to PostgreSQL, the audit chain has an
entry with the outcome `NOT_KNOWN`; if there is none once the chain is free, nothing was
done. Look: `passkeys` lists what is there, and `revoke <id>` run again says so if the
passkey is gone. One `manage` command runs at a time; a second one waits ten seconds and
is then refused.

On Docker Desktop leave `DASHBOARD_TLS_DIR` empty and copy the three files into the
stack's own volume, once the stack has been up. A folder mounted from Windows shows
every file as readable by everyone, and the key is then refused:

```bash
docker run --rm -v algotrader_dashboard-tls:/tls -v "<folder with the files>":/in:ro \
  --entrypoint sh redis:7.4-alpine -c 'cp /in/server.crt /in/server.key /in/ca.crt /tls/ \
  && chown 0:1001 /tls/server.key && chmod 640 /tls/server.key'
```

### The Telegram bot

`notifier` writes to one person and listens to one person (E19-S01). Without its token
and that person's chat id it exits **78** and names what is missing. Once:

1. **Make the bot.** In Telegram, write `/newbot` to `@BotFather` and answer its two
   questions. Put the token it gives you in `.env` as `TELEGRAM_BOT_TOKEN`. Whoever has
   the token can read what you write to the bot and can write to you as the bot.
2. **Find your chat id**, with the notifier stopped. The command prints a code; send that
   code to the bot from your phone. It then prints the line to put in `.env`,
   `TELEGRAM_CHAT_ID=...`, and sends you one message:

   ```bash
   docker compose --env-file .env -f ops/docker-compose.yml stop notifier
   docker compose --env-file .env -f ops/docker-compose.yml run --rm notifier \
     python -m algotrader.notifier.setup
   ```

   The code is what shows that the chat is yours: anyone can write to a bot.
3. **Start it:** `docker compose --env-file .env -f ops/docker-compose.yml up -d notifier`.
   Write anything to the bot. It answers that nothing was done: it takes no commands yet
   (E19-S04). Leave `notifications.recipients` in `system.yaml` empty; if it names anybody
   but `TELEGRAM_CHAT_ID`, the notifier refuses.

It asks Telegram for messages (long polling). There is no webhook and no published port,
so no firewall rule is needed.

**When it says that someone else is using the bot's token,** a second program reads the
bot's messages with it, or has set a webhook. If that is a second copy of the notifier or
the setup command, stop it and restart the notifier. If not, the token has leaked: write
`/token` to `@BotFather`, put the new one in `.env`, and start the notifier again with
`up -d`. Until that restart the notifier stays DEGRADED, and a DEGRADED notifier stops
every new trade (positions are still managed). **The bot does not see everyone who has the
token:** a program that only looks in now and then, without waiting for messages, causes
no conflict at Telegram. Replace the token whenever it may have been seen.

### What QA is actually for

Not "does it run" — CI already answers that. QA is where the **strategy** is
validated rather than the software:

1. Paper trading across more than one market regime
2. The pre-market plan arriving before 09:15, repeatedly
3. Reconciliation drift measured against the broker, daily
4. The audit chain verifying clean every night

`MVP-complete does not mean ready for real capital.` The gap between "the
software works" and "the strategy works" is the largest risk in this project,
and no amount of engineering closes it — only evidence does.

---

## 7. Do not promote by checking out branches locally

This repository lives in a **OneDrive-synced folder**, and that makes local
branch switching genuinely dangerous.

Switching from `DEV` to `QA` asks git to delete every file `QA` does not have.
OneDrive holds a lock on any file it is syncing — `BACKLOG_Tracker.xlsx` in
particular — so the delete fails partway. Git reports
`unable to unlink ... Invalid argument` as a *warning*, completes the switch,
and leaves the tree half-emptied: source files gone, the locked file still
there, both showing as untracked.

Nothing is lost if the work is pushed, and recovery is `git checkout -f DEV`.
But it looks alarming, and on a branch whose work was *not* pushed it would be
real data loss.

**Use the promotion workflow.** It runs on a GitHub runner with no OneDrive and
no working tree to corrupt. If you must promote from a local clone, do it
without a checkout at all:

```bash
git fetch origin
SRC=$(git rev-parse origin/DEV)

# Safety check: has anyone committed work directly to QA?
# Promotion merge commits live only on QA by construction, so they are expected
# and must be ignored. What must NOT exist is a non-merge commit on QA that is
# absent from DEV — that is real divergence and would be overwritten below.
git log --no-merges --oneline origin/DEV..origin/QA | grep . \
  && echo "QA has commits of its own — STOP, investigate before promoting" \
  || echo "QA is clean (promotion merges only) — safe to promote"

NEW=$(git commit-tree "$SRC^{tree}" -p "$(git rev-parse origin/QA)" -p "$SRC" \
      -m "Promote DEV -> QA: <reason>")
git update-ref refs/heads/QA "$NEW"
git push origin QA
```

> **The obvious check is the wrong one.** An earlier version of this section used
> `git merge-base --is-ancestor QA DEV` to test for divergence. That reports
> "QA has diverged" on *every* promotion after the first, because each promotion
> creates a merge commit that exists only on QA and is therefore never an
> ancestor of DEV. A gate that cries wolf every time is worse than no gate — it
> gets ignored precisely when it finally means something. Test for QA-only
> *work* (`--no-merges`), not for ancestry.

That builds the same `--no-ff` merge commit the workflow does — QA's tree ends
up byte-identical to DEV's — while never touching a single file on disk.

---

## 8. Rollback

Promotion uses `--no-ff`, so every promotion is a single merge commit and
reverting one is a single operation:

```bash
git checkout QA
git revert -m 1 <merge-commit-sha>
git push origin QA
```

`-m 1` keeps QA's side of the merge. The reverted work stays intact on DEV.

Nothing in this repository auto-deploys on push, so a revert on the branch is
sufficient — there is no running deployment to roll back separately. When there
is, that changes, and this section must be rewritten rather than assumed.

---

## 9. The image, and a bug this work uncovered

**`ops/Dockerfile` did not build at all.** Setting up this pipeline was the
first time anyone had built the deployable artifact, and it failed: the stage
that compiled TA-Lib 0.4.0 from source dies partway through `make` because that
release predates modern GCC's stricter C rules. The image was not slow to
build — it was impossible to build, and nothing was checking.

Fixed by deleting the whole stage. TA-Lib has shipped manylinux wheels since
0.6 (verified against PyPI: `0.7.1` ships 12), and a manylinux wheel must vendor
its own shared objects to qualify, so `pip install` alone now yields a
self-contained install. That removed a compiler toolchain and a SourceForge
download from every build. **Build time went from "fails after ~1 minute" to
37 seconds.**

The runtime stage was also moved from Python 3.12 to **3.11, matching what CI
tests.** Shipping an image on a version the suite never ran against means the
artifact is not the thing that was verified. Bumping it requires bumping the CI
matrix first.

Verified on the built image:

| Property | Result |
|---|---|
| Size | 651 MB on 18 Nov 2026, from 920 MB: numpy, pandas, TA-Lib and the planned services' packages left the runtime dependencies (audit ENG-039) - TA-Lib is the tests' reference, never production's |
| `/app` contents | exactly `config/`, `data/`, `src/` (asserted by CI) |
| Ownership | `src/` and `config/` root's, not writable by the runtime user; `data/` the runtime user's |
| Runs as | uid 1001, non-root; compose adds `read_only: true` and a tmpfs `/tmp` |
| Smoke test | `algotrader` imports; a Parquet file round-trips without numpy |

### Migrations are deliberately not in the image

`migrations/` and `alembic.ini` are **not** copied into the runtime image, so a
container cannot run `alembic upgrade head` itself. That is the right default —
an application container that can rewrite its own schema is one bad restart away
from doing so unattended — but it means **schema changes are a separate,
deliberate step**:

```bash
# from a machine with the repo and DATABASE_URL pointing at the target
cd Code && make migrate
```

Run it *before* starting the services that depend on the new schema. When this
becomes a real deployment rather than a local stack, that step needs to become
a job in the pipeline with its own approval — not a thing someone remembers.

**From the host, `make migrate` cannot reach the stack's database** (found by
E23-S08's first local run, 10 Dec 2026). `timescaledb` sits only on `core`,
which is `internal: true`, and publishes no port, so a host-side
`DATABASE_URL` has nothing to connect to. That is the isolation working. The
local run migrated through a throwaway proxy joined to `core` for the duration
and removed afterwards:

```bash
docker run -d --name dbproxy -p 127.0.0.1:55432:5432 alpine/socat \
  TCP-LISTEN:5432,fork,reuseaddr TCP:timescaledb:5432
docker network connect <project>_core dbproxy
DATABASE_URL="postgresql+psycopg://algotrader:<owner password>@127.0.0.1:55432/algotrader" \
  python -m alembic upgrade head
docker rm -f dbproxy
```

A real deployment needs a migration job instead: a one-shot container on
`core`, built from the dev extra, holding the owner's password for the length
of the job (E23-S03).

---

*Companion to `DEVELOPMENT_PROCEDURE.md`, which governs how an item reaches
`DEV` in the first place. Where the two disagree on process, the procedure wins.*
