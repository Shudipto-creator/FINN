# CASHFLOW project memory

## Architecture
- Stack: FastAPI (8000) + React/Vite (5173) + FINN SQLite bank API (3000) + Ollama (11434).
  Launch: `python start_all.py` (logs/ + services.json; --stop/--status/--diagnose).
  Supervisor task: `scripts/supervise_stack.py` (Task Scheduler, respawns dead services).
- Dual venvs: project `.venv` (app + most tests) vs `banking-agent/.venv` (bank2ai/fastmcp,
  gate tests). Run each suite in its own venv.

## Bills / billflow
- Pipeline: `app/services/billflow/` (extractors, audit.py zero-trust report, currency.py
  detection, taxonomy, summaries). Analysis: `app/services/bill_analysis.py`.
- Currency is detected per document (headers + text + money-context + magnitude tie-break);
  frontend renders with `web-app/src/services/money.js` — never hardcode ¥.
- Business dashboard: `app/services/business_metrics.py` + `GET /api/billflow/business-dashboard`
  + `web-app/src/components/BusinessDashboard.jsx` (ECharts). Missing data -> `basis="sample"`
  with `methodology.required_fields`; UI labels Sample everywhere.
- BillsPage flow: "Bills" tab = clean upload/list; "Document Audit" tab = dashboard +
  audit panels together; Analyse jumps to Document Audit scoped to that bill.

## UI conventions
- Theme: dark default (#090a09 bg, #f4f3f1 text) / light (`html[data-theme='light']`,
  #eeefed bg, #30332f text). Brand accent: orange #ff6433. Charts must react to theme
  toggle (MutationObserver) — palette lives in BusinessDashboard PALETTES.
- Financial movement chips follow Chinese convention: up=red (#c96450), down=green (#5f8b6a).
- i18n: `web-app/src/context/LanguageContext.jsx` — `t()` falls back to the English key;
  add zh entries to `chinese` dict. Backend i18n: `app/i18n/{en,zh}.json` via `msg()`.
- Hardening (Nov 2026): config in `app/config.py`, state in DB (`transfer_state.py`),
  unified enforcement (`transfer_enforcement.py`), rate limits, MFA delivery seam,
  `scripts/backup_databases.py`. Report: `PRODUCTION_HARDENING_REPORT.md`. Tests: 281 green.
