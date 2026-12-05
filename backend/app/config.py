import base64
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
IST = ZoneInfo("Asia/Kolkata")


def today_ist():
    return datetime.now(IST).date()


def is_publishable(key):
    if key.startswith("sb_publishable_"):
        return True
    try:
        encoded = key.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        return payload.get("role") == "anon"
    except (IndexError, ValueError, AttributeError):
        return False


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    port: int
    from_email: str
    username: str = ""
    password: str = field(default="", repr=False)

    @classmethod
    def load(cls):
        host = os.getenv("SMTP_HOST", "").strip()
        sender = os.getenv("SMTP_FROM_EMAIL", "").strip()
        username = os.getenv("SMTP_USERNAME", "")
        password = os.getenv("SMTP_PASSWORD", "")
        if not host or not sender or bool(username) != bool(password):
            return None
        try:
            port = int(os.getenv("SMTP_PORT", "") or "587")
        except ValueError:
            return None
        if not 1 <= port <= 65535:
            return None
        return cls(host, port, sender, username, password)


@dataclass(frozen=True)
class Settings:
    supabase_url: str
    public_key: str
    service_key: str
    master_key: str
    cors_origins: tuple[str, ...]
    smtp: SmtpSettings | None = None

    @classmethod
    def load(cls):
        load_dotenv(ROOT / ".env")
        return cls(
            os.getenv("SUPABASE_URL", "").rstrip("/"),
            os.getenv("SUPABASE_PUBLIC_KEY", ""),
            os.getenv("SUPABASE_SERVICE_KEY", ""),
            os.getenv("MASTER_KEK_HEX", ""),
            tuple(origin.strip() for origin in os.getenv("CORS_ORIGINS", "").split(",") if origin.strip()),
            SmtpSettings.load(),
        )
