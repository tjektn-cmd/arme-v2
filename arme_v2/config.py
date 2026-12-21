"""Environment and optional AWS SSM / Secrets Manager configuration loader."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from .logging_utils import get_logger

log = get_logger("arme_v2.config")

SUPPORTED_LLM_PROVIDERS = ("gemini", "openai", "xai", "openrouter", "anthropic")
DEFAULT_LLM_MODELS = {
    "gemini": "gemini-3.5-flash-lite",
    "openai": "gpt-4o-mini",
    "xai": "grok-3-mini",
    "openrouter": "google/gemini-2.5-flash",
    "anthropic": "claude-3-5-haiku-latest",
}


def normalize_llm_provider(provider: str) -> str:
    key = (provider or "gemini").strip().lower()
    return key if key in SUPPORTED_LLM_PROVIDERS else "gemini"


def resolve_llm_model(provider: str, model: str) -> str:
    cleaned = (model or "").strip()
    if cleaned:
        return cleaned
    return DEFAULT_LLM_MODELS[normalize_llm_provider(provider)]


def _load_aws_secrets(region: str, ssm_prefix: str, secret_name: str) -> dict[str, str]:
    """Optionally load secrets from AWS SSM Parameter Store or Secrets Manager.

    Gracefully returns {} if boto3 is not installed or no AWS source is configured.
    """
    if not ssm_prefix and not secret_name:
        return {}
    try:
        import boto3  # type: ignore
    except ImportError:
        log.warning("boto3 not installed; skipping AWS secret loader")
        return {}

    loaded: dict[str, str] = {}
    if ssm_prefix:
        try:
            ssm = boto3.client("ssm", region_name=region)
            paginator = ssm.get_paginator("get_parameters_by_path")
            for page in paginator.paginate(Path=ssm_prefix, Recursive=True, WithDecryption=True):
                for param in page.get("Parameters", []):
                    key = param["Name"].rstrip("/").split("/")[-1].upper()
                    loaded[key] = param["Value"]
            log.info("Loaded parameters from AWS SSM", extra={"extra_fields": {"count": len(loaded)}})
        except Exception as exc:
            log.warning("AWS SSM load failed; falling back to env vars", extra={"extra_fields": {"error": str(exc)}})

    if secret_name:
        try:
            sm = boto3.client("secretsmanager", region_name=region)
            resp = sm.get_secret_value(SecretId=secret_name)
            secret_str = resp.get("SecretString", "")
            if secret_str:
                parsed: dict[str, Any] = json.loads(secret_str)
                for k, v in parsed.items():
                    if isinstance(v, (str, int, float)):
                        loaded[k.upper()] = str(v)
            log.info("Loaded secret bundle from AWS Secrets Manager")
        except Exception as exc:
            log.warning(
                "AWS Secrets Manager load failed; falling back to env vars",
                extra={"extra_fields": {"error": str(exc)}},
            )
    return loaded


@dataclass
class Settings:
    host: str = "0.0.0.0"
    port: int = 8080
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    db_path: Path = field(default_factory=lambda: Path("./data/arme_v2.db"))
    log_level: str = "INFO"

    api_token: str = ""
    token_auto_generated: bool = False

    disk_max_percent: float = 85.0
    daily_spend_cap_usd: float = 25.0
    watchdog_interval_seconds: int = 300
    enable_scheduler: bool = True

    aws_region: str = "us-west-2"
    aws_ssm_prefix: str = ""
    aws_secret_name: str = ""

    payment_provider: str = "dry_run"
    nowpayments_api_key: str = ""
    nowpayments_ipn_secret: str = ""
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    public_base_url: str = "http://127.0.0.1:8080"

    google_places_api_key: str = ""

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_pass: str = ""
    smtp_from: str = ""

    outreach_physical_address: str = ""
    backup_keep: int = 7

    llm_provider: str = "gemini"
    llm_api_key: str = ""
    llm_model: str = ""
    llm_base_url: str = ""
    llm_timeout_seconds: float = 45.0

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_dry_run: bool = True

    postiz_api_key: str = ""
    postiz_base_url: str = "https://api.postiz.com"
    postiz_dry_run: bool = True
    postiz_default_integration_id: str = ""
    postiz_pinterest_board_id: str = ""
    postiz_default_platform: str = "pinterest"

    redis_url: str = ""
    cache_max_items: int = 256
    cache_ttl_seconds: float = 60.0

    queue_concurrency: int = 1
    queue_depth_alert_threshold: int = 25
    queue_poll_interval_seconds: int = 2
    link_health_timeout_seconds: float = 5.0

    @property
    def storefronts_dir(self) -> Path:
        return self.data_dir / "storefronts"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_api_key)

    @property
    def resolved_llm_provider(self) -> str:
        return normalize_llm_provider(self.llm_provider)

    @property
    def resolved_llm_model(self) -> str:
        return resolve_llm_model(self.llm_provider, self.llm_model)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.storefronts_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "media").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "media" / "pins").mkdir(parents=True, exist_ok=True)

    def public_summary(self) -> dict[str, Any]:
        """Safe configuration view with zero raw secret values."""
        return {
            "host": self.host,
            "port": self.port,
            "data_dir": str(self.data_dir),
            "db_path": str(self.db_path),
            "aws_region": self.aws_region,
            "aws_ssm_enabled": bool(self.aws_ssm_prefix),
            "aws_secrets_manager_enabled": bool(self.aws_secret_name),
            "token_auto_generated": self.token_auto_generated,
            "disk_max_percent": self.disk_max_percent,
            "daily_spend_cap_usd": self.daily_spend_cap_usd,
            "payment_provider": self.payment_provider,
            "nowpayments_configured": bool(self.nowpayments_api_key),
            "nowpayments_ipn_configured": bool(self.nowpayments_ipn_secret),
            "stripe_configured": bool(self.stripe_secret_key),
            "stripe_webhook_configured": bool(self.stripe_webhook_secret),
            "public_base_url": self.public_base_url,
            "google_places_configured": bool(self.google_places_api_key),
            "smtp_configured": bool(self.smtp_host and self.smtp_user and self.smtp_pass),
            "outreach_physical_address_configured": bool(self.outreach_physical_address),
            "backup_keep": self.backup_keep,
            "llm_configured": self.llm_configured,
            "llm_provider": self.resolved_llm_provider,
            "llm_model": self.resolved_llm_model,
            "telegram_configured": bool(self.telegram_bot_token and self.telegram_chat_id),
            "telegram_dry_run": self.telegram_dry_run,
            "postiz_configured": bool(self.postiz_api_key),
            "postiz_dry_run": self.postiz_dry_run,
            "postiz_base_url_configured": bool(self.postiz_base_url),
            "postiz_default_platform": self.postiz_default_platform or "pinterest",
            "postiz_default_integration_configured": bool(self.postiz_default_integration_id),
            "postiz_pinterest_board_configured": bool(self.postiz_pinterest_board_id),
            "redis_configured": bool(self.redis_url),
            "queue_concurrency": self.queue_concurrency,
            "queue_depth_alert_threshold": self.queue_depth_alert_threshold,
        }

    def to_public_dict(self) -> dict[str, Any]:
        """Alias for public_summary(); never includes secret values."""
        return self.public_summary()


def _parse_timeout(raw: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 45.0
    return value if value > 0 else 45.0


def load_settings(env_file: str | None = None) -> Settings:
    load_dotenv(dotenv_path=env_file, override=False)

    aws_region = os.getenv("ARME_AWS_REGION", "us-west-2")
    aws_ssm_prefix = os.getenv("ARME_AWS_SSM_PREFIX", "")
    aws_secret_name = os.getenv("ARME_AWS_SECRET_NAME", "")
    aws_values = _load_aws_secrets(aws_region, aws_ssm_prefix, aws_secret_name)

    def get(key: str, default: str = "") -> str:
        val = os.getenv(key)
        if val is not None and val != "":
            return val
        return aws_values.get(key, default)

    data_dir = Path(get("ARME_DATA_DIR", "./data")).resolve()
    db_path_raw = get("ARME_DB_PATH", "")
    db_path = Path(db_path_raw).resolve() if db_path_raw else (data_dir / "arme_v2.db")

    api_token = get("ARME_API_TOKEN", "")
    auto_gen = False
    if not api_token:
        api_token = secrets.token_urlsafe(32)
        auto_gen = True

    settings = Settings(
        host=get("ARME_HOST", "0.0.0.0"),
        port=int(get("ARME_PORT", "8080")),
        data_dir=data_dir,
        db_path=db_path,
        log_level=get("ARME_LOG_LEVEL", "INFO"),
        api_token=api_token,
        token_auto_generated=auto_gen,
        disk_max_percent=float(get("ARME_DISK_MAX_PERCENT", "85")),
        daily_spend_cap_usd=float(get("ARME_DAILY_SPEND_CAP_USD", "25.0")),
        watchdog_interval_seconds=int(get("ARME_WATCHDOG_INTERVAL_SECONDS", "300")),
        enable_scheduler=get("ARME_ENABLE_SCHEDULER", "true").lower() in ("1", "true", "yes"),
        aws_region=aws_region,
        aws_ssm_prefix=aws_ssm_prefix,
        aws_secret_name=aws_secret_name,
        payment_provider=get("ARME_PAYMENT_PROVIDER", "dry_run").lower(),
        nowpayments_api_key=get("NOWPAYMENTS_API_KEY", ""),
        nowpayments_ipn_secret=get("NOWPAYMENTS_IPN_SECRET", ""),
        stripe_secret_key=get("STRIPE_SECRET_KEY", ""),
        stripe_webhook_secret=get("STRIPE_WEBHOOK_SECRET", ""),
        public_base_url=get("ARME_PUBLIC_BASE_URL", "http://127.0.0.1:8080").rstrip("/"),
        google_places_api_key=get("GOOGLE_PLACES_API_KEY", ""),
        smtp_host=get("SMTP_HOST", ""),
        smtp_port=int(get("SMTP_PORT", "587")),
        smtp_user=get("SMTP_USER", ""),
        smtp_pass=get("SMTP_PASS", ""),
        smtp_from=get("SMTP_FROM", get("SMTP_USER", "")),
        outreach_physical_address=get("ARME_OUTREACH_PHYSICAL_ADDRESS", ""),
        backup_keep=max(1, int(get("ARME_BACKUP_KEEP", "7"))),
        llm_provider=normalize_llm_provider(get("ARME_LLM_PROVIDER", "gemini")),
        llm_api_key=get("ARME_LLM_API_KEY", ""),
        llm_model=get("ARME_LLM_MODEL", ""),
        llm_base_url=get("ARME_LLM_BASE_URL", ""),
        llm_timeout_seconds=_parse_timeout(get("ARME_LLM_TIMEOUT_SECONDS", "45")),
        telegram_bot_token=get("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=get("TELEGRAM_CHAT_ID", ""),
        telegram_dry_run=get("ARME_TELEGRAM_DRY_RUN", "true").lower() in ("1", "true", "yes"),
        postiz_api_key=get("POSTIZ_API_KEY", ""),
        postiz_base_url=get("POSTIZ_BASE_URL", "https://api.postiz.com").rstrip("/"),
        postiz_dry_run=get("ARME_POSTIZ_DRY_RUN", "true").lower() in ("1", "true", "yes"),
        postiz_default_integration_id=get("POSTIZ_DEFAULT_INTEGRATION_ID", "").strip(),
        postiz_pinterest_board_id=get("POSTIZ_PINTEREST_BOARD_ID", "").strip(),
        postiz_default_platform=(get("POSTIZ_DEFAULT_PLATFORM", "pinterest").strip().lower() or "pinterest"),
        redis_url=get("REDIS_URL", ""),
        cache_max_items=max(8, int(get("ARME_CACHE_MAX_ITEMS", "256"))),
        cache_ttl_seconds=float(get("ARME_CACHE_TTL_SECONDS", "60")),
        queue_concurrency=max(1, int(get("ARME_QUEUE_CONCURRENCY", "1"))),
        queue_depth_alert_threshold=max(1, int(get("ARME_QUEUE_DEPTH_ALERT_THRESHOLD", "25"))),
        queue_poll_interval_seconds=max(1, int(get("ARME_QUEUE_POLL_INTERVAL_SECONDS", "2"))),
        link_health_timeout_seconds=float(get("ARME_LINK_HEALTH_TIMEOUT_SECONDS", "5")),
    )
    settings.ensure_dirs()
    return settings
