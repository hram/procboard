# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Purpose

A simple web-based manager for any console application. The user registers an app in `bots.json` with a working directory and a start command — and gets a web dashboard to start, stop, restart it and view its logs. No changes to the managed application are required.

## Running the Project

```bash
# Activate the virtual environment (from project root)
source venv/bin/activate

# Start (http://localhost:8080)
python -m app.main

# With auto-reload during development
uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

## Tech Stack

- **FastAPI** — web framework
- **uvicorn** — ASGI server
- **Jinja2** — HTML templates in `templates/`
- **python-multipart** — form data handling (POST actions)
- **requests** — optional HTTP health-checks for bots

Python 3.14, dependencies in `venv/` and `requirements.txt`.

## Project Structure

```
procboard/
├── app/
│   ├── main.py          # FastAPI init, include_router, uvicorn.run
│   └── api/
│       └── routes.py    # APIRouter, all bot management logic and routes
├── templates/
│   ├── index.html       # Dashboard (auto-refresh, inline logs, add/delete UI)
│   └── logs.html        # Full log viewer
├── bots.json            # Bot configuration (gitignored — copy from bots.json.example)
├── bots.json.example    # Example config
├── logs/                # Bot stdout/stderr (auto-created, gitignored)
└── requirements.txt
```

## Architecture

`app/main.py` initializes FastAPI and includes the router from `app/api/routes.py`, which contains both the bot management logic and all routes.

**Routes:**
- `GET /` — dashboard with status, uptime, health per bot
- `POST /start/{name}`, `/stop/{name}`, `/restart/{name}` — process control, redirect to `/`
- `POST /force_kill/{name}` — `pkill -9 -f <cmd>` to kill stuck copies
- `POST /bots/add` — add a new bot via form (writes to `bots.json`)
- `POST /bots/delete/{name}` — delete a stopped bot from `bots.json`
- `GET /logs/{name}` — full log page
- `POST /clear_log/{name}` — clear a bot's log file
- `GET /api/status` — JSON: live status for all bots (used by auto-refresh JS)
- `GET /api/logs/{name}?lines=N` — JSON: last N log lines (used by inline log panels)
- `GET /api/detect?cwd=PATH` — auto-detect run command from a project directory
- `GET /api/browse?path=PATH` — directory listing for the file browser modal

**Process management:** `subprocess.Popen(shell=True)` with stdout/stderr appended to `logs/{name}.log`. Status via `proc.poll()` (None = running). Uptime tracked via `started_at` dict (unix timestamp per bot).

**Health check:** if a bot has `"health_url"` set in `bots.json`, `requests.get()` is called on every dashboard load.

**Auto-refresh:** frontend JS polls `/api/status` every 5 seconds and updates the DOM in-place (no page reload). Open log panels are also refreshed.

## Bot Configuration (`bots.json`)

```json
{
  "bot_key": {
    "name": "Display Name",
    "cwd": "/path/to/bot",
    "cmd": "/path/to/venv/bin/python -u app.py",
    "env_file": "/path/to/.env",
    "url": "http://localhost:8000",
    "health_url": null
  }
}
```

Fields: `name` (display name), `cwd` (working directory), `cmd` (start command), `env_file` (optional `.env` to inject), `url` (shown as a link when running), `health_url` (optional HTTP health-check endpoint).

The bot key is auto-generated from the display name: lowercased, non-alphanumeric chars replaced with `_`.
