"""Manage who can log in to the HTTP server::

    python -m garmin_mcp.admin init            # set password + TOTP
    python -m garmin_mcp.admin set-password
    python -m garmin_mcp.admin reset-totp
    python -m garmin_mcp.admin clients         # who has access
    python -m garmin_mcp.admin revoke-client <start of client id>
    python -m garmin_mcp.admin revoke-all

Revoking works immediately, also for tokens in use. The client then has to
register and log in again.
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time

import pyotp

from garmin_mcp.auth import AuthStore, hash_password, revoke_all, revoke_client

ISSUER = "Garmin MCP"


def _ask_password() -> str:
    while True:
        pw = getpass.getpass("New password (at least 12 characters): ")
        if len(pw) < 12:
            print("Too short.")
            continue
        if pw != getpass.getpass("Again: "):
            print("They do not match.")
            continue
        return pw


def _show_totp(secret: str) -> None:
    uri = pyotp.TOTP(secret).provisioning_uri(name="athlete", issuer_name=ISSUER)
    try:
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(uri)
        qr.make()
        qr.print_ascii(invert=True)
    except ImportError:
        pass
    print(f"\nTOTP secret (to type into your authenticator app): {secret}")
    print(f"or the URI: {uri}\n")


def _confirm_totp(secret: str) -> bool:
    for _ in range(3):
        code = input("To check: the current 6-digit code from the app: ").strip()
        if pyotp.TOTP(secret).verify(code, valid_window=1):
            return True
        print("Wrong code, try again.")
    return False


def cmd_init(store: AuthStore, args) -> int:
    if store.owner() and not args.force:
        print("Already set. Use set-password, reset-totp or init --force.")
        return 1
    pw = _ask_password()
    secret = pyotp.random_base32()
    _show_totp(secret)
    if not _confirm_totp(secret):
        print("Not confirmed; nothing was saved.")
        return 1
    store.execute("INSERT INTO owner (id, password_hash, totp_secret, updated_at) VALUES (1,?,?,?) "
                  "ON CONFLICT(id) DO UPDATE SET password_hash = excluded.password_hash, "
                  "totp_secret = excluded.totp_secret, last_totp_step = NULL, failed_logins = 0, "
                  "locked_until = NULL, updated_at = excluded.updated_at",
                  (hash_password(pw), secret, time.strftime("%Y-%m-%dT%H:%M:%S")))
    print("Saved. You can now connect an MCP client.")
    return 0


def cmd_set_password(store: AuthStore, args) -> int:
    if not store.owner():
        print("Not set yet: run init first.")
        return 1
    store.execute("UPDATE owner SET password_hash = ?, failed_logins = 0, locked_until = NULL, "
                  "updated_at = ? WHERE id = 1",
                  (hash_password(_ask_password()), time.strftime("%Y-%m-%dT%H:%M:%S")))
    print("Password changed. Existing tokens stay valid; revoke-all ends those too.")
    return 0


def cmd_reset_totp(store: AuthStore, args) -> int:
    if not store.owner():
        print("Not set yet: run init first.")
        return 1
    secret = pyotp.random_base32()
    _show_totp(secret)
    if not _confirm_totp(secret):
        print("Not confirmed; the old TOTP secret stays.")
        return 1
    store.execute("UPDATE owner SET totp_secret = ?, last_totp_step = NULL, updated_at = ? WHERE id = 1",
                  (secret, time.strftime("%Y-%m-%dT%H:%M:%S")))
    print("New TOTP secret active.")
    return 0


def _ts(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "—"


def cmd_clients(store: AuthStore, args) -> int:
    rows = store.execute(
        "SELECT c.client_id, c.client_name, c.created_at, c.last_used_at, c.revoked_at, "
        "(SELECT count(*) FROM tokens t WHERE t.client_id = c.client_id AND t.revoked_at IS NULL "
        " AND t.expires_at > ?) FROM clients c ORDER BY c.created_at", (time.time(),))
    if not rows:
        print("No registered clients.")
    for cid, name, created, used, revoked, n in rows:
        status = f"REVOKED {_ts(revoked)}" if revoked else f"active, {n} valid tokens"
        print(f"{cid}  {name or '?':12}  created {_ts(created)}  last used {_ts(used)}  {status}")
    o = store.owner()
    print(f"\nlogin: {'set' if o else 'NOT set (run init)'}"
          + (f", blocked until {_ts(o['locked_until'])}" if o and o['locked_until']
             and o['locked_until'] > time.time() else ""))
    return 0


def cmd_revoke_client(store: AuthStore, args) -> int:
    rows = store.execute("SELECT client_id FROM clients WHERE client_id LIKE ? AND revoked_at IS NULL",
                         (args.client_id + "%",))
    if len(rows) != 1:
        print(f"{len(rows)} active clients match {args.client_id!r}; give more characters.")
        return 1
    revoke_client(store, rows[0][0])
    print(f"Client {rows[0][0]} and all its tokens revoked.")
    return 0


def cmd_revoke_all(store: AuthStore, args) -> int:
    n = revoke_all(store)
    print(f"{n} client(s) and all tokens revoked.")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m garmin_mcp.admin")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)
    sub.add_parser("set-password").set_defaults(func=cmd_set_password)
    sub.add_parser("reset-totp").set_defaults(func=cmd_reset_totp)
    sub.add_parser("clients").set_defaults(func=cmd_clients)
    s = sub.add_parser("revoke-client")
    s.add_argument("client_id")
    s.set_defaults(func=cmd_revoke_client)
    sub.add_parser("revoke-all").set_defaults(func=cmd_revoke_all)
    args = p.parse_args(argv)
    return args.func(AuthStore(), args)


if __name__ == "__main__":
    sys.exit(main())
