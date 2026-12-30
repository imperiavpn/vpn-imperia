"""П.4: контент сайта в БД + i18n-ready helper t(key, lang, **params).

Аналог bot_content.py для web-стороны. Отдельная таблица `site_content` с PK
`(key, lang)` — один текст на язык. Fallback: если запрошенный lang для ключа
отсутствует, отдаём 'ru'; если и 'ru' нет — DEFAULTS[key][lang] или пустая
строка.

Кэш:
  In-memory dict `_CACHE[(key, lang)] = value`, TTL 1 час. Аналогично bot_content.
  Инвалидация мгновенная через Redis pub/sub канал `site_content.invalidate` —
  когда админ жмёт «Сохранить» в admin_panel, публикуется событие, все
  подписчики (sihaweb-процессы) сбрасывают локальный кэш.

Формат ключа:
  «раздел.подраздел.имя», латинские буквы + точки: `landing.hero.tagline`,
  `cabinet.balance.top_up_button`, `platega.terms.paragraph_1`.

Использование:
    from stores.site_content_store import t
    text = await t('landing.hero.tagline', lang='ru', support_url=SUPPORT)
    # Поддержка .format() параметров — если value содержит {support_url},
    # он подставится. Если параметр отсутствует, — оставим {support_url}
    # как есть (защита от KeyError).
"""

from __future__ import annotations

import logging
import time as _time
import re
from decimal import Decimal
from collections.abc import Iterable

log = logging.getLogger(__name__)


# ─────────────── Дефолтные тексты ───────────────
# Единственный источник правды для новых установок и для fallback'а при
# отсутствии записи в БД. Формат: DEFAULTS[key] = {"title": ..., "placeholders": ...,
# "ru": "...", "en": "..."}. Если "en" отсутствует — при запросе en вернётся ru.
DEFAULTS: dict[str, dict[str, str]] = {
    # ── Landing (главная) ──
    "landing.hero.title": {
        "title": "Заголовок лендинга",
        "placeholders": "",
        "ru": "{brand_name} — личный кабинет",
        "en": "{brand_name} — personal cabinet",
    },
    "landing.hero.tagline": {
        "title": "Подзаголовок лендинга (описание)",
        "placeholders": "",
        "ru": ("{brand_name} — личный кабинет управления VPN-подпиской. "
               "Здесь можно добавить подписки, пополнить баланс и получить "
               "ссылку для подключения."),
        "en": ("{brand_name} — personal cabinet for managing your VPN subscription. "
               "Add devices, top up balance, and get connection links."),
    },
    "landing.button.tg_login": {
        "title": "Кнопка «Войти через Telegram»",
        "placeholders": "",
        "ru": "Войти через Telegram",
        "en": "Sign in with Telegram",
    },
    "landing.button.email_login": {
        "title": "Кнопка «Войти по email»",
        "placeholders": "",
        "ru": "Войти по email",
        "en": "Sign in with email",
    },
    "landing.section.links_title": {
        "title": "Заголовок «Полезные ссылки»",
        "placeholders": "",
        "ru": "Полезные ссылки",
        "en": "Useful links",
    },
    "landing.section.support_title": {
        "title": "Заголовок «Контакты поддержки»",
        "placeholders": "",
        "ru": "Контакты поддержки",
        "en": "Support",
    },
    # ── Cabinet (ЛК) ──
    "cabinet.balance.top_up_button": {
        "title": "Кнопка «Пополнить»",
        "placeholders": "",
        "ru": "Пополнить",
        "en": "Top up",
    },
    "cabinet.balance.history_button": {
        "title": "Кнопка «История»",
        "placeholders": "",
        "ru": "История",
        "en": "History",
    },
    "cabinet.balance.label": {
        "title": "Подпись «Баланс»",
        "placeholders": "",
        "ru": "Баланс",
        "en": "Balance",
    },
    "cabinet.subscription.remaining_label": {
        "title": "Подпись «Остаток подписки»",
        "placeholders": "",
        "ru": "Остаток подписки",
        "en": "Subscription remaining",
    },
    # ── Common footer / navigation ──
    "footer.copyright": {
        "title": "Подпись в футере",
        "placeholders": "",
        "ru": "© {brand_name}",
        "en": "© {brand_name}",
    },
    "nav.privacy": {
        "title": "Ссылка «Политика»",
        "placeholders": "",
        "ru": "Политика",
        "en": "Privacy",
    },
    "nav.terms": {
        "title": "Ссылка «Соглашение»",
        "placeholders": "",
        "ru": "Соглашение",
        "en": "Terms",
    },
    "nav.pricing": {
        "title": "Ссылка «Тарифы»",
        "placeholders": "",
        "ru": "Тарифы",
        "en": "Pricing",
    },
    # ── Платежи (Platega модалка) ──
    "platega.terms.title": {
        "title": "Заголовок модалки условий оплаты",
        "placeholders": "",
        "ru": "Условия обработки платежа",
        "en": "Payment terms",
    },
    "platega.terms.paragraph": {
        "title": "Текст модалки условий оплаты",
        "placeholders": "{support_email}",
        "ru": ("Оплата обрабатывается привлечённым платёжным партнёром. Возврат "
               "возможен, только если услуга не была оказана по нашей вине "
               "(если передумали или не понравилось — возврат не предусмотрен): "
               "заявка через поддержку рассматривается за 24 часа, возврат при "
               "одобрении — в течение 72 часов на реквизиты, с которых "
               "производилась оплата (удерживается комиссия платёжной системы по "
               "тарифам партнёра). По вопросам — {support_email}."),
        "en": ("Payments are processed by our payment partner. A refund is "
               "possible only if the service was not provided due to our fault "
               "(no refund if you changed your mind or disliked the service): a "
               "support request is reviewed within 24 hours and, if approved, "
               "refunded within 72 hours to the original payment method (a "
               "payment-system fee applies). Contact {support_email}."),
    },
}


