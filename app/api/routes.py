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
import shlex
import shutil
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

def find_env_file(project_dir: Path) -> str:
    return next(
        (str(project_dir / filename) for filename in (".env", ".env.local") if (project_dir / filename).exists()),
        ""
    )

def build_local_url(port: str | int | None, path: str = "") -> str:
    if not port:
        return ""
    suffix = f"/{path.lstrip('/')}" if path else ""
    return f"http://localhost:{port}{suffix}"

def find_executable(name: str, project_dir: Path | None = None) -> str:
    """Resolve tools that may live outside procboard's stripped service PATH."""
    direct_candidates: list[Path] = []

    if project_dir:
        for venv in ("venv", ".venv"):
            direct_candidates.append(project_dir / venv / "bin" / name)

    home = Path.home()
    direct_candidates.extend((
        home / ".local" / "bin" / name,
        Path("/home/linuxbrew/.linuxbrew/bin") / name,
        Path("/usr/local/bin") / name,
        Path("/usr/bin") / name,
        Path("/bin") / name,
    ))

    for candidate in direct_candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    found = shutil.which(name)
    return found or name

def find_preferred_node_binary(project_dir: Path | None = None) -> str:
    """Resolve a modern Node.js binary explicitly, even under stripped systemd PATH."""
    nvm_dirs: list[Path] = []
    direct_candidates: list[Path] = []

    if project_dir:
        direct_candidates.append(project_dir / "node_modules" / ".bin" / "node")
        nvm_dirs.append(project_dir / ".nvm" / "versions" / "node")

    home = Path.home()
    nvm_dirs.append(home / ".nvm" / "versions" / "node")
    direct_candidates.extend((
        home / ".local" / "bin" / "node",
        Path("/usr/local/bin/node"),
        Path("/usr/bin/node"),
        Path("/bin/node"),
    ))

    for nvm_dir in nvm_dirs:
        if not nvm_dir.is_dir():
            continue
        nvm_nodes = sorted(nvm_dir.glob("*/bin/node"))
        if nvm_nodes:
            newest = nvm_nodes[-1]
            if newest.is_file() and os.access(newest, os.X_OK):
                return str(newest)

    for candidate in direct_candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    for raw_path in os.environ.get("PATH", "").split(os.pathsep):
        if not raw_path:
            continue
        candidate = Path(raw_path) / "node"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    return "node"

def normalize_command(cmd: str, cwd: str = "", env: dict[str, str] | None = None) -> str:
    """
    Replace bare `node` invocations with an explicit binary path so Node apps
    keep working when procboard runs under a minimal PATH (for example systemd).
    """
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return cmd

    if not parts:
        return cmd

    executable = parts[0]
    if executable != "node":
        return cmd

    resolved_node = find_preferred_node_binary(Path(cwd) if cwd else None)
    if resolved_node == "node":
        return cmd

    parts[0] = resolved_node
    return shlex.join(parts)

def detect_meta_agent(project_dir: Path) -> dict | None:
    package_json = project_dir / "package.json"
    server_file = project_dir / "src" / "server.js"
    if not package_json.exists() or not server_file.exists():
        return None

    try:
        package = json.loads(package_json.read_text())
    except (OSError, json.JSONDecodeError):
        return None

    start_script = package.get("scripts", {}).get("start", "")
    is_meta_agent = (
        package.get("name") == "meta-agent"
        or package.get("main") == "src/server.js"
        or "node src/server.js" in start_script
    )
    if not is_meta_agent:
        return None

    env_file = find_env_file(project_dir)
    env = load_env_file(env_file) if env_file else {}
    port = env.get("PORT", "3000")

    return {
        "cmd": normalize_command("node src/server.js", str(project_dir)),
        "env_file": env_file,
        "url": build_local_url(port),
        "project_type": "meta-agent",
    }

