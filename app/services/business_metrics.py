"""Monthly business operating dashboard metrics, derived from ledger rows.

The dashboard answers the management questions a monthly operating review
asks (revenue, gross profit, gross margin, collection rate, customer
concentration, receivable aging) from whatever the user's documents actually
contain — bank statement rows, invoice rows, or nothing at all.

Rules
-----
* Every figure is derived from the rows supplied; nothing is invented.  A
  metric whose inputs are absent is returned with ``basis="sample"`` plus the
  list of fields that would make it real, and the value shown is explicitly
  labelled illustrative by the UI.
* ``gross_profit`` is a **cash-basis estimate** — revenue minus operating
  outflows, transfers excluded — because ledgers carry no cost-of-goods-sold
  field.  The formula ships with the payload so the UI can state it, and the
  field needed for a true gross margin is listed in ``methodology``.
* Collection rate and receivable aging need invoice-level fields
  (``invoice_id, invoiced_amount, paid_amount, paid_date, due_date,
  customer``).  When rows carry them, real values are computed; otherwise the
  sample fallback ships with those fields listed.
* Insight thresholds (single-customer concentration 30%, top-5 60%, margin
  slip 0.3pp) are advisory defaults used to *trigger* messages, not industry
  standards.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any, Iterable, Optional

from app.services.bill_analysis import safe_category, sanitize_label
from app.services.billflow.summaries import annotate_directions
from app.services.billflow.taxonomy import classify_transaction_type

#: Outflow types that are financing / bookkeeping moves rather than operating
#: cost, so they stay out of the cash-basis gross profit estimate.
_NON_OPERATING_TYPES = {"transfer", "loan", "investment", "cash_withdrawal", "tax"}

#: Advisory trigger levels for the insight rules (documented, not standards).
CONCENTRATION_TOP1_TRIGGER_PCT = 30.0
CONCENTRATION_TOP5_TRIGGER_PCT = 60.0
MARGIN_SLIP_TRIGGER_PP = 0.3
OVERDUE_90_TRIGGER_PCT = 10.0

#: Invoice-level fields that turn the sample metrics into real ones.
RECEIVABLE_FIELDS = (
    "invoice_id",
    "customer",
    "invoiced_amount",
    "paid_amount",
    "paid_date",
    "due_date",
)
COGS_FIELDS = ("cost_of_goods_sold",)

#: Illustrative figures used when the ledger cannot answer a question.  They
#: exist so the layout is presentation-ready before data arrives; the UI marks
#: every one of them ``basis="sample"``.
_SAMPLE_KPIS = {
    "revenue": {"value": 1842000.0, "mom_pct": 12.4},
    "gross_profit": {"value": 161000.0, "mom_pct": 8.1},
    "gross_margin": {"value": 8.7, "mom_pp": -0.3},
    "collection_rate": {"value": 91.2, "mom_pp": 4.6},
}
_SAMPLE_TREND = [
    {"month": "2026-02", "revenue": 1420000.0, "gross_profit": 128000.0},
    {"month": "2026-03", "revenue": 1510000.0, "gross_profit": 140000.0},
    {"month": "2026-04", "revenue": 1380000.0, "gross_profit": 119000.0},
    {"month": "2026-05", "revenue": 1620000.0, "gross_profit": 150000.0},
    {"month": "2026-06", "revenue": 1639000.0, "gross_profit": 149000.0},
    {"month": "2026-07", "revenue": 1842000.0, "gross_profit": 161000.0},
]
_SAMPLE_MIX = [
    {"name": "螺纹钢", "value": 58.0},
    {"name": "高线盘螺", "value": 18.0},
    {"name": "热轧板卷", "value": 14.0},
    {"name": "型材", "value": 10.0},
]
_SAMPLE_CUSTOMERS = [
    {"name": "宏图物流", "value": 320000.0},
    {"name": "中建八局", "value": 286000.0},
    {"name": "鼎盛建工", "value": 255000.0},
    {"name": "恒昌钢构", "value": 198000.0},
    {"name": "江南地产", "value": 164000.0},
]
_SAMPLE_AR = [
    {"bucket": "current", "value": 64.0},
    {"bucket": "d31_60", "value": 22.0},
    {"bucket": "d61_90", "value": 8.0},
    {"bucket": "d90_plus", "value": 6.0},
]


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------

def _month_key(day: str) -> str:
    return str(day or "")[:7]


def _prev_month(month: str) -> Optional[str]:
    try:
        year, mon = int(month[:4]), int(month[5:7])
    except (TypeError, ValueError):
        return None
    if mon <= 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{mon - 1:02d}"


def _pct_change(current: float, previous: float) -> Optional[float]:
    if not previous:
        return None
    return round(100.0 * (current - previous) / previous, 1)


def _mom(value: Optional[float], unit: str) -> Optional[dict[str, Any]]:
    if value is None:
        return None
    return {"value": value, "unit": unit, "direction": "up" if value >= 0 else "down"}


def derive_receivables(txns: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract open/receivable invoice rows when the documents carry them.

    Bank statements never do; invoices parsed with due/paid columns do.  The
    empty list is the honest answer for plain statements and drives the
    sample fallback, so the code path exists the day richer documents arrive.
    """
    out: list[dict[str, Any]] = []
    for txn in txns:
        invoiced = txn.get("invoiced_amount")
        due = txn.get("due_date")
        if invoiced is None and due is None:
            continue
        try:
            invoiced_f = float(invoiced or 0)
        except (TypeError, ValueError):
            continue
        try:
            paid_f = float(txn.get("paid_amount") or 0)
        except (TypeError, ValueError):
            paid_f = 0.0
        out.append(
            {
                "invoice_id": txn.get("invoice_id") or txn.get("external_key") or "",
                "customer": sanitize_label(txn.get("customer") or txn.get("description"), 60),
                "invoiced_amount": invoiced_f,
                "paid_amount": paid_f,
                "paid_date": txn.get("paid_date"),
                "due_date": str(due)[:10] if due else None,
            }
        )
    return out


