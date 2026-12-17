from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
DEFAULT_DATABASE_URL = "postgresql+psycopg://postgres:postgres@localhost:5432/pulsefit"

LOCAL_CORS_ORIGIN_REGEX = (
    r"^https?://("
    r"localhost|"
    r"127(?:\.\d{1,3}){3}|"
    r"10(?:\.\d{1,3}){3}|"
    r"192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[0-1])(?:\.\d{1,3}){2}"
    r"):\d+$"
)
LOCAL_CORS_ORIGINS = [
    "http://localhost:19006",
    "http://localhost:8081",
    "http://localhost:8082",
    "http://localhost:3000",
    "http://localhost:3001",
    "http://localhost:4174",
    "http://127.0.0.1:4174",
    "http://127.0.0.1:8081",
    "http://127.0.0.1:8082",
]
DEFAULT_TRUSTED_PROXIES = [
    "127.0.0.1",
    "::1",
    "localhost",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "fc00::/7",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=PROJECT_ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    app_name: str = "PulseFit Enterprise API"
    environment: str = "local"
    api_v1_prefix: str = "/api/v1"
    database_url: str = DEFAULT_DATABASE_URL
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=20, ge=0, le=200)
    db_pool_timeout_seconds: int = Field(default=30, ge=1, le=120)
    db_statement_timeout_ms: int = Field(default=15_000, ge=1_000, le=120_000)
    db_connect_timeout_seconds: int = Field(default=10, ge=1, le=60)
    redis_url: str = "redis://localhost:6379/0"

    jwt_secret_key: str = Field(default="change-this-in-production")
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    jwt_issuer: str = "pulsefit-api"
    jwt_audience: str = "pulsefit-clients"
    access_token_expire_minutes: int = Field(default=15, gt=0)
    refresh_token_expire_days: int = Field(default=30, gt=0)
    password_reset_token_expire_minutes: int = Field(default=30, ge=5, le=1440)
    email_verification_token_expire_hours: int = Field(default=24, ge=1, le=168)

    cors_origins: list[str] = LOCAL_CORS_ORIGINS.copy()
    cors_origin_regex: str | None = LOCAL_CORS_ORIGIN_REGEX
    rate_limit_per_minute: int = Field(default=120, gt=0)
    rate_limit_global_per_minute: int = Field(default=3000, gt=0)
    rate_limit_pre_auth_ip_per_minute: int = Field(default=600, gt=0)
    auth_rate_limit_per_minute: int = Field(default=10, gt=0)
    auth_login_ip_limit_per_minute: int = Field(default=300, gt=0)
    auth_login_account_limit_per_minute: int = Field(default=10, gt=0)
    auth_login_account_limit_per_window: int = Field(default=5, gt=0)
    auth_login_account_window_seconds: int = Field(default=300, gt=0)
    auth_login_failed_ip_limit_per_minute: int = Field(default=25, gt=0)
    auth_register_ip_limit_per_minute: int = Field(default=20, gt=0)
    auth_otp_account_limit_per_window: int = Field(default=5, gt=0)
    auth_otp_window_seconds: int = Field(default=300, gt=0)
    auth_step_up_limit_per_window: int = Field(default=5, gt=0)
    auth_step_up_window_seconds: int = Field(default=300, gt=0)
    auth_forgot_password_account_limit_per_window: int = Field(default=3, gt=0)
    auth_forgot_password_window_seconds: int = Field(default=900, gt=0)
    auth_forgot_password_ip_limit_per_window: int = Field(default=20, gt=0)
    invitation_validate_limit_per_minute: int = Field(default=30, gt=0)
    invitation_token_limit_per_minute: int = Field(default=10, gt=0)
    public_write_rate_limit_per_minute: int = Field(default=30, gt=0)
    reports_rate_limit_per_minute: int = Field(default=10, gt=0)
    rate_limit_abuse_strike_threshold: int = Field(default=25, gt=0)
    rate_limit_abuse_strike_window_seconds: int = Field(default=300, gt=0)
    rate_limit_abuse_block_seconds: int = Field(default=120, gt=0)
    rate_limit_redis_enabled: bool = True
    cache_redis_enabled: bool = True
    cache_attendance_policy_ttl_seconds: int = Field(default=300, ge=5, le=3600)
    cache_attendance_capabilities_ttl_seconds: int = Field(default=120, ge=5, le=3600)
    cache_dashboard_ttl_seconds: int = Field(default=60, ge=5, le=600)
    trusted_proxies: list[str] = Field(default_factory=lambda: DEFAULT_TRUSTED_PROXIES.copy())
    max_request_body_bytes: int = Field(default=1_048_576, ge=16_384, le=10_485_760)
    storage_provider: str = "s3"
    expo_push_access_token: str | None = None
    notification_retention_days: int = Field(default=0, ge=0)
    attendance_token_pepper: str | None = None
    attendance_nfc_aid: str = Field(default="F0504647594D41545401", pattern=r"^[0-9A-Fa-f]{10,32}$")
    attendance_nfc_challenge_ttl_seconds: int = Field(default=30, ge=15, le=60)
    attendance_qr_ttl_seconds: int = Field(default=45, ge=15, le=120)
    attendance_attempt_retention_days: int = Field(default=90, ge=7, le=3650)
    s3_bucket_name: str | None = None
    cloudinary_cloud_name: str | None = None
    turnstile_secret_key: str | None = None

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def assemble_trusted_proxies(cls, v: object) -> list[str]:
        if isinstance(v, str):
            v = v.strip()
            if v.startswith("[") and v.endswith("]"):
                try:
                    import json
                    parsed = json.loads(v)
                    if isinstance(parsed, list):
                        return [str(item).strip() for item in parsed if str(item).strip()]
                except Exception:
                    pass
            return [part.strip() for part in v.split(",") if part.strip()]
        if isinstance(v, (list, tuple, set)):
            return [str(item).strip() for item in v if str(item).strip()]
        return DEFAULT_TRUSTED_PROXIES.copy()

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        if self.environment.lower() in {"production", "prod"}:
            insecure_secrets = {"change-this-in-production", "replace-with-a-long-random-secret"}
            if self.jwt_secret_key in insecure_secrets or len(self.jwt_secret_key) < 32:
                raise ValueError("JWT_SECRET_KEY must be a unique value of at least 32 characters in production.")
            if self.database_url == DEFAULT_DATABASE_URL:
                raise ValueError("DATABASE_URL must be explicitly configured for production.")
            if self.cors_origin_regex == LOCAL_CORS_ORIGIN_REGEX:
                raise ValueError("CORS_ORIGIN_REGEX must be explicitly configured for production.")
            if not self.cors_origins or any(origin == "*" for origin in self.cors_origins):
                raise ValueError("CORS_ORIGINS must contain an explicit production allowlist.")
            if self.cors_origins == LOCAL_CORS_ORIGINS or any(
                origin.startswith(("http://localhost", "https://localhost", "http://127.0.0.1", "https://127.0.0.1"))
                for origin in self.cors_origins
            ):
                raise ValueError("CORS_ORIGINS must not use the development allowlist in production.")
            if any(p in {"*", "0.0.0.0/0", "::/0"} for p in self.trusted_proxies):
                raise ValueError("TRUSTED_PROXIES must not trust all IP addresses (* or 0.0.0.0/0) in production.")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
