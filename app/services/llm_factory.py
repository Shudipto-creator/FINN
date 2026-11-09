"""Factory for the configured LLM client.

Three interchangeable providers, all exposing the same ``invoke_agent`` /
``generate_embeddings`` / ``check_connection`` contract:

* ``local`` + ``LLM_PROVIDER=ollama``  → ``OllamaClient``   (development default)
* ``local`` + ``LLM_PROVIDER=openai``  → ``OpenAICompatibleClient``
  (vLLM, SGLang, TGI, llama.cpp server, LM Studio, Qwen/DashScope, DeepSeek,
  Moonshot, Zhipu, OpenAI, Azure OpenAI — production)
* ``aws``                              → ``NovaClient``     (Bedrock)

Because every caller goes through this factory, replacing Ollama is a
configuration change (``LLM_PROVIDER`` / ``LLM_BASE_URL`` / ``LLM_MODEL``),
never a code change.
"""

from __future__ import annotations

import logging
from typing import Any, Union

from app.config import get_settings
from app.services.mode_service import ProcessingMode, resolve_mode

logger = logging.getLogger(__name__)

#: Provider aliases that all speak the OpenAI chat-completions protocol.
_OPENAI_COMPATIBLE = {
    "openai",
    "openai-compatible",
    "openai_compatible",
    "vllm",
    "sglang",
    "tgi",
    "llama.cpp",
    "llamacpp",
    "lmstudio",
    "deepseek",
    "qwen",
    "dashscope",
    "moonshot",
    "zhipu",
    "siliconflow",
    "together",
    "fireworks",
    "groq",
    "azure",
}


def active_provider() -> str:
    """Return the normalized chat provider for the local processing mode."""
    configured = (getattr(get_settings(), "llm_provider", "") or "ollama").strip().lower()
    return "openai" if configured in _OPENAI_COMPATIBLE else "ollama"


def get_llm_client(mode: str | None = None) -> Any:
    """
    Return an LLM client for the requested processing mode.

    - aws   → NovaClient (Bedrock)
    - local → OllamaClient or OpenAICompatibleClient, chosen by ``LLM_PROVIDER``
              (analysis still uses LocalFinancialAnalyzer separately)
    """
    resolved: ProcessingMode = resolve_mode(mode)
    if resolved == "local":
        if active_provider() == "openai":
            from app.services.openai_client import OpenAICompatibleClient

            logger.info("Using OpenAICompatibleClient (local mode, LLM_PROVIDER=openai)")
            return OpenAICompatibleClient()

        from app.services.ollama_client import OllamaClient

        logger.info("Using OllamaClient (local mode)")
        return OllamaClient()

    from app.services.nova_client import NovaClient

    logger.info("Using NovaClient (aws mode)")
    return NovaClient()


def get_embedding_client(mode: str | None = None) -> Any:
    """Return embedding-capable client for the active mode."""
    resolved = resolve_mode(mode)
    if resolved == "local":
        from app.services.local_ml.embeddings import LocalEmbeddingClient

        return LocalEmbeddingClient()
    return get_llm_client("aws")


def get_mode_status() -> dict:
    """Health-ish status for every provider."""
    from app.services.mode_service import get_processing_mode

    active = get_processing_mode()
    provider = active_provider()
    status = {
        "active_mode": active,
        "active_provider": provider,
        "modes": [
            {
                "id": "aws",
                "label": "AWS Mode",
                "description": "Amazon Bedrock Nova agents, Titan embeddings, Sonic TTS",
            },
            {
                "id": "local",
                "label": "Local Mode",
                "description": (
                    "Local sklearn classifier/analyzer + "
                    + ("OpenAI-compatible chat" if provider == "openai" else "Ollama chat")
                ),
            },
        ],
        "aws": {"available": False},
        "local": {"available": False, "ollama": False, "provider": provider},
    }

    try:
        from app.services.nova_client import NovaClient

        status["aws"]["available"] = NovaClient().check_connection()
    except Exception as exc:
        status["aws"]["error"] = str(exc)

    try:
        if provider == "openai":
            from app.services.openai_client import OpenAICompatibleClient

            client = OpenAICompatibleClient()
            chat_ok = client.check_connection()
            status["local"]["provider"] = "openai"
            status["local"]["base_url"] = client.base_url
            status["local"]["model"] = client.model_id
        else:
            from app.services.ollama_client import OllamaClient

            client = OllamaClient()
            chat_ok = client.check_connection()
            status["local"]["ollama"] = chat_ok
            status["local"]["model"] = getattr(client, "model_id", None)
        # Local analysis works even if the chat provider is down.
        status["local"]["available"] = True
        status["local"]["chat_ready"] = chat_ok
    except Exception as exc:
        status["local"]["error"] = str(exc)
        status["local"]["available"] = True  # ML analyzer still usable

    return status
