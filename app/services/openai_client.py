"""OpenAI-compatible LLM client — the production replacement for Ollama.

Why this exists
---------------
Ollama's native API (``/api/chat``, ``/api/generate``, ``/api/tags``) is a
developer tool: it serves one small model on one machine, has no batching, no
authentication and no horizontal scaling.  That is fine for a laptop demo and
wrong for production.

Almost every production inference stack now speaks the **OpenAI chat
completions API**, so one client covers all of them:

* self-hosted  — vLLM, SGLang, llama.cpp server, LM Studio, TGI, Ollama's own
  ``/v1`` compatibility endpoint
* hosted       — Qwen/DashScope, DeepSeek, Moonshot, Zhipu, SiliconFlow,
  OpenAI, Azure OpenAI, Together, Fireworks, Groq

Switching provider is therefore a configuration change, not a code change:

    LLM_PROVIDER=openai
    LLM_BASE_URL=http://127.0.0.1:8000/v1     # or https://api.deepseek.com/v1
    LLM_API_KEY=...                            # empty for a local vLLM
    LLM_MODEL=Qwen/Qwen2.5-14B-Instruct
    LLM_EMBED_MODEL=BAAI/bge-m3

The public shape matches ``OllamaClient`` / ``NovaClient`` exactly
(``invoke_agent``, ``generate_embeddings``, ``check_connection``), including the
``{"error": ...}`` convention, so no caller has to change.

Only ``requests`` is used: no extra SDK, no extra dependency to ship.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

from app.config import get_settings

logger = logging.getLogger(__name__)


class OpenAICompatibleClient:
    """Chat + embeddings against any OpenAI-compatible HTTP endpoint."""

    def __init__(self, *, base_url: Optional[str] = None, api_key: Optional[str] = None,
                 model: Optional[str] = None, embed_model: Optional[str] = None,
                 timeout: Optional[int] = None):
        settings = get_settings()
        self.base_url = self._normalize_base_url(
            base_url or getattr(settings, "llm_base_url", "") or "https://api.openai.com/v1"
        )
        self.api_key = (api_key if api_key is not None else getattr(settings, "llm_api_key", "")) or ""
        self.model_id = model or getattr(settings, "llm_model", "") or "gpt-4o-mini"
        self.embed_model_id = (
            embed_model if embed_model is not None else getattr(settings, "llm_embed_model", "")
        ) or ""
        self.timeout = int(
            timeout
            or getattr(settings, "llm_timeout_seconds", 0)
            or getattr(settings, "request_timeout_seconds", 60)
        )
        self.max_retries = int(getattr(settings, "max_retries", 3) or 3)

        # Local endpoints must bypass a corporate HTTP proxy; remote ones must not.
        self.session = requests.Session()
        host = (urlparse(self.base_url).hostname or "").lower()
        self.session.trust_env = host not in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}

        logger.info(
            "OpenAI-compatible client initialised (base_url=%s, model=%s, embed=%s)",
            self.base_url, self.model_id, self.embed_model_id or "none",
        )

    # ------------------------------------------------------------------
    # Configuration helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_base_url(value: str) -> str:
        """Accept host-only or /v1 styles and always end up at the API root."""
        url = (value or "").strip().rstrip("/")
        if not url:
            url = "https://api.openai.com/v1"
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        # `http://host:8000` and `http://host:8000/` both mean `.../v1`.
        # A caller that already included a version segment is left untouched.
        path = urlparse(url).path
        if not path or path == "/":
            url += "/v1"
        elif not any(part.startswith("v") and part[1:].isdigit() for part in path.split("/")):
            url += "/v1"
        return url

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    # ------------------------------------------------------------------
    # Chat
    # ------------------------------------------------------------------

    @staticmethod
    def _build_messages(
        prompt: str,
        system_prompt: str,
        messages: Optional[List[Dict[str, str]]],
    ) -> List[Dict[str, str]]:
        """System instruction first, then stored turns, then the live question.

        This mirrors ``OllamaClient`` exactly: the transcript is sent as real
        role-separated turns, which is what keeps follow-up questions coherent.
        """
        chat: List[Dict[str, str]] = []
        if system_prompt:
            chat.append({"role": "system", "content": system_prompt})
        for item in messages or []:
            role = item.get("role")
            content = str(item.get("content") or "")
            if role in {"user", "assistant"} and content.strip():
                chat.append({"role": role, "content": content})
        if not chat or chat[-1]["role"] != "user" or chat[-1]["content"] != (prompt or ""):
            chat.append({"role": "user", "content": prompt or ""})
        return chat

    def invoke_agent(
        self,
        prompt: str,
        system_prompt: str = "",
        temperature: float = 0.3,
        max_tokens: int = 2000,
        reasoning_effort: str = "medium",
        json_mode: bool = False,
        messages: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Call ``/chat/completions`` and return parsed JSON or ``{"response"}``.

        Same contract as the other clients: a JSON object on success (the parsed
        model output when it is JSON, otherwise ``{"response": text}``) and
        ``{"error": "..."}`` when every retry failed.
        """
        del reasoning_effort  # accepted for signature parity with NovaClient

        payload: Dict[str, Any] = {
            "model": self.model_id,
            "messages": self._build_messages(prompt, system_prompt or "", messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode:
            # Supported by OpenAI, vLLM, SGLang, DeepSeek, Qwen and most gateways.
            payload["response_format"] = {"type": "json_object"}

        url = f"{self.base_url}/chat/completions"
        # A few servers reject response_format; retry once without it instead of
        # failing the whole turn.
        allow_json_format = json_mode

        for attempt in range(self.max_retries):
            try:
                logger.info(
                    "Invoking %s model %s via %s (attempt %s/%s)",
                    "OpenAI-compatible", self.model_id, url, attempt + 1, self.max_retries,
                )
                resp = self.session.post(
                    url, json=payload, headers=self._headers(), timeout=max(self.timeout, 30)
                )
                if resp.status_code == 400 and allow_json_format:
                    text = (resp.text or "").lower()
                    if "response_format" in text or "json_object" in text or "unsupported" in text:
                        logger.warning(
                            "%s does not support response_format=json_object; retrying without it",
                            self.base_url,
                        )
                        payload.pop("response_format", None)
                        allow_json_format = False
                        continue
                if resp.status_code == 401:
                    return {"error": "LLM authentication failed (check LLM_API_KEY)"}
                if resp.status_code == 429:
                    raise RuntimeError("rate limited (HTTP 429)")
                if resp.status_code >= 500:
                    raise RuntimeError(f"upstream error (HTTP {resp.status_code})")
                if resp.status_code != 200:
                    return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}"}

                data = resp.json()
                choices = data.get("choices") or []
                text = ""
                if choices:
                    message = choices[0].get("message") or {}
                    text = message.get("content") or ""
                    if not text and isinstance(message.get("reasoning_content"), str):
                        text = message["reasoning_content"]
                text = (text or "").strip()
                if not text:
                    return {"error": "LLM returned an empty response"}

                parsed = self._parse_json(text)
                if parsed is not None:
                    return parsed
                return {"response": text, "raw_text": True}

            except Exception as exc:  # network, timeout, malformed body
                logger.error(
                    "OpenAI-compatible invoke failed (attempt %s/%s): %s",
                    attempt + 1, self.max_retries, exc,
                )
                if attempt < self.max_retries - 1:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                return {"error": f"Failed to invoke LLM: {exc}"}

        return {"error": "Max retries exceeded"}

    @staticmethod
    def _parse_json(text: str) -> Optional[Dict[str, Any]]:
        """Parse a JSON object, tolerating code fences and leading prose."""
        candidate = (text or "").strip()
        if not candidate:
            return None
        tries = [candidate]
        if "```" in candidate:
            parts = candidate.split("```")
            for idx in range(1, len(parts), 2):
                block = parts[idx].strip()
                if block.lower().startswith("json"):
                    block = block[4:].strip()
                if block:
                    tries.append(block)
        first, last = candidate.find("{"), candidate.rfind("}")
        if first != -1 and last > first:
            tries.append(candidate[first : last + 1])

        decoder = json.JSONDecoder()
        for raw in tries:
            raw = raw.strip()
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
            for idx, ch in enumerate(raw):
                if ch != "{":
                    continue
                try:
                    parsed, _ = decoder.raw_decode(raw[idx:])
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
        return None

    # ------------------------------------------------------------------
    # Embeddings / health
    # ------------------------------------------------------------------

    def generate_embeddings(self, text: str) -> List[float]:
        """Embed through the provider, falling back to the local embedder.

        RAG must keep working even when the chat provider has no embedding
        endpoint (some gateways only proxy chat completions).
        """
        if not self.embed_model_id:
            return self._local_embedding(text)
        try:
            resp = self.session.post(
                f"{self.base_url}/embeddings",
                json={"model": self.embed_model_id, "input": text},
                headers=self._headers(),
                timeout=max(self.timeout, 30),
            )
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            data = resp.json().get("data") or []
            if not data or "embedding" not in data[0]:
                raise RuntimeError("embedding payload missing")
            return [float(v) for v in data[0]["embedding"]]
        except Exception as exc:
            logger.warning("Remote embeddings failed (%s); using local embedder", exc)
            return self._local_embedding(text)

    @staticmethod
    def _local_embedding(text: str) -> List[float]:
        from app.services.local_ml.embeddings import LocalEmbeddingClient

        return LocalEmbeddingClient().generate_embeddings(text)

    def check_connection(self) -> bool:
        """``GET /models`` is the portable health check."""
        try:
            resp = self.session.get(
                f"{self.base_url}/models", headers=self._headers(), timeout=5
            )
            if resp.status_code != 200:
                logger.warning(
                    "LLM endpoint %s returned HTTP %s", self.base_url, resp.status_code
                )
                return False
            return True
        except Exception as exc:
            logger.warning("LLM connection check failed: %s", exc)
            return False

    def synthesize_speech_with_sonic(
        self, text: str, voice_id: str = "Matthew", audio_format: str = "mp3"
    ) -> Dict[str, Any]:
        del text, voice_id, audio_format
        return {
            "error": "Speech synthesis is not provided by the chat provider; "
                     "use the browser speech-synthesis fallback",
        }


__all__ = ["OpenAICompatibleClient"]
