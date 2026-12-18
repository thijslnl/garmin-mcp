"""The SQLite database: schema and writing. Only the sync uses this module;
the MCP server reads through :mod:`garmin_mcp.db`."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from garmin_mcp import metrics, settings
from garmin_mcp.config import Config
from garmin_mcp.fit import Activity

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    activity_key TEXT PRIMARY KEY,
    sport TEXT NOT NULL, sub_sport TEXT, start_time TEXT NOT NULL,
    activity_name TEXT, garmin_activity_id TEXT,
    duration_s REAL, active_s REAL, distance_m REAL,
    avg_hr INTEGER, max_hr INTEGER, avg_speed_ms REAL, avg_cadence REAL,
    total_ascent REAL, calories REAL,
    pool_length REAL, num_lengths INTEGER, total_strokes INTEGER,
    z1_s INTEGER, z2_s INTEGER, z3_s INTEGER, z4_s INTEGER, z5_s INTEGER,
    is_indoor INTEGER, power_source TEXT,
    avg_power REAL, np_power REAL, avg_cadence_excl0 REAL, max_cadence REAL, ef_watt REAL,
    p1_s INTEGER, p2_s INTEGER, p3_s INTEGER, p4_s INTEGER, p5_s INTEGER, p6_s INTEGER,
    summary_json TEXT, imported_at TEXT,
    deleted_at TEXT          -- set when a better recording replaced this one
);
CREATE INDEX IF NOT EXISTS idx_activities_start ON activities(start_time);
CREATE INDEX IF NOT EXISTS idx_activities_garmin ON activities(garmin_activity_id);
CREATE TABLE IF NOT EXISTS records (
    activity_key TEXT NOT NULL REFERENCES activities(activity_key),
    timestamp TEXT NOT NULL, heart_rate INTEGER, speed_ms REAL, distance_m REAL,
    cadence REAL, power REAL, altitude_m REAL
);
CREATE INDEX IF NOT EXISTS idx_records_key ON records(activity_key);
CREATE TABLE IF NOT EXISTS lengths (
    activity_key TEXT NOT NULL REFERENCES activities(activity_key),
    timestamp TEXT, start_time TEXT, total_timer_time REAL, total_strokes INTEGER,
    swim_stroke TEXT
);
CREATE INDEX IF NOT EXISTS idx_lengths_key ON lengths(activity_key);
CREATE TABLE IF NOT EXISTS wellness (
    day TEXT PRIMARY KEY,
    resting_hr INTEGER,
    hrv_last_night REAL, hrv_weekly_avg REAL, hrv_status TEXT,
    hrv_baseline_low REAL, hrv_baseline_high REAL,
    sleep_s REAL, deep_s REAL, light_s REAL, rem_s REAL, awake_s REAL, sleep_score INTEGER,
    body_battery_high INTEGER, body_battery_low INTEGER, stress_avg INTEGER,
    vo2max_run REAL, vo2max_bike REAL,
    training_readiness INTEGER, readiness_level TEXT,
    weight_kg REAL, body_fat_pct REAL,
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS sync_status (
    data_type TEXT PRIMARY KEY,
    last_attempt TEXT, last_success TEXT, last_result TEXT,
    last_error TEXT, last_error_at TEXT
);
-- Every Garmin id ever handled, so nothing is downloaded twice.
CREATE TABLE IF NOT EXISTS garmin_seen (
    garmin_id TEXT PRIMARY KEY,
    device TEXT,
    status TEXT NOT NULL,    -- imported / duplicate / replaced / manual / empty / error / failed
    detail TEXT,
    attempts INTEGER DEFAULT 0,
    last_seen TEXT
);
"""

WELLNESS_COLS = [
    "resting_hr", "hrv_last_night", "hrv_weekly_avg", "hrv_status",
    "hrv_baseline_low", "hrv_baseline_high", "sleep_s", "deep_s", "light_s",
    "rem_s", "awake_s", "sleep_score", "body_battery_high", "body_battery_low",
    "stress_avg", "vo2max_run", "vo2max_bike", "training_readiness",
    "readiness_level", "weight_kg", "body_fat_pct",
]
RECORD_COLS = ["heart_rate", "speed_ms", "distance_m", "cadence", "power", "altitude_m"]
LENGTH_COLS = ["timestamp", "start_time", "total_timer_time", "total_strokes", "swim_stroke"]


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    path = path or settings.DB_PATH
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.executescript(SCHEMA)
    return conn


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------- activities --

