# Garmin MCP server

Ask Claude, or any other MCP client, about your own Garmin data: activities,
splits, per-second samples, sleep, HRV, training load.

```
Garmin Connect ──► sync (cron) ──► data/garmin.db ──► MCP server ──► your MCP client
                   writes          SQLite             read-only
```

- **Your own copy.** The sync downloads the original FIT recordings and daily
  wellness values into a local SQLite database. The MCP server only reads that
  database; it never contacts Garmin and never sees your Garmin login.
- **Read-only.** Seven tools, none of which can change anything.
- **Made for language models.** Answers are compact text, with limits on range and
  size, and with the maths already done (normalized power, TSS, decoupling,
  fitness and fatigue).

It uses the unofficial Garmin Connect API through
[python-garminconnect](https://github.com/cyberjunky/python-garminconnect), so a
change at Garmin can break the sync. This project is not affiliated with Garmin.

## Tools

| Tool | What it returns |
|---|---|
| [`get_athlete_profile`](#get_athlete_profile) | thresholds, zones, races, latest weight and VO2max |
| [`list_activities`](#list_activities) | one line per activity in a date range |
| [`get_activity`](#get_activity) | everything about one activity, with splits |
| [`get_activity_samples`](#get_activity_samples) | the recording itself as CSV, down to 1 second |
| [`get_wellness`](#get_wellness) | daily resting HR, HRV, sleep, stress, weight and more |
| [`get_training_summary`](#get_training_summary) | volume, load and form per day, week or month |
| [`get_strength_sessions`](#get_strength_sessions) | strength sessions, with sets if there is a log |

Dates are `YYYY-MM-DD` and include both ends; `end` defaults to today. A call
covers at most 366 days. Times are in your own time zone (`TZ`). The examples
below are made up.

### get_athlete_profile

No parameters. Maximum and threshold heart rate, FTP, heart rate and power zones,
your notes and races from `config.yaml`, and the latest weight and VO2max from
Garmin.

### list_activities

| Parameter | | |
|---|---|---|
| `start` | required | first day |
| `end` | optional | last day |
| `sport` | optional | `running`, `cycling`, `swimming`, `walking` (or `run`, `bike`, `swim`, `walk`) or any other Garmin sport |
| `limit` | optional | number of rows, default 200, at most 300; the most recent are kept |

```
3 activities 2026-05-11..2026-05-17 (local time; id | when | sport | moving time | distance | pace/speed | avg HR | power/load | TRIMP | flags)
2026-05-12T16:30:00 | Tue 12-05 18:30 | run | 0:45:00 | 7.83 km | 5:45/km | HR142 | — | 116 | -
2026-05-14T07:00:00 | Thu 14-05 09:00 | bike | 1:30:00 | 43.74 km | 29.2 km/h | HR136 | 187W NP192 IF0.80 TSS96 | 245 | -
2026-05-16T06:00:00 | Sat 16-05 08:00 | swim/pool | 0:04:00 | 0.20 km | 2:00/100m | HR133 | — | 8 | -
```

### get_activity

| Parameter | | |
|---|---|---|
| `activity_id` | required | the id from `list_activities`, or a Garmin activity id |

Times, distance, heart rate zones and load, plus per sport:

- **Cycling**: average and normalized power, IF, TSS, VI, EF, power zones, Pw:HR
  decoupling, cadence; splits per 5 km, or per 10 minutes indoors.
- **Running**: cadence, ground contact time, vertical oscillation, step length,
  Pa:HR decoupling; splits per km.
- **Swimming**: splits per 100 m with stroke count, and lengths per stroke.
- **Multisport**: a list of all legs.

```
# cycling/generic Thursday 2026-05-14 09:00 (id 2026-05-14T07:00:00, garmin 1000002) — "Morning ride"
time: moving 1:30:00 | timer 1:30:00 | elapsed 1:30:00
distance 43.74 km | avg 29.2 km/h | ascent 310 m
HR avg 136 max 148 | kcal 400 | TRIMP 245
HR zones (min, %): Z1:0(0%) Z2:33(36%) Z3:50(55%) Z4:8(8%) Z5:0(0%) | Z2..Z5 from [122, 135, 144, 152] bpm
power avg 187 W NP 192 W | IF 0.80 TSS 96 VI 1.02 | EF 1.41 W/bpm | FTP used 240 W
power zones (min): P1:0 P2:37 P3:43 P4:11 P5:0 P6:0
decoupling Pw:HR +0.3%
cadence avg 85 max 85 rpm | indoor no | power source power meter (acme)

## splits per 5 km
5 km 0:10:17 29.2 km/h HR137 206W
10 km 0:10:17 29.2 km/h HR130 164W
...
```

### get_activity_samples

| Parameter | | |
|---|---|---|
| `activity_id` | required | as above |
| `from_sec`, `to_sec` | optional | a window, in seconds from the start |
| `resolution` | optional | seconds per row (averages) |

The whole activity comes as about 240 rows. A window of up to 1200 seconds comes
at 1 second per row. At most 1200 rows per call. Columns without data are left out.

```
# samples cycling 2026-05-14T07:00:00: 600-602s, 1s buckets (means), 3 rows. Run cadence is per leg (x2 = spm).
t_s,hr,speed_kmh,power_w,cadence,dist_m
600,135,29.2,202,85,4860
601,135,29.2,204,85,4868
602,138,29.2,200,85,4876
```

### get_wellness

| Parameter | | |
|---|---|---|
| `start`, `end` | | as above |
| `metrics` | optional | a list with only the columns you want |

One CSV row per day. Available metrics: `resting_hr`, `hrv_last_night`,
`hrv_weekly_avg`, `hrv_status`, `hrv_baseline_low`, `hrv_baseline_high`, `sleep_s`,
`deep_s`, `light_s`, `rem_s`, `awake_s`, `sleep_score`, `body_battery_high`,
`body_battery_low`, `stress_avg`, `vo2max_run`, `vo2max_bike`,
`training_readiness`, `readiness_level`, `weight_kg`, `body_fat_pct`. Which of
these are filled depends on your device.

```
day,resting_hr,hrv_last_night,hrv_status,sleep_s_hm,sleep_score
2026-05-12,50,61,BALANCED,7:30,82
2026-05-13,52,55,BALANCED,6:45,71
```

### get_training_summary

| Parameter | | |
|---|---|---|
| `start`, `end` | | as above |
| `granularity` | optional | `day` (at most 120 days), `week` (default) or `month` |

Sessions, time, distance and TSS per sport, total TRIMP, and CTL, ATL and TSB
(fitness, fatigue and form) at the end of each period.

```
2026-W20: total 2:19 TRIMP 369 | run 1x 0:45 7.8km | bike 1x 1:30 43.7km TSS96 | swim 1x 0:04 0.2km | CTL 8 ATL 30 TSB -22
```

### get_strength_sessions

| Parameter | | |
|---|---|---|
| `start`, `end` | | as above |

Strength sessions recorded on the watch: time, heart rate and calories. Sets and
weights from Garmin are not imported. If the database holds the strength log of
[triathlon-coach](https://github.com/thijslnl/triathlon-coach), you get that
instead, with every set (reps x kg, time or distance, RPE).

## Installation

You need a Linux machine with Docker.

```bash
git clone https://github.com/thijslnl/garmin-mcp.git
cd garmin-mcp
cp config.example.yaml config.yaml
cp .env.example .env
mkdir -p data tokens state import
sudo chown 1000:1000 data tokens state
docker compose build
```

Fill in your thresholds in `config.yaml` and your time zone in `.env`. The
containers run as user 1000, which must be able to read `config.yaml`.

**Log in to Garmin once.** It asks for your email address and password if they are
not in `.env`, and for an MFA code if Garmin wants one. After that the sync uses the
tokens in `tokens/`.

```bash
docker compose run --rm sync login
```

**Fetch your history**, then check the result:

```bash
docker compose run --rm sync sync --since 2026-01-01
docker compose run --rm sync status
```

This takes a while: one Garmin call per second, with about five calls per day of
wellness data. If it stops, run it again; what is already there is skipped.

**Keep it up to date** with a line in your crontab:

```
7,27,47 * * * * cd /path/to/garmin-mcp && docker compose run --rm -T sync >> data/sync.log 2>&1
```

### Connecting a client

**Local clients (stdio).** The client starts the server itself; no login is needed.
For Claude Code:

```bash
claude mcp add garmin -- docker compose -f /path/to/garmin-mcp/docker-compose.yml run --rm -T server python -m garmin_mcp.server --stdio
```

For Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "garmin": {
      "command": "docker",
      "args": ["compose", "-f", "/path/to/garmin-mcp/docker-compose.yml", "run", "--rm", "-T",
               "server", "python", "-m", "garmin_mcp.server", "--stdio"]
    }
  }
}
```

**HTTP.** `docker compose up -d` starts the server on `http://localhost:8790/mcp`,
reachable from the machine itself only. This mode always requires a login with a
password and a code from an authenticator app. Set those once:

```bash
docker compose exec server python -m garmin_mcp.admin init
```

Only Claude's own callback addresses can register as a client; set
`MCP_ALLOWED_REDIRECTS` for another one.

## Sync

| Command | |
|---|---|
| `sync` | new activities, and wellness at most every two hours |
| `sync --since 2026-01-01` | everything from that day on |
| `sync --only activities` | or `--only wellness` |
| `import import/` | `.fit` or `.zip` files you put in the `import` folder, such as a Garmin export |
| `recompute` | recalculates all zones; run this after changing thresholds |
| `status` | last runs, errors and activities that failed |

Each one runs as `docker compose run --rm sync <command>`.

- **Going easy on Garmin**: one call per second, waiting after errors, stopping when
  Garmin keeps refusing. Nothing is downloaded twice.
- **Recorded twice?** If two devices recorded the same workout, one counts: a bike
  computer goes before an indoor app, and an app before a watch.
- **Exit codes**: 0 ok, 1 partly failed, 2 login needed, 3 already running, 4 rate
  limited, 5 error.

## How the numbers are made

- **Moving time** is the base for pace and speed: active lengths only for swimming,
  time above 3 km/h for cycling, the timer for everything else.
- **Heart rate zones** start at 80, 89, 95 and 100 % of threshold heart rate, per
  sport. Change this with `hr_zone_pct`.
- **TRIMP** is the number of minutes in each zone times 1 to 5. Swimming has no zones,
  because wrist heart rate is unreliable under water; its load comes from average heart rate.
- **CTL, ATL, TSB** are the 42 and 7 day averages of TRIMP, and the difference. They
  need about six weeks of history to mean something.
- **TSS and IF** use the FTP in `config.yaml`, for old rides too.

These are training estimates, not medical advice.

## Privacy and security

- `.env`, `config.yaml`, `tokens/`, `data/`, `state/` and `import/` are kept out of
  git and out of the image. They hold your login, your health data or your settings.
- What a tool returns goes to your MCP client, and so to the provider of the model
  you use there.
- GPS positions are not stored.
- The server container is read-only, runs without privileges and gets neither
  `.env` nor the Garmin tokens. The database is opened read-only as well.
- HTTP mode uses OAuth 2.1 with PKCE. Access tokens last one hour, refresh tokens 30
  days and only once. The password and tokens are stored as hashes; the
  authenticator secret is in `state/auth.db`, so keep that folder private. Five wrong
  logins block logging in for 15 minutes.
- See and end access with `docker compose exec server python -m garmin_mcp.admin`
  and `clients`, `revoke-client` or `revoke-all`.
- Logs hold tool names, counts and error types, never arguments, health values or
  login details.

## Tests

```bash
pip install -r requirements.txt pytest
pytest
```

The tests use made-up data and need no Garmin account.
