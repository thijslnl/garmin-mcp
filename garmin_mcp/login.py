"""The login page for ``/authorize``: password + TOTP, for one user.

Set both with ``python -m garmin_mcp.admin init``. Protection:

- the form belongs to a random one-time request id, valid for ten minutes;
- five failed attempts in a row block logging in for 15 minutes;
- a TOTP code works only once;
- a strict content security policy, no external sources, no framing.
"""

from __future__ import annotations

import html
import logging
import time

import pyotp
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import construct_redirect_uri

from garmin_mcp import settings
from garmin_mcp.auth import AuthProvider, verify_password

log = logging.getLogger("garmin_mcp.login")

MAX_FAILURES = 5
LOCKOUT_S = 15 * 60

# The form redirects to the client's callback, so those origins must be allowed.
_CALLBACKS = " ".join(sorted({"/".join(u.split("/")[:3]) for u in settings.ALLOWED_REDIRECT_URIS}))
_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
        f"form-action 'self' {_CALLBACKS}; frame-ancestors 'none'; base-uri 'none'")
_HEADERS = {"Content-Security-Policy": _CSP, "X-Frame-Options": "DENY",
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Garmin MCP: allow access</title>
<style>
:root {{ color-scheme: light dark; --bg:#f6f7f9; --card:#fff; --fg:#1d232b; --muted:#5d6876;
  --line:#d9dee5; --accent:#2f6fde; --err:#b42318; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#111418; --card:#1a1f26; --fg:#e8ecf1;
  --muted:#9aa5b3; --line:#2c343f; --accent:#6ea0ff; --err:#ff8b80; }} }}
* {{ box-sizing: border-box; }}
body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg);
  color:var(--fg); font:16px/1.5 system-ui, -apple-system, Segoe UI, sans-serif; padding:16px; }}
main {{ width:100%; max-width:380px; background:var(--card); border:1px solid var(--line);
  border-radius:12px; padding:24px; }}
h1 {{ font-size:1.15rem; margin:0 0 4px; }}
p {{ color:var(--muted); margin:0 0 16px; font-size:.92rem; }}
label {{ display:block; font-size:.85rem; margin:12px 0 4px; }}
input {{ width:100%; padding:10px 12px; border:1px solid var(--line); border-radius:8px;
  background:transparent; color:inherit; font-size:1rem; }}
.row {{ display:flex; gap:8px; margin-top:20px; }}
button {{ flex:1; padding:10px; border-radius:8px; border:1px solid var(--line);
  background:transparent; color:inherit; font-size:.95rem; cursor:pointer; }}
button.primary {{ background:var(--accent); border-color:var(--accent); color:#fff; }}
.err {{ color:var(--err); font-size:.9rem; margin-top:12px; }}
</style></head><body><main>
<h1>Access to your training data</h1>
<p><strong>{client}</strong> asks for <em>read-only</em> access to your
activities, wellness and profile. After allowing you go back to {host}.</p>
<form method="post" action="/login" autocomplete="off">
<input type="hidden" name="req" value="{req}">
<label for="pw">Password</label>
<input id="pw" name="password" type="password" required autofocus autocomplete="current-password">
<label for="totp">Code from your authenticator app</label>
<input id="totp" name="totp" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6" required
 autocomplete="one-time-code">
{error}
<div class="row"><button name="action" value="deny" formnovalidate>Deny</button>
<button class="primary" name="action" value="allow">Allow</button></div>
</form></main></body></html>"""


def _page(req: str, client: str, host: str, error: str = "", status: int = 200) -> HTMLResponse:
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    body = _PAGE.format(req=html.escape(req), client=html.escape(client),
                        host=html.escape(host), error=err)
    return HTMLResponse(body, status_code=status, headers=_HEADERS)


def _gone() -> HTMLResponse:
    return HTMLResponse("<!doctype html><meta charset=utf-8><title>Expired</title>"
                        "<p>This login request has expired or was already used. Connect again "
                        "from your MCP client.</p>", status_code=400, headers=_HEADERS)


def _totp_step(secret: str, code: str) -> int | None:
    """The 30 s time step the code belongs to (one step of slack), or None."""
    totp = pyotp.TOTP(secret)
    now = time.time()
    for offset in (0, -1, 1):
        t = now + offset * 30
        if pyotp.utils.strings_equal(totp.at(t), code):
            return int(t // 30)
    return None


def make_handlers(provider: AuthProvider):
    store = provider.store

    async def _context(req_id: str):
        pending = provider.pending_request(req_id) if req_id else None
        if not pending:
            return None
        client_id, params = pending
        client = await provider.get_client(client_id)
        if client is None:
            return None
        return client, params

    async def login_get(request: Request) -> Response:
        req_id = request.query_params.get("req", "")
        ctx = await _context(req_id)
        if not ctx:
            return _gone()
        client, params = ctx
        return _page(req_id, client.client_name or "An MCP client", params.redirect_uri.host or "")

    async def login_post(request: Request) -> Response:
        form = await request.form()
        req_id = str(form.get("req", ""))[:100]
        ctx = await _context(req_id)
        if not ctx:
            return _gone()
        client, params = ctx
        name, host = client.client_name or "An MCP client", params.redirect_uri.host or ""

        if form.get("action") == "deny":
            provider.drop_request(req_id)
            log.info("login denied by user")
            return RedirectResponse(construct_redirect_uri(
                str(params.redirect_uri), error="access_denied", state=params.state),
                status_code=303, headers=_HEADERS)

        owner = store.owner()
        if owner is None:
            return _page(req_id, name, host, "No password set yet. Run "
                         "'python -m garmin_mcp.admin init' on the server first.", 503)
        now = time.time()
        if owner["locked_until"] and owner["locked_until"] > now:
            minutes = int((owner["locked_until"] - now) // 60) + 1
            log.warning("login while locked out")
            return _page(req_id, name, host, f"Too many failed attempts; try again in "
                         f"{minutes} min.", 429)

        password = str(form.get("password", ""))[:256]
        code = "".join(c for c in str(form.get("totp", "")) if c.isdigit())[:6]
        step = _totp_step(owner["totp_secret"], code) if len(code) == 6 else None
        pw_ok = verify_password(password, owner["password_hash"])
        replay = step is not None and owner["last_totp_step"] is not None and step <= owner["last_totp_step"]

        if not pw_ok or step is None or replay:
            failures = (owner["failed_logins"] or 0) + 1
            locked = now + LOCKOUT_S if failures >= MAX_FAILURES else None
            store.execute("UPDATE owner SET failed_logins = ?, locked_until = ? WHERE id = 1",
                          (0 if locked else failures, locked))
            log.warning("login failed (%s)", "replay" if replay else "bad credentials")
            return _page(req_id, name, host, "Wrong password or code.", 401)

        store.execute("UPDATE owner SET failed_logins = 0, locked_until = NULL, "
                      "last_totp_step = ? WHERE id = 1", (step,))
        provider.drop_request(req_id)
        auth_code = provider.issue_code(client.client_id, params)
        log.info("login ok, code issued for client %s", client.client_id[:8])
        return RedirectResponse(construct_redirect_uri(
            str(params.redirect_uri), code=auth_code, state=params.state),
            status_code=303, headers=_HEADERS)

    return login_get, login_post
