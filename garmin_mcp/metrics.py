"""Training calculations: zones, power, moving time, load.

- **Normalized power (NP)**: 30 s rolling mean, 4th power, mean, 4th root.
- **Power zones**: Coggan, % of FTP: P1 <=55, P2 <=75, P3 <=90, P4 <=105,
  P5 <=120, P6 above.
- **Decoupling**: loss of output per heartbeat in the second half, in %.
- **TRIMP**: minutes per heart rate zone times 1..5. Swimming has no zones and
  uses Banister's formula on average heart rate, scaled to the same range.
- **CTL / ATL**: exponential averages of daily TRIMP over 42 and 7 days.

Zeros in power and cadence (coasting) are real samples and count.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from garmin_mcp.config import DEFAULT_MAX_HR, Config

# Samples are about 1 s apart; a longer gap (pause) counts for at most this.
MAX_GAP_S = 10
POWER_ZONE_UPPER_PCT = [0.55, 0.75, 0.90, 1.05, 1.20]
NP_WINDOW_S = 30
MIN_POWER_SAMPLES = 300
DECOUPLING_MIN_S = 30 * 60
MOVING_MIN_SPEED_MS = 3.0 / 3.6

TRIMP_WEIGHTS = {"z1_s": 1, "z2_s": 2, "z3_s": 3, "z4_s": 4, "z5_s": 5}
CTL_DAYS, ATL_DAYS = 42, 7
RESTING_HR_FALLBACK = 60
SWIM_TRIMP_MIDWEIGHT = 2.5  # zone weight at the Z2/Z3 border

INDOOR_SUB_SPORTS = {"virtual_activity", "indoor_cycling", "treadmill", "indoor_running"}
# Apps that write FIT files for virtual rides.
VIRTUAL_PLATFORMS = {"zwift", "trainer_road", "the_sufferfest", "bkool"}


def missing(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def is_indoor(sub_sport: str | None, file_manufacturer: str | None = None) -> bool:
    """Virtual rides do carry (fake) GPS, so "no GPS" is not a usable test."""
    return (sub_sport in INDOOR_SUB_SPORTS
            or (file_manufacturer or "").lower() in VIRTUAL_PLATFORMS)


# -------------------------------------------------------------------- zones --

def _seconds_per_zone(df: pd.DataFrame, column: str, zone_of, n: int) -> list[int]:
    out = [0] * n
    if df.empty or column not in df:
        return out
    d = df.dropna(subset=[column, "timestamp"]).sort_values("timestamp")
    if len(d) < 2:
        return out
    secs = d["timestamp"].diff().dt.total_seconds().clip(upper=MAX_GAP_S)
    for value, s in zip(d[column].iloc[1:], secs.iloc[1:]):
        out[zone_of(value)] += int(s)
    return out


def time_in_hr_zones(records: pd.DataFrame, bounds: list[int] | None) -> list[int]:
    """Seconds in Z1..Z5; all zero for a sport without zones."""
    if bounds is None:
        return [0] * 5
    return _seconds_per_zone(records, "heart_rate",
                             lambda hr: sum(int(hr) >= b for b in bounds), 5)


def time_in_power_zones(records: pd.DataFrame, ftp: float) -> list[int]:
    """Seconds in P1..P6."""
    upper = [ftp * p for p in POWER_ZONE_UPPER_PCT]
    return _seconds_per_zone(records, "power",
                             lambda w: sum(float(w) > b for b in upper), 6)


# -------------------------------------------------------------------- power --

def normalized_power(records: pd.DataFrame) -> float | None:
    """NP in watts, or None with less than about five minutes of power data."""
    if records.empty or "power" not in records:
        return None
    d = records.dropna(subset=["timestamp", "power"]).sort_values("timestamp")
    if len(d) < MIN_POWER_SAMPLES:
        return None
    series = pd.Series(d["power"].astype(float).values, index=pd.DatetimeIndex(d["timestamp"]))
    rolling = series.rolling(f"{NP_WINDOW_S}s").mean()
    rolling = rolling[series.index >= series.index[0] + pd.Timedelta(seconds=NP_WINDOW_S)]
    return float(np.mean(rolling.to_numpy() ** 4) ** 0.25) if len(rolling) else None


def _halves_drift(d: pd.DataFrame, column: str) -> float | None:
    start, end = d["timestamp"].iloc[0], d["timestamp"].iloc[-1]
    middle = start + (end - start) / 2
    ratios = []
    for half in (d[d["timestamp"] <= middle], d[d["timestamp"] > middle]):
        if half.empty or half["heart_rate"].mean() <= 0:
            return None
        ratios.append(half[column].mean() / half["heart_rate"].mean())
    return float((ratios[0] - ratios[1]) / ratios[0] * 100) if ratios[0] > 0 else None


def power_decoupling(records: pd.DataFrame) -> float | None:
    """Pw:HR drift in %; None under 30 minutes."""
    if records.empty or "power" not in records:
        return None
    d = records.dropna(subset=["power", "heart_rate", "timestamp"]).sort_values("timestamp")
    if len(d) < 2 or (d["timestamp"].iloc[-1] - d["timestamp"].iloc[0]).total_seconds() < DECOUPLING_MIN_S:
        return None
    return _halves_drift(d, "power")


def pace_decoupling(records: pd.DataFrame) -> float | None:
    """Pa:HR drift in %; None under about 20 minutes of running."""
    if records.empty:
        return None
    d = records.dropna(subset=["speed_ms", "heart_rate"])
    d = d[(d["speed_ms"] > 0.5) & (d["heart_rate"] > 0)]
    return _halves_drift(d, "speed_ms") if len(d) >= 1200 else None


def bike_load(row: dict, ftp: float | None) -> dict:
    """IF, TSS and VI for a ride with power; empty without power or FTP."""
    np_w = row.get("np_power")
    if missing(np_w) or not ftp:
        return {}
    intensity = float(np_w) / ftp
    out = {"IF": intensity, "TSS": moving_time(row) * float(np_w) * intensity / (ftp * 3600) * 100}
    if row.get("avg_power") and not missing(row["avg_power"]):
        out["VI"] = float(np_w) / float(row["avg_power"])
    return out


# -------------------------------------------------------------- moving time --

def active_seconds(sport: str, timer_s: float | None, records: pd.DataFrame,
                   lengths: pd.DataFrame) -> float | None:
    """The time base for pace and speed.

    Swimming: the sum of the active lengths, so without rest at the wall.
    Cycling: time above 3 km/h, if clearly shorter than the timer. Other
    sports: the timer, which already excludes pauses.
    """
    if sport == "swimming" and not lengths.empty and "total_timer_time" in lengths:
        total = float(lengths["total_timer_time"].sum())
        if total > 0:
            return total
    if (sport == "cycling" and timer_s and not records.empty and "speed_ms" in records
            and records["speed_ms"].notna().any()):
        d = records.dropna(subset=["timestamp"]).sort_values("timestamp")
        gaps = d["timestamp"].diff().dt.total_seconds().clip(upper=MAX_GAP_S).fillna(1.0)
        moving = float(gaps[d["speed_ms"].fillna(0.0) > MOVING_MIN_SPEED_MS].sum())
        if 0 < moving < 0.98 * float(timer_s):
            return moving
    return float(timer_s) if timer_s else None


def moving_time(row: dict) -> float:
    active = row.get("active_s")
    return float((row.get("duration_s") if missing(active) else active) or 0)


# --------------------------------------------------------------------- load --

def _banister_per_min(reserve: float) -> float:
    return reserve * 0.64 * math.exp(1.92 * reserve)


class Load:
    """TRIMP per activity, with swimming scaled so that the Z2/Z3 border weighs
    as much per minute as it does for running and cycling."""

    def __init__(self, config: Config, resting_hr: float | None):
        self.max_hr = float(config.max_hr or DEFAULT_MAX_HR)
        self.rest = min(float(resting_hr or RESTING_HR_FALLBACK), self.max_hr - 20)
        border = config.hr_bounds("running")[1]
        reserve = min(max((border - self.rest) / (self.max_hr - self.rest), 0.05), 1.0)
        self.swim_factor = SWIM_TRIMP_MIDWEIGHT / _banister_per_min(reserve)

    def trimp(self, row: dict) -> float:
        if row.get("sport") == "swimming" and not missing(row.get("avg_hr")):
            reserve = (row["avg_hr"] - self.rest) / (self.max_hr - self.rest)
            reserve = min(max(reserve, 0.0), 1.0)
            return moving_time(row) / 60 * _banister_per_min(reserve) * self.swim_factor
        return float(sum((row.get(c) or 0) / 60 * w for c, w in TRIMP_WEIGHTS.items()))
