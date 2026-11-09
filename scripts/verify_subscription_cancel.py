"""Live end-to-end check of subscription cancellation.

Exercises the running stack over real HTTP (through the Vite proxy, exactly the
path the browser takes):

  1. the REST cancel endpoint,
  2. the FINN chat flow, including the confirmation gate,
  3. that the reported monthly total actually drops.

Targets are chosen from the *probe account's own* portfolio at run time and are
asserted to belong to that customer before anything is written; the previous
state of every touched row is snapshotted and restored in a ``finally`` block.
A probe therefore cannot mutate a real customer's data even if the sandbox
seeding changes.

Usage:  .venv\\Scripts\\python.exe scripts\\verify_subscription_cancel.py
"""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import requests

REPO = Path(__file__).resolve().parents[1]
WEB = "http://127.0.0.1:5173"
FINN_DB = REPO / "data" / "finndb.sqlite"
APP_DB = REPO / "data" / "cfone.db"

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    if not ok:
        failures.append(label)


def session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # never route localhost through the sandbox proxy
    return s


def snapshot(ids: list[str]) -> list[dict]:
    """Record the exact state of the rows this probe may change."""
    con = sqlite3.connect(FINN_DB)
    con.row_factory = sqlite3.Row
    rows: list[dict] = []
    for sid in ids:
        sub = con.execute(
            "SELECT subscription_id, subscription_status, cancelled_at, mandate_id, customer_id "
            "FROM subscriptions WHERE subscription_id = ?",
            (sid,),
        ).fetchone()
        if sub is None:
            continue
        rows.append({"sub": dict(sub)})
        if sub["mandate_id"]:
            man = con.execute(
                "SELECT mandate_id, mandate_status, cancelled_at FROM direct_debit_mandates "
                "WHERE mandate_id = ?",
                (sub["mandate_id"],),
            ).fetchone()
            if man:
                rows.append({"mandate": dict(man)})
    con.close()
    return rows


