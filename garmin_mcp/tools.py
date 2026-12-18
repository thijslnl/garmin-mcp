"""What the MCP tools return: compact text, one line per activity or day.

Everything is read-only. Every function checks its input and limits the date
range and the number of rows; :class:`ToolInputError` goes back to the model.

Besides the tables of this project, a few optional ones are read when they
exist (strength sets, notes, weather). The triathlon-coach app writes those, and
its database can be used here as it is.
"""

from __future__ import annotations

import json
import math
import re
from datetime import date, timedelta

import numpy as np
import pandas as pd

from garmin_mcp import db, metrics, settings
from garmin_mcp.config import Config, load_config
from garmin_mcp.metrics import bike_load, missing, moving_time
from garmin_mcp.store import WELLNESS_COLS

MAX_RANGE_DAYS = 366
MAX_SUMMARY_DAYS = 120  # with one line per day
MAX_LIST_ROWS = 300
MAX_SAMPLE_ROWS = 1200
DEFAULT_SAMPLE_ROWS = 240
MAX_SPLITS = 60
SLEEP_DURATIONS = {"sleep_s", "deep_s", "light_s", "rem_s", "awake_s"}
ONE_DECIMAL = {"vo2max_run", "vo2max_bike", "weight_kg", "body_fat_pct"}

ACTIVITY_COLS = [
    "activity_key", "sport", "sub_sport", "start_time", "activity_name", "garmin_activity_id",
    "duration_s", "active_s", "distance_m", "avg_hr", "max_hr", "avg_cadence", "total_ascent",
    "calories", "pool_length", "z1_s", "z2_s", "z3_s", "z4_s", "z5_s", "is_indoor",
    "power_source", "avg_power", "np_power", "avg_cadence_excl0", "max_cadence", "ef_watt",
    "p1_s", "p2_s", "p3_s", "p4_s", "p5_s", "p6_s", "summary_json",
]
OPTIONAL_COLS = ["user_note", "training_label", "excluded_reason", "wind_speed",
                 "wind_direction", "wind_gusts", "temperature_c"]

SPORT_SHORT = {"running": "run", "cycling": "bike", "swimming": "swim", "walking": "walk"}
SUB_SHORT = {"virtual_activity": "virtual", "lap_swimming": "pool", "open_water": "openwater",
             "indoor_running": "treadmill", "generic": None}
SPORT_ALIAS = {"run": "running", "bike": "cycling", "ride": "cycling", "swim": "swimming",
               "walk": "walking"}


class ToolInputError(ValueError):
    """Invalid input; the message goes back to the model."""


# -------------------------------------------------------------------- input --

def parse_date(value: str, name: str) -> date:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError as e:
        raise ToolInputError(f"{name} must be YYYY-MM-DD, got {value!r}") from e


def parse_range(start: str, end: str | None, max_days: int = MAX_RANGE_DAYS) -> tuple[date, date]:
    s = parse_date(start, "start")
    e = parse_date(end, "end") if end else pd.Timestamp.now(settings.TIMEZONE).date()
    if e < s:
        raise ToolInputError("end is before start")
    if (e - s).days + 1 > max_days:
        raise ToolInputError(f"range too long: max {max_days} days per call")
    return s, e


def _utc_bounds(s: date, e: date) -> tuple[str, str]:
    """Local calendar days as UTC bounds for the start_time column."""
    return tuple(pd.Timestamp(d).tz_localize(settings.TIMEZONE).tz_convert("UTC").isoformat()
                 for d in (s, e + timedelta(days=1)))


def _sport(value: str | None) -> str | None:
    if not value:
        return None
    s = value.strip().lower()
    s = SPORT_ALIAS.get(s, s)
    if not re.fullmatch(r"[a-z_]{2,30}", s):
        raise ToolInputError("sport must be e.g. running, cycling, swimming, walking")
    return s


# --------------------------------------------------------------- formatting --

