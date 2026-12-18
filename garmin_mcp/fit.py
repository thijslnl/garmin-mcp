"""Read FIT files into plain activities.

One file can hold several sessions (a multisport recording: swim, T1, bike, T2,
run). Each becomes its own activity, with the samples cropped to its own time
window and the distance starting at zero again.
"""

from __future__ import annotations

import io
import logging
import zipfile
from dataclasses import dataclass, field

import fitdecode
import pandas as pd

from garmin_mcp.metrics import is_indoor

log = logging.getLogger("garmin_mcp.fit")

# FIT field -> our column. The "enhanced" variant comes first and wins.
RECORD_FIELDS = {
    "timestamp": "timestamp", "heart_rate": "heart_rate",
    "enhanced_speed": "speed_ms", "speed": "speed_ms",
    "distance": "distance_m", "cadence": "cadence", "power": "power",
    "enhanced_altitude": "altitude_m", "altitude": "altitude_m",
}
DEVICE_FIELDS = ["manufacturer", "device_type", "antplus_device_type"]
LENGTH_FIELDS = ["timestamp", "start_time", "total_timer_time", "total_strokes",
                 "swim_stroke", "length_type"]
SESSION_FIELDS = [
    "sport", "sub_sport", "start_time", "total_timer_time", "total_elapsed_time",
    "total_distance", "avg_heart_rate", "max_heart_rate", "enhanced_avg_speed",
    "avg_speed", "enhanced_max_speed", "max_speed", "avg_cadence", "max_cadence",
    "avg_running_cadence", "avg_fractional_cadence", "avg_step_length",
    "avg_stance_time", "avg_stance_time_percent", "avg_vertical_oscillation",
    "avg_vertical_ratio", "total_ascent", "total_descent", "total_calories",
    "normalized_power", "avg_power", "max_power", "pool_length", "num_lengths",
    "num_active_lengths", "total_strokes", "avg_stroke_distance",
]
# A session with none of these holds nothing useful. GPS is not in the list:
# a pool swim never has it.
USABLE_FIELDS = ("total_distance", "total_timer_time", "total_elapsed_time", "avg_heart_rate")


@dataclass
class Activity:
    key: str                  # unique: ISO start time
    sport: str
    sub_sport: str | None
    start_time: pd.Timestamp
    summary: dict             # FIT session fields
    records: pd.DataFrame     # about one row per second
    lengths: pd.DataFrame     # pool lengths
    devices: list[dict] = field(default_factory=list)
    manufacturer: str | None = None  # device or app that wrote the file
    product: str | None = None

    @property
    def indoor(self) -> bool:
        return is_indoor(self.sub_sport, self.manufacturer)


def _value(frame, name: str):
    return frame.get_value(name, fallback=None)


def _crop(df: pd.DataFrame, summary: dict) -> pd.DataFrame:
    if df.empty:
        return df
    start = summary.get("start_time")
    length = summary.get("total_elapsed_time") or summary.get("total_timer_time")
    if start and length:
        begin = pd.Timestamp(start)
        end = begin + pd.Timedelta(seconds=float(length))
        df = df[(df["timestamp"] >= begin) & (df["timestamp"] <= end)]
    if "distance_m" in df.columns:
        base = df["distance_m"].min()
        if pd.notna(base) and base:
            df = df.assign(distance_m=df["distance_m"] - base)
    return df


def parse_fit(data: bytes) -> list[Activity]:
    """All usable sessions in one FIT file (none for settings or monitoring files)."""
    sessions, records, lengths, devices = [], [], [], []
    created = manufacturer = product = None

    with fitdecode.FitReader(io.BytesIO(data)) as reader:
        for frame in reader:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            if frame.name == "file_id":
                created = _value(frame, "time_created")
                manufacturer = _value(frame, "manufacturer")
                product = _value(frame, "garmin_product") or _value(frame, "product")
            elif frame.name == "device_info":
                devices.append({f: _value(frame, f) for f in DEVICE_FIELDS})
            elif frame.name == "session":
                row = {f: _value(frame, f) for f in SESSION_FIELDS}
                sessions.append({k: v for k, v in row.items() if v is not None})
            elif frame.name == "record":
                row = {}
                for name, col in RECORD_FIELDS.items():
                    if row.get(col) is None:
                        value = _value(frame, name)
                        if value is not None:
                            row[col] = value
                if "timestamp" in row:
                    records.append(row)
            elif frame.name == "length":
                row = {f: _value(frame, f) for f in LENGTH_FIELDS}
                if row["length_type"] == "active":  # skip rest at the wall
                    lengths.append(row)

    rec, lng = pd.DataFrame(records), pd.DataFrame(lengths)
    for df in (rec, lng):
        if not df.empty:
            df["timestamp"] = pd.to_datetime(df["timestamp"])

    out = []
    for s in sessions:
        if "sport" not in s or not any(s.get(f) for f in USABLE_FIELDS):
            log.warning("skipped a session without sport or measurements (start %s)",
                        s.get("start_time"))
            continue
        start = pd.Timestamp(s.get("start_time") or created)
        # Sessions in one multisport file share time_created, so those use
        # their own start time.
        key = pd.Timestamp(created or start) if len(sessions) == 1 else start
        out.append(Activity(
            key=key.isoformat(), sport=str(s["sport"]),
            sub_sport=str(s["sub_sport"]) if s.get("sub_sport") else None,
            start_time=start, summary=s, records=_crop(rec, s), lengths=_crop(lng, s),
            devices=devices,
            manufacturer=str(manufacturer) if manufacturer is not None else None,
            product=str(product) if product is not None else None))
    return out


def fit_files(data: bytes) -> list[bytes]:
    """The FIT files in a download: a zip with FIT files, or one bare FIT file."""
    if data[:2] != b"PK":
        return [data] if data else []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return [z.read(i) for i in z.infolist() if i.filename.lower().endswith(".fit")]
