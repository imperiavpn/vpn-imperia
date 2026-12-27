"""Сессия aiogram через прокси-ноду + сторож переключения (ноя-2026).

Зачем. `PROXY_URL` указывал на ОДНУ ноду, а aiogram держит её адрес внутри сессии на
всю жизнь процесса: нода умерла (сняли/переустановили/ТСПУ) — бот МОЛЧА перестаёт
получать апдейты, пока кто-то не заметит и не перезапустит юнит. Телеграм в РФ закрыт,
так что без прокси бот не работает вовсе.

Что делаем: сессию поднимаем на ноде из пула (`stores/proxy_pool`), а фоновый сторож
раз в `BOT_PROXY_WATCH_SEC` проверяет `getMe`. Две неудачи подряд → ноду помечаем
нерабочей (пул выберет следующую и проверит её) и ПОДМЕНЯЕМ сессию у живого `Bot` —
без рестарта юнита и без потери polling-цикла.

Стоимость: один `getMe` раз в 2 минуты на процесс (не на юзера) — в бюджете проекта.
`BOT_PROXY_WATCH_SEC=0` или пустой `PROXY_URL` → сторож не запускается.
Используют оба бота: `bot/bot.py` и `bot/support_bot.py`.
"""
from __future__ import annotations

import asyncio
import logging

from core import config, http_client

log = logging.getLogger(__name__)

_FAILS_TO_SWITCH = 2          # подряд, чтобы одиночный сбой сети не дёргал ноду
_tasks: set = set()


def make_session(proxy: str):
    """AiohttpSession через `proxy` (пусто → None: прямое подключение)."""
    from aiogram.client.session.aiohttp import AiohttpSession
    return AiohttpSession(proxy=proxy) if proxy else AiohttpSession()


async def make_bot(token: str, *, label: str = "bot"):
    """`Bot` на прокси-ноде из пула (или на `PROXY_URL`, если пул выключен).
    Возвращает (bot, proxy). URL прокси НЕ логируем целиком — в нём пароль."""
    from aiogram import Bot
    proxy = await http_client.resolve_proxy()
    if proxy:
        bot = Bot(token=token, session=make_session(proxy))
        log.info("%s: Telegram через прокси-ноду %s", label, proxy.split("@")[-1])
    else:
        bot = Bot(token=token)
        log.info("%s: прямое подключение к Telegram", label)
    return bot, proxy


def _interval() -> float:
    try:
        return float(getattr(config, "BOT_PROXY_WATCH_SEC", 120) or 0)
    except (TypeError, ValueError):
        return 120.0


def start_proxy_watch(bot, proxy: str, *, label: str = "bot") -> None:
    """Запустить сторож (no-op, если прокси не используется или интервал 0).
    Ссылку на задачу держим — иначе GC соберёт её молча."""
    interval = _interval()
    if not proxy or interval <= 0:
        return
    task = asyncio.get_event_loop().create_task(_watch(bot, proxy, interval, label))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    log.info("%s: сторож прокси-ноды каждые %.0fс", label, interval)


async def _watch(bot, proxy: str, interval: float, label: str) -> None:
    from stores import proxy_pool
    fails = 0
    while True:
        await asyncio.sleep(interval)
        try:
            await bot.get_me()
            fails = 0
            continue
        except Exception as e:                          # noqa: BLE001 — сторож не должен падать
            fails += 1
            log.warning("%s: Telegram недоступен (%s), подряд %d", label, type(e).__name__, fails)
        if fails < _FAILS_TO_SWITCH:
            continue
        try:
            await proxy_pool.mark_bad(proxy, f"{label}: getMe недоступен")
            new = await http_client.resolve_proxy()
            if new and new != proxy:
                old_session = bot.session
                bot.session = make_session(new)
                proxy = new
                fails = 0
                log.warning("%s: переключился на прокси-ноду %s", label, new.split("@")[-1])
                try:
                    await old_session.close()
                except Exception:                       # noqa: BLE001
                    pass
            else:
                log.warning("%s: другой живой прокси-ноды нет — продолжаю на текущей", label)
                fails = 0                               # не долбим mark_bad каждый цикл
        except Exception as e:                          # noqa: BLE001
            log.warning("%s: не смог переключить прокси (%r)", label, e)
            fails = 0
