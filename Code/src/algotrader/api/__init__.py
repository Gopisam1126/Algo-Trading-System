"""The dashboard: api-server's pages and the login in front of them (E17-S01).

============================  ==================================================
``settings``                  the five environment variables that say where it is
``listeners``                 which sockets may be opened, and none other
``tls``                       the certificate, proved before anything listens
``gate``                      every request: who may pass, and under which headers
``login``                     the one path to a session; the lockout; passkeys
``totp`` ``passkeys``         checking a code, checking a passkey
``keyring``                   the one key, and everything made with it
``csp`` ``assets``            what a page may load, and the files it loads
``app`` ``templates``         the pages
``service`` ``__main__``      starting, refusing, running and stopping
``manage``                    what is done from the host's shell
============================  ==================================================
"""
