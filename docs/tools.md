# Tools

Back to the [README](../README.md).

Dates are `YYYY-MM-DD` and include both ends; `end` defaults to today. A call
covers at most 366 days. Times are in your own time zone (`TZ`). The examples
below are made up.

## get_athlete_profile

No parameters. Maximum and threshold heart rate, FTP, heart rate and power zones,
your notes and races from `config.yaml`, and the latest weight and VO2max from
Garmin.

## list_activities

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

## get_activity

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

## get_activity_samples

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

## get_wellness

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

## get_training_summary

| Parameter | | |
|---|---|---|
| `start`, `end` | | as above |
| `granularity` | optional | `day` (at most 120 days), `week` (default) or `month` |

Sessions, time, distance and TSS per sport, total TRIMP, and CTL, ATL and TSB
(fitness, fatigue and form) at the end of each period.

```
2026-W20: total 2:19 TRIMP 369 | run 1x 0:45 7.8km | bike 1x 1:30 43.7km TSS96 | swim 1x 0:04 0.2km | CTL 8 ATL 30 TSB -22
```

## get_strength_sessions

| Parameter | | |
|---|---|---|
| `start`, `end` | | as above |

Strength sessions recorded on the watch: time, heart rate and calories. Sets and
weights from Garmin are not imported. If the database holds the strength log of
[triathlon-coach](https://github.com/thijslnl/triathlon-coach), you get that
instead, with every set (reps x kg, time or distance, RPE).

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
