"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _data_dir() -> Path:
    raw = (os.getenv("DATA_DIR") or "").strip()
    return Path(raw).expanduser().resolve() if raw else BASE_DIR


DATA_DIR = _data_dir()


def _default_database_uri() -> str:
    custom = (os.getenv("DATABASE_URL") or "").strip()
    if custom:
        return custom
    db_path = (DATA_DIR / "instance" / "database.db").as_posix()
    return f"sqlite:///{db_path}"


class Config:
    """Base configuration used by the Flask application."""

    # Core Flask settings
    SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)
    SECRET_KEY_IS_GENERATED = not bool(os.getenv("SECRET_KEY"))
    DEBUG = _env_bool("FLASK_DEBUG", False)
    HOST = os.getenv("HOST", "127.0.0.1")
    PORT = _env_int("PORT", 5000)
    TESTING = False
    TRUST_PROXY = _env_bool("TRUST_PROXY", False)

    # Sessions and cookies
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", False)
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", False)
    REMEMBER_COOKIE_DURATION = 60 * 60 * 24 * 14  # 14 days
    PERMANENT_SESSION_LIFETIME = 60 * 60 * 24 * 7  # 7 days

    # Database
    SQLALCHEMY_DATABASE_URI = _default_database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Paths (DATA_DIR lets a host mount a persistent disk, for example /var/data)
    BASE_DIR = BASE_DIR
    DATA_DIR = DATA_DIR
    INSTANCE_DIR = DATA_DIR / "instance"
    UPLOAD_FOLDER = DATA_DIR / "uploads"
    VECTOR_STORE_DIR = DATA_DIR / "vector_store"

    # LLM provider (OpenAI-compatible Chat Completions API)
    LLM_API_KEY = (os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or "").strip()
    LLM_BASE_URL = (
        os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    ).strip()
    LLM_MODEL = (os.getenv("LLM_MODEL") or os.getenv("OPENAI_MODEL") or "gpt-4o-mini").strip()
    LLM_TEMPERATURE = _env_float("LLM_TEMPERATURE", 0.3)
    LLM_TIMEOUT_SECONDS = _env_float("LLM_TIMEOUT_SECONDS", 90.0)
    LLM_MAX_RETRIES = _env_int("LLM_MAX_RETRIES", 1)
    LLM_MAX_TOKENS = _env_int("LLM_MAX_TOKENS", 2048)

    # Embeddings. "local" uses Sentence Transformers; "openai" uses an
    # OpenAI-compatible embeddings API (for example Gemini) to save memory.
    EMBEDDING_PROVIDER = (os.getenv("EMBEDDING_PROVIDER") or "local").strip().lower()
    EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2").strip()
    EMBEDDING_DEVICE = os.getenv("EMBEDDING_DEVICE", "cpu").strip()
    EMBEDDING_BATCH_SIZE = max(1, _env_int("EMBEDDING_BATCH_SIZE", 32))
    EMBEDDING_API_KEY = (os.getenv("EMBEDDING_API_KEY") or LLM_API_KEY or "").strip()
    EMBEDDING_BASE_URL = (os.getenv("EMBEDDING_BASE_URL") or LLM_BASE_URL or "").strip()
    EMBEDDING_DIMENSIONS = max(0, _env_int("EMBEDDING_DIMENSIONS", 0))
    EMBEDDING_TIMEOUT_SECONDS = _env_float("EMBEDDING_TIMEOUT_SECONDS", 60.0)

    # RAG
    CHUNK_SIZE = max(200, _env_int("CHUNK_SIZE", 1000))
    CHUNK_OVERLAP = max(0, _env_int("CHUNK_OVERLAP", 150))
    RAG_TOP_K = max(1, _env_int("RAG_TOP_K", 6))
    RAG_CANDIDATE_K = max(4, _env_int("RAG_CANDIDATE_K", 14))
    RAG_SCORE_THRESHOLD = _env_float("RAG_SCORE_THRESHOLD", 0.28)
    RAG_MAX_CONTEXT_CHARS = max(2000, _env_int("RAG_MAX_CONTEXT_CHARS", 14000))
    MAX_HISTORY_MESSAGES = max(2, _env_int("MAX_HISTORY_MESSAGES", 12))

    # Uploads
    MAX_UPLOAD_MB = max(1, _env_int("MAX_UPLOAD_MB", 20))
    MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
    MAX_REQUEST_MB = max(MAX_UPLOAD_MB, _env_int("MAX_REQUEST_MB", 60))
    MAX_CONTENT_LENGTH = MAX_REQUEST_MB * 1024 * 1024
    MAX_PDF_PAGES = max(1, _env_int("MAX_PDF_PAGES", 500))

    # OCR for scanned pages (pages with little or no embedded text)
    OCR_ENABLED = _env_bool("OCR_ENABLED", True)
    OCR_MIN_TEXT_CHARS = max(0, _env_int("OCR_MIN_TEXT_CHARS", 25))
    OCR_DPI = min(400, max(100, _env_int("OCR_DPI", 200)))
    OCR_MAX_PAGES = max(1, _env_int("OCR_MAX_PAGES", 100))

    # Message limits
    MAX_MESSAGE_CHARS = 8000
    MAX_TITLE_CHARS = 80

    # Background processing (tests switch this off to process in-request)
    DOCUMENT_PROCESSING_SYNC = False

    # Rate limiting
    RATELIMIT_STORAGE_URI = os.getenv("RATELIMIT_STORAGE_URI", "memory://")
    RATELIMIT_ENABLED = _env_bool("RATELIMIT_ENABLED", True)
    RATELIMIT_HEADERS_ENABLED = True
    RATELIMIT_DEFAULT = []

    @classmethod
    def validate(cls) -> list[str]:
        """Return a list of non-fatal configuration warnings."""
        warnings: list[str] = []
        if cls.CHUNK_OVERLAP >= cls.CHUNK_SIZE:
            warnings.append("CHUNK_OVERLAP must be smaller than CHUNK_SIZE; using a safe default.")
            cls.CHUNK_OVERLAP = max(0, cls.CHUNK_SIZE // 5)
        return warnings