# Public copy is explicitly allowlisted. Never expose the entire content table.
CLIENT_COPY = {
    "invite": dict(title="Приглашения · бонус и процент", ru="{bonus} ₽ за первую покупку друга на сумму свыше {threshold} ₽ и {percent}% с каждой оплаты.",
                   placeholders="{bonus} {threshold} {percent}"),
    "bonus": dict(title="Приглашения · только бонус", ru="{bonus} ₽ за первую покупку друга на сумму свыше {threshold} ₽.",
                   placeholders="{bonus} {threshold}"),
    "percent": dict(title="Приглашения · только процент", ru="{percent}% с каждой оплаты друга.",
                   placeholders="{percent}"),
    "login": dict(title="Вход · описание", ru="Введите почту, чтобы получить код для входа. При первом входе мы создадим аккаунт.",
                   placeholders=""),
    "period": dict(title="Тарифы · подсказка о сроке", ru="Цена указана за весь срок. Мы сохраним ваш выбор до входа в кабинет.",
                   placeholders=""),
    "devices": dict(title="Тарифы · подсказка об устройствах", ru="Выберите, сколько устройств можно подключить к одной подписке.",
                   placeholders=""),
    "guide": dict(title="Приложения · инструкция по умолчанию", ru="Скопируйте ссылку в кабинете. В приложении добавьте подписку из буфера обмена и включите VPN.",
                   placeholders=""),
    "welcome": dict(title="Кабинет · до первой покупки", ru="Выберите срок и количество устройств. После оплаты здесь появится ваша подписка.",
                   placeholders=""),
    "empty": dict(title="Устройства · до первого подключения", ru="Подключите VPN, и здесь появится ваше первое устройство.",
                   placeholders=""),
    "lower": dict(title="Лимит устройств · подсказка к уменьшению", ru="До конца оплаченного срока текущий лимит сохранится. Выберите устройства, которые хотите оставить. Новый лимит вступит в силу автоматически при следующем продлении.",
                   placeholders=""),
    "private_link": dict(title="Подключение · безопасность ссылки", ru="Ссылка и QR-код дают доступ к вашей подписке. Не передавайте их другим людям.",
                   placeholders=""),
    "lifeline": dict(title="Подписка · ограниченный доступ", ru="Доступны только сервисы для продления подписки.",
                   placeholders=""),
    "promo": dict(title="Промокод · подсказка", ru="Промокод может открыть новую подписку или продлить действующую, если она подходит под условия акции.",
                   placeholders=""),
}
DEFAULTS.update({"client."+key: spec for key,spec in CLIENT_COPY.items()})


