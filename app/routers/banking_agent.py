"""REST bridge to the LLM banking agent (Scenario 1: Smart Transfer).

Lets a caller "send a message to the agent" over HTTP:

    POST /api/banking/agent/chat  {"message": "transfer ¥600 to 李娜"}

The agent maps the message onto a *registered, implemented* banking operation
(using RAG over the operations catalog to stay in context), hard-guards the
choice against the registry so the LLM can never invent an operation, and — for
implemented operations only — executes it through the Zero-Trust banking gate.

Authentication: JWT (``get_current_user``), matching the Ask-CFO chat rather
than the signed banking endpoints. The operations the agent runs are themselves
enforced by the banking gate (tiers / MFA / confirmation / okgate caps /
approvals / audit).
"""

from __future__ import annotations

import logging
import hashlib
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
import yaml

from app import models
from app.database import get_db
from app.dependencies import get_current_user
from app.config import get_settings
from app.services.mode_service import resolve_mode
from app.services.llm_banking_agent import BankingExecutor, LLMBankingAgent, AgentResult, _transfer_args
from app.services.transfer_state import (
    DbChallengeStore,
    consume_transfer_approval,
    consume_transfer_confirmation,
    create_transfer_approval,
    create_transfer_confirmation,
    get_pending_approval,
    get_pending_confirmation,
    purge_expired_state,
)
from app.services.mfa_delivery import build_deliver
from app.core.rate_limit import chat_rate_limit, transfer_rate_limit
from app.services.transfer_enforcement import (
    audit_decision,
    classify_transfer,
    kill_switch_engaged,
)
from app.services import finn_bank
from app.services import bill_analysis
from app.i18n import msg
from app.services.cfo_intent import interpret_cfo_intent
from app.services.cfo_reply import generate_cfo_reply
from app.services.cfo_conversation import (
    append_message,
    delete_conversation,
    detect_language,
    history_to_messages,
    is_follow_up,
    last_message_metadata,
    last_topic,
    latest_conversation_id,
    load_conversation,
    load_history,
    new_conversation_id,
    normalize_conversation_id,
    period_from_message,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/banking", tags=["banking-agent"])
settings = get_settings()

#: Repo root = banking-agent/ lives one level up from app/.
REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY = REPO_ROOT / "banking-agent" / "okgate.yaml"
GATE_ROOT = REPO_ROOT / "banking-agent"
STATE_DIR = GATE_ROOT / ".state"
VECTOR_STORE_DIR = REPO_ROOT / "data" / "vector_store"
if str(GATE_ROOT) not in sys.path:
    sys.path.insert(0, str(GATE_ROOT))
from banking_agent.gate import DailySpendLedger, SmsCodeMfa

# --- policy values formerly hardcoded here; all env-overridable via app/config.py
_MAX_CANDIDATES = settings.subscription_max_candidates
_INTENT_CONFIDENCE_MIN = settings.agent_intent_confidence_min
_SUPPORTED_LANGUAGES = settings.supported_languages_set
_TRANSFER_CURRENCIES = settings.supported_transfer_currencies_set
_MFA_TTL = timedelta(seconds=settings.mfa_code_ttl_seconds)
_CONFIRMATION_TTL = timedelta(seconds=settings.transfer_confirmation_ttl_seconds)


class AgentChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    conversation_id: Optional[str] = Field(None, max_length=64)
    #: Optional UI language ("zh" / "en").  When omitted, the backend detects
    #: the language from the message text so mixed-language chats still work.
    language: Optional[str] = None
    recipient_customer_id: Optional[str] = None
    processing_mode: Optional[str] = None  # "aws" | "local" | None (global default)
    confirmed: bool = False                # answer a Yellow confirmation prompt
    confirmation_id: Optional[str] = None
    mfa_challenge_id: Optional[str] = None
    mfa_code: Optional[str] = None


class AgentTransferApprovalRequest(BaseModel):
    intent_id: str = Field(..., min_length=1)
    approval_id: str = Field(..., min_length=1)


class AgentChatResponse(BaseModel):
    implemented: bool
    code: str
    operation_id: Optional[str] = None
    message: str
    rationale: Optional[str] = None
    proposed_operation_id: Optional[str] = None
    retrieved_operations: list[str] = []
    execution: Optional[dict[str, Any]] = None
    processing_mode: Optional[str] = None
    conversation_id: Optional[str] = None
    language: Optional[str] = None
    #: Number of stored prior turns actually sent to the model this turn.
    #: 0 means the reply came from a deterministic/FINN lookup with no LLM.
    context_turns: int = 0


#: Process-lifetime agent cache: one agent per processing mode. Rebuildable
#: from on-disk state, so it is a cache, not correctness-critical state.
_AGENT_CACHE: dict[str, LLMBankingAgent] = {}

# Pending confirmations / approvals / MFA challenges live in the application
# database (app.services.transfer_state) — see that module for why the old
# module-level dicts were a production hazard.
_FINN_TRANSFER_MFA = SmsCodeMfa(
    ttl=_MFA_TTL,
    max_attempts=settings.mfa_max_attempts,
    code_length=settings.mfa_code_length,
    deliver=build_deliver(settings),
    store=DbChallengeStore(),
)


def _is_balance_question(message: str) -> bool:
    """Recognise safe account-balance questions without depending on an LLM."""
    text = message.casefold()
    return bool(re.search(
        r"\b(?:balance|balances|funds)\b"
        r"|\bhow much\b.{0,60}\b(?:account|money|funds|balance|have)\b"
        r"|\b(?:what(?:'s| is)|show|tell me)\b.{0,40}\b(?:my )?(?:account )?(?:balance|funds)\b"
        r"|余额|余额多少|有多少钱|账户金额",
        text,
    ))


def _balance_reply(user: models.User, language: str = "en") -> str:
    """Build a factual reply only from the user's mapped FINN accounts."""
    accounts = finn_bank.accounts_for(user).get("items", [])
    if not accounts:
        return msg(language, "balance.none")
    lines = []
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for account in accounts:
        try:
            balance = Decimal(str(account["availableBalance"]))
        except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
            logger.error("FINN account balance is missing or invalid for user %s", user.user_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="FINN account balance data is unavailable.",
            ) from exc
        if not balance.is_finite():
            logger.error("FINN account balance is not finite for user %s", user.user_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="FINN account balance data is unavailable.",
            )
        currency = str(account.get("currency") or "CNY").upper()
        totals[currency] += balance
        last_four = str(account.get("accountNumber", ""))[-4:]
        lines.append(
            msg(
                language,
                "balance.account_line",
                name=account.get("name") or msg(language, "balance.default_name"),
                last_four=last_four,
                currency=currency,
                balance=f"{balance:,.2f}",
            )
        )
    total_lines = [
        msg(language, "balance.total_line", currency=currency, amount=f"{amount:,.2f}")
        for currency, amount in sorted(totals.items())
    ]
    return msg(language, "balance.header") + "\n" + "\n".join(lines) + "\n\n" + "\n".join(total_lines)


def _transaction_summary_request(
    message: str,
    history: list[dict[str, Any]] | None = None,
) -> tuple[str, str | None, str | None] | None:
    """Recognise income/spending questions, including short follow-ups.

    "and last month?" has no direction of its own.  When the previous assistant
    turn was a transaction summary, it inherits that direction and only the
    period changes.
    """
    text = message.casefold()
    asks_income = bool(re.search(
        r"\b(?:income|earnings?|money\s+(?:i\s+)?received|amount\s+received)\b|收入|进账|入账|收到",
        text,
    ))
    asks_spending = bool(re.search(
        r"\b(?:spending|spend|expenses?|money\s+(?:i\s+)?spent|outgoings?)\b|支出|花费|花了|消费|开销|付了",
        text,
    ))
    if asks_income == asks_spending:
        if history and is_follow_up(message) and last_topic(history) == "transaction_summary":
            direction = str(last_message_metadata(history).get("direction") or "")
            if direction in {"CREDIT", "DEBIT"}:
                return (
                    direction,
                    *_transaction_dates_for_period(period_from_message(message) or "all_time"),
                )
        return None

    return (
        "CREDIT" if asks_income else "DEBIT",
        *_transaction_dates_for_period(period_from_message(message) or "all_time"),
    )


def _transaction_summary_reply(
    user: models.User,
    direction: str,
    start_date: str | None,
    end_date: str | None,
    language: str = "en",
) -> str:
    summary = finn_bank.transaction_totals_for(user, direction, start_date, end_date)
    items = summary.get("items", [])
    period = (
        msg(language, "tx.period_range", start_date=start_date, end_date=end_date)
        if start_date and end_date
        else msg(language, "tx.period_all")
    )

    if not items:
        label = msg(
            language,
            "tx.label.income" if direction == "CREDIT" else "tx.label.spending",
        )
        return msg(language, "tx.empty", label=label, period=period)

    lines = []
    for item in items:
        try:
            total = Decimal(str(item["total"]))
            count = int(item["transaction_count"])
            currency = str(item["currency"]).upper()
        except (KeyError, InvalidOperation, TypeError, ValueError):
            logger.error("FINN transaction summary is invalid for user %s", user.user_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="FINN transaction summary data is unavailable.",
            )
        if not total.is_finite() or count < 0:
            logger.error("FINN transaction summary is invalid for user %s", user.user_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="FINN transaction summary data is unavailable.",
            )
        amount = f"¥{total:,.2f}" if currency == "CNY" else f"{currency} {total:,.2f}"
        lines.append(msg(language, "tx.line", amount=amount, count=count))

    label = msg(
        language,
        "tx.label.recorded_income" if direction == "CREDIT" else "tx.label.recorded_spending",
    )
    reply = msg(
        language,
        "tx.summary",
        label=label,
        period=period,
        lines=msg(language, "tx.line_sep").join(lines),
    )
    reply += msg(language, "tx.note.income" if direction == "CREDIT" else "tx.note.spending")
    return reply


# ----------------------------------------------------------------------
# Bill analysis (in-app bills only) and subscriptions
# ----------------------------------------------------------------------

_SUBSCRIPTION_RE = re.compile(
    r"\b(?:subscriptions?|recurring\s+(?:payments?|charges?|bills?|expenses?)|"
    r"memberships?|direct\s+debits?|auto[-\s]?renew\w*|standing\s+orders?)\b"
    r"|订阅|会员费|会员|自动续费|续订|定期扣款|定期付款|周期性支出",
    re.IGNORECASE,
)

_BILL_WORD_RE = re.compile(
    r"\b(?:bill|bills|invoice|statement|receipt)\b|账单|对账单|发票|消费记录",
    re.IGNORECASE,
)

_BILL_ASK_RE = re.compile(
    r"\b(?:analy[sz]e|analysis|insight|insights|spending|spent|categor\w*|breakdown|"
    r"report|summary|summari[sz]e|where\s+did\s+my\s+money\s+go)\b"
    r"|分析|洞察|支出|消费|类别|分类|报告|汇总|明细|钱花在哪",
    re.IGNORECASE,
)


def _is_subscription_question(message: str) -> bool:
    """Recognise subscription / recurring-charge questions without an LLM."""
    return bool(_SUBSCRIPTION_RE.search(message or ""))


def _subscriptions_reply(user: models.User, language: str = "en") -> str:
    """Factual subscription list and cost, computed from the FINN sandbox."""
    data = finn_bank.subscriptions_for(user)
    items = data.get("items", [])
    summary = data.get("summary", {})
    if not items:
        return msg(language, "subs.none")

    lines: list[str] = []
    for item in items:
        status = item["status"]
        status_key = f"subs.state.{status}"
        try:
            status = msg(language, status_key)
        except KeyError:
            status = status if language == "zh" else status.lower()
        frequency = item["frequency"]
        freq_key = f"subs.freq.{frequency}"
        try:
            frequency = msg(language, freq_key)
        except KeyError:
            frequency = frequency.lower()
        amount = f"¥{item['amount']:,.2f}{frequency}"
        renewal = item.get("next_renewal_date") or "—"
        account = msg(language, "subs.account", last4=item["account_last4"])
        lines.append(
            msg(
                language,
                "subs.line",
                merchant=item["merchant"],
                amount=amount,
                status=status,
                renewal=renewal,
                account=account,
            )
        )

    monthly = summary.get("monthly_recurring", 0.0)
    annual = summary.get("annual_recurring", 0.0)
    next_item = summary.get("next_renewal") or {}
    head = msg(
        language,
        "subs.head",
        total=summary.get("total", len(items)),
        active=summary.get("active", 0),
        expired=summary.get("expired", 0),
        cancelled=summary.get("cancelled", 0),
        monthly=f"{monthly:,.2f}",
        annual=f"{annual:,.2f}",
    )
    if next_item:
        head += msg(
            language,
            "subs.next_renewal",
            merchant=next_item.get("merchant"),
            renewal=next_item.get("next_renewal_date"),
        )
    return head + "\n" + "\n".join(lines)


# ---- Subscription cancellation (deterministic, two-step) -----------------

#: Verbs that can mean "cancel". Kept separate from the subscription nouns so
#: "cancel my transfer" is not mistaken for a subscription cancellation.
_CANCEL_VERB_RE = re.compile(
    r"\b(?:cancel|cancelling|canceling|unsubscribe|stop|end|terminate|kill|drop|close)\b"
    r"|取消|退订|终止|停掉|停止|关掉|解约",
    re.IGNORECASE,
)

#: Whole-message affirmatives used to confirm a pending cancellation.
_AFFIRMATIVE_RE = re.compile(
    r"^\s*(?:yes|y|yeah|yep|yup|sure|ok|okay|confirm|confirmed|do it|go ahead|"
    r"please do|yes please|that'?s right|correct)\b"
    r"|^\s*(?:确认|确定|是的?|好的?|可以|对|没错|嗯)\s*[.!。！]?\s*$",
    re.IGNORECASE,
)

#: Whole-message negatives used to abandon a pending cancellation.
_NEGATIVE_RE = re.compile(
    r"^\s*(?:no|n|nope|nah|don'?t|do not|never ?mind|abort|leave it|cancel that|stop)\b"
    r"|^\s*(?:算了|不用|不要|别|取消操作|不改了)\s*[.!。！]?\s*$",
    re.IGNORECASE,
)

#: Maximum merchants listed when the customer has to choose one.
#: (Value comes from settings.subscription_max_candidates — defined at module top.)


def _is_cancel_subscription_request(message: str) -> bool:
    """True when the turn contains a cancellation verb at all.

    This is only a cheap gate. Whether the verb actually targets a subscription
    is decided afterwards, because "cancel <merchant>" names no subscription
    noun while still being a valid cancellation request.
    """
    return bool(_CANCEL_VERB_RE.search(message or ""))


def _cancel_request_with_merchant(user: models.User, message: str) -> dict:
    """Resolve ``message`` to a single subscription, or explain why it cannot."""
    return finn_bank.find_subscription(user, message)


#: Display symbols for the currencies the sandbox can return. Unknown codes fall
#: back to the ISO code itself, so a new currency never prints as "¥".
_CURRENCY_SYMBOLS = {
    "CNY": "¥",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
    "HKD": "HK$",
    "SGD": "S$",
}


def _money(amount: Any, currency: str | None, language: str) -> str:
    """Format a money amount from the currency carried by the data."""
    code = (currency or "CNY").upper()
    symbol = _CURRENCY_SYMBOLS.get(code)
    try:
        value = float(amount or 0)
    except (TypeError, ValueError):
        value = 0.0
    rendered = f"{value:,.2f}"
    return f"{symbol}{rendered}" if symbol else f"{rendered} {code}"


def _describe_subscription(item: dict, language: str) -> str:
    """One-line merchant description used in prompts and confirmations."""
    amount = _money(item.get("amount"), item.get("currency"), language)
    frequency = msg(
        language,
        f"desc.freq.{str(item.get('frequency') or 'MONTHLY').upper()}",
    ) if str(item.get("frequency") or "MONTHLY").upper() in {
        "MONTHLY", "YEARLY", "ANNUAL", "QUARTERLY", "WEEKLY",
    } else ""
    return f"{item.get('merchant')} ({amount}{frequency})"


def _cancel_needs_choice_reply(candidates: list[dict], language: str) -> str:
    """Ask which subscription was meant, listing the plausible merchants."""
    names = "\n".join(
        f"• {_describe_subscription(item, language)}" for item in candidates[:_MAX_CANDIDATES]
    )
    return msg(language, "sub.choose_one", names=names)


def _cancel_no_match_reply(active: list[dict], language: str) -> str:
    """No merchant matched: list what can be cancelled instead of guessing."""
    if not active:
        return msg(language, "sub.none_active")
    names = "\n".join(
        f"• {_describe_subscription(item, language)}" for item in active[:_MAX_CANDIDATES]
    )
    return msg(language, "sub.no_match", names=names)


def _cancel_confirm_reply(item: dict, language: str) -> str:
    """Ask for an explicit confirmation before changing subscription state."""
    renewal = item.get("next_renewal_date")
    tail = msg(language, "sub.renewal_note", renewal=renewal) if renewal else ""
    return msg(
        language,
        "sub.confirm",
        description=_describe_subscription(item, language),
        tail=tail,
    )


def _cancel_done_reply(result: dict, language: str) -> str:
    """Confirmation of the executed cancellation, with the new monthly total."""
    merchant = result.get("merchant")
    summary = result.get("summary") or {}
    currency = summary.get("currency")
    monthly = _money(summary.get("monthly_recurring", 0.0), currency, language)
    mandate = result.get("mandate_cancelled")
    if result.get("already_cancelled"):
        return msg(language, "sub.already_cancelled", merchant=merchant, monthly=monthly)
    return msg(
        language,
        "sub.cancelled",
        merchant=merchant,
        mandate_note=msg(language, "sub.mandate_note") if mandate else "",
        monthly=monthly,
    )


def _cancel_subscription_turn(
    user: models.User,
    payload: "AgentChatRequest",
    history: list[dict[str, Any]],
    language: str,
) -> AgentChatResponse | None:
    """Handle "cancel X" turns, including the confirmation reply.

    Returns ``None`` when the turn is not about cancelling a subscription so the
    normal routing continues. The confirmation is deliberately two-step: the
    first turn only prepares and describes the cancellation, and nothing is
    written until the customer answers affirmatively.
    """
    message = payload.message or ""
    topic = last_topic(history)

    # Second step: the previous assistant turn asked for confirmation.
    if topic == "subscription_cancel":
        metadata = last_message_metadata(history, intent="subscription_cancel") or {}
        subscription_id = metadata.get("subscription_id")
        if subscription_id and _AFFIRMATIVE_RE.search(message):
            try:
                result = finn_bank.cancel_subscription(
                    user,
                    str(subscription_id),
                    reason="requested in FINN chat",
                    actor="AGENT",
                )
            except HTTPException as exc:
                return AgentChatResponse(
                    implemented=True,
                    code="SUBSCRIPTION_CANCEL_FAILED",
                    operation_id="cancel-subscription",
                    message=msg(language, "sub.cancel_failed", error=exc.detail),
                    rationale="Cancellation rejected by the FINN sandbox",
                    execution={
                        "ok": False,
                        "source": "finn",
                        "subscription_id": subscription_id,
                        "error": str(exc.detail),
                    },
                    processing_mode="finn-direct",
                )
            return AgentChatResponse(
                implemented=True,
                code="OK",
                operation_id="cancel-subscription",
                message=_cancel_done_reply(result, language),
                rationale="Customer confirmed a subscription cancellation",
                retrieved_operations=["cancel-subscription"],
                execution={
                    "ok": True,
                    "source": "finn",
                    "customer_scoped": True,
                    "subscription_id": result["subscription_id"],
                    "merchant": result["merchant"],
                    "status": result["status"],
                    "cancelled_at": result["cancelled_at"],
                    "mandate_cancelled": result["mandate_cancelled"],
                    "already_cancelled": result["already_cancelled"],
                    "monthly_recurring": (result.get("summary") or {}).get(
                        "monthly_recurring"
                    ),
                },
                processing_mode="finn-direct",
            )
        if subscription_id and _NEGATIVE_RE.search(message):
            return AgentChatResponse(
                implemented=True,
                code="SUBSCRIPTION_CANCEL_ABORTED",
                operation_id="cancel-subscription",
                message=msg(language, "sub.cancel_aborted"),
                rationale="Customer declined the pending cancellation",
                execution={"ok": False, "source": "finn", "aborted": True},
                processing_mode="finn-direct",
            )

    if not _is_cancel_subscription_request(message):
        return None

    resolution = _cancel_request_with_merchant(user, message)
    if resolution["status"] == "none":
        # The merchant may exist but already be cancelled or expired. Answering
        # that explicitly beats falling through, where "cancel <merchant>"
        # used to be parsed as a transfer recipient.
        settled = finn_bank.find_subscription(user, message, active_only=False)
        if settled["status"] == "unique":
            item = settled["match"]
            already = item["status"] == "CANCELLED"
            return AgentChatResponse(
                implemented=True,
                code=(
                    "SUBSCRIPTION_ALREADY_CANCELLED"
                    if already
                    else "SUBSCRIPTION_NOT_CANCELLABLE"
                ),
                operation_id="cancel-subscription",
                message=msg(
                    language,
                    "sub.already_status",
                    merchant=item["merchant"],
                    status=item["status"].lower(),
                ),
                rationale="Matched subscription is no longer active",
                execution={
                    "ok": False,
                    "source": "finn",
                    "subscription_id": item["subscription_id"],
                    "merchant": item["merchant"],
                    "status": item["status"],
                },
                processing_mode="finn-direct",
            )
        if not _SUBSCRIPTION_RE.search(message):
            # A cancellation verb with no subscription noun and no merchant
            # match, e.g. "cancel my transfer": another handler owns this turn.
            return None
        return AgentChatResponse(
            implemented=True,
            code="SUBSCRIPTION_NOT_FOUND",
            operation_id="cancel-subscription",
            message=_cancel_no_match_reply(resolution["active"], language),
            rationale="No subscription matched the requested merchant",
            execution={"ok": False, "source": "finn", "rejected": True},
            processing_mode="finn-direct",
        )
    if resolution["status"] == "ambiguous":
        return AgentChatResponse(
            implemented=True,
            code="SUBSCRIPTION_AMBIGUOUS",
            operation_id="cancel-subscription",
            message=_cancel_needs_choice_reply(resolution["matches"], language),
            rationale="Several subscriptions matched; the customer must choose",
            execution={
                "ok": False,
                "source": "finn",
                "candidates": [
                    {"subscription_id": item["subscription_id"], "merchant": item["merchant"]}
                    for item in resolution["matches"][:_MAX_CANDIDATES]
                ],
            },
            processing_mode="finn-direct",
        )

    item = resolution["match"]
    return AgentChatResponse(
        implemented=True,
        code="CONFIRMATION_REQUIRED",
        operation_id="cancel-subscription",
        message=_cancel_confirm_reply(item, language),
        rationale="Cancellation prepared; awaiting explicit customer confirmation",
        retrieved_operations=["cancel-subscription"],
        execution={
            "ok": False,
            "source": "finn",
            "customer_scoped": True,
            "needs_confirmation": True,
            "subscription_id": item["subscription_id"],
            "merchant": item["merchant"],
            "amount": item["amount"],
            "frequency": item["frequency"],
            "next_renewal_date": item.get("next_renewal_date"),
        },
        processing_mode="finn-direct",
    )


def _bill_period_from_message(message: str) -> str | None:
    text = (message or "").casefold()
    if re.search(r"\bweekly\b|\bweek[- ]by[- ]week\b|每周|按周", text):
        return "weekly"
    if re.search(r"\bannual(?:ly)?\b|\byearly\b|每年|按年|年度", text):
        return "annual"
    if re.search(r"\bmonthly\b|\bmonth[- ]by[- ]month\b|每月|按月|月度", text):
        return "monthly"
    return None


def _bill_request(
    message: str, history: list[dict[str, Any]]
) -> tuple[str | None, str | None]:
    """Return ``(bill_code, period)`` when the turn is about analysing a bill."""
    code = bill_analysis.extract_bill_reference(message)
    period = _bill_period_from_message(message)
    if code:
        return code, period
    # "and monthly?" right after a bill answer keeps the same bill.
    if history and is_follow_up(message) and last_topic(history) == "bill_analysis":
        metadata = last_message_metadata(history)
        previous = metadata.get("bill_code")
        if previous:
            return str(previous), period or metadata.get("period")
    return None, period


def _is_bill_question(message: str) -> bool:
    """True for bill questions that carry no code (list/analyse my bills)."""
    text = message or ""
    return bool(_BILL_WORD_RE.search(text)) and bool(_BILL_ASK_RE.search(text))


def _bills_overview_reply(user: models.User, db: Session, language: str) -> str:
    bills = bill_analysis.list_bills(db, user.user_id, limit=5)
    if not bills:
        return bill_analysis.no_bills_reply(language=language)
    lines = []
    for bill in bills:
        span = f"{bill['date_range_start'] or '?'} → {bill['date_range_end'] or '?'}"
        lines.append(
            msg(
                language,
                "bills.line",
                code=bill["bill_code"],
                filename=bill["filename"],
                count=bill["transaction_count"],
                span=span,
            )
        )
    return msg(language, "bills.header") + "\n" + "\n".join(lines)


def _transaction_dates_for_period(period: str) -> tuple[str | None, str | None]:
    today = datetime.now().date()
    if period == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1).isoformat(), end.isoformat()
    if period == "this_month":
        return today.replace(day=1).isoformat(), today.isoformat()
    if period == "this_year":
        return today.replace(month=1, day=1).isoformat(), today.isoformat()
    return None, None


