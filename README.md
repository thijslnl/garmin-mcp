# Garmin MCP server

A read-only MCP server that lets Claude, or any other MCP client, answer questions about your own Garmin data.

"How did my long rides develop this spring?" needs activities, heart rate zones and training load together. This project
syncs your Garmin Connect data into a local SQLite database and gives the model seven tools that return compact answers,
with the maths already done.

I built it so an LLM can act as my triathlon coach, without giving a third party access to my Garmin account or uploading
files by hand. In my own setup it gives me a daily update on yesterday's workouts and health metrics, with the planned
training. It started as part of [triathlon-coach](https://github.com/thijslnl/triathlon-coach).

## Architecture

```mermaid
flowchart LR
    G[Garmin Connect] --> S[Sync container<br/>scheduled]
    S -->|writes| D[(SQLite<br/>on your machine)]
    D -->|read-only| M[MCP server<br/>7 tools]
    M <-->|stdio| L[Local client<br/>Claude Code, Desktop]
    M <-->|HTTP + OAuth| H[HTTP client]
```

Python, the official MCP SDK (`mcp`), `garminconnect` for the download and `fitdecode` for the original recordings. The
server contains no model: your MCP client brings its own.

| Tool | What it returns |
|---|---|
| `get_athlete_profile` | thresholds, zones, races, latest weight and VO2max |
| `list_activities` | one line per activity in a date range |
| `get_activity` | one activity in detail: zones, load, power, splits, multisport legs |
| `get_activity_samples` | the recording as CSV, down to 1 second |
| `get_wellness` | daily resting HR, HRV, sleep, stress, weight and more |
| `get_training_summary` | volume, load and form per day, week or month |
| `get_strength_sessions` | strength sessions, with sets if there is a log |

Parameters, example output and formulas: [docs/tools.md](docs/tools.md).

## Security and trust

- **Read-only by design.** No tool can write. The database is opened read-only, and its folder is mounted read-only in
  the server container.
- **Split access.** Only the sync has the Garmin login and can write data. The server gets neither, and never contacts
  Garmin.
- **Limited input.** Every argument is checked and SQL values are parameterized. Date ranges and rows are capped, so one
  call cannot return the whole database.
- **Login for HTTP mode.** OAuth 2.1 with PKCE, behind a password and an authenticator code. Only listed callback addresses
  can register. Access tokens last one hour; refresh tokens work once, and reuse ends that session. There are rate limits
  and a lockout after five failed logins. Stdio mode has no login: your client starts the server itself.
- **Credentials.** The Garmin password can stay out of `.env`: you type it once and the sync keeps tokens in `tokens/`. The
  server password is stored as a scrypt hash, and OAuth tokens as SHA-256 hashes.
- **What leaves your machine:** whatever a tool returns goes to your MCP client and its model provider. GPS positions are
  never stored. Logs hold tool names and sizes, not arguments or health values.

## How I know it works

`pytest` runs on made-up data and needs no Garmin account. It covers:

- every tool, including wrong input and the read-only database;
- both connections with real requests: the full OAuth flow, token theft, lockout, and a stdio client session;
- the sync with a fake Garmin client: duplicates, failed downloads, rate limits.

Before publishing I also imported 192 of my own recordings (not in this repo) and compared the result with the app this came
from: all 204 stored sessions were identical.

**Does a model use the tools well?** `evals/` has 18 questions about eight weeks of made-up training with known answers,
such as "In which week did I not ride my bike?". They include a question without an answer and an activity name that tries to
give the model instructions. `python3 evals/run.py --model sonnet` asks them through Claude Code and the real server, and
scores the answer and the tools used. `pytest` checks, without a model, that the tools really return each answer.
First run: 18 of 18 with `claude-sonnet-5-5` (19 December 2026). That is one run on a small set, so read it as "the tools are
usable", not as proof that answers are always right.

## Quick start

You need Linux with Docker. The containers run as user 1000.

```bash
git clone https://github.com/thijslnl/garmin-mcp.git && cd garmin-mcp
cp config.example.yaml config.yaml      # your thresholds, for correct zones and load
cp .env.example .env                    # your time zone; Garmin login optional
mkdir -p data tokens state import && sudo chown 1000:1000 data tokens state
docker compose build

docker compose run --rm sync login                      # once, asks for an MFA code if needed
docker compose run --rm sync sync --since 2026-01-01    # about one Garmin call per second
```

Connect Claude Code over stdio:

```bash
claude mcp add garmin -- docker compose -f /path/to/garmin-mcp/docker-compose.yml run --rm -T server python -m garmin_mcp.server --stdio
```

<details>
<summary>Claude Desktop, HTTP mode and managing access</summary>

Claude Desktop, in `claude_desktop_config.json`:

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

HTTP mode listens on `http://localhost:8790/mcp`, reachable from the machine itself only. Set the password and
authenticator app once:

```bash
docker compose up -d
docker compose exec server python -m garmin_mcp.admin init
```

Claude's callback addresses are allowed by default. For another client, add `MCP_ALLOWED_REDIRECTS` under `environment` of
the `server` service. See and end access with `garmin_mcp.admin` and `clients`, `revoke-client` or `revoke-all`.

</details>

Scheduled sync, file import and all sync commands: [docs/sync.md](docs/sync.md). Run the tests with
`pip install -r requirements.txt pytest && pytest`.

## Limitations and next steps

- It uses the unofficial Garmin Connect API, so a change at Garmin can break the sync. Not affiliated with Garmin.
- The sync is tested with a fake Garmin client and real recordings, but this version has not yet run against a live
  account.
- For one person. There is one permission, so a connected client can read everything.
- `data/`, `tokens/` and `state/` are not encrypted; `state/auth.db` also holds the authenticator secret.
- Activity names and your own notes reach the model as plain text. The server cannot control what a client does with the
  data through its other tools.
- Next: harder questions, especially ones that went wrong in daily use, and scores for smaller models.
