"""Private chat navigation. No raw messages or per-user phrase histories are persisted."""
import logging
import re
import unicodedata
from typing import Literal, get_args

from stores import subscriptions


Action = Literal["home","offers","connect","support","cabinet","draw"]
ACTIONS = dict(zip(get_args(Action),(
    "Главное меню","Купить / Продлить","Подключить VPN","Поддержка","Открыть кабинет","Розыгрыш"
),strict=True))
SEEDS = {
    "home": ("меню","главное меню","старт"),
    "offers": ("купить","оплатить","продлить","тариф","тарифы","подписка"),
    "connect": ("подключить","ключ","ссылка","настроить"),
    "support": ("поддержка","помощь","оператор"),
}
MAX_LOG = 2000
WRITES_PER_MINUTE = 10
PAGE = 25
URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|(?:https?|tg|mailto|data|javascript):|www\.|"
                 r"(?<!\w)(?:[\w-]+\.)+(?:[^\W\d_]{2,}|xn--[\w-]+)\b|(?:\d+\.){3}\d+|//[\w-])",re.I)


def normalize(raw):
    if not isinstance(raw,str) or len(raw)>64 or len(raw.splitlines(keepends=True))>1:
        return None
    if any(ch in raw for ch in "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
        return None
    clean="".join(ch for ch in raw.replace("\t"," ") if not unicodedata.category(ch).startswith("C"))
    phrase=" ".join(clean.split()).lower()
    if len(phrase)>64 or not any(ch.isalnum() for ch in phrase) or URL.search(phrase):
        return None
    return phrase


async def note_message(db,tg_id,message_id):
    """Late deliveries must never move the high-water mark backwards."""
    if type(message_id) is int and message_id>0:
        await db.execute("""UPDATE telegram_chats SET last_other_id=$2
            WHERE tg_id=$1 AND last_other_id<$2""",tg_id,message_id,timeout=3)


async def track_delivery(tg_id,mid,pool=None):
    """Tracking errors after a successful send must not cause another send."""
    if type(mid) is not int or mid<=0 or tg_id<=0:
        return
    try:
        if pool is None:
            from core import db
            pool=await db.get_pool()
        await note_message(pool,tg_id,mid)
    except Exception as exc:
        logging.getLogger(__name__).warning("Could not record Telegram message position: %s",type(exc).__name__)


async def resolve(c,tg_id,raw,*,record=True):
    phrase=normalize(raw)
    if not phrase:
        return None
    async with c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='4s'")
        action=await c.fetchval("SELECT action FROM telegram_phrases WHERE phrase=$1",phrase)
        if action or not record:
            return action
        # The bounded array contains only timestamps. The row lock also protects multiple bot processes.
        if not await c.fetchval("""
          WITH locked AS MATERIALIZED (
            SELECT phrase_ticks FROM telegram_chats WHERE tg_id=$1 FOR UPDATE
          ), recent AS (
            SELECT ARRAY(SELECT t FROM unnest(phrase_ticks) AS t
                         WHERE t>statement_timestamp()-interval '1 minute') AS ticks FROM locked
          )
          UPDATE telegram_chats SET phrase_ticks=array_append(recent.ticks,statement_timestamp())
          FROM recent WHERE tg_id=$1 AND cardinality(recent.ticks)<$2 RETURNING true
        """,tg_id,WRITES_PER_MINUTE):
            return None
        # Hot phrases update a single row. Only new keys need a short global capacity lock.
        if await c.fetchval("""UPDATE telegram_phrases SET hits=hits+1,last_seen=clock_timestamp()
                     WHERE phrase=$1 AND action IS NULL RETURNING true""",phrase):
            return None
        await c.execute("SELECT pg_advisory_xact_lock(640066)")
        existing=await c.fetchrow("SELECT action FROM telegram_phrases WHERE phrase=$1 FOR UPDATE",phrase)
        if existing and existing["action"]:
            return existing["action"]
        if not existing and await c.fetchval(
                "SELECT count(*) FROM telegram_phrases WHERE action IS NULL")>=MAX_LOG:
            await c.execute("""DELETE FROM telegram_phrases WHERE id=(
                SELECT id FROM telegram_phrases WHERE action IS NULL
                ORDER BY hits,last_seen,id LIMIT 1 FOR UPDATE)""")
        await c.execute("""INSERT INTO telegram_phrases(phrase,hits,last_seen) VALUES($1,1,clock_timestamp())
            ON CONFLICT (phrase) DO UPDATE SET hits=telegram_phrases.hits+1,last_seen=clock_timestamp()
            WHERE telegram_phrases.action IS NULL""",phrase)
    return None


async def listing(c,section,page):
    if section not in ("unknown","rules") or page<1:
        raise ValueError("Раздел не найден.")
    unknown=section=="unknown"
    async with c.transaction(isolation="repeatable_read",readonly=True):
        total=await c.fetchval("SELECT count(*) FROM telegram_phrases WHERE (action IS NULL)=$1",unknown,timeout=3)
        pages=max(1,(total+PAGE-1)//PAGE)
        page=min(page,pages)
        if unknown:
            rows=await c.fetch("""SELECT id,phrase,hits AS count,last_seen FROM telegram_phrases
                WHERE action IS NULL ORDER BY hits DESC,last_seen DESC,id DESC LIMIT $1 OFFSET $2""",
                PAGE,(page-1)*PAGE,timeout=3)
        else:
            rows=await c.fetch("""SELECT id,phrase,action FROM telegram_phrases
                WHERE action IS NOT NULL ORDER BY phrase,id LIMIT $1 OFFSET $2""",PAGE,(page-1)*PAGE,timeout=3)
    return dict(total=total,page=page,pages=pages,items=[dict(r) for r in rows],actions=ACTIONS)


async def change(c,actor,op,*,row_id=None,expected=None,action=None,phrase=None):
    if op not in ("add","assign","delete") or (action is not None and action not in ACTIONS):
        raise ValueError("Неизвестная команда.")
    if (op=="delete")!=(action is None) or (expected is not None and expected not in ACTIONS):
        raise ValueError("Проверьте выбранное действие.")
    async with c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='4s'")
        await c.execute("SELECT pg_advisory_xact_lock(640066)")
        if op=="add":
            key=normalize(phrase)
            if not key or key.startswith("/"):
                raise ValueError("Введите фразу до 64 символов без ссылок, команд и переноса строки.")
            if await c.fetchval("SELECT 1 FROM promo_codes WHERE code=$1",key.upper()):
                raise ValueError("Промокод нельзя назначить командой.")
            changed=await c.fetchval("""INSERT INTO telegram_phrases(phrase,action) VALUES($1,$2)
                ON CONFLICT(phrase) DO UPDATE SET action=excluded.action,hits=0,last_seen=NULL
                WHERE telegram_phrases.action IS NULL RETURNING id""",key,action)
        elif op=="assign":
            changed=await c.fetchval("""UPDATE telegram_phrases SET action=$2,hits=0,last_seen=NULL
                WHERE id=$1 AND action IS NOT DISTINCT FROM $3 RETURNING id""",row_id,action,expected)
        else:
            changed=await c.fetchval("""DELETE FROM telegram_phrases
                WHERE id=$1 AND action IS NOT DISTINCT FROM $2 RETURNING id""",row_id,expected)
        if not changed:
            raise ValueError("Правило уже существует или запись изменилась. Обновите список.")
        await subscriptions.audit(c,actor,"bot.phrases."+op,str(changed),dict(before=expected,after=action))
