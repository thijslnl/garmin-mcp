"""Garmin Connect -> database.

    python -m garmin_mcp.sync login                 # once; asks for an MFA code if needed
    python -m garmin_mcp.sync sync                  # what is new; run this from cron
    python -m garmin_mcp.sync sync --since 2026-01-01   # backfill
    python -m garmin_mcp.sync import FILE_OR_FOLDER...  # .fit or .zip exports
    python -m garmin_mcp.sync recompute             # after changing thresholds
    python -m garmin_mcp.sync status

Uses the unofficial Garmin Connect API (python-garminconnect). Garmin has no
documented limits for it, so this goes slowly: one call per second, waiting
longer on errors, and stopping when Garmin keeps answering 429.

Exit codes: 0 ok, 1 partly failed, 2 login needed, 3 a sync is already running,
4 rate limited, 5 error. Logs hold counts and error types, never health values
or login details.
"""

from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from garmin_mcp import settings, store
from garmin_mcp.config import Config, load_config
from garmin_mcp.fit import Activity, fit_files, parse_fit

log = logging.getLogger("garmin_mcp.sync")

EXIT_OK, EXIT_PARTIAL, EXIT_AUTH, EXIT_BUSY, EXIT_RATE, EXIT_FAIL = range(6)

REFRESH_DAYS = 2            # Garmin still updates the last days, so always fetch those again
OVERLAP_START_S = 180       # same sport and started this close together, or
OVERLAP_FRACTION = 0.5      # overlapping this much: one workout recorded twice
BIKE_COMPUTER_PREFIXES = ("edge",)  # how product names of bike computers start in FIT files


class SyncError(Exception):
    pass


class AuthError(SyncError):
    pass


class RateLimitError(SyncError):
    pass


class Busy(SyncError):
    pass


STOP = (AuthError, RateLimitError)  # these end the run; other errors skip one item


def safe_message(e: BaseException, limit: int = 200) -> str:
    """Error text without email addresses or tokens."""
    msg = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<email>", f"{type(e).__name__}: {e}")
    msg = re.sub(r"(?i)(token|ticket|password|secret|cookie)[\"'=: ]+\S+", r"\1=<redacted>", msg)
    return msg[:limit]


# -------------------------------------------------------------------- login --

def has_tokens() -> bool:
    return settings.TOKEN_DIR.is_dir() and any(settings.TOKEN_DIR.iterdir())


def token_client():
    from garminconnect import Garmin

    if not has_tokens():
        raise AuthError("not logged in; run: python -m garmin_mcp.sync login")
    try:
        client = Garmin()
        client.login(str(settings.TOKEN_DIR))
        return client
    except Exception as e:
        if _kind(e) in ("rate", "transient"):
            raise
        raise AuthError(f"stored tokens no longer work, log in again ({safe_message(e)})") from e


def cmd_login(args) -> int:
    from garminconnect import Garmin

    if has_tokens() and not args.force:
        try:
            token_client()
            print("Already logged in. Use --force to log in again.")
            return EXIT_OK
        except Exception:
            print("The stored tokens no longer work; logging in again.")
    email = os.getenv("GARMIN_EMAIL") or input("Garmin email: ").strip()
    password = os.getenv("GARMIN_PASSWORD") or getpass.getpass("Garmin password: ")
    try:
        client = Garmin(email=email, password=password, return_on_mfa=True)
        status, state = client.login()
        if status == "needs_mfa":
            client.resume_login(state, input("MFA code from Garmin: ").strip())
        settings.TOKEN_DIR.mkdir(parents=True, exist_ok=True)
        settings.TOKEN_DIR.chmod(0o700)
        # The token object is called "client" since garminconnect 0.3.
        client.client.dump(str(settings.TOKEN_DIR))
    except Exception as e:
        print(f"Login failed: {safe_message(e)}")
        return EXIT_AUTH
    print("Logged in. The sync uses the stored tokens from now on, without the password.")
    return EXIT_OK


# --------------------------------------------------------------- throttling --

