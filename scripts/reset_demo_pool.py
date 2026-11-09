"""Free FINN demo customers held by throwaway test accounts.

A new app user is linked to exactly one exclusive FINN customer, and the
sandbox ships a fixed pool of customers. Repeated automated runs (``verify_*``,
``ctx_*``, ``e2e_*`` …) each consume one, so after a while a real signup gets
``409 No unassigned FINN customer is available``.

This tool releases links held by *test-pattern* accounts only. Real accounts
(any address without a long digit stamp, and anything outside ``@example.com``)
are never touched.

Usage::

    python scripts/reset_demo_pool.py            # dry run, prints the plan
    python scripts/reset_demo_pool.py --apply    # perform it (backs up first)
"""

from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFONE = ROOT / "data" / "cfone.db"
FINNDB = ROOT / "data" / "finndb.sqlite"

#: ``verify_bills_1794077723a93e@example.com`` — a lab account, not a person.
TEST_EMAIL_RE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*_\d{9,}[a-z0-9]*@example\.com$")

#: Addresses that look synthetic but are deliberately kept (demo/documentation).
KEEP_EMAILS = {"demo.runner@example.com", "verify@example.com"}


def is_test_account(email: str) -> bool:
    email = (email or "").strip().lower()
    if not email or email in KEEP_EMAILS:
        return False
    return bool(TEST_EMAIL_RE.match(email))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    args = parser.parse_args()

    for path in (CFONE, FINNDB):
        if not path.exists():
            print(f"missing database: {path}")
            return 1

    con = sqlite3.connect(CFONE)
    con.row_factory = sqlite3.Row

    users = {r["user_id"]: r["email"] for r in con.execute("SELECT user_id, email FROM users")}
    links = [
        (r["user_id"], r["customer_id"])
        for r in con.execute("SELECT user_id, customer_id FROM bank_customer_links")
    ]
    doomed = [(user_id, customer_id) for user_id, customer_id in links if is_test_account(users.get(user_id, ""))]

    total_customers = sqlite3.connect(FINNDB).execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    print(f"FINN customers: {total_customers} | links in use: {len(links)}")
    if not doomed:
        print("Nothing to release — no test account holds a customer link.")
        return 0

    print("\nWould release:")
    for user_id, customer_id in doomed:
        print(f"  {customer_id}  <- {users.get(user_id)}  ({user_id})")

    if not args.apply:
        print(f"\nDry run: {len(doomed)} link(s) can be released. Re-run with --apply.")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = CFONE.with_name(f"cfone.backup-{stamp}.db")
    shutil.copy2(CFONE, backup)
    print(f"\nBackup: {backup}")

    user_ids = [user_id for user_id, _ in doomed]
    placeholders = ",".join("?" for _ in user_ids)
    with con:
        con.execute(f"DELETE FROM bank_customer_links WHERE user_id IN ({placeholders})", user_ids)
        # Test accounts own no real history; drop their chat/bill rows too so the
        # next automated run starts clean.
        for table in ("cfo_chat_messages", "conversations", "billflow_imports", "billflow_transactions"):
            exists = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                continue
            columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            if "user_id" in columns:
                con.execute(f"DELETE FROM {table} WHERE user_id IN ({placeholders})", user_ids)
        con.execute(f"DELETE FROM users WHERE user_id IN ({placeholders})", user_ids)

    remaining = con.execute("SELECT COUNT(*) FROM bank_customer_links").fetchone()[0]
    con.close()
    print(f"Released {len(doomed)} customer(s). Links now in use: {remaining}; free: {total_customers - remaining}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
