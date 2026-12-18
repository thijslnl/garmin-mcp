import sqlite3

import pytest

from conftest import make
from garmin_mcp import db, metrics, settings, store, tools
from garmin_mcp.config import Config, load_config


def test_profile(filled):
    out = tools.get_athlete_profile()
    for part in ("run LTHR 160 bpm", "FTP 200 W", "running HR zone lower bounds Z2..Z5: 128, 142, 152, 160",
                 "110, 150, 180, 210, 240 W", "training days: swim on Tuesday", "2027-06-01 Example race",
                 "latest weight 70.2 kg (2026-05-12)", "latest VO2max run 50.4"):
        assert part in out


def test_profile_without_config(filled):
    settings.CONFIG_PATH.unlink()
    out = tools.get_athlete_profile()
    assert "(default, not set)" in out and "FTP unknown" in out and "(estimated from run LTHR)" in out
    ride = tools.get_activity("1000002")
    assert "power avg 200 W NP 200 W" in ride and "TSS" not in ride


def test_list(filled):
    out = tools.list_activities("2026-05-12", "2026-05-17").splitlines()
    assert out[0].startswith("7 activities")  # the transition is not listed
    # 18:00 UTC is 20:00 local; 3 m/s is 5:33 per km; 40 min in Z2 is TRIMP 80
    assert out[1] == ("2026-05-12T18:00:00 | Tue 12-05 20:00 | run | 0:40:00 | 7.20 km | 5:33/km | "
                      "HR140 | — | 80 | -")
    assert "200W NP200 IF1.00 TSS100" in out[2]
    assert "bike/virtual" in out[3] and out[3].endswith("indoor")
    assert "swim/pool | 0:04:00 | 0.20 km | 2:00/100m" in out[4]  # only active lengths
    assert len(tools.list_activities("2026-05-12", "2026-05-17", "ride").splitlines()) == 4
    short = tools.list_activities("2026-05-12", "2026-05-17", limit=2)
    assert "truncated" in short and "2026-05-12T18" not in short


def test_local_day_boundaries(home, config):
    store.save_activity(store.connect(), make(start="2026-05-12 22:30:00"), config)  # 00:30 local
    assert "No activities" in tools.list_activities("2026-05-12", "2026-05-12")
    assert "1 activities" in tools.list_activities("2026-05-13", "2026-05-13")


def test_activity_run(filled):
    out = tools.get_activity("2026-05-12T18:00:00")
    assert '"Evening run"' in out and "cadence 170 spm" in out and "Z2:40(100%)" in out
    assert "1 km 0:05:33 5:33/km HR140" in out and "+0.20 km" in out
    assert "decoupling Pa:HR +0.0%" in out


def test_activity_ride(filled):
    out = tools.get_activity("1000002")
    assert "IF 1.00 TSS 100 VI 1.00 | EF 1.54 W/bpm | FTP used 200 W" in out
    assert "P4:60" in out and "power source power meter (acme)" in out and "splits per 5 km" in out
    indoor = tools.get_activity("1000003")
    assert "power source trainer (acme)" in indoor and "0-10 min HR130 150W cad85" in indoor


def test_activity_swim_and_multisport(filled):
    swim = tools.get_activity("1000004")
    assert "freestyle 8" in swim and "1: 100m 0:02:00 2:00/100m strokes40" in swim and "HR zones" not in swim
    legs = tools.get_activity("2026-05-17T07:25:00")
    assert "legs: swimming" in legs and "transition" in legs


def test_multisport_includes_the_bike_computer_leg(filled, config):
    conn = store.connect()
    conn.execute("UPDATE activities SET deleted_at = 'x' WHERE activity_key LIKE '2026-05-17T07:25%'")
    store.save_activity(conn, make("cycling", "2026-05-17 07:25:10", 60, product="edge_1"), config, "1000007")
    store.save_activity(conn, make("running", "2026-05-17 08:30:00", 20), config, "1000006")
    out = tools.get_activity("1000006")
    assert "cycling 2026-05-17T07:25:10" in out and "running 2026-05-17T08:30:00" in out


def test_samples(filled):
    whole = tools.get_activity_samples("1000002").splitlines()
    assert whole[1] == "t_s,hr,speed_kmh,power_w,cadence,dist_m" and len(whole) <= 2 + 240
    window = tools.get_activity_samples("1000002", 60, 119).splitlines()
    assert "1s buckets" in window[0] and len(window) == 62 and window[2] == "60,130,28.8,200,85,480"
    assert len(tools.get_activity_samples("1000002", resolution=1).splitlines()) <= 1202


