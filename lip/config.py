"""Runtime configuration (environment variables with sensible defaults)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # SQLAlchemy URL. Examples:
    #   sqlite:///lip.db
    #   postgresql+psycopg://user:pass@host/db
    #   mysql+pymysql://user:pass@host/db?charset=utf8mb4
    database_url: str = field(
        default_factory=lambda: os.getenv("LIP_DATABASE_URL", f"sqlite:///{PROJECT_ROOT / 'lip.db'}")
    )
    upload_dir: Path = field(
        default_factory=lambda: Path(os.getenv("LIP_UPLOAD_DIR", str(PROJECT_ROOT / "uploads")))
    )
    party_lookup_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("LIP_PARTY_LOOKUP", str(PROJECT_ROOT / "data" / "mla_party_lookup.json"))
        )
    )
    # OCR
    ocr_dpi: int = field(default_factory=lambda: int(os.getenv("LIP_OCR_DPI", "300")))
    ocr_lang: str = field(default_factory=lambda: os.getenv("LIP_OCR_LANG", "mar+eng"))
    # "auto" = OCR only when the text layer is missing/garbled; "always"; "never"
    ocr_mode: str = field(default_factory=lambda: os.getenv("LIP_OCR_MODE", "auto"))
    # Batch concurrency
    workers: int = field(default_factory=lambda: int(os.getenv("LIP_WORKERS", "2")))
    # Optional Claude verification pass
    llm_enabled: bool = field(default_factory=lambda: _bool("LIP_LLM", False))
    llm_model: str = field(default_factory=lambda: os.getenv("LIP_LLM_MODEL", "claude-opus-5-5"))
    llm_max_concurrency: int = field(default_factory=lambda: int(os.getenv("LIP_LLM_CONCURRENCY", "2")))
    llm_requests_per_minute: int = field(default_factory=lambda: int(os.getenv("LIP_LLM_RPM", "30")))


settings = Settings()