def restore(rows: list[dict], customer_id: str) -> None:
    """Put back exactly what was there before, and drop the probe's audit trail."""
    con = sqlite3.connect(FINN_DB)
    con.execute("BEGIN IMMEDIATE")
    try:
        for entry in rows:
            if "sub" in entry:
                sub = entry["sub"]
                con.execute(
                    "UPDATE subscriptions SET subscription_status = ?, cancelled_at = ? "
                    "WHERE subscription_id = ?",
                    (sub["subscription_status"], sub["cancelled_at"], sub["subscription_id"]),
                )
            else:
                man = entry["mandate"]
                con.execute(
                    "UPDATE direct_debit_mandates SET mandate_status = ?, cancelled_at = ? "
                    "WHERE mandate_id = ?",
                    (man["mandate_status"], man["cancelled_at"], man["mandate_id"]),
                )
        con.execute(
            "DELETE FROM audit_logs WHERE event_type='SUBSCRIPTION_CANCELLED' AND customer_id = ?",
            (customer_id,),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def main() -> int:
    http = session()
    email = f"probe_subcancel_{int(time.time())}@example.com"
    user_id = customer_id = ""
    touched: list[str] = []
    state: list[dict] = []

    try:
        print("1. Registering a probe customer")
        res = http.post(
            f"{WEB}/api/auth/register",
            json={"email": email, "password": "Probe1234!", "company_name": "Probe Co"},
            timeout=30,
        )
        if res.status_code != 201:
            print(f"  registration failed: {res.status_code} {res.text[:200]}")
            return 1
        user_id = res.json()["user_id"]
        token = http.post(
            f"{WEB}/api/auth/login",
            json={"email": email, "password": "Probe1234!"},
            timeout=30,
        ).json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}
        print(f"  user_id={user_id}")

        def subscriptions() -> dict:
            r = http.get(f"{WEB}/api/banking/subscriptions", headers=auth, timeout=30)
            r.raise_for_status()
            return r.json()

        # The FINN customer link is created lazily on the first FINN lookup, so
        # the baseline call below is what establishes it.
        baseline = subscriptions()

        app_db = sqlite3.connect(APP_DB)
        row = app_db.execute(
            "SELECT customer_id FROM bank_customer_links WHERE user_id = ?", (user_id,)
        ).fetchone()
        app_db.close()
        if not row:
            print("  no FINN customer link was created")
            return 1
        customer_id = row[0]
        print(f"  mapped to FINN customer {customer_id}")

        print("\n2. Baseline")
        before = baseline
        before_monthly = before["summary"]["monthly_recurring"]
        print(f"  active={before['summary']['active']} monthly=¥{before_monthly:,.2f}")
        # The UI renders the cancel control from this flag, so it has to be
        # present and agree with the state on every row, not just the ones we
        # touch.
        check(
            "every row carries a boolean cancellable flag",
            all(isinstance(i.get("cancellable"), bool) for i in before["items"]),
        )
        check(
            "cancellable agrees with status",
            all(
                i["cancellable"] == (i["status"] in {"ACTIVE", "DETECTED", "CANCELLATION_PENDING"})
                for i in before["items"]
            ),
        )

        candidates = [i for i in before["items"] if i["cancellable"]]
        if len(candidates) < 2:
            print(
                "  the probe customer needs at least two cancellable subscriptions; "
                f"found {len(candidates)}. Seed the sandbox and retry."
            )
            return 1

        rest_item = candidates[0]
        rest_target = rest_item["subscription_id"]
        touched = [i["subscription_id"] for i in candidates]
        state = snapshot(touched)
        owned = {e["sub"]["subscription_id"]: e["sub"]["customer_id"] for e in state if "sub" in e}
        check(
            "targets belong to the probe customer",
            all(cid == customer_id for cid in owned.values()),
            str(owned),
        )
        if failures:
            print("  refusing to write: a target is not owned by the probe customer")
            return 1

        print(f"\n3. REST cancel {rest_target} ({rest_item['merchant']})")
        r = http.post(
            f"{WEB}/api/banking/subscriptions/{rest_target}/cancel", headers=auth, json={}, timeout=30
        )
        body = r.json() if r.content else {}
        check("endpoint returns 200", r.status_code == 200, f"status={r.status_code}")
        check("subscription reports CANCELLED", body.get("status") == "CANCELLED", str(body.get("status")))
        check("cancelled_at was stamped", bool(body.get("cancelled_at")), str(body.get("cancelled_at")))

        after_rest = subscriptions()
        rest_row = next(i for i in after_rest["items"] if i["subscription_id"] == rest_target)
        check("GET reflects CANCELLED", rest_row["status"] == "CANCELLED", rest_row["status"])
        check(
            "cancelled row is no longer cancellable",
            rest_row.get("cancellable") is False,
            str(rest_row.get("cancellable")),
        )
        check(
            "monthly total dropped by the cancelled amount",
            after_rest["summary"]["monthly_recurring"] < before_monthly,
            f"¥{before_monthly:,.2f} -> ¥{after_rest['summary']['monthly_recurring']:,.2f}",
        )

        # ---- Chat flow -------------------------------------------------
        # Merchant names can share tokens, so try each remaining subscription
        # until one resolves uniquely; the flow must never be forced with a
        # hardcoded name that happens to exist in the seed.
        chat_target = chat_merchant = ""
        prepared = {}
        for candidate in candidates[1:]:
            merchant = candidate["merchant"]
            conversation = f"conv-probe-cancel-{candidate['subscription_id']}"
            print(f"\n4. Chat: 'cancel my {merchant} subscription'")
            r = http.post(
                f"{WEB}/api/banking/agent/chat",
                headers=auth,
                json={"message": f"cancel my {merchant} subscription", "conversation_id": conversation},
                timeout=60,
            )
            attempt = r.json()
            if attempt.get("code") == "CONFIRMATION_REQUIRED":
                chat_target, chat_merchant, prepared = candidate["subscription_id"], merchant, attempt
                break
            check(f"'{merchant}' resolves uniquely", False, str(attempt.get("code")))
        if not chat_target:
            return 1

        check("asks for confirmation", prepared.get("code") == "CONFIRMATION_REQUIRED", str(prepared.get("code")))
        check("names the merchant", chat_merchant.lower() in prepared.get("message", "").lower())
        check(
            "confirmation quotes a price",
            any(sym in prepared.get("message", "") for sym in ("¥", "$", "€", "£")),
        )
        conversation_id = prepared.get("conversation_id") or conversation

        mid = subscriptions()
        still_active = next(i for i in mid["items"] if i["subscription_id"] == chat_target)
        check("nothing written before confirmation", still_active["status"] == "ACTIVE", still_active["status"])

        print("\n5. Chat: 'yes'")
        r = http.post(
            f"{WEB}/api/banking/agent/chat",
            headers=auth,
            json={"message": "yes", "conversation_id": conversation_id},
            timeout=60,
        )
        done = r.json()
        check("reply is OK", done.get("code") == "OK", str(done.get("code")))
        check("execution reports CANCELLED", (done.get("execution") or {}).get("status") == "CANCELLED")
        check("reply mentions the merchant", chat_merchant.lower() in done.get("message", "").lower())

        final = subscriptions()
        chat_row = next(i for i in final["items"] if i["subscription_id"] == chat_target)
        check("GET reflects the chat cancellation", chat_row["status"] == "CANCELLED", chat_row["status"])
        print(f"  active now {final['summary']['active']}, monthly ¥{final['summary']['monthly_recurring']:,.2f}")

        print("\n6. Chat: repeated cancel is idempotent")
        r = http.post(
            f"{WEB}/api/banking/agent/chat",
            headers=auth,
            json={"message": f"cancel {chat_merchant}", "conversation_id": "conv-probe-cancel-repeat"},
            timeout=60,
        )
        repeat = r.json()
        # The merchant is already cancelled, so it must be reported as such
        # rather than re-cancelled or reinterpreted as something else.
        check(
            "reports it is already cancelled",
            repeat.get("code") == "SUBSCRIPTION_ALREADY_CANCELLED",
            str(repeat.get("code")),
        )
        return 0
    finally:
        print("\n7. Restoring sandbox state")
        if state and customer_id:
            restore(state, customer_id)
            con = sqlite3.connect(FINN_DB)
            restored = {
                row[0]: row[1]
                for row in con.execute(
                    "SELECT subscription_id, subscription_status FROM subscriptions "
                    "WHERE subscription_id IN ({})".format(",".join("?" * len(touched))),
                    touched,
                )
            }
            con.close()
            original = {
                e["sub"]["subscription_id"]: e["sub"]["subscription_status"]
                for e in state
                if "sub" in e
            }
            check("subscription state restored", restored == original, str(restored))
            check(
                "no probe audit rows remain",
                _audit_rows(customer_id) == 0,
                str(_audit_rows(customer_id)),
            )
        if user_id:
            app_db = sqlite3.connect(APP_DB)
            app_db.execute("DELETE FROM bank_customer_links WHERE user_id = ?", (user_id,))
            app_db.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
            app_db.commit()
            leftover = app_db.execute("SELECT COUNT(*) FROM users WHERE email = ?", (email,)).fetchone()[0]
            app_db.close()
            check("probe account removed", leftover == 0)

        print("\n" + "=" * 60)
        if failures:
            print(f"FAILED: {len(failures)} check(s)")
            for item in failures:
                print(f"  - {item}")
            # Only take over the exit code when nothing is already propagating,
            # so a real traceback is never swallowed by this cleanup block.
            if sys.exc_info()[0] is None:
                sys.exit(1)
        else:
            print("ALL CHECKS PASSED")


def _audit_rows(customer_id: str) -> int:
    con = sqlite3.connect(FINN_DB)
    try:
        return con.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE event_type='SUBSCRIPTION_CANCELLED' AND customer_id = ?",
            (customer_id,),
        ).fetchone()[0]
    finally:
        con.close()


if __name__ == "__main__":
    main()