def test_wellness(filled):
    out = tools.get_wellness("2026-05-12", "2026-05-13").splitlines()
    assert out[1] == "day,resting_hr,hrv_last_night,sleep_s_hm,vo2max_run,weight_kg"
    assert out[2] == "2026-05-12,50,61,7:30,,70.2"
    assert tools.get_wellness("2026-05-13", "2026-05-13", ["resting_hr"]).endswith("2026-05-13,51")


def test_summary(filled):
    week = tools.get_training_summary("2026-05-11", "2026-05-17").splitlines()
    assert len(week) == 2 and week[1].startswith("2026-W20: ")
    assert "run 1x 0:40 7.2km | bike 3x 3:00" in week[1] and "swim 2x" in week[1]
    assert len(tools.get_training_summary("2026-05-11", "2026-05-17", "day").splitlines()) == 7
    assert "2026-05: " in tools.get_training_summary("2026-05-01", "2026-05-31", "month")


def test_strength(filled):
    out = tools.get_strength_sessions("2026-05-01", "2026-05-31")
    assert "1 (recorded on the watch" in out and "Sat 16-05 20:00 | 0:45:00 | 110 | 120 | 400" in out
    conn = sqlite3.connect(settings.DB_PATH)
    conn.executescript("""
        CREATE TABLE strength_workout (id INTEGER, template_code_snapshot, phase, started_at, completed_at,
            legs_feel, session_rpe, is_deload, notes, deleted_at);
        CREATE TABLE strength_set (id INTEGER, workout_id, exercise_name_snapshot, reps, weight_kg,
            total_load_kg, seconds, meters, side, rpe, is_warmup, implement_name_snapshot);
        INSERT INTO strength_workout VALUES (1,'A',1,'2026-05-16T20:00:00','2026-05-16T20:45:00',4,7,0,'ok',NULL);
        INSERT INTO strength_set VALUES (1,1,'Squat',5,NULL,20,NULL,NULL,'both',NULL,1,NULL),
            (2,1,'Squat',8,NULL,60,NULL,NULL,'both',7,0,'barbell'), (3,1,'Plank',NULL,NULL,NULL,45,NULL,NULL,NULL,0,NULL);
    """)
    conn.close()
    out = tools.get_strength_sessions("2026-05-01", "2026-05-31")
    assert "RPE 7 legs 4/5" in out and "- Squat [barbell]: 8x60 rpe7" in out and "- Plank: 45s" in out
    assert "strength 1x" in tools.get_training_summary("2026-05-11", "2026-05-17")


@pytest.mark.parametrize("call", [
    lambda: tools.list_activities("12-05-2026"),
    lambda: tools.list_activities("2026-05-12", "2026-05-01"),
    lambda: tools.list_activities("2024-01-01", "2026-01-01"),
    lambda: tools.list_activities("2026-05-12", "2026-05-13", "run' OR 1=1"),
    lambda: tools.get_activity("%"),
    lambda: tools.get_activity("2031-01-01"),
    lambda: tools.get_activity_samples("1000002", 100, 50),
    lambda: tools.get_wellness("2026-05-12", "2026-05-13", ["password"]),
    lambda: tools.get_training_summary("2026-01-01", "2026-12-01", "day"),
    lambda: tools.get_training_summary("2026-05-12", "2026-05-13", "year"),
])
def test_bad_input_is_refused(filled, call):
    with pytest.raises(tools.ToolInputError):
        call()


def test_database_is_read_only(filled):
    with db.readonly() as conn, pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM activities")


def test_no_database_yet(home):
    with pytest.raises(db.NoDatabase):
        tools.list_activities("2026-05-12", "2026-05-13")


def test_pace_rounds_up_to_the_minute():
    assert tools.speed_text("running", 1000, 419.8) == "7:00/km"


def test_recompute_after_new_thresholds(filled):
    conn = store.connect()
    store.recompute_zones(conn, Config(run_lthr=140, bike_lthr=130, ftp=300.0))
    assert conn.execute("SELECT z5_s, z2_s FROM activities WHERE garmin_activity_id='1000001'"
                        ).fetchone() == (2400, 0)
    assert conn.execute("SELECT p2_s FROM activities WHERE garmin_activity_id='1000002'").fetchone() == (3600,)


def test_moving_time_skips_standing_still():
    ride = make("cycling", minutes=20, speed=5.0)
    ride.records.loc[300:899, "speed_ms"] = 0.0
    assert metrics.active_seconds("cycling", 1200.0, ride.records, ride.lengths) == 601


def test_config_zone_check(home):
    settings.CONFIG_PATH.write_text("athlete: {hr_zone_pct: [0.9, 0.8, 1.0, 1.1]}")
    with pytest.raises(ValueError):
        load_config()