def _kind(e: BaseException) -> str:
    name, text = type(e).__name__, str(e)
    if "TooManyRequests" in name or re.search(r"\b429\b", text):
        return "rate"
    if "Authentication" in name or re.search(r"\b401\b", text):
        return "auth"
    if "ConnectionError" in name or isinstance(e, OSError) or re.search(r"\b5\d\d\b", text):
        return "transient"
    return "other"


class Throttled:
    """Wraps a Garmin client: a pause before every call, waiting on errors."""

    def __init__(self, client, pause: float = 1.0, waits=(30, 90, 240), sleep=time.sleep):
        self._client, self._pause, self._waits, self._sleep = client, pause, waits, sleep
        self._last = 0.0
        self.calls = 0

    def __getattr__(self, name):
        method = getattr(self._client, name)

        def call(*args, **kwargs):
            for wait in (*self._waits, None):
                self._sleep(max(0.0, self._pause - (time.monotonic() - self._last)))
                self._last = time.monotonic()
                self.calls += 1
                try:
                    return method(*args, **kwargs)
                except Exception as e:
                    kind = _kind(e)
                    if kind == "auth":
                        raise AuthError(f"Garmin refused the session ({name}); log in again") from e
                    if kind in ("rate", "transient") and wait is not None:
                        log.warning("%s error in %s, waiting %d s", kind, name, wait)
                        self._sleep(wait)
                        continue
                    if kind == "rate":
                        raise RateLimitError(f"Garmin keeps answering 429 ({name})") from e
                    raise
        return call


