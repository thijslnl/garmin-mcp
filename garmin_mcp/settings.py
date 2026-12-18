"""Paths and server settings, all from environment variables.

No secrets live here or in git: the Garmin login is in ``.env``, and the
password hash and TOTP secret for HTTP mode are in ``state/auth.db``.
"""

import os
from pathlib import Path

ROOT = Path(os.getenv("GARMIN_MCP_ROOT", str(Path(__file__).resolve().parent.parent)))
CONFIG_PATH = Path(os.getenv("GARMIN_MCP_CONFIG", str(ROOT / "config.yaml")))
DATA_DIR = Path(os.getenv("GARMIN_MCP_DATA", str(ROOT / "data")))
DB_PATH = Path(os.getenv("GARMIN_MCP_DB", str(DATA_DIR / "garmin.db")))

# Garmin login tokens. A separate folder, so the MCP container never sees them.
TOKEN_DIR = Path(os.getenv("GARMIN_MCP_TOKENS", str(ROOT / "tokens")))

# Dates and times in tool input and output are in this time zone.
TIMEZONE = os.getenv("TZ") or "UTC"

# ---------------------------------------------------------------- HTTP mode --

# Address clients use for this server; also the OAuth issuer.
PUBLIC_URL = os.getenv("MCP_PUBLIC_URL", "http://localhost:8790").rstrip("/")
HOST = os.getenv("MCP_HOST", "127.0.0.1")
PORT = int(os.getenv("MCP_PORT", "8790"))

# The only folder the HTTP server writes to: auth.db and the request log.
STATE_DIR = Path(os.getenv("MCP_STATE_DIR", str(ROOT / "state")))
AUTH_DB = STATE_DIR / "auth.db"
LOG_FILE = STATE_DIR / "logs" / "requests.log"

ACCESS_TOKEN_TTL_S = int(os.getenv("MCP_ACCESS_TTL_S", "3600"))
REFRESH_TOKEN_TTL_S = int(os.getenv("MCP_REFRESH_TTL_S", str(30 * 86400)))
AUTH_CODE_TTL_S = 300
LOGIN_REQUEST_TTL_S = 600
MAX_CLIENTS = int(os.getenv("MCP_MAX_CLIENTS", "10"))
SCOPE = "garmin.read"


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip() for x in os.getenv(name, default).split(",") if x.strip()]


# Only these OAuth callbacks may register; the defaults are Claude's own.
ALLOWED_REDIRECT_URIS = _list(
    "MCP_ALLOWED_REDIRECTS",
    "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback")
# Extra Host headers to accept, besides PUBLIC_URL and localhost.
EXTRA_HOSTS = _list("MCP_ALLOWED_HOSTS")
# Peers whose X-Real-IP / X-Forwarded-For header is trusted.
TRUSTED_PROXIES = set(_list("MCP_TRUSTED_PROXIES", "127.0.0.1"))