def dominant_currency(currencies: list[str]) -> tuple[str, bool]:
    """Pick the most frequent detected currency and flag mixed ledgers.

    Summing a ¥ ledger into a $ total would fabricate a number, so callers
    must restrict rows to the dominant currency when ``mixed`` is true.
    """
    counts: dict[str, int] = {}
    for code in currencies:
        key = str(code or "CNY").upper()
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return "CNY", False
    best = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return best, len(counts) > 1


# ----------------------------------------------------------------------
# Dashboard
# ----------------------------------------------------------------------

def build_business_dashboard(
    txns: list[dict[str, Any]],
    *,
    currency: str = "CNY",
    scope: Optional[dict[str, Any]] = None,
    as_of: Optional[str] = None,
) -> dict[str, Any]:
    """Compute the operating dashboard for one ledger.

    ``txns`` are ledger rows (``date``, ``description``, ``amount``,
    ``category`` and optionally invoice fields).  ``scope`` describes which
    bill / ledger the numbers came from so the UI can print it.
    """
    rows = [dict(row) for row in annotate_directions(list(txns))]
    for row in rows:
        row["transaction_type"] = row.get("transaction_type") or classify_transaction_type(
            row.get("description"), row.get("amount", 0), row.get("category")
        )

    # ---- per-month revenue / cost / cash-basis gross profit -------------
    months: dict[str, dict[str, float]] = {}
    for row in rows:
        key = _month_key(row.get("date"))
        if not key or key == "":
            continue
        bucket = months.setdefault(key, {"revenue": 0.0, "cost": 0.0, "count": 0})
        amount = abs(float(row.get("amount", 0) or 0))
        bucket["count"] += 1
        if row.get("direction") == "inflow":
            bucket["revenue"] += amount
        elif row.get("direction") == "outflow":
            if row.get("transaction_type") not in _NON_OPERATING_TYPES:
                bucket["cost"] += amount

    ordered_months = sorted(months)
    latest = ordered_months[-1] if ordered_months else None
    previous = _prev_month(latest) if latest else None

    def _metrics(month: Optional[str]) -> tuple[float, float, Optional[float]]:
        if not month or month not in months:
            return 0.0, 0.0, None
        revenue = months[month]["revenue"]
        profit = revenue - months[month]["cost"]
        margin = round(100.0 * profit / revenue, 1) if revenue else None
        return revenue, profit, margin

    revenue, profit, margin = _metrics(latest)
    prev_revenue, prev_profit, prev_margin = _metrics(previous)

    # ---- receivables: real when documents carry invoice fields ---------
    receivables = derive_receivables(rows)
    if receivables:
        invoiced_total = sum(item["invoiced_amount"] for item in receivables)
        paid_total = sum(min(item["paid_amount"], item["invoiced_amount"]) for item in receivables)
        collection_rate = round(100.0 * paid_total / invoiced_total, 1) if invoiced_total else None
        aging_source: Optional[list[dict[str, Any]]] = _age_receivables(receivables, as_of)
        collection_basis = "real"
    else:
        invoiced_total = paid_total = 0.0
        collection_rate = None
        aging_source = None
        collection_basis = "sample"

    def _kpi(key: str, value: Optional[float], unit: str, mom: Optional[dict], basis: str) -> dict:
        return {"key": key, "value": value, "unit": unit, "mom": mom, "basis": basis}

    kpis = [
        _kpi(
            "revenue",
            round(revenue, 2) if ordered_months else None,
            "money",
            _mom(_pct_change(revenue, prev_revenue), "pct") if ordered_months else None,
            "real" if ordered_months else "sample",
        ),
        _kpi(
            "gross_profit",
            round(profit, 2) if ordered_months else None,
            "money",
            _mom(_pct_change(profit, prev_profit), "pct") if ordered_months else None,
            "real" if ordered_months else "sample",
        ),
        _kpi(
            "gross_margin",
            margin,
            "pct",
            _mom(round(margin - prev_margin, 1), "pp")
            if (margin is not None and prev_margin is not None)
            else None,
            "real" if ordered_months else "sample",
        ),
        _kpi(
            "collection_rate",
            collection_rate,
            "pct",
            None,
            collection_basis,
        ),
    ]
    if any(kpi["basis"] == "sample" for kpi in kpis):
        for kpi in kpis:
            if kpi["basis"] == "sample" and kpi["value"] is None:
                sample = _SAMPLE_KPIS[kpi["key"]]
                kpi["value"] = sample["value"]
                kpi["mom"] = _mom(sample.get("mom_pct", sample.get("mom_pp")), "pct" if "mom_pct" in sample else "pp")

    # ---- trend: the last (up to) six months that carry data -------------
    trend = [
        {
            "month": key,
            "revenue": round(months[key]["revenue"], 2),
            "gross_profit": round(months[key]["revenue"] - months[key]["cost"], 2),
        }
        for key in ordered_months[-6:]
    ]

    # ---- revenue mix: by category when informative, else by source ------
    inflows = [row for row in rows if row.get("direction") == "inflow"]
    by_category: dict[str, float] = defaultdict(float)
    by_source: dict[str, dict[str, float]] = defaultdict(lambda: {"total": 0.0, "count": 0})
    for row in inflows:
        amount = abs(float(row.get("amount", 0) or 0))
        by_category[safe_category(row.get("category"))] += amount
        label = sanitize_label(row.get("description") or "Unknown", 40) or "Unknown"
        by_source[label]["total"] += amount
        by_source[label]["count"] += 1

    total_revenue = sum(by_category.values())
    category_items = sorted(by_category.items(), key=lambda kv: -kv[1])
    if total_revenue and len(category_items) >= 2:
        mix_basis = "category"
        mix_items = [{"name": name, "value": round(value, 2)} for name, value in category_items]
    elif total_revenue:
        mix_basis = "source"
        source_items = sorted(by_source.items(), key=lambda kv: -kv[1]["total"])
        top = source_items[:4]
        rest = sum(entry["total"] for _, entry in source_items[4:])
        mix_items = [{"name": name, "value": round(entry["total"], 2)} for name, entry in top]
        if rest > 0:
            mix_items.append({"name": "Other", "value": round(rest, 2)})
    else:
        mix_basis = "sample"
        mix_items = [dict(item) for item in _SAMPLE_MIX]

    # ---- top customers by sales (cash received per counterparty) -------
    source_rank = sorted(by_source.items(), key=lambda kv: -kv[1]["total"])
    if source_rank:
        customers_basis = "real"
        customers = [
            {
                "name": name,
                "value": round(entry["total"], 2),
                "count": int(entry["count"]),
                "share_pct": round(100.0 * entry["total"] / total_revenue, 1) if total_revenue else 0.0,
            }
            for name, entry in source_rank[:5]
        ]
    else:
        customers_basis = "sample"
        customers = [
            {"name": item["name"], "value": item["value"], "count": 1, "share_pct": 0.0}
            for item in _SAMPLE_CUSTOMERS
        ]

    # ---- receivable aging ---------------------------------------------
    if aging_source is not None:
        aging_basis = "real"
        aging = aging_source
    else:
        aging_basis = "sample"
        aging = [dict(item) for item in _SAMPLE_AR]

    insights = _insights(
        kpis=kpis,
        customers=customers,
        customers_basis=customers_basis,
        revenue_mom=_pct_change(revenue, prev_revenue) if ordered_months else None,
        margin_mom=(round(margin - prev_margin, 1) if (margin is not None and prev_margin is not None) else None),
        aging=aging if aging_basis == "real" else None,
    )

    return {
        "currency": (currency or "CNY").upper(),
        "scope": scope or {"type": "all"},
        "coverage": {
            "has_transactions": bool(rows),
            "month_count": len(ordered_months),
            "months": ordered_months[-6:],
            "latest_month": latest,
            "receivable_rows": len(receivables),
        },
        "kpis": kpis,
        "trend": trend if trend else [dict(item) for item in _SAMPLE_TREND],
        "trend_basis": "real" if trend else "sample",
        "revenue_mix": {"basis": mix_basis, "items": mix_items},
        "top_customers": {"basis": customers_basis, "items": customers},
        "ar_aging": {"basis": aging_basis, "items": aging},
        "insights": insights,
        "methodology": {
            "formulas": {
                "revenue": "sum of monthly inflows (transfers excluded)",
                "gross_profit": "revenue − operating outflows (cash basis; transfers, loans, investments, tax excluded)",
                "gross_margin": "gross_profit / revenue",
                "collection_rate": "Σ paid_amount / Σ invoiced_amount",
            },
            "required_fields": {
                "gross_profit": list(COGS_FIELDS),
                "collection_rate": list(RECEIVABLE_FIELDS),
                "ar_aging": list(RECEIVABLE_FIELDS),
            },
        },
    }