def validate_copy(key, value):
    tokens=set(CLIENT_COPY[key]["placeholders"].split())
    if not value.strip():
        return
    found=set(re.findall(r"\{[a-z_]+\}",value))
    if found!=tokens or re.search(r"[{}]",re.sub(r"\{[a-z_]+\}","",value)):
        raise ValueError("Используйте только указанные подстановки. Сохраните каждую из них.")
    if len(value)>600 or re.search(r"[<>]",value):
        raise ValueError("Введите обычный текст до 600 символов без HTML.")


def invitation(templates, bonus, threshold, percent):
    def number(n):
        return format(Decimal(str(n)).normalize(),"f").replace(".",",")
    if not (bonus or percent):
        return "Вознаграждения за приглашения пока недоступны."
    key="invite" if bonus and percent else "bonus" if bonus else "percent"
    text=(templates.get("client."+key) or "").strip() or CLIENT_COPY[key]["ru"]
    # Only replace literal tokens, never evaluate attributes or format expressions.
    for field,n in (("bonus",bonus),("threshold",threshold),("percent",percent)):
        text=text.replace("{"+field+"}",number(n))
    return text


SUPPORTED_LANGS = ("ru", "en")
DEFAULT_LANG = "ru"


# ─────────────── In-memory cache + pub/sub ───────────────
_CACHE: dict[tuple[str, str], str] = {}  # (key, lang) → value
_CACHE_LOADED_AT: float = 0.0
_CACHE_TTL_SEC = 3600

_INVALIDATE_CHANNEL = "site_content.invalidate"


async def _refresh_cache_if_stale() -> None:
    """Перезагружает _CACHE из БД если TTL истёк. Ошибка БД — не критична,
    следующий вызов попробует снова (fallback на DEFAULTS в t()).
    Sprint 14-style: 1 SELECT per процесс раз в час — устраняет постоянный
    SELECT в горячий путь landing/cabinet рендера."""
    global _CACHE_LOADED_AT
    now = _time.monotonic()
    if (now - _CACHE_LOADED_AT) <= _CACHE_TTL_SEC:
        return
    try:
        from core import db  # локальный чтобы избежать циклов при import site_content_store
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, lang, value FROM site_content"
            )
        _CACHE.clear()
        for r in rows:
            _CACHE[(r["key"], r["lang"])] = r["value"]
        _CACHE_LOADED_AT = now
    except Exception as e:
        log.warning("site_content cache refresh failed: %s — fallback DEFAULTS", e)
        # TTL не двигаем — попробуем на следующем вызове.


def _default_value(key: str, lang: str) -> str:
    """Значение из DEFAULTS с fallback ru↔en. Пустая строка если ключа нет."""
    d = DEFAULTS.get(key)
    if not d:
        return ""
    if lang in d and d[lang]:
        return d[lang]
    # Fallback на дефолтный язык.
    if DEFAULT_LANG in d:
        return d[DEFAULT_LANG]
    return ""


