"""Live proof of bill classification + period analysis over real HTTP.

Unlike ``verify_bill_analysis.py`` (ASGI transport, throwaway DB), this talks to
the *running* stack through the Vite proxy on :5173 -- the exact path the
browser uses -- so it also proves the proxy, the JSON shapes and the file
downloads. Uploads are removed again afterwards so the demo account is left
exactly as it was.

Usage:
    python scripts/verify_live_bills.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

BASE = "http://127.0.0.1:5173"
EMAIL = "shudiptoroy6@gmail.com"
PASSWORD = "DemoPass123!"

#: Never let a system proxy intercept loopback traffic.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

STATEMENT = """Account statement - November 2026
Date,Description,Debit,Credit,Balance
01/11/2026,China Mobile 5G Plan Monthly subscription,128.00,,8506.80
05/11/2026,Starbucks Coffee,42.50,,8464.30
10/11/2026,Payment to supplier,1086.40,,7377.90
12/11/2026,Monthly interest,,31.20,7409.10
15/11/2026,Salary,,8500.00,15909.10
18/11/2026,Transfer to savings account,300.00,,15109.10
20/11/2026,ATM withdrawal,500.00,,14609.10
"""

CHINESE = """交易日期,摘要,借方,贷方,余额
2026-10-01,中国移动5G套餐,128.00,,8506.80
2026-10-09,网上购物,607.23,,7899.57
2026-10-20,工资,0,8500.00,16399.57
"""

MENU = "Dish,Price\nBurger,9.50\nFries,4.00\n"

failures = 0
created_imports: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global failures
    if not ok:
        failures += 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {label:<54} {detail}")


def post_json(path: str, payload: dict, token: str | None = None):
    data = json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with _opener.open(request, timeout=30) as response:
        return response.status, json.loads(response.read() or b"{}")


def get(path: str, token: str, raw: bool = False):
    request = urllib.request.Request(BASE + path)
    request.add_header("Authorization", f"Bearer {token}")
    with _opener.open(request, timeout=60) as response:
        body = response.read()
        return response.status, (body if raw else json.loads(body or b"{}"))


def upload(name: str, content: bytes, token: str):
    """Multipart upload, mirroring what the browser's FormData sends."""
    boundary = "----cashflow" + uuid.uuid4().hex
    body = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'.encode(),
            b"Content-Type: application/octet-stream\r\n\r\n",
            content,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    request = urllib.request.Request(
        BASE + "/api/billflow/import?auto_categorize=true",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with _opener.open(request, timeout=120) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def cleanup() -> None:
    """Remove exactly the rows this run created."""
    if not created_imports:
        return
    import sqlite3

    db = REPO / "data" / "cfone.db"
    conn = sqlite3.connect(db)
    marks = ",".join("?" for _ in created_imports)
    removed_txn = conn.execute(
        f"delete from billflow_transactions where import_id in ({marks})", created_imports
    ).rowcount
    removed_imp = conn.execute(
        f"delete from billflow_imports where import_id in ({marks})", created_imports
    ).rowcount
    conn.commit()
    conn.close()
    print(f"  cleaned up: {removed_imp} import(s), {removed_txn} transaction(s)")


def build_pdf_bytes() -> bytes:
    """Render the same statement as a PDF, to exercise the resume path."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    handle, path = tempfile.mkstemp(suffix=".pdf")
    os.close(handle)
    pdf = canvas.Canvas(path, pagesize=A4)
    y = 800
    pdf.drawString(30, y, "Account statement")
    y -= 20
    pdf.drawString(30, y, "Date   Description   Debit   Credit   Balance")
    y -= 20
    for line in [
        "2026-12-01   China Mobile 5G Plan Monthly subscription   128.00   8000.00",
        "2026-12-05   Starbucks Coffee   42.50   7957.50",
        "2026-12-12   Monthly interest   31.20   7988.70",
        "2026-12-20   ATM withdrawal   500.00   7488.70",
    ]:
        pdf.drawString(30, y, line)
        y -= 20
    pdf.save()
    with open(path, "rb") as handle:
        blob = handle.read()
    os.remove(path)
    return blob


DECEMBER_ROWS = [
    ("2026-12-01", "China Mobile 5G Plan Monthly subscription", 128.00, None, 8000.00),
    ("2026-12-05", "Starbucks Coffee", 42.50, None, 7957.50),
    ("2026-12-12", "Monthly interest", None, 31.20, 7988.70),
    ("2026-12-20", "ATM withdrawal", 500.00, None, 7488.70),
]


def build_xlsx_bytes() -> bytes:
    """The same December statement as .xlsx, to prove cross-format dedup."""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Date", "Description", "Debit", "Credit", "Balance"])
    for row in DECEMBER_ROWS:
        sheet.append(list(row))
    handle, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(handle)
    workbook.save(path)
    with open(path, "rb") as handle:
        blob = handle.read()
    os.remove(path)
    return blob


def main() -> int:
    print("1. Sign in through the browser path (:5173 proxy)")
    status, body = post_json("/api/auth/login", {"email": EMAIL, "password": PASSWORD})
    token = body.get("access_token") or body.get("token") or ""
    check("login returns a token", status == 200 and bool(token), f"HTTP {status}")
    if not token:
        print("   cannot continue without a token:", str(body)[:200])
        return 1

    print("2. Upload a plain English statement")
    status, body = upload("live_statement_nov.csv", STATEMENT.encode(), token)
    doc_type = body.get("document_type")
    code = body.get("bill_code")
    if body.get("import_id"):
        created_imports.append(body["import_id"])
    check("imported, not rejected", body.get("status") == "imported", str(body.get("status")))
    check("classified as a statement, not 'other'", doc_type == "bank_statement", str(doc_type))
    check("confidence is meaningful", float(body.get("confidence") or 0) >= 0.6, str(body.get("confidence")))
    check("7 transactions parsed", body.get("transaction_count") == 7, str(body.get("transaction_count")))
    check("bill code issued", bool(code) and str(code).startswith("BILL-"), str(code))

    print("3. Upload a GBK-encoded Chinese statement")
    status, body = upload("live_对账单_oct.csv", CHINESE.encode("gb18030"), token)
    if body.get("import_id"):
        created_imports.append(body["import_id"])
    check("GBK Chinese statement accepted", body.get("status") == "imported", str(body.get("status")))
    check("3 transactions parsed", body.get("transaction_count") == 3, str(body.get("transaction_count")))
    check("still a statement", body.get("document_type") == "bank_statement", str(body.get("document_type")))
    cn_code = body.get("bill_code")

    print("4. Upload a non-financial file (must be rejected with guidance)")
    status, body = upload("live_menu.csv", MENU.encode(), token)
    check("rejected", body.get("status") == "rejected", str(body.get("status")))
    message = str(body.get("message") or "")
    check("message is actionable", "statement" in message.lower() or "bill" in message.lower(), message[:58])

    print("5. Upload a PDF statement (text layer, no ruled table)")
    status, body = upload("live_statement_nov.pdf", build_pdf_bytes(), token)
    if body.get("import_id"):
        created_imports.append(body["import_id"])
    check("PDF statement imported", body.get("status") == "imported", str(body.get("status")))
    check("PDF classified as statement", body.get("document_type") == "bank_statement", str(body.get("document_type")))
    check("4 PDF rows parsed", body.get("transaction_count") == 4, str(body.get("transaction_count")))
    pdf_code = body.get("bill_code")

    print("6. Same rows in a different format are recognised as duplicates")
    status, body = upload("live_statement_dec.xlsx", build_xlsx_bytes(), token)
    check("no duplicate bill record created", body.get("status") == "duplicate_rows", str(body.get("status")))
    check("all 4 rows reported as duplicates", body.get("skipped_duplicates") == 4, str(body.get("skipped_duplicates")))
    check("format still classified", body.get("document_type") == "bank_statement", str(body.get("document_type")))

    print("7. Bills list carries the classification")
    status, body = get("/api/billflow/bills", token)
    bills = body.get("items") or body.get("bills") or (body if isinstance(body, list) else [])
    match = next((b for b in bills if b.get("bill_code") == code), None)
    check("new bill listed", match is not None)
    if match:
        check("list exposes document_type", match.get("document_type") == "bank_statement", str(match.get("document_type")))

    print("8. Period analysis: weekly / monthly / annual")
    for period in ("weekly", "monthly", "annual"):
        status, payload = get(f"/api/billflow/bills/{code}/report?period={period}", token)
        months = payload.get("periods") or []
        check(f"{period}: periods returned", status == 200 and len(months) >= 1, f"{len(months)} period(s)")
        if months:
            check(
                f"{period}: rows carry type/structure",
                "by_type" in months[0] and "by_structure" in months[0],
            )
    status, payload = get(f"/api/billflow/bills/{code}/report?period=monthly", token)
    totals = payload.get("totals") or {}
    check("neutral transfer not counted as spending", totals.get("neutral") == 300.0, str(totals.get("neutral")))
    check("interest credit not counted as spending", totals.get("income") == 8531.2, str(totals.get("income")))
    types = [row.get("type") for row in payload.get("by_type") or []]
    check("type breakdown present", "subscription" in types and "income" in types, str(types))
    dirs = [row.get("key") for row in (payload.get("by_structure") or {}).get("direction") or []]
    check("structure breakdown present", {"outflow", "inflow", "neutral"} <= set(dirs), str(dirs))

    if pdf_code:
        status, payload = get(f"/api/billflow/bills/{pdf_code}/report?period=monthly", token)
        pdf_totals = payload.get("totals") or {}
        check("PDF signs preserved (interest is income)", pdf_totals.get("income") == 31.2, str(pdf_totals.get("income")))
        check("PDF balance not counted as spending", pdf_totals.get("spending") == 670.5, str(pdf_totals.get("spending")))

    print("9. Downloads")
    status, blob = get(f"/api/billflow/bills/{code}/report?period=monthly&format=csv", token, raw=True)
    check("CSV non-empty", status == 200 and len(blob) > 200, f"{len(blob)} bytes")
    text = blob.decode("utf-8-sig", errors="replace")
    check("CSV has a type section", "Transaction type breakdown" in text, "")
    check("CSV has a structure section", "Transaction structure" in text, "")
    check("CSV counts the neutral transfer", "neutral_transfers" in text, "")
    status, blob = get(f"/api/billflow/bills/{code}/report?period=annual&format=pdf", token, raw=True)
    check("PDF valid header + size", status == 200 and blob[:5] == b"%PDF-" and len(blob) > 3000, f"{len(blob)} bytes")

    print("10. Unknown bill code is unreachable")
    try:
        get("/api/billflow/bills/BILL-ZZZZ/report?period=monthly", token)
        check("unknown code rejected", False, "no error")
    except urllib.error.HTTPError as exc:
        check("unknown code rejected", exc.code == 404, f"HTTP {exc.code}")

    print("11. Cleanup")
    cleanup()
    if cn_code:
        print(f"  (Chinese fixture code was {cn_code})")

    print()
    print("VERDICT:", "ALL LIVE CHECKS PASSED" if failures == 0 else f"{failures} CHECK(S) FAILED")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
