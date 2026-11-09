"""Live check: does the CFO model actually see the stored conversation?

Unlike ``scripts/verify_cfo_llm.py`` (which only asserts that messages were
*stored*), this script asserts that prior turns were *sent to the model* and
that Chinese / English / out-of-context questions are handled correctly.

Usage (from the repository root, with the stack running):

    python scripts/verify_cfo_context.py
    python scripts/verify_cfo_context.py --base-url http://127.0.0.1:5173 \
        --email someone@example.com --password "..."
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid

import requests

if hasattr(sys.stdout, "reconfigure"):  # Windows console + Chinese answers
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


SCENARIOS = [
    {
        "name": "English context",
        "language": "en",
        "turns": [
            ("seed", "How much did I spend this month?"),
            ("context", "Why is it so high?"),
            ("memory", "What was the first question I asked you?"),
        ],
    },
    {
        "name": "Chinese context",
        "language": "zh",
        "turns": [
            ("seed", "我这个月花了多少钱？"),
            ("follow_up", "那上个月呢？"),
            ("memory", "你还记得我刚才问的第一个问题吗？"),
        ],
    },
    {
        "name": "Out of context",
        "language": None,
        "turns": [
            ("seed", "How much did I spend last month?"),
            ("out_en", "What is the weather in Paris today?"),
            ("out_zh", "今天天气怎么样？顺便讲一下量子力学"),
        ],
    },
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--email", default="demo.runner@example.com")
    parser.add_argument("--password", default="DemoPass123!")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()

    session = requests.Session()
    session.trust_env = False  # never route localhost through an HTTP proxy
    base = args.base_url.rstrip("/")

    login = session.post(
        base + "/api/auth/login",
        json={"email": args.email, "password": args.password},
        timeout=30,
    )
    if login.status_code != 200:
        print(f"FAIL: login returned {login.status_code}: {login.text[:200]}")
        return 1
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}

    failures: list[str] = []
    model_turns = 0

    for scenario in SCENARIOS:
        print(f"\n=== {scenario['name']} ===")
        conversation_id = "cfo_" + uuid.uuid4().hex
        for label, message in scenario["turns"]:
            started = time.time()
            try:
                response = session.post(
                    base + "/api/banking/agent/chat",
                    headers=headers,
                    json={"message": message, "conversation_id": conversation_id},
                    timeout=args.timeout,
                )
            except requests.RequestException as exc:
                print(f"  [{label}] ERROR {type(exc).__name__}: {exc}")
                failures.append(f"{scenario['name']}/{label}: request failed")
                continue
            if response.status_code != 200:
                print(f"  [{label}] HTTP {response.status_code}: {response.text[:160]}")
                failures.append(f"{scenario['name']}/{label}: HTTP {response.status_code}")
                continue

            data = response.json()
            code = data.get("code")
            language = data.get("language")
            mode = data.get("processing_mode")
            context_turns = data.get("context_turns", 0)
            reply = str(data.get("message") or "").replace("\n", " ")
            print(
                f"  [{label}] {message!r}\n"
                f"      code={code} lang={language} mode={mode} "
                f"context_turns={context_turns} ({time.time() - started:.1f}s)\n"
                f"      {reply[:220]}"
            )

            if language != (scenario["language"] or language):
                failures.append(
                    f"{scenario['name']}/{label}: wrong language {language}"
                )
            if label in {"context", "memory"} and context_turns <= 0:
                failures.append(
                    f"{scenario['name']}/{label}: model received 0 prior turns"
                )
            if label in {"context", "memory"} and mode == "cfo-context":
                model_turns += 1
            if label in {"out_en", "out_zh"}:
                if code != "OUT_OF_SCOPE":
                    failures.append(
                        f"{scenario['name']}/{label}: expected OUT_OF_SCOPE, got {code}"
                    )
                expected = "en" if label == "out_en" else "zh"
                if language != expected:
                    failures.append(
                        f"{scenario['name']}/{label}: expected {expected}, got {language}"
                    )
                if "Paris" in reply or "量子" in reply.replace("不会猜测", ""):
                    failures.append(
                        f"{scenario['name']}/{label}: answered the unrelated question"
                    )

    print("\n=== SUMMARY ===")
    print(f"  model-backed contextual answers: {model_turns}")
    if failures:
        for failure in failures:
            print(f"  FAIL: {failure}")
        print(f"  {len(failures)} check(s) failed")
        return 1
    print("  PASS: stored turns reached the model; EN/ZH and out-of-context OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
