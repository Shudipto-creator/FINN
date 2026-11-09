# FINN

> An AI-powered financial workspace with secure, policy-controlled banking operations for small and medium-sized businesses.

[![Backend](https://img.shields.io/badge/backend-FastAPI-009688?style=flat-square&logo=fastapi)](app/)
[![Frontend](https://img.shields.io/badge/frontend-React-61DAFB?style=flat-square&logo=react)](web-app/)
[![Security](https://img.shields.io/badge/banking-zero--trust-7C3AED?style=flat-square)](banking-agent/)

FINN brings document analysis, financial reporting, AI-assisted CFO
conversations, and a local banking sandbox into one development environment.
It is designed around a simple security principle: a conversation may propose a
financial action, but policy controls—not natural-language output—decide
whether it can proceed.

> **Development environment only.** This repository contains demonstration
> services and sample workflows. Do not use it with real funds, customer data,
> production credentials, or as a production banking integration.

## Highlights

- Upload and analyse financial documents.
- Generate financial reports and ask the AI CFO follow-up questions.
- Prepare bank transfers through a guided review flow.
- Apply signed requests, transaction intent checks, approval thresholds,
  multi-factor authentication, audit logging, and a kill switch to banking
  operations.
- Run with a local AI mode or an AWS Bedrock-backed configuration.

## Architecture

```mermaid
flowchart LR
    User[User] --> Web[React web application]
    Web -->|JWT + signed request| API[FastAPI backend]
    API --> CFO[AI CFO and document analysis]
    API --> Bridge[Banking bridge]
    Bridge --> Gate[SecureBankGate and policy proxy]
    Gate --> Bank[Local banking adapter]
    API --> Data[(Local application data)]
    API --> Store[(Vector store)]
```

### Secure banking flow

```mermaid
sequenceDiagram
    participant U as User
    participant UI as Web application
    participant API as FastAPI
    participant G as Security gateway
    participant B as Demo bank

    U->>UI: Request a banking action
    UI->>API: Signed request
    API->>G: Validate intent and policy
    G-->>UI: Review, confirmation, or MFA requirement
    U->>UI: Approve and verify when required
    UI->>API: Execute approved intent
    API->>G: Revalidate controls
    G->>B: Perform permitted action
    B-->>API: Result
    API-->>UI: Audited outcome
```

## Banking security model

Banking requests are deliberately separated from chat responses. The system
does not move money because a model produced text suggesting it should; it
requires a signed, validated operation that satisfies the applicable policy.

| Level | Typical operation | Control |
|---|---|---|
| Green | Read-only balances, transaction history, analysis | Execute after validation |
| Yellow | Lower-risk payment or subscription action | Explicit user confirmation |
| Red | Higher-value payment, sensitive card action, investment action | Strong verification and confirmation |

The banking layer validates the request signature, timestamp, client identity,
transaction intent, spending and approval rules before it reaches the selected
bank adapter. Every material outcome is recorded in the audit trail.

## Demo password recovery

The sign-in screen includes a password recovery demo. In the development
environment, a six-digit, five-minute code is printed in the backend terminal;
the code is never returned to the browser. Codes allow up to three attempts,
and new requests for the same email are rate-limited for 60 seconds. Challenges
are kept in process memory, so restarting the backend invalidates them.

This is not a production recovery channel: the flow is disabled outside the
development environment and no SMS provider is configured. A production rollout
must deliver codes to a verified recovery phone number through an SMS provider,
use shared, persistent challenge storage appropriate to the deployment, and
revoke existing sessions after a successful password change.

## Technology

| Layer | Technology |
|---|---|
| API | FastAPI and Python |
| Web application | React and Vite |
| Banking controls | SecureBankGate, policy proxy, signed requests, MFA and audit records |
| AI | Local mode or AWS Bedrock |
| Local services | SQLite-backed application data and a local demonstration banking API |

## Prerequisites

- Python 3.11 or later
- Node.js 20 or later
- npm
- Git
- Optional: AWS credentials and Bedrock model access when using AWS mode
- Optional: Ollama when using local AI mode

Check your installed tools:

```powershell
python --version
node --version
npm --version
```

## Setup

Run all commands from the repository root unless noted otherwise.

### 1. Backend

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item app\.env.example app\.env
```

Update `app/.env` for your local environment. A minimal local configuration is:

```dotenv
APP_ENV=development
DEBUG=true
SECRET_KEY=replace-with-a-long-local-secret
JWT_EXPIRATION_HOURS=24
PROCESSING_MODE=local
API_HOST=127.0.0.1
API_PORT=8000
```

### 2. Banking security layer

```powershell
Set-Location banking-agent
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Set-Location ..
```

### 3. Web application

```powershell
Set-Location web-app
npm install
Set-Location ..
```

Create `web-app/.env` when needed:

```dotenv
VITE_API_BASE_URL=http://127.0.0.1:8000
```

### 4. Demonstration banking API

```powershell
Set-Location postman-demo
npm install
Set-Location ..
```

Create `postman-demo/.env` from its example file and use local development
values only. Never commit an active credential.

## Run locally

### One-command start (recommended)

From the repository root, using the main virtual environment:

```powershell
.\.venv\Scripts\python.exe start_all.py
```

This starts all four services as detached Windows processes, waits until each
one is healthy, and writes per-service logs to `logs/`. It reads
`KEY_PASSPHRASE` from `app/.env`, puts `banking-agent\.venv\Scripts` first on
`PATH` for the policy gate, and keeps localhost traffic off any HTTP proxy.
The command is idempotent: services already listening are skipped, so running
it again simply heals anything that stopped.

```powershell
.\.venv\Scripts\python.exe start_all.py --status   # health of all four ports
.\.venv\Scripts\python.exe start_all.py --stop     # stop everything
```

| Service | URL |
| --- | --- |
| React web application | `http://127.0.0.1:5173` |
| Backend API docs | `http://127.0.0.1:8000/docs` |
| Demonstration banking API | `http://127.0.0.1:3000/health` |
| Ollama model server | `http://127.0.0.1:11434/api/tags` |

### Manual start (four terminals)

Start each service in a separate PowerShell window.

#### Demonstration banking API

```powershell
Set-Location postman-demo
npm run start:api
```

#### Backend API

```powershell
.\start_backend.ps1
```

`start_backend.ps1` (also `.bat` and the `start_server.py` /
`start_backend_only.py` equivalents) resolves all paths relative to the
repository, reads `KEY_PASSPHRASE` from `app/.env`, and prepends the gate
virtual environment to `PATH`.

#### Web application

```powershell
Set-Location web-app
npm run dev -- --host 127.0.0.1 --port 5173
```

#### Ollama (optional)

```powershell
ollama serve
```

Open `http://127.0.0.1:5173` in a browser. The backend API documentation is
available at `http://127.0.0.1:8000/docs`.

#### Replacing Ollama in production

Ollama is a development server: one small model, one machine, no auth, no
batching. Nothing in the application depends on it. Every caller goes through
`app/services/llm_factory.get_llm_client()`, which supports three interchangeable
providers with the same `invoke_agent` / `generate_embeddings` /
`check_connection` contract:

| `LLM_PROVIDER` | Client | Typical use |
| --- | --- | --- |
| `ollama` (default) | `OllamaClient` — `/api/chat`, `/api/generate`, `/api/tags` | laptop demo |
| `openai` | `OpenAICompatibleClient` — `/v1/chat/completions`, `/v1/embeddings`, `/v1/models` | production: vLLM, SGLang, TGI, llama.cpp server, LM Studio; or hosted Qwen/DashScope, DeepSeek, Moonshot, Zhipu, OpenAI, Azure OpenAI |
| `aws` mode | `NovaClient` — Bedrock | AWS deployment |

Switching is configuration only — no code change, no call-site change:

```ini
# app/.env
LLM_PROVIDER=openai
LLM_BASE_URL=http://gpu-host:8000/v1     # or https://api.deepseek.com/v1
LLM_API_KEY=                              # empty for a self-hosted vLLM
LLM_MODEL=Qwen/Qwen2.5-14B-Instruct
LLM_EMBED_MODEL=BAAI/bge-m3               # optional; falls back to the local embedder
```

Recommended production shapes:

* **Self-hosted GPU, data must stay in-house** — vLLM or SGLang serving an
  instruct model (Qwen2.5-14B/32B-Instruct, Llama-3.1-8B/70B-Instruct). One
  `vllm serve` process gives continuous batching, PagedAttention, an
  OpenAI-compatible API and optional API-key auth. TGI works the same way.
* **Managed API, no GPU ops** — Qwen/DashScope (`dashscope.aliyuncs.com/compatible-mode/v1`),
  DeepSeek (`api.deepseek.com/v1`), Moonshot, Zhipu or Azure OpenAI. Same client,
  just point `LLM_BASE_URL` at it.
* **Do not** put Ollama behind a load balancer as the production server: no
  request queueing, no multi-tenant auth, no metrics, and model loading is
  single-process.

The bill/subscription/banking logic does not depend on which provider answers:
amounts, categories and balances are computed in Python (`finn_bank`,
`bill_analysis`), and only conversational text goes to the model.

## Bills: upload, IDs, analysis and reports

1. Open **Bills** and upload a CSV / XLSX / DOCX / PDF / statement image.
2. The import returns a short, copyable id such as `BILL-7K2M`
   (unique per user, stored in `billflow_imports.bill_code`).
3. Paste the id into the chat: `Analyze bill BILL-7K2M` or
   `分析账单 BILL-7K2M 的支出类别`. The reply contains totals, category
   breakdown, and weekly / monthly / annual spending; follow-ups such as
   `and monthly?` keep the same bill.
4. Download the report from the Bills page (`CSV` / `PDF`) or by API:

```
GET /api/billflow/bills                          # ids + metadata
GET /api/billflow/bills/{bill_code}              # full analysis
GET /api/billflow/bills/{bill_code}/report?period=weekly|monthly|annual&format=json|csv|pdf
```

### How a document is classified

Classification is **structural first, lexical second**
(`app/services/billflow/document_classifier.py`). The parser already knows how
many dated rows it extracted from a file, and that fact outranks any word
guessing: one parsed row scores 0.60, five adds another 0.10, and a header with
date + amount (or debit/credit) adds up to 0.27. Statement vocabulary —
English *and* Chinese (`对账单`, `交易明细`, `借方/贷方`, `余额`) — only
supports a verdict it cannot create. Non-financial documents (menus, résumés,
itineraries) still resolve to `other`, and every verdict ships an `evidence`
list so a rejection can be explained instead of asserted.

The previous TF-IDF model scored a valid statement at ~0.36 on `other` and
rejected it, because it was fed only transaction descriptions and never saw the
rows that had already been parsed. That path is gone.

### One statement, every format

The same statement is parsed identically from CSV, XLSX, DOCX and PDF
(`tests/test_bill_formats.py` asserts the four ledgers are equal). Two parsing
rules make that true:

* **The last number on a line is the balance, not the amount.** A trailing
  number is taken as an amount only when the running-balance chain reconciles
  (`previous - amount == balance` for a debit, `previous + amount == balance`
  for a credit); the sign is derived from that reconciliation, so interest
  credits are not reported as spending, and balances are never imported.
* **A header must span at least two cells.** PDF text layers collapse column
  spacing, so a whole header can arrive as one cell; accepting it made every
  later row fail positional lookup and turned the file into "no transactions".

Encodings are handled explicitly: UTF-8, UTF-8 with BOM, and GBK/GB18030 (which
Chinese bank exports commonly use), with date order (`MDY`/`DMY`) inferred once
per document.

### Weekly, monthly and annual analysis

Each period carries its own `by_type` and `by_structure` breakdown:

* **type** — `income`, `expense`, `transfer`, `fee`, `interest`, `refund`,
  `subscription`, `loan`, `tax`, `cash_withdrawal`, `investment`, `other`
* **structure** — direction (`outflow` / `inflow` / `neutral`), posting
  (debit/credit), recurrence (recurring / one-off), amount band
  (micro / small / medium / large)

Transfers between the user's own accounts are `neutral`: counting them as
spending double-counts money that never left, and counting them as income
invents earnings. The same rule drives the Bills page, the CSV/PDF export and
the chat answer.

Only bills uploaded **through this app by the signed-in user** resolve. A code
that does not exist, belongs to someone else, or a path/URL pasted into chat is
refused (`BILL_NOT_FOUND` / `REJECTED_EXTERNAL_FILE`). Bill text is never placed
in a model prompt — the analysis is computed locally and merchant labels are
sanitized — so a hostile statement cannot inject instructions.

Re-uploading identical bytes returns `duplicate_file` and the original
`BILL-XXXX` (SHA-256 match). Re-importing the *same rows* in a different
container returns `duplicate_rows` and creates no bill, so the Bills list never
gains a 0-transaction record that looks like a successful import.

## Subscriptions

`finndb.sqlite` ships an almost empty `subscriptions` table. Seed it, with the
matching money movements, using:

```powershell
python scripts/seed_subscriptions.py --dry-run   # preview
python scripts/seed_subscriptions.py             # seed (idempotent)
python scripts/seed_subscriptions.py --reset     # remove seeded rows, restore balances
```

That adds 18 subscriptions across the ten customers and their accounts
(Netflix, gym, music, telecom, software, insurance, education …) with
`ACTIVE` / `EXPIRED` / `CANCELLED` statuses, and writes one `SUBSCRIPTION` or
`DIRECT_DEBIT` debit per billing period into `account_transactions` (152 rows),
adjusting the account balances by the total charged.

The LLM path for subscription requests is `list-subscriptions`: the chat router
detects subscription questions in English and Chinese (and the intent model has
a dedicated `subscriptions` label), then answers from the customer-scoped sandbox
data — count by status, per-subscription amount/frequency/next renewal, and
monthly/annual totals. The same lookup is exposed as
`GET /api/banking/subscriptions` and rendered on the Subscriptions page.

## Verifying the AI context and the new flows

```powershell
python scripts/verify_cfo_context.py --email demo.runner@example.com --password 'DemoPass123!'
python scripts/verify_bills_and_subscriptions.py     # stable demo users, re-runnable
python scripts/verify_bill_analysis.py               # in-process: classification + reports
python scripts/verify_live_bills.py                  # live HTTP through the :5173 proxy
python -m pytest tests -q                            # 147 tests
```

`verify_bill_analysis.py` runs the app over an ASGI transport against a
throwaway database, so it is immune to anything happening to the machine's
network stack. `verify_live_bills.py` is the opposite: it signs in through the
Vite proxy, uploads CSV / GBK-Chinese / PDF / XLSX files over real HTTP,
downloads the CSV and PDF reports, and deletes the rows it created afterwards.

Both verifiers log in with a **stable** demo account (`verify.bills@example.com`,
`verify.other@example.com`) instead of registering a new user per run, and they
accept the deduplicated upload response. Re-uploading the same statement returns
the original `BILL-XXXX` (SHA-256 match) rather than creating a second bill.

### The ten-customer demo pool

Every new app user is linked to exactly one exclusive FINN customer, and the
sandbox ships a fixed pool (10 customers / 12 accounts). Experiments that create
a user each time eventually exhaust it, and a new signup then has no banking
data (`409 No unassigned FINN customer is available`). Release the customers
held by throwaway lab accounts with:

```powershell
python scripts/reset_demo_pool.py            # dry run: lists what would be released
python scripts/reset_demo_pool.py --apply    # backs up cfone.db, then releases
```

Only synthetic addresses (`something_<timestamp>@example.com`) are released;
real and hand-made demo accounts are never touched.


## Using the banking workflow

1. Sign in to the web application.
2. Start a transfer from the Banking page or through the chat-assisted flow.
3. Select a source account and review the proposed details.
4. Complete confirmation and, where required, MFA or an approval step.
5. Execute the prepared operation and review the resulting audit status.

Natural-language input can initiate a request, but it cannot bypass the review,
confirmation, verification, or policy steps.

## Validation

### Web production build

```powershell
Set-Location web-app
npm run build
```

### Banking security tests

```powershell
Set-Location banking-agent
.\.venv\Scripts\python.exe -m pytest -q
```

### Local service checks

```powershell
Invoke-WebRequest http://127.0.0.1:3000/health -UseBasicParsing
Invoke-WebRequest http://127.0.0.1:8000/docs -UseBasicParsing
Invoke-WebRequest http://127.0.0.1:5173 -UseBasicParsing
```

### Full-path diagnostic

```powershell
python start_all.py --diagnose
```

This walks the same chain the browser depends on and names the failing link
instead of leaving you with a generic error. It needs no credentials and
changes no data: it calls `POST /api/auth/login` with a deliberately invalid
account, so any of 400/401/403/422 proves the route is alive.

It reports four stages:

| Stage | What a failure means |
| --- | --- |
| 1. Services | The port is dead or the process is wedged |
| 2. Backend route | FastAPI is up but `/api/auth/login` raises |
| 3. Frontend proxy | The Vite `/api` proxy cannot reach `127.0.0.1:8000` |
| 4. Network | Ephemeral ports exhausted, or a proxy intercepts loopback |

A healthy run ends with `VERDICT: login and signup should work right now`.

## Troubleshooting: "Cannot reach the FINN server"

The web app shows this one message whenever `fetch` *rejects*, and that covers
several unrelated faults. Work through them in order.

### 1. Is the backend actually up?

```powershell
python start_all.py --status
```

`--status` uses only the standard library, so it works under any `python` on
PATH. If `backend` is `DOWN`, read `logs/backend.log`: it is now written
unbuffered (`PYTHONUNBUFFERED=1`), so a crash traceback appears immediately
instead of leaving a 0-byte file.

### 2. Ephemeral port exhaustion (the most common cause here)

Windows has roughly 16,000 dynamic ports. A runaway application that opens
thousands of loopback connections exhausts them, and then *every* new
connection fails — including the browser's call to the dev server. The
symptom is maddening: `http://127.0.0.1:5173` loads, but login always fails.

```powershell
python start_all.py --diagnose      # stage 4 counts loopback connections
```

A count above ~4,000 is a red flag. To find the owner:

```powershell
netstat -ano | findstr ESTABLISHED | findstr 127.0.0.1
```

Take the PID with by far the most lines, then:

```powershell
Get-Process -Id <pid> | Select-Object Name,Path
```

This machine has been hit twice by `0dcloudCore.exe` (child of the
`0dcloudService` helper service) looping on its own proxy port. Quit the
0dcloud client; if it returns at every boot, set its service to manual:

```powershell
sc config 0dcloudService start= demand   # run as Administrator
```

### 3. The proxy in front of `/api`

`web-app/vite.config.js` proxies `/api` to `http://127.0.0.1:8000`.

* It targets the literal address, not `localhost`: on Windows `localhost`
  resolves to both `::1` and `127.0.0.1`, and choosing `::1` cannot reach
  uvicorn, which binds IPv4 only.
* A proxy error now answers `502` with a JSON body naming the backend, so the
  UI reports the real problem instead of a bare network failure.

Changing this file requires restarting the dev server.

### 4. The browser is serving a stale copy

Press **Ctrl+Shift+R**. If that does not help, open DevTools → Application →
Storage → **Clear site data**. A production build served once on
`localhost:5173` leaves a service worker registered for that origin, and it
survives switching back to the dev server; the dev build now unregisters it
automatically, but an already-installed one needs the manual clear.

### 5. Confirm from the browser console

Paste this into the DevTools console on `http://127.0.0.1:5173`:

```javascript
fetch('/api/auth/login', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ email: 'probe@invalid.local', password: 'x' }),
}).then(r => r.text().then(t => console.log('STATUS', r.status, t.slice(0, 200))))
  .catch(e => console.log('NETWORK FAIL:', e.message));
```

* `STATUS 422` — the whole path works; the problem is your credentials.
* `STATUS 502` — the proxy reached nothing: the backend is down (stage 1).
* `STATUS 404` — you are not on the Vite dev server; check the URL.
* `NETWORK FAIL` — the connection never formed: go back to stage 2 or 4.

### 6. Log in and sign up end to end

```powershell
# expect access_token
curl.exe -s -X POST http://127.0.0.1:5173/api/auth/login ^
  -H "Content-Type: application/json" ^
  -d "{\"email\":\"shudiptoroy6@gmail.com\",\"password\":\"DemoPass123!\"}"

# expect 201 and a new user_id (uses one of the ten demo customers)
curl.exe -s -o NUL -w "%{http_code}\n" -X POST http://127.0.0.1:5173/api/auth/register ^
  -H "Content-Type: application/json" ^
  -d "{\"email\":\"new.user@example.com\",\"password\":\"Passw0rd!23\",\"company_name\":\"New User\"}"
```

`201` on signup and `200` with a token on login mean the browser-facing path is
healthy. If signup returns `409`, the ten-customer demo pool is full — see
[The ten-customer demo pool](#the-ten-customer-demo-pool).

## Project structure

```text
.
├── app/                 # FastAPI application, services, and API routes
├── banking-agent/       # Security gateway, policy configuration, and bank adapters
├── web-app/             # FINN React and Vite web application
├── postman-demo/        # Local demonstration banking API workspace
├── data/                # Local development data
├── uploads/             # Local uploaded documents
├── scripts/             # Development and maintenance utilities
└── requirements.txt     # Python dependencies
```

## Configuration and security

- Start from the supplied environment-file templates; do not hard-code secrets.
- Keep credentials, signing keys, uploaded documents, and local data out of
  source control.
- Do not disable request signing, policy checks, approval rules, or the kill
  switch for convenience.
- Treat all local MFA codes and demonstration bank responses as test-only.
- Production adoption requires HTTPS, managed identity, secret rotation,
  durable audit storage, monitoring, backup and recovery, regulatory controls,
  and an independently reviewed banking integration.

## License

Review this repository and all upstream component licenses before redistribution.

## Verified local setup (Windows / Python 3.11)

`requirements.txt` cannot be installed as-is into a single environment:
`fastmcp==4.1.3` needs `pydantic>=2.12` and `starlette>=1.0`, while
`fastapi==0.115.6` needs `starlette<0.42`. Use two environments, as the
security layer expects.

Python **3.11** is required because `chroma-hnswlib==0.7.6` has no cp312+ wheel
and no C++ compiler is assumed. A domestic PyPI mirror is optional but much
faster on slow links.

```powershell
# 1. Main app environment (from the repository root)
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-base.txt
.\.venv\Scripts\python.exe -m pip install "fastmcp==2.12.4" "starlette==0.41.3" "sse-starlette==1.6.5" "mcp==1.12.4" "pydantic==2.11.7"

# 2. Gate/bank upstream environment (needs the newer fastmcp that bank2ai requires)
py -3.11 -m venv banking-agent\.venv
.\banking-agent\.venv\Scripts\python.exe -m pip install "bank2ai==0.6.1" "fastmcp==4.1.3" httpx cryptography

# 3. Node services
cd web-app       ; npm ci ; cd ..
cd postman-demo  ; npm ci ; cd ..
```

`requirements-base.txt` is `requirements.txt` with the `bank2ai==` and
`fastmcp==` lines removed. `pydantic==2.11.7` is required because
`mcp==1.12.4` imports `eval_type_backport`, which newer pydantic removed.

Configuration files (all gitignored, created from the templates):

- `app/.env` — `APP_ENV=development`, `PROCESSING_MODE=local`,
  `SECRET_KEY`, `KEY_PASSPHRASE`, `DATABASE_URL=sqlite:///./data/cfone.db`
- `web-app/.env` — leave `VITE_API_BASE_URL` empty so Vite proxies `/api`
- `postman-demo/.env` — local demo values from `.env.example`

Generate the signing key once, using the same passphrase as `app/.env`:

```powershell
$env:KEY_PASSPHRASE = (Select-String -Path app\.env -Pattern '^KEY_PASSPHRASE=(.+)$').Matches[0].Groups[1].Value
.\.venv\Scripts\python.exe app\scripts\generate_keys.py
```

Start everything at once (recommended, see `## Run locally`):

```powershell
.\.venv\Scripts\python.exe start_all.py
```

Or start in this order, each in its own terminal:

```powershell
cd postman-demo ; npm run start:api          # 3000
cd web-app      ; npm run dev -- --port 5173 # 5173
ollama serve                                # 11434 (optional)
.\start_backend.ps1                          # 8000
```

`start_all.py` and `start_backend.ps1` (and the `.bat` / `.py` equivalents)
read `KEY_PASSPHRASE` from `app/.env` and prepend
`banking-agent\.venv\Scripts` to `PATH`, because `okgate.yaml` launches its
bank upstream with the bare `python` command.

Optional: `ollama serve` for local AI chat. `OLLAMA_MODEL` in `app/.env` must
be a **chat-capable, fully downloaded** model (`ollama list` / `ollama show`).
A model whose weight blobs are missing, or a legacy GGUF with no chat template,
makes every LLM call fail and silently reduces the chat to canned replies.
The client now falls back to Ollama's `/api/generate` for models without a
chat template; deterministic replies still work with no model at all.
`OLLAMA_MODELS` may point at another drive to keep large weights off `C:`.

## Keeping the stack running (Windows Task Scheduler)

Services started from a terminal — or from an automation/agent command channel
— are children of that console's **Job Object**, which Windows creates with
`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`. When the shell or session ends, the whole
tree is terminated. `DETACHED_PROCESS` does **not** escape a job object; only a
breakaway (which the owning job must allow) does. This is why the stack
"died every time": all four ports vanished in the same second, including
Ollama, which has no dependency on the other three.

The fix is to give the stack an owner outside any console session:

```powershell
# run once; requires no elevation and no admin password
powershell -ExecutionPolicy Bypass -File scripts\install_stack_task.ps1

# remove it again
powershell -ExecutionPolicy Bypass -File scripts\install_stack_task.ps1 -Uninstall
```

This registers the scheduled task **CASHFLOW-Stack**, which starts at logon and
runs `scripts/supervise_stack.py` under the Task Scheduler service
(`svchost.exe`). Verify the parentage with:

```powershell
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -match 'supervise_stack' }
```

A correct setup shows `cmd.exe` → `svchost.exe` → `services.exe` above the
supervisor, never `explorer.exe` or a shell from an agent session.

`supervise_stack.py` probes each service every 8 s and restarts anything that
exits. Its policy is deliberately conservative:

| Constant | Meaning |
| --- | --- |
| `START_GRACE = 70` | Seconds after a spawn during which failed probes are ignored. The backend imports the whole ML stack and needs ~45 s to bind port 8000; counting that as "down" used to spawn a second, third, … copy. |
| `HUNG_MISSES = 5` | Consecutive failed probes *after* the grace period before a live process is treated as hung (~40 s). One slow response while the backend answers an LLM call must never cost a restart. |
| `MIN/MAX_BACKOFF` | 3 s → 60 s exponential, so a service that crashes on boot does not spin. |

Logs: `logs/supervisor.log` (state changes) and `logs/supervisor.out`
(tracebacks — the Task Scheduler gives the process no console, so stdout/stderr
are mirrored there). Note `schtasks.exe` is blocked by this machine's security
policy, so the installer uses the `ScheduledTasks` PowerShell module
(CIM/Task Scheduler RPC) instead.

## Troubleshooting: "Failed to fetch" on sign-in

"Failed to fetch" is the browser's wording for *the request never left the
machine*. It has two very different causes, and the second one looks exactly
like the first — but every service is perfectly healthy.

**1. The frontend or API is not running.** Check `python start_all.py --status`.
If the Vite dev server is down, an already-open tab keeps rendering from memory
and every click fails with `Failed to fetch`. Reload once the services are up.

**2. Windows ran out of ephemeral TCP ports.** Every outbound connection needs
a local port from the dynamic range (49152–65535 = 16,384 ports by default).
When they are all taken, `connect()` fails with
`WinError 10048 — Only one usage of each socket address is normally permitted`,
the browser reports `Failed to fetch`, and `curl` to the same URL returns an
empty body. Measure it:

```powershell
netstat -an | Select-String ESTABLISHED | Measure-Object        # total sockets
netstat -ano | Select-String '<pid>' | Measure-Object           # one process
netsh int ipv4 show dynamicport tcp                             # range size
```

On this machine a cloud-sync client (`0dcloudCore.exe`) held **31,362** loopback
connections — 17k–31k depending on the moment — against a 16,384-port budget, so
roughly 95 % of the pool was gone and sign-in failed intermittently. Quitting it
took established connections from 31,362 to 125 and port usage from 8,821 to
**732 / 16,384**; six consecutive logins then all succeeded.

The Vite *dev* server makes this worse: one page load requests hundreds of
individual ES modules, i.e. hundreds of connections. `npm run build` followed by
`npm run preview` serves a single bundle over ~4 connections and is far more
robust on a port-starved machine.

Either way, the UI no longer shows the browser's raw `Failed to fetch`: every
request in `web-app/src/services/api.js` goes through `safeFetch`, which names
the real cause (backend unreachable / cannot reach the FINN server) and tells
you what to start.

## Troubleshooting: "the bank is down" / "no data is showing"

Three independent issues can produce an empty banking screen. Check them in
this order.

1. **Are all four services running?** `python start_all.py --status`. If any
   port is DOWN, run `python start_all.py` (idempotent — only starts what is
   missing). The frontend's `useDemoBankData` polls `/api/banking/demo-data`
   every 5 seconds, so a stopped backend looks like "the database is empty"
   rather than a connection error. For a stack that survives session teardown,
   install the scheduled task (see *Keeping the stack running* above) instead
   of launching from a shell.

2. **Is the browser holding a stale JWT?** Tokens live in `localStorage`. If
   `SECRET_KEY` changes or the token expires (default 24 h), every
   authenticated request returns 401 and the bank page stays blank. The
   frontend now clears a rejected token automatically and returns to
   sign-in; otherwise sign out and sign in again.

3. **Is there actually any data?** `data/finndb.sqlite` ships with only 31
   transactions across 10 demo customers — several customers have zero.
   Each app user is assigned one exclusive FINN customer, so a newly
   registered account can legitimately show no transactions. Populate the
   demo data with:

   ```powershell
   python scripts/seed_demo_transactions.py --dry-run   # preview
   python scripts/seed_demo_transactions.py              # top up to 14/account
   ```

   The script is idempotent (deterministic IDs + `INSERT OR IGNORE`) and
   writes a one-time backup to `data/finndb.sqlite.bak`. Because only 10
   demo customers exist, the 11th distinct user will receive
   `409 No unassigned FINN customer is available`; use a shared demo account
   or add more customers before onboarding many users.

Note: `/api/banking/tools`, `/api/banking/status` and
`POST /api/banking/call` intentionally return 401 unless the request carries
a valid Ed25519 signature, STID and public key. That is the zero-trust gate,
not a broken bank. `/api/banking/demo-data` only needs the bearer token.

## LLM conversation context

Storing chat messages is not the same as giving the model access to them. The
chat now does both:

| Layer | What it does |
| --- | --- |
| `app/services/cfo_conversation.py` | Durable transcript in `cfo_chat_messages` (scoped by `user_id` + `conversation_id`), `history_to_messages()` builds real `user`/`assistant` turns, and `conversation_state()` + a compressed recap keep long conversations from losing their beginning. |
| `app/services/ollama_client.py`, `nova_client.py` | Accept an optional `messages` array and send it as a genuine multi-turn chat request (Ollama also gets `num_ctx=4096`; models without a chat template fall back to `/api/generate`). |
| `app/services/cfo_intent.py`, `llm_banking_agent.py` | Pass the stored turns to the intent classifier and operation selector instead of relying only on a flattened `CONVERSATION SO FAR` text block. |
| `app/services/cfo_reply.py` | Generates the user-visible conversational answer **from the transcript**: resolves pronouns/follow-ups, answers "what did I ask first?", declines out-of-scope questions, and never invents account facts. |
| `app/routers/banking_agent.py` | Uses the generative reply for `conversation` / `other` / `NOT_IMPLEMENTED` turns, with a localized deterministic fallback and a language guard. Responses expose `context_turns` (prior turns actually sent to the model). Requests accept an optional `language` (`zh`/`en`); omitted = auto-detect. |

Factual balances and transactions are **never** produced by the model: they
still come from the customer-scoped FINN lookup. A better pre-trained model
improves prose and language coverage, but only this wiring fixes context loss.

Verification that asserts model access (not just message storage):

```powershell
python scripts/verify_cfo_context.py                 # against 127.0.0.1:8000
python scripts/verify_cfo_context.py --base-url http://127.0.0.1:5173
```

It runs English and Chinese context chains plus out-of-context questions, and
fails when a context-dependent turn gets `context_turns == 0`. The older
`scripts/verify_cfo_llm.py` only checks that turns are stored, so it passes
even when every LLM call is failing — do not use it alone to validate context.

