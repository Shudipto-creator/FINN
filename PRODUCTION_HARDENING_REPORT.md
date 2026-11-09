# Production Hardening Refactor — Change Report

**Date:** 2026-11-08
**Scope:** `CASHFLOW` banking agent + zero-trust gate
**Goal:** Remove hardcoded policy/state/strings and make the project production-ready across 5 phases.

---

## Verification Status

| Suite | Result |
|---|---|
| Main app tests (`tests/`) | **258 passed** |
| Gate tests, project venv (tiers / mfa / daily_spend / gate) | **43 passed** |
| banking-agent tests, agent venv (excl. `test_mfa.py`) | **77 passed, 1 skipped** |
| Boot smoke (87 routes, rate limit 429, MFA delivery, kill switch, tiers) | **passed** |

Pre-existing environment split (unchanged, not caused by this work): `bank2ai` is only installed in `banking-agent/.venv`; `sqlalchemy` only in the project `.venv`. So `test_postman_adapter.py` / `test_sandbox_integration.py` run in the agent venv, while `test_mfa.py` runs in the project venv.

---

## Phase 1 — Centralized Configuration

**Problem:** Policy constants were scattered across `banking_agent.py` and the gate package; tier tool lists were hand-mirrored copies of `okgate.yaml`.

**Changes:**
- `app/config.py` — new settings (all env-overridable): `yellow_daily_ceiling_cny` (¥1,000), `mfa_ttl_seconds` (2 min), `transfer_confirmation_ttl_seconds` (5 min), `transfer_approval_ttl_seconds`, `transfer_max_candidates` (6), `transfer_supported_currencies` (`CNY`), `agent_languages` (`zh,en`), `intent_confidence_min` (0.6), `mfa_max_attempts`, `mfa_code_length`.
- `banking-agent/banking_agent/gate/contract.py` — `YELLOW_DAILY_CEILING_CNY` now reads the same env knob (`BANKING_YELLOW_CEILING_CNY`) instead of a fixed literal.
- `banking-agent/banking_agent/gate/tiers.py` — rewritten: `GREEN_TOOLS` / `TRANSFER_TOOLS` / `CONFIRM_TOOLS` are no longer hand-maintained frozensets. Tool classification is now derived from `okgate.yaml`'s `classify` / `approval` blocks at startup (glob matching), **fail-closed** (unknown tool → RED) if the file is missing or unreadable.
- `gate/gate.py` — `_APPROVAL_RE` documented as an explicit contract on okgate's error-message format.

## Phase 2 — Agent State Moved to the Database

**Problem:** `_PENDING_TRANSFER_APPROVALS`, `_PENDING_FINN_CONFIRMATIONS`, `_FINN_TRANSFER_MFA_OWNERS` were module-level dicts — broken with multiple workers and lost on restart mid-transfer.

**Changes:**
- `app/models.py` — three new tables:
  - `transfer_confirmations` (payload fields + TTL + `consumed_at` for single-use)
  - `mfa_challenges` (**code hash only**, never plaintext; `attempts_left`, `consumed_at`)
  - `transfer_approvals` (owner + intent + approval id + TTL + `consumed_at`)
- `app/services/transfer_state.py` (280 lines) — service layer: create/peek/consume with expiry checks, plus `DbChallengeStore` implementing the gate's `ChallengeStore` protocol.
- `banking-agent/banking_agent/gate/mfa.py` — rewritten: pluggable `store` backend (in-memory default for tests, DB for production), SHA-256 code hashing, `peek()` for ownership checks without consuming, challenge `context` binding (e.g. `confirmation_id`).
- `app/routers/banking_agent.py` — all three in-memory dicts **deleted**; transfer confirmations, MFA challenges, and approvals now persist across restarts and are shared across workers.

## Phase 3 — Unified Enforcement Stack

**Problem:** The signed banking endpoints went through `SecureBankGate` → okgate (kill switch, caps, audit chain), but the FINN chat transfer path bypassed okgate and re-implemented a weaker copy inline.

