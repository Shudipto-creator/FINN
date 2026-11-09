"""One-command launcher for the full CASHFLOW stack on Windows.

Starts four independent processes, each with its own log file under logs/:

  * demo banking API (postman-demo)  -> http://127.0.0.1:3000
  * FastAPI backend  (app.main:app)  -> http://127.0.0.1:8000
  * React/Vite frontend              -> http://127.0.0.1:5173
  * Ollama model server              -> http://127.0.0.1:11434

Usage:
  python start_all.py            # start everything, wait until healthy
  python start_all.py --stop     # stop everything started by this script
  python start_all.py --status   # show health of all ports
  python start_all.py --diagnose # prove the whole browser path works end to end

The processes are detached, so they keep running after this script exits.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent
LOG_DIR = REPO / "logs"
PID_FILE = LOG_DIR / "services.json"
VENV = REPO / ".venv" / "Scripts"
GATE_VENV = REPO / "banking-agent" / ".venv" / "Scripts"
OLLAMA_FALLBACK = Path(
    os.environ.get("LOCALAPPDATA", "C:/Users/Public/AppData/Local")
) / "Programs" / "Ollama" / "ollama.exe"

# Windows creation flags: no console window, independent process group.
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
    subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
)

PORT_CHECKS = [
    ("bank_api", 3000, "/health"),
    ("frontend", 5173, "/"),
    ("backend", 8000, "/health"),
    ("ollama", 11434, "/api/tags"),
]


def build_env() -> dict:
    """Environment shared by every service."""
    env = {**os.environ}
    # okgate spawns `python -m banking_agent.bank.server`; it must resolve to
    # the gate venv, which is the interpreter with bank2ai / fastmcp installed.
    if (GATE_VENV / "python.exe").exists():
        env["PATH"] = str(GATE_VENV) + os.pathsep + env.get("PATH", "")
    # The signing key is encrypted with KEY_PASSPHRASE; read it from app/.env.
    # OLLAMA_MODELS keeps multi-GB weights off the system drive; the Ollama
    # server we spawn inherits it, so every restart sees the same model store.
    env_file = REPO / "app" / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("KEY_PASSPHRASE=") and not env.get("KEY_PASSPHRASE"):
                env["KEY_PASSPHRASE"] = line.split("=", 1)[1].strip()
            elif line.startswith("OLLAMA_MODELS=") and not env.get("OLLAMA_MODELS"):
                env["OLLAMA_MODELS"] = line.split("=", 1)[1].strip()
    # Never route localhost traffic through an HTTP proxy.
    for var in ("NO_PROXY", "no_proxy"):
        current = env.get(var, "")
        if "127.0.0.1" not in current:
            env[var] = (current + "," if current else "") + "127.0.0.1,localhost"
    # Python block-buffers stdout when it is redirected to a file, so a crashed
    # backend used to leave logs/backend.log at exactly 0 bytes: it died with
    # exit code 1 and no explanation. Unbuffered output makes the traceback
    # land in the log immediately, which is the only way to debug a restart
    # loop after the fact.
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def spawn(name: str, argv: list[str], cwd: Path, env: dict) -> subprocess.Popen:
    """Start one detached process, redirecting its output to logs/<name>.log.

    Returns the ``Popen`` handle so a supervisor can watch the process and
    restart it. Callers that only need the id should read ``proc.pid``.
    """
    LOG_DIR.mkdir(exist_ok=True)
    log = LOG_DIR / f"{name}.log"
    # Append, never truncate: a restart used to wipe the previous run's output,
    # which is exactly how four "backend exited (code=1)" events turned into
    # four empty log files. The header marks where the new run begins.
    handle = log.open("a", encoding="utf-8", errors="replace")
    handle.write(
        f"\n===== {name} start {time.strftime('%Y-%m-%d %H:%M:%S')} "
        f"pid=pending argv={' '.join(argv)} =====\n"
    )
    handle.flush()
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=handle,
        stderr=subprocess.STDOUT,
        creationflags=DETACHED,
        close_fds=True,
    )
    handle.close()  # child holds its own duplicated handle
    print(f"  {name:<10} pid={proc.pid:<8} log=logs/{name}.log")
    return proc


def npm_cmd() -> str | None:
    return shutil.which("npm.cmd") or shutil.which("npm")


def ollama_cmd() -> str | None:
    found = shutil.which("ollama") or shutil.which("ollama.exe")
    if found:
        return found
    return str(OLLAMA_FALLBACK) if OLLAMA_FALLBACK.exists() else None


def cmd_wrap(command: str) -> list[str]:
    """Run a command through cmd.exe so .cmd shims (npm) resolve on Windows.

    Pass a bare command name (e.g. "npm run dev"), never a quoted absolute
    path: quoting an absolute path inside `cmd /c` is mis-parsed by cmd.exe.
    npm is on PATH, so this resolves correctly in every service.
    """
    return ["cmd.exe", "/c", command]


def healthy(port: int, path: str, timeout: float = 3.0) -> bool:
    """Is something answering HTTP on this port?

    Deliberately uses only the standard library. This launcher has to run under
    whatever ``python`` is first on PATH, and ``python start_all.py --status``
    used to fail with ``ModuleNotFoundError: No module named 'requests'`` - an
    error that looks exactly like the app itself being broken. An empty
    ``ProxyHandler`` keeps loopback requests away from any configured proxy.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            return response.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500  # a 404 still proves the server is listening
    except (urllib.error.URLError, OSError, ValueError):
        return False


