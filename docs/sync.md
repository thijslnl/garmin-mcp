# Sync

Back to the [README](../README.md).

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

## Scheduled sync

A crontab line that runs every 20 minutes. Use root or the user with id 1000, so it can write the log:

```
7,27,47 * * * * cd /path/to/garmin-mcp && docker compose run --rm -T sync >> data/sync.log 2>&1
```