@contextmanager
def sync_lock():
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(settings.DATA_DIR / ".sync.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise Busy("a sync is already running") from e
        yield


# --------------------------------------------------------------- activities --

def device_rank(device: str | None) -> int:
    """Which recording wins when a workout was recorded twice: a bike computer,
    then an indoor app, then a watch. Device is "manufacturer:product"."""
    manufacturer, _, product = (device or "").lower().partition(":")
    if product.startswith(BIKE_COMPUTER_PREFIXES):
        return 3
    return 2 if manufacturer not in ("", "garmin", "development") else 1


def find_overlap(conn: sqlite3.Connection, act: Activity) -> tuple[str, str | None] | None:
    """(key, device) of a stored activity that is the same workout, or None."""
    if act.sport == "transition":
        return None
    start = act.start_time.tz_localize("UTC") if act.start_time.tzinfo is None else act.start_time
    length = float(act.summary.get("total_elapsed_time") or act.summary.get("total_timer_time") or 0)
    day = pd.Timedelta(days=1)
    best = None
    for key, other, seconds, device in conn.execute(
            "SELECT a.activity_key, a.start_time, "
            # Elapsed time, so a swim with a lot of rest still overlaps.
            "COALESCE(json_extract(a.summary_json, '$.total_elapsed_time'), a.duration_s, 0), s.device "
            "FROM activities a LEFT JOIN garmin_seen s ON s.garmin_id = a.garmin_activity_id "
            "WHERE a.deleted_at IS NULL AND a.sport = ? AND a.start_time BETWEEN ? AND ?",
            (act.sport, (start - day).isoformat(), (start + day).isoformat())):
        other = pd.Timestamp(other)
        other = other.tz_localize("UTC") if other.tzinfo is None else other
        end = min(start + pd.Timedelta(seconds=length), other + pd.Timedelta(seconds=float(seconds)))
        shared = (end - max(start, other)).total_seconds() / max(1.0, min(length, float(seconds)))
        close = abs((other - start).total_seconds()) <= OVERLAP_START_S
        if (close or shared >= OVERLAP_FRACTION) and (best is None or shared > best[0]):
            best = (shared, key, device)
    return best[1:] if best else None


def import_fit(conn: sqlite3.Connection, config: Config, data: bytes,
               garmin_id: str | None = None, name: str | None = None) -> dict:
    """Store every new activity in one FIT file. Returns counts and the device."""
    result = {"new": 0, "duplicates": 0, "replaced": 0, "device": None}
    for act in parse_fit(data):
        device = f"{act.manufacturer or ''}:{act.product or ''}"
        result["device"] = device
        if store.exists(conn, act.key):
            result["duplicates"] += 1
            continue
        same = find_overlap(conn, act)
        if same and device_rank(device) <= device_rank(same[1]):
            result["duplicates"] += 1
            continue
        store.save_activity(conn, act, config, garmin_id, name)
        result["new"] += 1
        if same:
            with conn:
                conn.execute("UPDATE activities SET deleted_at = ? WHERE activity_key = ?",
                             (store.now(), same[0]))
            result["replaced"] += 1
    return result


def _import_seen(conn, config, garmin_id: str, data: bytes, name: str | None, counts: dict) -> None:
    result = {"new": 0, "duplicates": 0, "replaced": 0, "device": None}
    for fit in fit_files(data):
        one = import_fit(conn, config, fit, garmin_id, name)
        for k in ("new", "duplicates", "replaced"):
            result[k] += one[k]
        result["device"] = one["device"] or result["device"]
    status = ("replaced" if result["replaced"] else "imported" if result["new"]
              else "duplicate" if result["duplicates"] else "empty")
    store.set_seen(conn, garmin_id, status, result["device"])
    for k in ("new", "duplicates", "replaced"):
        counts[k] += result[k]


def sync_activities(client, conn: sqlite3.Connection, config: Config, days: int = 14,
                    since: date | None = None) -> dict:
    from garminconnect import Garmin

    today = date.today()
    start = since or today - timedelta(days=days)
    last = store.last_success(conn, "activities")
    if not since and last:  # after a longer break, start where the last sync ended
        start = min(start, last.date() - timedelta(days=1))
    known = {r[0] for r in conn.execute("SELECT garmin_id FROM garmin_seen WHERE status != 'error'")}

    counts = {"new": 0, "known": 0, "duplicates": 0, "replaced": 0, "manual": 0, "errors": 0}
    # Oldest first, so that after an interrupted run the next one continues.
    listed = client.get_activities_by_date(start.isoformat(), today.isoformat()) or []
    for meta in sorted(listed, key=lambda m: str(m.get("startTimeGMT") or "")):
        garmin_id = str(meta.get("activityId") or "")
        if not garmin_id:
            continue
        if garmin_id in known:
            counts["known"] += 1
            continue
        if meta.get("manualActivity"):
            store.set_seen(conn, garmin_id, "manual", detail="typed in by hand, no recording")
            counts["manual"] += 1
            continue
        try:
            data = client.download_activity(
                garmin_id, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL)
            _import_seen(conn, config, garmin_id, data,
                         str(meta.get("activityName") or "").strip() or None, counts)
        except STOP:
            raise
        except Exception as e:
            log.warning("activity failed: %s", safe_message(e))
            store.set_seen(conn, garmin_id, "error", detail=safe_message(e))
            counts["errors"] += 1
    return counts


# ----------------------------------------------------------------- wellness --

def _get(d, *path):
    """Nested lookup that survives missing keys and changing answer shapes."""
    for key in path:
        try:
            d = d[key]
        except (KeyError, IndexError, TypeError):
            return None
    return d


def _day_stats(client, day: str) -> dict:
    s = client.get_stats(day)
    out = {"resting_hr": _get(s, "restingHeartRate"), "stress_avg": _get(s, "averageStressLevel"),
           "body_battery_high": _get(s, "bodyBatteryHighestValue"),
           "body_battery_low": _get(s, "bodyBatteryLowestValue")}
    if out["resting_hr"] is None:
        out["resting_hr"] = _get(client.get_rhr_day(day), "allMetrics", "metricsMap",
                                 "WELLNESS_RESTING_HEART_RATE", 0, "value")
    return out


def _day_hrv(client, day: str) -> dict:
    s = _get(client.get_hrv_data(day), "hrvSummary")
    return {"hrv_last_night": _get(s, "lastNightAvg"), "hrv_weekly_avg": _get(s, "weeklyAvg"),
            "hrv_status": _get(s, "status"),
            "hrv_baseline_low": _get(s, "baseline", "balancedLow"),
            "hrv_baseline_high": _get(s, "baseline", "balancedUpper")}


def _day_sleep(client, day: str) -> dict:
    s = _get(client.get_sleep_data(day), "dailySleepDTO")
    return {"sleep_s": _get(s, "sleepTimeSeconds"), "deep_s": _get(s, "deepSleepSeconds"),
            "light_s": _get(s, "lightSleepSeconds"), "rem_s": _get(s, "remSleepSeconds"),
            "awake_s": _get(s, "awakeSleepSeconds"),
            "sleep_score": _get(s, "sleepScores", "overall", "value")}


def _day_readiness(client, day: str) -> dict:
    r = client.get_training_readiness(day)
    return {"training_readiness": _get(r, 0, "score"), "readiness_level": _get(r, 0, "level")}


def _day_vo2max(client, day: str) -> dict:
    m = client.get_max_metrics(day)
    m = _get(m, 0) if isinstance(m, list) else m
    return {f"vo2max_{ours}": _get(m, theirs, "vo2MaxPreciseValue") or _get(m, theirs, "vo2MaxValue")
            for ours, theirs in (("run", "generic"), ("bike", "cycling"))}


def _weights(client, start: date, end: date) -> dict[date, dict]:
    """Weight per day, in grams at Garmin; the last measurement of a day counts."""
    out = {}
    listed = _get(client.get_body_composition(start.isoformat(), end.isoformat()), "dateWeightList")
    for m in sorted(listed or [], key=lambda m: m.get("timestampGMT") or m.get("date") or 0):
        if m.get("weight") and m.get("calendarDate"):
            out[date.fromisoformat(m["calendarDate"])] = {
                "weight_kg": round(float(m["weight"]) / 1000, 2), "body_fat_pct": m.get("bodyFat")}
    return out


def sync_wellness(client, conn: sqlite3.Connection, days: int = 7, since: date | None = None) -> dict:
    """Days that already have resting heart rate and HRV are skipped, except the
    last :data:`REFRESH_DAYS`. Each part of a day may fail on its own."""
    today = date.today()
    if since:
        days = max(1, (today - since).days + 1)
    counts = {"days": days, "fetched": 0, "changed": 0, "errors": 0}

    def attempt(fn, *args):
        try:
            return fn(client, *args)
        except STOP:
            raise
        except Exception as e:
            log.warning("%s failed: %s", fn.__name__.strip("_"), safe_message(e))
            counts["errors"] += 1
            return {}

    for back in range(days):
        day = today - timedelta(days=back)
        if back >= REFRESH_DAYS and store.wellness_complete(conn, day):
            continue
        values = {}
        for part in (_day_stats, _day_hrv, _day_sleep, _day_readiness, _day_vo2max):
            values |= attempt(part, day.isoformat())
        counts["fetched"] += 1
        counts["changed"] += store.upsert_wellness(conn, day, values)
    for day, values in attempt(_weights, today - timedelta(days=days - 1), today).items():
        counts["changed"] += store.upsert_wellness(conn, day, values)
    return counts


# ----------------------------------------------------------------- commands --

def _run(conn, data_type: str, fn, *args, **kwargs) -> dict:
    """Run one part of the sync and record how it went."""
    store.set_status(conn, data_type, last_attempt=store.now())
    try:
        counts = fn(*args, **kwargs)
    except Exception as e:
        store.set_status(conn, data_type, last_error=safe_message(e), last_error_at=store.now())
        raise
    store.set_status(conn, data_type, last_success=store.now(), last_result=json.dumps(counts))
    log.info("%s: %s", data_type, " ".join(f"{k}={v}" for k, v in counts.items()))
    return counts


def cmd_sync(args) -> int:
    config = load_config()
    errors = 0
    try:
        with sync_lock():
            conn = store.connect()
            client = Throttled(token_client(), pause=args.pause)
            if args.only != "wellness":
                errors += _run(conn, "activities", sync_activities, client, conn, config,
                               days=args.days, since=args.since)["errors"]
            last = store.last_success(conn, "wellness")
            due = (args.since or args.only == "wellness" or last is None
                   or datetime.now() - last >= timedelta(minutes=args.wellness_every))
            if args.only != "activities" and due:
                errors += _run(conn, "wellness", sync_wellness, client, conn,
                               since=args.since)["errors"]
            log.info("done, %d Garmin calls", client.calls)
    except Busy as e:
        log.info("%s", e)
        return EXIT_BUSY
    except AuthError as e:
        log.error("login needed: %s", e)
        return EXIT_AUTH
    except Exception as e:
        log.error("sync failed: %s", safe_message(e))
        return EXIT_RATE if _kind(e) == "rate" or isinstance(e, RateLimitError) else EXIT_FAIL
    return EXIT_PARTIAL if errors else EXIT_OK


def cmd_import(args) -> int:
    files = []
    for p in map(Path, args.paths):
        files += sorted(f for f in p.rglob("*") if f.suffix.lower() in (".fit", ".zip")) if p.is_dir() else [p]
    config, errors = load_config(), 0
    counts = {"new": 0, "duplicates": 0, "replaced": 0}
    with sync_lock():
        conn = store.connect()
        for f in files:
            # Garmin names its exports after the activity id.
            found = re.search(r"\d{6,}", f.name)
            try:
                if found:
                    _import_seen(conn, config, found.group(), f.read_bytes(), None, counts)
                else:
                    for fit in fit_files(f.read_bytes()):
                        one = import_fit(conn, config, fit)
                        for k in counts:
                            counts[k] += one[k]
            except Exception as e:
                errors += 1
                print(f"{f.name}: {safe_message(e)}")
    print(f"{len(files)} files: " + ", ".join(f"{v} {k}" for k, v in counts.items())
          + f", {errors} failed")
    return EXIT_PARTIAL if errors else EXIT_OK


def cmd_recompute(args) -> int:
    with sync_lock():
        print(f"{store.recompute_zones(store.connect(), load_config())} activities recalculated")
    return EXIT_OK


def cmd_status(args) -> int:
    conn = store.connect()
    print(f"Garmin tokens: {'stored' if has_tokens() else 'none, log in first'}")
    for table in ("activities", "wellness"):
        where = " WHERE deleted_at IS NULL" if table == "activities" else ""
        print(f"{table}: {conn.execute(f'SELECT count(*) FROM {table}{where}').fetchone()[0]} stored")
    cur = conn.execute("SELECT * FROM sync_status ORDER BY data_type")
    for row in cur.fetchall():
        print(f"\n[{row[0]}]")
        for col, value in zip([d[0] for d in cur.description][1:], row[1:]):
            print(f"  {col:14}{value or '-'}")
    failed = conn.execute("SELECT garmin_id, status, attempts, detail FROM garmin_seen "
                          "WHERE status IN ('error', 'failed') ORDER BY last_seen DESC LIMIT 15").fetchall()
    if failed:
        print("\nnot imported:")
        for row in failed:
            print("  " + " | ".join(str(v) for v in row))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m garmin_mcp.sync")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("login", help="log in to Garmin once")
    s.add_argument("--force", action="store_true", help="also when the stored tokens still work")
    s.set_defaults(func=cmd_login)
    s = sub.add_parser("sync", help="fetch what is new")
    s.add_argument("--since", type=date.fromisoformat, metavar="YYYY-MM-DD", help="backfill from this day")
    s.add_argument("--only", choices=["activities", "wellness"])
    s.add_argument("--days", type=int, default=14, help="how far back to look for activities (14)")
    s.add_argument("--wellness-every", type=int, default=120, metavar="MIN",
                   help="fetch wellness at most this often (120)")
    s.add_argument("--pause", type=float, default=1.0, help="seconds between Garmin calls (1)")
    s.set_defaults(func=cmd_sync)
    s = sub.add_parser("import", help="import .fit or .zip files")
    s.add_argument("paths", nargs="+")
    s.set_defaults(func=cmd_import)
    sub.add_parser("recompute", help="recalculate zones after changing thresholds"
                   ).set_defaults(func=cmd_recompute)
    sub.add_parser("status", help="last runs and errors").set_defaults(func=cmd_status)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    for name in ("garminconnect", "urllib3", "httpx", "curl_cffi"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        return args.func(args)
    except Busy as e:
        print(e)
        return EXIT_BUSY


if __name__ == "__main__":
    sys.exit(main())
