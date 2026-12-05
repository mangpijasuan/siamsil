from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_ROOT.parent

# Requests per client per minute applied in staging and production when no limit is configured.
DEFAULT_HOSTED_RATE_LIMIT_PER_MINUTE = 120


class Settings(BaseSettings):
    """Validated runtime configuration loaded from SIAMSIL_* variables."""

    model_config = SettingsConfigDict(
        env_prefix="SIAMSIL_",
        env_file=(PROJECT_ROOT / ".env", BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["development", "test", "staging", "production"] = "development"
    data_dir: Path = BACKEND_ROOT / "data"
    language_db: Path = PROJECT_ROOT / "data" / "processed" / "language" / "siamsil_language.sqlite"
    bible_versions_db: Path = PROJECT_ROOT / "data" / "processed" / "bible" / "bible_versions.sqlite"

    database_url: str | None = None
    database_required: bool = False
    database_connect_timeout_seconds: int = Field(default=3, ge=1, le=30)
    database_pool_size: int = Field(default=5, ge=1, le=50)
    database_max_overflow: int = Field(default=10, ge=0, le=100)

    # Quality Operator foundation (QO-1). Disabled by default; there is no provider adapter or route yet.
    quality_operator_enabled: bool = False

    oidc_enabled: bool = False
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    oidc_http_timeout_seconds: int = Field(default=3, ge=1, le=30)
    oidc_jwks_cache_seconds: int = Field(default=300, ge=60, le=3600)
    oidc_clock_skew_seconds: int = Field(default=30, ge=0, le=300)
    bootstrap_admin_subjects: list[str] = Field(default_factory=list)

    # Owner Review Center (docs/SZSD_OWNER_REVIEW_CENTER_V1.md). Off by default: with it off the owner routes are not
    # mounted and every owner path is a 404. Turning it on needs a pinned OIDC subject, a cursor secret and a database.
    owner_review_enabled: bool = False
    owner_oidc_subject: str | None = None
    owner_roster_code: str = "O01"
    owner_cursor_secret: SecretStr | None = None
    owner_review_rate_limit_per_minute: int = Field(default=120, ge=1, le=10_000)

    # Requests per client per minute on translate, search, and assistant routes; 0 disables.
    # Staging and production default to DEFAULT_HOSTED_RATE_LIMIT_PER_MINUTE when this is not set,
    # so a hosted deployment is never unlimited by accident; set 0 explicitly to turn it off.
    # Limits are per process. Behind a proxy, set uvicorn's FORWARDED_ALLOW_IPS so the
    # client address is the real client, not the proxy, before enabling.
    rate_limit_per_minute: int = Field(default=0, ge=0, le=10_000)

    # The system that answers /translate. Rolling back a model is a change to this value.
    translation_system: Literal["retrieval"] = "retrieval"

    # Opt-in experimental machine translation (docs/ROADMAP.md, Phase 2 decision of 2026-10-28):
    # a folder made by ml_pipeline/scripts/export_mt_serving.py. Unset turns the mode off.
    experimental_mt_dir: Path | None = None
    # Development only: serve a model trained on sources not yet cleared for training.
    experimental_mt_allow_uncleared: bool = False

    # Serve sentence matches from the parallel corpus (Translate, search, Siamsil AI). The corpus is `blocked` in
    # data/rights.json (2026-11-18), so it is hidden by default. Set SIAMSIL_SERVE_PARALLEL_CORPUS=true only when
    # its rights are cleared. The switch is necessary, not sufficient: corpus pairs are served only when the rights
    # register also clears them (services/rights.py), as a whole or as a verified subset.
    serve_parallel_corpus: bool = False
    # The rights register the API's checker reads (services/rights.py). Unset: data_dir/rights.json, then the
    # repository's data/rights.json. With none found, every gated use is denied.
    rights_file: Path | None = None
    # Hosted translation for a local pilot. Both values are required to enable it.
    experimental_mt_openai_api_key: SecretStr | None = None
    experimental_mt_openai_model: str | None = None

    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:3002",
            "http://127.0.0.1:3002",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]
    )

    @field_validator("database_url", mode="before")
    @classmethod
    def empty_database_url_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        allowed = ("postgresql://", "postgresql+psycopg://")
        if not value.startswith(allowed):
            raise ValueError("database_url must use PostgreSQL with the psycopg driver")
        return value

    @model_validator(mode="after")
    def default_rate_limit_when_hosted(self) -> "Settings":
        if (
            self.environment in {"staging", "production"}
            and "rate_limit_per_minute" not in self.model_fields_set
        ):
            self.rate_limit_per_minute = DEFAULT_HOSTED_RATE_LIMIT_PER_MINUTE
        return self

    @model_validator(mode="after")
    def require_database_when_configured(self) -> "Settings":
        if self.database_required and not self.database_url:
            raise ValueError("SIAMSIL_DATABASE_URL is required when SIAMSIL_DATABASE_REQUIRED=true")
        if self.experimental_mt_allow_uncleared and self.environment != "development":
            raise ValueError("SIAMSIL_EXPERIMENTAL_MT_ALLOW_UNCLEARED is only allowed in development")
        if self.experimental_mt_openai_api_key is not None or self.experimental_mt_openai_model is not None:
            if self.environment != "development":
                raise ValueError("Hosted experimental translation is only available in development")
            key = self.experimental_mt_openai_api_key
            if not key or not key.get_secret_value().strip() or not (self.experimental_mt_openai_model or "").strip():
                raise ValueError("Hosted experimental translation requires an API key and model")
            if self.experimental_mt_dir is not None:
                raise ValueError("Choose either a local or hosted experimental translation model")
        if self.environment in {"staging", "production"} and not self.database_url:
            raise ValueError("SIAMSIL_DATABASE_URL is required in staging and production")
        if self.environment in {"staging", "production"} and self.rights_file is not None:
            # The installer verifies data_dir/rights.json against the release manifest (backend/scripts/fetch_data.py).
            # An override that is a different file would let the API serve under a register nobody verified.
            if Path(self.rights_file).resolve() != (Path(self.data_dir) / "rights.json").resolve():
                raise ValueError("SIAMSIL_RIGHTS_FILE must be the verified register (SIAMSIL_DATA_DIR/rights.json) "
                                 "in staging and production; unset it")
        if self.owner_review_enabled:
            problems = []
            if not self.oidc_enabled:
                problems.append("SIAMSIL_OIDC_ENABLED=true")
            if not (self.owner_oidc_subject or "").strip():
                problems.append("SIAMSIL_OWNER_OIDC_SUBJECT")
            if self.owner_cursor_secret is None or len(self.owner_cursor_secret.get_secret_value()) < 32:
                problems.append("SIAMSIL_OWNER_CURSOR_SECRET (at least 32 characters)")
            if not self.database_url:
                problems.append("SIAMSIL_DATABASE_URL")
            if not re.fullmatch(r"[A-Z]{1,3}[0-9]{2,4}", self.owner_roster_code):
                problems.append("SIAMSIL_OWNER_ROSTER_CODE (a roster code such as O01)")
            if problems:
                raise ValueError("The Owner Review Center is enabled but needs: " + ", ".join(problems))
            if self.environment == "production":
                # Decision D1: local or private first. The real-data gates (design section 14.2) are not met yet.
                raise ValueError("The Owner Review Center is not allowed in production until the real-data gates are met")
        if self.oidc_enabled:
            missing = [
                name
                for name, value in (
                    ("SIAMSIL_OIDC_ISSUER", self.oidc_issuer),
                    ("SIAMSIL_OIDC_AUDIENCE", self.oidc_audience),
                    ("SIAMSIL_OIDC_JWKS_URL", self.oidc_jwks_url),
                )
                if not value
            ]
            if missing:
                raise ValueError(f"OIDC is enabled but required settings are missing: {', '.join(missing)}")
            if self.environment in {"staging", "production"}:
                insecure = [
                    name
                    for name, value in (
                        ("SIAMSIL_OIDC_ISSUER", self.oidc_issuer),
                        ("SIAMSIL_OIDC_JWKS_URL", self.oidc_jwks_url),
                    )
                    if value and not value.startswith("https://")
                ]
                if insecure:
                    raise ValueError(
                        f"OIDC endpoints must use HTTPS outside development: {', '.join(insecure)}"
                    )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
