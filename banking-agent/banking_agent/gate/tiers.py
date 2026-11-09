"""Green / Yellow / Red classification — Track 2 §III.1.

This is the part of the security design that **cannot** live in okgate.
okgate's caps are hard blocks with no notion of "and then the user proves who
they are", so strong verification for Red operations has to be decided here,
before the call is allowed to leave for the proxy.

The rule that matters is about the *daily cumulative total*, not the single
amount:

    "Yellow — small transfers with a daily cumulative total of ¥1,000 or less"
    "Red    — large transfers with a daily cumulative total over ¥1,000"

so a ¥600 transfer is Yellow in the morning and Red once ¥600 has already
been authorised today. Classification therefore takes today's committed total
as an input.

Tool lists are no longer hand-maintained here: they are parsed from
``okgate.yaml``'s ``classify`` / ``approval`` blocks at import time, so the
policy file stays the single source of truth for *which tool is what*. This
module only decides *what each class means* (Green runs, spend is tiered by
amount, write needs a human).

Fail closed: if ``okgate.yaml`` is missing or unparseable, every pattern list
is empty and ``classify`` returns RED for every tool — and okgate itself will
independently refuse the call (``classify.unknown: block``). An unclassified
tool is never allowed.
"""

from __future__ import annotations

import fnmatch
import logging
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import yaml

from .contract import YELLOW_DAILY_CEILING_CNY, Tier, TieredCall

logger = logging.getLogger(__name__)

#: okgate.yaml lives at the gate project root (two levels above this file:
#: gate/ -> banking_agent/ -> banking-agent/).
POLICY_PATH = Path(__file__).resolve().parents[2] / "okgate.yaml"

#: Operations that always require strong verification, whatever the amount.
#: Track 2 lists password changes, lost-card reporting and unblocking, and
#: investment-product subscriptions. bank2ai's standardized surface does not
#: include those tools yet — when a scenario owner adds one, its name goes
#: here *and* into okgate.yaml's classify/approval blocks. (This list cannot
#: come from okgate.yaml: okgate has no MFA concept at all.)
MFA_TOOLS = frozenset()


def _load_policy_lists() -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Read (read, spend, write, approval) tool patterns from okgate.yaml.

    Everything fails closed: a missing or unreadable policy yields empty
    lists, which makes :func:`classify` refuse every tool.
    """
    try:
        policy = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8")) or {}
        classify_block = policy.get("classify") or {}
        approval_block = policy.get("approval") or {}
        read = tuple(str(item) for item in classify_block.get("read") or ())
        spend = tuple(str(item) for item in classify_block.get("spend") or ())
        write = tuple(str(item) for item in classify_block.get("write") or ())
        approval = tuple(str(item) for item in approval_block.get("tools") or ())
    except (OSError, yaml.YAMLError, TypeError, ValueError):
        logger.exception("Could not read tool classification from %s; failing closed", POLICY_PATH)
        return (), (), (), ()
    return read, spend, write, approval


_READ_PATTERNS, _SPEND_PATTERNS, _WRITE_TOOLS, _APPROVAL_TOOLS = _load_policy_lists()


def _matches(tool: str, patterns: Sequence[str]) -> bool:
    """Glob match: okgate's classify block allows entries like ``get-*``."""
    return any(fnmatch.fnmatchcase(tool, pattern) for pattern in patterns)


def is_read_tool(tool: str) -> bool:
    return _matches(tool, _READ_PATTERNS)


def is_spend_tool(tool: str) -> bool:
    """Money-moving tools whose arguments carry the amount (okgate prices them)."""
    return _matches(tool, _SPEND_PATTERNS)


def is_confirm_tool(tool: str) -> bool:
    """Irreversible tools a human must confirm (okgate ``approval.tools`` ∪ ``write``)."""
    return _matches(tool, _APPROVAL_TOOLS) or _matches(tool, _WRITE_TOOLS)


#: Backwards-compatible concrete sets (patterns with wildcards are omitted —
#: use the ``is_*_tool`` helpers for classification; these remain for callers
#: that need the literal names, e.g. charging spend on the priced tool).
def _concrete(patterns: Iterable[str]) -> frozenset[str]:
    return frozenset(p for p in patterns if "*" not in p and "?" not in p)


GREEN_TOOLS = _concrete(_READ_PATTERNS)
TRANSFER_TOOLS = _concrete(_SPEND_PATTERNS)
CONFIRM_TOOLS = _concrete(_APPROVAL_TOOLS) | _concrete(_WRITE_TOOLS)


def to_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def classify(
    *,
    tool: str,
    args: Mapping[str, Any] | None = None,
    daily_spent_cny: Decimal = Decimal("0"),
) -> TieredCall:
    """Decide the access tier for one prospective tool call."""
    args = args or {}

    if tool in MFA_TOOLS:
        return TieredCall(
            tool=tool,
            tier=Tier.RED,
            reason=f"'{tool}' is a strong-verification operation regardless of amount",
        )

    if is_read_tool(tool):
        return TieredCall(
            tool=tool,
            tier=Tier.GREEN,
            reason="read-only operation; executed after intent is confirmed, no secondary confirmation",
        )

    if is_spend_tool(tool):
        amount = to_decimal(args.get("amount", 0))
        projected = daily_spent_cny + amount
        if projected > YELLOW_DAILY_CEILING_CNY:
            return TieredCall(
                tool=tool,
                tier=Tier.RED,
                reason=(
                    f"daily cumulative would reach ¥{projected:,.2f}, over the "
                    f"¥{YELLOW_DAILY_CEILING_CNY:,.0f} ceiling"
                ),
                amount_cny=amount,
                projected_daily_cny=projected,
            )
        return TieredCall(
            tool=tool,
            tier=Tier.YELLOW,
            reason=(
                f"daily cumulative would reach ¥{projected:,.2f}, within the "
                f"¥{YELLOW_DAILY_CEILING_CNY:,.0f} ceiling"
            ),
            amount_cny=amount,
            projected_daily_cny=projected,
        )

    if is_confirm_tool(tool):
        return TieredCall(
            tool=tool,
            tier=Tier.YELLOW,
            reason="irreversible operation; the user must confirm the details before execution",
        )

    # Fail closed.
    return TieredCall(
        tool=tool,
        tier=Tier.RED,
        reason=f"'{tool}' is not classified; unknown tools fail closed",
    )


__all__ = [
    "GREEN_TOOLS",
    "MFA_TOOLS",
    "POLICY_PATH",
    "TRANSFER_TOOLS",
    "CONFIRM_TOOLS",
    "classify",
    "is_confirm_tool",
    "is_read_tool",
    "is_spend_tool",
    "to_decimal",
]
