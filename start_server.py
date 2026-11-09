"""Start the CASHFLOW backend and wait until it answers.

Path-independent replacement for the original script, which hard-coded a
different machine's checkout directory.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import requests

REPO = Path(__file__).resolve().parent

# Prefer the project venv; keep the historical fallbacks for older checkouts.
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
    for line in (REPO / "app" / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("KEY_PASSPHRASE="):
            env["KEY_PASSPHRASE"] = line.split("=", 1)[1].strip()
            break

proc = subprocess.Popen(
    [
        str(PYTHON), "-m", "uvicorn", "app.main:app",
        "--host", "127.0.0.1", "--port", "8000",
    ],
    cwd=REPO,
    env=env,
)

print("Backend server starting on http://127.0.0.1:8000")
# Ignore HTTP_PROXY/HTTPS_PROXY: localhost must never go through the proxy.
probe = requests.Session()
probe.trust_env = False
for _ in range(60):
    try:
        r = probe.get("http://127.0.0.1:8000/health", timeout=2)
        if r.status_code == 200:
            print("Backend ready!")
            break
    except requests.RequestException:
        pass
    if proc.poll() is not None:
        print(f"Backend exited with code {proc.returncode}")
        sys.exit(1)
    time.sleep(1)
else:
    print("Backend failed to start within 60s")
    proc.terminate()
    sys.exit(1)

print()
print("=== FastAPI Backend Running on http://127.0.0.1:8000 ===")
print("Docs: http://127.0.0.1:8000/docs")
print("Press Ctrl+C to stop server.")
print()

try:
    proc.wait()
except KeyboardInterrupt:
    print("\nShutting down backend server...")
    proc.terminate()
    proc.wait()
