"""Transaction *type* and *structure* taxonomy for bill analysis.

Spending categories ("Dining", "Utilities") answer *what the money was for*.
The reports also need to answer *what kind of movement this was* and *how it is
shaped*, which is a different axis:

* **Type** - income, expense, transfer, fee, interest, refund, subscription,
  loan, tax, cash withdrawal, investment. Two ¥128 rows can both be "Utilities"
  while one is a recurring subscription and the other a one-off top-up.
* **Structure** - direction (inflow/outflow), posting side (debit/credit),
  recurrence (recurring/one-off), and magnitude band. Structure is derived from
  the row itself rather than from its wording, so it stays stable even when a
  description is abbreviated or in another language.

Both are pure functions of the transaction list, evaluated in a fixed rule
order, so a report is byte-identical when regenerated from the same data.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional

from app.services.billflow.summaries import INFLOW_CATEGORIES, _direction

#: Type keys returned by :func:`classify_transaction_type`, in display order.
TRANSACTION_TYPES: tuple[str, ...] = (
    "income",
    "expense",
    "transfer",
    "subscription",
    "fee",
    "interest",
    "refund",
    "loan",
    "tax",
    "cash_withdrawal",
    "investment",
    "other",
)

TYPE_DESCRIPTIONS: Dict[str, str] = {
    "income": "Salary, client payments, deposits recognised as earnings",
    "expense": "Ordinary spending at a merchant or supplier",
    "transfer": "Movement between the user's own accounts",
    "subscription": "Recurring plan, membership or monthly service",
    "fee": "Bank, service, ATM or late fees",
    "interest": "Interest earned or charged",
    "refund": "Reversal, refund or chargeback",
    "loan": "Loan drawdown, EMI, instalment or mortgage payment",
    "tax": "Tax payment, filing or deduction",
    "cash_withdrawal": "ATM or counter cash withdrawal",
    "investment": "Funds, securities or other investments",
    "other": "Movement that matches no type rule",
}

#: Ordered rules: first match wins, so specific types precede generic ones.
#: Patterns are matched case-insensitively against the description.
_TYPE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("interest", re.compile(r"\binterest\b|利息", re.IGNORECASE)),
    # "Fee" is unambiguous; a bare "charge" is not, because card statements
    # label ordinary purchases "CHARGE". Only a qualified charge counts as a fee.
    ("fee", re.compile(
        r"\bfees?\b|\bsurcharge\b"
        r"|\b(?:service|late|bank|annual|monthly|overdraft|maintenance|processing|admin(?:istration)?|transaction|transfer)\s+charges?\b"
        r"|手续费|服务费|管理费|年费|工本费",
        re.IGNORECASE,
    )),
    ("subscription", re.compile(r"\bsubscription\b|\bmembership\b|订阅|会员|套餐|月费|包月", re.IGNORECASE)),
    ("refund", re.compile(r"\brefund\b|\breversal\b|\bchargeback\b|退款|退货|冲正", re.IGNORECASE)),
    ("cash_withdrawal", re.compile(r"\batm\b|\bcash\s+withdrawal\b|取现|取款|提现", re.IGNORECASE)),
    ("tax", re.compile(r"\btax\b|\bgst\b|\bvat\b|\btds\b|纳税|增值税|完税", re.IGNORECASE)),
    ("loan", re.compile(r"\bloan\b|\bemi\b|\binstal?lment\b|\bmortgage\b|贷款|还款|分期|按揭", re.IGNORECASE)),
    ("investment", re.compile(r"\binvestment\b|\bmutual\s+fund\b|\bstocks?\b|\bsecurities\b|投资|基金|股票|理财|证券", re.IGNORECASE)),
    ("transfer", re.compile(r"\btransfer\b|\bneft\b|\brtgs\b|\bupi\b|\bzelle\b|\bvenmo\b|\bwire\b|\bremittance\b|转账|汇款|转入|转出|划转", re.IGNORECASE)),
    ("income", re.compile(r"\bsalary\b|\bpayroll\b|\bdirect\s+deposit\b|\bpaycheque?\b|\bclient\s+payment\b|工资|薪资|报销", re.IGNORECASE)),
)

#: Upper bounds (inclusive) for the first bands; anything above is "large".
#: Thresholds are in the reporting currency (CNY) and deliberately coarse: the
#: band is a shape indicator, not a budgeting limit.
_SIZE_BANDS: tuple[tuple[str, float], ...] = (
    ("micro", 50.0),
    ("small", 500.0),
    ("medium", 5000.0),
)
_SIZE_ORDER = ("micro", "small", "medium", "large")


def classify_transaction_type(
    description: Any,
    amount: float,
    category: Optional[str] = None,
) -> str:
    """Return the type key for one transaction.

    Wording is checked first, because "ATM withdrawal" categorised as Transfer
    is still a cash withdrawal. Category is the fallback for rows whose
    description says nothing useful.
    """
    text = str(description or "")
    for type_key, pattern in _TYPE_RULES:
        if pattern.search(text):
            return type_key

    category_name = (category or "").strip()
    # A row categorised as a transfer is a transfer even when the description is
    # unhelpful ("Payment to supplier"). Without this, such a row was typed as
    # income because "Transfer" is one of INFLOW_CATEGORIES, which inflated the
    # income figure in the type breakdown.
    if category_name == "Transfer":
        return "transfer"
    if category_name in INFLOW_CATEGORIES:
        return "income"
    if float(amount or 0) < 0:
        return "expense"
    return "other"


def size_band(amount: float) -> str:
    magnitude = abs(float(amount or 0))
    for band, upper in _SIZE_BANDS:
        if magnitude <= upper:
            return band
    return "large"


def describe_structure(txn: Dict[str, Any]) -> Dict[str, Any]:
    """Structural descriptors for one transaction.

    ``direction`` has three values. A transfer between the user's own accounts
    is ``neutral``: it is neither spending nor income, and the reports must not
    count it as either. ``posting`` still describes the account entry itself,
    so a neutral row keeps the side implied by its sign.
    """
    amount = float(txn.get("amount", 0) or 0)
    direction = _direction(txn)
    if direction == "outflow":
        posting = "debit"
    elif direction == "inflow":
        posting = "credit"
    else:
        posting = "debit" if amount < 0 else "credit"
    return {
        "direction": direction,
        "posting": posting,
        "recurrence": "recurring" if txn.get("is_recurring") else "one_off",
        "size_band": size_band(amount),
    }


def _bucket() -> Dict[str, float]:
    return {"total": 0.0, "count": 0}


def _rows(buckets: Dict[str, Dict[str, float]], order: Iterable[str], grand: float) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for key in order:
        bucket = buckets.get(key)
        if not bucket or not bucket["count"]:
            continue
        rows.append(
            {
                "key": key,
                "total": round(bucket["total"], 2),
                "count": int(bucket["count"]),
                "share_pct": round(100.0 * bucket["total"] / grand, 2) if grand else 0.0,
            }
        )
    # Largest first, then a stable alphabetical tiebreak for determinism.
    return sorted(rows, key=lambda row: (-row["total"], row["key"]))


def summarise_types(transactions: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Totals per transaction type, with direction and share of total flow."""
    totals: Dict[str, Dict[str, float]] = defaultdict(_bucket)
    directions: Dict[str, str] = {}
    grand = 0.0
    for txn in transactions:
        amount = abs(float(txn.get("amount", 0) or 0))
        if not amount:
            continue
        type_key = txn.get("transaction_type") or classify_transaction_type(
            txn.get("description"), txn.get("amount", 0), txn.get("category")
        )
        directions.setdefault(type_key, describe_structure(txn)["direction"])
        totals[type_key]["total"] += amount
        totals[type_key]["count"] += 1
        grand += amount

    rows = []
    for type_key in TRANSACTION_TYPES:
        bucket = totals.get(type_key)
        if not bucket or not bucket["count"]:
            continue
        rows.append(
            {
                "type": type_key,
                "direction": directions.get(type_key, "outflow"),
                "total": round(bucket["total"], 2),
                "count": int(bucket["count"]),
                "share_pct": round(100.0 * bucket["total"] / grand, 2) if grand else 0.0,
            }
        )
    return sorted(rows, key=lambda row: (-row["total"], row["type"]))


