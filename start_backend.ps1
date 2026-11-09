$projectRoot = $PSScriptRoot

# Prefer the project venv, then the historical fallbacks.
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (!(Test-Path $python)) { $python = Join-Path $projectRoot 'venv\Scripts\python.exe' }
if (!(Test-Path $python)) { $python = Join-Path $projectRoot 'banking-agent\.venv\Scripts\python.exe' }
if (!(Test-Path $python)) {
    throw 'No project virtual environment was found. Create one, then install requirements.txt.'
}

Set-Location $projectRoot

# okgate spawns its bank upstream with the bare command `python` (see
# banking-agent/okgate.yaml). Put the gate venv first on PATH so that child
# resolves to the interpreter that actually has bank2ai/fastmcp installed.
$gateVenv = Join-Path $projectRoot 'banking-agent\.venv\Scripts'
if (Test-Path (Join-Path $gateVenv 'python.exe')) {
    $env:PATH = "$gateVenv;$env:PATH"
}

# The signing key is encrypted with KEY_PASSPHRASE. Read the same value from
# app/.env instead of hard-coding a different one (load_dotenv will not
# override an existing process variable).
if (!$env:KEY_PASSPHRASE) {
    $envFile = Join-Path $projectRoot 'app\.env'
    if (Test-Path $envFile) {
        $match = Select-String -Path $envFile -Pattern '^KEY_PASSPHRASE=(.+)$' | Select-Object -First 1
        if ($match) { $env:KEY_PASSPHRASE = $match.Matches[0].Groups[1].Value.Trim() }
    }
}
if (!$env:KEY_PASSPHRASE) {
    throw 'KEY_PASSPHRASE is missing from app/.env. Create the key with app/scripts/generate_keys.py.'
}

& $python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