def detect_python_project(project_dir: Path) -> dict | None:
    has_python_project_file = any((project_dir / filename).exists() for filename in ("pyproject.toml", "requirements.txt"))
    python, uvicorn_bin = None, None
    for venv in ("venv", ".venv"):
        py = project_dir / venv / "bin" / "python"
        uv = project_dir / venv / "bin" / "uvicorn"
        if py.exists():
            python = str(py)
            if uv.exists():
                uvicorn_bin = str(uv)
            break

    if not python and has_python_project_file:
        python = find_executable("python3", project_dir)
    if not uvicorn_bin:
        uvicorn_bin = find_executable("uvicorn", project_dir)

    entry = None
    for candidate in ("app/main.py", "portal/main.py", "main.py", "app.py", "run.py", "src/app.py"):
        if (project_dir / candidate).exists():
            entry = candidate
            break

    if not entry:
        for candidate in sorted(project_dir.glob("*/main.py")):
            try:
                text = candidate.read_text()
            except OSError:
                continue
            if "FastAPI(" in text:
                entry = str(candidate.relative_to(project_dir))
                break

    if not python:
        return None
    if not entry:
        return {"cmd": python, "hint": "entry point not found — укажи файл вручную"}

    is_fastapi_entry = False
    try:
        is_fastapi_entry = "FastAPI(" in (project_dir / entry).read_text()
    except OSError:
        pass

    if uvicorn_bin and is_fastapi_entry:
        module = entry.replace("/", ".").removesuffix(".py")
        port = find_declared_uvicorn_port(project_dir, module) or "8000"
        cmd = f"{shlex.quote(uvicorn_bin)} {module}:app --host 0.0.0.0 --port {port}"
    else:
        cmd = f"{shlex.quote(python)} -u {entry}"

    env_file = find_env_file(project_dir)

    url = ""
    if any(x in cmd for x in ("uvicorn", "gunicorn")):
        m = re.search(r'--port[=\s]+(\d+)', cmd)
        port = m.group(1) if m else "8000"
        url = build_local_url(port)

    return {
        "cmd": cmd,
        "env_file": env_file,
        "url": url,
        "project_type": "python",
    }

def find_declared_uvicorn_port(project_dir: Path, module: str) -> str:
    """Use a documented uvicorn port when README includes the project's run command."""
    for readme_name in ("README.md", "README.rst", "README.txt"):
        readme = project_dir / readme_name
        if not readme.exists():
            continue
        try:
            text = readme.read_text()
        except OSError:
            continue
        match = re.search(rf"uvicorn\s+{re.escape(module)}:app\b[^\n`]*--port(?:=|\s+)(\d+)", text)
        if match:
            return match.group(1)
    return ""

def detect_project_launch(project_dir: Path) -> dict:
    detectors = (
        detect_meta_agent,
        detect_python_project,
    )
    for detector in detectors:
        detected = detector(project_dir)
        if detected:
            return detected
    return {"cmd": "", "hint": "тип проекта не распознан — укажи команду вручную"}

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
    if is_running(name):
        return
    lp = log_path(name)
    with open(lp, "a") as lf:
        ts = datetime.now().strftime("%H:%M:%S")
        lf.write(f"{ts}  [manager] starting {name}...\n")
    env = os.environ.copy()
    if config.get("env_file"):
        env.update(load_env_file(config["env_file"]))

    cmd = normalize_command(config["cmd"], config.get("cwd", "."), env)
    if cmd != config["cmd"]:
        with open(lp, "a") as lf:
            ts = datetime.now().strftime("%H:%M:%S")
            lf.write(f"{ts}  [manager] resolved runtime: {cmd}\n")

    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=config.get("cwd", "."),
        env=env,
        stdout=open(lp, "a"),
        stderr=subprocess.STDOUT,
    )
    processes[name] = proc
    started_at[name] = time.time()

def start_autostart_bots() -> None:
    """Start all bots with autostart enabled."""
    config = load_config()
    for name, cfg in config.items():
        if cfg.get("autostart"):
            start_bot(name, cfg)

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

    processes.pop(name, None)
    started_at.pop(name, None)

def stop_all_bots() -> None:
    """Stop all managed bots gracefully on manager shutdown."""
    config = load_config()
    for name, cfg in config.items():
        if is_running(name):
            stop_bot(name, cfg)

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
        "bot_configs":       config,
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
    autostart:  bool = Form(False),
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
            "autostart":  autostart,
        }
        save_config(config)
    return RedirectResponse("/", status_code=303)

@router.post("/bots/update/{name}")
async def update_bot(
    name:       str,
    display_name: str = Form(...),
    cwd:        str = Form(...),
    cmd:        str = Form(...),
    env_file:   str = Form(""),
    url:        str = Form(""),
    health_url: str = Form(""),
    autostart:  bool = Form(False),
):
    config = load_config()
    if name in config:
        config[name] = {
            "name":       display_name.strip() or name,
            "cwd":        cwd.strip(),
            "cmd":        cmd.strip(),
            "env_file":   env_file.strip() or None,
            "url":        url.strip() or None,
            "health_url": health_url.strip() or None,
            "autostart":  autostart,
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
    return JSONResponse(detect_project_launch(p))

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
