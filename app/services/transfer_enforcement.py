"""Shared enforcement helpers for every money path.

The okgate-backed stack (``app/services/banking_service.py``) and the FINN chat
stack (``app/routers/banking_agent.py``) must answer to the *same* security
decisions.  This module holds the pieces that are channel-independent so the
FINN path stops being a weaker re-implementation:

* **kill switch** — the operator's ``.okgate/KILL`` file / ``OKGATE_KILL`` env
  (as configured in ``okgate.yaml``'s ``kill`` block) refuses *everything*,
  including the FINN chat path, which previously ignored it entirely.
* **tier classification** — the single :func:`classify` from
  ``banking_agent.gate.tiers`` (backed by ``okgate.yaml``) instead of inline
  threshold comparisons.
* **tamper-evident audit** — every security decision goes through the hash-
  chained :class:`~app.core.security.audit_ledger.DecisionLedger`, the same one
  ``banking_service`` writes to.

okgate remains the enforcement point for the bank2ai upstream; this module
gives the FINN path the same kill switch, tier vocabulary and audit trail.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

#: banking-agent/ lives one level up from app/.
_GATE_ROOT = Path(__file__).resolve().parents[2] / "banking-agent"
_POLICY = _GATE_ROOT / "okgate.yaml"

# The gate package (standalone process) must be importable; the router also
# does this, but this module is imported by services too.
import sys

if str(_GATE_ROOT) not in sys.path:
    sys.path.insert(0, str(_GATE_ROOT))

from banking_agent.gate.tiers import classify as _classify  # noqa: E402
from banking_agent.gate.contract import TieredCall  # noqa: E402


# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------


def _kill_config() -> tuple[Path, str]:
    """Read ``kill.file`` / ``kill.env`` from okgate.yaml (fall back to defaults)."""
    kill_file = _GATE_ROOT / ".okgate" / "KILL"
    kill_env = "OKGATE_KILL"
    try:
        import yaml

        policy = yaml.safe_load(_POLICY.read_text(encoding="utf-8")) or {}
        kill = policy.get("kill") or {}
        if kill.get("file"):
            kill_file = _GATE_ROOT / str(kill["file"])
        if kill.get("env"):
            kill_env = str(kill["env"])
    except Exception:  # fail closed on the defaults above
        logger.exception("Could not read kill-switch config from %s; using defaults", _POLICY)
    return kill_file, kill_env


_KILL_FILE, _KILL_ENV = _kill_config()


def kill_switch_engaged() -> Optional[str]:
    """Return the refusal reason when the kill switch is up, else None.

    Checked by okgate for every tool call; the FINN chat path now consults the
    same signal so an operator can stop *all* money movement from one place.
    """
    if _KILL_FILE.exists():
        return f"kill switch engaged (file {_KILL_FILE.name}); all operations are refused"
    if os.environ.get(_KILL_ENV):
        return f"kill switch engaged (env {_KILL_ENV}); all operations are refused"
    return None


# ---------------------------------------------------------------------------
# Tier classification
# ---------------------------------------------------------------------------


def classify_transfer(
    tool: str,
    args: Optional[Mapping[str, Any]] = None,
    daily_spent_cny: Any = None,
) -> TieredCall:
    """Classify one prospective call with the shared okgate-backed rules."""
    from decimal import Decimal

    spent = Decimal("0") if daily_spent_cny is None else Decimal(str(daily_spent_cny))
    return _classify(tool=tool, args=args or {}, daily_spent_cny=spent)


# ---------------------------------------------------------------------------
# Tamper-evident audit
# ---------------------------------------------------------------------------


def audit_decision(
    actor: str,
    action: str,
    payload: dict[str, Any],
    outcome: str,
    metadata: Optional[dict[str, Any]] = None,
) -> None:
    """Append a security decision to the hash-chained ledger.

    Ledger failures never block the operation itself — an unavailable ledger
    is logged and dropped, matching ``banking_service._log_decision``.
    """
    try:
        from app.core.security.audit_ledger import decision_ledger

        if decision_ledger is not None:
            decision_ledger.append(actor, action, payload, outcome, metadata or {})
    except Exception:
        logger.exception("Could not append to the decision ledger (action=%s)", action)
