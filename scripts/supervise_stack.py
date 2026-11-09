"""Keep the CASHFLOW stack (bank API, backend, frontend, Ollama) running.

Why this file exists
--------------------
Starting the four services from an interactive terminal - or from an
automation tool's command channel - is *not* durable on Windows. Those child
processes are placed in a Job Object created with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``, so the entire process tree is
terminated the moment the parent session, console, or tool call ends.
``DETACHED_PROCESS`` does not escape a job object; only a breakaway (which the
job must explicitly allow) does.

The symptom is unmistakable and was observed twice: all four ports disappear
within the same second, *including Ollama*, which has no dependency on the
other three. A genuine application bug cannot do that.

The fix is to give the stack an owner that lives outside any console session:
the Windows Task Scheduler. ``install_stack_task.ps1`` registers this
supervisor as a logon task, so its parent is the Task Scheduler service
(``svchost.exe``) rather than a shell. This process then starts the services,
stays alive, and restarts any service that dies, so the stack survives both
session teardown and individual crashes.

Health policy (deliberately conservative): a service is only considered hung
after ``HUNG_MISSES`` *consecutive* failed probes. A single slow response -
the backend is busy answering an LLM call, or the machine is under load - must
never cost a restart, because restarting a healthy server is worse than
waiting.

Usage:
  python scripts/supervise_stack.py            # run in the foreground (Ctrl+C stops it)
  python scripts/supervise_stack.py --status   # one-off health report, no supervision
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import start_all as launcher  # noqa: E402  (path set up above)

LOG_DIR = REPO / "logs"
LOG_FILE = LOG_DIR / "supervisor.log"

#: Restart backoff for a service that keeps dying (seconds).
MIN_BACKOFF = 3
MAX_BACKOFF = 60
#: How often to probe. Cheap localhost GETs.
POLL_SECONDS = 8
#: Grace period after a spawn during which failed probes are ignored.
#: The backend imports the whole ML stack and needs ~45s to bind its port;
#: treating that as "down" used to spawn a second, third, ... copy.
START_GRACE = 70
#: Consecutive failed probes *after* the grace period before a live process is
#: treated as hung. 5 misses x 8s = ~40s of continuous unresponsiveness.
HUNG_MISSES = 5
#: Connect/read timeout for a probe. A hung server accepts the socket but never
#: answers, so the read timeout is what detects it.
PROBE_TIMEOUT = 5.0

_stopping = False


def log(message: str) -> None:
    """Append one timestamped line to logs/supervisor.log and to stdout."""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    try:
        print(line, flush=True)
    except (ValueError, OSError):
        pass  # stdout may be closed under the Task Scheduler
    try:
        LOG_DIR.mkdir(exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass  # logging must never take the stack down


def healthy(port: int, path: str) -> bool:
    """One HTTP probe, sharing the launcher's stdlib-only implementation.

    Delegating keeps a single definition of "healthy" and means the supervisor
    no longer needs ``requests`` installed in whichever interpreter runs it.
    """
    return launcher.healthy(port, path, timeout=PROBE_TIMEOUT)


def kill_tree(proc: object) -> None:
    """Kill a service *and its children*.

    The launcher starts each service through ``cmd.exe``, and on this machine
    the venv's ``python.exe`` re-execs the base interpreter. Killing only the
    tracked pid would orphan the real server, which then keeps the port bound
    and makes every restart fail with "address already in use" - so use
    taskkill /T to take the whole tree.
    """
    pid = getattr(proc, "pid", None)
    if pid:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=20,
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def build_plan() -> list[tuple]:
    """The four services: (name, port, probe path, argv, cwd)."""
    ollama = launcher.ollama_cmd()
    return [
        ("ollama", 11434, "/api/tags", [ollama, "serve"] if ollama else None, REPO),
        (
            "bank_api",
            3000,
            "/health",
            launcher.cmd_wrap("npm run start:api"),
            REPO / "postman-demo",
        ),
        (
            "frontend",
            5173,
            "/",
            launcher.cmd_wrap("npm run dev -- --host 127.0.0.1 --port 5173"),
            REPO / "web-app",
        ),
        (
            "backend",
            8000,
            "/health",
            # Spawned directly, never through `cmd /c`: a cmd.exe wrapper both
            # hid the interpreter's exit status and swallowed stdout, so the
            # crash that killed this service four times left an empty log.
            [
                r".venv\Scripts\python.exe",
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
            ],
            REPO,
        ),
    ]


def _handle_signal(signum, _frame) -> None:
    global _stopping
    _stopping = True
    log(f"Received signal {signum}; shutting down supervision.")


def do_status(plan: list[tuple]) -> int:
    log("CASHFLOW stack health:")
    all_up = True
    for name, port, path, _argv, _cwd in plan:
        up = healthy(port, path)
        all_up = all_up and up
        log(f"  {'UP  ' if up else 'DOWN'} {name:<9} http://127.0.0.1:{port}{path}")
    return 0 if all_up else 1


def start_service(name: str, argv: list[str], cwd: Path, env: dict) -> object:
    """Spawn one service and record the fact in the supervisor log."""
    proc = launcher.spawn(name, argv, cwd, env)
    log(f"started {name} (pid={proc.pid})")
    return proc


def supervise() -> int:
    plan = build_plan()
    env = launcher.build_env()
    LOG_DIR.mkdir(exist_ok=True)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    log("=" * 70)
    log(f"Supervisor started (pid={os.getpid()}). Repo: {REPO}")
    skipped = [n for n, _p, _pa, argv, _c in plan if argv is None]
    if skipped:
        log(f"WARNING: no binary found for {', '.join(skipped)}; skipped.")

    # Per-service runtime state.
    state = {
        name: {
            "proc": None,      # Popen of the cmd.exe we own, if any
            "misses": 0,       # consecutive failed probes (after the grace period)
            "backoff": MIN_BACKOFF,
            "ready": False,    # have we already logged "healthy"?
            "next_try": 0.0,   # epoch until which we must not respawn
            "spawned_at": 0.0, # epoch of the last spawn (boot grace starts here)
            "bound_warned": False,  # have we already warned about a taken port?
        }
        for name, _port, _path, argv, _cwd in plan
        if argv is not None
    }

    while not _stopping:
        now = time.time()
        for name, port, path, argv, cwd in plan:
            if argv is None:
                continue
            st = state[name]
            proc = st["proc"]

            # 1. Did a service we own exit?
            if proc is not None and proc.poll() is not None:
                log(
                    f"{name} exited (code={proc.returncode}); "
                    f"restarting in {st['backoff']}s"
                )
                st["proc"] = None
                st["ready"] = False
                st["misses"] = 0
                st["spawned_at"] = 0.0
                st["next_try"] = now + st["backoff"]
                st["backoff"] = min(st["backoff"] * 2, MAX_BACKOFF)
                proc = None

            # 2. Probe it.
            up = healthy(port, path)
            if up:
                st["misses"] = 0
                st["backoff"] = MIN_BACKOFF
                st["next_try"] = 0.0
                st["bound_warned"] = False
                if not st["ready"]:
                    st["ready"] = True
                    owner = "supervised" if st["proc"] else "external"
                    log(f"{name} is healthy on port {port} ({owner}).")
                continue

            # Still inside its boot window: a slow start is not a failure.
            if st["proc"] is not None and now < st["spawned_at"] + START_GRACE:
                continue

            st["misses"] += 1

            # 3. A process we own that stays unreachable is genuinely hung.
            #    Only after many consecutive misses - a busy server is not hung.
            if st["proc"] is not None and st["misses"] >= HUNG_MISSES:
                log(
                    f"{name} unreachable {st['misses']}x in a row; "
                    f"killing pid={st['proc'].pid}"
                )
                kill_tree(st["proc"])
                st["proc"] = None
                st["ready"] = False
                st["misses"] = 0
                st["spawned_at"] = 0.0
                st["next_try"] = now + MIN_BACKOFF
                st["backoff"] = MIN_BACKOFF
                continue

            # 4. Bring it back - but never while we already own a live process.
            if st["proc"] is not None:
                continue
            if now < st["next_try"]:
                continue
            # Someone else already holds the port. Spawning another copy can
            # only fail to bind (WinError 10048), exit 1, and spawn again.
            if launcher.port_listening(port):
                if not st.get("bound_warned"):
                    log(
                        f"{name} port {port} is bound by an unmanaged process that "
                        f"is not answering; not spawning a duplicate. "
                        f"Run `python start_all.py --stop` if this persists."
                    )
                    st["bound_warned"] = True
                st["next_try"] = now + 30
                continue
            try:
                st["proc"] = start_service(name, argv, cwd, env)
                st["ready"] = False
                st["misses"] = 0
                st["spawned_at"] = now
                st["bound_warned"] = False
            except Exception as exc:  # noqa: BLE001 - supervisor must not die
                log(f"FAILED to spawn {name}: {exc!r}")
                st["next_try"] = now + min(st["backoff"], MAX_BACKOFF)
                st["backoff"] = min(st["backoff"] * 2, MAX_BACKOFF)

        time.sleep(POLL_SECONDS)

    log("Stopping supervised services...")
    for name, st in state.items():
        if st["proc"] is not None:
            kill_tree(st["proc"])
            log(f"  stopped {name}")
    return 0


def _capture_streams() -> None:
    """Send stdout/stderr to a file when there is no console.

    Under the Task Scheduler the process has no console, so an unexpected
    traceback would otherwise be discarded and the task would just report
    exit code 1 with no explanation.
    """
    try:
        LOG_DIR.mkdir(exist_ok=True)
        handle = (LOG_DIR / "supervisor.out").open(
            "a", encoding="utf-8", errors="replace", buffering=1
        )
        sys.stdout = handle
        sys.stderr = handle
    except OSError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Supervise the CASHFLOW stack")
    parser.add_argument("--status", action="store_true", help="print health and exit")
    args = parser.parse_args()
    _capture_streams()
    try:
        if args.status:
            return do_status(build_plan())
        return supervise()
    except Exception:  # noqa: BLE001 - a crash here takes the whole stack down
        log("FATAL: supervisor crashed\n" + traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
