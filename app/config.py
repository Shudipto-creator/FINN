"""Configuration management for CASHFLOW application"""

from pathlib import Path
from pydantic.v1 import BaseSettings
from functools import lru_cache
from dotenv import load_dotenv

# Load environment variables only from app/.env.
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / "app" / ".env")

class Settings(BaseSettings):
    """Application settings loaded from environment variables"""

    # AWS Configuration
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_session_token: str = ""
    aws_region: str = "us-east-1"

    # Application Settings
    app_env: str = "development"
    debug: bool = False
    # Echo every SQL statement *with its bound parameters* to the log. Kept
    # separate from `debug` on purpose: the parameter stream contains password
    # hashes, tokens and chat text, so it must be opt-in rather than a side
    # effect of turning on debug output.
    db_echo: bool = False
    secret_key: str = ""
    banking_backend_mode: str = "real"
    jwt_expiration_hours: int = 24
    jwt_algorithm: str = "HS256"

    # Database
    database_url: str = "sqlite:///./data/cfone.db"

    # File Storage
    upload_dir: str = "./uploads"
    max_upload_size_mb: int = 10
    allowed_extensions: list = ["pdf", "xlsx", "xls"]

    # Vector Store
    vector_store_path: str = "./data/vector_store"

    # API Server
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    cors_origins: str = (
        "http://localhost:5173,http://localhost:3000,"
        "http://127.0.0.1:5173,http://127.0.0.1:3000"
    )

    # AWS Bedrock Models
    nova_lite_model_id: str = "global.amazon.nova-2-lite-v1:0"
    nova_sonic_model_id: str = "global.amazon.nova-2-sonic-v1:0"
    nova_model_id: str = "global.amazon.nova-2-lite-v1:0"
    embedding_model_id: str = "amazon.titan-embed-text-v2:0"

    # Processing mode: "aws" (Bedrock) or "local" (sklearn + Ollama)
    processing_mode: str = "aws"

    # Chat provider for the "local" processing mode.
    #   ollama  -> Ollama native API (development / demo default)
    #   openai  -> any OpenAI-compatible endpoint (vLLM, SGLang, llama.cpp,
    #              LM Studio, Qwen/DashScope, DeepSeek, Moonshot, OpenAI, ...)
    # Production should use "openai": one client covers self-hosted GPUs and
    # hosted APIs, and switching models is a config change.
    llm_provider: str = "ollama"
    llm_base_url: str = ""           # e.g. http://127.0.0.1:8000/v1 (vLLM) or https://api.deepseek.com/v1
    llm_api_key: str = ""            # empty for a local server without auth
    llm_model: str = ""              # e.g. Qwen/Qwen2.5-14B-Instruct, deepseek-chat
    llm_embed_model: str = ""        # e.g. BAAI/bge-m3; falls back to the local embedder when empty
    llm_timeout_seconds: int = 120

    # Ollama (local LLM chat layer)
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    ollama_embed_model: str = "nomic-embed-text"

    # Processing Settings
    chunk_size_words: int = 500
    chunk_overlap_words: int = 50
    max_retries: int = 3
    request_timeout_seconds: int = 60

    # --- Banking agent / transfer gate policy -------------------------------
    # These were previously hardcoded across app/routers/banking_agent.py and
    # banking_agent/gate/. Every value here is env-overridable so a production
    # deployment tunes policy without a code change.
    #
    # NOTE: `yellow_daily_ceiling_cny` is ALSO read from the same env var by
    # banking_agent/gate/contract.py (the gate package is standalone and cannot
    # import app.config). One env knob feeds both sides; keep the defaults equal.
    yellow_daily_ceiling_cny: float = 1000   # Yellow <= this / Red > this (cumulative/day)
    mfa_code_ttl_seconds: int = 120          # was timedelta(minutes=2)
    mfa_max_attempts: int = 3
    mfa_code_length: int = 6
    transfer_confirmation_ttl_seconds: int = 300   # was timedelta(minutes=5)
    transfer_approval_ttl_seconds: int = 3600      # mirrors okgate approval.ttl_s
    subscription_max_candidates: int = 6     # was _MAX_CANDIDATES
    agent_intent_confidence_min: float = 0.6
    agent_languages: str = "zh,en"           # comma-separated UI languages
    transfer_supported_currencies: str = "CNY"  # comma-separated

    # --- Ops: delivery, logging, rate limiting ------------------------------
    # MFA code delivery. "log" writes the code to a dedicated logger (demo /
    # local). "webhook" POSTs {subject, challenge_id, code} to mfa_webhook_url
    # — the production seam to an SMS/push gateway. Anything else fails closed.
    mfa_delivery_provider: str = "log"
    mfa_webhook_url: str = ""
    mfa_webhook_timeout_seconds: int = 5
    log_format: str = "text"                  # text | json (json for log shippers)
    rate_limit_chat_per_minute: int = 30
    rate_limit_transfer_per_minute: int = 10

    class Config:
        env_file = "app/.env"
        case_sensitive = False

    # --- parsed views of the comma-separated policy lists --------------------
    @property
    def supported_languages_set(self) -> set:
        return {part.strip() for part in self.agent_languages.split(",") if part.strip()}

    @property
    def supported_transfer_currencies_set(self) -> set:
        return {part.strip().upper() for part in self.transfer_supported_currencies.split(",") if part.strip()}


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance"""
    settings = Settings()
    if settings.app_env.lower() in {"production", "staging"}:
        if len(settings.secret_key) < 32:
            raise RuntimeError("SECRET_KEY must be configured with at least 32 characters")
        if settings.debug:
            raise RuntimeError("DEBUG must be false in production")
    return settings