def _is_transfer_request(message: str) -> bool:
    return bool(re.search(
        r"\btransfers?\b|\btransferts?\b|\bsend\s+(?:money|[¥￥]?\s*\d)|\bpay\s+[¥￥]?\s*\d|转账|汇款",
        message,
        re.IGNORECASE,
    ))


def _transfer_response(message: str, *, code: str, execution: dict[str, Any] | None = None) -> AgentChatResponse:
    return AgentChatResponse(
        implemented=True,
        code=code,
        operation_id="prepare-transfer",
        message=message,
        rationale="FINNDB contact-based sandbox transfer",
        retrieved_operations=["prepare-transfer"],
        execution=execution,
        processing_mode="finn-direct",
    )


_CJK_PATTERN = re.compile(r"[\u4e00-\u9fff]")


def _reply_in_language(reply: str | None, language: str, fallback: str) -> str:
    """Keep a small local model from answering in the wrong language."""
    if not reply or not reply.strip():
        return fallback
    cjk = len(_CJK_PATTERN.findall(reply))
    if language == "zh":
        matches = cjk > 0
    else:
        # Allow a stray Chinese name inside an otherwise English answer.
        matches = cjk < max(3, len(reply) * 0.1)
    return reply if matches else fallback


def _contextual_reply(
    payload: AgentChatRequest,
    language: str,
    history: list[dict[str, Any]],
    *,
    out_of_scope: bool,
    fallback: str,
) -> tuple[str, bool, int]:
    """Ask the model for a reply that can actually see the stored transcript.

    Returns ``(reply, used_model, context_turns)``.  When the model is
    unavailable or answers in the wrong language, the caller keeps the
    localized deterministic fallback.  Factual banking data never goes through
    this path; it is resolved from FINN by the router.

    Out-of-scope turns never reach the model.  A small local model reliably
    refuses the question and then offers to discuss the unrelated subject
    anyway ("…we can talk about quantum mechanics?"), which is exactly the
    behaviour a banking assistant must not have.  The deterministic refusal is
    localized, short and cannot drift, so it is used verbatim.
    """
    if out_of_scope:
        return fallback, False, 0

    turns, _ = history_to_messages(history)
    try:
        reply = generate_cfo_reply(
            payload.message,
            history=history,
            language=language,
            mode=payload.processing_mode,
            out_of_scope=False,
        )
    except Exception:
        logger.exception("Context-aware CFO reply failed; using fallback")
        reply = None
    if reply:
        # An empty fallback makes a wrong-language model reply falsy, so the
        # language guard can reject it without ever leaking it to the user.
        checked = _reply_in_language(reply, language, "")
        if checked:
            return checked, True, len(turns)
    return fallback, False, 0


