# ADR-0002: The phone reaches the system over WireGuard only

- **Status:** Accepted
- **Date:** 24 Dec 2026 · **Decided by:** the owner · **Source:** requirements
  review OQ-1; Build Concerns of E17-S01 and E02-S01
- **Stories affected:** E17-S01 (the dashboard: built on this), E02-S01 (the
  Kite callback), E14-S12 and E16-S03 (halt and approvals from the phone),
  E19-S01 (Telegram is polled, so it needs no inbound port), E23-S01 and
  E23-S03 (the host's rule for the VPN address, and WireGuard up before Docker)

## Decision

The only port open to the internet is WireGuard's UDP port, which answers
nothing without a valid key. The dashboard and the Kite callback listen on
127.0.0.1 and the host's WireGuard address and nowhere else, over HTTPS, with a
certificate from the owner's own private CA. Neither has a fallback: without the
certificate the service does not start.

Whether the address is the VPN's is checked in two places, and one of them only by
hand. Run directly on the host, `api-server` asks the kernel and does not start on
any other address. In its container it cannot see the host's devices: it accepts any
private address, and with the network card's typed as the VPN's, compose publishes
the login page on that card. `make doctor` on the host finds this and fails, in paper
mode too, but nothing runs it before a start, and it reads the settings from the
shell and not from `.env`.

The host also drops the VPN address when it arrives on any other network card,
because Linux would answer there too (DEPLOYMENT.md section 6).
The WireGuard keys and the CA's private key never enter the repository.

## Alternatives rejected

- **Public HTTPS behind a strong login.** The page that can stop trading would
  be open to every guess, and to the next flaw found in the web server.
- **127.0.0.1 only, through an SSH tunnel.** The first design. A phone cannot
  open a tunnel in the ten seconds the kill switch is allowed (E14-S12).
- **Tailscale.** Less to set up, and a third party between the phone and the
  system. Kept as a fallback for the callback; see below.
- **Plain HTTP inside the VPN.** The tunnel is encrypted already. But a browser
  allows passkeys and `Secure` cookies only on HTTPS, and Kite redirects only to
  an https address.
- **A public certificate for the VPN name.** It needs a domain, and every
  certificate issued is published in a public log, with the host's name in it.

## Accepted for now: the services' shared database login

All nine services connect to PostgreSQL as one login. Someone who has it, by way of
a compromised signal-engine for instance, can do this to the dashboard's tables:

- clear the lock and the count of failures, and so guess codes without end: at any
  moment two in a million are right;
- forget the last code used, so that it works again for the minute it has left;
- put back a row that was deleted, as it was: a passkey the owner revoked, an ended
  session until its twelve hours are over, or a used enrolment code until its ten
  minutes are, which still takes the code itself and a browser that is signed in;
- set back two counts: a passkey's signature counter, so that a copy of a security
  key is no longer noticed, and the wrong guesses at an enrolment code, so that five
  of them do not end it;
- change the dates that are shown beside a passkey;
- delete rows, or set the lock again and again: nobody signs in.

It cannot read a way in out of the tables, make a session, a passkey or an enrolment
code that `api-server` did not make, or prolong one: each carries an HMAC under a key
only `api-server` holds, a session's and a code's over their times, a passkey's over
its key and its name. The lock's row and what the list above names have none. And the
login page is where a guess or a revoked passkey is of use, which no container on the
`core` network can open.

A seal on the lock's row or on a count would not help, because an older copy of it
verifies too.
What ends this is a database login of its own for `api-server`. It crosses compose,
the migrations and E23, so it is a story of its own (proposed 28 Dec 2026), to be
done before the kill switch (E14-S12) or approvals (E16-S03) go on this page.

## Open: anyone who can reach the page can lock it

Five wrong answers lock login for fifteen minutes, for everybody. So five requests
every fifteen minutes, from anyone on the VPN or on this host, keep the owner out for
as long as they go on. A browser that is already signed in is not affected, for the
rest of its twelve hours. The lock is an approved criterion, and it is what makes
guessing hopeless.

It matters because nothing else stops the trading yet when the page cannot be
opened: `scripts/halt.py` cannot reach the Redis of the compose stack (E23-S03). How
the owner halts while login is locked is an open question for the owner (28 Dec
2026), to be settled before the kill switch goes on this page (E14-S12).

## The failure it prevents

A phone that cannot reach the kill switch, and so a port opened to the internet
in a hurry, during a trading day, by someone who needs it open now.

## What would make it wrong

- Kite's developer console refusing an https redirect to a private address.
  Then the owner chooses between a domain certificate and Tailscale HTTPS before
  the callback is built (E02-S01).
- A phone that will not trust a private CA, or does not hold the tunnel up. The
  halt from the phone then rests on Telegram alone (E14-S12).
- A second person who needs access: each would need a WireGuard key, and the
  login has one owner.
