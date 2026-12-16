"""Application configuration for AegisGate."""

from functools import lru_cache
from urllib.parse import urlparse
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_DEV_JWT_SECRET = "aegisgate-dev-jwt-secret-change-in-prod"
_DEFAULT_DEV_CRED_KEY = "aegisgate-dev-credential-encryption-key"
_DEFAULT_DEV_PG_PASS = "aegis_dev_pass"
_WEAK_PASSWORDS = {"", "aegis_dev_pass", "changeme", "password", "redis", "aegis_ci"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    port: int = 8002
    database_url: str = "postgresql://aegis:aegis_dev_pass@localhost:5434/aegisgate"
    redis_url: str = "redis://localhost:6381"
    cors_origins: str = "http://localhost:5174,http://127.0.0.1:5174,http://localhost:3000"

    groq_api_key: str = ""
    openai_api_key: str = ""
    ollama_base_url: str = "http://localhost:11434"

    default_primary_model: str = "openai/gpt-oss-120b"
    default_fast_model: str = "openai/gpt-oss-20b"

    circuit_failure_threshold: int = 3
    circuit_recovery_seconds: int = 30

    allow_dev_mock_mode: bool = False
    rate_limit_fail_open: bool = True
    cache_allow_local_fallback: bool = True

    # Response cache: exact match only by default. The optional lexical similarity
    # match can return a wrong answer for prompts that differ by one word or number.
    cache_similarity_enabled: bool = False
    cache_hash_prompts_only: bool = False
    require_email_verification: bool = False
    finops_auto_analyze_interval_seconds: int = 0
    otel_exporter_otlp_endpoint: str = ""

    # Custom provider base URLs pointing at private/loopback addresses (SSRF risk).
    # None = allowed in development, blocked in production/staging.
    allow_private_provider_urls: bool | None = None

    jwt_secret: str = _DEFAULT_DEV_JWT_SECRET
    credential_encryption_key: str = _DEFAULT_DEV_CRED_KEY
    access_token_ttl_seconds: int = 86400
    metrics_token: str = ""
    trusted_proxies: str = "127.0.0.1/32,::1/128"
    auto_migrate: bool = True

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "noreply@aegisgate.local"
    smtp_use_tls: str = "starttls"
    app_public_url: str = "http://localhost:5174"

    def is_production(self) -> bool:
        return self.app_env.strip().lower() in ("production", "prod", "staging")

    def private_provider_urls_allowed(self) -> bool:
        if self.allow_private_provider_urls is None:
            return not self.is_production()
        return self.allow_private_provider_urls

    def validate_security_config(self) -> None:
        if self.app_env.strip().lower() in ("production", "prod", "staging"):
            if self.jwt_secret == _DEFAULT_DEV_JWT_SECRET or len(self.jwt_secret.strip()) < 32:
                raise RuntimeError(
                    "FATAL: JWT_SECRET must be set to a strong >=32-char secret when APP_ENV is production/staging."
                )
            if (
                self.credential_encryption_key == _DEFAULT_DEV_CRED_KEY
                or len(self.credential_encryption_key.strip()) < 32
            ):
                raise RuntimeError(
                    "FATAL: CREDENTIAL_ENCRYPTION_KEY must be set to a strong >=32-char secret in production/staging."
                )
            if len(self.metrics_token.strip()) < 16 or self.metrics_token.strip() in _WEAK_PASSWORDS:
                raise RuntimeError(
                    "FATAL: METRICS_TOKEN must be set to a strong >=16-char secret in production/staging."
                )
            pg_parsed = urlparse(self.database_url)
            if (pg_parsed.password or "") in _WEAK_PASSWORDS:
                raise RuntimeError(
                    "FATAL: DATABASE_URL must not use a missing or development-default password in production/staging."
                )
            redis_parsed = urlparse(self.redis_url)
            if (redis_parsed.password or "") in _WEAK_PASSWORDS:
                raise RuntimeError(
                    "FATAL: REDIS_URL must include a non-default password in production/staging."
                )
            if self.allow_dev_mock_mode:
                raise RuntimeError("FATAL: ALLOW_DEV_MOCK_MODE cannot be enabled in production/staging.")
            if self.smtp_host.strip() and self.smtp_use_tls.strip().lower() not in ("starttls", "ssl"):
                raise RuntimeError(
                    "FATAL: SMTP_USE_TLS must be 'starttls' or 'ssl' in production/staging; plaintext SMTP is forbidden."
                )


@lru_cache
def get_settings() -> Settings:
    return Settings()
