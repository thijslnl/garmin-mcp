"""HTTP mode: the MCP server with OAuth, the login page and the guard around it."""

from __future__ import annotations

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from garmin_mcp import settings
from garmin_mcp.auth import AuthProvider, AuthStore
from garmin_mcp.limits import GuardMiddleware
from garmin_mcp.login import make_handlers
from garmin_mcp.server import create_server


def build_app(store: AuthStore | None = None) -> GuardMiddleware:
    provider = AuthProvider(store or AuthStore())
    server = create_server(
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=settings.PUBLIC_URL,
            resource_server_url=f"{settings.PUBLIC_URL}/mcp",
            required_scopes=[settings.SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[settings.SCOPE], default_scopes=[settings.SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
            # Tokens are issued and accepted only here; authorize() already
            # checks the resource indicator.
            validate_token_resource=False,
        ))

    login_get, login_post = make_handlers(provider)
    server.custom_route("/login", methods=["GET"])(login_get)
    server.custom_route("/login", methods=["POST"])(login_post)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request):
        return PlainTextResponse("ok")

    @server.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
    async def resource_metadata(request: Request):
        """Also at the root, for clients that look there instead of under /mcp."""
        return JSONResponse({
            "resource": f"{settings.PUBLIC_URL}/mcp",
            "authorization_servers": [settings.PUBLIC_URL],
            "scopes_supported": [settings.SCOPE],
            "bearer_methods_supported": ["header"],
        })

    host = settings.PUBLIC_URL.split("://", 1)[1]
    return GuardMiddleware(server.streamable_http_app(
        stateless_http=True, json_response=True, host=host,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[host, f"{host}:443", "localhost:*", "127.0.0.1:*", *settings.EXTRA_HOSTS],
            allowed_origins=["https://claude.ai", "https://claude.com", settings.PUBLIC_URL])))
