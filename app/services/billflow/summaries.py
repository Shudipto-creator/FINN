"""Spending summaries by category, merchant, and period."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple


INFLOW_CATEGORIES = {"Income", "Transfer"}


def _direction(txn: Dict[str, Any]) -> str:
    """Classify a row's cash direction as ``outflow``, ``inflow`` or ``neutral``.

    A precomputed ``direction`` wins when present: :func:`annotate_directions`
    resolves it once per document, where the document-level sign convention is
    known. That matters because "positive means purchase" is only true for
    credit-card exports; on a bank statement a positive amount is money *in*.

    Transfers between the user's own accounts are neutral: counting them as
    spending double-counts money that never left, and counting them as income
    invents earnings.
    """
    explicit = txn.get("direction")
    if explicit in ("outflow", "inflow", "neutral"):
        return str(explicit)

    amount = float(txn.get("amount", 0) or 0)
    category = (txn.get("category") or "").strip()
    if category == "Transfer":
        return "neutral"
    if category in INFLOW_CATEGORIES:
        # "Income" is inflow unless the sign says the money came back out.
        return "inflow" if amount >= 0 else "outflow"
    if amount < 0:
        return "outflow"
    # Credit-card style exports store purchases as positive amounts.
    return "outflow"


def annotate_directions(transactions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return copies of ``transactions`` with each row's direction resolved.

    The convention is decided for the document as a whole:

    * If any amount is negative, the statement is **signed** - the sign is
      authoritative, so a positive row is money in and a negative row is money
      out, whatever its category says.
    * If every amount is positive, the statement is **unsigned** - typical of
      credit-card exports - so a positive row with a spending category is a
      purchase.

    Resolving this once prevents the two conventions from being mixed inside a
    single report, which is how a ¥31.20 interest credit was previously counted
    as spending.
    """
    signed = any(float(t.get("amount", 0) or 0) < 0 for t in transactions)
    annotated: List[Dict[str, Any]] = []
    for txn in transactions:
        item = dict(txn)
        amount = float(item.get("amount", 0) or 0)
        category = (item.get("category") or "").strip()
        if category == "Transfer":
            direction = "neutral"
        elif category in INFLOW_CATEGORIES:
            direction = "inflow" if amount >= 0 else "outflow"
        elif not signed:
            direction = "outflow"
        else:
            direction = "outflow" if amount < 0 else "inflow"
        item["direction"] = direction
        annotated.append(item)
    return annotated


def _is_outflow(txn: Dict[str, Any]) -> bool:
    return _direction(txn) == "outflow"


def _is_inflow(txn: Dict[str, Any]) -> bool:
    return _direction(txn) == "inflow"


def flow_split(transactions: List[Dict[str, Any]]) -> Tuple[float, float, float]:
    """Return ``(spending, income, neutral)`` totals for a transaction list.

    Single source of truth for the three figures every report quotes, so the
    per-period table and the headline totals can never disagree.
    """
    spending = income = neutral = 0.0
    for txn in transactions:
        amount = abs(float(txn.get("amount", 0) or 0))
        if not amount:
            continue
        direction = _direction(txn)
        if direction == "outflow":
            spending += amount
        elif direction == "inflow":
            income += amount
        else:
            neutral += amount
    return round(spending, 2), round(income, 2), round(neutral, 2)


def _spend_amount(txn: Dict[str, Any]) -> float:
    return abs(float(txn.get("amount", 0) or 0))


