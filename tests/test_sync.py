import datetime as dt
import io
import zipfile

import pytest

from conftest import make
from garmin_mcp import fit, settings, store, sync

TODAY = dt.date.today()


class FakeGarmin:
    def __init__(self, listed=(), files=None, weight=None):
        self.listed, self.files, self.weight, self.downloads = list(listed), files or {}, weight, []

    def get_activities_by_date(self, start, end):
        self.start = start
        return self.listed

    def download_activity(self, garmin_id, dl_fmt=None):
        self.downloads.append(garmin_id)
        data = self.files[garmin_id]
        if isinstance(data, Exception):
            raise data
        return data

    def get_stats(self, day):
        return {"restingHeartRate": 50, "averageStressLevel": 30}

    def get_hrv_data(self, day):
        return {"hrvSummary": {"lastNightAvg": 60, "baseline": {"balancedLow": 55}}}

    def get_sleep_data(self, day):
        raise ValueError("odd answer")  # one broken part must not lose the rest

    def get_training_readiness(self, day):
        return [{"score": 70, "level": "HIGH"}]

    def get_max_metrics(self, day):
        return [{"generic": {"vo2MaxValue": 50.0}, "cycling": None}]

    def get_body_composition(self, start, end):
        return {"dateWeightList": [{"calendarDate": TODAY.isoformat(), "weight": 70500, "bodyFat": None}]}


def meta(garmin_id, start="2026-05-12 18:00:00", **extra):
    return {"activityId": garmin_id, "startTimeGMT": start, "activityName": "Evening run", **extra}


@pytest.fixture
def conn(home):
    return store.connect()


@pytest.fixture
def parsed(monkeypatch):
    """Lets a test say which activities a "file" holds, without real FIT bytes."""
    contents = {}
    monkeypatch.setattr(sync, "parse_fit", lambda data: contents[data])
    return contents


def test_new_then_known(conn, config, parsed):
    parsed[b"a"] = [make()]
    client = FakeGarmin([meta(1), meta(2, manualActivity=True)], {"1": b"a"})
    assert sync.sync_activities(client, conn, config)["new"] == 1
    assert conn.execute("SELECT garmin_activity_id, activity_name FROM activities").fetchall() == [("1", "Evening run")]
    again = sync.sync_activities(client, conn, config)
    assert again["known"] == 2 and client.downloads == ["1"]


@pytest.mark.parametrize("order", ["12", "21"])
def test_bike_computer_beats_watch(conn, config, parsed, order):
    parsed[b"watch"] = [make("cycling", product="watch_1")]
    parsed[b"bike"] = [make("cycling", "2026-05-12 18:01:00", product="edge_1")]
    files = {"1": b"watch", "2": b"bike"}
    for garmin_id in order:
        sync.sync_activities(FakeGarmin([meta(garmin_id)], files), conn, config)
    assert conn.execute("SELECT garmin_activity_id FROM activities WHERE deleted_at IS NULL").fetchall() == [("2",)]


def test_different_workouts_both_stay(conn, config, parsed):
    parsed[b"a"], parsed[b"b"] = [make()], [make(start="2026-05-12 19:00:00")]
    parsed[b"c"] = [make("cycling", "2026-05-12 18:00:30")]  # same time, other sport
    counts = sync.sync_activities(FakeGarmin([meta(1), meta(2), meta(3)], {"1": b"a", "2": b"b", "3": b"c"}), conn, config)
    assert counts["new"] == 3


def test_failed_download_is_given_up_after_three_times(conn, config):
    client = FakeGarmin([meta(1)], {"1": ValueError("broken for someone@example.com")})
    assert [sync.sync_activities(client, conn, config)["errors"] for _ in range(4)] == [1, 1, 1, 0]
    assert conn.execute("SELECT status, detail FROM garmin_seen").fetchone() == ("failed", "ValueError: broken for <email>")


def test_window_starts_at_last_success(conn, config):
    store.set_status(conn, "activities", last_success=(dt.datetime.now() - dt.timedelta(days=40)).isoformat())
    client = FakeGarmin()
    sync.sync_activities(client, conn, config)
    assert client.start == (TODAY - dt.timedelta(days=41)).isoformat()


def test_wellness(conn):
    counts = sync.sync_wellness(FakeGarmin(), conn, days=4)
    assert counts["fetched"] == 4 and counts["errors"] == 4
    assert conn.execute("SELECT resting_hr, hrv_last_night, vo2max_run, readiness_level, weight_kg, sleep_s "
                        "FROM wellness WHERE day = ?", (TODAY.isoformat(),)).fetchone() == (50, 60.0, 50.0, "HIGH", 70.5, None)
    again = sync.sync_wellness(FakeGarmin(), conn, days=4)
    assert again["fetched"] == 2 and again["changed"] == 0  # complete days are skipped


def test_throttle_waits_and_stops():
    class TooManyRequestsError(Exception):
        pass

    class Client:
        n = 0

        def flaky(self):
            self.n += 1
            if self.n < 3:
                raise TooManyRequestsError("429")
            return "ok"

        def blocked(self):
            raise TooManyRequestsError("429")

        def refused(self):
            raise RuntimeError("401 Unauthorized")

    waits = []
    client = sync.Throttled(Client(), pause=0, sleep=waits.append)
    assert client.flaky() == "ok" and [w for w in waits if w] == [30, 90]
    with pytest.raises(sync.RateLimitError):
        client.blocked()
    with pytest.raises(sync.AuthError):
        client.refused()


def test_login_needed(home, capsys):
    assert sync.main(["sync"]) == sync.EXIT_AUTH


def test_one_sync_at_a_time(home):
    with sync.sync_lock(), pytest.raises(sync.Busy), sync.sync_lock():
        pass


def test_zip_and_bare_fit():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("1_ACTIVITY.fit", b"x")
        z.writestr("readme.txt", b"y")
    assert fit.fit_files(buf.getvalue()) == [b"x"] and fit.fit_files(b"bare") == [b"bare"] and fit.fit_files(b"") == []


def test_crop_restarts_distance():
    act = make(minutes=30)
    start = act.start_time + dt.timedelta(minutes=10)
    part = fit._crop(act.records, {"start_time": start, "total_elapsed_time": 300.0})
    assert len(part) == 301 and part["distance_m"].iloc[0] == 0


def test_import_command(home, parsed, capsys):
    parsed[b"a"] = [make()]
    (home / "in").mkdir()
    (home / "in" / "1234567_ACTIVITY.fit").write_bytes(b"a")
    assert sync.main(["import", str(home / "in")]) == 0 and "1 new" in capsys.readouterr().out
    assert sync.main(["status"]) == 0 and "activities: 1 stored" in capsys.readouterr().out
    assert settings.DB_PATH.exists()
