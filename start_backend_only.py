"""Start only the CASHFLOW backend, using paths relative to this file."""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent

PYTHON = REPO / ".venv" / "Scripts" / "python.exe"
if not PYTHON.exists():
    PYTHON = REPO / "venv" / "Scripts" / "python.exe"
if not PYTHON.exists():
    PYTHON = REPO / "banking-agent" / ".venv" / "Scripts" / "python.exe"
if not PYTHON.exists():
    sys.exit("No project virtual environment found. Create one and install requirements.txt.")

env = {**os.environ}
# Keep all localhost traffic (bank API, Ollama, health probes) off any proxy.
for var in ("NO_PROXY", "no_proxy"):
    current = env.get(var, "")
    if "127.0.0.1" not in current:
        env[var] = (current + "," if current else "") + "127.0.0.1,localhost"
# okgate spawns `python -m banking_agent.bank.server`; make that resolve to
# the gate venv, which is the interpreter with bank2ai/fastmcp installed.
gate_venv = REPO / "banking-agent" / ".venv" / "Scripts"
if (gate_venv / "python.exe").exists():
    env["PATH"] = str(gate_venv) + os.pathsep + env.get("PATH", "")
if not env.get("KEY_PASSPHRASE"):
    env_file = REPO / "app" / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("KEY_PASSPHRASE="):
                env["KEY_PASSPHRASE"] = line.split("=", 1)[1].strip()
                break

print("Starting backend server...")
proc = subprocess.Popen(
    [
        str(PYTHON), "-m", "uvicorn", "app.main:app",
        "--host", "127.0.0.1", "--port", "8000",
    ],
    cwd=REPO,
    env=env,
)

print("Backend server PID:", proc.pid)
print("Backend URL: http://127.0.0.1:8000")
print("Press Ctrl+C to stop the server.")

try:
    proc.wait()
except KeyboardInterrupt:
    proc.terminate()
    proc.wait()
