"""VPN Imperia Telegram Mini App identity. No bot token or outbound API calls."""
from base64 import b64decode
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from urllib.parse import parse_qsl

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core import imperia

FULL = "full"
READ_ONLY = "read_only"
# https://core.telegram.org/bots/webapps#validating-data-for-third-party-use
# The new test bot uses Telegram's regular network, not the Telegram sandbox.
TELEGRAM_KEY = Ed25519PublicKey.from_public_bytes(bytes.fromhex(
    "e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d"
))


@dataclass(frozen=True)
class Principal:
    telegram_id: int | None  # None only for a verified password session.
    role: str


def telegram_id(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", value) or int(value) >= 2**52:
        raise ValueError("Invalid Telegram ID")
    return int(value)


def admin_bot_id() -> int | None:
    path = imperia.HOME / "admin_bot_id"
    if not path.is_file() or path.resolve() != path:
        return None
    return telegram_id(path.read_text(encoding="ascii").strip())


def verify_launch(raw: str, bot_id: int, now: int) -> tuple[int, bytes]:
    """Return a verified user and a replay key independent of query ordering and hash."""
    if not isinstance(raw, str) or not 1 <= len(raw) <= 16384:
        raise ValueError("Invalid launch")
    pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=40)
    data = dict(pairs)
    if len(data) != len(pairs) or any(
        not re.fullmatch("[a-zA-Z0-9_]+", k) or "\n" in v or "\r" in v for k, v in pairs
    ):
        raise ValueError("Ambiguous launch")
    signature = data.pop("signature", "")
    data.pop("hash", None)
    if not re.fullmatch(r"[A-Za-z0-9_-]{86}(?:==)?", signature):
        raise ValueError("Missing signature")
    check = "\n".join([f"{bot_id}:WebAppData", *(f"{k}={data[k]}" for k in sorted(data))]).encode()
    try:
        TELEGRAM_KEY.verify(b64decode(signature.rstrip("=") + "==", altchars=b"-_", validate=True), check)
    except InvalidSignature as exc:
        raise ValueError("Invalid signature") from exc
    date = data.get("auth_date", "")
    if not re.fullmatch("[0-9]{1,12}", date) or not 0 <= now - int(date) <= 300:
        raise ValueError("Expired launch")
    user = json.loads(data.get("user", "null"))
    if not isinstance(user, dict) or type(user.get("id")) is not int or user.get("is_bot", False) is not False:
        raise ValueError("Missing user")
    return telegram_id(str(user["id"])), sha256(check).digest()
