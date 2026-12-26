"""Runtime configuration loaded from environment variables (D13)."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = PROJECT_ROOT / "sql" / "schema.sql"
DEFAULT_CACHE_DIR = PROJECT_ROOT / ".cache"
_DEFAULT_SECRET = secrets.token_hex(32)


@dataclass(frozen=True)
class Settings:
    database_url: str
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    daily_send_cap: int = 20
    demo_mode: bool = False
    timezone: str = "Asia/Jakarta"
    cache_dir: Path = DEFAULT_CACHE_DIR
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "testserver")
    secret_key: str = _DEFAULT_SECRET
    enforce_csrf: bool = True
    places_api_key: str = ""
    places_daily_quota: int = 30
    wa_phone_number_id: str = ""
    wa_access_token: str = ""
    auth_required: bool = False
    admin_username: str = "admin"
    admin_password_hash: str = ""
    gmail_from_address: str = ""
    gmail_token_path: Path = PROJECT_ROOT / "secrets" / "token.json"

    @classmethod
    def from_env(cls) -> Settings:
        database_url = os.environ.get(
            "DATABASE_URL",
            "postgresql://jajaki:jajaki@127.0.0.1:5432/jajaki",
        )
        app_host = os.environ.get("APP_HOST", "127.0.0.1")
        app_port = int(os.environ.get("APP_PORT", "8000"))
        daily_send_cap = int(os.environ.get("DAILY_SEND_CAP", "20"))
        demo_mode = os.environ.get("DEMO_MODE", "0").strip() in {"1", "true", "True"}
        cache_dir = Path(os.environ.get("CACHE_DIR", str(DEFAULT_CACHE_DIR)))
        raw_hosts = os.environ.get("ALLOWED_HOSTS", "127.0.0.1,localhost")
        allowed_hosts = tuple(h.strip().lower() for h in raw_hosts.split(",") if h.strip())
        secret_key = os.environ.get("SECRET_KEY", _DEFAULT_SECRET)
        places_api_key = os.environ.get("GOOGLE_PLACES_API_KEY", "").strip()
        places_daily_quota = int(os.environ.get("PLACES_DAILY_QUOTA", "30"))
        wa_phone_number_id = os.environ.get("WA_PHONE_NUMBER_ID", "").strip()
        wa_access_token = os.environ.get("WA_ACCESS_TOKEN", "").strip()
        auth_required = os.environ.get("AUTH_REQUIRED", "0").strip() in {"1", "true", "True"}
        admin_username = os.environ.get("ADMIN_USERNAME", "admin").strip()
        admin_password_hash = os.environ.get("ADMIN_PASSWORD_HASH", "").strip()
        gmail_from_address = os.environ.get("GMAIL_FROM_ADDRESS", "").strip()
        gmail_token_path = Path(
            os.environ.get("GMAIL_TOKEN_PATH", str(PROJECT_ROOT / "secrets" / "token.json"))
        )
        return cls(
            database_url=database_url,
            app_host=app_host,
            app_port=app_port,
            daily_send_cap=daily_send_cap,
            demo_mode=demo_mode,
            cache_dir=cache_dir,
            allowed_hosts=allowed_hosts,
            secret_key=secret_key,
            places_api_key=places_api_key,
            places_daily_quota=places_daily_quota,
            wa_phone_number_id=wa_phone_number_id,
            wa_access_token=wa_access_token,
            auth_required=auth_required,
            admin_username=admin_username,
            admin_password_hash=admin_password_hash,
            gmail_from_address=gmail_from_address,
            gmail_token_path=gmail_token_path,
        )