async def t(key: str, lang: str = DEFAULT_LANG, **params) -> str:
    """Главный i18n-хелпер. Возвращает текст по (key, lang) с fallback'ами:
      1. cache hit → раскрываем placeholder'ы
      2. cache miss → DEFAULTS[key][lang] → DEFAULTS[key][DEFAULT_LANG] → ''

    Placeholder-подстановка через str.format_map с DefaultDict — если параметр
    не передан, оставляем плейсхолдер как есть (защита от KeyError на кривых
    записях админа).
    """
    lang = lang if lang in SUPPORTED_LANGS else DEFAULT_LANG
    await _refresh_cache_if_stale()

    value = _CACHE.get((key, lang))
    if value is None and lang != DEFAULT_LANG:
        value = _CACHE.get((key, DEFAULT_LANG))
    if value is None:
        value = _default_value(key, lang)
    from stores import project_settings
    value=project_settings.expand(value)
    if not params:
        return value
    try:
        return value.format_map(_SafeDict(params))
    except Exception:
        return value


class _SafeDict(dict):
    """str.format_map(dict) не падает при отсутствии ключа если передать
    словарь с __missing__ → возвращает плейсхолдер как есть."""
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


# ─────────────── Инвалидация ───────────────
def invalidate_cache_local() -> None:
    """Локальная инвалидация — только этот процесс. Использовать нужно
    invalidate_cache_global (async, publish + local) чтобы забрать все
    процессы (sihaweb × N, sihaadmin, sihabot если он тоже читает)."""
    global _CACHE_LOADED_AT
    _CACHE_LOADED_AT = 0.0


async def invalidate_cache_global() -> None:
    """Local + publish. Вызывается admin-панелью после update_content."""
    invalidate_cache_local()
    try:
        from core import redis_store

        r = await redis_store.get_redis()
        await r.publish(_INVALIDATE_CHANNEL, "site_content")
    except Exception as e:
        log.warning("publish invalidate site_content fail: %s", e)


async def start_invalidation_listener() -> None:
    """Фоновая задача: подписка на _INVALIDATE_CHANNEL; при событии чистим
    локальный кэш. Запускается из lifespan sihaweb (api/web.py).

    Делегирует ВСЮ механику pub/sub общему `redis_store.pubsub_listen_forever`
    (get_message(timeout=…) вместо ps.listen(), backoff с jitter, плановое
    пересоздание подписки) — как business_settings / sub_settings / bot_content.

    РАНЬШЕ здесь был `async for … in ps.listen()`: listen() читает БЕЗ явного
    таймаута, а у pubsub-клиента задан socket_timeout=15с (нужен для детекта
    «тихо мёртвого» соединения) → на КАЖДОМ простое канала (invalidate молчит
    часами) ловился TimeoutError → WARNING «crashed» + реконнект каждые ~20с
    (15с socket_timeout + 5с sleep): шум в логах + в окне реконнекта можно было
    пропустить invalidate. `get_message(timeout=…)` на простое возвращает None
    (не бросает). on_cycle=invalidate_cache_local — сброс кэша на каждом
    (пере)коннекте: страховка от invalidate, пришедшего пока подписка
    пересоздавалась (следующий t() перечитает из БД)."""
    from core import redis_store

    def _on_message(raw: dict) -> None:
        invalidate_cache_local()
        log.debug("site_content: cache invalidated via pubsub")

    await redis_store.pubsub_listen_forever(
        _INVALIDATE_CHANNEL, _on_message,
        name="site_content invalidation subscriber", logger=log,
        on_cycle=invalidate_cache_local,
    )


# ─────────────── Админ API (CRUD) ───────────────
async def list_content(conn, lang: str = DEFAULT_LANG) -> list[dict]:
    """Все ключи + текущие значения для указанного языка. Соединяет DEFAULTS
    (полный список известных ключей) с фактическими записями БД — админ
    видит все editable-ключи, а не только те что уже сохранены."""
    lang = lang if lang in SUPPORTED_LANGS else DEFAULT_LANG
    rows = await conn.fetch(
        "SELECT key, value, updated_at, updated_by FROM site_content WHERE lang = $1",
        lang,
    )
    by_key = {r["key"]: dict(r) for r in rows}
    out = []
    for key in sorted(DEFAULTS.keys()):
        d = DEFAULTS[key]
        row = by_key.get(key)
        out.append({
            "key":          key,
            "lang":         lang,
            "title":        d.get("title", key),
            "placeholders": d.get("placeholders", ""),
            "value":        (row["value"] if row else _default_value(key, lang)),
            "customized":   row is not None,
            "updated_at":   (row["updated_at"].isoformat()
                             if row and row.get("updated_at") else None),
            "updated_by":   (row["updated_by"] if row else None),
        })
    return out


