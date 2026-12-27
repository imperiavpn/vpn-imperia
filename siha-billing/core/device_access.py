"""Policy for isolated VPN Imperia subscription devices."""
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import re

FORCE_AFTER = timedelta(hours=72)
COOLDOWN = timedelta(hours=1)
LIMIT_IP = 4
TOKEN = re.compile(r"[0-9a-f]{16}\.[A-Za-z0-9_-]{43}")
UNSUPPORTED = "Приложение не поддерживается"
FULL = "Лимит устройств исчерпан"
BLOCKED = "Устройство заблокировано"
REMOVED = "Устройство временно отключено"


@dataclass(frozen=True)
class Policy:
    ttl_hours: int = 24
    update_hours: int = 24

    def __post_init__(self):
        if any(type(v) is not int or not 1 <= v <= 72 for v in (self.ttl_hours, self.update_hours)):
            raise ValueError("Expected whole hours in the range 1–72")

    def due(self, rotated_at: datetime, at: datetime, *, requested: bool) -> bool:
        interval = timedelta(hours=self.ttl_hours) if requested else FORCE_AFTER
        return at >= rotated_at + interval


def sign_link(public_id: str, version, secret: str) -> str:
    payload = f"imperia/sub/v1/{public_id}/{version}".encode()
    mac = hmac.digest(secret.encode(), payload, "sha256")
    return public_id + "." + base64.urlsafe_b64encode(mac).decode().rstrip("=")


def hwid_hash(public_id: str, value: str | None) -> bytes | None:
    raw = (value or "").strip()
    if "," in raw or not re.fullmatch(r"[!-~]{1,256}", raw):
        return None
    return hashlib.sha256(f"{public_id}:{raw}".encode()).digest()


def client_email(access, number: int) -> str:
    return f"{access['short_id']}_{access['public_id']}_{number}"


def client_spec(access, number: int) -> dict:
    return {"email": client_email(access, number), "limitIp": LIMIT_IP}


def placeholder(title: str) -> list[dict]:
    return [{"remarks": title, "outbounds": [{"tag": "blocked", "protocol": "blackhole",
                                              "settings": {}}]}]