def _age_receivables(
    receivables: list[dict[str, Any]], as_of: Optional[str]
) -> list[dict[str, Any]]:
    """Bucket unpaid invoice amounts by days past due."""
    try:
        today = datetime.strptime(str(as_of)[:10], "%Y-%m-%d").date() if as_of else date.today()
    except ValueError:
        today = date.today()
    buckets = {"current": 0.0, "d31_60": 0.0, "d61_90": 0.0, "d90_plus": 0.0}
    for item in receivables:
        outstanding = max(item["invoiced_amount"] - item["paid_amount"], 0.0)
        if outstanding <= 0:
            continue
        due_raw = item.get("due_date")
        if not due_raw:
            buckets["current"] += outstanding
            continue
        try:
            due = datetime.strptime(str(due_raw)[:10], "%Y-%m-%d").date()
        except ValueError:
            buckets["current"] += outstanding
            continue
        overdue = (today - due).days
        if overdue <= 0:
            buckets["current"] += outstanding
        elif overdue <= 30:
            buckets["d31_60"] += outstanding
        elif overdue <= 60:
            buckets["d61_90"] += outstanding
        else:
            buckets["d90_plus"] += outstanding
    total = sum(buckets.values()) or 1.0
    order = ("current", "d31_60", "d61_90", "d90_plus")
    return [
        {"bucket": key, "value": round(100.0 * buckets[key] / total, 1)} for key in order
    ]


