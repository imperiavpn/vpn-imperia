"""Централизованное приглушение шумных сторонних логгеров.

httpx на INFO-уровне пишет строку `HTTP Request: METHOD URL "HTTP/... code"`
на каждый запрос. У нас в проекте это тысячи вызовов в час:
  • traffic_collector: 4 сервера × 1 запрос/раз
  • notify_*: сотни sendMessage в TG
  • xray_api: клиенты/inbounds/пуллы
  • payments: webhook'и

На 50k юзеров это забивает journal и мешает читать полезные логи.
Ошибки (WARNING+) остаются — httpx их всё равно эскалирует.

Вызывать из bootstrap каждого entry-point (api/web.py, bot/bot.py,
workers/*.py, api/admin_app.py) СРАЗУ после logging.basicConfig().
"""

from __future__ import annotations

import logging
import time


class UTCFormatter(logging.Formatter):
    converter = time.gmtime
    default_time_format = "%Y-%m-%dT%H:%M:%S"
    default_msec_format = "%s.%03dZ"


def configure_logging(*, level, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"):
    handler = logging.StreamHandler()
    handler.setFormatter(UTCFormatter(format))
    logging.basicConfig(level=level, handlers=[handler])


# Логгеры, которые мы принудительно гасим до WARNING.
# httpx.* — все дочерние (httpx._client, httpx._trace, ...) тоже.
_NOISY = (
    "httpx",
    "httpcore",  # тоже INFO на каждое соединение
    # asyncio на дефолте молчит, но на DEBUG крутит round-trip logs — не
    # ниже WARNING.
    "asyncio",
)


def quiet_noisy_loggers() -> None:
    """Ставит WARNING уровень для сторонних болтливых логгеров."""
    for name in _NOISY:
        logging.getLogger(name).setLevel(logging.WARNING)
