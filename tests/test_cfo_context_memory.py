"""Tests for the fix that gives the LLM real access to stored chat turns.

The durable transcript existed before, but the model only ever received it as a
flattened text block *for classification*.  These tests pin the new behaviour:
prior turns are sent as role-separated chat messages, a generative reply path
uses them, and out-of-context questions stay localized and grounded.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.database import Base
from app.routers import banking_agent
from app.services import cfo_intent, cfo_reply, finn_bank, ollama_client
from app.services.cfo_conversation import (
    CONTEXT_MESSAGES,
    conversation_state,
    history_to_messages,
)
from app.services.llm_banking_agent import AgentResult, SelectResult


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'app.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _user(db, email="context@example.com"):
    user = models.User(email=email, password_hash="x", company_name="Li Wei")
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _chat(db, user, message, conversation_id, **kwargs):
    return asyncio.run(
        banking_agent.agent_chat(
            banking_agent.AgentChatRequest(
                message=message, conversation_id=conversation_id, **kwargs
            ),
            user,
            db,
        )
    )


def _turn(role, content, intent=None, metadata=None):
    return {
        "role": role,
        "content": content,
        "intent": intent,
        "metadata": metadata or {},
    }


# ---------------------------------------------------------------------------
# Memory helpers
# ---------------------------------------------------------------------------

def test_history_to_messages_uses_provider_roles_not_a_text_blob():
    history = [
        _turn("user", "How much did I spend this month?"),
        _turn("assistant", "You spent ¥286.50.", "transaction_summary"),
        _turn("user", "Why is it so high?"),
    ]
    messages, summary = history_to_messages(history)

    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[0]["content"] == "How much did I spend this month?"
    assert messages[1]["content"] == "You spent ¥286.50."
    assert "User:" not in messages[0]["content"]  # not a flattened block
    assert summary == ""


def test_old_turns_are_recapped_instead_of_silently_forgotten():
    history = [
        _turn("user", f"question number {i}")
        for i in range(CONTEXT_MESSAGES + 6)
    ]
    messages, summary = history_to_messages(history, max_messages=6, max_chars=10_000)

    assert len(messages) == 6
    assert messages[-1]["content"] == f"question number {CONTEXT_MESSAGES + 5}"
    assert "question number 0" in summary
    assert "compressed" not in summary  # raw recap, model decides how to use it


def test_conversation_state_keeps_topic_and_period():
    history = [
        _turn("user", "How much did I spend this month?"),
        _turn(
            "assistant",
            "You spent ¥286.50.",
            "transaction_summary",
            {"direction": "DEBIT", "start_date": "2026-11-01", "amount": 286.5},
        ),
    ]
    state = conversation_state(history)
    assert state["last_topic"] == "transaction_summary"
    assert state["direction"] == "DEBIT"
    assert state["amount"] == 286.5
    assert state["stored_turns"] == 2


# ---------------------------------------------------------------------------
# Provider: the transcript really reaches the model as chat messages
# ---------------------------------------------------------------------------

def test_ollama_client_sends_multiturn_messages(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"message": {"content": "You first asked about this month's spending."}}

    def fake_post(url, json, timeout):
        captured["url"] = url
        captured["payload"] = json
        return FakeResponse()

    monkeypatch.setattr(ollama_client.requests, "post", fake_post)

    client = ollama_client.OllamaClient()
    result = client.invoke_agent(
        prompt="What did I ask first?",
        system_prompt="Use the conversation.",
        messages=[
            {"role": "user", "content": "How much did I spend this month?"},
            {"role": "assistant", "content": "You spent ¥286.50."},
            {"role": "user", "content": "What did I ask first?"},
        ],
    )

    messages = captured["payload"]["messages"]
    assert messages[0] == {"role": "system", "content": "Use the conversation."}
    assert [m["role"] for m in messages[1:]] == ["user", "assistant", "user"]
    assert messages[1]["content"] == "How much did I spend this month?"
    assert messages[2]["content"] == "You spent ¥286.50."
    assert messages[-1]["content"] == "What did I ask first?"
    assert len(messages) == 4  # no duplicated final user turn
    assert captured["payload"]["options"]["num_ctx"] >= 4096
    assert result["response"].startswith("You first asked")


def test_ollama_client_falls_back_to_generate_without_a_chat_template(monkeypatch):
    """A model with no chat template must not silently disable every LLM call."""
    calls = []

    class FakeResponse:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self.text = str(body)
            self._body = body

        def json(self):
            return self._body

    def fake_post(url, json, timeout):
        calls.append((url, json))
        if url.endswith("/api/chat"):
            return FakeResponse(400, {"error": '"legacy-model" does not support chat'})
        return FakeResponse(200, {"response": '{"intent":"other","confidence":0.9}'})

    monkeypatch.setattr(ollama_client.requests, "post", fake_post)

    client = ollama_client.OllamaClient()
    result = client.invoke_agent(
        prompt="What did I ask first?",
        system_prompt="Use the conversation.",
        json_mode=True,
        messages=[
            {"role": "user", "content": "How much did I spend this month?"},
            {"role": "assistant", "content": "You spent ¥286.50."},
            {"role": "user", "content": "What did I ask first?"},
        ],
    )

    assert [url.rsplit("/", 1)[-1] for url, _ in calls] == ["chat", "generate"]
    rendered = calls[-1][1]["prompt"]
    assert "User: How much did I spend this month?" in rendered
    assert "Assistant: You spent ¥286.50." in rendered
    assert calls[-1][1]["format"] == "json"
    assert result["intent"] == "other"


def test_ollama_client_keeps_single_turn_calls_unchanged(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"message": {"content": '{"intent":"other","confidence":0.9}'}}

    def fake_post(url, json, timeout):
        captured["payload"] = json
        return FakeResponse()

    monkeypatch.setattr(ollama_client.requests, "post", fake_post)

    client = ollama_client.OllamaClient()
    result = client.invoke_agent(prompt="hello", system_prompt="sys", json_mode=True)

    assert len(captured["payload"]["messages"]) == 2
    assert captured["payload"]["format"] == "json"
    assert result["intent"] == "other"


# ---------------------------------------------------------------------------
# Generative reply + intent interpreter
# ---------------------------------------------------------------------------

def test_generate_cfo_reply_passes_stored_turns_to_the_model(monkeypatch):
    captured = {}

    class Model:
        def invoke_agent(self, **kwargs):
            captured.update(kwargs)
            return {"response": "You first asked how much you spent this month."}

    monkeypatch.setattr(cfo_reply, "get_llm_client", lambda _mode: Model())

    history = [
        _turn("user", "How much did I spend this month?"),
        _turn("assistant", "You spent ¥286.50.", "transaction_summary"),
    ]
    reply = cfo_reply.generate_cfo_reply(
        "What did I ask first?", history=history, language="en"
    )

    assert reply == "You first asked how much you spent this month."
    assert [m["role"] for m in captured["messages"]] == ["user", "assistant", "user"]
    assert "How much did I spend this month?" in captured["messages"][0]["content"]
    assert captured["messages"][-1]["content"] == "What did I ask first?"
    assert "Only state facts that appear in the conversation" in captured["system_prompt"]
    assert captured["json_mode"] is False


def test_out_of_scope_prompt_tells_the_model_not_to_answer(monkeypatch):
    captured = {}

    class Model:
        def invoke_agent(self, **kwargs):
            captured.update(kwargs)
            return {"error": "unavailable"}

    monkeypatch.setattr(cfo_reply, "get_llm_client", lambda _mode: Model())

    reply = cfo_reply.generate_cfo_reply(
        "今天天气怎么样？",
        history=[],
        language="zh",
        out_of_scope=True,
    )

    assert reply is None
    assert "OUT OF SCOPE" in captured["system_prompt"]
    assert "Chinese" in captured["system_prompt"]
    assert captured["messages"][-1]["content"] == "今天天气怎么样？"


def test_interpret_cfo_intent_sends_prior_turns_as_messages(monkeypatch):
    captured = {}

    class Model:
        def invoke_agent(self, **kwargs):
            captured.update(kwargs)
            return {
                "intent": "transaction_summary",
                "confidence": 0.93,
                "direction": "DEBIT",
                "period": "last_month",
            }

    monkeypatch.setattr(cfo_intent, "get_llm_client", lambda _mode: Model())

    result = cfo_intent.interpret_cfo_intent(
        "and last month?",
        history=[
            _turn("user", "How much did I spend this month?"),
            _turn("assistant", "You spent ¥286.50.", "transaction_summary"),
        ],
        language="en",
    )

    assert result["intent"] == "transaction_summary"
    assert [m["role"] for m in captured["messages"]] == ["user", "assistant", "user"]
    assert "How much did I spend this month?" in captured["messages"][0]["content"]
    assert "USER MESSAGE:" in captured["messages"][-1]["content"]
    assert "minor spelling mistakes" in captured["system_prompt"]


# ---------------------------------------------------------------------------
# Router-level behaviour: Chinese / English / out of context
# ---------------------------------------------------------------------------

def test_context_dependent_question_uses_stored_transcript(db, monkeypatch):
    user = _user(db)
    monkeypatch.setattr(
        banking_agent.finn_bank,
        "transaction_totals_for",
        lambda *_args: {
            "items": [{"currency": "CNY", "total": 286.5, "transaction_count": 1}]
        },
    )
    monkeypatch.setattr(
        banking_agent,
        "interpret_cfo_intent",
        lambda *_a, **_k: {
            "intent": "conversation",
            "confidence": 0.9,
            "direction": None,
            "period": "all_time",
            "amount": None,
            "recipient_name": None,
            "currency": "CNY",
            "reply": None,
        },
    )
    monkeypatch.setattr(
        banking_agent,
        "_get_agent",
        lambda *_: pytest.fail("A contextual reply must not fall through to the selector"),
    )
    captured = {}

    def fake_reply(message, *, history, language, mode=None, out_of_scope=False):
        captured["history"] = list(history)
        captured["language"] = language
        return "You first asked how much you spent this month (¥286.50)."

    monkeypatch.setattr(banking_agent, "generate_cfo_reply", fake_reply)

    _chat(db, user, "How much did I spend this month?", "conv-ctx-en")
    answer = _chat(db, user, "What was my first question?", "conv-ctx-en")

    assert answer.code == "OK"
    assert answer.processing_mode == "cfo-context"
    assert answer.context_turns >= 2
    assert "first asked" in answer.message
    assert any(
        "How much did I spend this month?" in (item.get("content") or "")
        for item in captured["history"]
    )
    assert captured["language"] == "en"


@pytest.mark.parametrize(
    ("message", "expected_language", "fragment"),
    [
        ("What is the weather in Paris today?", "en", "FINN"),
        ("今天巴黎天气怎么样？", "zh", "无法回答"),
    ],
)
def test_out_of_context_questions_are_declined_in_the_users_language(
    db, monkeypatch, message, expected_language, fragment
):
    user = _user(db, email=f"scope-{expected_language}@example.com")

    class StubAgent:
        async def handle(self, *args, **kwargs):
            return AgentResult(
                implemented=False,
                code="NOT_IMPLEMENTED",
                operation_id=None,
                message="not implemented",
                selected=SelectResult(
                    operation_id=None,
                    not_implemented=True,
                    rationale="no registered operation matched",
                ),
            )

    monkeypatch.setattr(banking_agent, "interpret_cfo_intent", lambda *a, **k: None)
    monkeypatch.setattr(banking_agent, "_get_agent", lambda *_: StubAgent())

    # A model that answers in the wrong language must never leak through.
    monkeypatch.setattr(
        banking_agent,
        "generate_cfo_reply",
        lambda *a, **k: "I cannot answer that." if expected_language == "zh" else None,
    )

    response = _chat(db, user, message, f"conv-scope-{expected_language}")

    assert response.code == "OUT_OF_SCOPE"
    assert response.language == expected_language
    assert fragment in response.message
    assert "not implemented yet" not in response.message
    assert "Paris" not in response.message


def test_chinese_contextual_reply_is_used_when_written_in_chinese(db, monkeypatch):
    user = _user(db, "zh-ctx@example.com")
    monkeypatch.setattr(
        banking_agent,
        "interpret_cfo_intent",
        lambda *_a, **_k: {
            "intent": "conversation",
            "confidence": 0.9,
            "direction": None,
            "period": "all_time",
            "amount": None,
            "recipient_name": None,
            "currency": "CNY",
            "reply": None,
        },
    )
    monkeypatch.setattr(
        banking_agent,
        "generate_cfo_reply",
        lambda *_a, **_k: "你刚才问的是这个月的支出。",
    )

    response = _chat(db, user, "我刚才问了什么？", "conv-ctx-zh")

    assert response.language == "zh"
    assert response.processing_mode == "cfo-context"
    assert response.message == "你刚才问的是这个月的支出。"
    assert response.context_turns >= 0


def test_optional_language_field_overrides_detection(db):
    user = _user(db, "lang@example.com")
    response = _chat(db, user, "hello", "conv-lang", language="zh")
    assert response.language == "zh"
    assert "我是 FINN" in response.message


def test_ask_cfo_prompt_can_omit_the_flattened_history():
    """Role-separated turns replace the duplicated text block for /api/ask-cfo."""
    from app.routers.ask_cfo import ChatMessage, _build_agentcfo_context_prompt

    history = [
        ChatMessage(role="user", content="What about cash flow?"),
        ChatMessage(role="assistant", content="It is stable."),
    ]
    flattened = _build_agentcfo_context_prompt("Why?", {}, history)
    clean = _build_agentcfo_context_prompt(
        "Why?", {}, history, include_history=False
    )

    assert "Previous Conversation:" in flattened
    assert "What about cash flow?" in flattened
    assert "Previous Conversation:" not in clean
    assert "What about cash flow?" not in clean
    assert "CEO Question: Why?" in clean


def test_no_llm_is_called_for_a_factual_balance_question(db, monkeypatch):
    user = _user(db, "factual@example.com")
    monkeypatch.setattr(
        banking_agent.finn_bank,
        "accounts_for",
        lambda _: {
            "items": [
                {
                    "name": "Everyday Current",
                    "accountNumber": "6222026000000001",
                    "availableBalance": 25000,
                    "currency": "CNY",
                }
            ]
        },
    )
    monkeypatch.setattr(
        banking_agent,
        "generate_cfo_reply",
        lambda *_a, **_k: pytest.fail("Factual lookups must not use the generative model"),
    )

    response = _chat(db, user, "What is my balance?", "conv-factual")

    assert response.code == "OK"
    assert response.context_turns == 0
    assert response.processing_mode == "finn-direct"