async def update_content(conn, key: str, lang: str, value: str,
                          *, updated_by: str = "admin") -> None:
    """Upsert записи (key, lang) → value. Валидация:
      • key ∈ DEFAULTS (иначе тихо skip — не позволяем создавать «мусорные»
        ключи из UI, только редактировать существующие).
      • lang ∈ SUPPORTED_LANGS.
    Триггерит global cache invalidation."""
    if key not in DEFAULTS:
        raise ValueError(f"unknown content key: {key!r}")
    if lang not in SUPPORTED_LANGS:
        raise ValueError(f"unsupported lang: {lang!r}")
    from stores.project_settings import text_field
    text_field(value, 65536)
    d = DEFAULTS[key]
    if key.startswith("client."):
        validate_copy(key.removeprefix("client."),value)
    await conn.execute(
        """INSERT INTO site_content (key, lang, value, title, placeholders,
                                     updated_at, updated_by)
           VALUES ($1, $2, $3, $4, $5, NOW(), $6)
           ON CONFLICT (key, lang) DO UPDATE
              SET value = EXCLUDED.value,
                  updated_at = NOW(),
                  updated_by = EXCLUDED.updated_by""",
        key, lang, value,
        d.get("title", key), d.get("placeholders", ""), updated_by,
    )
    await invalidate_cache_global()


async def copy_language(conn, src_lang: str, dst_lang: str,
                        *, only_missing: bool = True) -> int:
    """Скопировать значения src_lang → dst_lang. only_missing=True (default):
    заполняем только те ключи которых нет для dst_lang — не перетираем
    существующие переводы. Возвращает число созданных строк."""
    if src_lang == dst_lang or src_lang not in SUPPORTED_LANGS or dst_lang not in SUPPORTED_LANGS:
        return 0
    if only_missing:
        row = await conn.fetchrow(
            """WITH ins AS (
                 INSERT INTO site_content (key, lang, value, title, placeholders,
                                           updated_at, updated_by)
                 SELECT s.key, $2, s.value, s.title, s.placeholders, NOW(), 'copy_lang'
                   FROM site_content s
                  WHERE s.lang = $1
                    AND NOT EXISTS (
                        SELECT 1 FROM site_content d
                         WHERE d.key = s.key AND d.lang = $2
                    )
                 RETURNING 1
               )
               SELECT COUNT(*) AS n FROM ins""",
            src_lang, dst_lang,
        )
    else:
        row = await conn.fetchrow(
            """WITH ins AS (
                 INSERT INTO site_content (key, lang, value, title, placeholders,
                                           updated_at, updated_by)
                 SELECT s.key, $2, s.value, s.title, s.placeholders, NOW(), 'copy_lang'
                   FROM site_content s
                  WHERE s.lang = $1
                 ON CONFLICT (key, lang) DO UPDATE
                    SET value = EXCLUDED.value,
                        updated_at = NOW(),
                        updated_by = 'copy_lang'
                 RETURNING 1
               )
               SELECT COUNT(*) AS n FROM ins""",
            src_lang, dst_lang,
        )
    await invalidate_cache_global()
    return int(row["n"] or 0) if row else 0


async def reset_key(conn, key: str, lang: str) -> None:
    """Сброс к DEFAULTS — удаляем запись из БД. При следующем t() вернётся
    DEFAULTS[key][lang]."""
    await conn.execute(
        "DELETE FROM site_content WHERE key = $1 AND lang = $2",
        key, lang,
    )
    await invalidate_cache_global()


# ─────────────── Публичный helper известных ключей ───────────────
def all_keys() -> Iterable[str]:
    """Список известных ключей — для админа/тестов."""
    return DEFAULTS.keys()