def _insights(
    *,
    kpis: list[dict[str, Any]],
    customers: list[dict[str, Any]],
    customers_basis: str,
    revenue_mom: Optional[float],
    margin_mom: Optional[float],
    aging: Optional[list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Up to three actionable notes, each carrying the numbers that fired it."""
    notes: list[dict[str, Any]] = []

    if margin_mom is not None and margin_mom <= -MARGIN_SLIP_TRIGGER_PP:
        if revenue_mom is not None and revenue_mom > 0:
            notes.append(
                {
                    "kind": "price_war_risk",
                    "severity": "high",
                    "data": {"revenue_mom_pct": revenue_mom, "margin_mom_pp": margin_mom},
                }
            )
        else:
            notes.append(
                {
                    "kind": "margin_squeeze",
                    "severity": "high",
                    "data": {
                        "revenue_mom_pct": revenue_mom,
                        "margin_mom_pp": margin_mom,
                    },
                }
            )

    if customers_basis == "real" and customers:
        top1_share = customers[0]["share_pct"]
        top5_share = round(sum(item["share_pct"] for item in customers), 1)
        if top1_share >= CONCENTRATION_TOP1_TRIGGER_PCT or top5_share >= CONCENTRATION_TOP5_TRIGGER_PCT:
            notes.append(
                {
                    "kind": "concentration_risk",
                    "severity": "medium",
                    "data": {
                        "top_customer": customers[0]["name"],
                        "top1_share_pct": top1_share,
                        "top5_share_pct": top5_share,
                    },
                }
            )

    if aging is not None:
        overdue_90 = next((item["value"] for item in aging if item["bucket"] == "d90_plus"), 0.0)
        if overdue_90 >= OVERDUE_90_TRIGGER_PCT:
            notes.append(
                {
                    "kind": "overdue_receivables",
                    "severity": "high",
                    "data": {"overdue_90_share_pct": overdue_90},
                }
            )
    else:
        notes.append(
            {
                "kind": "receivables_data_gap",
                "severity": "info",
                "data": {"required_fields": list(RECEIVABLE_FIELDS)},
            }
        )

    return notes[:3]