def filter_by_date(
    transactions: List[Dict[str, Any]],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    out = []
    for txn in transactions:
        d = (txn.get("date") or "")[:10]
        if start_date and d < start_date:
            continue
        if end_date and d > end_date:
            continue
        out.append(txn)
    return out


def spending_by_category(
    transactions: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    totals: Dict[str, float] = defaultdict(float)
    counts: Dict[str, int] = defaultdict(int)
    for txn in transactions:
        if not _is_outflow(txn):
            continue
        cat = (txn.get("category") or "Other").strip() or "Other"
        if cat in INFLOW_CATEGORIES:
            continue
        totals[cat] += _spend_amount(txn)
        counts[cat] += 1

    grand = sum(totals.values()) or 1.0
    rows = [
        {
            "category": cat,
            "total": round(total, 2),
            "count": counts[cat],
            "share_pct": round(100.0 * total / grand, 2),
        }
        for cat, total in totals.items()
    ]
    rows.sort(key=lambda r: r["total"], reverse=True)
    return rows


def spending_by_merchant(
    transactions: List[Dict[str, Any]],
    limit: int = 25,
) -> List[Dict[str, Any]]:
    totals: Dict[str, float] = defaultdict(float)
    counts: Dict[str, int] = defaultdict(int)
    for txn in transactions:
        if not _is_outflow(txn):
            continue
        merchant = (txn.get("description") or "Unknown").strip()
        totals[merchant] += _spend_amount(txn)
        counts[merchant] += 1

    rows = [
        {
            "merchant": merchant,
            "total": round(total, 2),
            "count": counts[merchant],
        }
        for merchant, total in totals.items()
    ]
    rows.sort(key=lambda r: r["total"], reverse=True)
    return rows[:limit]


def monthly_trend(transactions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    spend: Dict[str, float] = defaultdict(float)
    income: Dict[str, float] = defaultdict(float)
    for txn in transactions:
        month = (txn.get("date") or "")[:7]
        if not month:
            continue
        amount = float(txn.get("amount", 0) or 0)
        category = (txn.get("category") or "").strip()
        if category == "Income" or (amount > 0 and category == "Income"):
            income[month] += abs(amount)
        elif _is_outflow(txn):
            spend[month] += _spend_amount(txn)
        elif amount > 0 and category not in {"Transfer"}:
            # Heuristic income
            if category == "Income":
                income[month] += abs(amount)

    months = sorted(set(spend) | set(income))
    return [
        {
            "month": m,
            "spending": round(spend.get(m, 0.0), 2),
            "income": round(income.get(m, 0.0), 2),
            "net": round(income.get(m, 0.0) - spend.get(m, 0.0), 2),
        }
        for m in months
    ]


def build_summary(
    transactions: List[Dict[str, Any]],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    group_by: str = "category",
) -> Dict[str, Any]:
    """Answer 'Where did my money go?' with structured local math."""
    scoped = filter_by_date(transactions, start_date, end_date)
    outflows = [t for t in scoped if _is_outflow(t)]
    inflows = [
        t
        for t in scoped
        if (t.get("category") or "") == "Income"
        or (
            float(t.get("amount", 0) or 0) > 0
            and (t.get("category") or "") not in {"", "Transfer"}
            and (t.get("category") or "") == "Income"
        )
    ]
    # Broader income: positive + Income category
    income_total = 0.0
    for t in scoped:
        amt = float(t.get("amount", 0) or 0)
        cat = (t.get("category") or "").strip()
        if cat == "Income":
            income_total += abs(amt)
        elif amt > 0 and cat not in {"Transfer"} and cat == "Income":
            income_total += abs(amt)

    spend_total = sum(_spend_amount(t) for t in outflows)
    by_category = spending_by_category(scoped)
    by_merchant = spending_by_merchant(scoped)
    trend = monthly_trend(scoped)

    breakdown = by_category if group_by != "merchant" else by_merchant

    return {
        "question": "Where did my money go?",
        "privacy": "All calculations ran locally in SQLite — no bank data left this machine.",
        "date_range": {
            "start": start_date or (min((t["date"] for t in scoped), default=None)),
            "end": end_date or (max((t["date"] for t in scoped), default=None)),
        },
        "totals": {
            "spending": round(spend_total, 2),
            "income": round(income_total, 2),
            "net": round(income_total - spend_total, 2),
            "transaction_count": len(scoped),
            "outflow_count": len(outflows),
        },
        "by_category": by_category,
        "by_merchant": by_merchant,
        "monthly_trend": trend,
        "breakdown": breakdown,
        "top_category": by_category[0] if by_category else None,
        "answer_text": _narrate(spend_total, income_total, by_category, start_date, end_date),
    }


def _narrate(
    spend_total: float,
    income_total: float,
    by_category: List[Dict[str, Any]],
    start_date: Optional[str],
    end_date: Optional[str],
) -> str:
    period = "the selected period"
    if start_date and end_date:
        period = f"{start_date} → {end_date}"
    elif start_date:
        period = f"since {start_date}"
    elif end_date:
        period = f"through {end_date}"

    if not by_category:
        return f"No categorized spending found for {period}."

    top = by_category[:3]
    parts = ", ".join(f"{c['category']} ${c['total']:,.2f} ({c['share_pct']}%)" for c in top)
    return (
        f"For {period} you spent ${spend_total:,.2f} "
        f"(income recorded ${income_total:,.2f}). "
        f"Top categories: {parts}."
    )


def money_gone_answer(
    transactions: List[Dict[str, Any]],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Convenience wrapper used by Ask CFO / BillFlow ask endpoint."""
    return build_summary(transactions, start_date=start_date, end_date=end_date)
