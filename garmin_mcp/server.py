"""The MCP server.

    python -m garmin_mcp.server --stdio   # started by a local MCP client
    python -m garmin_mcp.server           # streamable HTTP on /mcp, behind OAuth

Both offer the same read-only tools. The server never contacts Garmin.

HTTP mode is stateless with plain JSON answers. Its endpoints: ``/mcp`` (bearer
token needed), ``/.well-known/*``, ``/register``, ``/authorize``, ``/token``,
``/revoke``, ``/login`` (password + TOTP) and ``/healthz``.
"""

from __future__ import annotations

import argparse
import functools
import logging
import time

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from garmin_mcp import db, settings, tools

log = logging.getLogger("garmin_mcp.server")
tool_log = logging.getLogger("garmin_mcp.tools")

INSTRUCTIONS = f"""\
Read-only access to the athlete's Garmin training data: activities (run, bike,
swim and more), daily wellness (HRV, resting HR, sleep, Body Battery, stress,
VO2max, weight) and the athlete profile (zones, threshold heart rate, FTP,
races). Start with get_athlete_profile for context; use list_activities to find
ids, then get_activity for details. Dates are YYYY-MM-DD, times are local
({settings.TIMEZONE}). Ranges are capped at 366 days per call. Day-to-day wellness
noise is large: judge 7-day trends."""

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                            openWorldHint=False)


def _logged(fn):
    """Log name, duration and size of every call, never arguments or content."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start = time.monotonic()
        try:
            out = fn(*args, **kwargs)
        except (tools.ToolInputError, db.NoDatabase) as e:
            tool_log.info("tool=%s refused", fn.__name__)
            raise ToolError(str(e)) from None  # this message goes to the model
        except Exception as e:
            tool_log.error("tool=%s error=%s", fn.__name__, type(e).__name__)
            raise ToolError("internal error while reading training data") from None
        tool_log.info("tool=%s ok chars=%d ms=%d", fn.__name__, len(out),
                      (time.monotonic() - start) * 1000)
        return out
    return wrapper


# The docstrings below are what the model reads.

def get_athlete_profile() -> str:
    """Athlete profile: max HR, running and cycling threshold heart rate (LTHR), FTP, HR and
    power zones, races and goals, latest weight and VO2max."""
    return tools.get_athlete_profile()


def list_activities(start: str, end: str | None = None, sport: str | None = None,
                    limit: int = 200) -> str:
    """One line per activity between start and end (YYYY-MM-DD, inclusive; end defaults to
    today): id, local time, sport, moving time, distance, pace/speed, avg HR, power with
    NP/IF/TSS for rides, TRIMP load and flags. sport: running|cycling|swimming|walking.
    Max 366 days, max 300 rows (most recent kept)."""
    return tools.list_activities(start, end, sport, limit)


def get_activity(activity_id: str) -> str:
    """Full detail for one activity (id from list_activities, or a Garmin activity id):
    summary, HR zones, TRIMP, derived metrics (bike: NP/IF/TSS/VI/EF, power zones,
    Pw:HR decoupling; run: cadence, running dynamics, Pa:HR decoupling), splits (run per
    km, outdoor bike per 5 km, indoor per 10 min, swim per 100 m with strokes) and the
    other legs of a multisport activity."""
    return tools.get_activity(activity_id)


def get_activity_samples(activity_id: str, from_sec: int | None = None,
                         to_sec: int | None = None, resolution: int | None = None) -> str:
    """Time series for one activity as CSV (t_s, hr, speed_kmh, power_w, cadence, alt_m,
    dist_m), averaged per resolution-second bucket. Default: whole activity downsampled to
    ~240 rows; with from_sec/to_sec and no resolution, a window up to 1200 s comes at full
    1 s resolution. Max 1200 rows per call."""
    return tools.get_activity_samples(activity_id, from_sec, to_sec, resolution)


def get_wellness(start: str, end: str | None = None, metrics: list[str] | None = None) -> str:
    """Daily Garmin wellness between start and end (YYYY-MM-DD) as CSV: resting_hr,
    hrv_last_night, hrv_weekly_avg, hrv_status, hrv_baseline_low/high, sleep durations
    and stages (h:mm), sleep_score, body_battery_high/low, stress_avg, vo2max_run/bike,
    training_readiness, readiness_level, weight_kg, body_fat_pct. Optionally pass a subset
    in metrics. Max 366 days."""
    return tools.get_wellness(start, end, metrics)


def get_training_summary(start: str, end: str | None = None, granularity: str = "week") -> str:
    """Volume and load per day|week|month between start and end: per sport sessions, moving
    time, distance (and TSS for rides with power), total TRIMP and CTL/ATL/TSB
    (fitness/fatigue/form, TRIMP-based) at the end of each period.
    Max 366 days (120 for day granularity)."""
    return tools.get_training_summary(start, end, granularity)


def get_strength_sessions(start: str, end: str | None = None) -> str:
    """Strength sessions between start and end (YYYY-MM-DD): time, heart rate and calories as
    recorded on the watch. If the database holds a strength log, the sets per exercise
    (reps x kg, time or distance, RPE) instead. Max 366 days."""
    return tools.get_strength_sessions(start, end)


TOOLS = [get_athlete_profile, list_activities, get_activity, get_activity_samples,
         get_wellness, get_training_summary, get_strength_sessions]


def create_server(**kwargs) -> MCPServer:
    server = MCPServer("garmin-mcp", title="Garmin training data", instructions=INSTRUCTIONS,
                       version="1.0.0", **kwargs)
    for fn in TOOLS:
        server.tool(annotations=READ_ONLY)(_logged(fn))
    return server


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m garmin_mcp.server")
    p.add_argument("--stdio", action="store_true", help="talk over stdin/stdout instead of HTTP")
    args = p.parse_args()
    # Logging goes to stderr: in stdio mode stdout belongs to the protocol.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.stdio:
        create_server().run("stdio")
        return
    import uvicorn

    from garmin_mcp.http_app import build_app

    log.info("listening on %s:%d, url %s/mcp", settings.HOST, settings.PORT, settings.PUBLIC_URL)
    uvicorn.run(build_app(), host=settings.HOST, port=settings.PORT, proxy_headers=False,
                server_header=False, log_level="warning")


if __name__ == "__main__":
    main()