def local_time(ts) -> pd.Timestamp:
    ts = pd.Timestamp(ts)
    return (ts.tz_localize("UTC") if ts.tzinfo is None else ts).tz_convert(settings.TIMEZONE)


def num(x, decimals: int = 0) -> str:
    return "—" if missing(x) else f"{float(x):.{decimals}f}"


def hms(seconds) -> str:
    if missing(seconds):
        return "—"
    s = int(round(float(seconds)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def hm(seconds) -> str:
    if missing(seconds):
        return "—"
    m = int(round(float(seconds) / 60))
    return f"{m // 60}:{m % 60:02d}"


def _pace(speed_ms: float, metres: int, unit: str) -> str:
    s = round(metres / speed_ms)
    return f"{s // 60}:{s % 60:02d}/{unit}"


def speed_text(sport: str, dist, dur) -> str:
    """min/km on foot, min/100 m in the water, km/h for everything else."""
    if missing(dist) or missing(dur) or not dist or not dur:
        return "—"
    v = float(dist) / float(dur)
    if sport in ("running", "walking"):
        return _pace(v, 1000, "km")
    if sport == "swimming":
        return _pace(v, 100, "100m")
    return f"{v * 3.6:.1f} km/h"


def short_id(key: str) -> str:
    return key.replace("+00:00", "")


# ------------------------------------------------------------------ reading --

def _activities(conn, where: str, params=()) -> list[dict]:
    cols = ACTIVITY_COLS + [c for c in OPTIONAL_COLS if c in db.columns(conn, "activities")]
    rows = db.query(conn, f"SELECT {','.join(cols)} FROM activities "
                          f"WHERE deleted_at IS NULL AND {where} ORDER BY start_time", params)
    return [dict(zip(cols, r)) for r in rows]


def _find(conn, ident: str) -> dict:
    ident = (ident or "").strip()
    if len(ident) > 40 or not re.fullmatch(r"[0-9T:\-+Z ]+", ident):
        raise ToolInputError("id must be an activity id from list_activities "
                             "(e.g. 2026-05-12T18:00:00) or a Garmin activity id")
    if ident.isdigit():
        rows = _activities(conn, "garmin_activity_id = ? AND sport != 'transition'", (ident,))
    else:
        rows = _activities(conn, "activity_key LIKE ?",
                           (ident.replace("Z", "").replace(" ", "T") + "%",))
    if not rows:
        raise ToolInputError(f"no activity found for id {ident!r}")
    return rows[0]


def _records(conn, key: str) -> pd.DataFrame:
    cols = ["timestamp", "heart_rate", "speed_ms", "distance_m", "cadence", "power", "altitude_m"]
    df = pd.DataFrame(db.query(conn, f"SELECT {','.join(cols)} FROM records WHERE activity_key = ? "
                                     "ORDER BY timestamp", (key,)), columns=cols)
    if not df.empty:
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, format="ISO8601")
    return df


def _load(conn, config: Config) -> metrics.Load:
    row = db.query(conn, "SELECT AVG(resting_hr) FROM wellness WHERE resting_hr IS NOT NULL "
                         "AND day >= date('now', '-30 days')")
    return metrics.Load(config, row[0][0])


# =============================================================== the tools ==

def get_athlete_profile() -> str:
    c = load_config()
    out = ["# Athlete profile", f"max HR {c.max_hr or '—'} bpm",
           f"run LTHR {c.run_lthr} bpm" + (" (default, not set)" if c.run_lthr_is_default else ""),
           f"bike LTHR {c.bike_lthr} bpm" + (" (estimated from run LTHR)" if c.bike_lthr_is_estimated else ""),
           f"FTP {c.ftp:.0f} W" if c.ftp else "FTP unknown"]
    for sport in ("running", "cycling"):
        out.append(f"{sport} HR zone lower bounds Z2..Z5: {', '.join(map(str, c.hr_bounds(sport)))} bpm")
    if c.ftp:
        upper = ", ".join(f"{c.ftp * p:.0f}" for p in metrics.POWER_ZONE_UPPER_PCT)
        out.append(f"cycling power zone upper bounds P1..P5: {upper} W (P6 above)")
    out.append("swimming: no HR zones, wrist heart rate is unreliable under water")
    out += [f"{k.replace('_', ' ')}: {v}" for k, v in c.notes.items()]
    if c.races:
        out.append("\n## Races")
        out += [f"- {r.get('date') or '—'} {r.get('name')}: {r.get('distances') or '—'}, "
                f"goal: {r.get('goal') or '—'}, target: {r.get('target_time') or '—'}" for r in c.races]
    with db.readonly() as conn:
        w = db.query(conn, "SELECT day, weight_kg FROM wellness WHERE weight_kg IS NOT NULL "
                           "ORDER BY day DESC LIMIT 1")
        v = db.query(conn, "SELECT day, vo2max_run, vo2max_bike FROM wellness WHERE vo2max_run "
                           "IS NOT NULL OR vo2max_bike IS NOT NULL ORDER BY day DESC LIMIT 1")
    if w or v:
        out.append("")
    if w:
        out.append(f"latest weight {w[0][1]:.1f} kg ({w[0][0]})")
    if v:
        out.append(f"latest VO2max run {num(v[0][1], 1)} bike {num(v[0][2], 1)} ({v[0][0]})")
    return "\n".join(out)


def list_activities(start: str, end: str | None = None, sport: str | None = None,
                    limit: int = 200) -> str:
    s, e = parse_range(start, end)
    sport = _sport(sport)
    limit = max(1, min(int(limit or 200), MAX_LIST_ROWS))
    config = load_config()
    with db.readonly() as conn:
        rows = _activities(conn, "start_time >= ? AND start_time < ? AND sport "
                                 + ("= ?" if sport else "!= ?"),
                           (*_utc_bounds(s, e), sport or "transition"))
        load = _load(conn, config)
    if not rows:
        return f"No activities {s}..{e}" + (f" for {sport}" if sport else "") + "."
    truncated = len(rows) > limit
    rows = rows[-limit:]
    out = [f"{len(rows)} activities {s}..{e} (local time; id | when | sport | moving time | "
           "distance | pace/speed | avg HR | power/load | TRIMP | flags)"]
    if truncated:
        out.append(f"(truncated to the most recent {limit}; narrow the range for older ones)")
    for r in rows:
        sub = SUB_SHORT.get(r["sub_sport"], r["sub_sport"])
        power = "—"
        if not missing(r["np_power"]):
            power = f"{num(r['avg_power'])}W NP{num(r['np_power'])}"
            b = bike_load(r, config.ftp)
            if b:
                power += f" IF{b['IF']:.2f} TSS{b['TSS']:.0f}"
        flags = [x for x in (
            "indoor" if r["is_indoor"] else None, r.get("excluded_reason"),
            f"label:{r['training_label']}" if r.get("training_label") else None,
            "note" if r.get("user_note") else None) if x]
        out.append(" | ".join([
            short_id(r["activity_key"]), f"{local_time(r['start_time']):%a %d-%m %H:%M}",
            SPORT_SHORT.get(r["sport"], r["sport"]) + (f"/{sub}" if sub else ""),
            hms(moving_time(r)), f"{r['distance_m'] / 1000:.2f} km" if r["distance_m"] else "—",
            speed_text(r["sport"], r["distance_m"], moving_time(r)), f"HR{num(r['avg_hr'])}",
            power, f"{load.trimp(r):.0f}", ",".join(flags) or "-"]))
    return "\n".join(out)


def _mean(values: np.ndarray) -> float | None:
    values = values[~np.isnan(values)]
    return float(values.mean()) if values.size else None


def _distance_splits(df: pd.DataFrame, step_m: float, sport: str) -> list[str]:
    d = df.dropna(subset=["distance_m"])
    if d.empty or d["distance_m"].max() < step_m:
        return []
    # Distance can jump back a little (GPS noise); interpolation needs it rising.
    dist = np.maximum.accumulate(d["distance_m"].to_numpy(float))
    t = (d["timestamp"] - d["timestamp"].iloc[0]).dt.total_seconds().to_numpy(float)
    hr, power = d["heart_rate"].to_numpy(float), d["power"].to_numpy(float)
    marks = np.arange(step_m, dist[-1] + 1e-6, step_m)[:MAX_SPLITS]
    out, prev = [], 0.0
    for mark, at in zip(marks, np.interp(marks, dist, t)):
        part = (t > prev) & (t <= at)
        line = (f"{mark / 1000:g} km {hms(at - prev)} {speed_text(sport, step_m, at - prev)} "
                f"HR{num(_mean(hr[part]))}")
        watts = _mean(power[part])
        out.append(line + (f" {watts:.0f}W" if watts is not None else ""))
        prev = at
    rest = dist[-1] - marks[-1]
    if rest > step_m * 0.1 and len(marks) < MAX_SPLITS:
        out.append(f"+{rest / 1000:.2f} km {hms(t[-1] - prev)} {speed_text(sport, rest, t[-1] - prev)}")
    return out


def _time_splits(df: pd.DataFrame, step_s: int) -> list[str]:
    block = (df["timestamp"] - df["timestamp"].iloc[0]).dt.total_seconds() // step_s
    return [f"{int(b) * step_s // 60}-{(int(b) + 1) * step_s // 60} min HR{num(g['heart_rate'].mean())}"
            f" {num(g['power'].mean())}W cad{num(g['cadence'].mean())}"
            for b, g in list(df.groupby(block))[:MAX_SPLITS]]


def _swim_splits(conn, key: str, pool: float | None) -> list[str]:
    rows = db.query(conn, "SELECT total_timer_time, total_strokes, swim_stroke FROM lengths "
                          "WHERE activity_key = ? ORDER BY timestamp", (key,))
    if not rows or not pool:
        return []
    count: dict[str, int] = {}
    for _, _, stroke in rows:
        count[stroke or "?"] = count.get(stroke or "?", 0) + 1
    out = ["lengths per stroke: " + ", ".join(
        f"{k} {v}" for k, v in sorted(count.items(), key=lambda x: -x[1]))]
    per = max(1, round(100 / pool))
    for i in range(0, len(rows), per):
        if i // per >= MAX_SPLITS:
            out.append("(truncated)")
            break
        block = rows[i:i + per]
        secs, dist = sum(r[0] or 0 for r in block), len(block) * pool
        out.append(f"{i // per + 1}: {dist:.0f}m {hms(secs)} {speed_text('swimming', dist, secs)} "
                   f"strokes{sum(r[1] or 0 for r in block)}")
    return out


def _bike_lines(r: dict, df: pd.DataFrame, config: Config) -> list[str]:
    out = []
    if not missing(r["np_power"]):
        line = f"power avg {num(r['avg_power'])} W NP {num(r['np_power'])} W"
        b = bike_load(r, config.ftp)
        if b:
            line += f" | IF {b['IF']:.2f} TSS {b['TSS']:.0f}"
        if "VI" in b:
            line += f" VI {b['VI']:.2f}"
        if not missing(r["ef_watt"]):
            line += f" | EF {r['ef_watt']:.2f} W/bpm"
        if config.ftp:
            line += f" | FTP used {config.ftp:.0f} W"
        out.append(line)
        zones = [r[f"p{i}_s"] or 0 for i in range(1, 7)]
        if any(zones):
            out.append("power zones (min): " + " ".join(f"P{i}:{z / 60:.0f}" for i, z in enumerate(zones, 1)))
        drift = metrics.power_decoupling(df)
        if drift is not None:
            out.append(f"decoupling Pw:HR {drift:+.1f}%")
    out.append(f"cadence avg {num(r['avg_cadence_excl0'] or r['avg_cadence'])} max "
               f"{num(r['max_cadence'])} rpm | indoor {'yes' if r['is_indoor'] else 'no'}"
               + (f" | power source {r['power_source']}" if r["power_source"] else ""))
    return out


def _run_lines(r: dict, df: pd.DataFrame, summary: dict) -> list[str]:
    parts = []
    cadence = summary.get("avg_running_cadence") or r["avg_cadence"]
    if cadence and not missing(cadence):
        parts.append(f"cadence {float(cadence) * 2:.0f} spm")  # FIT counts one leg
    for key, label, form in (("avg_stance_time", "GCT", "{:.0f} ms"),
                             ("avg_vertical_oscillation", "VO", "{:.1f} mm"),
                             ("avg_step_length", "step", "{:.0f} mm"),
                             ("avg_power", "power", "{:.0f} W")):
        if summary.get(key) is not None:
            parts.append(f"{label} " + form.format(summary[key]))
    out = [" | ".join(parts)] if parts else []
    drift = metrics.pace_decoupling(df)
    if drift is not None:
        out.append(f"decoupling Pa:HR {drift:+.1f}%")
    return out


def _legs(conn, r: dict) -> list[dict]:
    """All legs of a multisport activity, or nothing for a single activity. Looks at
    the time between the first and last leg, because a leg that was also recorded by a
    bike computer is stored under that recording's own Garmin id."""
    legs = _activities(conn, "garmin_activity_id = ?", (r["garmin_activity_id"],))
    if len(legs) < 2:
        return []
    return _activities(conn, "start_time BETWEEN ? AND ?", (legs[0]["start_time"], legs[-1]["start_time"]))


def get_activity(activity_id: str) -> str:
    config = load_config()
    with db.readonly() as conn:
        r = _find(conn, activity_id)
        sport = r["sport"]
        df = _records(conn, r["activity_key"])
        load = _load(conn, config)
        swim = _swim_splits(conn, r["activity_key"], r["pool_length"]) if sport == "swimming" else []
        legs = _legs(conn, r)
    summary = json.loads(r["summary_json"] or "{}")
    dur = moving_time(r)
    out = [f"# {sport}/{r['sub_sport'] or '-'} {local_time(r['start_time']):%A %Y-%m-%d %H:%M} "
           f"(id {short_id(r['activity_key'])}, garmin {r['garmin_activity_id'] or '—'})"
           + (f" — \"{r['activity_name']}\"" if r["activity_name"] else ""),
           f"time: moving {hms(dur)} | timer {hms(r['duration_s'])} | elapsed "
           f"{hms(summary.get('total_elapsed_time'))}"]
    if r["distance_m"]:
        out.append(f"distance {r['distance_m'] / 1000:.2f} km | avg {speed_text(sport, r['distance_m'], dur)}"
                   + (f" | ascent {r['total_ascent']:.0f} m" if not missing(r["total_ascent"]) else ""))
    out.append(f"HR avg {num(r['avg_hr'])} max {num(r['max_hr'])} | kcal {num(r['calories'])} | "
               f"TRIMP {load.trimp(r):.0f}")
    zones = [r[f"z{i}_s"] or 0 for i in range(1, 6)]
    if any(zones):
        out.append("HR zones (min, %): " + " ".join(
            f"Z{i}:{z / 60:.0f}({z / sum(zones) * 100:.0f}%)" for i, z in enumerate(zones, 1))
            + f" | Z2..Z5 from {config.hr_bounds(sport)} bpm")
    if sport == "cycling":
        out += _bike_lines(r, df, config)
    elif sport == "running":
        out += _run_lines(r, df, summary)
        if r["is_indoor"]:
            out.append("treadmill: pace and distance are an estimate, not comparable to outdoor GPS pace")
    if not missing(r.get("wind_speed")) or not missing(r.get("temperature_c")):
        out.append(f"weather: wind {num(r['wind_speed'])} km/h from {num(r['wind_direction'])}°"
                   f" gusts {num(r['wind_gusts'])} | temp {num(r['temperature_c'], 1)} °C")
    if legs:
        out.append("multisport activity, legs: " + ", ".join(
            f"{x['sport']} {short_id(x['activity_key'])} {hms(moving_time(x))}" for x in legs))
    if r.get("training_label"):
        out.append(f"label: {r['training_label']}")
    if r.get("excluded_reason"):
        out.append(f"not counted as training: {r['excluded_reason']}")
    if r.get("user_note"):
        out.append(f"athlete note: {r['user_note'][:500]}")
    title, splits = "", swim
    if swim:
        title = "swim per 100 m (pool lengths)"
    elif sport == "running" and not df.empty:
        title, splits = "splits per km", _distance_splits(df, 1000, sport)
    elif sport == "cycling" and not df.empty and r["is_indoor"]:
        title, splits = "splits per 10 min", _time_splits(df, 600)
    elif sport == "cycling" and not df.empty:
        title, splits = "splits per 5 km", _distance_splits(df, 5000, sport)
    if splits:
        out.append(f"\n## {title}\n" + "\n".join(splits))
    return "\n".join(out)


def get_activity_samples(activity_id: str, from_sec: int | None = None,
                         to_sec: int | None = None, resolution: int | None = None) -> str:
    with db.readonly() as conn:
        r = _find(conn, activity_id)
        df = _records(conn, r["activity_key"])
    if df.empty:
        return "No per-second samples stored for this activity."
    df["t"] = (df["timestamp"] - df["timestamp"].iloc[0]).dt.total_seconds().round().astype(int)
    lo = max(0, int(from_sec or 0))
    hi = int(to_sec) if to_sec is not None else int(df["t"].iloc[-1])
    if hi <= lo:
        raise ToolInputError("to_sec must be greater than from_sec")
    df = df[df["t"].between(lo, hi)]
    if df.empty:
        return "No samples in that window."
    span = hi - lo + 1
    if resolution is None:
        window = from_sec is not None or to_sec is not None
        resolution = 1 if window and span <= MAX_SAMPLE_ROWS else math.ceil(span / DEFAULT_SAMPLE_ROWS)
    resolution = max(int(resolution), math.ceil(span / MAX_SAMPLE_ROWS), 1)
    df = df.assign(speed_kmh=df["speed_ms"] * 3.6)
    rows = df.groupby((df["t"] - lo) // resolution).agg(
        t_s=("t", "first"), hr=("heart_rate", "mean"), speed_kmh=("speed_kmh", "mean"),
        power_w=("power", "mean"), cadence=("cadence", "mean"), alt_m=("altitude_m", "mean"),
        dist_m=("distance_m", "max")).dropna(axis=1, how="all")
    out = [f"# samples {r['sport']} {short_id(r['activity_key'])}: {lo}-{hi}s, {resolution}s buckets "
           f"(means), {len(rows)} rows. Run cadence is per leg (x2 = spm).", ",".join(rows.columns)]
    for row in rows.itertuples(index=False):
        out.append(",".join("" if pd.isna(v) else f"{v:.{1 if c == 'speed_kmh' else 0}f}"
                            for c, v in zip(rows.columns, row)))
    return "\n".join(out)


def get_wellness(start: str, end: str | None = None, metrics: list[str] | None = None) -> str:
    s, e = parse_range(start, end)
    unknown = [m for m in metrics or [] if m not in WELLNESS_COLS]
    if unknown:
        raise ToolInputError(f"unknown metrics {unknown}; choose from {WELLNESS_COLS}")
    cols = list(dict.fromkeys(metrics or WELLNESS_COLS))
    with db.readonly() as conn:
        rows = db.query(conn, f"SELECT day, {','.join(cols)} FROM wellness "
                              "WHERE day BETWEEN ? AND ? ORDER BY day", (s.isoformat(), e.isoformat()))
    if not rows:
        return f"No wellness data {s}..{e}."
    filled = [(i, c) for i, c in enumerate(cols, 1) if any(r[i] is not None for r in rows)]

    def cell(col: str, x) -> str:
        if x is None:
            return ""
        if col in SLEEP_DURATIONS:
            return hm(x)
        return f"{x:.{1 if col in ONE_DECIMAL else 0}f}" if isinstance(x, float) else str(x)

    return "\n".join([
        f"# wellness {s}..{e}, {len(rows)} days (Garmin; sleep as h:mm, HRV ms, weight kg). "
        "Day-to-day noise is large: judge 7-day trends.",
        ",".join(["day"] + [c + ("_hm" if c in SLEEP_DURATIONS else "") for _, c in filled]),
        *(",".join([r[0]] + [cell(c, r[i]) for i, c in filled]) for r in rows)])


def _period(d: date, granularity: str) -> tuple[str, date]:
    """Label and last day of the period that ``d`` is in."""
    if granularity == "day":
        return d.isoformat(), d
    if granularity == "month":
        return f"{d:%Y-%m}", (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    year, week, weekday = d.isocalendar()
    return f"{year}-W{week:02d}", d + timedelta(days=7 - weekday)


def get_training_summary(start: str, end: str | None = None, granularity: str = "week") -> str:
    gran = (granularity or "week").lower()
    if gran not in ("day", "week", "month"):
        raise ToolInputError("granularity must be day, week or month")
    s, e = parse_range(start, end, MAX_SUMMARY_DAYS if gran == "day" else MAX_RANGE_DAYS)
    config = load_config()
    with db.readonly() as conn:
        rows = _activities(conn, "sport != 'transition'")
        load = _load(conn, config)
        strength = db.query(conn, "SELECT date(started_at) FROM strength_workout WHERE deleted_at "
                                  "IS NULL AND completed_at IS NOT NULL AND date(started_at) BETWEEN "
                                  "? AND ?", (s.isoformat(), e.isoformat())
                            ) if db.has_table(conn, "strength_workout") else []
    if not rows:
        return "No activities."

    per_day: dict[date, float] = {}
    periods: dict[str, dict] = {}

    def period(d: date) -> dict:
        label, last = _period(d, gran)
        return periods.setdefault(label, {"last": min(last, e), "trimp": 0.0, "strength": 0, "sport": {}})

    for r in rows:
        d, trimp = local_time(r["start_time"]).date(), load.trimp(r)
        per_day[d] = per_day.get(d, 0.0) + trimp
        if not s <= d <= e:
            continue
        p = period(d)
        p["trimp"] += trimp
        sport = "transport" if r.get("excluded_reason") == "transport" else r["sport"]
        x = p["sport"].setdefault(sport, {"n": 0, "s": 0.0, "m": 0.0, "tss": 0.0})
        x["n"] += 1
        x["s"] += moving_time(r)
        x["m"] += r["distance_m"] or 0
        if sport == "cycling":
            x["tss"] += bike_load(r, config.ftp).get("TSS", 0.0)
    for (d,) in strength:
        period(date.fromisoformat(d))["strength"] += 1

    # CTL and ATL need the whole history, not just the requested range.
    curve, ctl, atl = {}, 0.0, 0.0
    d = min(per_day)
    while d <= e:
        today = per_day.get(d, 0.0)
        ctl += (today - ctl) * (1 - math.exp(-1 / metrics.CTL_DAYS))
        atl += (today - atl) * (1 - math.exp(-1 / metrics.ATL_DAYS))
        curve[d] = (ctl, atl)
        d += timedelta(days=1)

    order = ["running", "cycling", "swimming"]
    out = [f"# training summary {s}..{e} per {gran} (moving time h:mm, km; TRIMP = HR-zone load; "
           "TSS only for rides with power; CTL/ATL/TSB at period end)"]
    for label, p in sorted(periods.items()):
        parts = []
        for sport, x in sorted(p["sport"].items(),
                               key=lambda i: (order.index(i[0]) if i[0] in order else 9, i[0])):
            parts.append(f"{SPORT_SHORT.get(sport, sport)} {x['n']}x {hm(x['s'])} {x['m'] / 1000:.1f}km"
                         + (f" TSS{x['tss']:.0f}" if x["tss"] else ""))
        if p["strength"]:
            parts.append(f"strength {p['strength']}x")
        total = sum(x["s"] for x in p["sport"].values())
        ctl, atl = curve.get(p["last"], (0.0, 0.0))
        out.append(f"{label}: total {hm(total)} TRIMP {p['trimp']:.0f} | " + " | ".join(parts)
                   + f" | CTL {ctl:.0f} ATL {atl:.0f} TSB {ctl - atl:+.0f}")
    if not periods:
        out.append("No activities in range.")
    return "\n".join(out)


def get_strength_sessions(start: str, end: str | None = None) -> str:
    s, e = parse_range(start, end)
    with db.readonly() as conn:
        if db.has_table(conn, "strength_workout"):
            return _strength_log(conn, s, e)
        rows = _activities(conn, "start_time >= ? AND start_time < ? AND sub_sport = 'strength_training'",
                           _utc_bounds(s, e))
    if not rows:
        return f"No strength sessions {s}..{e}."
    return "\n".join([f"# strength sessions {s}..{e}: {len(rows)} (recorded on the watch, without sets; "
                      "id | when | time | avg HR | max HR | kcal)"] + [
        " | ".join([short_id(r["activity_key"]), f"{local_time(r['start_time']):%a %d-%m %H:%M}",
                    hms(moving_time(r)), num(r["avg_hr"]), num(r["max_hr"]), num(r["calories"])])
        for r in rows])


def _strength_log(conn, s: date, e: date) -> str:
    """Sets and core exercises from the triathlon-coach strength app."""
    days = (s.isoformat(), e.isoformat())
    workouts = db.query(conn, "SELECT id, template_code_snapshot, phase, started_at, completed_at, "
                              "legs_feel, session_rpe, is_deload, notes FROM strength_workout "
                              "WHERE deleted_at IS NULL AND date(started_at) BETWEEN ? AND ? "
                              "ORDER BY started_at", days)
    core = db.query(conn, "SELECT log_date, count(*) FROM core_log WHERE log_date BETWEEN ? AND ? "
                          "GROUP BY log_date ORDER BY log_date", days) if db.has_table(conn, "core_log") else []
    if not workouts and not core:
        return f"No strength or core sessions {s}..{e}."
    out = [f"# strength sessions {s}..{e}: {len(workouts)} (sets as reps x kg; warm-up sets omitted)"]
    for wid, code, phase, started, completed, legs, rpe, deload, notes in workouts:
        out.append(f"\n## {started[:16].replace('T', ' ')} {code} (phase {phase})"
                   + (f" RPE {rpe:g}" if rpe is not None else "")
                   + (f" legs {legs}/5" if legs is not None else "")
                   + (" deload" if deload else "") + ("" if completed else " (not completed)"))
        exercises: dict[str, list[str]] = {}
        for name, reps, kg, total, secs, metres, side, set_rpe, tool in db.query(
                conn, "SELECT exercise_name_snapshot, reps, weight_kg, total_load_kg, seconds, meters, "
                      "side, rpe, implement_name_snapshot FROM strength_set WHERE workout_id = ? "
                      "AND NOT COALESCE(is_warmup, 0) ORDER BY id", (wid,)):
            load = total if total is not None else kg
            if reps is not None:
                text = f"{reps}" + (f"x{load:g}" if load else "")
            elif secs is not None or metres is not None:
                text = (f"{secs}s" if secs is not None else f"{metres:g}m") + (f"@{load:g}" if load else "")
            else:
                text = "?"
            text += f"({side[0]})" if side and side != "both" else ""
            text += f" rpe{set_rpe:g}" if set_rpe is not None else ""
            exercises.setdefault(name + (f" [{tool}]" if tool else ""), []).append(text)
        out += [f"- {name}: {', '.join(sets)}" for name, sets in exercises.items()]
        if notes:
            out.append(f"  note: {notes[:300]}")
    if core:
        out.append("\n## core exercises logged per day: " + ", ".join(f"{d} {n}" for d, n in core))
    return "\n".join(out)
