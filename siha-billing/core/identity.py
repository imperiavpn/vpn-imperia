"""Short-lived ownership proofs. No client-supplied Telegram IDs or plaintext codes in Redis."""
import hmac
import re
import secrets

from core import config, mail, redis_store

EMAIL_TTL = 900
TELEGRAM_TTL = 300
# The check, attempt budget and single-use deletion must be atomic across workers.
_CHECK = """
local value = redis.call('GET', KEYS[1])
if not value then return 0 end
if string.sub(value, 2) == ARGV[1] then
    redis.call('DEL', KEYS[1])
    return 1
end
local left = tonumber(string.sub(value, 1, 1)) - 1
if left <= 0 then
    redis.call('DEL', KEYS[1])
else
    redis.call('SET', KEYS[1], left .. string.sub(value, 2), 'KEEPTTL')
end
return 0
"""


def address(value: str) -> str:
    email = value.strip().lower()
    local, _, domain = email.partition("@")
    labels = domain.split(".")
    if (len(email) > 254 or not re.fullmatch(r"[a-z0-9_+.%'-]{1,64}", local)
            or local.startswith(".") or local.endswith(".") or ".." in local
            or len(labels) < 2 or not labels[-1].isalpha()
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in labels)):
        raise ValueError("Invalid address")
    return email


def digest(*values: str) -> str:
    return hmac.digest(config.SESSION_SECRET.encode(), "\0".join(values).encode(), "sha256").hex()


async def send_code(email: str, session: str) -> str:
    challenge = secrets.token_hex(16)
    code = f"{secrets.randbelow(100_000_000):08}"
    key = "imperia:email:" + digest(email, session)
    proof = "5" + digest(challenge, code)
    await redis_store.setex(key, proof, EMAIL_TTL)
    try:
        await mail.send_verification_code(email, code)
    except (mail.MailError, OSError, TimeoutError):
        await redis_store.delete(key)
        raise mail.MailError from None
    return challenge


async def verify_code(email: str, session: str, challenge: str, code: str) -> bool:
    redis = await redis_store.get_redis()
    return bool(await redis.eval(_CHECK, 1, "imperia:email:" + digest(email, session), digest(challenge, code)))


async def site_code(uid: int, intent: str) -> str:
    code = secrets.token_urlsafe(16)
    epoch = await redis_store.get(f"sess:epoch:{uid}") or "0"
    await redis_store.setex("imperia:tg:" + digest(intent, code), f"{uid}:{epoch}", TELEGRAM_TTL)
    return code


async def redeem(code: str, intent: str) -> int | None:
    value = await redis_store.getdel("imperia:tg:" + digest(intent, code))
    if value:
        uid, epoch = value.split(":")
        if epoch == (await redis_store.get(f"sess:epoch:{uid}") or "0"):
            return int(uid)
    return None
