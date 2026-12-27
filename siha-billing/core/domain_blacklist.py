"""REG-049: двойной blacklist email-доменов.

Уровни проверки (в этом порядке):
  1. Таблица `blacklisted_domains` в нашей БД — управляется через
     админ-панель (POST/DELETE), любые домены которые Мухаммад добавил
     руками после жалоб/abuse-сигналов.
  2. Pip-пакет disposable-email-domains — community-поддерживаемый
     список ~3000 временных email-провайдеров (mailinator, tempmail, etc.).

Если домен попал хотя бы в один — регистрация блокируется HTTP 400.

Пакет disposable-email-domains импортируется лениво (отложенный fallback
если пакет не установлен — пишем warning и пропускаем второй уровень,
чтобы веб-сервер не падал в крашлуп). На prod пакет должен быть в
requirements.txt и установлен в venv.
"""

from __future__ import annotations

import logging


log = logging.getLogger(__name__)


_disposable_loaded = False
_disposable_set: set[str] | None = None


def _load_disposable() -> set[str] | None:
    """Lazy-load pip-пакета. Не падаем если пакет отсутствует — это
    второй уровень защиты, первый (наша таблица) продолжает работать."""
    global _disposable_loaded, _disposable_set
    if _disposable_loaded:
        return _disposable_set
    _disposable_loaded = True
    try:
        from disposable_email_domains import blocklist as _bl
        # blocklist в пакете — frozenset, но мы кастуем в обычный set для
        # быстрых in-операций (одинаково по производительности).
        _disposable_set = set(_bl)
        log.info("disposable-email-domains: загружено %d доменов",
                 len(_disposable_set))
    except ImportError:
        log.warning("disposable-email-domains не установлен — "
                    "второй уровень blacklist пропущен. Установите: "
                    "pip install disposable-email-domains")
        _disposable_set = None
    return _disposable_set


async def is_blocked_domain(conn, domain: str) -> tuple[bool, str]:
    """Возвращает (заблокирован, причина).

    causes (для логов и UX):
      'admin'      — попал в нашу таблицу blacklisted_domains.
      'disposable' — попал в community-список одноразовых ящиков.
      ''           — не заблокирован.

    domain должен быть lowercased — caller отвечает (или используйте
    extract_domain из email_normalize).
    """
    if not domain:
        return False, ""
    # Уровень 1: наша таблица — мгновенно если индекс по PK (он PK).
    row = await conn.fetchrow(
        "SELECT reason FROM blacklisted_domains WHERE domain = $1",
        domain,
    )
    if row:
        return True, row["reason"] or "admin"
    # Уровень 2: pip-пакет.
    bl = _load_disposable()
    if bl is not None and domain in bl:
        return True, "disposable"
    return False, ""


async def list_blacklisted_domains(conn) -> list[dict]:
    """Для админ-эндпоинта GET. Сортируем по added_at DESC, новые сверху."""
    rows = await conn.fetch(
        "SELECT domain, added_at, reason "
        "FROM blacklisted_domains ORDER BY added_at DESC"
    )
    return [
        {
            "domain":   r["domain"],
            "added_at": r["added_at"].isoformat() if r["added_at"] else None,
            "reason":   r["reason"] or "",
        }
        for r in rows
    ]


async def add_blacklisted_domain(conn, domain: str, reason: str = "") -> bool:
    """Добавляет домен в таблицу. Возвращает True если добавили, False
    если уже был (ON CONFLICT DO NOTHING). Lowercase + trim."""
    domain = (domain or "").strip().lower()
    if not domain or "." not in domain or "@" in domain:
        raise ValueError("Невалидный домен")
    res = await conn.execute(
        "INSERT INTO blacklisted_domains (domain, reason) "
        "VALUES ($1, $2) ON CONFLICT (domain) DO NOTHING",
        domain, reason.strip()[:500] if reason else None,
    )
    return res.endswith(" 1")


async def remove_blacklisted_domain(conn, domain: str) -> bool:
    """DELETE по PK. Возвращает True если строка была."""
    domain = (domain or "").strip().lower()
    if not domain:
        return False
    res = await conn.execute(
        "DELETE FROM blacklisted_domains WHERE domain = $1", domain,
    )
    return res.endswith(" 1")