#: "What did I ask first?" — only the transcript can answer this.
_RECALL_RE = re.compile(
    r"\bwhat\b.{0,40}\b(?:ask|asked|say|said|question|first)\b"
    r"|\bdo you remember\b|\bremember what\b|\brepeat (?:my|the) (?:first|last)\b"
    r"|记得|我刚才问|我问(?:的|了)|第一个问题|刚才说(?:的|了什么)|我说了什么",
    re.IGNORECASE,
)

#: "Why is it so high?" — an explanation of an earlier answer, not a new query.
_EXPLAIN_RE = re.compile(
    r"^\s*(?:why|how come)\b"
    r"|\bwhy (?:is|was|are|were|did|does|do)\b.{0,40}\b(?:so|that|high|low|much|expensive)\b"
    r"|为什么|怎么会|为何|怎么这么",
    re.IGNORECASE,
)


def _needs_transcript(message: str, history: list[dict[str, Any]]) -> bool:
    """True when the turn can only be answered from the stored conversation."""
    if not history:
        return False
    if _RECALL_RE.search(message or ""):
        return True
    return bool(_EXPLAIN_RE.search(message or "")) and last_topic(history) in {
        "transaction_summary",
        "balance",
        "bill_analysis",
        "subscriptions",
    }


_GREETING_MESSAGES = {
    "hi", "hello", "hey", "hithere", "hellothere", "goodmorning",
    "goodafternoon", "goodevening", "greetings", "你好", "您好", "嗨",
    "早上好", "下午好", "晚上好", "在吗",
}


