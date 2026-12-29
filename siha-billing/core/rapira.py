"""Курс RUB↔USDT с биржи Rapira — для эпика «Партнёрка» (конвертация pending
реф-заработка партнёра в выводимый USDT + внутренний перевод USDT→RUB в ЛК).

Fail-soft: сеть/парс упали → отдаём последний кэш (Redis), иначе None (цикл
конвертации пропускается, деньги не теряются). Эндпоинт и символ конфигурируемы
(`RAPIRA_RATE_URL`/`RAPIRA_RATE_SYMBOL`) — формат биржи вне нашего контроля, парсер
устойчив к вариациям shape. Кэш в Redis на `RAPIRA_RATE_TTL_SEC` — не дёргаем API на
каждый показ вкладки (бюджет ×100k).

Чистые `rub_to_usdt` / `usdt_to_rub` тестируемы без сети.
"""
from __future__ import annotations

import logging
import math

from core import config

log = logging.getLogger(__name__)

_CACHE_KEY = "partner:rapira:usdt_rub"
# приемлемый коридор курса RUB за 1 USDT — защита от мусорного парса (0/огромное).
_RATE_MIN = 10.0
_RATE_MAX = 1000.0


def rub_to_usdt(rub: float, rate_rub_per_usdt: float) -> float:
    """RUB → USDT по курсу «сколько RUB за 1 USDT». Округление ВНИЗ до 6 знаков
    (USDT-точность) — не переплачиваем партнёру на дробях. rate<=0 / rub<=0 → 0.0."""
    if rate_rub_per_usdt <= 0 or rub <= 0:
        return 0.0
    return math.floor((rub / float(rate_rub_per_usdt)) * 1_000_000) / 1_000_000


def usdt_to_rub(usdt: float, rate_rub_per_usdt: float) -> float:
    """USDT → RUB по тому же курсу (внутренний перевод в ЛК без комиссии). Округление
    ВНИЗ до 2 знаков (рубли). rate<=0 / usdt<=0 → 0.0."""
    if rate_rub_per_usdt <= 0 or usdt <= 0:
        return 0.0
    return math.floor((usdt * float(rate_rub_per_usdt)) * 100) / 100


def _extract_rate(payload, symbol: str) -> float | None:
    """Достать курс USDT/RUB из ответа Rapira open-API. Ждём массив объектов с полем
    `symbol` и ценой (`close`/`last`/`bidPrice`…). Устойчиво к обёрткам {data:[...]}."""
    items = payload
    if isinstance(payload, dict):
        for k in ("data", "result", "rates", "items", "tickers"):
            if isinstance(payload.get(k), list):
                items = payload[k]
                break
    if not isinstance(items, list):
        return None
    want = symbol.replace("/", "").replace("_", "").replace("-", "").upper()
    for it in items:
        if not isinstance(it, dict):
            continue
        sym = str(it.get("symbol") or it.get("pair") or it.get("name") or "")
        if sym.replace("/", "").replace("_", "").replace("-", "").upper() != want:
            continue
        for key in ("close", "last", "lastPrice", "bidPrice", "bid", "price", "ask"):
            v = it.get(key)
            if v is None:
                continue
            try:
                r = float(v)
            except (TypeError, ValueError):
                continue
            if _RATE_MIN <= r <= _RATE_MAX:
                return r
    return None


async def get_usdt_rub_rate() -> float | None:
    """Курс RUB за 1 USDT: сперва Redis-кэш (свежий), иначе тянем с Rapira и кэшируем на
    `RAPIRA_RATE_TTL_SEC`. При сетевой/парс-ошибке — None (caller решает: пропустить
    конвертацию / показать «курс недоступен»)."""
    from core import redis_store
    r = None
    try:
        r = await redis_store.get_redis()
        cached = await r.get(_CACHE_KEY)
        if cached is not None:
            return float(cached)
    except Exception as e:  # noqa: BLE001 — кэш опционален
        log.debug("rapira: redis get fail: %s", e)

    url = config.RAPIRA_RATE_URL
    if not url:
        return None
    try:
        from core import http_client
        client = await http_client.get_external_client("rapira")
        resp = await client.get(url, timeout=config.RAPIRA_RATE_TIMEOUT_SEC)
        resp.raise_for_status()
        rate = _extract_rate(resp.json(), config.RAPIRA_RATE_SYMBOL)
    except Exception as e:  # noqa: BLE001 — сеть/парс → fail-soft
        log.warning("rapira: курс не получен (%s): %s", url, e)
        return None
    if rate and r is not None:
        try:
            await r.set(_CACHE_KEY, str(rate), ex=int(config.RAPIRA_RATE_TTL_SEC))
        except Exception as e:  # noqa: BLE001
            log.debug("rapira: redis set fail: %s", e)
    return rate