def summarise_structure(transactions: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate the structural shape of a transaction set."""
    direction: Dict[str, Dict[str, float]] = defaultdict(_bucket)
    posting: Dict[str, Dict[str, float]] = defaultdict(_bucket)
    recurrence: Dict[str, Dict[str, float]] = defaultdict(_bucket)
    bands: Dict[str, Dict[str, float]] = defaultdict(_bucket)
    grand = 0.0
    signed = False

    for txn in transactions:
        amount = float(txn.get("amount", 0) or 0)
        if amount < 0:
            signed = True
        magnitude = abs(amount)
        if not magnitude:
            continue
        structure = describe_structure(txn)
        for bucket_map, key in (
            (direction, structure["direction"]),
            (posting, structure["posting"]),
            (recurrence, structure["recurrence"]),
            (bands, structure["size_band"]),
        ):
            bucket_map[key]["total"] += magnitude
            bucket_map[key]["count"] += 1
        grand += magnitude

    return {
        "direction": _rows(direction, ("outflow", "inflow", "neutral"), grand),
        "posting": _rows(posting, ("debit", "credit"), grand),
        "recurrence": _rows(recurrence, ("recurring", "one_off"), grand),
        "size_band": _rows(bands, _SIZE_ORDER, grand),
        "sign_convention": "signed" if signed else "unsigned",
        "totals": {
            "flow": round(grand, 2),
            "outflow": round(direction.get("outflow", {}).get("total", 0.0), 2),
            "inflow": round(direction.get("inflow", {}).get("total", 0.0), 2),
            "neutral": round(direction.get("neutral", {}).get("total", 0.0), 2),
            "count": int(sum(bucket["count"] for bucket in direction.values())),
        },
    }


__all__ = [
    "TRANSACTION_TYPES",
    "TYPE_DESCRIPTIONS",
    "classify_transaction_type",
    "describe_structure",
    "size_band",
    "summarise_structure",
    "summarise_types",
]
