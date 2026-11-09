"""Tests for the monthly business operating dashboard.

The contract under test: every figure is derived from the rows, metrics the
rows cannot support come back as ``basis="sample"`` with the required fields
listed, and insights carry the numbers that fired them.
"""

from __future__ import annotations

from app.services.business_metrics import (
    build_business_dashboard,
    derive_receivables,
    dominant_currency,
)

TXNS = [
    # 2026-06
    {"date": "2026-06-05", "description": "Customer A payment", "amount": 100000.0, "category": "Income"},
    {"date": "2026-06-10", "description": "Supplier steel", "amount": -70000.0, "category": "Other"},
    # 2026-07 (revenue up, margin down -> price war trigger)
    {"date": "2026-07-05", "description": "Customer A payment", "amount": 150000.0, "category": "Income"},
    {"date": "2026-07-08", "description": "Customer B payment", "amount": 30000.0, "category": "Income"},
    {"date": "2026-07-12", "description": "Supplier steel", "amount": -150000.0, "category": "Other"},
    {"date": "2026-07-20", "description": "Transfer to savings", "amount": -20000.0, "category": "Transfer"},
]


def _dashboard(txns=None, **kwargs):
    return build_business_dashboard(txns if txns is not None else TXNS, **kwargs)


# ----------------------------------------------------------------------
# KPIs derived from rows
# ----------------------------------------------------------------------

def test_kpis_derived_from_rows():
    payload = _dashboard()
    kpis = {kpi["key"]: kpi for kpi in payload["kpis"]}

    assert kpis["revenue"]["basis"] == "real"
    assert kpis["revenue"]["value"] == 180000.0  # July inflows only
    # Gross profit is cash-basis: 180000 - 150000 (transfer excluded)
    assert kpis["gross_profit"]["value"] == 30000.0
    assert kpis["gross_margin"]["value"] == 16.7


def test_mom_changes_use_previous_month():
    payload = _dashboard()
    kpis = {kpi["key"]: kpi for kpi in payload["kpis"]}
    # June revenue 100000 -> July 180000 = +80%
    assert kpis["revenue"]["mom"]["value"] == 80.0
    assert kpis["revenue"]["mom"]["direction"] == "up"
    # June margin (100000-70000)/100000 = 30.0 -> July 16.7 = -13.3pp
    assert kpis["gross_margin"]["mom"]["unit"] == "pp"
    assert kpis["gross_margin"]["mom"]["value"] == -13.3


def test_transfers_never_count_as_revenue_or_cost():
    payload = _dashboard()
    assert all(item["gross_profit"] != -20000.0 for item in payload["trend"])


# ----------------------------------------------------------------------
# Sample fallback when rows cannot answer
# ----------------------------------------------------------------------

def test_empty_ledger_falls_back_to_sample_with_required_fields():
    payload = _dashboard([])
    kpis = {kpi["key"]: kpi for kpi in payload["kpis"]}
    assert all(kpi["basis"] == "sample" for kpi in kpis.values())
    assert kpis["revenue"]["value"] > 0  # illustrative figure is present
    assert payload["trend_basis"] == "sample"
    required = payload["methodology"]["required_fields"]
    assert "due_date" in required["collection_rate"]
    assert "cost_of_goods_sold" in required["gross_profit"]


def test_collection_rate_is_sample_without_invoice_fields():
    payload = _dashboard()
    kpis = {kpi["key"]: kpi for kpi in payload["kpis"]}
    assert kpis["collection_rate"]["basis"] == "sample"
    kinds = {note["kind"] for note in payload["insights"]}
    assert "receivables_data_gap" in kinds


def test_collection_rate_real_when_rows_carry_invoice_fields():
    rows = TXNS + [
        {
            "date": "2026-07-01",
            "description": "INV-1 Customer A",
            "amount": 0.0,
            "category": "Income",
            "invoiced_amount": 100000.0,
            "paid_amount": 91200.0,
            "due_date": "2026-07-31",
            "paid_date": "2026-07-25",
            "customer": "Customer A",
        }
    ]
    payload = _dashboard(rows)
    kpis = {kpi["key"]: kpi for kpi in payload["kpis"]}
    assert kpis["collection_rate"]["basis"] == "real"
    assert kpis["collection_rate"]["value"] == 91.2
    assert payload["ar_aging"]["basis"] == "real"