**Changes:**
- `app/services/transfer_enforcement.py` (125 lines, new) — shared chain used by the FINN path:
  - `kill_switch_engaged()` — reads okgate's `.okgate/KILL` flag; blocks all transfers when set.
  - `audit_decision()` — hash-chained append-only decision log (`app/core/security/audit_ledger.py`), covering allow/deny/MFA-failed/approved/executed events.
  - `classify_transfer()` — Green / Yellow / Red tiers from `okgate.yaml` rules + `YELLOW_DAILY_CEILING_CNY`, fail-closed on unknown tools.
- `banking_agent.py` — `_handle_finn_transfer` and the approve endpoint now go through kill switch → shared classification → MFA → confirmation → cap → **audit** before touching FINN.
- Verified: Yellow (≤¥1,000 cumulative) → confirm only; Red (>¥1,000) → MFA; unknown tool → blocked; `touch .okgate/KILL` → all transfers refused.

## Phase 4 — i18n Message Catalog

**Problem:** ~28 `_localize(language, en, zh)` calls plus inline bilingual strings in 5+ formatters; adding a language meant editing every handler.

**Changes:**
- `app/i18n/__init__.py` + `app/i18n/en.json` + `app/i18n/zh.json` (109 keys each) — `msg(language, key, **params)` with English fallback for unknown languages and `KeyError` on missing keys (so tests surface drift).
- `app/routers/banking_agent.py` — `_localize` **deleted**; all 27 message pairs plus the balance / transaction / subscription / bill-list / greeting formatters now use catalog lookups. Message wording preserved verbatim (tests assert substrings).
- `app/services/bill_analysis.py` — insights, report rendering, and the three reply functions (`unknown_bill_reply`, `external_file_reply`, `no_bills_reply`) migrated to the catalog.
- **Bug fixed in passing:** the Chinese "largest single transaction" insight echoed the raw bill description, bypassing `sanitize_label` and violating the "never echo bill text" anti-prompt-injection design. Both languages now sanitize.

## Phase 5 — Ops Hardening

- `app/services/mfa_delivery.py` (67 lines, new) — pluggable MFA code delivery: `log` (dev/test) and `webhook` (production seam for a real SMS/push gateway). **The `log` provider refuses to run in production** so codes never land in logs. Settings: `MFA_DELIVERY_PROVIDER`, `MFA_WEBHOOK_URL`.
- `app/core/rate_limit.py` (64 lines, new) — in-process sliding-window limiter, zero new dependencies: 30 chat req/min and 10 transfer-approval req/min per authenticated user (429 on exceed). Wired via `Depends` on `/agent/chat` and `/agent/transfer/approve`.
- `app/main.py` — `LOG_FORMAT=json` option for one-JSON-per-line structured logging.
- `scripts/backup_databases.py` (77 lines, new) — SQLite online backup API (consistent snapshot without downtime) for both `data/finndb.sqlite` and the app DB, with retention pruning (`--keep N`). Ran successfully.
- Secrets audit: no hardcoded secrets found; `SECRET_KEY` is env-forced (≥32 chars). `requirements.txt` was already fully pinned.

---

## Files Changed

**New:** `app/i18n/{__init__.py,en.json,zh.json}`, `app/services/{transfer_state.py,transfer_enforcement.py,mfa_delivery.py}`, `app/core/rate_limit.py`, `scripts/backup_databases.py`

**Modified:** `app/config.py`, `app/models.py`, `app/main.py`, `app/routers/banking_agent.py` (1,916 lines, down from 1,970), `app/services/bill_analysis.py`, `banking-agent/banking_agent/gate/{tiers.py,mfa.py,gate.py,contract.py}`, `tests/test_contacts_transfers.py` (updated to DB-backed state + `peek` stub)

**Deliberately NOT changed:** regex intent routing in the chat agent (deterministic banking facts beat a small LLM), the two independent daily-spend counters (tamper detection by design), okgate.yaml as a human-edited trust boundary.

## Remaining Deployment Items (interfaces are in place)

1. Point `MFA_DELIVERY_PROVIDER=webhook` + `MFA_WEBHOOK_URL` at a real SMS/push gateway.
2. TLS termination at the ingress (mTLS hooks already exist in `app/core/security/mtls.py`).
3. For multi-worker deployments, replace the in-process rate limiter with Redis or ingress-level limiting.
4. Schedule `scripts/backup_databases.py` (cron / Task Scheduler) and ship backups off-host.