def port_listening(port: int, timeout: float = 1.0) -> bool:
    """True if a TCP socket is already bound on this port.

    A port that is bound but not healthy is the worst case for a restart: the
    supervisor spawns another instance, uvicorn fails to bind, exits with code
    1, and the log fills with a restart storm (observed: 6 spawns in 40s).
    Checking first turns that into one clear message instead.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def do_status() -> None:
    print("CASHFLOW service status:")
    for name, port, path in PORT_CHECKS:
        state = "UP  " if healthy(port, path) else "DOWN"
        print(f"  {state} {name:<10} http://127.0.0.1:{port}{path}")


def post_json(url: str, payload: dict, timeout: float = 10.0) -> tuple[int | None, str]:
    """POST JSON to a localhost URL, bypassing any proxy.

    Returns ``(status, body)``. ``status`` is ``None`` when the request never
    got an HTTP answer at all - which is precisely the condition the browser
    reports as a rejected fetch.
    """
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read(300).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(300).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, str(exc)


def _loopback_connections() -> int:
    """Count established TCP connections on loopback.

    Windows only has ~16k ephemeral ports. A runaway client (observed here:
    one process holding 31k loopback sockets) exhausts them, and every new
    connection then fails with WinError 10048 - including the browser's calls
    to the dev server.
    """
    try:
        result = subprocess.run(
            ["netstat", "-an"], capture_output=True, text=True, timeout=25
        )
    except (OSError, subprocess.SubprocessError):
        return -1
    return sum(
        1
        for line in result.stdout.splitlines()
        if line.lstrip().upper().startswith("TCP")
        and "127.0.0.1" in line
        and "ESTABLISHED" in line.upper()
    )


def do_diagnose() -> int:
    """Check every link in the chain the browser depends on.

    The app shows "Cannot reach the FINN server" whenever ``fetch`` rejects,
    and that single message covers at least four different faults: a dead
    backend, a proxy that swallowed the request, an exhausted port table, or a
    frontend that was loaded from a build with no /api proxy. This walks the
    chain in order so the failing link is named rather than guessed.
    """
    failures = 0
    warnings = 0

    def line(state: str, label: str, detail: str = "") -> None:
        nonlocal failures, warnings
        if state == "FAIL":
            failures += 1
        elif state == "WARN":
            warnings += 1
        print(f"  [{state:<4}] {label:<34} {detail}")

    print("1. Services (direct, port by port)")
    for name, port, path in PORT_CHECKS:
        started = time.perf_counter()
        up = healthy(port, path)
        elapsed = (time.perf_counter() - started) * 1000
        state = "PASS" if up else "FAIL"
        detail = f"http://127.0.0.1:{port}{path} ({elapsed:.0f} ms)"
        if not up and port_listening(port):
            detail += " - port bound, process wedged"
        elif not up:
            detail += " - nothing listening"
        line(state, name, detail)

    print("\n2. Backend API route (direct, no credentials)")
    status, _body = post_json(
        "http://127.0.0.1:8000/api/auth/login",
        {"email": "diagnose-probe@invalid.local", "password": "x"},
    )
    if status is None:
        line("FAIL", "POST /api/auth/login", "no HTTP answer - backend down")
    elif status in (400, 401, 403, 422):
        line("PASS", "POST /api/auth/login", f"{status} - route alive, credentials rejected as expected")
    elif status >= 500:
        line("FAIL", "POST /api/auth/login", f"{status} - backend raised an error")
    else:
        line("WARN", "POST /api/auth/login", f"unexpected {status}")

    print("\n3. Full browser path (frontend proxy -> backend)")
    status, body = post_json(
        "http://127.0.0.1:5173/api/auth/login",
        {"email": "diagnose-probe@invalid.local", "password": "x"},
    )
    if status is None:
        line("FAIL", "POST :5173/api/auth/login", "connection died - this is 'Cannot reach the FINN server'")
        print("         Vite's /api proxy could not reach 127.0.0.1:8000.")
    elif status == 502:
        line("FAIL", "POST :5173/api/auth/login", "502 - proxy reached, backend refused")
        print(f"         {body[:150]}")
    elif status in (400, 401, 403, 422):
        line("PASS", "POST :5173/api/auth/login", f"{status} - login and signup share this exact path")
    elif status >= 500:
        line("FAIL", "POST :5173/api/auth/login", f"{status} - backend error")
        print(f"         {body[:150]}")
    else:
        line("WARN", "POST :5173/api/auth/login", f"unexpected {status}")

    print("\n4. Network environment")
    connections = _loopback_connections()
    if connections < 0:
        line("WARN", "loopback connections", "could not measure (netstat unavailable)")
    elif connections > 4000:
        line(
            "FAIL",
            "loopback connections",
            f"{connections} established - near the ~16384 port limit",
        )
        print("         Close the app holding these sockets, then retry.")
    else:
        line("PASS", "loopback connections", f"{connections} established")

    proxy_vars = {
        name: os.environ[name]
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
        if os.environ.get(name)
    }
    bypass = os.environ.get("NO_PROXY", "") + os.environ.get("no_proxy", "")
    if proxy_vars and "127.0.0.1" not in bypass:
        line("WARN", "HTTP(S)_PROXY set", ", ".join(f"{k}={v}" for k, v in proxy_vars.items()))
        print("         Loopback is not in NO_PROXY; a proxy may swallow requests.")
    elif proxy_vars:
        line("PASS", "HTTP(S)_PROXY set, loopback bypassed", "127.0.0.1 in NO_PROXY")
    else:
        line("PASS", "no proxy env vars", "direct connections")

    print("\n" + "-" * 66)
    if failures:
        print(f"VERDICT: {failures} failure(s), {warnings} warning(s).")
        print("Next: python start_all.py            (bring up whatever is down)")
        print("      python start_all.py --stop     (clear wedged ports, then start)")
        print("      tail logs/backend.log          (now unbuffered, so crashes show)")
        return 1
    print(f"VERDICT: login and signup should work right now ({warnings} warning(s)).")
    print("Open http://127.0.0.1:5173 and sign in.")
    print("If the page still fails, it is cached client-side: press Ctrl+Shift+R,")
    print("or DevTools > Application > Storage > Clear site data (removes a stale")
    print("service worker from an old production build).")
    return 0


def do_stop() -> None:
    if not PID_FILE.exists():
        print("No services.json found; nothing to stop.")
        return
    pids = json.loads(PID_FILE.read_text(encoding="utf-8"))
    for name, pid in pids.items():
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, text=True,
        )
        print(f"  {name:<10} pid={pid} -> {'stopped' if result.returncode == 0 else 'not running'}")
    PID_FILE.unlink(missing_ok=True)


def do_start(wait: int) -> int:
    """Idempotent start: bring up only the services that are currently down."""
    if not (VENV / "python.exe").exists():
        print("ERROR: .venv is missing. Create it with Python 3.11 and install requirements-base.txt.")
        return 1
    npm = npm_cmd()
    if not npm:
        print("ERROR: npm not found on PATH.")
        return 1

    env = build_env()
    LOG_DIR.mkdir(exist_ok=True)
    pids: dict[str, int] = {}
    if PID_FILE.exists():
        try:
            pids = json.loads(PID_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pids = {}

    ollama = ollama_cmd()
    # A relative python path (cwd = repo root) avoids the cmd.exe quoting bug
    # that breaks absolute paths containing spaces.
    plan = [
        ("bank_api", 3000, "/health",
         cmd_wrap("npm run start:api"), REPO / "postman-demo"),
        ("frontend", 5173, "/",
         cmd_wrap("npm run dev -- --host 127.0.0.1 --port 5173"), REPO / "web-app"),
        ("ollama", 11434, "/api/tags",
         [ollama, "serve"] if ollama else None, REPO),
        # Direct spawn, not through a shell wrapper: the wrapper swallowed
        # stdout and masked the interpreter's exit status, which is why crash
        # loops left an empty log behind.
        ("backend", 8000, "/health",
         [r".venv\Scripts\python.exe", "-m", "uvicorn", "app.main:app",
          "--host", "127.0.0.1", "--port", "8000"], REPO),
    ]

    print("Starting CASHFLOW services (already-healthy ones are skipped)...")
    for name, port, path, argv, cwd in plan:
        if argv is None:
            print(f"  {name:<10} SKIPPED (ollama binary not found; AI chat uses fallback)")
            continue
        if healthy(port, path):
            print(f"  {name:<10} already UP (skipped)")
            continue
        if port_listening(port):
            print(
                f"  {name:<10} port {port} is BOUND but not answering - "
                f"not starting a second copy"
            )
            print(f"  {'':<10} run `python start_all.py --stop` and start again")
            continue
        pids[name] = spawn(name, argv, cwd, env).pid

    PID_FILE.write_text(json.dumps(pids, indent=2), encoding="utf-8")

    print(f"\nWaiting up to {wait}s for services to become healthy...")
    deadline = time.time() + wait
    pending = {name: (port, path) for name, port, path in PORT_CHECKS}
    while pending and time.time() < deadline:
        for name in list(pending):
            port, path = pending[name]
            if healthy(port, path):
                print(f"  {name:<10} ready")
                del pending[name]
        if pending:
            time.sleep(2)
    for name in pending:
        print(f"  {name:<10} NOT READY - check logs/{name}.log")

    print("\nURLs:")
    print("  Frontend : http://127.0.0.1:5173")
    print("  API docs : http://127.0.0.1:8000/docs")
    print("  Bank API : http://127.0.0.1:3000/health")
    print(f"\nLogs: {LOG_DIR}")
    print(f"Stop everything: python start_all.py --stop")
    return 0 if not pending else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="Start/stop the CASHFLOW stack")
    parser.add_argument("--stop", action="store_true", help="stop services started by this script")
    parser.add_argument("--status", action="store_true", help="show service health")
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="check every link the browser needs, including the /api proxy",
    )
    parser.add_argument("--wait", type=int, default=90, help="seconds to wait for readiness")
    args = parser.parse_args()
    if args.stop:
        do_stop()
        return 0
    if args.status:
        do_status()
        return 0
    if args.diagnose:
        return do_diagnose()
    return do_start(args.wait)


if __name__ == "__main__":
    sys.exit(main())
