"""Central configuration. The app refuses to boot with unsafe settings."""
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

_BACKEND_DIR = Path(__file__).resolve().parents[1]
# Real environment variables always win; .env files are a local-dev convenience.
load_dotenv(_BACKEND_DIR / ".env")
load_dotenv(_BACKEND_DIR.parent / ".env")

DEFAULT_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173,https://nexhire-kappa.vercel.app"


def normalize_database_url(url: str) -> str:
    """Hosting dashboards use several URL spellings; the app ships one driver (psycopg2)."""
    for prefix in ("postgres://", "postgresql://", "postgresql+psycopg://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise RuntimeError(f"{name} must be true or false, got {value!r}")


LLM_PROVIDERS = ("gemini", "fake")


@dataclass(frozen=True)
class Settings:
    database_url: str
    secret_key: str
    gemini_api_key: str
    gemini_model: str
    cors_origins: tuple[str, ...]
    access_token_minutes: int
    max_questions: int
    gemini_rpm: int
    ai_user_rpm: int
    login_rpm: int
    daily_interviews: int
    max_resume_bytes: int
    # "fake" returns canned, schema-valid replies: for tests, CI smoke tests and load tests.
    llm_provider: str
    fake_llm_latency_ms: int
    # Optional. Without it the app runs on one instance with in-memory limits (see docs/SYSTEM_DESIGN.md).
    redis_url: str
    # Evaluate answers on background workers (phase 3). Needs Redis.
    async_evaluation: bool
    # MCP requests per minute per access token. Reads only, but each one is a few DB queries.
    mcp_user_rpm: int


def load_settings() -> Settings:
    secret = _required("SECRET_KEY")
    if len(secret) < 32:
        raise RuntimeError("SECRET_KEY must be at least 32 characters")
    origins = os.getenv("CORS_ORIGINS", DEFAULT_ORIGINS)

    llm_provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
    if llm_provider not in LLM_PROVIDERS:
        raise RuntimeError(f"LLM_PROVIDER must be one of {', '.join(LLM_PROVIDERS)}")

    redis_url = os.getenv("REDIS_URL", "").strip()
    async_evaluation = _flag("ASYNC_EVALUATION")
    if async_evaluation and not redis_url:
        raise RuntimeError("ASYNC_EVALUATION needs REDIS_URL: background workers get their jobs through Redis")

    return Settings(
        database_url=normalize_database_url(_required("DATABASE_URL")),
        secret_key=secret,
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite"),
        cors_origins=tuple(o.strip() for o in origins.split(",") if o.strip()),
        access_token_minutes=int(os.getenv("ACCESS_TOKEN_MINUTES", "60")),
        max_questions=int(os.getenv("MAX_QUESTIONS", "5")),
        gemini_rpm=int(os.getenv("GEMINI_RPM", "15")),
        ai_user_rpm=int(os.getenv("AI_USER_RPM", "10")),
        login_rpm=int(os.getenv("LOGIN_RPM", "10")),
        daily_interviews=int(os.getenv("DAILY_INTERVIEWS", "3")),
        max_resume_bytes=int(os.getenv("MAX_RESUME_BYTES", str(5 * 1024 * 1024))),
        llm_provider=llm_provider,
        fake_llm_latency_ms=int(os.getenv("FAKE_LLM_LATENCY_MS", "800")),
        redis_url=redis_url,
        async_evaluation=async_evaluation,
        mcp_user_rpm=int(os.getenv("MCP_USER_RPM", "60")),
    )


settings = load_settings()