def exists(conn: sqlite3.Connection, key: str) -> bool:
    return conn.execute("SELECT 1 FROM activities WHERE activity_key = ?", (key,)).fetchone() is not None


def _power_source(devices: list[dict], indoor: bool) -> str:
    kind = "trainer" if indoor else "power meter"
    for d in devices:
        if str(d.get("antplus_device_type") or d.get("device_type") or "") in ("bike_power", "11"):
            if d.get("manufacturer"):
                return f"{kind} ({str(d['manufacturer']).lower()})"
    return kind


def _power_columns(act: Activity, ftp: float | None) -> dict:
    """Only for rides: estimated running power stays in summary_json."""
    r, s = act.records, act.summary
    if act.sport != "cycling" or r.empty or "power" not in r or not r["power"].notna().any():
        return {}
    np_w = metrics.normalized_power(r) or s.get("normalized_power")
    avg = s.get("avg_power")
    hr = s.get("avg_heart_rate")
    cad = r["cadence"].dropna().astype(float) if "cadence" in r else pd.Series(dtype=float)
    out = {
        "avg_power": avg if avg is not None else float(r["power"].dropna().mean()),
        "np_power": np_w, "power_source": _power_source(act.devices, act.indoor),
        "avg_cadence_excl0": float(cad[cad > 0].mean()) if (cad > 0).any() else None,
        "max_cadence": float(cad.max()) if len(cad) else s.get("max_cadence"),
        "ef_watt": float(np_w) / float(hr) if np_w and hr else None,
    }
    if ftp:
        out |= {f"p{i}_s": v for i, v in enumerate(metrics.time_in_power_zones(r, ftp), 1)}
    return out


def save_activity(conn: sqlite3.Connection, act: Activity, config: Config,
                  garmin_id: str | None = None, name: str | None = None) -> None:
    """Insert one new activity with its samples, in one transaction."""
    s = act.summary
    active = metrics.active_seconds(act.sport, s.get("total_timer_time"), act.records, act.lengths)
    dist = s.get("total_distance")
    row = {
        "activity_key": act.key, "sport": act.sport, "sub_sport": act.sub_sport,
        "start_time": act.start_time.isoformat(), "activity_name": name,
        "garmin_activity_id": garmin_id,
        "duration_s": s.get("total_timer_time"), "active_s": active, "distance_m": dist,
        "avg_hr": s.get("avg_heart_rate"), "max_hr": s.get("max_heart_rate"),
        "avg_speed_ms": dist / active if dist and active
        else s.get("enhanced_avg_speed") or s.get("avg_speed"),
        "avg_cadence": s.get("avg_running_cadence") or s.get("avg_cadence"),
        "total_ascent": s.get("total_ascent"), "calories": s.get("total_calories"),
        "pool_length": s.get("pool_length"),
        "num_lengths": s.get("num_active_lengths") or s.get("num_lengths"),
        "total_strokes": s.get("total_strokes"), "is_indoor": int(act.indoor),
        "summary_json": json.dumps(s, default=str), "imported_at": now(),
    }
    zones = metrics.time_in_hr_zones(act.records, config.hr_bounds(act.sport))
    row |= {f"z{i}_s": v for i, v in enumerate(zones, 1)}
    row |= _power_columns(act, config.ftp)
    with conn:
        conn.execute(f"INSERT INTO activities ({','.join(row)}) "
                     f"VALUES ({','.join('?' * len(row))})", list(row.values()))
        _insert_frame(conn, "records", act.key, act.records, ["timestamp", *RECORD_COLS])
        _insert_frame(conn, "lengths", act.key, act.lengths, LENGTH_COLS)


