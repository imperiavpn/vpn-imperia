"""Telegram private chats and signed WebApp launches share one identity."""
import hmac
import json
import re
import time
from urllib.parse import parse_qsl

from stores import users_store as users
from stores.pricing import Invalid

MAX_AGE = 300


def validate(raw, bot_token):
    # Never trust initDataUnsafe or a user id sent separately by the webview.
    try:
        if not bot_token or not isinstance(raw, str) or not 1 <= len(raw) <= 8192:
            raise ValueError
        items = parse_qsl(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=40, errors="strict")
        fields = dict(items)
        if len(items) != len(fields) or any(not re.fullmatch("[a-zA-Z0-9_]+", k) for k in fields):
            raise ValueError
        if any("\n" in v or "\r" in v for v in fields.values()):
            raise ValueError
        supplied = fields.pop("hash")
        check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        key = hmac.digest(b"WebAppData", bot_token.encode(), "sha256")
        expected = hmac.digest(key, check.encode(), "sha256").hex()
        if not hmac.compare_digest(expected, supplied) or not -15 <= time.time()-int(fields["auth_date"]) <= MAX_AGE:
            raise ValueError
        user = json.loads(fields["user"])
        if type(user) is not dict or user.get("is_bot") or type(user.get("id")) is not int or not 0 < user["id"] < 2**53:
            raise ValueError
        return user["id"], expected, fields.get("start_param", "")
    except (ValueError, KeyError, TypeError, RecursionError):
        raise Invalid("Откройте кабинет заново через Telegram.") from None


async def identity(c, telegram_id, start=""):
    """Caller owns the transaction. Use the same lock as site OTP completion."""
    await c.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,62))", str(telegram_id))
    row = await c.fetchrow("SELECT user_id,is_deleted,merged_into_user_id FROM users WHERE tg_id=$1 FOR UPDATE", telegram_id)
    if row:
        if row["is_deleted"] or row["merged_into_user_id"]:
            raise Invalid("Аккаунт недоступен. Обратитесь в поддержку.")
        return row["user_id"]
    uid = await users.allocate_user_id(c)
    await c.execute("INSERT INTO users(user_id,user_short,tg_id) VALUES($1,$2,$3)",
                    uid, users.derive_user_short(uid), telegram_id)
    await users.remember_identity(c, uid, "tg", telegram_id)
    if start.startswith("ref_"):
        ref = start[4:][:32].upper()
        inviter = await c.fetchval("SELECT user_id FROM users WHERE user_short=$1 AND NOT is_deleted AND merged_into_user_id IS NULL",ref)
        if inviter and inviter != uid:
            await users.attribute_referral(c, uid, inviter)
    return uid