def _greeting_reply(message: str, language: str) -> str | None:
    """Answer a greeting deterministically, in the user's language."""
    normalized = re.sub(r"[.!?,，。！？\s]+", "", (message or "").lower())
    if normalized not in _GREETING_MESSAGES:
        return None
    return msg(language, "greeting.default")


def _out_of_scope_reply(language: str) -> str:
    """Capability statement for questions FINN has no data for."""
    return msg(language, "out_of_scope")


def _topic_for_response(response: AgentChatResponse) -> str | None:
    """Normalise a reply into the topic remembered for follow-up turns."""
    if response.operation_id == "get-accounts":
        return "balance"
    if response.operation_id == "get-transactions-summary":
        return "transaction_summary"
    if response.operation_id == "analyze-bill":
        return "bill_analysis"
    if response.operation_id == "list-subscriptions":
        return "subscriptions"
    if response.operation_id == "cancel-subscription":
        # Only a prepared-but-unconfirmed cancellation needs to be remembered as
        # its own topic, so the next "yes" resolves to the same subscription.
        if response.code == "CONFIRMATION_REQUIRED":
            return "subscription_cancel"
        return "subscriptions"
    if response.operation_id == "prepare-transfer":
        return "transfer"
    if response.code == "GREETING":
        return "greeting"
    if response.processing_mode == "cfo-conversation":
        return "conversation"
    if response.code == "OUT_OF_SCOPE":
        return "out_of_scope"
    return None


def _conversation_metadata(response: AgentChatResponse) -> dict[str, Any]:
    """Store the state a later follow-up may need (direction, period, amount)."""
    execution = response.execution or {}
    metadata: dict[str, Any] = {
        "code": response.code,
        "operation_id": response.operation_id,
        "processing_mode": response.processing_mode,
    }
    for key in (
        "direction",
        "start_date",
        "end_date",
        "needs_confirmation",
        "needs_mfa",
        "needs_approval",
        "bill_code",
        "period",
        "transaction_count",
        "subscription_id",
        "merchant",
    ):
        if key in execution:
            metadata[key] = execution[key]
    preview = execution.get("transfer_preview")
    if isinstance(preview, dict):
        if preview.get("amount") is not None:
            metadata["amount"] = preview["amount"]
        if preview.get("recipient_name"):
            metadata["recipient_name"] = preview["recipient_name"]
    return metadata