def _insert_frame(conn, table: str, key: str, df: pd.DataFrame, cols: list[str]) -> None:
    if df.empty:
        return
    d = df.reindex(columns=cols).astype(object)
    d = d.where(d.notna(), None)
    for c in ("timestamp", "start_time", "swim_stroke"):
        if c in d:
            d[c] = d[c].map(lambda v: None if v is None else str(v))
    conn.executemany(f"INSERT INTO {table} (activity_key,{','.join(cols)}) "
                     f"VALUES ({','.join('?' * (len(cols) + 1))})",
                     ([key, *r] for r in d.itertuples(index=False, name=None)))


def recompute_zones(conn: sqlite3.Connection, config: Config) -> int:
    """Recalculate all zone times after a threshold changed in config.yaml."""
    rows = conn.execute("SELECT activity_key, sport FROM activities").fetchall()
    with conn:
        for key, sport in rows:
            df = pd.read_sql_query("SELECT timestamp, heart_rate, power FROM records "
                                   "WHERE activity_key = ?", conn, params=(key,))
            df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, format="ISO8601")
            values = metrics.time_in_hr_zones(df, config.hr_bounds(sport))
            has_power = sport == "cycling" and df["power"].notna().any()
            values += (metrics.time_in_power_zones(df, config.ftp)
                       if has_power and config.ftp else [None] * 6)
            cols = [f"z{i}_s" for i in range(1, 6)] + [f"p{i}_s" for i in range(1, 7)]
            conn.execute(f"UPDATE activities SET {', '.join(c + ' = ?' for c in cols)} "
                         "WHERE activity_key = ?", [*values, key])
    return len(rows)


# ----------------------------------------------------------------- wellness --

def upsert_wellness(conn: sqlite3.Connection, day: date, values: dict) -> bool:
    """Store one day. Missing values never erase stored ones, so a partly failed
    sync loses nothing. Returns False if nothing changed."""
    values = {k: v for k, v in values.items() if v is not None}
    if not values:
        return False
    cur = conn.execute(f"SELECT {','.join(values)} FROM wellness WHERE day = ?", (day.isoformat(),))
    old = cur.fetchone()
    if old is not None and list(old) == list(values.values()):
        return False
    cols = ["day", *values, "synced_at"]
    with conn:
        conn.execute(f"INSERT INTO wellness ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
                     "ON CONFLICT(day) DO UPDATE SET "
                     + ", ".join(f"{c} = excluded.{c}" for c in cols[1:]),
                     [day.isoformat(), *values.values(), now()])
    return True


def wellness_complete(conn: sqlite3.Connection, day: date) -> bool:
    return conn.execute("SELECT 1 FROM wellness WHERE day = ? AND resting_hr IS NOT NULL "
                        "AND hrv_last_night IS NOT NULL", (day.isoformat(),)).fetchone() is not None


# ------------------------------------------------------------- bookkeeping --

def set_status(conn: sqlite3.Connection, data_type: str, **values) -> None:
    cols = ["data_type", *values]
    with conn:
        conn.execute(f"INSERT INTO sync_status ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
                     "ON CONFLICT(data_type) DO UPDATE SET "
                     + ", ".join(f"{c} = excluded.{c}" for c in values),
                     [data_type, *values.values()])


def last_success(conn: sqlite3.Connection, data_type: str) -> datetime | None:
    row = conn.execute("SELECT last_success FROM sync_status WHERE data_type = ?",
                       (data_type,)).fetchone()
    return datetime.fromisoformat(row[0]) if row and row[0] else None


def set_seen(conn: sqlite3.Connection, garmin_id: str, status: str, device: str | None = None,
             detail: str | None = None, max_attempts: int = 3) -> None:
    """Remember how a Garmin id ended. After ``max_attempts`` errors it is given up."""
    with conn:
        conn.execute(
            "INSERT INTO garmin_seen (garmin_id, device, status, detail, attempts, last_seen) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(garmin_id) DO UPDATE SET status = excluded.status, "
            "device = COALESCE(excluded.device, device), detail = excluded.detail, "
            "attempts = attempts + excluded.attempts, last_seen = excluded.last_seen",
            (garmin_id, device, status, detail, int(status == "error"), now()))
        conn.execute("UPDATE garmin_seen SET status = 'failed' WHERE garmin_id = ? "
                     "AND status = 'error' AND attempts >= ?", (garmin_id, max_attempts))
