"""Telegram Stars pricing. The public quote and invoice use the same rational rate."""
from decimal import Decimal
from fractions import Fraction
import logging
import re

from stores.pricing import Invalid

log = logging.getLogger(__name__)
DEFAULT = {"star_usdt": "0.013", "markup_pct": "5", "threshold_pct": "4",
           "rate_mode": "auto", "rub_per_star": "1.25"}


def settings(item):
    mode = item.get("rate_mode", "manual" if "rub_per_star" in item else "auto")
    if mode not in ("manual", "auto"):
        raise Invalid("Выберите режим расчёта Stars.")
    out = {"rate_mode": mode}
    for key, limit, title in (("star_usdt", 10, "USDT за звезду"), ("markup_pct", 100, "Наценка"),
                              ("threshold_pct", 100, "Порог изменения"), ("rub_per_star", 100000, "Ручной курс")):
        value = str(item.get(key, DEFAULT[key])).strip().replace(",", ".")
        if (not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,8})?", value) or Decimal(value) > limit
                or (key in ("star_usdt", "rub_per_star") and Decimal(value) <= 0)):
            raise Invalid(f"Проверьте поле «{title}». Максимум {limit}.")
        out[key] = value
    return out


def resolve(method, applied):
    params = settings(method)
    if params["rate_mode"] == "manual":
        rate = Fraction(params["rub_per_star"])
    elif applied is None:
        rate = Fraction(DEFAULT["rub_per_star"])
    else:
        rate = Fraction(params["star_usdt"]) * Fraction(applied) * 100 / (100 + Fraction(params["markup_pct"]))
    return dict(method, rub_per_star=format(Decimal(rate.numerator)/rate.denominator, "f"),
                rate_num=str(rate.numerator), rate_den=str(rate.denominator))


def amount(total, method):
    rate = (Fraction(int(method["rate_num"]), int(method["rate_den"])) if "rate_num" in method
            else Fraction(str(method["rub_per_star"])))
    if rate <= 0:
        raise Invalid("Проверьте цену Stars.")
    units = Fraction(str(total)) / rate
    return max(1, -(-units.numerator // units.denominator))


def changed(old, new, threshold):
    return old is None or abs(new - old) * 100 > old * Decimal(str(threshold))


async def status(c):
    row = await c.fetchrow("SELECT latest,applied,quoted_at,applied_at,failed_at FROM telegram_star_rates WHERE id=1",timeout=3)
    return {k:str(v) if isinstance(v,Decimal) else v for k,v in row.items()}


async def refresh(pool):
    from core import rapira
    # Redis caches the feed, PostgreSQL keeps the last good quote across restarts.
    try:
        quote = Decimal(str(await rapira.get_usdt_rub_rate()))
        if not quote.is_finite() or not (10 <= quote <= 1000):
            raise ValueError("Invalid USDT/RUB")
    except Exception as exc:
        await pool.execute("UPDATE telegram_star_rates SET failed_at=now() WHERE id=1", timeout=3)
        log.warning("Rapira unavailable, retaining applied quote (%s)", type(exc).__name__)
        return False
    async with pool.acquire(timeout=4) as c, c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='5s'")
        old = await c.fetchval("SELECT applied FROM telegram_star_rates WHERE id=1 FOR UPDATE")
        threshold = await c.fetchval("""SELECT settings->>'threshold_pct' FROM payment_methods
             WHERE settings->>'provider'='stars' AND (settings->>'enabled')::boolean ORDER BY position LIMIT 1""")
        update = changed(old,quote,threshold or DEFAULT["threshold_pct"])
        await c.execute("""UPDATE telegram_star_rates SET latest=$1,quoted_at=now(),failed_at=NULL,
          applied=CASE WHEN $2 THEN $1 ELSE applied END,
          applied_at=CASE WHEN $2 THEN now() ELSE applied_at END WHERE id=1""",quote,update)
        if update:
            from stores.subscriptions import audit
            await audit(c,"arq","stars.rate","rapira",{"previous":str(old) if old else None,"applied":str(quote)})
    return update
