"""
app/api/routes.py — Bot Manager v2
New in v2:
  - uptime tracking (started_at per bot)
  - GET /api/status — JSON for frontend auto-refresh
  - GET /api/logs/{name}?lines=N — JSON log tail for inline panels
  - POST /clear_log/{name} — clear a bot's log file
"""
import json
import os
import re
import time
import subprocess
import requests
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Form
from fastapi.requests import Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="templates")

# ── Config ────────────────────────────────────────────────────────────────────
BOTS_JSON = Path("bots.json")
LOGS_DIR  = Path("logs")
LOGS_DIR.mkdir(exist_ok=True)

def load_config() -> dict:
    with open(BOTS_JSON) as f:
        return json.load(f)

def save_config(config: dict) -> None:
    with open(BOTS_JSON, "w") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)

def load_env_file(path: str) -> dict[str, str]:
    """Parse a .env file and return key-value pairs."""
    env: dict[str, str] = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                line = line.removeprefix("export ")
                if "=" in line:
                    key, _, val = line.partition("=")
                    env[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        pass
    return env

# ── State ─────────────────────────────────────────────────────────────────────
# processes[name] = subprocess.Popen
processes: dict[str, subprocess.Popen] = {}
# started_at[name] = float (time.time())
started_at: dict[str, float] = {}

# ── Helpers ───────────────────────────────────────────────────────────────────

def is_running(name: str) -> bool:
    proc = processes.get(name)
    return proc is not None and proc.poll() is None

def uptime_str(name: str) -> str:
    if name not in started_at or not is_running(name):
        return ""
    elapsed = int(time.time() - started_at[name])
    h, rem = divmod(elapsed, 3600)
    m, s   = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {s:02d}s"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"

def check_health(name: str, config: dict) -> str:
    url = config.get("health_url")
    if not url:
        return "na"
    if not is_running(name):
        return "na"
    try:
        r = requests.get(url, timeout=3)
        return "ok" if r.status_code < 400 else "fail"
    except Exception:
        return "fail"

def log_path(name: str) -> Path:
    return LOGS_DIR / f"{name}.log"

def start_bot(name: str, config: dict) -> None:
    """Start a bot process and record start time."""
    lp = log_path(name)
    with open(lp, "a") as lf:
        ts = datetime.now().strftime("%H:%M:%S")
        lf.write(f"{ts}  [manager] starting {name}...\n")
    env = os.environ.copy()
    if config.get("env_file"):
        env.update(load_env_file(config["env_file"]))

    proc = subprocess.Popen(
        config["cmd"],
        shell=True,
        cwd=config.get("cwd", "."),
        env=env,
        stdout=open(lp, "a"),
        stderr=subprocess.STDOUT,
    )
    processes[name] = proc
    started_at[name] = time.time()

def stop_bot(name: str, config: dict) -> None:
    """Stop a bot process."""
    proc = processes.get(name)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    lp = log_path(name)
    with open(lp, "a") as lf:
        ts = datetime.now().strftime("%H:%M:%S")
        lf.write(f"{ts}  [manager] stopped {name}\n")

def build_bot_info(name: str, cfg: dict) -> dict:
    running = is_running(name)
    # clean up zombie
    if not running and name in started_at and processes.get(name) is not None:
        if processes[name].poll() is not None:
            del started_at[name]
    return {
        "running":    running,
        "uptime_str": uptime_str(name),
        "started_at": started_at.get(name),
        "health":     check_health(name, cfg),
    }

# ── Dashboard ─────────────────────────────────────────────────────────────────

@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    config = load_config()
    bots = {}
    for name, cfg in config.items():
        info = build_bot_info(name, cfg)
        info["url"]          = cfg.get("url") or ""
        info["display_name"] = cfg.get("name") or name
        bots[name] = info

    running_count = sum(1 for b in bots.values() if b["running"])
    total_count   = len(bots)

    # longest uptime
    longest_name = ""
    longest_val  = ""
    for name, b in bots.items():
        if b["running"] and b.get("started_at"):
            if not longest_name or started_at.get(name, 0) < started_at.get(longest_name, 0):
                longest_name = name
                longest_val  = b["uptime_str"]

    health_total = sum(1 for _, cfg in config.items() if cfg.get("health_url"))
    health_ok    = sum(1 for name, b in bots.items() if b["health"] == "ok")

    return templates.TemplateResponse("index.html", {
        "request":          request,
        "bots":             bots,
        "running_count":    running_count,
        "total_count":      total_count,
        "longest_uptime":   longest_val or "—",
        "longest_uptime_bot": longest_name or "—",
        "health_ok":        health_ok,
        "health_total":     health_total,
    })

# ── Process control ───────────────────────────────────────────────────────────

@router.post("/start/{name}")
async def start(name: str):
    config = load_config()
    if name in config and not is_running(name):
        start_bot(name, config[name])
    return RedirectResponse("/", status_code=303)

@router.post("/stop/{name}")
async def stop(name: str):
    config = load_config()
    if name in config:
        stop_bot(name, config[name])
    return RedirectResponse("/", status_code=303)

@router.post("/force_kill/{name}")
async def force_kill(name: str, request: Request):
    config = load_config()
    if name not in config:
        return RedirectResponse("/", status_code=303)

    cfg = config[name]
    subprocess.run(["pkill", "-9", "-f", cfg["cmd"]], capture_output=True)

    if name in processes:
        del processes[name]
    if name in started_at:
        del started_at[name]

    lp = log_path(name)
    with open(lp, "a") as lf:
        ts = datetime.now().strftime("%H:%M:%S")
        lf.write(f"{ts}  [manager] force killed\n")

    return RedirectResponse("/", status_code=303)

@router.post("/restart/{name}")
async def restart(name: str):
    config = load_config()
    if name in config:
        stop_bot(name, config[name])
        start_bot(name, config[name])
    return RedirectResponse("/", status_code=303)

# ── Bot config management ─────────────────────────────────────────────────────

@router.post("/bots/add")
async def add_bot(
    name:       str = Form(...),
    cwd:        str = Form(...),
    cmd:        str = Form(...),
    env_file:   str = Form(""),
    url:        str = Form(""),
    health_url: str = Form(""),
):
    display_name = name.strip()
    key = re.sub(r'[^a-z0-9]+', '_', display_name.lower()).strip('_')

    config = load_config()
    if key not in config:
        config[key] = {
            "name":       display_name,
            "cwd":        cwd.strip(),
            "cmd":        cmd.strip(),
            "env_file":   env_file.strip() or None,
            "url":        url.strip() or None,
            "health_url": health_url.strip() or None,
        }
        save_config(config)
    return RedirectResponse("/", status_code=303)

@router.post("/bots/delete/{name}")
async def delete_bot(name: str):
    config = load_config()
    if name in config and not is_running(name):
        del config[name]
        save_config(config)
    return RedirectResponse("/", status_code=303)

# ── Log management ────────────────────────────────────────────────────────────

@router.get("/logs/{name}", response_class=HTMLResponse)
async def logs_page(name: str, request: Request):
    config = load_config()
    if name not in config:
        return HTMLResponse("Not found", status_code=404)
    lp = log_path(name)
    lines = lp.read_text(errors="replace").splitlines() if lp.exists() else []
    return templates.TemplateResponse("logs.html", {
        "request": request,
        "name":    name,
        "lines":   lines,
        "running": is_running(name),
    })

@router.post("/clear_log/{name}")
async def clear_log(name: str, request: Request):
    """Clear a bot's log file."""
    lp = log_path(name)
    if lp.exists():
        lp.write_text("")
    # redirect back: if referrer is /logs/name stay there, else go to /
    referer = request.headers.get("referer", "/")
    return RedirectResponse(referer, status_code=303)

# ── JSON API (used by frontend JS) ───────────────────────────────────────────

@router.get("/api/status")
async def api_status():
    """Return live status for all bots (used by auto-refresh JS)."""
    config = load_config()
    result = {}
    for name, cfg in config.items():
        result[name] = build_bot_info(name, cfg)
    return JSONResponse({"bots": result})

@router.get("/api/logs/{name}")
async def api_logs(name: str, lines: int = 80):
    """Return last N lines of a bot log as JSON."""
    lp = log_path(name)
    if not lp.exists():
        return JSONResponse({"lines": []})
    all_lines = lp.read_text(errors="replace").splitlines()
    tail = all_lines[-lines:] if lines > 0 else all_lines
    return JSONResponse({"lines": tail, "total": len(all_lines)})

@router.get("/api/detect")
async def api_detect(cwd: str = ""):
    """Auto-detect run command from project directory."""
    p = Path(cwd)
    if not p.is_dir():
        return JSONResponse({"cmd": "", "hint": "directory not found"})

    # find venv
    python, uvicorn_bin = None, None
    for venv in ("venv", ".venv"):
        py = p / venv / "bin" / "python"
        uv = p / venv / "bin" / "uvicorn"
        if py.exists():
            python = str(py)
            if uv.exists():
                uvicorn_bin = str(uv)
            break

    # find entry point
    entry = None
    for candidate in ("app/main.py", "main.py", "app.py", "run.py", "src/app.py"):
        if (p / candidate).exists():
            entry = candidate
            break

    if not python:
        return JSONResponse({"cmd": "", "hint": "venv not found"})
    if not entry:
        return JSONResponse({"cmd": python, "hint": "entry point not found — укажи файл вручную"})

    # prefer uvicorn for FastAPI apps (app/main.py or main.py with app object)
    if uvicorn_bin and entry in ("app/main.py", "main.py"):
        module = entry.replace("/", ".").removesuffix(".py")
        cmd = f"{uvicorn_bin} {module}:app --host 0.0.0.0"
    else:
        cmd = f"{python} -u {entry}"

    env_file = next(
        (str(p / f) for f in (".env", ".env.local") if (p / f).exists()),
        ""
    )

    url = ""
    if any(x in cmd for x in ("uvicorn", "gunicorn")):
        m = re.search(r'--port[=\s]+(\d+)', cmd)
        port = m.group(1) if m else "8000"
        url = f"http://localhost:{port}"

    return JSONResponse({"cmd": cmd, "env_file": env_file, "url": url})

@router.get("/api/browse")
async def api_browse(path: str = ""):
    """Return directory listing for the file browser."""
    p = Path(path).resolve() if path else Path.home()
    if not p.is_dir():
        p = p.parent
    try:
        entries = sorted(p.iterdir(), key=lambda e: (e.is_file(), e.name.lower()))
    except PermissionError:
        entries = []
    dirs  = [e.name for e in entries if e.is_dir()  and not e.name.startswith(".")]
    files = [e.name for e in entries if e.is_file() and not e.name.startswith(".")]
    return JSONResponse({
        "path":   str(p),
        "parent": str(p.parent) if p != p.parent else None,
        "dirs":   dirs,
        "files":  files,
    })
