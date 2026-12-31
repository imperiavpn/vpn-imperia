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
        return user["id"], expected, fields.get("start_param", ""), user
    except (ValueError, KeyError, TypeError, RecursionError):
        raise Invalid("Откройте кабинет заново через Telegram.") from None


def names(profile):
    """Only Bot API updates or the signed initData user may be supplied."""
    def clean(key):
        value=profile.get(key)
        return (" ".join(value.split())[:255] or None) if isinstance(value,str) else None
    username=clean("username")
    first,last=clean("first_name"),clean("last_name")
    return username,first,last," ".join(x for x in (first,last) if x)[:255] or None


async def identity(c, telegram_id, start="", *, profile=None):
    """Caller owns the transaction. Use the same lock as site OTP completion."""
    await c.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,62))", str(telegram_id))
    if profile is not None and profile.get("id") != telegram_id:
        raise Invalid("Профиль Telegram не соответствует сеансу.")
    fields=names(profile or {})
    row = await c.fetchrow("""SELECT user_id,is_deleted,merged_into_user_id,username,first_name,last_name,full_name
                               FROM users WHERE tg_id=$1 FOR UPDATE""", telegram_id)
    if row:
        if row["is_deleted"] or row["merged_into_user_id"]:
            raise Invalid("Аккаунт недоступен. Обратитесь в поддержку.")
        if profile and profile.get("first_name") and tuple(row[k] for k in ("username","first_name","last_name","full_name"))!=fields:
            await c.execute("""UPDATE users SET username=$2,first_name=$3,last_name=$4,full_name=$5
                                  WHERE user_id=$1""",row["user_id"],*fields)
        return row["user_id"]
    uid = await users.allocate_user_id(c)
    await c.execute("""INSERT INTO users(user_id,user_short,tg_id,username,first_name,last_name,full_name)
                       VALUES($1,$2,$3,$4,$5,$6,$7)""",uid,users.derive_user_short(uid),telegram_id,*fields)
    await users.remember_identity(c, uid, "tg", telegram_id)
    if start.startswith("ref_"):
        ref = start[4:][:32].upper()
        inviter = await c.fetchval("SELECT user_id FROM users WHERE user_short=$1 AND NOT is_deleted AND merged_into_user_id IS NULL",ref)
        if inviter and inviter != uid:
            await users.attribute_referral(c, uid, inviter)
    return uid
