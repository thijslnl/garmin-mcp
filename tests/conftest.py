"""All test data is made up. Every test gets its own empty folder."""

import datetime as dt
import math
import os
import sys
from pathlib import Path

os.environ["TZ"] = "Europe/Amsterdam"  # a zone with summer time
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

from garmin_mcp import settings, store  # noqa: E402
from garmin_mcp.config import Config  # noqa: E402
from garmin_mcp.fit import Activity  # noqa: E402

CONFIG = """
athlete: {max_hr: 185, run_lthr: 160, bike_lthr: 152, ftp: 200}
notes: {training_days: swim on Tuesday}
races: [{name: Example race, date: 2027-06-01, distances: 10 km}]
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name, value in {"CONFIG_PATH": tmp_path / "config.yaml", "DATA_DIR": tmp_path / "data",
                        "DB_PATH": tmp_path / "data" / "garmin.db", "TOKEN_DIR": tmp_path / "tokens",
                        "STATE_DIR": tmp_path / "state", "AUTH_DB": tmp_path / "state" / "auth.db",
                        "LOG_FILE": tmp_path / "state" / "requests.log"}.items():
        monkeypatch.setattr(settings, name, value)
    settings.CONFIG_PATH.write_text(CONFIG)
    return tmp_path


@pytest.fixture
def config():
    return Config(max_hr=185, run_lthr=160, bike_lthr=152, ftp=200.0)


def make(sport="running", start="2026-05-12 18:00:00", minutes=40, hr=140, speed=3.0, power=None,
         sub_sport="generic", manufacturer="garmin", product="watch", pool=None, **summary):
    t0 = pd.Timestamp(start, tz="UTC")
    n = minutes * 60
    records = pd.DataFrame({
        "timestamp": [t0 + pd.Timedelta(seconds=i) for i in range(n + 1)],
        "heart_rate": hr, "speed_ms": speed, "distance_m": [i * speed for i in range(n + 1)],
        "cadence": 85})
    if power:
        records["power"] = power
    lengths = pd.DataFrame()
    if pool:
        lengths = pd.DataFrame([{"timestamp": t0, "start_time": t0 + pd.Timedelta(seconds=60 * i),
                                 "total_timer_time": 30.0, "total_strokes": 10,
                                 "swim_stroke": "freestyle"} for i in range(8)])
    s = {"sport": sport, "total_timer_time": float(n), "total_elapsed_time": float(n),
         "total_distance": n * speed, "avg_heart_rate": hr, "max_heart_rate": hr + 10,
         "total_calories": 400, "avg_running_cadence": 85 if sport == "running" else None,
         "pool_length": pool, **summary}
    return Activity(key=t0.isoformat(), sport=sport, sub_sport=sub_sport, start_time=t0,
                    summary={k: v for k, v in s.items() if v is not None}, records=records,
                    lengths=lengths, manufacturer=manufacturer, product=product,
                    devices=[{"antplus_device_type": "bike_power", "manufacturer": "Acme"}] if power else [])


@pytest.fixture
def filled(home, config):
    """A database with one activity of each kind and two wellness days."""
    conn = store.connect()
    store.save_activity(conn, make(), config, "1000001", "Evening run")
    store.save_activity(conn, make("cycling", "2026-05-13 08:00:00", 60, 130, 8.0, 200), config, "1000002")
    store.save_activity(conn, make("cycling", "2026-05-14 08:00:00", 60, 130, 8.0, 150,
                                   "virtual_activity"), config, "1000003")
    store.save_activity(conn, make("swimming", "2026-05-15 06:00:00", 10, 120, 0.8, sub_sport="lap_swimming",
                                   pool=25.0, total_distance=200.0), config, "1000004")
    store.save_activity(conn, make("training", "2026-05-16 18:00:00", 45, 110, 0.0,
                                   sub_sport="strength_training", total_distance=0.0), config, "1000005")
    # A multisport file: three legs under one Garmin id.
    store.save_activity(conn, make("swimming", "2026-05-17 07:00:00", 20, 140, 1.0, sub_sport="open_water"), config, "1000006")
    store.save_activity(conn, make("transition", "2026-05-17 07:21:00", 3, 140, 1.0), config, "1000006")
    store.save_activity(conn, make("cycling", "2026-05-17 07:25:00", 60, 140, 9.0), config, "1000006")
    store.upsert_wellness(conn, dt.date(2026, 5, 12), {
        "resting_hr": 50, "hrv_last_night": 61.0, "sleep_s": 27000.0, "weight_kg": 70.25})
    store.upsert_wellness(conn, dt.date(2026, 5, 13), {"resting_hr": 51, "vo2max_run": 50.4})
    conn.close()


def approx(a, b, tol=1e-6):
    return math.isclose(a, b, abs_tol=tol)