# ----------------------------------------------------------------------
# Mix, customers, aging
# ----------------------------------------------------------------------

def test_revenue_mix_prefers_categories_when_informative():
    rows = [
        {"date": "2026-07-01", "description": "a", "amount": 10.0, "category": "Income"},
        # Negative amount marks the document as signed, so this positive row
        # is money in even though its category is not "Income".
        {"date": "2026-07-02", "description": "b", "amount": 5.0, "category": "Dining"},
        {"date": "2026-07-03", "description": "c", "amount": -1.0, "category": "Other"},
    ]
    payload = _dashboard(rows)
    assert payload["revenue_mix"]["basis"] == "category"


def test_revenue_mix_falls_back_to_source_for_uniform_category():
    rows = [
        {"date": "2026-07-01", "description": "Customer A", "amount": 10.0, "category": "Income"},
        {"date": "2026-07-02", "description": "Customer B", "amount": 5.0, "category": "Income"},
    ]
    payload = _dashboard(rows)
    assert payload["revenue_mix"]["basis"] == "source"
    names = [item["name"] for item in payload["revenue_mix"]["items"]]
    assert "Customer A" in names


def test_top_customers_ranked_by_cash_received():
    payload = _dashboard()
    customers = payload["top_customers"]
    assert customers["basis"] == "real"
    # Counterparty labels are the sanitized inflow descriptions.
    assert customers["items"][0]["name"] == "Customer A payment"
    assert customers["items"][0]["value"] == 250000.0
    assert customers["items"][0]["share_pct"] == 89.3


def test_aging_buckets_outstanding_by_days_past_due():
    rows = [
        {
            "date": "2026-07-01",
            "description": "INV",
            "amount": 0.0,
            "category": "Income",
            "invoiced_amount": 100.0,
            "paid_amount": 0.0,
            "due_date": "2026-05-01",
            "customer": "Late Co",
        }
    ]
    payload = _dashboard(rows, as_of="2026-07-31")
    aging = {item["bucket"]: item["value"] for item in payload["ar_aging"]["items"]}
    assert payload["ar_aging"]["basis"] == "real"
    assert aging["d90_plus"] == 100.0  # 91 days past due


# ----------------------------------------------------------------------
# Insights
# ----------------------------------------------------------------------

def test_price_war_insight_fires_on_margin_slip_with_revenue_growth():
    payload = _dashboard()
    kinds = [note["kind"] for note in payload["insights"]]
    assert "price_war_risk" in kinds
    note = next(n for n in payload["insights"] if n["kind"] == "price_war_risk")
    assert note["data"]["revenue_mom_pct"] == 80.0
    assert note["data"]["margin_mom_pp"] == -13.3


def test_concentration_insight_reports_top_customer_share():
    payload = _dashboard()
    note = next(
        (n for n in payload["insights"] if n["kind"] == "concentration_risk"), None
    )
    assert note is not None
    assert note["data"]["top_customer"] == "Customer A payment"
    assert note["data"]["top1_share_pct"] == 89.3


def test_insights_cap_at_three():
    payload = _dashboard()
    assert len(payload["insights"]) <= 3


def test_receivable_extraction_reads_invoice_fields():
    rows = [
        {
            "date": "2026-07-01",
            "description": "INV-9",
            "amount": 0.0,
            "invoiced_amount": 500.0,
            "paid_amount": 100.0,
            "due_date": "2026-08-01",
        }
    ]
    out = derive_receivables(rows)
    assert out[0]["invoiced_amount"] == 500.0
    assert derive_receivables(TXNS) == []


# ----------------------------------------------------------------------
# Currency safety
# ----------------------------------------------------------------------

def test_dominant_currency_flags_mixed_ledgers():
    assert dominant_currency(["CNY", "CNY", "USD"]) == ("CNY", True)
    assert dominant_currency(["usd", "usd"]) == ("USD", False)
    assert dominant_currency([]) == ("CNY", False)


def test_scope_and_currency_are_reported():
    payload = _dashboard(currency="usd", scope={"type": "bill", "bill_code": "BILL-TEST"})
    assert payload["currency"] == "USD"
    assert payload["scope"]["bill_code"] == "BILL-TEST"