def _transfer_context(
    message: str,
    parsed: dict[str, Any],
    history: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Carry recipient/amount from earlier turns for a short follow-up."""
    if not history or not is_follow_up(message):
        return None
    context: dict[str, Any] = {}
    if not parsed.get("creditor_name"):
        for item in reversed(history):
            if item.get("role") != "user":
                continue
            content = str(item.get("content") or "")
            match = re.search(r"@([^\s,，。!?！？]+)", content)
            if match is None:
                match = re.search(
                    r"\b(?:to|给)\s+([A-Za-z\u4e00-\u9fff][A-Za-z\u4e00-\u9fff .'\-]{0,40})",
                    content,
                )
            if match:
                context["recipient_name"] = match.group(1).strip()
                break
    if not parsed.get("amount"):
        metadata = last_message_metadata(history, intent="transfer")
        if metadata.get("amount"):
            context["amount"] = metadata["amount"]
        else:
            for item in reversed(history):
                if item.get("role") != "user":
                    continue
                previous = _transfer_args(str(item.get("content") or ""))
                if previous.get("amount"):
                    context["amount"] = previous["amount"]
                    break
    if not context:
        return None
    context["currency"] = "CNY"
    return context


def _resolve_saved_contact(
    db: Session,
    user: models.User,
    name: str,
    customer_id: str | None = None,
) -> tuple[dict | None, bool]:
    contact_name = name.strip().removeprefix("@").strip()
    contacts = db.query(models.FinnContact).filter(
        models.FinnContact.user_id == user.user_id
    ).all()
    if customer_id is not None:
        selected = next((contact for contact in contacts if contact.customer_id == customer_id), None)
        if selected is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="That recipient is not in your saved contacts.",
            )
        target = finn_bank.transfer_customer(selected.customer_id)
        if target["name"].strip().casefold() != contact_name.casefold():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="The selected recipient does not match the name in your message.",
            )
        return target, False

    exact_matches = []
    for contact in contacts:
        target = finn_bank.transfer_customer(contact.customer_id)
        if target["name"].strip().casefold() == contact_name.casefold():
            exact_matches.append(target)
    return (exact_matches[0], False) if len(exact_matches) == 1 else (None, len(exact_matches) > 1)


def _finn_daily_spend(user: models.User) -> DailySpendLedger:
    return DailySpendLedger(STATE_DIR / _user_scope(user) / "daily_spend.json")


def _finn_daily_hard_cap() -> Decimal:
    try:
        policy = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
        cap = Decimal(str(policy["caps"]["per_day"]["spend_usd"]))
    except (OSError, KeyError, TypeError, InvalidOperation, yaml.YAMLError) as exc:
        logger.exception("Could not read the transfer hard cap from %s", POLICY)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="FINN transfer policy is unavailable.",
        ) from exc
    if not cap.is_finite() or cap <= 0:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="FINN transfer policy has an invalid daily cap.",
        )
    return cap


async def _handle_finn_transfer(
    payload: AgentChatRequest,
    user: models.User,
    db: Session,
    interpreted_intent: dict[str, Any] | None = None,
) -> AgentChatResponse:
    language = detect_language(payload.message)

    # The operator kill switch refuses every money path — okgate enforces it
    # for the bank2ai stack; the FINN chat path now honours the same signal.
    kill_reason = kill_switch_engaged()
    if kill_reason:
        audit_decision(
            str(user.user_id),
            "finn-transfer",
            {"message": payload.message},
            "killed",
            {"reason": kill_reason},
        )
        return _transfer_response(
            msg(language, "transfer.killed"),
            code="KILLED",
        )

    parsed = _transfer_args(payload.message)
    if interpreted_intent:
        if interpreted_intent.get("amount") is not None:
            parsed["amount"] = interpreted_intent["amount"]
        if interpreted_intent.get("recipient_name"):
            parsed["creditor_name"] = interpreted_intent["recipient_name"]
        parsed["currency"] = interpreted_intent.get("currency", "CNY")
    currency = str(parsed.get("currency") or "CNY").upper()
    if currency not in _TRANSFER_CURRENCIES or re.search(r"\$|€|\b(?:usd|eur|dollars?)\b", payload.message, re.IGNORECASE):
        return _transfer_response(
            msg(language, "transfer.currency_unsupported"),
            code="UNSUPPORTED_CURRENCY",
        )
    recipient_name = str(parsed.get("creditor_name") or "").strip().strip("\"'“”‘’")
    if not recipient_name:
        return _transfer_response(
            msg(language, "transfer.recipient_required"),
            code="RECIPIENT_REQUIRED",
        )
    if not parsed.get("amount"):
        return _transfer_response(
            msg(language, "transfer.amount_required", recipient_name=recipient_name),
            code="AMOUNT_REQUIRED",
        )
    try:
        amount = Decimal(str(parsed["amount"]))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Enter a valid transfer amount.") from exc
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
        raise HTTPException(status_code=422, detail="Transfer amount must be positive and have at most two decimal places.")

    recipient, ambiguous_recipient = _resolve_saved_contact(
        db,
        user,
        recipient_name,
        payload.recipient_customer_id,
    )
    if ambiguous_recipient:
        return _transfer_response(
            msg(language, "transfer.recipient_ambiguous", name=recipient_name.lstrip("@")),
            code="RECIPIENT_AMBIGUOUS",
        )
    if recipient is None:
        return _transfer_response(
            msg(language, "transfer.recipient_not_saved", name=recipient_name.lstrip("@")),
            code="RECIPIENT_NOT_SAVED",
        )
    source = finn_bank.transfer_account_for(user)
    destination = finn_bank.transfer_account_for_customer(recipient["customer_id"])
    amount_value = float(amount)
    daily_spend = _finn_daily_spend(user)
    hard_cap = _finn_daily_hard_cap()
    projected_daily_spend = daily_spend.spent_today() + amount
    if amount > hard_cap or projected_daily_spend > hard_cap:
        audit_decision(
            str(user.user_id),
            "finn-transfer",
            {"amount": str(amount), "recipient": recipient["name"]},
            "cap_exceeded",
            {"projected_daily_cny": str(projected_daily_spend), "hard_cap": str(hard_cap)},
        )
        return _transfer_response(
            msg(language, "transfer.daily_limit", hard_cap=f"{hard_cap:,.0f}"),
            code="DAILY_LIMIT_EXCEEDED",
        )
    # Shared tier rule (backed by okgate.yaml): Red = MFA, Yellow = confirm.
    decision = classify_transfer(
        "prepare-transfer", {"amount": amount}, daily_spent_cny=daily_spend.spent_today()
    )
    needs_mfa = decision.needs_mfa
    preview = {
        "source_account_id": source["id"],
        "source_account_name": source["name"],
        "recipient_name": recipient["name"],
        "amount": amount_value,
        "currency": "CNY",
    }

    if not payload.confirmed:
        confirmation_id = uuid4().hex
        purge_expired_state(db)
        challenge_id = None
        if needs_mfa:
            challenge_id = await _FINN_TRANSFER_MFA.challenge(
                subject=str(user.user_id),
                purpose=f"FINNDB transfer to {recipient['name']}",
                context={"confirmation_id": confirmation_id},
            )
        create_transfer_confirmation(
            db,
            user_id=str(user.user_id),
            recipient_customer_id=recipient["customer_id"],
            source_account_id=source["id"],
            amount=amount_value,
            destination_account_number=destination["account_number"],
            recipient_name=recipient["name"],
            ttl_seconds=settings.transfer_confirmation_ttl_seconds,
            confirmation_id=confirmation_id,
        )
        return _transfer_response(
            msg(language, "transfer.confirmation_required"),
            code="CONFIRMATION_REQUIRED",
            execution={
                "ok": False,
                "code": "CONFIRMATION_REQUIRED",
                "needs_confirmation": True,
                "needs_mfa": needs_mfa,
                "mfa_challenge_id": challenge_id,
                "confirmation_id": confirmation_id,
                "transfer_preview": preview,
            },
        )

    pending = get_pending_confirmation(db, str(user.user_id), payload.confirmation_id or "")
    if pending is None:
        return _transfer_response(
            msg(language, "transfer.confirmation_expired"),
            code="CONFIRMATION_EXPIRED",
        )
    if (
        pending.recipient_customer_id,
        pending.source_account_id,
        pending.amount,
        pending.destination_account_number,
        pending.recipient_name,
    ) != (
        recipient["customer_id"],
        source["id"],
        amount_value,
        destination["account_number"],
        recipient["name"],
    ):
        return _transfer_response(
            msg(language, "transfer.details_changed"),
            code="TRANSFER_DETAILS_CHANGED",
        )
    projected_daily_spend = daily_spend.spent_today() + amount
    if amount > hard_cap or projected_daily_spend > hard_cap:
        consume_transfer_confirmation(db, pending)
        return _transfer_response(
            msg(language, "transfer.daily_limit", hard_cap=f"{hard_cap:,.0f}"),
            code="DAILY_LIMIT_EXCEEDED",
        )
    decision = classify_transfer(
        "prepare-transfer", {"amount": amount}, daily_spent_cny=daily_spend.spent_today()
    )
    if decision.needs_mfa:
        challenge_id = payload.mfa_challenge_id or ""
        challenge = _FINN_TRANSFER_MFA.peek(challenge_id) if challenge_id else None
        if challenge is None and not challenge_id:
            challenge_id = await _FINN_TRANSFER_MFA.challenge(
                subject=str(user.user_id),
                purpose=f"FINNDB transfer to {recipient['name']}",
                context={"confirmation_id": payload.confirmation_id or ""},
            )
            return _transfer_response(
                msg(language, "transfer.mfa_required"),
                code="MFA_REQUIRED",
                execution={
                    "ok": False,
                    "code": "MFA_REQUIRED",
                    "needs_confirmation": True,
                    "needs_mfa": True,
                    "mfa_challenge_id": challenge_id,
                    "confirmation_id": payload.confirmation_id,
                    "transfer_preview": preview,
                },
            )
        if (
            challenge is None
            or challenge.subject != str(user.user_id)
            or challenge.expires_at <= datetime.now(timezone.utc)
            or challenge.context.get("confirmation_id") != payload.confirmation_id
        ):
            audit_decision(
                str(user.user_id), "finn-transfer-mfa", {"challenge_id": challenge_id}, "mfa_failed"
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="MFA verification failed.")
        if not await _FINN_TRANSFER_MFA.verify(challenge_id=challenge_id, code=payload.mfa_code or ""):
            audit_decision(
                str(user.user_id), "finn-transfer-mfa", {"challenge_id": challenge_id}, "mfa_failed"
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="MFA verification failed.")

    consume_transfer_confirmation(db, pending)
    intent_id = finn_bank.prepare_transfer(
        user,
        debtor_account_id=source["id"],
        creditor_name=recipient["name"],
        creditor_account_number=destination["account_number"],
        amount=amount_value,
        currency="CNY",
        description=f"FINN transfer to {recipient['name']}",
        creditor_customer_id=destination["customer_id"],
        require_internal=True,
    )
    daily_spend.add(amount)
    approval_id = f"finn_approval_{uuid4().hex}"
    create_transfer_approval(
        db,
        user_id=str(user.user_id),
        intent_id=intent_id,
        approval_id=approval_id,
        mode="finn",
        ttl_seconds=settings.transfer_approval_ttl_seconds,
    )
    audit_decision(
        str(user.user_id),
        "finn-transfer-prepare",
        {
            "intent_id": intent_id,
            "amount": str(amount),
            "recipient": recipient["name"],
            "creditor_account": destination["account_number"],
        },
        "prepared",
        {"approval_id": approval_id, "tier": decision.tier.value},
    )
    return _transfer_response(
        msg(language, "transfer.prepared"),
        code="APPROVAL_REQUIRED",
        execution={
            "ok": False,
            "code": "APPROVAL_REQUIRED",
            "needs_approval": True,
            "intent_id": intent_id,
            "approval_id": approval_id,
            "transfer_preview": preview,
        },
    )


def _user_scope(user: models.User) -> str:
    """Use an opaque, filesystem-safe scope for per-user gate state."""
    return hashlib.sha256(str(user.user_id).encode("utf-8")).hexdigest()[:20]


def _get_agent(mode: str, user: models.User) -> LLMBankingAgent:
    scope = _user_scope(user)
    cache_key = f"{scope}:{mode}"
    agent = _AGENT_CACHE.get(cache_key)
    if agent is None:
        user_state = STATE_DIR / scope
        agent = LLMBankingAgent.build(
            policy=POLICY,
            root=GATE_ROOT,
            state_dir=user_state,
            persist_dir=VECTOR_STORE_DIR,
            subject=str(user.user_id),
            run_id=f"llm-agent-{scope}-{mode}",
            use_llm=True,
        )
        _AGENT_CACHE[cache_key] = agent
        logger.info("Built LLM banking agent (mode=%s)", mode)
    return agent


@router.get("/demo-data")
async def demo_bank_data(
    count: int = Query(10, ge=1, le=500),
    user: models.User = Depends(get_current_user),
):
    """Return only the authenticated user's FINN customer data."""
    return {
        "source": "finn",
        "accounts": finn_bank.accounts_for(user),
        "cards": finn_bank.cards_for(user),
        "transactions": finn_bank.transactions_for(user, count),
    }


@router.get("/subscriptions")
async def list_subscriptions(
    status_filter: str | None = Query(None, alias="status"),
    user: models.User = Depends(get_current_user),
):
    """The signed-in customer's subscriptions plus monthly/annual totals.

    This is the same lookup the chat uses (``list-subscriptions``); exposing it
    lets the Subscriptions page render the sandbox data instead of inferring
    recurring charges from the local ledger.
    """
    return {
        "source": "finn",
        **finn_bank.subscriptions_for(user, status=status_filter),
    }


class CancelSubscriptionRequest(BaseModel):
    """Optional free-text reason, recorded in the audit trail."""

    reason: Optional[str] = Field(default=None, max_length=280)


@router.post("/subscriptions/{subscription_id}/cancel")
async def cancel_subscription(
    subscription_id: str,
    payload: CancelSubscriptionRequest | None = None,
    user: models.User = Depends(get_current_user),
):
    """Cancel one of the signed-in customer's subscriptions.

    Ownership is enforced inside the service from the authenticated user, so a
    subscription id belonging to someone else returns 404 rather than acting on
    it. Cancelling an already-cancelled subscription is idempotent (200 with
    ``already_cancelled: true``); an expired one returns 409.
    """
    # ``Path`` in this module is pathlib, not the FastAPI validator, so the
    # identifier is validated explicitly instead of through a Path(...) default.
    subscription_id = (subscription_id or "").strip()
    if not subscription_id or len(subscription_id) > 64:
        raise HTTPException(status_code=400, detail="Invalid subscription id")
    reason = payload.reason if payload else None
    result = finn_bank.cancel_subscription(user, subscription_id, reason=reason)
    logger.info(
        "subscription cancelled: %s (%s) by user %s",
        result["subscription_id"],
        result["merchant"],
        user.user_id,
    )
    return {
        "source": "finn",
        "cancelled": True,
        **result,
    }


@router.get("/agent/chat/history")
async def get_agent_chat_history(
    conversation_id: Optional[str] = Query(None, max_length=64),
    limit: int = Query(200, ge=1, le=500),
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the durable transcript for one of the signed-in user's chats."""
    resolved = normalize_conversation_id(conversation_id) or latest_conversation_id(db, user.user_id)
    if not resolved:
        return {"conversation_id": None, "messages": []}
    messages = load_conversation(
        db,
        user_id=str(user.user_id),
        conversation_id=resolved,
        limit=limit,
    )
    return {
        "conversation_id": resolved,
        "messages": [
            {
                "id": item["id"],
                "role": item["role"],
                "content": item["content"],
                "intent": item["intent"],
                "created_at": item["created_at"],
            }
            for item in messages
        ],
    }


@router.delete("/agent/chat/history")
async def clear_agent_chat_history(
    conversation_id: Optional[str] = Query(None, max_length=64),
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete one of the signed-in user's conversations."""
    resolved = normalize_conversation_id(conversation_id) or latest_conversation_id(db, user.user_id)
    if not resolved:
        return {"deleted_count": 0}
    return {
        "deleted_count": delete_conversation(
            db,
            user_id=str(user.user_id),
            conversation_id=resolved,
        )
    }


async def _agent_chat_turn(
    payload: AgentChatRequest,
    user: models.User,
    db: Session,
    language: str,
    history: list[dict[str, Any]],
) -> AgentChatResponse:
    """Compute one assistant reply; ``agent_chat`` persists the turn."""
    greeting = _greeting_reply(payload.message, language)
    if greeting:
        return AgentChatResponse(
            implemented=True,
            code="GREETING",
            message=greeting,
            rationale="Localized greeting",
            processing_mode="cfo-conversation",
        )

    # A short follow-up inherits the topic of the previous assistant turn.
    topic = last_topic(history)
    follow_up = bool(history) and is_follow_up(payload.message)

    # ---- Subscription cancellation (two-step, deterministic) ----------
    # Runs before the listing/lookup handlers: "cancel my <merchant>
    # subscription" mentions subscriptions, so it must not fall through to a
    # plain listing reply.
    cancel_response = _cancel_subscription_turn(user, payload, history, language)
    if cancel_response is not None:
        return cancel_response

    # ---- Bills (only bills uploaded in this app) ----------------------
    bill_code, bill_period = _bill_request(payload.message, history)
    if bill_code:
        bill = bill_analysis.get_bill(db, user.user_id, bill_code)
        if bill is None:
            available = [
                item["bill_code"]
                for item in bill_analysis.list_bills(db, user.user_id, limit=5)
            ]
            return AgentChatResponse(
                implemented=True,
                code="BILL_NOT_FOUND",
                operation_id="analyze-bill",
                message=bill_analysis.unknown_bill_reply(
                    bill_code, language=language, available=available
                ),
                rationale="Bill ID did not resolve to a bill uploaded by this user",
                execution={"source": "billflow", "rejected": True},
                processing_mode="billflow-local",
            )
        txns = bill_analysis.bill_transactions(db, user.user_id, bill)
        detected_currency = (
            ((bill.import_metadata or {}).get("audit") or {}).get("currency") or {}
        ).get("code") or "CNY"
        analysis = bill_analysis.analyse_transactions(
            txns, language=language, currency=str(detected_currency).upper()
        )
        return AgentChatResponse(
            implemented=True,
            code="OK",
            operation_id="analyze-bill",
            message=bill_analysis.render_chat_reply(
                bill, analysis, language=language, period=bill_period
            ),
            rationale="Deterministic analysis of an in-app uploaded bill",
            retrieved_operations=["analyze-bill"],
            execution={
                "source": "billflow",
                "customer_scoped": True,
                "bill_code": bill.bill_code,
                "period": bill_period or "monthly",
                "transaction_count": len(txns),
            },
            processing_mode="billflow-local",
        )

    if _BILL_WORD_RE.search(payload.message) and bill_analysis.looks_like_external_file(
        payload.message
    ):
        # A path/URL/link is not an in-app bill: refuse instead of reading it.
        return AgentChatResponse(
            implemented=True,
            code="REJECTED_EXTERNAL_FILE",
            operation_id="analyze-bill",
            message=bill_analysis.external_file_reply(language=language),
            rationale="External file references are rejected to prevent prompt injection",
            execution={"source": "billflow", "rejected": True, "reason": "external_reference"},
            processing_mode="billflow-local",
        )

    if _is_bill_question(payload.message):
        return AgentChatResponse(
            implemented=True,
            code="OK",
            operation_id="analyze-bill",
            message=_bills_overview_reply(user, db, language),
            rationale="Lists the user's in-app uploaded bills and their IDs",
            retrieved_operations=["analyze-bill"],
            execution={"source": "billflow", "customer_scoped": True},
            processing_mode="billflow-local",
        )

    # ---- Subscriptions (FINN sandbox) --------------------------------
    if _is_subscription_question(payload.message) or (
        follow_up and topic == "subscriptions"
    ):
        return AgentChatResponse(
            implemented=True,
            code="OK",
            operation_id="list-subscriptions",
            message=_subscriptions_reply(user, language),
            rationale="Customer-scoped FINN subscription lookup",
            retrieved_operations=["list-subscriptions"],
            execution={"source": "finn", "customer_scoped": True},
            processing_mode="finn-direct",
        )

    # ---- Turns that only the transcript can answer --------------------
    # "What did I ask first?" or "why is it so high?" refer to an earlier
    # answer.  Re-running a lookup would answer a different question, so the
    # model is given the stored turns instead.
    if _needs_transcript(payload.message, history):
        text, used, turns = _contextual_reply(
            payload,
            language,
            history,
            out_of_scope=False,
            fallback=msg(language, "context.clarification"),
        )
        response = AgentChatResponse(
            implemented=True,
            code="OK",
            message=text,
            rationale="Context-dependent turn answered from the stored transcript",
            processing_mode="cfo-context" if used else "cfo-conversation",
        )
        response.context_turns = turns
        return response

    # Balance data is factual, customer-scoped banking information. Resolve it
    # directly from FINN rather than asking an LLM to infer or fabricate it.
    if _is_balance_question(payload.message) or (follow_up and topic == "balance"):
        return AgentChatResponse(
            implemented=True,
            code="OK",
            operation_id="get-accounts",
            message=_balance_reply(user, language),
            rationale="Customer-scoped FINN account balance lookup",
            retrieved_operations=["get-accounts"],
            execution={"source": "finn", "customer_scoped": True},
            processing_mode="finn-direct",
        )
    transaction_summary = _transaction_summary_request(payload.message, history)
    if transaction_summary:
        direction, start_date, end_date = transaction_summary
        return AgentChatResponse(
            implemented=True,
            code="OK",
            operation_id="get-transactions-summary",
            message=_transaction_summary_reply(
                user, direction, start_date, end_date, language
            ),
            rationale="Customer-scoped FINN transaction summary",
            retrieved_operations=["get-transactions-summary"],
            execution={
                "source": "finn",
                "customer_scoped": True,
                "direction": direction,
                "period": period_from_message(payload.message) or "all_time",
                "start_date": start_date,
                "end_date": end_date,
            },
            processing_mode="finn-direct",
        )
    transfer_request = _is_transfer_request(payload.message) or (
        follow_up and topic == "transfer" and bool(_transfer_args(payload.message).get("amount"))
    )
    parsed_transfer = _transfer_args(payload.message) if transfer_request else {}
    transfer_context = (
        _transfer_context(payload.message, parsed_transfer, history) if follow_up else None
    )
    if transfer_context:
        transfer_request = True
    if transfer_request and parsed_transfer.get("amount") and parsed_transfer.get("creditor_name"):
        return await _handle_finn_transfer(payload, user, db)
    if transfer_request and transfer_context:
        return await _handle_finn_transfer(payload, user, db, transfer_context)
    interpreted_intent = interpret_cfo_intent(
        payload.message,
        payload.processing_mode,
        history,
        language,
    )
    if interpreted_intent and interpreted_intent["intent"] == "transfer":
        if interpreted_intent["confidence"] >= _INTENT_CONFIDENCE_MIN:
            return await _handle_finn_transfer(payload, user, db, interpreted_intent)
        return _transfer_response(
            msg(language, "transfer.misunderstood"),
            code="TRANSFER_CLARIFICATION_REQUIRED",
        )
    # Conversational and out-of-scope turns are answered from the stored
    # transcript by the model itself.  These intents are safe to handle at any
    # confidence level: no banking operation or account data is involved.
    if interpreted_intent and interpreted_intent["intent"] in {"conversation", "other"}:
        is_other = interpreted_intent["intent"] == "other"
        if is_other:
            # A classified out-of-scope turn always gets the fixed localized
            # refusal: it is the one answer that cannot drift into the topic.
            text, used, turns = _contextual_reply(
                payload,
                language,
                history,
                out_of_scope=True,
                fallback=_out_of_scope_reply(language),
            )
            response = AgentChatResponse(
                implemented=True,
                code="OUT_OF_SCOPE",
                message=text,
                rationale="Out-of-scope question refused with a fixed localized reply",
                processing_mode="cfo-conversation",
            )
        else:
            fallback = _reply_in_language(
                interpreted_intent.get("reply"),
                language,
                msg(language, "conversation.greeting_help"),
            )
            text, used, turns = _contextual_reply(
                payload, language, history, out_of_scope=False, fallback=fallback
            )
            response = AgentChatResponse(
                implemented=True,
                code="OK",
                message=text,
                rationale="Context-aware natural-language CFO conversation",
                processing_mode="cfo-context" if used else "cfo-conversation",
            )
        response.context_turns = turns
        return response

    if interpreted_intent and interpreted_intent["confidence"] >= _INTENT_CONFIDENCE_MIN:
        if interpreted_intent["intent"] == "subscriptions":
            return AgentChatResponse(
                implemented=True,
                code="OK",
                operation_id="list-subscriptions",
                message=_subscriptions_reply(user, language),
                rationale="AI-interpreted customer-scoped FINN subscription lookup",
                retrieved_operations=["list-subscriptions"],
                execution={"source": "finn", "customer_scoped": True},
                processing_mode="finn-direct",
            )
        if interpreted_intent["intent"] == "balance":
            return AgentChatResponse(
                implemented=True,
                code="OK",
                operation_id="get-accounts",
                message=_balance_reply(user, language),
                rationale="AI-interpreted customer-scoped FINN account balance lookup",
                retrieved_operations=["get-accounts"],
                execution={"source": "finn", "customer_scoped": True},
                processing_mode="finn-direct",
            )
        if interpreted_intent["intent"] == "transaction_summary" and interpreted_intent["direction"]:
            direction = interpreted_intent["direction"]
            start_date, end_date = _transaction_dates_for_period(interpreted_intent["period"])
            return AgentChatResponse(
                implemented=True,
                code="OK",
                operation_id="get-transactions-summary",
                message=_transaction_summary_reply(
                    user, direction, start_date, end_date, language
                ),
                rationale="AI-interpreted customer-scoped FINN transaction summary",
                retrieved_operations=["get-transactions-summary"],
                execution={
                    "source": "finn",
                    "customer_scoped": True,
                    "direction": direction,
                    "start_date": start_date,
                    "end_date": end_date,
                },
                processing_mode="finn-direct",
            )
        if interpreted_intent["intent"] == "transaction_summary":
            return AgentChatResponse(
                implemented=True,
                code="CLARIFICATION_REQUIRED",
                operation_id="get-transactions-summary",
                message=msg(language, "summary.direction_needed"),
                rationale="AI-interpreted transaction summary needs a direction",
                retrieved_operations=["get-transactions-summary"],
                execution={"source": "finn", "customer_scoped": True},
                processing_mode="finn-direct",
            )
    if transfer_request:
        return await _handle_finn_transfer(payload, user, db)
    mode = resolve_mode(payload.processing_mode)
    agent = _get_agent(mode, user)

    result: AgentResult = await agent.handle(
        payload.message,
        confirmed=payload.confirmed,
        mfa_challenge_id=payload.mfa_challenge_id,
        mfa_code=payload.mfa_code,
        excluded_operations={"prepare-transfer"},
        history=history,
    )

    # The operation selector is allowed to say "not implemented", but the user
    # should get a capability answer, not a raw registry dump or a guess.  Give
    # the model the transcript first so a context-dependent question is not
    # answered with a generic refusal.
    if result.code == "NOT_IMPLEMENTED":
        text, used, turns = _contextual_reply(
            payload,
            language,
            history,
            # The classifier may be unavailable here, so do not pre-judge the
            # topic: let the model use the transcript and its own scope rules.
            out_of_scope=False,
            fallback=_out_of_scope_reply(language),
        )
        response = AgentChatResponse(
            implemented=False,
            code="OUT_OF_SCOPE",
            operation_id=result.operation_id,
            message=text,
            rationale=result.selected.rationale,
            proposed_operation_id=result.selected.proposed_operation_id,
            retrieved_operations=result.retrieved,
            processing_mode="cfo-context" if used else mode,
        )
        response.context_turns = turns
        return response

    if (
        result.operation_id == "prepare-transfer"
        and result.execution
        and result.execution.get("needs_approval")
        and result.execution.get("intent_id")
        and result.execution.get("approval_id")
    ):
        create_transfer_approval(
            db,
            user_id=str(user.user_id),
            intent_id=result.execution["intent_id"],
            approval_id=result.execution["approval_id"],
            mode=mode,
            ttl_seconds=settings.transfer_approval_ttl_seconds,
        )

    return AgentChatResponse(
        implemented=result.implemented,
        code=result.code,
        operation_id=result.operation_id,
        message=result.message,
        rationale=result.selected.rationale,
        proposed_operation_id=result.selected.proposed_operation_id,
        retrieved_operations=result.retrieved,
        execution=result.execution,
        processing_mode=mode,
    )


@router.post("/agent/chat", response_model=AgentChatResponse)
async def agent_chat(
    payload: AgentChatRequest,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(chat_rate_limit),
):
    """Send a message to the CFO chat and persist both sides of the turn.

    The transcript is stored in the application database and loaded again for
    every turn, so context survives the request, a page reload and a backend
    restart.  The stored turns are sent to the model as role-separated chat
    messages (not just a text blob), so a follow-up sees the earlier questions
    and answers.  ``language`` is optional: omit it to auto-detect per message.
    """
    language = (
        payload.language
        if payload.language in _SUPPORTED_LANGUAGES
        else detect_language(payload.message)
    )
    conversation_id = normalize_conversation_id(payload.conversation_id) or new_conversation_id()
    session = db if hasattr(db, "query") else None
    history = (
        load_history(session, user_id=str(user.user_id), conversation_id=conversation_id)
        if session is not None
        else []
    )
    if session is not None:
        append_message(
            session,
            user_id=str(user.user_id),
            conversation_id=conversation_id,
            role="user",
            content=payload.message,
        )

    response = await _agent_chat_turn(payload, user, session, language, history)

    if session is not None:
        append_message(
            session,
            user_id=str(user.user_id),
            conversation_id=conversation_id,
            role="assistant",
            content=response.message,
            intent=_topic_for_response(response),
            message_metadata=_conversation_metadata(response),
        )
    response.conversation_id = conversation_id
    response.language = language
    return response


@router.post("/agent/transfer/approve")
async def agent_transfer_approve(
    payload: AgentTransferApprovalRequest,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _rate_limit: None = Depends(transfer_rate_limit),
):
    """Release the human approval for a prepared sandbox transfer."""
    kill_reason = kill_switch_engaged()
    if kill_reason:
        audit_decision(
            str(user.user_id),
            "transfer-approve",
            {"intent_id": payload.intent_id},
            "killed",
            {"reason": kill_reason},
        )
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=kill_reason)

    pending = get_pending_approval(db, str(user.user_id), payload.intent_id)
    if pending is None or pending.approval_id != payload.approval_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That transfer approval was not found for your signed-in account.",
        )

    mode = pending.mode
    if mode == "finn":
        try:
            result = finn_bank.execute_transfer(user, payload.intent_id)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Could not execute FINNDB transfer for user %s", user.user_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The FINNDB transfer could not be completed.",
            ) from exc
        if result.get("transfer_id"):
            consume_transfer_approval(db, pending)
            audit_decision(
                str(user.user_id),
                "finn-transfer-execute",
                {"intent_id": payload.intent_id, "transfer_id": result.get("transfer_id")},
                "executed",
            )
            result.update({"ok": True, "message": "Transfer completed successfully."})
        return result

    agent = _get_agent(mode, user)
    if not agent.executor:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Transfer service unavailable.")
    try:
        result = await agent.executor.approve_transfer(payload.intent_id, payload.approval_id)
    except Exception as exc:
        logger.exception("Could not approve sandbox transfer for user %s", user.user_id)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="The transfer could not be completed.") from exc

    if result.get("ok"):
        consume_transfer_approval(db, pending)
    return result
