<div align="center">

# FINN

### Financial Intelligence Navigation Network

### A zero-trust, AI-native core-banking research platform for small and medium-sized enterprises

![Backend](https://img.shields.io/badge/backend-FastAPI-009688?style=for-the-badge\&logo=fastapi)

![Frontend](https://img.shields.io/badge/frontend-React%2018%20%2B%20Vite-61DAFB?style=for-the-badge\&logo=react)

![Security](https://img.shields.io/badge/security-zero--trust-7C3AED?style=for-the-badge\&logo=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI+PHBhdGggZmlsbD0iI2ZmZiIgZD0iTTEyIDFMNCA0djZjMCA1IDMuNCA5LjcgOCAxMSA0LjYtMS4zIDgtNiA4LTExVjRsLTgtM3ptMCAyLjFMMTkgNnY0YzAgNC4yLTIuOCA3LjctNiA4LjgtMy4yLTEuMS02LTQuNi02LTguOFY2bDctMi45eiIvPjwvc3ZnPg==)



![Intelligence](https://img.shields.io/badge/AI-LLM%20%2B%20RAG-FF6B35?style=for-the-badge\&logo=sparkles)

![Tests](https://img.shields.io/badge/tests-285%20passing-2EA043?style=for-the-badge\&logo=pytest)

![License](https://img.shields.io/badge/use-development%20only-9E9E9E?style=for-the-badge)

**Message-level AI, policy-level control.**  
*A financial agent may propose an action; it may never authorise one.*

</div>

---

## 0. Responsible use and scope

> **This repository is a development and research environment.** It contains a synthetic  
> core-banking sandbox (`finndb.sqlite`: 10 customers, 12 accounts, 12 cards),  
> locally generated signing keys, demonstration MFA codes, and a locally hosted  
> language model. It is **not** a production banking integration. Do not connect it  
> to real funds, real customer data, or production credentials. Section 10  
> ("From research prototype to regulated deployment") documents the controls a  
> real deployment would additionally require. Everything in between those two  
> statements is implemented, exercised, and described as it actually exists.

---

## 1. Executive summary — the problem, the claim, and the evidence

### 1.1 The problem this project addresses

Conversational AI is entering financial services faster than the control  
structures that must govern it. A general-purpose language model, connected to  
a banking API, presents four failure modes that cannot be mitigated by prompt  
engineering alone:

| Failure mode             | Consequence in a financial setting                                                                                     |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------- |
| **Action hallucination** | The model emits a call to a tool that does not exist, or renames an existing one; an unguarded executor dispatches it. |
| **Authority confusion**  | Natural-language output ("I have transferred the funds") is mistaken for an authorised state transition.               |
| **Unbounded agency**     | A model can loop, repeat a payment, or exceed a spending budget within a single run.                                   |
| **Epistemic opacity**    | Neither the client nor an auditor can reconstruct why a particular financial decision was taken.                       |

Conventional software mitigates such failures at the interface. FINN mitigates  
them **inside the authority chain**: the language model is placed *outside* the  
set of objects that can authorise a transfer, and every downstream layer is  
independently allowed to refuse.

### 1.2 The central claim

> **Natural language is treated as an untrusted proposal channel.**  
> Money moves only when a sequence of independent, deterministic controls —  
> an operation-registry guard, a signed request, a tier classifier, a policy  
> proxy, explicit human confirmation, and where required multi-factor  
> verification — has all agreed. The language model's own output is necessary  
> neither for authorisation nor for factual account data.

This is the architectural contribution of the project. Its value is not that a  
model can be asked to transfer money (that is easy); it is that a model can be  
asked to transfer money **and cannot do so unless every non-LLM control independently  
consents**.

### 1.3 Evidence that the claim is enforced, not asserted

- A hostile-model test (`SMART_TRANSFER_REPORT.md`, §4) submits the fabricated  
  operation `get-crypto-balance`. The registry guard returns `NOT_IMPLEMENTED`  
  and **no call reaches the bank**.
- The policy threshold is not a comment: `YELLOW_DAILY_CEILING_CNY = 1000` is  
  read from configuration by both the gate and the application  
  (`banking-agent/banking_agent/gate/contract.py`, `app/config.py`); the  
  classifier uses **projected** daily spend (`spent_today + amount`) and fails  
  closed to RED for unknown tools (`gate/tiers.py`).
- The kill switch is a file, not a model instruction: touching `.okgate/KILL`  
  or setting `OKGATE_KILL` refuses all transfers (`app/services/transfer_enforcement.py`).
- Verification status (on the documented environment): **285 tests passing**,  
  a boot smoke covering 87 routes, rate-limit 429 responses, MFA delivery,  
  the kill switch, and tier transitions; a successful Vite production build  
  (`PRODUCTION_HARDENING_REPORT.md`, `LLM_CONTEXT_REPORT.md`).

---

## 2. System architecture

The system is a four-service, locally orchestrated stack. Each service has a  
single responsibility and a explicit failure boundary.

```mermaid
flowchart TB
    subgraph Client["Presentation — React 18 + Vite 5 (5173)"]
        UI["Auth · Home/BankCard · CFO Chat · Bills/Audit<br/>Subscriptions · Contacts · Analytics · Activity"]
    end

    subgraph App["Application — FastAPI (8000)"]
        API["11 domain routers · 87 routes"]
        CFO["Intent classifier · CFO reply · RAG operation selector<br/>BillFlow analytics · Business metrics"]
        ST["Durable transfer state · Unified enforcement<br/>Audit ledger · Rate limiter · i18n catalog"]
    end

    subgraph Trust["Trust boundary — SecureBankGate + okgate"]
        GATE["Ed25519 request verification · STID · 5-min freshness<br/>GREEN/YELLOW/RED · caps · loop detection · approval · kill"]
    end

    subgraph Data["State"]
        APPDB[("cfone.db<br/>users · transcripts · billflow · transfer state")]
        FINN[("finndb.sqlite<br/>10 customers · 12 accounts · 12 cards")]
        LEDGER[("hash-chained decision ledger<br/>JSONL")]
        VEC[("ChromaDB<br/>operation + document embeddings")]
    end

    LLM["LLM provider<br/>Ollama / OpenAI-compatible / Bedrock Nova"]

    UI -->|"JWT + signed request"| API
    API --> CFO
    CFO <--> LLM
    API --> ST
    ST --> GATE
    GATE -->|"stdio MCP · bank2ai tools"| FINN
    ST --> LEDGER
    CFO --> VEC
    API --> APPDB
```

**Key structural point:** there are two paths into banking operations —  
the signed REST path (`/api/banking/call`) and the conversational FINN path  
(`/api/banking/agent/chat`). They are intentionally different transports, but  
since the production-hardening refactor they converge on the **same**  
kill-switch, tier-classification, confirmation, MFA, and audit helpers in  
`app/services/transfer_enforcement.py`. A control added there governs both.

### 2.1 Secure banking flow

```mermaid
sequenceDiagram
    participant U as User
    participant UI as Web application
    participant API as FastAPI backend
    participant G as Security gateway
    participant B as Demo bank

    U->>UI: Request a banking action
    UI->>API: Signed request
    API->>G: Validate intent and policy
    G-->>UI: Review, confirmation, or MFA required
    U->>UI: Approve and verify when required
    UI->>API: Execute approved intent
    API->>G: Revalidate controls
    G->>B: Perform permitted action
    B-->>API: Result
    API-->>UI: Audited outcome
```

### 2.2 Repository topology

| Path             | Responsibility                                                                                                               |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `app/`           | FastAPI application, 11 routers, services, security primitives, i18n catalogs, 15 SQLAlchemy entities                        |
| `banking-agent/` | Zero-trust gateway: `okgate.yaml` policy, `SecureBankGate`, tier classifier, MFA, daily-spend ledger, `bank2ai` bank adapter |
| `banking_agent/` | WeCom IM bot that invokes the same enforcement pipeline                                                                      |
| `web-app/`       | React 18 / Vite 5 progressive web application, ECharts analytics, custom i18n and theming                                    |
| `postman-demo/`  | Local demonstration banking API on port 3000 (independent of the FINN SQLite bank)                                           |
| `scripts/`       | Database seeding, demo-pool recycling, backups, stack supervisor, verification harnesses                                     |
| `data/`          | `cfone.db`, `finndb.sqlite`, vector store, decision ledger, online backups                                                   |
| `tests/`         | 12 pytest modules covering the application; `banking-agent/tests/` covers the gate                                           |

---

## 3. The zero-trust enforcement chain — a layer-by-layer account

The following is the authoritative sequence for a money-moving request. Each  
layer is optional for the layers above it to *want* to proceed, but mandatory  
for the request to *succeed*.

### Layer 1 — Operation registry and semantic guard

`app/services/llm_banking_agent.py` defines `BANKING_OPERATIONS`, an explicit  
registry of the 13 operations the bank actually implements (6 read, 3 write,  
2 admin, 2 FX). `OperationRag` indexes this catalogue in a dedicated ChromaDB  
collection with offline ONNX embeddings and a deterministic lexical fallback.  
The selector is instructed to answer only with a registered operation id and  
to return `{"operation_id": null, "not_implemented": true}` otherwise. **After**  
selection, `LLMBankingAgent.handle` performs a dictionary lookup against the  
registry; a missing key yields `NOT_IMPLEMENTED` and terminates the request.  
As the project documentation states: *the LLM is free to propose but not free  
to create*.

### Layer 2 — Authenticated identity and request signing

- **Authentication:** JWT (HS256, 24 h expiry) issued by `app/utils/auth.py`;  
  passwords stored as bcrypt hashes with 12 rounds and a 72-byte guard;  
  `get_current_user` resolves the `sub` claim against the database;  
  `get_current_admin_user` enforces the `admin` role.
- **Production guard:** `get_settings()` refuses to start in production with a  
  `SECRET_KEY` shorter than 32 characters or with `DEBUG` enabled.
- **Request signing (signed REST path):** Ed25519 signatures over a canonical  
  payload. `compute_stid()` derives a SHA-256 *structured transaction id* from  
  |  |  |  |  |  
  | --- | --- | --- | --- |  
  `METHOD | path | canonical_body | client_id`; headers carry the signature,  
  STID, client id, timestamp and public key. Requests older than 300 seconds are  
  rejected. The backend verifies the client signature and **re-signs** the  
  canonical payload with its own key before forwarding to the bank adapter.  
  The signing key is generated by `app/scripts/generate_keys.py` and stored as  
  a Fernet (AES-256) encrypted PEM; the wrapping key is `SHA256(KEY_PASSPHRASE)`  
  and the plaintext key exists only in process memory (`app/core/security/keys.py`).


### Layer 3 — Classification and tiering

`gate/tiers.py` derives its tool classes from `okgate.yaml` at startup — it does  
not maintain a hand-copied mirror. Tools absent from the policy are classified  
RED (**fail closed**). The tier of a transfer is determined by **projected**  
daily exposure: `spent_today + amount`. At or below ¥1,000 cumulative the  
request is YELLOW (explicit confirmation); above ¥1,000 it is RED (MFA plus  
confirmation). The daily ledger is keyed by local date and deliberately raises  
on corruption rather than silently reading a zero balance.

### Layer 4 — Policy proxy (okgate)

`banking-agent/okgate.yaml` is the human-owned trust boundary; the agent is  
not allowed to write it. Its `enforce` mode specifies:

| Control                     | Configured value                                           |
| --------------------------- | ---------------------------------------------------------- |
| Unknown tool classification | `block`                                                    |
| Approval-required tools     | `execute-transfer`, `create-recipient`                     |
| Approval TTL                | 3600 s                                                     |
| Daily caps                  | spend 5000 (CNY), writes 50                                |
| Per-run caps                | spend 5000, tool calls 60, writes 20                       |
| Loop detection              | window 30, max repeats 3, max read repeats 10, max cycle 4 |
| Kill switch                 | `.okgate/KILL` file or `OKGATE_KILL` environment variable  |
| Audit                       | `.okgate/audit.jsonl`, redacted, results excluded          |

`GateClient` launches the `@agentwares/agentguard` proxy as a subprocess over  
MCP `StdioTransport`; the policy proxy in turn launches the `bank2ai` bank  
server (`python -m banking_agent.bank.server`) as its upstream. The application  
never holds a direct handle to the bank backend on this path.

### Layer 5 — Human confirmation and MFA

`SecureBankGate.call()` orders its checks as classify → MFA (RED) →  
confirmation (YELLOW) → proxy call → charge the daily total, de-duplicating  
by intent id. For the conversational FINN path, `SmsCodeMfa` issues a six-digit  
code with a 120-second TTL, at most three attempts, single-use consumption,  
and **SHA-256 hashing at rest** (`sha256(challenge_id:code)`); comparison uses  
`secrets.compare_digest`. Confirmations, approvals, and challenges are stored  
in three dedicated SQLite tables with `consumed_at` markers and TTL checks —  
they survive restarts and are safe under multiple workers  
(`app/services/transfer_state.py`). Delivery is abstracted behind a  
`build_deliver()` seam: `log` for development (explicitly refused in  
production) and `webhook` for a real SMS/push provider.

### Layer 6 — Durable, tamper-evident audit

`app/core/security/audit_ledger.py` appends one JSON object per decision with  
`actor`, `action`, `payload`, `outcome`, `previous_hash`, `metadata` and a  
`hash = SHA256(canonical(entry))`; each entry chains to its predecessor from  
a genesis hash of 64 zeroes. `verify_chain()` walks the full log and fails on  
any modification. `GET /api/banking/audit/verify` verifies both the okgate  
audit and the application ledger. This gives a reviewer an answer to  
"why was this transfer allowed?" that does not depend on model recollections.

### Layer 7 — Rate limiting and sandbox honesty

A process-local sliding-window limiter (`app/core/rate_limit.py`) enforces  
30 chat requests/minute and 10 transfer-approval requests/minute per  
authenticated user (429 on exceed); the module documents that a multi-worker  
deployment must substitute a shared limiter. A sandbox-inspection middleware  
propagates an `X-Sandbox` header, and `/health` explicitly reports that  
AgentVault-style wrapping provides **credential isolation only, not network  
isolation** — okgate remains the enforcement point. An honest system states  
what its containment does *not* provide.

---

## 4. The FINN banking sandbox

The sandbox is an actual SQLite core-banking database (`data/finndb.sqlite`,  
29 tables), not a set of hard-coded response fixtures. `app/services/finn_bank.py`  
reads and writes it directly with transactional integrity.

| Entity        | Seed                                                                                                                                | Notes                                                                                                                 |
| ------------- | ----------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| Customers     | 10 (`CUS001`–`CUS010`)                                                                                                              | ACTIVE / VERIFIED; each app user is linked to exactly one, exclusively                                                |
| Accounts      | 12 (`ACC001`–`ACC012`)                                                                                                              | CNY, "Everyday Current" / "Flexible Savings", balances ¥18,600–¥145,322; includes one joint account                   |
| Cards         | 12 (`CARD001`–`CARD012`)                                                                                                            | Debit, masked numbers only (last four digits), daily purchase limits, one virtual card                                |
| Transactions  | 320                                                                                                                                 | Subscriptions 115, card purchases 73, direct debits 37, transfers in/out 56, interest 17, fees 14, cash withdrawals 8 |
| Subscriptions | 18                                                                                                                                  | Netflix, Spotify, Adobe, China Mobile, Coursera, insurance, gym … with ACTIVE / EXPIRED / CANCELLED states            |
| Other         | 4 direct-debit mandates, 2 beneficiaries, 15 transfers, 13 transfer intents, authentication factors, loans, investments, audit logs |                                                                                                                       |

**Isolation:** `customer_id_for(user)` matches the user's `company_name` to a  
customer's legal name, otherwise allocates an unassigned customer and persists  
the mapping in `bank_customer_links`. All queries join `account_holders` by  
`customer_id`; a user sees only their own and genuinely joint accounts. When  
the ten-customer pool is exhausted, signup-linked banking returns an explicit  
409 — the system refuses to fabricate an account.

**Transfers:** `prepare_transfer()` creates a `finn_<uuid4>` intent with a  
five-minute TTL after checking ownership and balance. `execute_transfer()`  
runs `BEGIN IMMEDIATE`, re-verifies intent ownership, expiry, balance and  
destination, atomically debits (and credits for internal transfers), writes  
the transfer, transaction rows and audit entries, and returns a real  
`TRF-…` / `TXN-…` pair. Cancellation of a subscription is likewise a real  
state transition (status → CANCELLED, mandate cancelled, audit written) and is  
idempotent.

> **Terminology note:** port 3000 is the separate *Postman Banking API Demo*.  
> The FINN sandbox itself is read in-process from `finndb.sqlite`; the gated  
> `bank2ai` upstream is a stdio MCP subprocess, not an HTTP service.

---

## 5. Document intelligence — the BillFlow pipeline

`app/services/billflow/` is a 19-module, privacy-first document analysis  
subsystem. Bank statements are parsed, classified, audited, and analysed  
**locally in SQLite**; statement text is never embedded in a model prompt.

### 5.1 Ingestion and format equivalence

Accepted formats: CSV, TXT, XLSX, XLS, PDF, DOCX, PNG and JPEG (the last via  
optional OCR). The reader is chosen from **magic bytes**, not the file  
extension, and a mismatch is reported in the audit. Encodings handled  
explicitly include UTF-8, UTF-8-BOM and GBK/GB18030 (common in Chinese bank  
exports). Header aliases span English, Spanish/Portuguese/Italian, French,  
German, Russian, CJK, Indonesian/Turkish, Arabic/Hebrew, Hindi and Thai.  
The same statement produces the same ledger from all four container formats —  
`tests/test_bill_formats.py` asserts equality.

Two parsing rules carry most of the correctness:

1. **The last number on a line is the balance, not the amount** unless a  
   running-balance chain reconciles (`previous − amount == balance` for a  
   debit, `previous + amount == balance` for a credit). The sign is derived  
   from reconciliation, so interest credits never appear as spending and  
   balances are never imported as transactions.
2. **A header must span at least two cells** — PDF text layers collapse  
   spacing; accepting a one-cell header previously caused every downstream  
   row to fail positional lookup.

### 5.2 Classification, zero-trust audit and deduplication

`classify_document()` is **structural first, lexical second**: the number of  
parsed dated rows outranks vocabulary (one row = 0.60, five adds 0.10,  
date+amount headers up to 0.27). English and Chinese statement vocabulary  
(`对账单`, `交易明细`, `借方/贷方`, `余额`) can support but never create a  
statement verdict; every result carries an `evidence` list so a rejection can  
be explained. The previous TF-IDF approach scored a valid statement at ~0.36  
on `other` and rejected it, because it never saw the already-parsed rows; that  
path was removed.

The audit layer (`audit.py`, `integrity.py`) runs seven named checks —  
structure, fields, dates, balance chain, declared totals, duplicates and  
currency coherence — with severity weights (critical 25, high 12, medium 5,  
low 2) and a score/100 verdict of *Verified*, *Needs review* or *Do not rely  
on this*. **Skipped checks are never reported as passed.** Re-uploading  
identical bytes returns `duplicate_file` and the original `BILL-XXXX`;  
re-importing the same rows in a different container returns `duplicate_rows`  
and creates no empty bill.

### 5.3 Analysis, reporting and business metrics

- 18-category taxonomy with direction (inflow/outflow/neutral), posting,  
  recurrence and amount-band structure. Transfers between a user's own  
  accounts are `neutral`: counting them as spending double-counts money that  
  never left; counting them as income invents earnings.
- Weekly / monthly / annual summaries, spending-by-merchant, monthly trend,  
  anomaly detection (duplicate charges, spending spikes, forgotten  
  subscriptions), and CSV/PDF/JSON report export.
- `GET /api/billflow/business-dashboard` computes cash-basis gross profit,  
  margin, revenue mix, top customers, month-over-month deltas, collection  
  rate and AR aging from real rows. Where a document does not contain the  
  required fields (e.g. invoice dates, COGS), the corresponding metric is  
  returned with `basis="sample"` and its `methodology.required_fields`  
  disclosed to the client. The UI labels those figures **"Sample"** everywhere  
  — an explicit anti-hallucination contract for financial reporting.

**Security boundary:** only bills uploaded through this app by the signed-in  
user resolve; foreign bill codes, pasted paths/URLs, and bill text in prompts  
are refused (`BILL_NOT_FOUND` / `REJECTED_EXTERNAL_FILE`). Merchant labels are  
sanitised before localisation — a fix prompted by the discovery that a  
Chinese insight once echoed a raw, unsanitised bill description.

---

## 6. Conversational intelligence with durable memory

### 6.1 Provider-independent model layer

`app/services/llm_factory.py` returns one of three interchangeable clients  
behind a common `invoke_agent` / `generate_embeddings` / `check_connection`  
contract: `OllamaClient` (local), `OpenAICompatibleClient` (vLLM, SGLang, TGI,  
llama.cpp, LM Studio, or hosted Qwen/DeepSeek/Moonshot/Zhipu/OpenAI/Azure —  
17 registered aliases), and `NovaClient` (AWS Bedrock, including Nova Sonic  
TTS and Titan embeddings). Switching providers is configuration only.


**Crucially, amounts, categories and balances are computed in Python**  
(`finn_bank`, `bill_analysis`, `business_metrics`). The model contributes  
conversational form, intent interpretation and operation selection — never  
factual financial values.

### 6.2 Multi-agent analysis pipeline

Document analysis in AWS mode runs five sequential agents with distinct  
decoding parameters — `FinancialAnalyzer` (0.1), `CashFlowForecaster` (0.3),  
`RiskDetector` (0.2, high reasoning), `AutomationAgent` (0.4) and  
`ExplainabilityAgent` (0.5) — plus a deterministic `compute_loan_readiness_score`.  
Local mode uses sklearn/rule-based equivalents. Dashboard insights and  
Ask-CFO use their own low-temperature prompts with report and vector-store  
context injected.

### 6.3 Conversation memory that reaches the model

Storing transcripts is not the same as giving the model access to them.  
`cfo_chat_messages` persists both roles per `user_id` + `conversation_id`;  
`cfo_conversation.py` builds genuine `user`/`assistant` turns, detects  
language, and compresses long histories into a recap. The intent interpreter  
(temperature 0.0, JSON mode), the operation selector and the CFO reply  
generator (temperature 0.3, 320 tokens, 600-character cap) all receive real  
role-separated history. Short follow-ups ("and last month?", "上个月呢？")  
are resolved **deterministically** from the previous direction and period —  
not by asking the model to guess. A final language guard replaces model prose  
in the wrong language with a localised fallback.

Verified live outcomes include English and Chinese balance and spending  
queries, out-of-scope politely refused without invented bank data, correct  
period inheritance on follow-ups, and 20 stored messages for 10 turns —  
i.e. both sides of every exchange are durable (`LLM_CONTEXT_REPORT.md`).

---

## 7. What a user can actually do

| Capability                                       | Surface                     | Implementation                                                                                                                  |
| ------------------------------------------------ | --------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| Sign up, sign in, recover a demo password        | AuthPage                    | JWT + bcrypt; dev-only 6-digit/5-min recovery code printed to backend terminal, 3 attempts, 60 s re-request limit               |
| View live accounts, cards and transactions       | HomePage, ActivityPage      | `/api/banking/demo-data`, 5-second polling, cached by token; bank card shows only live masked facts                             |
| Ask the AI CFO in English or Chinese             | CfoChatPage                 | Durable conversation, `@`-mention contacts, intent routing, localised deterministic fallbacks                                   |
| Transfer to a saved contact by name              | CfoChatPage                 | `@Name` → `recipient_customer_id` → prepare → confirm/MFA → approve; pending actions are stripped on refresh and expire cleanly |
| Upload and audit a bank statement                | BillsPage                   | 9 formats, magic-byte detection, seven integrity checks, evidence for rejections                                                |
| Read a business dashboard with honest data basis | BillsPage → Document Audit  | 4 KPIs, 4 ECharts canvases, ≤3 insights, theme-reactive, "Sample" labelling                                                     |
| Export weekly/monthly/annual reports             | BillsPage                   | CSV / PDF / JSON via `GET /bills/{code}/report`                                                                                 |
| Detect and cancel recurring subscriptions        | SubscriptionsPage           | Merges bank + statement feeds, deduplicates merchants, infers cadence; two-click cancellation                                   |
| Manage FINN recipients                           | ContactsPage                | Search sandbox customers, add by customer id or user id, delete                                                                 |
| Toggle theme and language                        | ParametersPage              | Dark/light via `data-theme`; EN/中文 via context dictionary (~440 keys)                                                           |
| Operate the gate                                 | WeCom / Telegram bots, REST | `/start`, `/help`, `/status`, `/kill`, `/resume` — same enforcement chain                                                       |

**Presentation:** React 18 + Vite 5, no URL router (a persisted screen-state  
machine), ECharts 5 with tree-shaken imports, `lucide-react` icons, a PWA  
manifest and service worker that bypasses `/api` entirely. The theme is  
attribute-driven CSS; charts repaint on theme change via a `MutationObserver`.  
Chinese-market convention is respected in movement chips (up = red, down =  
green) and all monetary amounts render in the currency detected from the source  
document via `web-app/src/services/money.js` — never a hard-coded ¥.

---

## 8. Validation and reproducibility

```powershell
# Backend (project venv): 285 tests
.venv\Scripts\python.exe -m pytest -q

# Gate suites (agent venv, where bank2ai/fastmcp live)
banking-agent\.venv\Scripts\python.exe -m pytest -q banking-agent\tests

# Frontend production build
cd web-app ; npm run build ; cd ..

# Full stack health + staged diagnostic (no credentials, no data changes)
python start_all.py --status
python start_all.py --diagnose

# Context-chain verification (English + Chinese, model access, not just storage)
python scripts/verify_cfo_context.py
python scripts/verify_bills_and_subscriptions.py
python scripts/verify_live_bills.py        # real HTTP through the Vite proxy
```

`start_all.py --diagnose` walks the exact chain the browser depends on —  
services, backend route, Vite `/api` proxy, loopback port budget — and names  
the failing stage instead of emitting a generic "Failed to fetch". The  
supervisor (`scripts/supervise_stack.py`, installable as the `CASHFLOW-Stack`  
scheduled task) probes every 8 seconds with a deliberate 70-second startup  
grace and five consecutive misses before declaring a service hung, so an LLM  
call in progress never triggers a restart.

---

## 9. Engineering decisions worth explaining

1. **Two virtual environments, by necessity.** `fastmcp==4.1.3` (required by  
   `bank2ai` in the gate) needs `starlette>=1.0`, while `fastapi==0.115.6`  
   needs `starlette<0.42`. The application and the gate therefore run in  
   separate environments. This is a documented upstream constraint, not a  
   project preference; `requirements-base.txt` and the setup steps below  
   encode the working combination.
2. **Two independent daily-spend counters.** The application and the gate each  
   maintain a counter. Divergence is a tamper signal, not redundancy to be  
   eliminated.
3. **`okgate.yaml` stays human-owned.** Tool classification is derived from  
   it at startup, and workarounds for local interpreter paths are written to a  
   git-ignored `okgate.work.yaml` rather than editing the policy file. The  
   trust boundary must remain reviewable by a human.
4. **Deterministic routes beat a small model.** Regex intent routing, exact  
   follow-up inheritance and catalogue lookups are deliberate: they make the  
   system understandable and testable on a 1.5–3B local model, and they remain  
   valid when the model is swapped.
5. **Honesty over impressive-looking numbers.** Sample metrics are labelled  
   sample; unavailable integrations are reported as unavailable; mTLS is  
   configured but currently disabled because certificates are absent; skipped  
   audit checks are not passes; AgentVault is credential isolation only.

---

## 10. From research prototype to regulated deployment

The interfaces for the following exist; the production services behind them  
do not. This is a **research roadmap**, not a claim of current capability.

### 10.1 Security and compliance engineering

| # | Work item                                                                                                            | Why it matters                                                                                             |
| - | -------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| 1 | Replace the in-process rate limiter with Redis or ingress-level limiting                                             | Sliding windows are per-worker; a multi-replica deployment multiplies the effective budget                 |
| 2 | Connect `MFA_DELIVERY_PROVIDER=webhook` to a verified SMS/push provider, with shared persistent challenge storage    | The `log` provider is refused in production; codes must reach the account holder, not a console            |
| 3 | Install and rotate real mTLS certificates; enable TLS termination at the ingress                                     | Hooks exist in `app/core/security/mtls.py`; the current workspace has configured paths but no certificates |
| 4 | Move the audit ledger to durable, append-only storage with independent replication                                   | A local JSONL file is tamper-evident but not tamper-proof against a host compromise                        |
| 5 | Revoke sessions after password change; add device binding and step-up authentication for RED actions                 | Current recovery is explicitly development-only                                                            |
| 6 | Externalise policy to a versioned, signed policy bundle with change approval                                         | Today `okgate.yaml` is human-owned but locally edited                                                      |
| 7 | Add independent reconciliation between the two daily-spend ledgers and alert on divergence                           | Turns a designed tamper signal into an operational control                                                 |
| 8 | Formal threat model and red-team programme covering prompt injection, tool confusion, approval fatigue and collusion | The registry guard addresses action hallucination; the remaining classes need adversarial testing          |

### 10.2 Privacy-preserving computation (research directions)

The current system protects the *authorisation* of a financial action. It does  
not hide the *query pattern* from the party holding the data. Three concrete  
directions are being considered:

1. **Private balance and record lookup via PIR.** A client could check "is my  
   balance above X?" or "was transaction k flagged?" without revealing which  
   account or row it inspected. Doubly-efficient PIR (DEPIR) is the relevant  
   primitive: after a one-time preprocessing phase the server answers in  
   sublinear time. The only non-lattice construction to date is Keewoo Lee's  
   *Barely Doubly-Efficient PIR from Quadratic Residuosity* (IACR ePrint  
   2026/2034, September 2026), which has **no published implementation**. A  
   faithful implementation, an updatable instantiation for an append-only  
   ledger, and an honest crossover analysis against a linear scan would be a  
   self-contained research contribution. See `PAPER_PROPOSAL_QR_DEPIR.md`.  
   It must be stated plainly that PIR is a **read-only** primitive: it cannot  
   transfer money, and quadratic residuosity is **not post-quantum**.
2. **Post-quantum migration of the authenticated channel.** Ed25519 request  
   signing and the QR-based construction above are vulnerable to a sufficiently  
   large quantum computer; a lattice-based DEPIR and ML-DSA-style signatures  
   should be evaluated as the long-term replacement.
3. **Verifiable financial analytics.** Extend the BillFlow audit from document  
   integrity to *computation* integrity, so a client can verify that a reported  
   aggregate was computed over the committed ledger — e.g. via succinct proofs  
   over a Merkle-committed statement set.

### 10.3 Product and platform


- Replace the ten-customer fixed sandbox pool with per-user provisioned test  
  estates; add synthetic data generators for stress and concurrency testing.
- Add a real vector-database lifecycle (reindexing, versioning, tenant  
  isolation) and evaluate retrieval quality of the operation selector against  
  a labelled adversarial prompt set.
- Introduce OpenTelemetry tracing across UI → API → gate → bank so that an  
  audit entry can be correlated with a concrete request path.
- Publish an OpenAPI-derived SDK and a conformance suite for third-party bank  
  adapters implementing the `bank2ai` tool surface.
- Internationalise beyond EN/中文 by moving the backend catalog and frontend  
  dictionary to a translation-management workflow with coverage tests.

---

## 11. Getting started

### 11.1 Prerequisites

Python 3.11 (the `chroma-hnswlib==0.7.6` wheel has no cp312+ build), Node.js 20+,  
npm, Git. Optional: Ollama for local AI, AWS credentials for Bedrock mode.

### 11.2 Installation (Windows, two environments)

```powershell
# 1. Main application environment
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-base.txt
.\.venv\Scripts\python.exe -m pip install "fastmcp==2.12.4" "starlette==0.41.3" "sse-starlette==1.6.5" "mcp==1.12.4" "pydantic==2.11.7"

# 2. Gate / bank upstream environment
py -3.11 -m venv banking-agent\.venv
.\banking-agent\.venv\Scripts\python.exe -m pip install "bank2ai==0.6.1" "fastmcp==4.1.3" httpx cryptography

# 3. Node services
cd web-app      ; npm ci ; cd ..
cd postman-demo ; npm ci ; cd ..
```

Create the git-ignored configuration files from their templates:  
`app/.env` (`APP_ENV=development`, `PROCESSING_MODE=local`, `SECRET_KEY`,  
`KEY_PASSPHRASE`, `DATABASE_URL=sqlite:///./data/cfone.db`),  
`web-app/.env` (leave `VITE_API_BASE_URL` empty to use the Vite proxy),  
`postman-demo/.env` (local demo values only).

Generate the signing key once, with the same passphrase as `app/.env`:

```powershell
$env:KEY_PASSPHRASE = (Select-String -Path app\.env -Pattern '^KEY_PASSPHRASE=(.+)$').Matches[0].Groups[1].Value
.\.venv\Scripts\python.exe app\scripts\generate_keys.py
```

### 11.3 Running

```powershell
.\.venv\Scripts\python.exe start_all.py          # start/heal all four services
.\.venv\Scripts\python.exe start_all.py --status # port health
.\.venv\Scripts\python.exe start_all.py --stop   # stop everything
```

| Service                       | URL                               |
| ----------------------------- | --------------------------------- |
| Web application               | `http://127.0.0.1:5173`           |
| API documentation (87 routes) | `http://127.0.0.1:8000/docs`      |
| Demonstration banking API     | `http://127.0.0.1:3000/health`    |
| Ollama model server           | `http://127.0.0.1:11434/api/tags` |

For a stack that survives console teardown, install the supervised scheduled  
task once: `powershell -ExecutionPolicy Bypass -File scripts\install_stack_task.ps1`.

Seed optional demo data when needed:  
`python scripts/seed_subscriptions.py --dry-run` (then without `--dry-run`),  
`python scripts/seed_demo_transactions.py`, and  
`python scripts/reset_demo_pool.py --apply` to release throwaway customers.

---

## 12. Troubleshooting (condensed)

| Symptom                        | First check                                                                                                          |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------- |
| `Cannot reach the FINN server` | `python start_all.py --status`; then `python start_all.py --diagnose` (services → route → proxy → port budget)       |
| Login 401 after a restart      | Stale JWT in `localStorage`; sign out/in (the UI clears rejected tokens automatically)                               |
| Bank page empty                | Is the backend up (5-second poll masks outages)? Is the user linked to a FINN customer? Only 10 demo customers exist |
| 401 on `/api/banking/tools`    | Expected — signed requests require Ed25519 signature + STID + public key; `/demo-data` needs only the bearer token   |
| Vite proxy 502                 | The backend is unreachable; the proxy now returns a JSON body naming it                                              |
| `Failed to fetch` on sign-in   | Check the loopback ephemeral-port budget (`netstat -an`); a runaway sync client can consume most of 16,384 ports     |
| Build served but pages stale   | Service worker from a previous production build; Ctrl+Shift+R or clear site data (dev unregisters old workers)       |
| LLM replies are canned         | `OLLAMA_MODEL` must name a fully downloaded, chat-capable model; deterministic replies still work with no model      |

The full diagnostic playbook is in sections "Troubleshooting" of the previous  
README revision and in `start_all.py --diagnose`; the staging logic is unchanged.

---

## 13. Documentation map

| Document                         | Content                                                                                                 |
| -------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `PRODUCTION_HARDENING_REPORT.md` | Five-phase removal of hardcoded policy/state/strings; verification table and remaining deployment items |
| `SMART_TRANSFER_REPORT.md`       | Scenario 1: RAG operation selection, registry guard, hostile-model test, tier behaviour                 |
| `LLM_CONTEXT_REPORT.md`          | Durable CFO memory, follow-up resolution, bilingual verification results                                |
| `PAPER_PROPOSAL_QR_DEPIR.md`     | Verified novelty landscape and proposal for a privacy-preserving research extension                     |
| `app/i18n/{en,zh}.json`          | Backend message catalog (109 keys each)                                                                 |
| `banking-agent/okgate.yaml`      | Human-owned zero-trust policy — the authoritative trust boundary                                        |

---

## 14. Closing statement

FINN is an argument, implemented. The argument is that a financial AI should be  
designed as an **untrusted proposer inside a trusted enforcement chain**, not as  
an authoritative actor with a polite prompt. Every layer described above exists  
because a specific way of getting money moved incorrectly was considered before  
it happened. The system's most important property is also its least visible:  
the cases in which it refuses.

*Built for research and development. Not for real money.*

---

**FINN — Financial Intelligence Navigation Network**

---

## 15. Appendix A — Research Proposal (full text)

The research direction referenced in §13 is reproduced here in full so that the  
README and the proposal travel together as a single document. The standalone  
copy remains available at `PAPER_PROPOSAL_QR_DEPIR.md`.


### Research Proposal — Updatable DEPIR from Quadratic Residuosity

**Working title:** *Updatable Doubly-Efficient PIR from Quadratic Residuosity: First Non-Lattice Implementation and an Append-Only Optimization*

Date: 2026-11-10 · Novelty claims verified by web search this date (all citations below are real; items marked `[verify]` need a final check before submission).

---

#### 15.1 Direct answer: is it "more safe, fast and accurate"?

Compared to (a) lattice-based DEPIR, (b) a plain linear scan / existing banking stack:

| Axis         | QR-based DEPIR (Lee 2026/2034)                                                                                                                                                                             | Blunt verdict                                                                                                                                                                                                                                                                                                                                   |
| ------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Safe**     | Privacy is computational under the quadratic-residuosity assumption (Legendre-symbol pseudorandomness, Corrigan-Gibbs & Wu, TCC 2025). Requires an honestly generated CRS. Unkeyed — any client can query. | **Differently safe, not more safe.** QR is classical (factoring-based) → Shor's algorithm breaks it → **not post-quantum**; lattice (RLWE/LWE) is plausibly PQ. QR's advantage: an older, simpler assumption family (Goldwasser–Micali 1982) with less cryptanalytic surprise risk. Privacy guarantee is asymptotic, not information-theoretic. |
| **Fast**     | Query answer time o(n/log n) — "barely" sublinear. Preprocessing cost (1/ε)^{O(1/ε)} · Õ(λ^{1+1/ε} · n^{1+ε/2}) (Theorem 4.3 of the paper). No benchmarks exist (no implementation exists).                | **Only asymptotically faster, and unproven concretely.** At this project's data sizes (thousands of records) a linear scan always wins. Speed claims would be a bluff until an implementation measures them.                                                                                                                                    |
| **Accurate** | Correctness is exact: Pr[Fin(h,r) = DB[i]] = 1, no error terms.                                                                                                                                            | **Equal, not better.** Every correct PIR is exact. "Accuracy" is not a differentiator here.                                                                                                                                                                                                                                                     |

Bottom line: nobody can honestly sell this as "more safe, fast and accurate". Its real value is **assumption diversity** (the only DEPIR from a non-lattice foundation) and its **new data structure** (sublinear modular reduction under a fresh per-query modulus).

---

#### 15.2 Verified novelty landscape (searched 2026-11-10)

| What                                                                                                                                                         | Status                       | Source                                                                                                                                                                                    |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| First DEPIR (RingLWE), **including updates**: generic upgrade of any basic DEPIR to *updatable* DEPIR via hierarchical ORAM-style levels, update time O(N^ε) | **EXISTS**                   | Lin–Mook– Wichs, *Doubly Efficient PIR and Fully Homomorphic RAM Computation from Ring LWE*, STOC 2023 (Best Paper), DOI 10.1145/3564246.3585175; ePrint 2022/1703 (§ on updatable DEPIR) |
| Barely-DEPIR from LWE (CRS model), o(n/log n)                                                                                                                | EXISTS                       | Lee, CRYPTO 2026 (per 2026/2034 abstract)                                                                                                                                                 |
| **DEPIR from quadratic residuosity** + fast per-query-modulus reduction data structure                                                                       | EXISTS (Sept 2026, preprint) | Keewoo Lee, ePrint 2026/2034                                                                                                                                                              |
| **Implementation of DEPIR** (optimized LMW/RingLWE; batch queries beat SOTA)                                                                                 | EXISTS                       | Okada–Player–Pohmann–Weinert, *Towards Practical Doubly-Efficient PIR*, ePrint 2023/1510                                                                                                  |
| **Implementation of the QR-based scheme**                                                                                                                    | **NOT FOUND**                | No implementation of 2026/2034 found in any search                                                                                                                                        |
| **Updatable/incremental instantiation of the QR-based DEPIR** (LMW's transform applied + specialized for append-only)                                        | **NOT FOUND**                | LMW's transform is generic ("any basic DEPIR"), but nobody has instantiated it on the QR scheme or shown the append-only specialization                                                   |
| Incremental preprocessing for *other* PIR families (client-hint OO-PIR; SimplePIR family)                                                                    | EXISTS — different model     | Ma et al., *Incremental Offline/Online PIR*, USENIX Sec 2022; iSimplePIR, ePrint 2026/030                                                                                                 |
| Barrier results (black-box crypto useless for SK-DEPIR; attack on BIPW toy conjecture)                                                                       | EXISTS                       | Mook seminar 2025 [verify exact paper]; Boyle–Holmgren–Ma–Weiss, *On the Security of Doubly Efficient PIR*                                                                                |

**Claims a reviewer will accept:** "first implementation of a non-lattice DEPIR", "first updatable instantiation of the QR-based scheme, with an append-only specialization".  
**Claims that would be desk-reject lies:** "first updatable DEPIR" (LMW23 has it), "first DEPIR implementation" (2023/1510 has it), "faster/safer than lattice DEPIR" (unmeasured / wrong axis).

---

#### 15.3 The idea (recommended)

Build the missing pieces around Lee's QR-DEPIR, with three contributions only:

1. **First non-lattice DEPIR implementation.** Implement Figure 1 of ePrint 2026/2034 (Setup/Prep/Query/Answer/Extract) including the Theorem 3.2 modular-reduction data structure and Williams-style matrix-vector preprocessing. Concrete parameter selection: Blum primes p,q ≡ 3 (mod 4), CRS vector length, ε tradeoff. Benchmarks vs (a) linear scan, (b) the RingLWE implementation of ePrint 2023/1510 at matched security.
2. **Append-only updatable specialization.** Instantiate LMW's generic updatable transform on the QR scheme (multi-level hierarchy, fresh CRS per level), then prove that for **append-only** growth the ORAM-style location-independent update machinery can be simplified — an append's position is determined by the public counter, so no index-hiding shuffle is needed; only query-oblivious level addressing is. Result: leaner scheme, amortized per-append preprocessing cost Õ(poly(λ)) instead of full rebuild; correctness + privacy proofs under QR.
3. **Ledger case study + honest limits.** Private record/balance lookup over an append-only payment ledger (transaction log / hash-chained audit of the CASHFLOW project as the workload). Crossover analysis: at what n and query rate does DEPIR beat scanning. Explicit limits section: not post-quantum, asymptotic privacy, CRS trust, large preprocessing, unkeyed access.

Why this is publishable as a paper/thesis chapter: the construction is 2 months old and unimplemented; the updatable instantiation and append-only specialization do not exist; the evaluation is concrete and honest. Target: IACR ePrint + applied-crypto venue (ACNS / FC workshop / CiE) or a strong master's thesis. **Not** a STOC/CRYPTO theory claim.

#### 15.4 Risks and reversal conditions

- **Risk: "instantiating a generic transform is trivial."** Reversal: lead with contributions 1 and 3; contribution 2 becomes a section, not the headline.
- **Risk: someone publishes a QR-DEPIR implementation first** (the author is at the Ethereum Foundation and application-minded — a 2026 sharded-PIR-for-Ethereum design exists with Atiia). Reversal: pivot to the append-only specialization + comparative evaluation as the core.
- **Risk: proofs of the specialization stall** (query-oblivious addressing across levels under fresh CRS per level). Reversal: ship implementation + concrete analysis as a shorter paper.
- **Risk: preprocessing cost means no crossover at realistic n** (likely!). Not fatal — a rigorous "here is exactly where it does and does not pay" paper is itself a contribution, as long as it is stated up front.

#### 15.5 Paper skeleton

1. Introduction (PIR → DEPIR → why non-lattice → why growing DBs) · 2. Preliminaries (QR, Legendre PRF-ness, Williams mat-vec, LMW updatable DEPIR) · 3. The QR-DEPIR scheme (exposition of 2026/2034) · 4. Append-only updatable QR-DEPIR (construction + proofs) · 5. Implementation (parameters, engineering) · 6. Evaluation (vs scan, vs 2023/1510, ledger workload, crossover) · 7. Limits & conclusion.

#### 15.6 Next steps (execution order)

1. Read ePrint 2026/2034 in full (Figure 1, Theorem 3.2, Theorem 4.3) + ePrint 2022/1703 updatable section + 2023/1510 optimizations.
2. Final novelty sweep (Google Scholar "cited by" of 2026/2034; ePrint search) — 30 min, closes the `[verify]` items.
3. Prototype: QR-DEPIR core in Python, correctness tests, then the modular-reduction structure.
4. Updatable specialization design note + proofs.
5. Benchmarks + ledger case study; write paper (academic-paper-writing pipeline, quality gate ≥95).
