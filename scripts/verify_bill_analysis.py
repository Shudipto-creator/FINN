"""End-to-end proof of bill classification and period analysis through the API.

Runs the real FastAPI app over an ASGI transport (no TCP sockets), against a
throwaway SQLite database, so it is unaffected by anything happening to the
machine's network stack.

Usage:
    python scripts/verify_bill_analysis.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

TEMP_DB = Path(tempfile.mkstemp(suffix=".db")[1])
os.environ["DATABASE_URL"] = f"sqlite:///{TEMP_DB.as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402

from app import models  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.utils.auth import create_access_token  # noqa: E402

STATEMENT_CSV = """Account statement - November 2026
Date,Description,Debit,Credit,Balance
01/11/2026,China Mobile 5G Plan Monthly subscription,128.00,,8506.80
05/11/2026,Starbucks Coffee,42.50,,8464.30
10/11/2026,Payment to supplier,1086.40,,7377.90
12/11/2026,Monthly interest,,31.20,7409.10
15/11/2026,Salary,,8500.00,15909.10
18/11/2026,Transfer to savings account,300.00,,15109.10
20/11/2026,ATM withdrawal,500.00,,14609.10
"""

CHINESE_CSV = """交易日期,摘要,借方,贷方,余额
2026-10-01,中国移动5G套餐,128.00,,8506.80
2026-10-09,网上购物,607.23,,7899.57
2026-10-20,工资,0,8500.00,16399.57
"""

MENU_CSV = "Dish,Price\nBurger,9.50\nFries,4.00\n"

PASS, FAIL = "PASS", "FAIL"
failures = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global failures
    if not condition:
        failures += 1
    print(f"  [{PASS if condition else FAIL}] {label:<52} {detail}")


def main() -> int:
    Base.metadata.create_all(bind=engine)
    session = SessionLocal()
    user = models.User(email="verify-bills@example.com", password_hash="x", company_name="Verify Co")
    session.add(user)
    session.commit()
    user_id = user.user_id
    session.close()

    token = create_access_token({"sub": user_id})
    headers = {"Authorization": f"Bearer {token}"}
    client = TestClient(app)

    print("1. Upload an English statement")
    response = client.post(
        "/api/billflow/import",
        headers=headers,
        files={"file": ("statement_nov.csv", STATEMENT_CSV.encode(), "text/csv")},
    )
    body = response.json()
    check("HTTP 200", response.status_code == 200, str(response.status_code))
    check("status == imported", body.get("status") == "imported", body.get("status", ""))
    check(
        "classified as bank_statement",
        body.get("document_type") == "bank_statement",
        f"{body.get('document_type')} @ {body.get('confidence')}",
    )
    check("not rejected", body.get("status") != "rejected", "")
    check("bill code issued", str(body.get("bill_code", "")).startswith("BILL-"), body.get("bill_code", ""))
    check("7 transactions parsed", body.get("transaction_count") == 7, str(body.get("transaction_count")))
    code = body.get("bill_code")

    print("\n2. Upload a Chinese statement (GBK)")
    response = client.post(
        "/api/billflow/import",
        headers=headers,
        files={"file": ("对账单.csv", CHINESE_CSV.encode("gb18030"), "text/csv")},
    )
    body_cn = response.json()
    check("status == imported", body_cn.get("status") == "imported", body_cn.get("status", ""))
    check("classified as bank_statement", body_cn.get("document_type") == "bank_statement", body_cn.get("document_type", ""))
    check("3 transactions parsed", body_cn.get("transaction_count") == 3, str(body_cn.get("transaction_count")))
    code_cn = body_cn.get("bill_code")

    print("\n3. Non-financial file is rejected with guidance")
    response = client.post(
        "/api/billflow/import",
        headers=headers,
        files={"file": ("menu.csv", MENU_CSV.encode(), "text/csv")},
    )
    body_menu = response.json()
    check("status is rejected/no_transactions", body_menu.get("status") in {"rejected", "no_transactions"}, body_menu.get("status", ""))
    check("message explains the requirement", "date column" in (body_menu.get("message") or ""), "")

    print("\n4. Bill list exposes the classification")
    response = client.get("/api/billflow/bills", headers=headers)
    items = response.json().get("items", [])
    check("two bills listed", len(items) == 2, str(len(items)))
    check(
        "each bill carries document_type",
        all(item.get("document_type") == "bank_statement" for item in items),
        str([item.get("document_type") for item in items]),
    )

    print("\n5. Analysis: weekly / monthly / annual with type and structure")
    response = client.get(f"/api/billflow/bills/{code}", headers=headers)
    analysis = response.json().get("analysis", {})
    totals = analysis.get("totals", {})
    check("HTTP 200", response.status_code == 200, str(response.status_code))
    check("spending computed", totals.get("spending") == 1756.9, str(totals.get("spending")))
    check("income computed", totals.get("income") == 8531.2, str(totals.get("income")))
    check("transfer held as neutral", totals.get("neutral") == 300.0, str(totals.get("neutral")))
    for period in ("weekly", "monthly", "annual"):
        rows = analysis.get(period) or []
        check(f"{period} rows present", bool(rows), f"{len(rows)} row(s)")
        check(
            f"{period} rows carry by_type + by_structure",
            all(row.get("by_type") is not None and row.get("by_structure") for row in rows),
            "",
        )
    types = {row["type"]: row for row in analysis.get("by_type", [])}
    check("subscription identified", "subscription" in types, str(sorted(types)))
    check("fee/interest identified", "interest" in types, str(sorted(types)))
    structure = analysis.get("by_structure", {})
    check("structure has 4 dimensions", all(
        key in structure for key in ("direction", "posting", "recurrence", "size_band")
    ), str(sorted(structure)))
    check(
        "structure counts equal transaction count",
        sum(row["count"] for row in structure.get("direction", [])) == 7,
        str([row["count"] for row in structure.get("direction", [])]),
    )

    print("\n6. Reports download")
    for period in ("weekly", "monthly", "annual"):
        response = client.get(
            f"/api/billflow/bills/{code}/report?period={period}&format=csv", headers=headers
        )
        text = response.content.decode("utf-8-sig")
        check(
            f"{period} CSV has type + structure sections",
            response.status_code == 200
            and "Transaction type breakdown" in text
            and "breakdown by structure" in text,
            f"{len(response.content)} bytes",
        )
    response = client.get(f"/api/billflow/bills/{code}/report?period=monthly&format=pdf", headers=headers)
    check(
        "PDF generated",
        response.status_code == 200 and response.content[:4] == b"%PDF",
        f"{len(response.content)} bytes",
    )

    print("\n7. Chinese bill analysis")
    response = client.get(f"/api/billflow/bills/{code_cn}?language=zh", headers=headers)
    analysis_cn = response.json().get("analysis", {})
    check("Chinese bill analysed", response.status_code == 200 and bool(analysis_cn.get("by_type")), "")
    check(
        "Chinese spending computed",
        (analysis_cn.get("totals") or {}).get("spending") == 735.23,
        str((analysis_cn.get("totals") or {}).get("spending")),
    )

    print("\n" + "-" * 70)
    if failures:
        print(f"VERDICT: {failures} check(s) failed.")
        return 1
    print("VERDICT: classification, period analysis, type/structure breakdowns and")
    print("         CSV/PDF export all work end to end.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        try:
            TEMP_DB.unlink(missing_ok=True)
        except OSError:
            pass
