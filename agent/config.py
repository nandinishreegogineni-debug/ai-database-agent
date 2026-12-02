"""Central configuration, loaded from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # optional
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str | None = None) -> str | None:
    v = os.getenv(name)
    return v if v not in (None, "") else default


def _real_key(v: str | None) -> str | None:
    """Treat the placeholder from .env.example as 'not set'."""
    return None if not v or v.lower().startswith(("paste-", "your-", "<")) else v


def _list(name: str, default: str) -> list[str]:
    return [x.strip() for x in (_env(name, default) or "").split(",") if x.strip()]


@dataclass
class Settings:
    # --- database (MUST be the read-only role) ---------------------------------
    database_url: str = field(default_factory=lambda: _env(
        "DATABASE_URL", "postgresql://ai_agent_ro:agent_ro_pw_change_me@localhost:5432/shopdb"))
    schemas: list[str] = field(default_factory=lambda: _list("DB_SCHEMAS", "shop"))
    statement_timeout_ms: int = field(default_factory=lambda: int(_env("STATEMENT_TIMEOUT_MS", "30000")))
    max_rows: int = field(default_factory=lambda: int(_env("MAX_ROWS", "500")))
    # "cost firewall": queries whose *estimated* planner cost exceeds this are not executed
    max_plan_cost: float = field(default_factory=lambda: float(_env("MAX_PLAN_COST", "2e7")))
    # refuse to start if the configured DB user can write anything
    enforce_readonly_role: bool = field(default_factory=lambda: _env("ENFORCE_READONLY_ROLE", "true") == "true")
    pool_size: int = field(default_factory=lambda: int(_env("DB_POOL_SIZE", "5")))

    # --- LLM --------------------------------------------------------------------
    # primary provider: ollama | gemini | anthropic | openai | transformers
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "ollama"))
    # optional second provider used automatically when the primary is down / fails
    llm_fallback_provider: str | None = field(default_factory=lambda: _env("LLM_FALLBACK_PROVIDER"))
    llm_model: str | None = field(default_factory=lambda: _env("LLM_MODEL"))          # anthropic/openai/transformers
    llm_base_url: str | None = field(default_factory=lambda: _env("LLM_BASE_URL"))    # openai-compatible servers
    llm_api_key: str | None = field(default_factory=lambda: _env("LLM_API_KEY"))
    llm_max_tokens: int = field(default_factory=lambda: int(_env("LLM_MAX_TOKENS", "4096")))
    llm_reasoning_effort: str | None = field(default_factory=lambda: _env("LLM_REASONING_EFFORT"))  # gemini/openai
    nl2sql_max_attempts: int = field(default_factory=lambda: int(_env("NL2SQL_MAX_ATTEMPTS", "3")))
    tool_result_max_chars: int = field(default_factory=lambda: int(_env("TOOL_RESULT_MAX_CHARS", "8000")))

    # Ollama (local) - native /api/chat so the context window (num_ctx) can be set per request
    ollama_base_url: str = field(default_factory=lambda: _env("OLLAMA_BASE_URL", "http://localhost:11434"))
    ollama_model: str = field(default_factory=lambda: _env("OLLAMA_MODEL", "auto"))   # "auto" = best installed
    ollama_num_ctx: int = field(default_factory=lambda: int(_env("OLLAMA_NUM_CTX", "16384")))
    ollama_think: str | None = field(default_factory=lambda: _env("OLLAMA_THINK"))    # true/false/low/medium/high
    ollama_timeout_s: float = field(default_factory=lambda: float(_env("OLLAMA_TIMEOUT_S", "300")))
    ollama_keep_alive: str = field(default_factory=lambda: _env("OLLAMA_KEEP_ALIVE", "30m"))

    # Google Gemini (API key from https://aistudio.google.com/apikey)
    gemini_api_key: str | None = field(default_factory=lambda: _real_key(_env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY")))
    gemini_model: str = field(default_factory=lambda: _env("GEMINI_MODEL", "gemini-3.8-flash"))
    gemini_base_url: str = field(default_factory=lambda: _env(
        "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"))

    # --- tuning -----------------------------------------------------------------
    benchmark_runs: int = field(default_factory=lambda: int(_env("BENCHMARK_RUNS", "3")))
    max_index_candidates: int = field(default_factory=lambda: int(_env("MAX_INDEX_CANDIDATES", "25")))
    min_index_gain_pct: float = field(default_factory=lambda: float(_env("MIN_INDEX_GAIN_PCT", "20")))
    min_rewrite_speedup_pct: float = field(default_factory=lambda: float(_env("MIN_REWRITE_SPEEDUP_PCT", "10")))

    # --- app / security ---------------------------------------------------------
    users_file: Path = field(default_factory=lambda: Path(_env("USERS_FILE", str(ROOT / "config" / "users.json"))))
    audit_db: Path = field(default_factory=lambda: Path(_env("AUDIT_DB", str(ROOT / "data" / "audit.sqlite"))))
    secret_key: str = field(default_factory=lambda: _env("APP_SECRET_KEY", "dev-insecure-change-me"))
    token_ttl_s: int = field(default_factory=lambda: int(_env("TOKEN_TTL_S", "28800")))
    rate_limit_per_min: int = field(default_factory=lambda: int(_env("RATE_LIMIT_PER_MIN", "30")))
    # column names treated as PII (masked unless the user has pii_access)
    pii_columns: list[str] = field(default_factory=lambda: _list("PII_COLUMNS", "email,phone"))

    def default_model(self, provider: str | None = None) -> str:
        p = (provider or self.llm_provider or "").lower()
        if p == "ollama":
            return self.ollama_model
        if p == "gemini":
            return self.gemini_model
        if self.llm_model and p == (self.llm_provider or "").lower():
            return self.llm_model
        return {
            "anthropic": "claude-sonnet-5-5",
            "openai": "gpt-4.1",
            "transformers": "Qwen/Qwen2.5-Coder-7B-Instruct",
        }.get(p, "claude-sonnet-5-5")


settings = Settings()
