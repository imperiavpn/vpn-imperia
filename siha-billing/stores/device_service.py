"""Общие операции с устройствами — используются и web.py (ЛК), и bot.py.

Каждое устройство = отдельный клиент в xray (per-device email).
Функции работают в рамках переданного conn; UI-слои оборачивают
DeviceError в свой формат ответа.
"""

from core.time_utils import utc_now
import asyncio
import logging
import uuid
from datetime import datetime, UTC

from core import config

from core import db

from core import metrics

from stores import sub_cache
from stores import bypass
from stores import bypass_settings

from stores import users_store

from panel import xray_api

from panel import xray_retry


log = logging.getLogger(__name__)


class DeviceError(Exception):
    """Понятная ошибка для UI."""


class InsufficientBalanceError(DeviceError):
    """Не хватает баланса на добавление устройства. Отдельный тип, чтобы бот
    показал сообщение с inline-кнопками «Пополнить баланс» / «Главное меню»
    (а не голым текстом). `required`/`balance` — для UI/тестов. Текст тот же,
    что раньше был у DeviceError."""

    def __init__(self, required: float, balance: float):
        self.required = required
        self.balance = balance
        super().__init__(
            f"Нужен баланс минимум {required:.2f}₽ (текущий {balance:.2f}₽). "
            f"Пополните и попробуйте снова."
        )


# Имя устройства показывается во многих местах (ЛК, бот, админка, transactions.description).
# Жёстко лимитируем длину и запрещаем HTML-control-символы, чтобы исключить XSS даже
# при ошибке в шаблонах фронта. Эмодзи/кавычки/скобки разрешены — esc() закроет.
DEVICE_NAME_MAX_LENGTH = 64
_DEVICE_NAME_FORBIDDEN = ("<", ">", "\x00", "\r", "\n")


def validate_device_name(name: str) -> str:
    """Чистит и валидирует имя устройства. Поднимает DeviceError при невалидном.
    Пустое имя разрешено — это поле для удобства юзера, идентифицировать
    устройство можно по device_short. Возвращает trimmed-имя со схлопнутыми
    пробелами (или пустую строку, если ввод состоял только из whitespace)."""
    if not isinstance(name, str):
        raise DeviceError("Имя должно быть строкой")
    cleaned = " ".join(name.split())  # trim + collapse whitespace (включая \n, \r)
    if len(cleaned) > DEVICE_NAME_MAX_LENGTH:
        raise DeviceError(
            f"Имя слишком длинное (максимум {DEVICE_NAME_MAX_LENGTH} символов, у вас {len(cleaned)})"
        )
    # \n/\r уже схлопнуты split()'ом, но проверяем для defense-in-depth.
    for ch in _DEVICE_NAME_FORBIDDEN:
        if ch in cleaned:
            raise DeviceError("В имени запрещены символы < > и переводы строк")
    return cleaned


async def _capture_device_traffic_now(conn, device_id: str, user_id: int,
                                       email: str) -> None:
    """Синхронно опрашивает все активные серверы по нужному email
    и сохраняет снимок. Защищает от потери трафика между cron-снимками
    при delete_device / update_device_key.

    Не падает при сетевых ошибках — это best-effort на лучшую точность
    учёта, основная операция должна идти даже если одна из панелей мертва.
    """
    from stores import server_store  # локальный импорт чтобы избежать циклов
    from workers import traffic_collector  # локальный импорт чтобы избежать циклов

    # П.11 fix: raw SQL отдавал encrypted api_token 'f1:gAAAA...' → 404.
    # server_store.get_active_servers() уже прогоняет через crypto.decrypt().
    servers = await server_store.get_active_servers()

    # Sprint 4.A.3 fix: HTTP-запросы к панелям идут параллельно (gather),
    # но запись в Postgres — sequential, потому что conn НЕ thread-/
    # concurrency-safe (asyncpg). Раньше gather(_capture_one) вызывал
    # _insert_snapshot конкурентно для одного и того же conn → редкие
    # InterfaceError'ы которые ломали последующие await'ы.
    async def _fetch_one(server_row):
        try:
            traffics = await xray_api.get_client_traffics(dict(server_row))
            return server_row, traffics.get(email)
        except Exception as e:
            log.warning("capture_device_traffic_now fetch %s: %s",
                        server_row.get("name"), e)
            return server_row, None

    if servers:
        # HTTP параллельно
        fetched = await asyncio.gather(*(_fetch_one(s) for s in servers))
        # DB sequential
        for server_row, stat in fetched:
            if not stat:
                continue
            try:
                await traffic_collector._insert_snapshot(
                    conn, device_id, user_id, int(server_row["id"]),
                    int(stat["up"]), int(stat["down"]),
                )
            except Exception as e:
                log.warning("capture_device_traffic_now insert %s/%s: %s",
                            server_row.get("name"), email, e)


async def _resolve_sub_edge_domain(conn, device_id: str) -> str | None:
    """Хост /sub из реестра edge-доменов (purpose=sub), round-robin по ТАРИФУ
    устройства (sticky devices.sub_edge_domain_id). Тариф с ≥2 sub-доменами раздаёт
    ссылку по ним round-robin; стики держится, пока домен доступен тарифу (иначе
    переназначаем). Нет подходящих sub-доменов / фича off / нет тарифа → None →
    вызывающий падает на легаси cdn_fronts role_sub. «Обновить ключ» сбрасывает
    sub_edge_domain_id в NULL (ротация). Имеет ПРИОРИТЕТ над cdn_fronts."""
    from core import config as _cfg
    if not _cfg.SUB_EDGE_DOMAINS_ENABLED:
        return None
    from stores import edge_domains as _ed
    row = await conn.fetchrow(
        "SELECT plan_id, sub_edge_domain_id FROM devices WHERE id = $1", device_id)
    if not row or row["plan_id"] is None:
        return None
    domains = await _ed.sub_domains_for_plan(conn, row["plan_id"])
    if not domains:
        return None
    sticky = row["sub_edge_domain_id"]
    counter = 0
    if not sticky:
        from core import redis_store
        try:
            counter = await redis_store.incr("edge:sub_domain_rr")
        except Exception:
            counter = 0
    chosen, persist = _ed.pick_sub_domain(domains, sticky, counter)
    if chosen is None:
        return None
    if persist and persist != sticky:
        try:
            await conn.execute(
                "UPDATE devices SET sub_edge_domain_id = $1 WHERE id = $2",
                persist, device_id)
        except Exception as e:  # fail-soft: не роняем выдачу ссылки из-за записи стики
            log.warning("sub_edge_domain_id persist failed dev=%s: %s", device_id, e)
    return chosen.get("name")


async def _resolve_sub_front_domain(conn, device_id: str) -> str | None:
    """Домен хоста /sub устройства. ПРИОРИТЕТ — реестр edge-доменов (purpose=sub,
    пер-тариф, round-robin, `_resolve_sub_edge_domain`); нет подходящих → легаси
    CDN-фронты (role_sub, sticky devices.sub_front_id). Нет ни того ни другого →
    None (URL остаётся на мастере). Round-robin закрепляется при первом вызове / если
    закреплённый пропал. Ротация при «Обновить ключ» — обе стики сбрасываются в NULL."""
    edge = await _resolve_sub_edge_domain(conn, device_id)
    if edge:
        return edge
    from stores import cdn_fronts_store
    row = await conn.fetchrow(
        "SELECT plan_id, sub_front_id FROM devices WHERE id = $1", device_id)
    sticky = row["sub_front_id"] if row else None
    # role_sub-фронты, доступные ТАРИФУ устройства (пер-тарифная привязка
    # cdn_front_plans; фронт без привязок — для всех тарифов). Пусто → мастер.
    fronts = bypass.fronts_for_plan(
        bypass.sub_role_fronts(
            await cdn_fronts_store.list_fronts(conn, enabled_only=True)),
        row["plan_id"] if row else None)
    if not fronts:
        return None
    counter = 0
    if not sticky:
        from core import redis_store
        try:
            counter = await redis_store.incr("cdn:sub_front_rr")
        except Exception:
            counter = 0
    chosen, persist = bypass.pick_sub_front(fronts, sticky, counter)
    if chosen is None:
        return None
    if persist and persist != sticky:
        try:
            await conn.execute(
                "UPDATE devices SET sub_front_id = $1 WHERE id = $2",
                persist, device_id)
        except Exception as e:  # fail-soft: не роняем выдачу ссылки из-за записи стики
            log.warning("sub_front_id persist failed dev=%s: %s", device_id, e)
    return chosen.get("domain")


async def _sub_url(device_id: str, conn=None, *, public=None) -> str:
    """URL подписки устройства. При SUB_HOST_CDN_ENABLED и заданном 8-символьном
    SUB_PATH — новый путь; хост = домен CDN-подписки (role_sub, sticky) либо мастер.
    Иначе — легаси {CABINET_BASE_URL}/sub/{id} (старые ссылки работают всегда)."""
    from stores import slots
    if public is None:
        if conn is None:
            conn = await db.get_pool()
        public = await slots.link_for(conn,device_id)
    if not (config.SUB_HOST_CDN_ENABLED and config.SUB_PATH):
        return f"{config.CABINET_BASE_URL}/sub/{public}"
    if conn is None:
        conn=await db.get_pool()
    if hasattr(conn,"acquire"):
        async with conn.acquire() as c:
            dom = await _resolve_sub_front_domain(c,device_id)
    else:
        dom = await _resolve_sub_front_domain(conn,device_id)
    return bypass.build_sub_url(
        public, base_url=config.CABINET_BASE_URL, sub_path=config.SUB_PATH,
        sub_front_domain=dom, enabled=True)


def _bypass_add_limits(plan: dict, user_count) -> dict | None:
    """limits для провижена BS/обход-устройства (totalGB hard-stop + limitIp=0)
    с учётом per-тир override квоты (`plan.quota_tiers[N]` → иначе общая
    `data_quota_gb`). None если фича off / тариф не bypass (паритет: обычный
    провижн без лимитов). Квота totalGB реально ставится ТОЛЬКО на origin —
    фильтр в xray_api._limits_for_server."""
    if not (config.SUB_CDN_ENABLED and plan.get("is_bypass")):
        return None
    base_gb = bypass.tier_quota_gb(
        user_count, plan.get("quota_tiers"), plan.get("data_quota_gb"))
    return bypass.bypass_limits(base_gb, 0)


async def _assigned_exit_ids(conn, device_id: str, origin_ids) -> set[int]:
    """exit-серверы (non-origin), закреплённые за устройством = assigned_server_ids −
    origin. Нужен для per-exit origin-провижена на путях REPROVISION, где в
    `add_client_to_all_servers` передаётся `servers_filter=origin_ids` (exit'ов в
    фильтре нет → вывести их оттуда нельзя, читаем из БД). Набор совпадает с
    `_normal_ids` в /sub → провижн == рендер (авто-дубли совпавших exit'ов + одна
    СВОБОДА). Нет закрепления → set() (origin_keep_inbound_ids даст СВОБОДА-фолбэк)."""
    aid = await conn.fetchval(
        "SELECT assigned_server_ids FROM devices WHERE id = $1", device_id)
    return {int(x) for x in (aid or [])} - set(origin_ids)


def _rotate_bypass_limits(is_bypass, user_count, quota_tiers_raw,
                          data_quota_gb, bonus_gb=0) -> dict | None:
    """limits (totalGB hard-stop + limitIp=0) для РОТАЦИИ ключа bypass-устройства.
    None если фича off / не bypass (паритет: обычный провижн без лимитов).

    Зачем: на v3.2 «обновить ключ» = delete+recreate клиента; раньше
    `update_client_uuid_on_all_servers` пересоздавал БЕЗ limits → новый клиент получал
    totalGB=0 (=безлимит) и квота устройства терялась (боевой баг «после обновить ключ
    лимит бесконечный»). Включает бонус (`data_quota_gb_bonus`), чтобы не потерять
    докупленную квоту. `quota_tiers_raw` — сырой JSON из plans (парсим через
    users_store._parse_price_tiers, как reprovision_origin_quota). Квота реально ставится
    только на origin (xray_api._limits_for_server). Чистая функция (тест в test_bypass)."""
    if not (config.SUB_CDN_ENABLED and is_bypass):
        return None
    base_gb = bypass.tier_quota_gb(
        user_count, users_store._parse_price_tiers(quota_tiers_raw), data_quota_gb)
    return bypass.bypass_limits(base_gb, bonus_gb or 0)


def stack_free_days(current_expiry, now, days: int):
    """Новый `expires_at` при выдаче N бесплатных дней (пробный доступ / партнёрский
    промокод). Если у устройства ещё активен срок (`current_expiry` в будущем) — стекаем
    поверх него (триал 1д → промокод +3д = 4д); иначе считаем от `now`. Чистая, тест=бой."""
    from datetime import timedelta
    base = current_expiry if (current_expiry and current_expiry > now) else now
    return base + timedelta(days=int(days))


def can_extend_bonus(devices) -> bool:
    """Есть ли среди устройств бонусное (is_bonus=TRUE) — тогда промо/пробный предлагают
    «продлить или создать новое», иначе сразу создают новое. Чистая, тест = бой."""
    return any(bool(d.get("is_bonus")) for d in (devices or []))


def gift_extend_expiry(current, until):
    """Дата окончания при продлении ПОДАРОЧНОГО устройства до фикс. даты: max(текущий, until)
    — не укорачиваем уже больший срок и не стекаем дни (фикс. календарная дата). Чистая."""
    if current is not None and until is not None and current > until:
        return current
    return until


async def _set_bonus_expiry_reactivate(conn, device_id: str, new_exp) -> tuple[int, str]:
    """Ставит expires_at устройству и реактивирует его БЕЗ оплаты, если было на паузе
    (истёкший бонус): un-pause + снятие глобального subscription_stopped + xray bulkEnable.
    Общий хвост для extend_device_free_days (относит.) и extend_device_to (абсолют.).
    Возврат (user_id, device_short) — для лога действия в истории у вызывающего."""
    row = await conn.fetchrow(
        "SELECT user_id, device_short, panel_email, term_blocked, COALESCE(is_paused, FALSE) AS is_paused "
        "FROM devices WHERE id = $1", device_id)
    if not row:
        raise DeviceError("Устройство не найдено")
    user_id = int(row["user_id"])
    await conn.execute(
        "UPDATE devices SET expires_at = $1, is_paused = term_blocked, paused_at = NULL "
        "WHERE id = $2", new_exp, device_id)
    await conn.execute(
        "UPDATE users SET subscription_stopped = FALSE, subscription_stopped_at = NULL "
        "WHERE user_id = $1 AND COALESCE(subscription_stopped, FALSE) = TRUE", user_id)
    await users_store.recalc_expires_at(conn, user_id)
    if row["is_paused"] and not row["term_blocked"]:
        try:
            user_short = await conn.fetchval(
                "SELECT user_short FROM users WHERE user_id = $1", user_id)
            dshort = row["device_short"]
            if user_short and dshort:
                from panel import xray_api, xray_retry
                from stores import server_store
                email = row.get("panel_email") or users_store.email_for_device(user_short, dshort)
                if await server_store.get_active_servers():
                    _acc, failed = await xray_api.bulk_toggle_on_all_servers(
                        [email], enable=True)
                    for sid in failed:
                        await xray_retry.enqueue_op(
                            conn, "enable", sid, email,
                            error="bonus extend: bulkEnable failed")
        except Exception as e:
            log.warning("bonus extend xray enable fail dev=%s: %s", device_id, e)
    return user_id, row["device_short"]


async def _log_bonus_extend(conn, user_id: int, device_short: str, days: int) -> None:
    """Запись в историю (transactions type='action') о продлении бонус-устройства
    промо/подарочным кодом — чтобы во вкладке «Действия» была видна активация
    (раньше продление лога не оставляло, только новое устройство)."""
    await conn.execute(
        """INSERT INTO transactions (user_id, type, title, description)
           VALUES ($1, 'action', $2, $3)""",
        int(user_id),
        f"Продлена подписка {device_short}",
        f"ID {device_short}: +{int(days)} дн. по промокоду",
    )


async def extend_device_free_days(conn, device_id: str, days: int) -> None:
    """Продлить (бонусное) устройство на N бесплатных дней (стек поверх текущего срока), без
    списания. Если было на паузе — реактивируем бесплатно (это бонус). Подневный биллинг
    пропустит устройство, пока expires_at в будущем (prepaid-гейт в _BULK_BILLING_SQL)."""
    if days <= 0:
        return
    row = await conn.fetchrow("SELECT expires_at FROM devices WHERE id = $1", device_id)
    if not row:
        raise DeviceError("Устройство не найдено")
    new_exp = stack_free_days(row["expires_at"], utc_now(), days)
    uid, dshort = await _set_bonus_expiry_reactivate(conn, device_id, new_exp)
    await _log_bonus_extend(conn, uid, dshort, days)


async def extend_device_to(conn, device_id: str, until) -> None:
    """Продлить (бонусное) устройство до АБСОЛЮТНОЙ даты (подарочный код): max(текущий, until).
    Без списания; реактивирует паузу бесплатно."""
    if until is None:
        return
    row = await conn.fetchrow("SELECT expires_at FROM devices WHERE id = $1", device_id)
    if not row:
        raise DeviceError("Устройство не найдено")
    until_aware = until if getattr(until, "tzinfo", None) else until.replace(tzinfo=UTC)
    new_exp = gift_extend_expiry(row["expires_at"], until_aware)
    uid, dshort = await _set_bonus_expiry_reactivate(conn, device_id, new_exp)
    _days = max(1, (until_aware - utc_now()).days)
    await _log_bonus_extend(conn, uid, dshort, _days)


def add_quote(plan, user_count, now, *, prorate_enabled: bool,
              prorate_step: float, grid: dict | None = None) -> dict:
    """Чистый превью-расчёт «сколько спишется при добавлении устройства» —
    зеркало ветки `required` в add_device (БЕЗ БД и без списания). Возвращает:
      {period:'day'|'month', plan_name, user_count, daily_cost, charge_now}.
    - month: charge_now = цена по сетке (тир user_count), daily_cost=None
      (None → тариф недоступен для этого числа пользователей).
    - day: charge_now = pro-rata за остаток суток (полные часы до полуночи,
      округл. вниз) при prorate_enabled, иначе полный день; daily_cost = ставка.
    now — время UTC, чтобы pro-rata совпала с реальным
    списанием (у клиента может быть другой часовой пояс). Тест=бой — см.
    CLAUDE.md «Pro-rata и тарифы»."""
    from stores import prorate as _prorate, bypass as _bypass
    name = plan.get("name") or ""
    if (plan.get("billing_period") or "day") == "month":
        # Тир не задан / ниже БАЗОВОГО тира сетки → базовый (как в add_device:
        # превью обязано показывать РОВНО то, что спишется).
        uc = _bypass.tier_for_new(user_count, grid or {})
        price = _bypass.bypass_price(uc, grid or {})
        return {"period": "month", "plan_name": name, "user_count": uc,
                "daily_cost": None,
                "charge_now": None if price is None else round(float(price), 2)}
    daily = round(float(plan.get("price_per_day") or 0), 2)
    charge = _prorate.prorate_amount(daily, now, prorate_step) if prorate_enabled else daily
    return {"period": "day", "plan_name": name, "user_count": 1,
            "daily_cost": daily, "charge_now": round(float(charge), 2)}


async def _gen_unique_device_id(conn, *, force_short: bool = False) -> str:
    """device_id (= vless-id на всех нодах = компонент URL подписки). HEX12 при
    SHORT_UUID_ENABLED (анти-ТСПУ, короткий id в пути), иначе uuid4. `force_short=True`
    принудительно короткий (ленивая миграция `migrate_node_uuid` — ей ВСЕГДА нужен HEX12
    независимо от флага генерации новых). Уникальность проверяем ДО провижна на xray по
    ОБЕИМ колонкам идентичности — `id` (device_id/URL) И `client_uuid` (мигрированный
    vless-id) — чтобы новый короткий id не столкнулся ни с чьим device_id, ни с чьим
    мигрированным vless-id (HEX12=48 бит, коллизия ничтожна, но ловить её ПОСЛЕ раскатки
    на ноды дорого). 6 коллизий подряд статистически невозможны → фолбэк на uuid4."""
    from core import utils as _utils
    short = force_short or bool(config.SHORT_UUID_ENABLED)
    for _ in range(6):
        did = _utils.gen_vless_id(short)
        if not await conn.fetchval(
                "SELECT 1 FROM devices WHERE id = $1 OR client_uuid = $1", did):
            return did
    return str(uuid.uuid4())


async def migrate_node_uuid(conn, device_id: str, email: str,
                            servers_filter: set[int] | None) -> str | None:
    """Ленивая миграция vless-id клиента НА НОДАХ длинный→HEX12 (анти-ТСПУ), БЕЗ смены
    device_id/URL. Возвращает новый короткий client_uuid при ПОЛНОМ успехе (все ноды
    тарифа), иначе None (fail-soft: client_uuid НЕ пишем, /sub отдаёт прежний id; повтор
    на следующем рефреше — операции идемпотентны).

    single (user_count<=1): in-place ротация vless-id канонического клиента
      (`update_client_uuid_on_all_servers`: email не меняется, трафик-счётчик цел).
    multi (>1, N-HWID): СНАЧАЛА дублируем клиента под email(old) со СТАРЫМ длинным id
      (`add_client_to_all_servers`) — чтобы ещё не обновившиеся устройства ТОЙ ЖЕ подписки
      не отвалились, — затем ротируем КАНОНИЧЕСКИЙ email на короткий. email(old) владелец
      удаляет вручную позже; reconcile их не трогает (не матчат формат per-device email).

    Зовётся В ФОНЕ (fire-and-forget из /sub) — НЕ блокирует ответ клиенту (2 прохода по
    нодам могут занять секунды, а у клиента таймаут). НЕ использует retry-mesh (чтобы не
    плодить операции с конфликтом device_id↔vless-id): сбой ноды → None → миграция
    повторится на следующем /sub."""
    from panel import xray_api
    from stores import server_store, short_uuid
    row = await conn.fetchrow(
        """SELECT COALESCE(p.is_bypass, FALSE) AS is_bypass,
                  COALESCE(d.user_count, 1) AS user_count,
                  p.data_quota_gb, p.quota_tiers,
                  COALESCE(d.data_quota_gb_bonus, 0) AS bonus_gb,
                  COALESCE(p.name, 'Standard') AS tariff,
                  d.client_uuid
             FROM devices d LEFT JOIN plans p ON p.id = d.plan_id
            WHERE d.id = $1""", device_id)
    if not row:
        return None
    if (row["client_uuid"] or "").strip():
        return row["client_uuid"]        # уже мигрирован (гонка) — идемпотентно
    short = await _gen_unique_device_id(conn, force_short=True)
    is_bypass = bool(row["is_bypass"])
    user_count = int(row["user_count"] or 1)
    # Квота обхода: при ротации (delete+recreate) её надо передать явно, иначе новый
    # клиент создаётся с totalGB=0 (=безлимит). Как в update_device_key.
    limits = _rotate_bypass_limits(
        is_bypass, user_count, row["quota_tiers"], row["data_quota_gb"], row["bonus_gb"])
    tariff = row["tariff"]
    sfilter = set(servers_filter) if servers_filter else None
    bypass_exits = None
    if is_bypass and sfilter is not None:
        origin_ids = await server_store.origin_server_ids(conn)
        bypass_exits = sfilter - set(origin_ids)
    try:
        if short_uuid.migration_is_multi(user_count):
            # Держим СТАРЫЙ длинный id живым под email(old) до переезда остальных.
            _l, old_failed = await xray_api.add_client_to_all_servers(
                device_id, short_uuid.email_old(email), tariff=tariff,
                servers_filter=sfilter, limits=limits,
                bypass_assigned_exits=bypass_exits)
            if old_failed:
                log.warning("short_uuid dev=%s: email(old) не создан на %s — отложено",
                            device_id, old_failed)
                return None
        _l, failed = await xray_api.update_client_uuid_on_all_servers(
            device_id, short, email, tariff=tariff,
            servers_filter=sfilter, limits=limits,
            bypass_assigned_exits=bypass_exits)
        if failed:
            log.warning("short_uuid dev=%s: ротация упала на %s — отложено",
                        device_id, failed)
            return None
    except Exception as e:  # noqa: BLE001
        log.warning("short_uuid dev=%s: миграция упала: %s — отложено", device_id, e)
        return None
    # Все ноды успешны → фиксируем client_uuid + инвалидируем кэши (sub_cache + key_string),
    # чтобы следующий /sub отдал короткий id.
    await conn.execute(
        "UPDATE devices SET client_uuid = $1, key_string = NULL, links_updated_at = NULL "
        "WHERE id = $2", short, device_id)
    try:
        await sub_cache.invalidate_device(device_id)
    except Exception as e:  # noqa: BLE001
        log.debug("short_uuid dev=%s: cache flush fail: %s", device_id, e)
    log.info("short_uuid dev=%s мигрирован на нодах: vless-id=%s (URL/device_id прежний)",
             device_id, short)
    return short


async def add_device(conn, user_id: int, name: str, os: str,
                     plan_id: int | None = None,
                     user_count: int | None = None, *,
                     free_days: int = 0, is_bonus: bool = False,
                     bonus_convert_plan_id: int | None = None,
                     bonus_until: datetime | None = None) -> dict:
    """Создаёт устройство. Возвращает {device_id, sub_url, plan, device_short}.

    user_count — число пользователей (тир) для МЕСЯЧНОГО обход-тарифа: цена
    берётся из сетки plan.price_tiers[user_count]. Для подневных тарифов
    игнорируется (там всегда 1). None → 1.

    Sprint 1.C: вся операция обёрнута в transaction + advisory lock на user_id.
    Это исключает race: два одновременных add_device от одного юзера будут
    сериализованы. Второй запрос увидит свежее состояние баланса/устройств,
    и проверка required корректно отработает.

    xray HTTP-вызовы тоже под lock'ом — это OK, потому что параллельность по
    другим юзерам не нарушена (advisory lock per-user_id). Sprint 4.A
    разделит DB-tx и xray-HTTP с очередью retry'ев, тогда lock-window
    станет короче.
    """
    name = validate_device_name(name)

    async with conn.transaction():
        await db.lock_user(conn, user_id)

        user = await conn.fetchrow(
            """SELECT user_id, balance_main, balance_bonus, user_short
               FROM users WHERE user_id = $1""",
            user_id,
        )
        if not user:
            raise DeviceError("Пользователь не найден")

        if plan_id is not None:
            # Подарок разрешён без выдачи постоянного доступа к приватному каталогу.
            if is_bonus and (free_days > 0 or bonus_until is not None):
                plan = await users_store.get_plan(conn, plan_id)
            else:
                plan = await users_store.selectable_plan(conn, plan_id, user_id)
            if not plan or not plan["is_active"]:
                raise DeviceError("Выбранный тариф недоступен")
        else:
            plan = await users_store.get_default_plan(conn)
            if not plan:
                raise DeviceError("Тарифов нет — обратитесь в поддержку")

        if plan.get("billing_period") == "term":
            raise DeviceError("Для этого тарифа оформите подписку на выбранный срок.")
        balance = float(user["balance_main"]) + float(user["balance_bonus"])
        # Phase 5: месячный (обход) тариф — разовое списание по СЕТКЕ ЦЕН тарифа
        # (price_tiers плана поверх business_settings), НЕ подневная pro-rata.
        # Тир = user_count (v1: 1; докупка юзеров — отдельно). expires_at ставим
        # ниже. Числа — из сетки, без хардкода. Подневный биллинг такие устройства
        # пропускает (_BULK_BILLING_SQL: billing_period='day').
        is_monthly = (plan.get("billing_period") == "month")
        prorate_now = utc_now()
        prorate_hours = 0
        monthly_user_count = max(1, int(user_count or 1))
        if is_monthly:
            grid = bypass.effective_tier_prices(
                plan.get("price_tiers"), bypass_settings.tier_prices())
            # Тир не задан / ниже БАЗОВОГО тира сетки → базовый (сетка ПРЕМИУМ с
            # дек-2026 начинается с 2 мест; хардкод «1» дал бы tier_unavailable).
            monthly_user_count = bypass.tier_for_new(monthly_user_count, grid)
            monthly_price = bypass.bypass_price(monthly_user_count, grid)
            if monthly_price is None:
                raise DeviceError(
                    "Тариф недоступен для этого числа устройств — выберите "
                    "другое количество или обратитесь в поддержку."
                )
            required = float(monthly_price)
        elif config.PRORATE_ENABLED:
            # Pro-rata: чтобы добавить устройство, требуем баланс ТОЛЬКО за остаток
            # дня нового устройства (полные часы до полуночи, округл. вниз). Старые
            # устройства уже оплачены прошлым биллингом.
            from stores import prorate as _prorate
            prorate_hours = _prorate.full_hours_until_midnight(prorate_now)
            required = _prorate.prorate_amount(
                float(plan["price_per_day"]), prorate_now,
                config.PRORATE_ROUND_STEP,
            )
        else:
            # PRORATE_ENABLED=False — старое требование (полный день всех устройств).
            existing_cost = await users_store.calculate_daily_cost(conn, user_id)
            required = round(existing_cost + float(plan["price_per_day"]), 2)
        # Бесплатная выдача (free_days>0 ИЛИ bonus_until — подарочный код с фикс. датой):
        # пробный доступ / промокод / подарок — БЕЗ списания, баланс не требуется. Иначе —
        # обычный гейт.
        is_free_grant = free_days > 0 or bonus_until is not None
        # Ленивая активация (эпик окт-2026): при флаге создаём БЕЗ списания и БЕЗ
        # гейта баланса — pro-rata остатка суток спишется при ПЕРВОМ /sub
        # (device_service.activate_device). Инвариант pending-состояния (activated_at
        # IS NULL): expires_at IS NULL → платная (спишем при /sub по billing_period),
        # expires_at задан → бесплатная выдача (free-клок от создания, списания нет).
        deferred = bool(config.DEFERRED_ACTIVATION_ENABLED)
        if not is_free_grant and not deferred and balance < required:
            raise InsufficientBalanceError(required, balance)

        device_id = await _gen_unique_device_id(conn)
        short_id = uuid.uuid4().hex[:4].upper()
        user_short = user["user_short"] or await users_store.ensure_user_short(conn, user_id)
        device_short = await users_store.allocate_device_short(conn, user_id)
        email = users_store.email_for_device(user_short, device_short)

        # Smart Routing: сет серверов, куда попадёт устройство. Пустой резолв =
        # у тарифа нет привязанных серверов/пулов. Это misconfiguration, а НЕ
        # сигнал «выдать все серверы»: раньше здесь был fallback на все active,
        # он маскировал ошибку и пускал устройство на чужие серверы. Теперь —
        # явная ошибка, servers_filter гарантированно непустой set.
        from stores import server_store  # локально: избегаем циклов при top-level import
        target_server_ids = await server_store.resolve_servers_for_plan(
            conn, plan["id"],
        )
        if not target_server_ids:
            raise DeviceError(
                "Тариф не имеет привязанных серверов — обратитесь к администратору."
            )
        servers_filter = set(target_server_ids)

        # Phase 5: BS/обход-тариф → провижн с квотой (totalGB=hard-stop, с учётом
        # per-тир override) и без IP-лимита (limitIp=0, обход по xHWID). Квота
        # реально ставится ТОЛЬКО на origin-мосту (`is_origin`) — на обычных нодах
        # набора лимит НЕ ставим (см. xray_api._limits_for_server).
        add_limits = _bypass_add_limits(plan, monthly_user_count)

        # Обход: exit-серверы (non-origin) этого устройства — чтобы на origin клиент
        # сел ТОЛЬКО на нужные from-cdn входы (авто-дубли + СВОБОДА), не на все.
        origin_ids = await server_store.origin_server_ids(conn)
        bypass_exits = servers_filter - set(origin_ids)

        raw_links: list[str] = []
        failed_ids: list[int] = []
        try:
            raw_links, failed_ids = await xray_api.add_client_to_all_servers(
                device_id, email, tariff=plan["name"],
                servers_filter=servers_filter, limits=add_limits,
                bypass_assigned_exits=bypass_exits,
            )
        except Exception as e:
            log.exception("add_client_to_all_servers failed: %s", e)
            raise DeviceError(f"Ошибка связи с VPN-серверами: {e}") from e
        if not raw_links:
            raise DeviceError("Ошибка связи с VPN-серверами. Попробуйте позже.")
        # Sprint 4.A: упавшие серверы — в retry-mesh, через час станет «зелёным»
        # без вмешательства юзера. Юзеру отдаём то что собрали.
        for sid in failed_ids:
            await xray_retry.enqueue_op(
                conn, "add", sid, email,
                client_uuid=device_id, tariff=plan["name"],
                error="initial add failed",
            )

        links_text = "\n".join(raw_links)

        # activated_at: NULL = pending (deferred, спишем при первом /sub),
        # NOW() = активна сразу (старое поведение, флаг off).
        activated_val = None if deferred else utc_now()
        await conn.execute(
            """INSERT INTO devices
                  (id, short_id, device_short, user_id, plan_id, plan_changed_at,
                   name, os, key_string,
                   assigned_server_ids, synced_server_ids, last_rebalanced_at,
                   activated_at)
               VALUES ($1, $2, $3, $4, $5, NOW(),
                       $6, $7, $8,
                       $9::int[], $9::int[], NOW(),
                       $10::timestamptz)""",
            device_id, short_id, device_short, user_id, plan["id"],
            name, os, links_text,
            list(servers_filter), activated_val,
        )
        if deferred and not is_free_grant:
            # Списание отложено до первого /sub → в «Добавлена» цену не пишем.
            _tx_price = "активируется при первом подключении"
        elif deferred and is_free_grant:
            _tx_price = (f"бесплатно до {bonus_until:%d.%m.%Y}" if bonus_until is not None
                         else f"бесплатно {free_days}д")
        else:
            _tx_price = (f"бесплатно до {bonus_until:%d.%m.%Y}" if bonus_until is not None
                         else f"бесплатно {free_days}д" if free_days > 0
                         else f"{required:.2f}₽/мес" if is_monthly
                         else f"{plan['price_per_day']:.2f}₽/день")
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description)
               VALUES ($1, 'action', $2, $3)""",
            user_id,
            f"Добавлена подписка {device_short}",
            f"ID {device_short} {name} ({os}, тариф {plan['name']} {_tx_price})",
        )
        if deferred:
            # Ленивая активация: списание / expires(платных) / unpause / recalc —
            # при ПЕРВОМ /sub (activate_device). Сейчас — только метаданные;
            # subscription_stopped НЕ трогаем (подписка ещё не активна),
            # activated_at уже NULL (см. INSERT). Инвариант pending: expires_at
            # задан → бесплатная, NULL → платная (спишем по billing_period).
            if is_free_grant:
                if bonus_until is not None:
                    free_expiry = bonus_until if bonus_until.tzinfo else bonus_until.replace(tzinfo=UTC)
                else:
                    free_expiry = stack_free_days(None, utc_now(), free_days)
                await conn.execute(
                    "UPDATE devices SET expires_at = $1, is_bonus = $2, "
                    "bonus_convert_plan_id = $3 WHERE id = $4",
                    free_expiry, bool(is_bonus),
                    (int(bonus_convert_plan_id) if bonus_convert_plan_id else None),
                    device_id,
                )
            elif is_monthly:
                await conn.execute(
                    "UPDATE devices SET user_count = $1 WHERE id = $2",
                    monthly_user_count, device_id,
                )
            # платная подневная — метаданных сверх INSERT нет.
        elif is_free_grant:
            # Бесплатная выдача (пробный доступ / промокод / подарок): БЕЗ списания.
            # expires_at = абсолютная дата (bonus_until, подарочный код) ИЛИ now+N дней.
            # Подневный биллинг ПРОПУСКАЕТ устройства с будущим expires_at (prepaid-гейт
            # в device_price И в norenew_off — оба CTE; фикс окт-2026: раньше norenew_off
            # НЕ проверял expires_at и паузил промо/триал с auto_renew=FALSE в первый
            # 00:00) → активно и бесплатно до срока ПРИ ЛЮБОМ auto_renew. Оставляем
            # дефолт TRUE: после expires_at устройство конвертируется в тариф-приёмник
            # (bonus_convert_plan_id, billing.convert_expired_bonus_devices) или входит
            # в биллинг; если юзер снял автопродление — после срока встанет на паузу.
            if bonus_until is not None:
                free_expiry = bonus_until if bonus_until.tzinfo else bonus_until.replace(tzinfo=UTC)
            else:
                free_expiry = stack_free_days(None, utc_now(), free_days)
            await conn.execute(
                "UPDATE devices SET expires_at = $1, is_bonus = $2, "
                "bonus_convert_plan_id = $3 WHERE id = $4",
                free_expiry, bool(is_bonus),
                (int(bonus_convert_plan_id) if bonus_convert_plan_id else None),
                device_id,
            )
            await conn.execute(
                "UPDATE users SET subscription_stopped = FALSE, "
                "subscription_stopped_at = NULL "
                "WHERE user_id = $1 AND COALESCE(subscription_stopped, FALSE) = TRUE",
                user_id,
            )
        elif is_monthly:
            # Месячная подписка: разовое списание по сетке + expires_at (тот же
            # день следующего месяца в 12:00; февраль/несуществующий день → +30д).
            # Подневный биллинг это устройство не трогает — продление раз в месяц
            # делает воркер sihabypass.
            if required > 0:
                await users_store.charge_activation(
                    conn, user_id, required,
                    "Активация подписки",
                    f"{device_short} — месячная подписка {plan['name']} "
                    f"{required:.2f}₽/мес",
                )
            # expires_at пишем в aware-UTC (timestamptz) — так же, как читает/
            # сравнивает месячный воркер (utc_now()); без наивной неоднозначности.
            # skip_first_day: сегодняшний день покупки НЕ входит в месяц (у месячного —
            # 30 дней без сегодняшнего, в отличие от дневного pro-rata).
            new_expiry = bypass.next_monthly_expiry(utc_now(), skip_first_day=True)
            await conn.execute(
                "UPDATE devices SET expires_at = $1, user_count = $2 WHERE id = $3",
                new_expiry, monthly_user_count, device_id,
            )
            await conn.execute(
                "UPDATE users SET subscription_stopped = FALSE, "
                "subscription_stopped_at = NULL "
                "WHERE user_id = $1 AND COALESCE(subscription_stopped, FALSE) = TRUE",
                user_id,
            )
        # Pro-rata списание за остаток дня нового устройства. Устройство активно
        # до ближайшего биллинга (00:00), там — обычный полный биллинг. НЕ зовём
        # maybe_resume: он пере-оценил бы fit по ПОЛНОЙ дневной цене и мог бы
        # тут же приостановить только что оплаченное устройство. Снимаем stopped
        # напрямую — в ЛК появилось активное устройство.
        elif config.PRORATE_ENABLED:
            if required > 0:
                await users_store.charge_activation(
                    conn, user_id, required,
                    "Активация подписки",
                    f"{device_short} — остаток дня ({prorate_hours} ч), тариф "
                    f"{plan['name']} {float(plan['price_per_day']):.2f}₽/день",
                )
            await conn.execute(
                "UPDATE users SET subscription_stopped = FALSE, "
                "subscription_stopped_at = NULL "
                "WHERE user_id = $1 AND COALESCE(subscription_stopped, FALSE) = TRUE",
                user_id,
            )
        else:
            # Старое поведение: guard гарантировал полный день → maybe_resume
            # безопасно снимет stopped и не приостановит устройства.
            await users_store.maybe_resume_subscription(conn, user_id)
        # denorm expires_at после списания/изменений — /sub и ЛК видят актуальное.
        # Для deferred пропускаем: pending-подписка не влияет на users.expires_at,
        # recalc сделает activate_device при первом /sub.
        if not deferred:
            await users_store.recalc_expires_at(conn, user_id)

        # REG-043 рефералка v2. Внутри той же tx, под lock_user(user_id)
        # который уже взят выше. Решаем что начислять / уведомлять:
        #   PROMO=True  → CPA-бонус инвайтеру за ПЕРВОЕ устройство реферала
        #                  (one-shot через флаг referral_first_device_bonus_given).
        #                  Уведомление notify_ref_cpa('first_device').
        #   PROMO=False → activation-уведомление инвайтеру (one-shot через
        #                  referral_activated_notified). CPA не платим.
        # Бонусное устройство (пробный/промо/подарок) НЕ считается «подключением»
        # реферала: не платим CPA инвайтеру и не отмечаем активацию — реальным
        # подключением остаётся первое ПЛАТНОЕ устройство (или первое пополнение).
        # ПАРТНЁРСКИЙ инвайтер (реферал пришёл по промокоду/ссылке партнёра) в
        # обычной реф-программе НЕ участвует — ему только 10% в сейф с пополнений.
        inv_row = None if is_bonus else await conn.fetchrow(
            """SELECT invited_by,
                      (SELECT COALESCE(is_partner, FALSE) FROM users i
                        WHERE i.user_id = u.invited_by) AS inviter_is_partner
                 FROM users u WHERE u.user_id = $1""",
            user_id,
        )
        inviter_id = inv_row["invited_by"] if inv_row else None
        if inv_row and bool(inv_row["inviter_is_partner"]):
            inviter_id = None  # партнёр — никаких обычных реф-бонусов/пушей
        cpa_device_granted = False
        activation_notify_needed = False
        ref_display_name = ""
        if inviter_id:
            # REG-047: display_name реферала (username/email/login) для
            # description в transactions и для пушей — никогда user_id.
            ref_display_name = await users_store.get_referral_display_name(
                conn, int(user_id),
            )
            if config.PROMO_MODE and config.CPA_FIRST_DEVICE_BONUS_RUB > 0:
                cpa_device_granted = await users_store.grant_referral_cpa_bonus(
                    conn,
                    inviter_id=int(inviter_id),
                    referral_id=int(user_id),
                    kind="first_device",
                    amount=float(config.CPA_FIRST_DEVICE_BONUS_RUB),
                    description=users_store.format_referral_phrase(
                        ref_display_name, "добавил первую подписку",
                    ),
                )
                if cpa_device_granted:
                    metrics.bonuses_granted_total.labels(
                        type="referral_cpa_device",
                    ).inc()
            elif not config.PROMO_MODE:
                activation_notify_needed = await users_store.mark_referral_activated(
                    conn, int(user_id),
                )

    metrics.devices_added_total.labels(plan_id=str(plan["id"])).inc()

    # Сетевые нотификации — вне transaction. Best-effort, не валим
    # add_device при сбое уведомления.
    if inviter_id and (cpa_device_granted or activation_notify_needed):
        try:
            from stores import notifications  # локально, чтобы избежать circular на старте
            if cpa_device_granted:
                await notifications.notify_ref_cpa(
                    int(inviter_id), int(user_id),
                    kind="first_device",
                    amount=float(config.CPA_FIRST_DEVICE_BONUS_RUB),
                    display_name=ref_display_name,
                )
            if activation_notify_needed:
                await notifications.notify_ref_activated(
                    int(inviter_id), int(user_id),
                    display_name=ref_display_name,
                )
        except Exception as e:
            log.warning("ref notification fail (inviter=%s, ref=%s, event=device): %s",
                        inviter_id, user_id, e)

    return {
        "device_id": device_id,
        "sub_url": await _sub_url(device_id, conn),
        "plan": plan,
        "device_short": device_short,
    }


async def activate_device(conn, device_id: str) -> dict:
    """Ленивая активация pending-подписки при ПЕРВОМ /sub (флаг
    DEFERRED_ACTIVATION_ENABLED). Под advisory-lock + re-check activated_at
    (без двойного списания в гонке двух /sub). Списывает pro-rata остатка суток
    (подневный) / цену по сетке (месячный) / 0 (free — expires уже стоит с
    создания), ставит activated_at=NOW(), снимает паузу, пишет в историю
    «Активирована подписка» (2-я запись на подписку). Денег не хватает → остаётся
    pending + пауза (is_paused=TRUE, xray не трогаем — /sub отдаёт lifeline);
    следующий /sub с деньгами активирует. Клиент провижен/enabled на xray ещё
    при создании, поэтому отдельного enable не нужно.

    Инвариант pending (см. add_device): expires_at задан → бесплатная выдача
    (списания нет), NULL → платная (считаем по billing_period). Возвращает
    {ok, activated|reason|already, amount, free} для /sub-хука и логов."""
    from stores import activation as _activation
    from stores import prorate as _prorate
    async with conn.transaction():
        dev = await conn.fetchrow(
            """SELECT d.id, d.user_id, d.device_short, d.short_id, d.name,
                      d.activated_at, d.expires_at, d.user_count, d.plan_id,
                      COALESCE(d.is_bonus, FALSE) AS is_bonus,
                      p.price_per_day, p.name AS plan_name,
                      p.billing_period, p.price_tiers
                 FROM devices d JOIN plans p ON p.id = d.plan_id
                WHERE d.id = $1 FOR UPDATE""",
            device_id,
        )
        if dev is None:
            return {"ok": False, "reason": "not_found"}
        if dev["activated_at"] is not None:
            return {"ok": True, "already": True}        # уже активна (повтор/гонка)
        user_id = int(dev["user_id"])
        await db.lock_user(conn, user_id)
        if await conn.fetchval("SELECT activated_at FROM devices WHERE id=$1",
                               device_id) is not None:
            return {"ok": True, "already": True}        # параллельный /sub успел
        is_monthly = (dev["billing_period"] == "month")
        # ⚠️ Бесплатно = is_bonus ИЛИ (expires стоит И тариф НЕ месячный). Платный
        # МЕСЯЧНЫЙ тоже имеет expires (а при Части-3-сбросе в pending — тем более) —
        # его бесплатным считать НЕЛЬЗЯ, иначе активируется даром. См. activation.
        is_free = _activation.is_free_activation(
            is_bonus=bool(dev["is_bonus"]),
            has_expiry=dev["expires_at"] is not None,
            is_monthly=is_monthly)
        now = utc_now()
        dshort = dev["device_short"] or dev["short_id"] or device_id[:8]
        if is_free:
            required = 0.0
        elif is_monthly:
            grid = bypass.effective_tier_prices(
                dev["price_tiers"], bypass_settings.tier_prices())
            required = _activation.activation_amount(
                is_monthly=True, price_per_day=0.0,
                user_count=int(dev["user_count"] or 1), now=now,
                prorate_enabled=config.PRORATE_ENABLED,
                prorate_step=config.PRORATE_ROUND_STEP, grid=grid)
            if required <= 0:                           # тир недоступен → не активируем даром
                await conn.execute(
                    "UPDATE devices SET is_paused=TRUE, paused_at=NOW() "
                    "WHERE id=$1 AND is_paused=FALSE", device_id)
                return {"ok": False, "reason": "tier_unavailable"}
        else:
            required = _activation.activation_amount(
                is_monthly=False, price_per_day=float(dev["price_per_day"] or 0),
                user_count=1, now=now, prorate_enabled=config.PRORATE_ENABLED,
                prorate_step=config.PRORATE_ROUND_STEP, grid=None)
        balance = float(await conn.fetchval(
            "SELECT (balance_main + balance_bonus)::float8 FROM users WHERE user_id=$1",
            user_id) or 0.0)
        if not _activation.can_activate(balance, required):
            await conn.execute(
                "UPDATE devices SET is_paused=TRUE, paused_at=NOW() "
                "WHERE id=$1 AND is_paused=FALSE", device_id)
            return {"ok": False, "reason": "insufficient",
                    "required": round(required, 2), "balance": round(balance, 2)}
        # --- активируем ---
        hours = (_prorate.full_hours_until_midnight(now)
                 if (not is_monthly and not is_free) else None)
        title, desc = _activation.activation_tx(
            dshort, dev["name"] or "", dev["plan_name"] or "", round(required, 2),
            is_monthly=is_monthly, hours=hours, is_free=is_free)
        if required > 0:
            await users_store.charge_activation(
                conn, user_id, required, title, desc,
                items=[{
                    "device_id": device_id, "device_short": dshort,
                    "device_name": dev["name"], "plan_id": dev["plan_id"],
                    "plan_name": dev["plan_name"],
                    "price_per_day": float(dev["price_per_day"] or 0),
                    "hours": hours, "amount": -round(required, 2),
                }])
        else:                                           # free/бонус — фиксируем активацию без списания
            await conn.execute(
                "INSERT INTO transactions (user_id, type, title, description) "
                "VALUES ($1, 'action', $2, $3)", user_id, title, desc)
        if is_monthly:
            new_exp = bypass.next_monthly_expiry(utc_now(), skip_first_day=True)
            await conn.execute("UPDATE devices SET expires_at=$1 WHERE id=$2",
                               new_exp, device_id)
        await conn.execute(
            "UPDATE devices SET activated_at=NOW(), is_paused=FALSE, paused_at=NULL "
            "WHERE id=$1", device_id)
        await conn.execute(
            "UPDATE users SET subscription_stopped=FALSE, subscription_stopped_at=NULL "
            "WHERE user_id=$1 AND COALESCE(subscription_stopped,FALSE)=TRUE", user_id)
        await users_store.recalc_expires_at(conn, user_id)
    return {"ok": True, "activated": True, "amount": round(required, 2),
            "free": is_free, "user_id": user_id, "device_short": dshort,
            "plan_name": dev["plan_name"] or "",
            "user_count": int(dev["user_count"] or 1)}


async def resume_device_on_sub(conn, device_id: str) -> dict:
    """Возобновление приостановленной АКТИВИРОВАННОЙ подписки при /sub (флаг
    DEFERRED_ACTIVATION_ENABLED). Зеркало `activate_device`, но для подписки, которую
    биллинг поставил на паузу (`is_paused=TRUE`, partial billing) ИЛИ остановил весь
    ЛК (`users.subscription_stopped`). Возобновляем ТОЛЬКО с ✓автопродлением (галочка):
    списываем pro-rata остатка суток (подневная) / месяц по сетке (месячная),
    снимаем паузу ЭТОЙ подписки, включаем клиента на xray. Денег не хватает → подписка
    остаётся на паузе (/sub отдаёт lifeline), возобновится при следующем /sub с деньгами.

    Правило «пробуждения» (activate vs resume vs none) — чистая `activation.sub_wake_action`
    (тест=бой), вызывается в хуке /sub; сюда попадаем только для 'resume'.

    ⚠️ ✗автопродление НЕ трогаем (юзер выключил сам → возврат только кнопкой
    «Возобновить»/тумблером, не по /sub). ГЛОБАЛЬНЫЙ стоп конвертим в per-device паузу:
    прочие активные (НЕ предоплаченные, НЕ бонусные, уже активированные) подписки юзера
    помечаем `is_paused=TRUE`, иначе снятое хелпером `subscription_stopped` открыло бы им
    /sub БЕСПЛАТНО. Каждая из них возобновится своим /sub. Под advisory-lock + re-check
    (без гонки двух параллельных /sub). Возвращает {ok, resumed|already|reason,...}."""
    from stores import activation as _activation
    from stores import billing as _billing
    async with conn.transaction():
        dev = await conn.fetchrow(
            """SELECT d.id, d.user_id, d.activated_at, d.expires_at, d.term_blocked,
                      COALESCE(d.is_bonus, FALSE) AS is_bonus,
                      COALESCE(d.is_paused, FALSE) AS is_paused,
                      COALESCE(d.auto_renew, TRUE) AS auto_renew,
                      COALESCE(p.billing_period, 'day') AS billing_period,
                      COALESCE(u.subscription_stopped, FALSE) AS stopped
                 FROM devices d JOIN users u ON u.user_id = d.user_id
                 LEFT JOIN plans p ON p.id = d.plan_id
                WHERE d.id = $1 FOR UPDATE OF d""",
            device_id,
        )
        if dev is None:
            return {"ok": False, "reason": "not_found"}
        if dev["term_blocked"]:
            return {"ok": False, "reason": "traffic_quota"}
        if dev["activated_at"] is None:
            return {"ok": False, "reason": "pending"}   # не наш путь → activate_device
        # БОНУС/пробные ведёт только sihabonus (конверсия/отключение) — НЕ /sub-резюм.
        if dev["is_bonus"]:
            return {"ok": True, "already": True, "reason": "bonus"}
        # ПРЕДОПЛАЧЕНО / оплачено до срока (daily-триал ИЛИ месячная с `expires_at` в
        # будущем) → подписка активна, списывать нельзя. Зеркало prepaid-гейта топап-
        # резюма (`billing.drop_prepaid_on_resume`, тест=бой): пустой список → prepaid.
        # Под глобальным стопом такая подписка оживёт сама, когда стоп снимет резюм
        # соседней истёкшей подписки (sibling-pause её не трогает — expires в будущем).
        if not _billing.drop_prepaid_on_resume(
                [{"expires_at": dev["expires_at"]}], utc_now()):
            return {"ok": True, "already": True, "reason": "prepaid"}
        user_id = int(dev["user_id"])
        await db.lock_user(conn, user_id)
        # re-check под локом (параллельный /sub / топап мог изменить состояние).
        st = await conn.fetchrow(
            "SELECT COALESCE(d.is_paused, FALSE) AS is_paused, "
            "       COALESCE(d.auto_renew, TRUE) AS auto_renew, "
            "       COALESCE(u.subscription_stopped, FALSE) AS stopped "
            "  FROM devices d JOIN users u ON u.user_id = d.user_id WHERE d.id = $1",
            device_id,
        )
        action = _activation.sub_wake_action(
            activated_at=dev["activated_at"], is_paused=bool(st["is_paused"]),
            stopped=bool(st["stopped"]), auto_renew=bool(st["auto_renew"]))
        if action != "resume":
            # already active (гонка) или ✗автопродление (возврат кнопкой) — no-op.
            return {"ok": True, "already": True, "action": action}
        was_stopped = bool(st["stopped"])
        device = await users_store.get_device_with_plan(conn, device_id)
        if not device:
            return {"ok": False, "reason": "not_found"}
        try:
            if str(dev["billing_period"]) == "month":
                react = await _reactivate_paused_device_monthly(
                    conn, user_id, device_id, device, set_ar=False)
            else:
                react = await _reactivate_paused_device_prorata(
                    conn, user_id, device_id, device)
        except InsufficientBalanceError as e:
            # Не хватает — подписка остаётся на паузе; /sub отдаст lifeline, оживёт
            # при следующем /sub с деньгами. Хелпер бросает ДО любых записей (баланс-
            # чек идёт перед его транзакцией) — глобальный стоп и прочие подписки НЕ
            # тронуты (sibling-pause ниже не выполнялся).
            return {"ok": False, "reason": "insufficient",
                    "required": round(float(e.required), 2),
                    "balance": round(float(e.balance), 2)}
        # Эта подписка возобновлена (хелпер снял её паузу + subscription_stopped +
        # enqueue xray enable). При ГЛОБАЛЬНОМ стопе держим прочие подписки на паузе
        # (глобаль→per-device): предикат = зеркало отбора подневного биллинга
        # (не предоплаченные expires>NOW, не бонус, уже активированные).
        if was_stopped:
            await conn.execute(
                "UPDATE devices SET is_paused = TRUE, paused_at = NOW() "
                " WHERE user_id = $1 AND id <> $2 "
                "   AND activated_at IS NOT NULL "
                "   AND COALESCE(is_paused, FALSE) = FALSE "
                "   AND COALESCE(is_bonus, FALSE) = FALSE "
                "   AND (expires_at IS NULL OR expires_at <= NOW())",
                user_id, device_id,
            )
            await users_store.recalc_expires_at(conn, user_id)
    return {"ok": True, "resumed": True,
            "charged": round(float(react.get("charged") or 0), 2),
            "monthly": str(dev["billing_period"]) == "month"}


async def add_debug_device(conn, plan_id: int, name: str = "debug",
                           os: str = "android") -> dict:
    """Создаёт «ничейный» DEBUG-ключ (is_debug=TRUE) под выбранным тарифом —
    для проверки выдачи /sub (по UA/приложению/ОС) из админки. Реально
    провижен на серверах тарифа (ссылки живые), но БЕЗ биллинга/списаний/
    рефералки/уведомлений (в отличие от add_device). Владелец — служебный
    debug-юзер. Возвращает {device_id, device_short, plan, sub_url, servers}."""
    user_id = await users_store.ensure_debug_user(conn)
    plan = await users_store.get_plan(conn, int(plan_id))
    if not plan:
        raise DeviceError("Тариф не найден")

    from stores import server_store  # локально: избегаем циклов
    target_server_ids = await server_store.resolve_servers_for_plan(conn, plan["id"])
    if not target_server_ids:
        raise DeviceError("У тарифа нет привязанных серверов — нечего провижить.")
    servers_filter = set(target_server_ids)

    device_id = await _gen_unique_device_id(conn)
    short_id = uuid.uuid4().hex[:4].upper()
    user_short = await users_store.ensure_user_short(conn, user_id)
    device_short = await users_store.allocate_device_short(conn, user_id)
    email = users_store.email_for_device(user_short, device_short)

    add_limits = _bypass_add_limits(plan, 1)  # debug-устройство: тир 1

    origin_ids = await server_store.origin_server_ids(conn)
    bypass_exits = servers_filter - set(origin_ids)

    raw_links, failed_ids = await xray_api.add_client_to_all_servers(
        device_id, email, tariff=plan["name"],
        servers_filter=servers_filter, limits=add_limits,
        bypass_assigned_exits=bypass_exits,
    )
    if not raw_links:
        raise DeviceError("Ошибка связи с VPN-серверами. Попробуйте позже.")
    links_text = "\n".join(raw_links)

    await conn.execute(
        """INSERT INTO devices
              (id, short_id, device_short, user_id, plan_id, plan_changed_at,
               name, os, key_string,
               assigned_server_ids, synced_server_ids, last_rebalanced_at, is_debug)
           VALUES ($1, $2, $3, $4, $5, NOW(),
                   $6, $7, $8,
                   $9::int[], $9::int[], NOW(), TRUE)""",
        device_id, short_id, device_short, user_id, plan["id"],
        name, os, links_text, list(servers_filter),
    )
    return {
        "device_id": device_id,
        "device_short": device_short,
        "plan": plan["name"],
        "sub_url": await _sub_url(device_id, conn),
        "servers": sorted(servers_filter),
        "failed_servers": sorted(failed_ids or []),
    }


async def delete_device(conn, user_id: int, device_id: str) -> None:
    user_short = await conn.fetchval("SELECT user_short FROM users WHERE user_id = $1", user_id)
    drow = await conn.fetchrow(
        "SELECT device_short, panel_email FROM devices WHERE id = $1 AND user_id = $2",
        device_id, user_id,
    )
    if not drow or not drow["device_short"]:
        raise DeviceError("Устройство не найдено")
    device_short = drow["device_short"]

    # Перед удалением фиксируем последний дельта-снимок: с прошлого cron-сбора
    # юзер мог накатить ещё трафика, а ON DELETE CASCADE сейчас сотрёт
    # snapshots вместе с устройством.
    if user_short:
        email = drow.get("panel_email") or users_store.email_for_device(user_short, device_short)
        await _capture_device_traffic_now(conn, device_id, user_id, email)

    async with conn.transaction():
        await conn.execute(
            "DELETE FROM devices WHERE id = $1 AND user_id = $2",
            device_id, user_id,
        )
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description)
               VALUES ($1, 'action', $2, $3)""",
            user_id, f"Удалена подписка {device_short}", f"ID {device_short}",
        )
        # daily_cost упал → больше дней до конца. Пересчёт денорм expires_at.
        await users_store.recalc_expires_at(conn, user_id)
        # daily_cost упал → баланса могло стать достаточно. Снимаем
        # subscription_stopped / возвращаем приостановленные устройства,
        # если баланс теперь их покрывает (partial billing resume).
        await users_store.maybe_resume_subscription(conn, user_id)

    # Sprint 3.C: чистим Redis-кеш /sub и ZSET IP'ов этого устройства.
    await sub_cache.invalidate_device(device_id)

    metrics.devices_deleted_total.inc()
    if user_short and device_short:
        email = drow.get("panel_email") or users_store.email_for_device(user_short, device_short)
        try:
            failed_ids = await xray_api.remove_client_by_email(email)
            # Sprint 4.A: упавшие — в retry, чтобы клиент-зомби не остался.
            for sid in (failed_ids or []):
                await xray_retry.enqueue_op(
                    conn, "remove", sid, email,
                    error="initial remove failed",
                )
        except Exception as e:
            log.warning("xray remove failed (БД уже чистая): %s", e)


async def request_delete(conn, user_id: int, device_id: str) -> dict:
    """Удаление подписки с защитой оплаченного периода (единый путь бота и ЛК).

    Решение — чистая `delete_decision(is_paused, activated)`:
      • immediate (на паузе / не активирована pending) → удаляем СРАЗУ (`delete_device`):
        деньги не списывались или подписка уже не работает — терять нечего;
      • deferred (активная оплаченная) → НЕ удаляем сразу: `auto_renew=FALSE` +
        `delete_on_expiry=TRUE`. Подписка доживает оплаченный период (сутки/месяц) и
        удаляется в ближайшем биллинге (daily `run_billing` / monthly `sihabypass`).
        xray НЕ трогаем — подписка продолжает работать до конца оплаченного периода.

    Возврат `{deferred, billing_period, expires_at}` — для текста ответа юзеру."""
    row = await conn.fetchrow(
        """SELECT COALESCE(d.is_paused, FALSE) AS is_paused,
                  d.activated_at, d.expires_at,
                  COALESCE(p.billing_period, 'day') AS billing_period
             FROM devices d LEFT JOIN plans p ON p.id = d.plan_id
            WHERE d.id = $1 AND d.user_id = $2""",
        device_id, int(user_id),
    )
    if not row:
        raise DeviceError("Устройство не найдено")
    if await conn.fetchval("SELECT 1 FROM subscriptions WHERE device_id=$1", device_id):
        raise DeviceError("Подписка на срок автоматически остановится без продления.")
    activated = row["activated_at"] is not None
    if delete_decision(bool(row["is_paused"]), activated) == "immediate":
        await delete_device(conn, user_id, device_id)
        return {"deferred": False, "billing_period": row["billing_period"],
                "expires_at": row["expires_at"]}
    await conn.execute(
        "UPDATE devices SET auto_renew = FALSE, delete_on_expiry = TRUE "
        "WHERE id = $1 AND user_id = $2",
        device_id, int(user_id),
    )
    return {"deferred": True, "billing_period": row["billing_period"],
            "expires_at": row["expires_at"]}


# Дочерние таблицы с FK на devices.id БЕЗ ON UPDATE CASCADE — чистим ДО смены
# devices.id при ротации ключа (иначе UPDATE упирается в FK). Имена — доверенные
# константы (в SQL идут форматом, не пользовательский ввод). Добавляешь новую
# таблицу с device_id-FK на devices.id → добавь её сюда (тест это проверяет).
_ROTATE_FK_CLEAR_TABLES = ("device_ip_log", "device_hwids", "device_hwid_blocks")


async def update_device_key(conn, user_id: int, device_id: str) -> dict:
    """Reissue the public link without changing the subscription primary key."""
    from stores import slots
    sid = await conn.fetchval("SELECT id FROM subscriptions WHERE device_id=$1 AND user_id=$2 AND slot_mode",device_id,user_id)
    if sid:
        await slots.rotate(conn,user_id,sid,f"user:{user_id}",replace_link=True)
        return {"new_device_id":device_id,"sub_url":await _sub_url(device_id,conn)}
    row = await conn.fetchrow(
        """SELECT d.id, d.panel_email, d.device_short, d.short_id, d.plan_id, u.user_short,
                  COALESCE(p.is_bypass, FALSE) AS is_bypass,
                  p.data_quota_gb, p.quota_tiers,
                  COALESCE(d.user_count, 1) AS user_count,
                  COALESCE(d.data_quota_gb_bonus, 0) AS bonus_gb,
                  d.client_uuid
           FROM devices d JOIN users u ON u.user_id = d.user_id
           LEFT JOIN plans p ON p.id = d.plan_id
           WHERE d.id = $1 AND d.user_id = $2""",
        device_id, user_id,
    )
    if not row:
        raise DeviceError("Устройство не найдено")
    # Квота bypass-устройства: на ротации (delete+recreate) её надо передать явно,
    # иначе новый клиент создаётся с totalGB=0 (=безлимит) — боевой баг «после обновить
    # ключ лимит бесконечный». Ставится только на origin (xray_api._limits_for_server).
    rotate_limits = _rotate_bypass_limits(
        row["is_bypass"], row["user_count"], row["quota_tiers"],
        row["data_quota_gb"], row["bonus_gb"],
    )

    user_short = row["user_short"] or await users_store.ensure_user_short(conn, user_id)
    device_short = row["device_short"] or await users_store.ensure_device_short(
        conn, device_id, user_id,
    )

    new_device_id = await _gen_unique_device_id(conn)
    email = row.get("panel_email") or users_store.email_for_device(user_short, device_short)
    # Эффективный ТЕКУЩИЙ vless-id клиента на нодах: у мигрированного устройства
    # (ленивый short_uuid) нода держит client_uuid (HEX12), а device_id/URL ещё длинный.
    # Ротируем именно с него (иначе legacy-путь искал бы клиента по несуществующему id).
    old_uuid = row["client_uuid"] or device_id
    # REG-055: rotate тоже должен уважать Smart Routing тарифа. update_client_uuid_
    # on_all_servers без фильтра пересоздаёт клиента на всех active-серверах,
    # что даёт ту же утечку что и рефреш /sub.
    from stores import server_store  # локально: избегаем циклов
    servers_filter: set[int] | None = None
    if row["plan_id"]:
        target_ids = await server_store.resolve_servers_for_plan(
            conn, int(row["plan_id"]),
        )
        servers_filter = set(target_ids) if target_ids else set()
        if not servers_filter:
            raise DeviceError(
                "Тариф не имеет привязанных серверов — обратитесь к администратору."
            )
    # Фиксируем дельту до ротации: счётчики на панели сбросятся при
    # update_client_uuid_on_all_servers, и без snapshot'а трафик с
    # прошлого cron-сбора потерялся бы.
    # Sprint 4.A.3 fix: capture идёт sequential — нельзя параллелить с
    # другими операциями использующими тот же `conn` (asyncpg connection
    # не concurrency-safe, даст InterfaceError). Best-effort: даже если
    # capture упал (например asyncpg state поломан), update должен идти.
    try:
        await _capture_device_traffic_now(conn, device_id, user_id, email)
    except Exception as e:
        log.warning("capture_device_traffic_now failed: %s — продолжаем без снимка", e)
    # Defensive init: если update_client_uuid_on_all_servers бросит до
    # возврата, failed_ids останется пустым списком — не "unbound".
    raw_links: list[str] = []
    failed_ids: list[int] = []
    # Обход: exit-серверы устройства — на origin пересоздать клиента только на
    # нужных from-cdn входах (авто-дубли + СВОБОДА), не на всех.
    bypass_exits = None
    if servers_filter is not None:
        _origin_ids = await server_store.origin_server_ids(conn)
        bypass_exits = servers_filter - set(_origin_ids)
    try:
        raw_links, failed_ids = await xray_api.update_client_uuid_on_all_servers(
            old_uuid, new_device_id, email,
            servers_filter=servers_filter,
            limits=rotate_limits,
            bypass_assigned_exits=bypass_exits,
        )
    except Exception as e:
        log.exception("update_client_uuid_on_all_servers failed")
        raise DeviceError(f"Ошибка связи с VPN-серверами: {e}") from e
    # Sprint 4.A: упавшие серверы догонят retry-mesh (через минуту сервер
    # будет с новым UUID, юзеру vless с него подтянется при /sub).
    for sid in failed_ids:
        await xray_retry.enqueue_op(
            conn, "update_uuid", sid, email,
            client_uuid=new_device_id, old_uuid=old_uuid,
            error="initial update_uuid failed",
        )
    if not raw_links:
        raise DeviceError("Ошибка связи с VPN-серверами.")

    links_text = "\n".join(raw_links)
    async with conn.transaction():
        # Ротация меняет devices.id (UPDATE ниже). Дочерние таблицы с FK на
        # devices.id (без ON UPDATE CASCADE) блокируют UPDATE, пока ссылаются на
        # старый id — их чистим ДО смены id. Это верно и по смыслу: ротация ключа
        # обнуляет привязки устройства (IP-счётчик и N-HWID замок; для суточных
        # hwid=NULL ставится в самом UPDATE ниже). Единый список
        # _ROTATE_FK_CLEAR_TABLES — регресс-тест следит, что device_hwids здесь
        # (боевой баг: «violates device_hwids_device_id_fkey» на «обновить ключ»
        # у месячных СВОБОДА-устройств с закреплённым hwid).
        for _tbl in _ROTATE_FK_CLEAR_TABLES:
            await conn.execute(
                f"DELETE FROM {_tbl} WHERE device_id = $1", device_id,
            )
        # 8.3: если Smart Routing прогнала фильтр — фиксируем актуальный
        # набор в assigned_server_ids (rebalance-cron доверяет этой колонке
        # как источнику правды). 8.3.3: synced := assigned тоже — ротация
        # ключа не меняет набор серверов, старый UUID удалён из всех через
        # update_client_uuid_on_all_servers, значит клиент физически там
        # где мы его считаем.
        if servers_filter is not None:
            await conn.execute(
                """UPDATE devices
                      SET id = $1,
                          key_string = $2,
                          assigned_server_ids = $3::int[],
                          synced_server_ids   = $3::int[],
                          last_rebalanced_at = NOW(),
                          client_uuid = NULL,
                          hwid = NULL, hwid_bound_at = NULL,
                          sub_front_id = NULL, sub_edge_domain_id = NULL,
                          app_name = NULL, device_os = NULL, device_model = NULL
                    WHERE id = $4 AND user_id = $5""",
                new_device_id, links_text, list(servers_filter),
                device_id, user_id,
            )
        else:
            await conn.execute(
                """UPDATE devices
                      SET id = $1, key_string = $2,
                          client_uuid = NULL,
                          hwid = NULL, hwid_bound_at = NULL,
                          sub_front_id = NULL, sub_edge_domain_id = NULL,
                          app_name = NULL, device_os = NULL, device_model = NULL
                    WHERE id = $3 AND user_id = $4""",
                new_device_id, links_text, device_id, user_id,
            )
        _dshort = device_short or row['short_id']
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description)
               VALUES ($1, 'action', $2, $3)""",
            user_id, f"Обновлён ключ {_dshort}", f"ID {_dshort}",
        )

    # Sprint 3.C: старый device_id больше не существует — чистим кеш и
    # IP-ZSET (счётчик и так сброшен DELETE-ом выше в device_ip_log).
    await sub_cache.invalidate_device(device_id)

    metrics.devices_key_rotated_total.inc()
    return {"new_device_id": new_device_id,
            "sub_url": await _sub_url(new_device_id, conn)}


async def rename_device(conn, user_id: int, device_id: str, new_name: str) -> None:
    new_name = validate_device_name(new_name)
    await conn.execute(
        "UPDATE devices SET name = $1 WHERE id = $2 AND user_id = $3",
        new_name, device_id, user_id,
    )


async def _resync_device_plan_servers(conn, user_id: int, device_id: str,
                                      new_plan: dict) -> None:
    """Детерминированный ресинк серверов устройства под НОВЫЙ тариф (после смены):
    провижн клиента на ВСЕ серверы нового тарифа + снятие с прочих + свежие ссылки
    + сброс sub-кэша. Idempotent (add на уже существующего клиента — no-op в панели).
    Даёт /sub сразу отдать новый тариф (в отличие от diff-ребаланса, который мог
    не добавить клиента на сервер, считая его уже там)."""
    from stores import server_store  # локально: избегаем циклов
    row = await conn.fetchrow(
        """SELECT d.panel_email, d.device_short, d.short_id, d.assigned_server_ids,
                  d.synced_server_ids, COALESCE(d.user_count, 1) AS user_count,
                  u.user_short
             FROM devices d JOIN users u ON u.user_id = d.user_id
            WHERE d.id = $1 AND d.user_id = $2""",
        device_id, user_id,
    )
    if not row:
        return
    user_short = row["user_short"] or await users_store.ensure_user_short(conn, user_id)
    device_short = row["device_short"] or await users_store.ensure_device_short(
        conn, device_id, user_id,
    )
    email = row.get("panel_email") or users_store.email_for_device(user_short, device_short)

    new_ids = await server_store.resolve_servers_for_plan(conn, int(new_plan["id"]))
    if not new_ids:
        # Тариф без биндингов — не трогаем провижн, но кэш чистим (UI покажет смену).
        await sub_cache.invalidate_device(device_id)
        return
    new_set = set(new_ids)

    # BS/обход-тариф → провижн с квотой (totalGB hard-stop, с учётом per-тир
    # override по текущему user_count устройства), limitIp=0; иначе обычно.
    add_limits = _bypass_add_limits(new_plan, int(row["user_count"] or 1))

    origin_ids = await server_store.origin_server_ids(conn)
    bypass_exits = new_set - set(origin_ids)

    # vless-id на нодах = COALESCE(client_uuid, device_id) — мигрированный короткий id
    # не должен вернуться к длинному device_id при смене тарифа (ре-провижн).
    vless_id = await _effective_vless_id(conn, device_id)
    raw_links, failed_ids = await xray_api.add_client_to_all_servers(
        vless_id, email, tariff=new_plan["name"],
        servers_filter=new_set, limits=add_limits,
        bypass_assigned_exits=bypass_exits,
    )
    for sid in failed_ids:
        await xray_retry.enqueue_op(
            conn, "add", sid, email, client_uuid=vless_id,
            tariff=new_plan["name"], error="plan_change re-provision failed",
        )
    # Снимаем клиента с серверов, которых в новом тарифе нет (старый assigned/synced).
    old = {int(x) for x in (row["assigned_server_ids"] or [])} | \
          {int(x) for x in (row["synced_server_ids"] or [])}
    to_remove = old - new_set
    if to_remove:
        try:
            await xray_api.remove_client_by_email(email, servers_filter=to_remove)
        except Exception as e:  # best-effort: reconcile/GC доснимет
            log.warning("plan_change: снятие со старых серверов %s не удалось: %s",
                        sorted(to_remove), e)

    if raw_links:
        await conn.execute(
            """UPDATE devices
                  SET key_string = $1, links_updated_at = NOW(),
                      assigned_server_ids = $2::int[],
                      synced_server_ids   = $2::int[],
                      last_rebalanced_at = NOW()
                WHERE id = $3""",
            "\n".join(raw_links), list(new_set), device_id,
        )
    else:
        # Ссылки не собрались (панели молчат) — assigned всё равно фиксируем,
        # /sub при рефреше довыгребет.
        await conn.execute(
            """UPDATE devices
                  SET assigned_server_ids = $1::int[],
                      synced_server_ids   = $1::int[],
                      last_rebalanced_at = NOW()
                WHERE id = $2""",
            list(new_set), device_id,
        )
    await sub_cache.invalidate_device(device_id)


async def change_device_plan(conn, user_id: int, device_id: str, new_plan_id: int) -> dict:
    """Меняет тариф (только на СТАРШИЙ). Возвращает новый plan."""
    device = await users_store.get_device_with_plan(conn, device_id)
    if not device or device["user_id"] != user_id:
        raise DeviceError("Устройство не найдено")

    if device.get("term_blocked"):
        raise DeviceError("Лимит трафика исчерпан")
    new_plan = await users_store.selectable_plan(conn, new_plan_id, user_id)
    if not new_plan or not new_plan["is_active"]:
        raise DeviceError("Тариф недоступен")
    if new_plan.get("billing_period") == "term" or await conn.fetchval(
            "SELECT EXISTS(SELECT FROM subscriptions WHERE device_id=$1)",device_id):
        raise DeviceError("Смена тарифа доступна через продление подписки.")
    if new_plan["id"] == device["plan_id"]:
        raise DeviceError("Этот тариф уже выбран")

    from stores import prorate as _prorate
    _dshort = device.get('device_short') or device.get('short_id') or device_id[:8]

    # ── Смена подневного → МЕСЯЧНЫЙ (обход/СВОБОДА) — та же ссылка (device_id не
    # меняется, клиент НЕ переимпортирует; /sub пере-рендерит новый тариф сам) ──
    # Разово списываем МЕСЯЦ по сетке цен тарифа (тир 1) + expires_at на месяц —
    # ровно как add_device для месячного. Подневный биллинг это устройство больше
    # не трогает (billing_period='month'), продление — воркер sihabypass.
    if new_plan.get("billing_period") == "month":
        reason = _prorate.monthly_switch_blocked(
            device.get("billing_period"), "month")
        if reason:
            raise DeviceError(reason)
        grid = bypass.effective_tier_prices(
            new_plan.get("price_tiers"), bypass_settings.tier_prices())
        # БАЗОВЫЙ тир сетки (не хардкод «1»: у ПРЕМИУМ база = 2 места);
        # докупка мест — кнопкой отдельно.
        m_user_count = bypass.tier_for_new(None, grid)
        monthly_price = bypass.bypass_price(m_user_count, grid)
        if monthly_price is None:
            raise DeviceError("Тариф недоступен — обратитесь в поддержку.")
        required = float(monthly_price)
        bal = float(await conn.fetchval(
            "SELECT (balance_main + balance_bonus)::float8 FROM users WHERE user_id = $1",
            user_id) or 0.0)
        if bal < required:
            raise InsufficientBalanceError(required, bal)
        async with conn.transaction():
            # is_paused=FALSE: месяц оплачен → устройство активно (если было на паузе).
            await conn.execute(
                "UPDATE devices SET plan_id = $1, plan_changed_at = NOW(), "
                "is_paused = FALSE, user_count = $2 WHERE id = $3",
                new_plan["id"], m_user_count, device_id)
            await conn.execute(
                """INSERT INTO transactions (user_id, type, title, description)
                   VALUES ($1, 'action', $2, $3)""",
                user_id,
                f"Смена тарифа {_dshort}: {device['plan_name'] or '—'} → "
                f"{new_plan['name']} (месячный)",
                f"{required:.2f}₽/мес")
            if required > 0:
                await users_store.charge_activation(
                    conn, user_id, required, "Смена на месячный тариф",
                    f"{_dshort} — {new_plan['name']} {required:.2f}₽/мес")
            # expires_at — aware-UTC, как читает воркер sihabypass. skip_first_day:
            # сегодняшний день не входит в месяц (см. add_device).
            new_expiry = bypass.next_monthly_expiry(utc_now(), skip_first_day=True)
            await conn.execute(
                "UPDATE devices SET expires_at = $1 WHERE id = $2",
                new_expiry, device_id)
            # Снимаем user-level subscription_stopped (иначе /sub отдавал бы stub даже
            # для только что оплаченного месячного устройства) — как в add_device.
            await conn.execute(
                "UPDATE users SET subscription_stopped = FALSE, "
                "subscription_stopped_at = NULL "
                "WHERE user_id = $1 AND COALESCE(subscription_stopped, FALSE) = TRUE",
                user_id)
            await users_store.recalc_expires_at(conn, user_id)
        # Новый (месячный) тариф = новый набор серверов + квота totalGB. Ресинк
        # детерминированно перепровижнивает клиента (та же ссылка) + ставит limits.
        try:
            await _resync_device_plan_servers(conn, user_id, device_id, new_plan)
        except Exception as e:
            log.warning("ресинк после смены на месячный не удался (%s): %s — "
                        "чищу sub-кэш", device_id, e)
            await sub_cache.invalidate_device(device_id)
        metrics.devices_plan_changed_total.labels(
            old_plan_id=str(device.get("plan_id") or "none"),
            new_plan_id=str(new_plan["id"])).inc()
        return new_plan

    # ── Подневный → подневный: только на СТАРШИЙ (дороже). На младший — новое
    # устройство. (Месячный → любой — обрабатывается выше / не поддерживается.) ──
    old_price = float(device.get("plan_price") or 0.0)
    new_price = float(new_plan["price_per_day"])
    if _prorate.is_downgrade(old_price, new_price):
        raise DeviceError(
            "Перейти на младший нельзя в связи с техническими ограничениями."
        )
    # Pro-rata доплата за остаток дня (апгрейд АКТИВНОГО устройства): списываем
    # (new − old) × полные часы до полуночи / 24, округл. вниз. Paused-устройство
    # не заряжаем (новая цена вступит на след. биллинге). Требуем баланс ≥ доплаты.
    surcharge = 0.0
    if config.PRORATE_ENABLED and new_price > old_price and not device.get("is_paused"):
        surcharge = _prorate.prorate_amount(
            new_price - old_price, utc_now(), config.PRORATE_ROUND_STEP,
        )
        if surcharge > 0:
            bal = float(await conn.fetchval(
                "SELECT (balance_main + balance_bonus)::float8 "
                "FROM users WHERE user_id = $1", user_id,
            ) or 0.0)
            if bal < surcharge:
                raise InsufficientBalanceError(surcharge, bal)

    async with conn.transaction():
        await conn.execute(
            "UPDATE devices SET plan_id = $1, plan_changed_at = NOW() WHERE id = $2",
            new_plan["id"], device_id,
        )
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description)
               VALUES ($1, 'action', $2, $3)""",
            user_id,
            f"Смена тарифа {_dshort}: "
            f"{device['plan_name'] or '—'} → {new_plan['name']}",
            f"{new_plan['price_per_day']:.2f}₽/день",
        )
        # Pro-rata доплата за остаток дня (апгрейд активного устройства).
        if surcharge > 0:
            await users_store.charge_activation(
                conn, user_id, surcharge,
                "Доплата за апгрейд тарифа",
                f"{_dshort}: {device['plan_name'] or '—'} → {new_plan['name']}, "
                f"остаток дня",
            )
        # daily_cost изменился (новая цена за этот девайс) → recalc expires_at.
        await users_store.recalc_expires_at(conn, user_id)

    # Новый тариф = новый набор серверов. /sub НЕ ребалансит на каждый запрос
    # (assigned — источник правды), поэтому без явного ресинка серверы старого
    # тарифа висели до ручного «Обновить ключ». ДЕТЕРМИНИРОВАННО перепровижниваем:
    # клиент добавляется на ВСЕ серверы нового тарифа (idempotent), снимается с
    # серверов, которых в новом тарифе нет, assigned=synced=новый набор, свежие
    # ссылки, sub-кэш сброшен → /sub (plain и JSON) отдаёт новый тариф сразу.
    # Не полагаемся на diff-эвристику rebalance (to_add = new − assigned|synced),
    # которая могла НЕ провижнить клиента на новый сервер, если считала его уже
    # там (баг «сервера не подгрузились при смене на JSON-тариф»).
    try:
        await _resync_device_plan_servers(conn, user_id, device_id, new_plan)
    except Exception as e:
        log.warning("ресинк серверов после смены тарифа не удался (%s): %s — "
                    "чищу sub-кэш, /sub довыгребет сам", device_id, e)
        await sub_cache.invalidate_device(device_id)

    metrics.devices_plan_changed_total.labels(
        old_plan_id=str(device.get("plan_id") or "none"),
        new_plan_id=str(new_plan["id"]),
    ).inc()
    return new_plan


async def change_user_count(conn, user_id: int, device_id: str,
                            new_count: int) -> dict:
    """Меняет число пользователей (тир) месячного обход-устройства. Возврат
    {user_count, charged}. Апгрейд тира → доплата разницы по сетке (полная, не
    pro-rata: доступ до конца оплаченного месяца), понижение → без возврата,
    вступает сразу. Цена — из сетки тарифа (без хардкода)."""
    new_count = max(1, int(new_count or 1))
    row = await conn.fetchrow(
        """SELECT d.id, d.user_id, d.panel_email, d.device_short, d.short_id,
                  COALESCE(d.user_count, 1) AS user_count, d.plan_id,
                  COALESCE(d.data_quota_gb_bonus, 0) AS bonus,
                  COALESCE(p.billing_period, 'day') AS billing_period,
                  COALESCE(p.is_bypass, FALSE) AS is_bypass,
                  p.name AS plan_name, p.price_tiers, p.quota_tiers,
                  p.data_quota_gb, u.user_short
             FROM devices d
             LEFT JOIN plans p ON p.id = d.plan_id
             JOIN users u ON u.user_id = d.user_id
            WHERE d.id = $1 AND d.user_id = $2""",
        device_id, user_id,
    )
    if not row:
        raise DeviceError("Устройство не найдено")
    if row["billing_period"] != "month":
        raise DeviceError("Число устройств меняется только у месячного тарифа")
    old_count = int(row["user_count"] or 1)
    if new_count == old_count:
        raise DeviceError("Это количество уже выбрано")

    grid = bypass.effective_tier_prices(
        users_store._parse_price_tiers(row["price_tiers"]),
        bypass_settings.tier_prices(),
    )
    new_price = bypass.bypass_price(new_count, grid)
    old_price = bypass.bypass_price(old_count, grid)
    if new_price is None:
        raise DeviceError(
            "Это количество устройств недоступно для тарифа — выберите другое."
        )

    _dshort = row["device_short"] or row["short_id"] or device_id[:8]
    charged = 0.0
    surcharge = 0.0
    # Апгрейд: доплата разницы (полная — доступ до конца оплаченного месяца).
    if old_price is not None and float(new_price) > float(old_price):
        surcharge = round(float(new_price) - float(old_price), 2)

    async with conn.transaction():
        if surcharge > 0:
            bal = float(await conn.fetchval(
                "SELECT (balance_main + balance_bonus)::float8 "
                "FROM users WHERE user_id = $1", user_id,
            ) or 0.0)
            if bal < surcharge:
                raise InsufficientBalanceError(surcharge, bal)
            charged = await users_store.charge_activation(
                conn, user_id, surcharge,
                "Изменение числа устройств",
                f"{_dshort}: {old_count} → {new_count} устр., "
                f"тариф {row['plan_name'] or '—'}",
            )
        await conn.execute(
            "UPDATE devices SET user_count = $1 WHERE id = $2",
            new_count, device_id,
        )
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description)
               VALUES ($1, 'action', $2, $3)""",
            user_id,
            f"Число устройств {_dshort}: {old_count} → {new_count}",
            (f"Доплата {surcharge:.2f}₽" if surcharge > 0
             else "Без доплаты (понижение вступает сразу)"),
        )
    # Если у тарифа per-тир override квоты и он реально меняет totalGB при смене N —
    # переставить квоту на origin-мосту IN-PLACE (clients/update, БЕЗ delete+recreate
    # → счётчик used сохраняется; раньше remove+add обнулял трафик — боевой баг).
    # Best-effort: сбой панели не откатывает смену тира (досинкается провижном).
    if config.SUB_CDN_ENABLED and row["is_bypass"] and row["user_short"] and (
        row["device_short"] or row["short_id"]
    ):
        qtiers = users_store._parse_price_tiers(row["quota_tiers"])
        old_gb = bypass.tier_quota_gb(old_count, qtiers, row["data_quota_gb"])
        new_gb = bypass.tier_quota_gb(new_count, qtiers, row["data_quota_gb"])
        if new_gb != old_gb:
            from stores import server_store
            email = row.get("panel_email") or users_store.email_for_device(
                row["user_short"], row["device_short"] or row["short_id"])
            try:
                origin_ids = await server_store.origin_server_ids(conn)
                if origin_ids:
                    await xray_api.update_client_limits_on_all_servers(
                        email, bypass.bypass_limits(new_gb, row["bonus"]),
                        servers_filter=origin_ids)
            except Exception as e:
                log.warning("change_user_count quota update fail dev=%s: %s",
                            device_id, e)
    # Кэш подписки — на будущее (лимиты/скорость зависят от N); хвид-кап (=user_count)
    # применяется в /sub из свежей БД.
    await sub_cache.invalidate_device(device_id)
    return {"user_count": new_count, "charged": charged}


async def _reactivate_paused_device_prorata(
    conn, user_id: int, device_id: str, device: dict,
) -> dict:
    """Реактивирует приостановленное устройство СРАЗУ: pro-rata за остаток дня →
    un-pause (`auto_renew=TRUE, is_paused=FALSE`, снимаем и глобальный
    `subscription_stopped`) → xray bulkEnable. Требует баланс ≥ pro-rata
    (иначе InsufficientBalanceError). Общий путь для `set_auto_renew`
    (enable+paused) и `resume_device`. `device` — строка `get_device_with_plan`
    (нужны `plan_price`, `device_short`). Возвращает {reactivated, charged, span}."""
    result = {"reactivated": False, "charged": 0.0, "span": "за остаток дня"}
    price = float(device.get("plan_price") or config.PRICE_PER_DEVICE)
    surcharge = 0.0
    if config.PRORATE_ENABLED:
        from stores import prorate as _prorate
        surcharge = _prorate.prorate_amount(
            price, utc_now(), config.PRORATE_ROUND_STEP,
        )
        if surcharge > 0:
            bal = float(await conn.fetchval(
                "SELECT (balance_main + balance_bonus)::float8 "
                "FROM users WHERE user_id = $1", user_id,
            ) or 0.0)
            if bal < surcharge:
                raise InsufficientBalanceError(surcharge, bal)

    async with conn.transaction():
        await db.lock_user(conn, user_id)
        # activated_at = COALESCE(..., NOW()): ручное включение/возобновление СПИСЫВАЕТ
        # pro-rata → устройство становится активным И ОПЛАЧЕННЫМ. Если оно было pending
        # (activated_at IS NULL, ленивая активация), НЕ проставить activated_at → следующий
        # /sub увидит pending (sub_wake_action→'activate') и спишет ВТОРОЙ раз (боевой
        # double-charge окт-2026: «Включение подписки» 0.20₽ + «Активирована подписка»
        # 0.20₽). COALESCE не трогает уже активированные (partial-pause резюм, флаг OFF).
        await conn.execute(
            "UPDATE devices SET auto_renew = TRUE, is_paused = FALSE, "
            "paused_at = NULL, delete_on_expiry = FALSE, "
            "activated_at = COALESCE(activated_at, NOW()) "
            "WHERE id = $1", device_id,
        )
        # Устройство снова активно → снимаем глобальный стоп подписки, если он
        # был выставлен (иначе /sub мог бы не отдать конфиг несмотря на un-pause).
        await conn.execute(
            "UPDATE users SET subscription_stopped = FALSE "
            "WHERE user_id = $1 AND subscription_stopped = TRUE", user_id,
        )
        if surcharge > 0:
            from stores import prorate as _prorate2
            _hours = _prorate2.full_hours_until_midnight(utc_now())
            result["charged"] = await users_store.charge_activation(
                conn, user_id, surcharge,
                "Включение подписки",
                f"{device.get('device_short') or device_id[:8]} — остаток дня",
                items=[{
                    "device_id": device_id,
                    "device_short": device.get("device_short"),
                    "device_name": device.get("name"),
                    "plan_id": device.get("plan_id"),
                    "plan_name": device.get("plan_name"),
                    "price_per_day": price, "hours": _hours, "amount": -surcharge,
                }],
            )
        await users_store.recalc_expires_at(conn, user_id)

    # xray bulkEnable — В ФОН (arq provision_resume), чтобы HTTP-фан-аут не держал
    # запрос; инлайн-фолбэк при недоступном Redis. Клиент в панели не удалялся при
    # disable (UUID/keys сохранены) — enable вернёт того же.
    try:
        await enqueue_resume_xray(conn, user_id, enable_device_ids=[device_id])
    except Exception as e:
        log.warning("reactivate enqueue xray dev=%s: %s", device_id, e)

    # Phase 3: сброс кэша /sub — реактивированное (было на паузе → без рабочего кэша)
    # на следующем /sub соберётся свежим как активное. ЖЁСТКИЙ (статус-смена). fail-soft.
    try:
        await sub_cache.invalidate_response(device_id)
    except Exception:
        pass

    result["reactivated"] = True
    return result


async def _reactivate_paused_device_monthly(
    conn, user_id: int, device_id: str, device: dict, *, set_ar: bool = False,
) -> dict:
    """Реактивирует приостановленное МЕСЯЧНОЕ устройство (обход/СВОБОДА) как
    manual-продление на месяц — НЕ подневной pro-rata (баг: месячному списывали
    ~1 день и не ставили expires_at → sihabypass тут же снова экспарил; квота на
    origin не сбрасывалась → «на ноде 512 МБ, VPN не работал»).

    Списывает цену месяца по сетке (тир = `user_count`), ставит `expires_at` на
    месяц, un-pause (`is_paused=FALSE`) + снятие глобального `subscription_stopped`,
    сброс+ПЕРЕНОС квоты на origin (`reset_and_carry_origin_quota` — как sihabypass
    renew) и включает клиента в панели. Требует баланс ≥ месячной цены (иначе
    InsufficientBalanceError). `set_ar=True` → включить автопродление (для тумблера
    `set_auto_renew`); False → сохранить как есть (кнопка «Возобновить» = разовое
    продление, не меняет автопродление). `device` — строка `get_device_with_plan`.
    Возвращает {reactivated, charged, span}."""
    result = {"reactivated": False, "charged": 0.0, "span": "за месяц"}
    prow = await conn.fetchrow(
        """SELECT COALESCE(d.user_count, 1) AS user_count,
                  p.price_tiers, p.name AS plan_name
             FROM devices d JOIN plans p ON p.id = d.plan_id
            WHERE d.id = $1 AND d.user_id = $2""",
        device_id, user_id,
    )
    if not prow:
        raise DeviceError("Устройство не найдено")
    monthly_price = bypass.monthly_resume_price(
        prow["user_count"], prow["price_tiers"], bypass_settings.tier_prices())
    if monthly_price is None:
        raise DeviceError("Тариф недоступен — обратитесь в поддержку.")
    required = float(monthly_price)
    _dshort = device.get("device_short") or device.get("short_id") or device_id[:8]

    if required > 0:
        bal = float(await conn.fetchval(
            "SELECT (balance_main + balance_bonus)::float8 "
            "FROM users WHERE user_id = $1", user_id,
        ) or 0.0)
        if bal < required:
            raise InsufficientBalanceError(required, bal)

    # expires_at — aware-UTC (как читает sihabypass); сегодня не входит в месяц.
    new_expiry = bypass.next_monthly_expiry(utc_now(), skip_first_day=True)
    async with conn.transaction():
        await db.lock_user(conn, user_id)
        # activated_at = COALESCE(..., NOW()): месячное продление СПИСЫВАЕТ месяц →
        # устройство активно и оплачено. Pending (activated_at IS NULL) без проставления
        # → /sub спишет повторно (activate_device). См. _reactivate_paused_device_prorata.
        await conn.execute(
            "UPDATE devices SET is_paused = FALSE, paused_at = NULL, expires_at = $1, "
            "auto_renew = CASE WHEN $2 THEN TRUE ELSE auto_renew END, "
            "delete_on_expiry = FALSE, "
            "activated_at = COALESCE(activated_at, NOW()) WHERE id = $3",
            new_expiry, set_ar, device_id,
        )
        await conn.execute(
            "UPDATE users SET subscription_stopped = FALSE, "
            "subscription_stopped_at = NULL "
            "WHERE user_id = $1 AND COALESCE(subscription_stopped, FALSE) = TRUE",
            user_id,
        )
        if required > 0:
            result["charged"] = await users_store.charge_activation(
                conn, user_id, required, "Возобновление месячной подписки",
                f"{_dshort} — {prow['plan_name'] or ''} {required:.2f}₽/мес".strip(),
            )
        else:
            await conn.execute(
                "INSERT INTO transactions (user_id, type, title, description) "
                "VALUES ($1, 'action', $2, $3)",
                user_id, "Возобновление месячной подписки",
                f"{_dshort} — {prow['plan_name'] or 'тариф'}",
            )
        await users_store.recalc_expires_at(conn, user_id)

    # xray-часть (reset+carry квоты на origin + enable на нодах) — В ФОН (arq
    # provision_resume), чтобы HTTP-фан-аут не держал вебхук/кнопку; инлайн-фолбэк
    # при недоступном Redis. БД уже проставлена (is_paused=FALSE/expires) выше.
    try:
        await enqueue_resume_xray(
            conn, user_id,
            enable_device_ids=[device_id], reset_device_ids=[device_id])
    except Exception as e:
        log.warning("resume monthly enqueue xray dev=%s fail: %s", device_id, e)

    # Phase 3: сброс кэша /sub — реактивированное месячное на следующем /sub соберётся
    # свежим как активное. ЖЁСТКИЙ (статус-смена). fail-soft.
    try:
        await sub_cache.invalidate_response(device_id)
    except Exception:
        pass

    result["reactivated"] = True
    return result


async def resume_monthly_devices_on_topup(conn, user_id: int) -> bool:
    """Мгновенное возобновление МЕСЯЧНЫХ устройств с ✓автопродлением при пополнении
    (зовётся из `users_store.maybe_resume_subscription`). Для каждого истёкшего
    приостановленного месячного (от старых к новым): если баланса хватает на месяц по
    сетке — делаем месячное продление (списание + expires + reset&carry + enable),
    иначе оставляем на паузе. Бесплатные (СВОБОДА, `price≤0`) НЕ воскрешаем на любое
    пополнение (`bypass.monthly_resume_on_topup`) — иначе повторили бы боевой баг
    бесплатного воскрешения. Бюджет делится последовательно: каждое продление
    уменьшает баланс, следующее проверяется заново. Возвращает True, если что-то
    возобновили. ✗автопродление сюда НЕ попадает — их возвращает кнопка «Возобновить»."""
    rows = await conn.fetch(
        """SELECT d.id, d.device_short, COALESCE(d.user_count, 1) AS user_count,
                  p.price_tiers
             FROM devices d JOIN plans p ON p.id = d.plan_id
            WHERE d.user_id = $1
              AND COALESCE(p.billing_period, 'day') = 'month'
              AND COALESCE(d.auto_renew, TRUE) = TRUE
              AND COALESCE(d.is_paused, FALSE) = TRUE
              AND (d.expires_at IS NULL OR d.expires_at <= NOW())
              -- БОНУС/пробные ведёт только sihabonus (конверсия/отключение), не топап.
              AND NOT COALESCE(d.is_bonus, FALSE)
              -- Ленивая активация: pending-подписку (activated_at IS NULL) топап НЕ
              -- возобновляет — её активирует ТОЛЬКО первый /sub (иначе двойное
              -- списание: тут месяц по сетке + ещё раз в activate_device). При флаге
              -- ON сюда вообще не доходим (maybe_resume_subscription short-circuit);
              -- гейт — защита для OFF с остаточными pending от тоггла флага.
              AND d.activated_at IS NOT NULL
            ORDER BY d.created_at ASC, d.id ASC""",
        int(user_id),
    )
    if not rows:
        return False
    tier_prices = bypass_settings.tier_prices()
    resumed = False
    for r in rows:
        price = bypass.monthly_resume_price(
            r["user_count"], r["price_tiers"], tier_prices)
        bal = float(await conn.fetchval(
            "SELECT (balance_main + balance_bonus)::float8 "
            "FROM users WHERE user_id = $1", int(user_id)) or 0.0)
        if not bypass.monthly_resume_on_topup(price, bal):
            continue
        try:
            await _reactivate_paused_device_monthly(
                conn, int(user_id), str(r["id"]),
                {"device_short": r["device_short"]},
            )
            resumed = True
        except InsufficientBalanceError:
            continue  # гонка: баланс уменьшился между проверкой и списанием
        except Exception as e:
            log.warning("monthly topup-resume dev=%s fail: %s", r["id"], e)
    return resumed


async def set_auto_renew(conn, user_id: int, device_id: str,
                         enabled: bool) -> dict:
    """Тумблер автопродления устройства (F3). Возвращает
    {auto_renew, reactivated, charged}.

      • enabled=False — только ставим флаг; устройство доживает до ближайшего
        биллинга (00:00), там выключится (`billing._BULK_BILLING_SQL` →
        norenew_off). xray не трогаем.
      • enabled=True, устройство активно — просто (пере)включаем флаг.
      • enabled=True, устройство ВЫКЛючено (is_paused, было auto_renew=FALSE) —
        реактивируем СРАЗУ через `_reactivate_paused_device_prorata`
        (требуем баланс ≥ pro-rata, иначе InsufficientBalanceError)."""
    if await conn.fetchval("SELECT 1 FROM subscriptions WHERE device_id=$1 AND user_id=$2",device_id,user_id):
        raise DeviceError("Подписка на срок продлевается только отдельным заказом.")
    device = await users_store.get_device_with_plan(conn, device_id)
    if not device or device["user_id"] != user_id:
        raise DeviceError("Устройство не найдено")
    if enabled and device.get("term_blocked"):
        raise DeviceError("Лимит трафика исчерпан")
    result = {"auto_renew": bool(enabled), "reactivated": False, "charged": 0.0}

    if not enabled:
        # Ручное выключение автопродления = обычная пауза в конце периода (НЕ удаление).
        # Снимаем delete_on_expiry: если ранее нажимали «Удалить» (отложенно), явный
        # тумблер отменяет удаление — подписка просто доживёт период и встанет на паузу.
        await conn.execute(
            "UPDATE devices SET auto_renew = FALSE, delete_on_expiry = FALSE "
            "WHERE id = $1", device_id,
        )
        return result

    if not bool(device.get("is_paused")):
        # Активное устройство — просто включаем флаг (и отменяем отложенное удаление).
        await conn.execute(
            "UPDATE devices SET auto_renew = TRUE, delete_on_expiry = FALSE "
            "WHERE id = $1", device_id,
        )
        return result

    # Выключенное устройство → реактивируем сразу. Месячное — как месячное
    # продление (цена по сетке + expires_at + сброс квоты), подневное — pro-rata.
    if str(device.get("billing_period") or "day") == "month":
        react = await _reactivate_paused_device_monthly(
            conn, user_id, device_id, device, set_ar=True,
        )
    else:
        react = await _reactivate_paused_device_prorata(
            conn, user_id, device_id, device,
        )
    result["reactivated"] = react["reactivated"]
    result["charged"] = react["charged"]
    return result


async def resume_device(conn, user_id: int, device_id: str) -> dict:
    """Возобновить приостановленное устройство (кнопка «Возобновить» в боте/ЛК).
    Un-pause + списание + xray enable — тот же путь, что `set_auto_renew(enabled=True)`
    на выключенном устройстве. ПОДНЕВНОЕ → pro-rata за остаток дня; МЕСЯЧНОЕ
    (обход/СВОБОДА) → месяц по сетке + expires_at + сброс квоты на origin
    (`_reactivate_paused_device_monthly`). Кнопка показывается только для
    partial-billing паузы (`is_paused AND auto_renew`); для `auto_renew=FALSE`-паузы
    реактивация — через тумблер автопродления."""
    if await conn.fetchval("SELECT 1 FROM subscriptions WHERE device_id=$1 AND user_id=$2",device_id,user_id):
        raise DeviceError("Подписка на срок продлевается только отдельным заказом.")
    device = await users_store.get_device_with_plan(conn, device_id)
    if not device or device["user_id"] != user_id:
        raise DeviceError("Устройство не найдено")
    if not bool(device.get("is_paused")):
        raise DeviceError("Устройство уже активно")
    if device.get("term_blocked"):
        raise DeviceError("Лимит трафика исчерпан")
    # Месячные (обход/СВОБОДА) возобновляем как месячное продление (цена по сетке
    # + expires_at + сброс квоты), НЕ подневной pro-rata.
    if str(device.get("billing_period") or "day") == "month":
        return await _reactivate_paused_device_monthly(
            conn, user_id, device_id, device,
        )
    return await _reactivate_paused_device_prorata(
        conn, user_id, device_id, device,
    )


async def list_user_devices(conn, user_id: int) -> list[dict]:
    """Список устройств юзера с их тарифами — общий формат для web/bot."""
    rows = await conn.fetch(
        f"""SELECT d.id, d.short_id, d.device_short, d.name, d.os,
                  d.plan_id, d.plan_changed_at,
                  d.assigned_server_ids, d.last_rebalanced_at,
                  COALESCE(d.auto_renew, TRUE) AS auto_renew,
                  COALESCE(d.is_paused, FALSE) AS is_paused,
                  p.name AS plan_name, p.price_per_day::float8 AS plan_price,
                  COALESCE(p.is_bypass, FALSE) AS is_bypass,
                  COALESCE(p.billing_period, 'day') AS billing_period,
                  COALESCE(d.is_bonus, FALSE) AS is_bonus,
                  COALESCE(d.user_count, 1) AS user_count,
                  p.device_slots,
                  p.price_tiers,
                  p.data_quota_gb,
                  d.expires_at,
                  d.activated_at,
                  COALESCE(d.delete_on_expiry, FALSE) AS delete_on_expiry,
                  d.created_at AS created
           FROM devices d
           LEFT JOIN plans p ON p.id = d.plan_id
           WHERE d.user_id = $1
           ORDER BY d.created_at DESC""",
        user_id,
    )
    return [dict(r) for r in rows]


# ────────────── Индикаторы статуса устройства (чистая логика, для бота/ЛК) ──────
# Двухуровневая модель «стопа»:
#   • глобальный стоп — users.subscription_stopped=TRUE (нехватка баланса на всю
#     подписку; устройства при этом НЕ is_paused);
#   • partial-billing пауза — devices.is_paused=TRUE при auto_renew=TRUE
#     (денег не хватило на это устройство, оно ХОЧЕТ продлеваться — тревога);
#   • ручная пауза — devices.is_paused=TRUE при auto_renew=FALSE (юзер сам
#     выключил автопродление — осознанное действие, НЕ тревога).
def show_resume_button(is_paused: bool, auto_renew: bool,
                       billing_period: str = "day") -> bool:
    """Показывать ли кнопку «Возобновить» (бот + ЛК). **УБРАНА (окт-2026): всегда False.**
    При ленивой активации (`DEFERRED_ACTIVATION_ENABLED`) приостановленная подписка с
    ✓автопродлением оживает САМА при первом /sub после пополнения
    (`resume_device_on_sub`) — отдельная кнопка не нужна и была лишней (плюс это был
    один из путей двойного списания, см. `_reactivate_paused_device_*`). Реактивация
    выключенного вручную (✗автопродление) устройства — тумблером автопродления.
    Единый гейт для обеих UI → возврат False убирает кнопку и в боте, и в ЛК.
    Чистая, тест = бой. (Хочешь вернуть для месячных ✗автопродления —
    `return is_paused and str(billing_period)=='month' and not auto_renew`.)"""
    return False


def device_display_status(subscription_stopped: bool, is_paused: bool,
                          auto_renew: bool) -> str:
    """Статус одного устройства: 'stopped' | 'paused_funds' | 'paused_manual'
    | 'active'. Глобальный стоп бьёт по всем устройствам (баг сен-2026: в списке
    бота они показывались зелёными, т.к. сами НЕ is_paused)."""
    if subscription_stopped:
        return "stopped"
    if is_paused:
        return "paused_funds" if auto_renew else "paused_manual"
    return "active"


# Точка-префикс в списке устройств бота по статусу.
_DEVICE_STATUS_DOT = {
    "active": "🟢",
    "paused_funds": "🔴",
    "paused_manual": "⏸",   # осознанная пауза — нейтрально, НЕ красный «стоп»
    "stopped": "🔴",
}


def device_status_dot(status: str) -> str:
    return _DEVICE_STATUS_DOT.get(status, "🟢")


# Цвет КНОПКИ устройства в списке бота (Bot API 9.4 style) вместо точки-кружочка:
# активно → зелёная, не активно (стоп/нехватка) → красная, осознанная пауза →
# нейтральная (в тексте ⏸). None = без цвета.
_DEVICE_STATUS_BTN_STYLE = {
    "active": "success",
    "paused_funds": "danger",
    "stopped": "danger",
    "paused_manual": None,
}


def device_list_button_style(status: str) -> str | None:
    """Цвет кнопки устройства по статусу: success|danger|None. Чистая (тест=бой)."""
    return _DEVICE_STATUS_BTN_STYLE.get(status)


def device_price_label(device: dict, default_grid: dict | None = None) -> str:
    """Цена подписки устройства для списка бота:
      • бонусное → «🎁 бонус» (бесплатно);
      • месячное (обход/СВОБОДА) → «<цена по тиру user_count>₽/мес» (сетка
        plan.price_tiers поверх business_settings default_grid; тир отсутствует →
        «месячный»);
      • подневное → «X.XX₽/сутки» (plan_price = price_per_day).
    default_grid — дефолтная сетка цен из business_settings (bypass_settings.
    tier_prices()); plan.price_tiers (JSONB-строка/dict) парсится внутри. Чистая
    (тест=бой — та же сетка, что и при списании)."""
    from stores import bypass as _bypass, users_store as _us
    if device.get("is_bonus"):
        return "🎁 бонус"
    is_month = ((device.get("billing_period") or "day") == "month"
                or bool(device.get("is_bypass")))
    if is_month:
        uc = max(1, int(device.get("user_count") or 1))
        grid = _bypass.effective_tier_prices(
            _us._parse_price_tiers(device.get("price_tiers")), default_grid or {})
        price = _bypass.bypass_price(uc, grid)
        if price is None:
            return "месячный"
        return f"{int(round(float(price)))}₽/мес"
    daily = float(device.get("plan_price") or 0)
    return f"{daily:.2f}₽/сутки"


def monthly_sub_left_label(device: dict, now: datetime) -> str | None:
    """Остаток ПЕР-ПОДПИСКИ для карточки месячной подписки (ЛК + бот): сколько дней
    оплачено до истечения (точно, из `expires_at` — это НЕ прогноз набора, поэтому без
    «≈»). None для подневных / бонусных / приостановленных / без даты — показывать
    нечего. `now` передаём снаружи (тз-aware). Чистая (тест=бой)."""
    from core import utils
    if ((device.get("billing_period") or "day") != "month"
            or device.get("is_paused") or device.get("is_bonus")):
        return None
    exp = device.get("expires_at")
    if not exp:
        return None
    if getattr(exp, "tzinfo", None) is None:
        exp = exp.replace(tzinfo=UTC)
    return utils.format_subscription_left(max(0, (exp - now).days))


def menu_status_dot(subscription_stopped: bool, statuses: list[str]) -> str:
    """Общий индикатор главного меню бота по статусам всех устройств:
      🔴 — глобальный стоп ИЛИ ничего активного (все на паузе от нехватки);
      🟡 — часть устройств на паузе ОТ НЕХВАТКИ средств (нужно пополнить);
      🟢 — всё активно (ручные паузы — не тревога, в жёлтый не переводят).
    Баг сен-2026: ручная пауза (auto_renew=FALSE) зажигала 🟡 — это осознанное
    действие юзера, тревогой быть не должно."""
    if subscription_stopped:
        return "🔴"
    if not statuses:
        return "🟢"
    funds = sum(1 for s in statuses if s == "paused_funds")
    active = sum(1 for s in statuses if s == "active")
    if funds == 0:
        return "🟢"
    if active == 0:
        return "🔴"
    return "🟡"


def delete_decision(is_paused: bool, activated: bool) -> str:
    """Как удалять подписку (защита импульсивного удаления оплаченного периода):
      • 'immediate' — на паузе (деньги не списываются) ИЛИ ещё не активирована
        (pending: оплата не прошла) → удаляем сразу, терять нечего;
      • 'deferred'  — активная оплаченная → НЕ удаляем сразу: подписка доживает
        оплаченный период (сутки/месяц) и удаляется в ближайшем биллинге
        (daily `run_billing` / monthly `sihabypass`) через флаг `delete_on_expiry`.
    Чистая (тест=бой); общий источник для confirm-текста и боевого действия."""
    if is_paused or not activated:
        return "immediate"
    return "deferred"


def delete_confirm_prompt(is_paused: bool, auto_renew: bool,
                          billing_period: str = "day",
                          activated: bool = True) -> tuple[str, bool, bool]:
    """Текст подтверждения удаления подписки + предлагать ли «отключить
    автопродление» (мягкая альтернатива — сохранить подписку) + флаг `deferred`
    (удаление отложено до конца оплаченного периода). Чистая функция
    (тест `tests/test_delete_confirm.py`), общий путь для бота (`cb_dev_del_confirm`)
    и зеркалится в JS ЛК.

    Отложенное удаление (окт-2026): у АКТИВНОЙ оплаченной подписки «Удалить» НЕ
    удаляет сразу (иначе клиент теряет оплаченный период), а помечает на удаление в
    конце периода (`delete_on_expiry`). Поэтому:
      • на паузе → деньги не списываются → удаляем сразу (immediate), короткий вопрос;
      • не активирована (pending) → оплата не прошла → удаляем сразу (immediate);
      • активна + автопродление ВКЛ → оплачено до конца {суток|месяца}; удалится
        автоматически после истечения периода; вместо удаления предлагаем отключить
        автопродление (сохранит подписку) → (text, offer=True, deferred=True);
      • активна + автопродление ВЫКЛ → доживёт оплаченный период; «Удалить» пометит
        на удаление в конце периода; альтернативу не предлагаем (offer=False, deferred)."""
    if is_paused or not activated:
        # Терять нечего (пауза без списаний / не активирована) — короткий вопрос.
        return ("Вы действительно хотите удалить эту подписку?", False, False)
    period_ru = "месяца" if str(billing_period) == "month" else "суток"
    if auto_renew:
        return (
            "Удалить эту подписку?\n\n"
            f"Она оплачена до конца {period_ru} и продолжит работать до конца "
            "оплаченного периода — подписка будет удалена автоматически после его "
            "истечения (оплаченные дни не пропадут).\n\n"
            "Если подписка просто пока не нужна — лучше отключить автопродление: она "
            "доживёт оплаченный период и сохранится (потом можно снова включить).",
            True,
            True,
        )
    return (
        "Удалить эту подписку?\n\n"
        f"Она оплачена до конца {period_ru} и продолжит работать до конца оплаченного "
        "периода — подписка будет удалена автоматически после его истечения "
        "(автопродление уже выключено, оплаченные дни не пропадут).",
        False,
        True,
    )


# ────────────── Беклог 8.3: Smart Routing Phase 2 (Rebalance + GC) ──────────────
class RebalanceResult(dict):
    """Тонкая обёртка для типизации возврата rebalance_device().
    Ключи: before (list[int]), after (list[int]), added (list[int]),
    removed (list[int]), skipped (bool), reason (str|None).
    dict-based чтобы легко сериализоваться в JSON для admin API."""


async def _current_hosting_server_ids(email: str, active_only: bool = True) -> set[int]:
    """Опрашивает панели и возвращает set server_id где клиент с этим email
    реально существует (на v3.2 — через /clients/get; на legacy — сканит
    inbounds на per-inbound email).

    Медленный путь (N × HTTP). Используется:
      1. При первом rebalance для устройства с NULL assigned_server_ids
         (backfill: не знаем что там было до 8.3, честно опрашиваем);
      2. В admin-preview endpoint'е — по кнопке «где сейчас живёт клиент».

    Fail-soft: сервер который не ответил (auth/timeout) не попадает в set;
    его rebalance просто не тронет — при следующем прогоне окажется либо
    вычищенным (сам протух), либо снова опросимся."""
    servers = await xray_api.get_active_servers()
    if not active_only:
        # Sanity: активный флаг мы уже применили в get_active_servers, тут
        # только для симметрии сигнатуры. Deactivated не опрашиваем — они
        # всё равно недоступны.
        pass
    if not servers:
        return set()
    client = await xray_api.http_client.get_xray_client()

    async def _one(server: dict) -> int | None:
        base_url = xray_api._base_url(server)
        auth = await xray_api.get_auth_kwargs(client, server)
        if not auth:
            xray_api.assignment_failure(server, "hosting", "auth")
            return None
        try:
            mode = await xray_api._detect_mode(client, base_url, auth, server)
            if mode == xray_api.MODE_V32:
                client_obj, _ids, err = await xray_api._v32_get(
                    client, base_url, auth, email,
                )
                if err:
                    xray_api.assignment_failure(server, "hosting", "lookup")
                    return None
                return server["id"] if client_obj else None
            # legacy: клиента с суффиксом _iN — сканим все inbounds
            inbounds = await xray_api._fetch_inbounds(
                client, base_url, auth, server["name"],
            )
            for inb in inbounds:
                legacy_email = xray_api._legacy_email(email, inb["id"])
                if xray_api._has_email_in_inbound(inb, legacy_email):
                    return server["id"]
            return None
        except Exception as e:
            xray_api.assignment_failure(server, "hosting", type(e).__name__)
            log.warning("_current_hosting_server_ids %s: %s",
                        server.get("name"), e)
            return None

    if xray_api._assignment.get() is not None:
        results = await xray_api.assignment_gather(servers, _one, "hosting", lambda s: None)
    else:
        results = await asyncio.gather(*(_one(s) for s in servers))
    return {r for r in results if r is not None}


async def _effective_vless_id(conn, device_id: str, client_uuid=None) -> str:
    """vless-id клиента НА НОДАХ для (ре-)провижна существующего устройства:
    `COALESCE(client_uuid, id)` (ленивый short_uuid). ЛЮБОЙ re-add существующего
    устройства на (новую) ноду ОБЯЗАН идти под этим id — иначе мигрированный на
    короткий HEX12 клиент (`client_uuid` задан) появится на ноде под ДЛИННЫМ
    `device_id` и не аутентифицируется (его приложение несёт короткий id). Новое
    устройство: `client_uuid=NULL` → id == device_id (прежнее поведение, no-op).
    `client_uuid` можно передать, если он уже прочитан (без доп. запроса)."""
    from stores import short_uuid
    if client_uuid is None:
        client_uuid = await conn.fetchval(
            "SELECT client_uuid FROM devices WHERE id = $1", device_id)
    return short_uuid.effective_vless_id(device_id, client_uuid)


async def _add_migrated_client(device_id: str, email: str, servers, *,
                               client_uuid=None, user_count: int = 1,
                               tariff: str | None = None, limits=None,
                               bypass_exits=None, actor: str = "system") -> list[int]:
    """Добавить клиента на `servers` в ПОСТ-миграционном виде (ADD-семантика — клиента
    на этих нодах ещё нет / его только что сняли). Воспроизводит то, что делает
    `migrate_node_uuid` на исходных нодах, но для НОВЫХ нод:
      • канонический `email` → ЭФФЕКТИВНЫЙ vless-id (`client_uuid`|`device_id`);
      • для МУЛЬТИ-мигрированной подписки (`client_uuid` задан И `user_count>1`)
        дополнительно `email(old)` → ДЛИННЫЙ `device_id` — чтобы участники, ещё не
        обновившие приложение (несут длинный id), не потеряли новую ноду.
    single / не мигрирована (`client_uuid` пуст) → только канонический add под
    эффективным id (прежнее поведение). Идемпотентно по add (email(old) best-effort).
    Возвращает список упавших server_id КАНОНИЧЕСКОГО add (их пере-очередит вызывающий)."""
    from stores import short_uuid
    srv = {int(s) for s in (servers or ())}
    if not srv:
        return []
    vless_id = short_uuid.effective_vless_id(device_id, client_uuid)
    _raw, failed = await xray_api.add_client_to_all_servers(
        vless_id, email, tariff=tariff, servers_filter=srv,
        limits=limits, bypass_assigned_exits=bypass_exits)
    # МУЛЬТИ + мигрирована: держим длинный id живым под email(old) и на этих нодах
    # (как migrate_node_uuid на исходных). Best-effort — не роняем канонический провижн.
    if (client_uuid or "").strip() and short_uuid.migration_is_multi(user_count):
        try:
            _l, old_failed = await xray_api.add_client_to_all_servers(
                device_id, short_uuid.email_old(email), tariff=tariff,
                servers_filter=srv, limits=limits, bypass_assigned_exits=bypass_exits)
            if old_failed:
                log.warning("short_uuid dev=%s: email(old) на нодах %s не создан (actor=%s)",
                            device_id, sorted(old_failed), actor)
        except Exception as e:  # noqa: BLE001
            log.warning("short_uuid dev=%s: email(old) add упал (actor=%s): %s",
                        device_id, actor, e)
    return failed


async def rebalance_device(conn, device_id: str, *,
                           actor: str = "system",
                           force_add: set[int] | None = None,
                           force_remove: set[int] | None = None,
                           resolved_ids: list[int] | None = None,
                           ) -> RebalanceResult:
    """Пересчитывает целевой набор серверов для устройства и синхронизирует
    xray-состояние. Одна операция rebalance = read plan → resolve → diff →
    add на новые серверы → remove со старых → перегенерить key_string.

    Ключевые инварианты:
      • Устройство существует, имеет plan_id, у плана непустой резолв —
        иначе DeviceError (или return skipped=True с reason'ом, см. флаг).
      • `assigned_server_ids` — источник правды для «где клиент сейчас».
        NULL = устройство создано до 8.3, backfill'им через опрос панелей.
      • Rebalance не рвёт текущее соединение: только add/remove в панелях,
        плюс обновление подписки. Клиенту достаточно перегенерить подписку
        (SUB_REFRESH_SECONDS = 1ч, либо ручной pull), чтобы получить новый
        список ссылок.
      • При провале add или remove — не откатываем частично применённое:
        падающие серверы уходят в xray_retry (как в add_device); в БД
        сохраняем ФАКТИЧЕСКИЙ target-set (в идеале = new_set; если критично
        всё сломалось — assigned не трогаем чтобы следующий rebalance
        попытался снова).

    `actor` идёт в лог и audit_log — для traceability (nightly / admin /
    api-triggered).

    **Manual override (force_add/force_remove)** — 8.3.1: если хотя бы один
    из force_* != None, `resolve_servers_for_plan` **игнорируется**.
    Вместо него: `new_set = (assigned | force_add) - force_remove`. Нужно
    для стресс-тестов ядра xray: админ может принудительно снять клиента
    с конкретного сервера и проверить, рвётся ли текущая UDP/TCP сессия
    (стандартный резолв мог бы «оптимально» вернуть тот же сервер обратно).
    Работает даже когда:
      • plan_id = NULL (test-fixture без тарифа) — tariff падает на 'Standard';
      • plan заблокирован — пропускаем валидацию is_active;
      • резолв тарифа пуст — override перекрывает эту защиту;
      • new_set в итоге пустой — снимаем клиента ОТОВСЮДУ (тест ядра).
    Оба параметра — set[int] или None. Пустой set эквивалентен None (нет
    изменений с этой стороны). Валидация id'шек — на уровне endpoint'а/
    caller'а: rebalance_device не проверяет что server_id существует
    (add_client_to_all_servers сам отфильтрует несуществующие через
    get_active_servers)."""
    row = await conn.fetchrow(
        """SELECT d.id, d.plan_id, d.panel_email, d.device_short,
                  d.assigned_server_ids, d.synced_server_ids,
                  d.user_id, d.client_uuid, COALESCE(d.user_count, 1) AS user_count,
                  (SELECT p.terms->'pools' FROM subscriptions s JOIN subscription_periods p
                   ON p.id=s.active_period_id WHERE s.device_id=d.id) AS period_pools,
                  u.user_short
             FROM devices d
             JOIN users u ON u.user_id = d.user_id
            WHERE d.id = $1""",
        device_id,
    )
    if not row:
        raise DeviceError("Устройство не найдено")
    # vless-id на нодах = COALESCE(client_uuid, device_id): мигрированный на короткий
    # HEX12 клиент ДОЛЖЕН вешаться на новые ноды под коротким id, не под длинным device_id.
    # row.get: SELECT выше несёт client_uuid; .get — устойчивость к мок-строкам в тестах.
    vless_id = await _effective_vless_id(conn, device_id, row.get("client_uuid"))

    # 8.3.3 hotfix: пустой массив с фронта [] раньше считался override_mode
    # (`force_add is not None` → True для []), и rebalance уходил в
    # instant-remove ветку по ошибке. Нормализуем ДО определения флага:
    # None и [] эквивалентны — override_mode=True только если реально хотя
    # бы один ID указан.
    force_add = set(force_add or ())
    force_remove = set(force_remove or ())
    override_mode = bool(force_add) or bool(force_remove)

    plan_id = row["plan_id"]
    if not plan_id and not row.get("period_pools") and not override_mode:
        return RebalanceResult(
            before=list(row["assigned_server_ids"] or []),
            after=list(row["assigned_server_ids"] or []),
            added=[], removed=[], skipped=True, strategy="resolve",
            reason="У устройства нет plan_id — rebalance неприменим",
        )

    from stores import server_store  # локально: избегаем циклов
    user_id = row["user_id"]
    user_short = row["user_short"] or await users_store.ensure_user_short(
        conn, user_id,
    )
    device_short = row["device_short"] or await users_store.ensure_device_short(
        conn, device_id, user_id,
    )
    email = row.get("panel_email") or users_store.email_for_device(user_short, device_short)

    plan = await users_store.get_plan(conn, int(plan_id)) if plan_id else None
    period_pools = row.get("period_pools")
    if isinstance(period_pools,str):
        import json
        period_pools = json.loads(period_pools)
    tariff_name = plan["name"] if plan else ("Пробный доступ" if period_pools else "Standard")
    if plan and not period_pools and not plan.get("is_active") and not override_mode:
        return RebalanceResult(
            before=list(row["assigned_server_ids"] or []),
            after=list(row["assigned_server_ids"] or []),
            added=[], removed=[], skipped=True, strategy="resolve",
            reason=f"Тариф plan_id={plan_id} неактивен — rebalance пропущен",
        )

    # ── Определяем "assigned" и "synced" (8.3.3 конечный автомат) ──
    # assigned = целевое состояние, которое хочет балансировщик.
    # synced   = фактическое состояние на устройстве клиента (по факту
    #            последнего pull подписки через /sub/{device_id}).
    # Для legacy-устройств (created before 8.3) обе колонки могут быть NULL —
    # backfill'им через опрос панелей (медленный путь, один раз на девайс).
    stored_assigned = row["assigned_server_ids"]
    stored_synced = row["synced_server_ids"]
    if stored_assigned is None:
        log.info(
            "[Rebalance] device_id=%s: assigned_server_ids=NULL (legacy), "
            "делаю backfill-скан панелей…", device_id,
        )
        assigned_set = await _current_hosting_server_ids(email)
    else:
        assigned_set = {int(x) for x in stored_assigned}
    # 8.3.3 hotfix: расширенный fallback. Раньше проверяли только
    # `stored_synced is None`, но синхронизационный backfill в миграции
    # мог не сработать → в БД остался пустой массив `{}` (не NULL). В
    # этом случае synced_set становился set() и to_instant_remove = assigned
    # - new - {} = assigned - new — МОМЕНТАЛЬНОЕ удаление со всех старых
    # серверов, ровно тот баг Zero-Downtime что 8.3.3 должен был закрыть.
    # Условие `not stored_synced` истинно и для None, и для [] — надёжнее.
    if not stored_synced:
        synced_set = set(assigned_set)
        log.warning(
            "[Rebalance] device_id=%s: synced_server_ids=%r пустой/NULL, "
            "fallback synced := assigned=%s. Проверь миграцию 8.3.3 "
            "(UPDATE devices SET synced=assigned WHERE synced IS NULL).",
            device_id, stored_synced, sorted(assigned_set),
        )
    else:
        synced_set = {int(x) for x in stored_synced}
    # Union: где клиент есть по факту ИЛИ где балансировщик его считает.
    # Это база для diff'а «что добавить», чтобы не дублировать add на
    # сервер, который клиент и так подтянул раньше.
    old_effective = assigned_set | synced_set

    # ── Определяем "новый" целевой набор (assigned после rebalance'а) ──
    strategy = "manual" if override_mode else "resolve"
    if override_mode:
        # OVERRIDE (8.3.1): игнорируем resolve, идём от текущего assigned.
        new_set = (assigned_set | force_add) - force_remove
        log.warning(
            "[Rebalance] MANUAL OVERRIDE device_id=%s actor=%s: "
            "assigned=%s + force_add=%s - force_remove=%s = %s",
            device_id, actor,
            sorted(assigned_set), sorted(force_add), sorted(force_remove),
            sorted(new_set),
        )
    else:
        # 8.3.2: если вызывающий уже посчитал resolve (например,
        # nightly_rebalance после apply_hysteresis_filter) — используем как
        # есть, не дёргаем resolve повторно.
        if resolved_ids is not None:
            new_ids = list(resolved_ids)
        else:
            new_ids = await server_store.resolve_servers_for_plan(
                conn, int(plan_id or 0), **({"pool_ids":period_pools} if period_pools else {}),
            )
        if not new_ids:
            log.warning(
                "[Rebalance] device_id=%s plan_id=%s: пустой резолв — SKIP "
                "(actor=%s). Требуется настроить plan_servers/plan_pools.",
                device_id, plan_id, actor,
            )
            return RebalanceResult(
                before=list(row["assigned_server_ids"] or []),
                after=list(row["assigned_server_ids"] or []),
                added=[], removed=[], skipped=True, strategy=strategy,
                reason="Пустой резолв Smart Routing — тариф без биндингов",
            )
        new_set = set(new_ids)

    # ── 8.3.3 Pull-based Garbage Collection ──
    # Ключевая идея: удалять клиента со старого сервера ТОЛЬКО когда VPN-
    # приложение реально подтянуло новый список (event /sub). Иначе рвём
    # активную сессию (стресс-тест 8.3.1 это подтвердил).
    #
    # Три множества:
    #   to_add            = new_set - old_effective
    #        сервера, где клиента нет ни в assigned, ни в synced — надо
    #        реально POST /clients/add на них СЕЙЧАС, иначе выданные в /sub
    #        ссылки не сработают.
    #   to_instant_remove = assigned_set - new_set - synced_set
    #        были только «на бумаге» (в assigned), клиент туда физически
    #        никогда не пошёл (synced не содержит), и в новом резолве нет —
    #        безопасно снять с панели сразу, никакой сессии там нет.
    #   to_defer_remove   = synced_set - new_set
    #        клиент физически там живёт, но балансировщик передумал.
    #        НЕ ТРОГАЕМ здесь — /sub при следующем pull'e снимет их из
    #        synced и запустит фоновый GC. Это и есть Zero-Downtime.
    #
    # В manual-override пути (стресс-тест) — instant-remove ВСЕГО что не
    # в new_set, включая synced, чтобы админ мог экспериментировать с
    # разрывами сессий.
    to_add = sorted(new_set - old_effective)
    if override_mode:
        to_instant_remove = sorted(old_effective - new_set)
        to_defer_remove: list[int] = []
    else:
        to_instant_remove = sorted(assigned_set - new_set - synced_set)
        to_defer_remove = sorted(synced_set - new_set)

    # Для «до/после» в UI-логе оставляем attribute assigned — это то что
    # балансировщик пометил, независимо от pull-GC.
    added = to_add  # noqa: F841 — оставлено под будущее логирование в audit
    removed_summary = to_instant_remove + to_defer_remove  # noqa: F841 — для отчётности

    if row.get("period_pools") is not None and await conn.fetchval(
            "SELECT slot_mode FROM subscriptions WHERE device_id=$1", device_id):
        await conn.execute("""UPDATE devices SET assigned_server_ids=$2,synced_server_ids=$2,
            last_rebalanced_at=now() WHERE id=$1""",device_id,sorted(new_set))
        return RebalanceResult(before=sorted(assigned_set),after=sorted(new_set),added=to_add,
             removed=removed_summary,skipped=False,strategy=strategy,reason=None)
    if not to_add and not to_instant_remove and not to_defer_remove:
        await conn.execute(
            """UPDATE devices
                  SET assigned_server_ids = $1::int[],
                      last_rebalanced_at = NOW()
                WHERE id = $2""",
            list(new_set), device_id,
        )
        log.info(
            "[Rebalance] device_id=%s plan_id=%s: no-op "
            "(assigned=%s, actor=%s)",
            device_id, plan_id, sorted(new_set), actor,
        )
        return RebalanceResult(
            before=sorted(assigned_set), after=sorted(new_set),
            added=[], removed=[], skipped=False, strategy=strategy,
            reason=None,
        )

    log.info(
        "[Rebalance] device_id=%s plan_id=%s actor=%s strategy=%s: "
        "assigned=%s synced=%s -> new=%s "
        "(to_add=%s, to_instant_remove=%s, to_defer_remove=%s)",
        device_id, plan_id, actor, strategy,
        sorted(assigned_set), sorted(synced_set), sorted(new_set),
        to_add, to_instant_remove, to_defer_remove,
    )
    # 8.3.3 hotfix: подробный debug перед любым panel-call'ом. Позволяет по
    # логам восстановить кто именно инициирует удаление в prod-инциденте:
    # override с фронта / пустой synced после миграции / реальный instant
    # для ping-pong кейса. Ищи через `journalctl -u sihaweb | grep 'Pull-GC Debug'`.
    log.info(
        "[Pull-GC Debug] device_id=%s assigned=%s synced=%s new=%s "
        "to_add=%s to_instant=%s to_defer=%s override=%s "
        "(force_add=%s force_remove=%s)",
        device_id, sorted(assigned_set), sorted(synced_set), sorted(new_set),
        to_add, to_instant_remove, to_defer_remove, override_mode,
        sorted(force_add), sorted(force_remove),
    )

    # ── ADD на новые серверы (idempotent) ──
    add_failed: list[int] = []
    if to_add:
        # Обход: exit-серверы берём из ПОЛНОГО нового набора (new_set − origin), не из
        # to_add — иначе при добавлении origin-ноды решение авто/СВОБОДА считалось бы
        # по неполному множеству exit'ов.
        _origin_ids = await server_store.origin_server_ids(conn)
        _bypass_exits = new_set - set(_origin_ids)
        try:
            # ADD-семантика с полной пост-миграционной раскладкой: канонический email →
            # короткий (client_uuid) + для МУЛЬТИ-мигрированной ещё email(old) → длинный
            # device_id (не-обновившие приложение участники не теряют новую ноду).
            add_failed = await _add_migrated_client(
                device_id, email, set(to_add),
                client_uuid=row.get("client_uuid"),
                user_count=int(row["user_count"] or 1),
                tariff=tariff_name, bypass_exits=_bypass_exits, actor=actor,
            )
        except Exception as e:
            log.exception("[Rebalance] add_client_to_all_servers failed: %s", e)
            raise DeviceError(f"Rebalance: не смог добавить на серверы {to_add}: {e}") from e
        for sid in add_failed:
            await xray_retry.enqueue_op(
                conn, "add", sid, email,
                client_uuid=vless_id, tariff=tariff_name,
                error=f"rebalance add failed (actor={actor})",
            )
        # Пауза «не дырявая»: клиент в 3x-ui создаётся ВКЛЮЧЁННЫМ, поэтому если
        # устройство на паузе — только что добавленные на НОВЫХ серверах клиенты
        # надо сразу заглушить. Иначе баг конверсии бонус→приёмник: приёмник
        # добавляет ноду, устройство на паузе, а на новой ноде оно работает
        # (пока ночной биллинг не выключит). Глушим синхронно на успешно
        # добавленных; сбой — best-effort (досинкается паузой/биллингом).
        _added_ok = set(to_add) - set(add_failed)
        if _added_ok and await conn.fetchval(
                "SELECT COALESCE(is_paused, FALSE) FROM devices WHERE id = $1", device_id):
            try:
                toggled = await xray_api.bulk_toggle_on_all_servers(
                    [email], enable=False, servers_filter=_added_ok)
                if xray_api._assignment.get() is not None:
                    for sid in toggled[1]:
                        xray_api.assignment_failure({"id":sid}, "toggle", "panel")
            except Exception as e:
                for sid in _added_ok:
                    xray_api.assignment_failure({"id":sid}, "toggle", type(e).__name__)
                log.warning("[Rebalance] disable paused dev=%s on added %s fail: %s",
                            device_id, sorted(_added_ok), e)

    # ── INSTANT REMOVE (только для «пустых» серверов, где клиент никогда
    # не был по факту, или для manual-override стресс-теста) ──
    remove_failed: list[int] = []
    if to_instant_remove:
        # 8.3.3 hotfix: явная запись «сейчас снимем клиента» ДО HTTP-вызова.
        # Если после этой строки в логе клиент действительно потерял связь —
        # мы точно знаем что виноват instant remove, а не что-то ещё.
        log.info(
            "[Pull-GC Debug] instant remove: device_id=%s to_instant=%s "
            "override_mode=%s reason=%s",
            device_id, to_instant_remove, override_mode,
            "manual-override" if override_mode
            else "assigned-but-not-synced (ping-pong safe)",
        )
        try:
            remove_failed = await xray_api.remove_client_by_email(
                email, servers_filter=set(to_instant_remove),
            )
        except Exception as e:
            log.exception("[Rebalance] remove_client_by_email failed: %s", e)
            remove_failed = list(to_instant_remove)
            for sid in remove_failed:
                xray_api.assignment_failure({"id":sid}, "remove", type(e).__name__)
        for sid in remove_failed:
            await xray_retry.enqueue_op(
                conn, "remove", sid, email,
                error=f"rebalance instant-remove failed (actor={actor})",
            )

    # Пересобираем ссылки только с новых целевых серверов — key_string
    # обновится и /sub увидит уже актуальный набор до истечения кэша.
    # В override-режиме с пустым new_set пересборка пропущена (клиент увидит
    # пустую подписку — стресс-тест).
    try:
        if new_set:
            fresh_links = await xray_api.get_client_links_from_all_servers(
                device_id, email, tariff=tariff_name,
                servers_filter=new_set,
                err_ctx={"caller": "rebalance_device", "device": device_id},
            )
        else:
            fresh_links = []
    except Exception as e:
        for sid in new_set:
            xray_api.assignment_failure({"id":sid}, "links", type(e).__name__)
        log.warning("[Rebalance] refresh links failed: %s (продолжаем)", e)
        fresh_links = []

    async with conn.transaction():
        if override_mode:
            # Стресс-тест: instant remove снял ВСЁ включая synced, поэтому
            # обновляем synced = new_set (клиенту нечего было бы GC'ить).
            synced_update = list(new_set)
        else:
            # Pull-based: synced НЕ ТРОГАЕМ. /sub его подхватит после
            # физического pull'а клиентом.
            synced_update = list(synced_set)
        if fresh_links:
            await conn.execute(
                """UPDATE devices
                      SET key_string = $1,
                          links_updated_at = NOW(),
                          assigned_server_ids = $2::int[],
                          synced_server_ids   = $3::int[],
                          last_rebalanced_at = NOW()
                    WHERE id = $4""",
                "\n".join(fresh_links), list(new_set), synced_update, device_id,
            )
        else:
            # Ссылки не собрались (все панели упали?) — assigned всё равно
            # обновим (add/remove-то мы вызвали), пусть /sub при next refresh
            # довыгребет.
            await conn.execute(
                """UPDATE devices
                      SET assigned_server_ids = $1::int[],
                          synced_server_ids   = $2::int[],
                          last_rebalanced_at = NOW()
                    WHERE id = $3""",
                list(new_set), synced_update, device_id,
            )

    # Сбрасываем оба слоя sub-кэша, иначе /sub отдаст старый key_string
    # до 1ч (SUB_REFRESH_SECONDS) + до 60с Redis.
    await sub_cache.invalidate_device(device_id)

    metrics.devices_rebalanced_total.labels(actor=actor).inc()
    return RebalanceResult(
        before=sorted(assigned_set), after=sorted(new_set),
        added=to_add,
        removed=to_instant_remove,           # то что действительно снято сейчас
        deferred_remove=to_defer_remove,     # то что снимет /sub при pull'е клиента
        skipped=False, strategy=strategy, reason=None,
    )


async def list_devices_needing_rebalance(conn, limit: int = 500) -> list[dict]:
    """Ночному воркеру нужен пул кандидатов на rebalance. Не тащим всё —
    ограничиваем limit (30k устройств за одну ночь не нужно; берём тех у
    кого дольше всего не пересчитывали + кого ни разу).

    Возвращает список [{id, plan_id, assigned_server_ids, last_rebalanced_at}].
    Фильтруем: user не удалён, не заморожен (subscription_stopped=FALSE), у
    устройства есть plan_id."""
    rows = await conn.fetch(
        """SELECT d.id, d.plan_id, d.assigned_server_ids, d.last_rebalanced_at,
                  CASE WHEN s.id IS NOT NULL THEN ARRAY(SELECT pool_id FROM subscription_period_pools
                       WHERE period_id=s.active_period_id ORDER BY pool_id) END AS period_pools
             FROM devices d
             LEFT JOIN subscriptions s ON s.device_id=d.id
             JOIN users u ON u.user_id = d.user_id
            WHERE (d.plan_id IS NOT NULL OR s.is_trial)
              AND (s.id IS NULL OR (s.transition_at>now() AND s.sync_state='ready' AND NOT d.is_paused))
              AND COALESCE(u.is_deleted, FALSE) = FALSE
              AND COALESCE(u.subscription_stopped, FALSE) = FALSE
            ORDER BY d.last_rebalanced_at NULLS FIRST, d.created_at
            LIMIT $1""",
        int(limit),
    )
    return [dict(r) for r in rows]


async def list_plan_devices_for_resync(conn, plan_id: int,
                                       limit: int = 2000) -> list[dict]:
    """Устройства ОДНОГО тарифа для авто-ресинка `assigned` после правки
    конфигурации тарифа/пула. Те же гарды, что `list_devices_needing_rebalance`
    (юзер не удалён / не заморожен, plan_id есть), но скоуп — конкретный
    `plan_id`. Возвращает [{id, plan_id, assigned_server_ids}]."""
    rows = await conn.fetch(
        """SELECT d.id, d.plan_id, d.assigned_server_ids,
                    CASE WHEN s.id IS NOT NULL THEN ARRAY(SELECT pool_id FROM subscription_period_pools
                       WHERE period_id=s.active_period_id ORDER BY pool_id) END AS period_pools
             FROM devices d
             LEFT JOIN subscriptions s ON s.device_id=d.id
             JOIN users u ON u.user_id = d.user_id
            WHERE d.plan_id = $1
              AND (s.id IS NULL OR (s.transition_at>now() AND s.sync_state='ready' AND NOT d.is_paused))
              AND COALESCE(u.is_deleted, FALSE) = FALSE
              AND COALESCE(u.subscription_stopped, FALSE) = FALSE
            ORDER BY d.last_rebalanced_at NULLS FIRST, d.created_at
            LIMIT $2""",
        int(plan_id), int(limit),
    )
    return [dict(r) for r in rows]


async def add_gb(conn, user_id: int, device_id: str, gb) -> float:
    """Phase 5 — докупка ГБ к БС-устройству: инкремент `data_quota_gb_bonus` +
    переустановка `totalGB` клиента на origin-мосту IN-PLACE (clients/update, БЕЗ
    delete+recreate → счётчик used сохраняется). Возвращает новую итоговую квоту (ГБ). Списание с
    баланса — на стороне вызывающего (кабинет/бот); тут только квота. Работает
    лишь для тарифа с `is_bypass` (иначе DeviceError). `gb` может быть дробным
    (суммирование welcome+promo — квота донора)."""
    gb = bypass._num_gb(gb)
    if gb <= 0:
        raise DeviceError("Количество ГБ должно быть положительным")
    row = await conn.fetchrow(
        """UPDATE devices d
              SET data_quota_gb_bonus = COALESCE(d.data_quota_gb_bonus, 0) + $1
             FROM plans p, users u
            WHERE d.id = $2 AND d.user_id = $3
              AND p.id = d.plan_id AND u.user_id = d.user_id
              AND COALESCE(p.is_bypass, FALSE) = TRUE
        RETURNING d.data_quota_gb_bonus AS bonus, p.data_quota_gb AS base,
                  p.quota_tiers, COALESCE(d.user_count, 1) AS user_count,
                  u.user_short, d.panel_email, d.device_short""",
        gb, device_id, user_id,
    )
    if not row:
        raise DeviceError("Устройство не найдено или тариф не поддерживает докупку ГБ")
    # База с учётом per-тир override квоты (иначе общая data_quota_gb).
    base_gb = bypass.tier_quota_gb(
        row["user_count"], users_store._parse_price_tiers(row["quota_tiers"]),
        row["base"],
    )
    total_gb = bypass.effective_quota_gb(base_gb, row["bonus"])
    # Переставить totalGB на origin IN-PLACE (clients/update, НЕ delete+recreate) —
    # счётчик used СОХРАНЯЕТСЯ (докупка ГБ не должна обнулять потраченный трафик;
    # раньше remove+add сбрасывал — боевой баг). Best-effort: сбой панели не
    # откатывает уже начисленную квоту (досинкается reconcile'ом/следующим /sub).
    if config.SUB_CDN_ENABLED and row["user_short"] and row["device_short"]:
        from stores import server_store
        email = row.get("panel_email") or users_store.email_for_device(row["user_short"], row["device_short"])
        origin_ids = await server_store.origin_server_ids(conn)
        if origin_ids:
            try:
                await xray_api.update_client_limits_on_all_servers(
                    email, bypass.bypass_limits(base_gb, row["bonus"]),
                    servers_filter=origin_ids)
            except Exception as e:
                log.warning("add_gb quota update fail dev=%s: %s", device_id, e)
    await sub_cache.invalidate_device(device_id)
    return total_gb


async def reprovision_origin_quota(conn, user_id: int, device_id: str) -> None:
    """Пере-провижн totalGB устройства на origin по ТЕКУЩЕМУ тарифу устройства
    (remove+add → сбрасывает счётчик used И ставит новый лимит). Для конверсии
    бонус→приёмник: у приёмника своя квота (напр. 20 ГБ), а на origin висела
    старая бонусная (0.5 ГБ) + потраченный трафик — источник истины расходился.
    Best-effort. Зовётся ТОЛЬКО когда устройство должно быть АКТИВНЫМ (add
    создаёт клиента включённым — на паузе не вызывать, иначе снимет паузу)."""
    if not config.SUB_CDN_ENABLED:
        return
    row = await conn.fetchrow(
        """SELECT COALESCE(p.is_bypass, FALSE) AS is_bypass,
                  COALESCE(d.data_quota_gb_bonus, 0) AS bonus, p.data_quota_gb AS base,
                  p.quota_tiers, COALESCE(d.user_count, 1) AS user_count,
                  u.user_short, d.panel_email, d.device_short
             FROM devices d JOIN plans p ON p.id = d.plan_id
             JOIN users u ON u.user_id = d.user_id
            WHERE d.id = $1 AND d.user_id = $2""",
        device_id, user_id,
    )
    if not row or not row["is_bypass"] or not row["user_short"] or not row["device_short"]:
        return
    base_gb = bypass.tier_quota_gb(
        row["user_count"], users_store._parse_price_tiers(row["quota_tiers"]), row["base"])
    from stores import server_store
    email = row.get("panel_email") or users_store.email_for_device(row["user_short"], row["device_short"])
    origin_ids = await server_store.origin_server_ids(conn)
    if origin_ids:
        try:
            _exits = await _assigned_exit_ids(conn, device_id, origin_ids)
            _vless_id = await _effective_vless_id(conn, device_id)
            await xray_api.remove_client_by_email(email, servers_filter=origin_ids)
            await xray_api.add_client_to_all_servers(
                _vless_id, email, servers_filter=origin_ids,
                limits=bypass.bypass_limits(base_gb, row["bonus"]),
                bypass_assigned_exits=_exits,
            )
        except Exception as e:
            log.warning("reprovision_origin_quota fail dev=%s: %s", device_id, e)
    await sub_cache.invalidate_device(device_id)


async def reset_and_carry_origin_quota(conn, user_id: int, device_id: str) -> None:
    """Месячный сброс трафика устройства на origin + ПЕРЕНОС докупленного ГБ —
    per-device версия `bypass_billing._reset_and_carry` (общая чистая логика
    `bypass.carry_bonus_gb` → «тест=бой», IO-обёртка per-device для manual resume /
    instant-topup-renew; batch-версия воркера читает used одним проходом на все).

    Порядок: читаем used с origin (счётчик прошлого месяца) → new_bonus =
    carry_bonus_gb(used, base, bonus) → обновляем `data_quota_gb_bonus` → remove+add
    с новым totalGB (счётчик обнуляется). Только реальная квота (base_gb>0);
    безлимит/не-bypass — только сброс sub-кэша. Best-effort. Зовётся когда устройство
    должно быть АКТИВНЫМ (add создаёт клиента включённым)."""
    if not config.SUB_CDN_ENABLED:
        return
    row = await conn.fetchrow(
        """SELECT COALESCE(p.is_bypass, FALSE) AS is_bypass,
                  COALESCE(d.data_quota_gb_bonus, 0) AS bonus, p.data_quota_gb AS base,
                  p.quota_tiers, COALESCE(d.user_count, 1) AS user_count,
                  u.user_short, d.panel_email, d.device_short
             FROM devices d JOIN plans p ON p.id = d.plan_id
             JOIN users u ON u.user_id = d.user_id
            WHERE d.id = $1 AND d.user_id = $2""",
        device_id, user_id,
    )
    if not row or not row["is_bypass"] or not row["user_short"] or not row["device_short"]:
        return
    base_gb = bypass.tier_quota_gb(
        row["user_count"], users_store._parse_price_tiers(row["quota_tiers"]), row["base"])
    from stores import server_store
    email = row.get("panel_email") or users_store.email_for_device(row["user_short"], row["device_short"])
    origin_ids = await server_store.origin_server_ids(conn)
    if int(base_gb or 0) <= 0 or not origin_ids:
        # Безлимитный тариф (нет квоты) или нет origin — переносить нечего.
        await sub_cache.invalidate_device(device_id)
        return
    # used (up+down, байты) по всем origin-нодам для этого email.
    used_bytes = 0
    origins = [s for s in await server_store.get_active_servers()
               if s.get("id") in origin_ids]
    for s in origins:
        try:
            tr = await xray_api.get_client_traffics(s)
            v = tr.get(email) or {}
            used_bytes += int(v.get("up", 0) or 0) + int(v.get("down", 0) or 0)
        except Exception as e:
            log.warning("reset_and_carry get_traffics %s fail: %s", s.get("name"), e)
    used_gb = used_bytes // (1024 ** 3)
    new_bonus = bypass.carry_bonus_gb(used_gb, base_gb, int(row["bonus"] or 0))
    try:
        await conn.execute(
            "UPDATE devices SET data_quota_gb_bonus = $1 WHERE id = $2",
            new_bonus, device_id)
        _exits = await _assigned_exit_ids(conn, device_id, origin_ids)
        _vless_id = await _effective_vless_id(conn, device_id)
        await xray_api.remove_client_by_email(email, servers_filter=origin_ids)
        await xray_api.add_client_to_all_servers(
            _vless_id, email, servers_filter=origin_ids,
            limits=bypass.bypass_limits(base_gb, new_bonus),
            bypass_assigned_exits=_exits)
        log.info("reset+carry dev=%s used=%dГБ квота=%d пакет %s→%d",
                 device_id, used_gb, base_gb, row["bonus"], new_bonus)
    except Exception as e:
        log.warning("reset_and_carry dev=%s fail: %s", device_id, e)
    await sub_cache.invalidate_device(device_id)


# Короткая отсрочка фоновой provision_resume: гарантирует, что воркер возьмёт
# задачу ПОСЛЕ коммита транзакции-инициатора (коммит — миллисекунды), а не прочитает
# БД до него. Вместе с DB-verify в apply_resume_xray даёт post-commit-семантику без
# протягивания ops через 10+ вызывающих add_balance на денежном пути.
_RESUME_XRAY_DEFER_SEC = 3


def _filter_resume_ops_by_state(state: dict, enable_ids, disable_ids, reset_ids):
    """Чистая: отфильтровать кандидатов резюма по АКТУАЛЬНОМУ состоянию БД (источник
    правды) — так фоновая джоба/инлайн-фолбэк НИКОГДА не трогает ноды по ОТКАТИВШЕЙСЯ
    транзакции (enqueue стоит под tx; если tx откатился — БД показывает прежнее
    состояние, и мы пропускаем действие). Правила:
      • enable  — только реально активные (is_paused=False);
      • disable — только реально приостановленные (is_paused=True);
      • reset   — только активные МЕСЯЧНЫЕ (is_paused=False, billing_period='month').
    `state`: {device_id: {"is_paused": bool, "billing_period": str}} (committed-снимок).
    Неизвестный id → выкинут. Тест = бой."""
    def _ok(did, cond):
        s = state.get(str(did))
        return bool(s) and cond(s)
    en = [d for d in enable_ids if _ok(d, lambda s: not s["is_paused"])]
    dis = [d for d in disable_ids if _ok(d, lambda s: s["is_paused"])]
    rs = [d for d in reset_ids
          if _ok(d, lambda s: not s["is_paused"]
                 and str(s.get("billing_period") or "day") == "month")]
    return en, dis, rs


async def apply_resume_xray(conn, user_id: int, enable_device_ids=None,
                            disable_device_ids=None, reset_device_ids=None) -> dict:
    """xray-часть резюма подписки: enable/disable клиентов + месячный reset&carry квоты.
    Выполняется В ФОНЕ (arq-джоба `provision_resume`, с отсрочкой) ИЛИ инлайн-фолбэком
    (Redis недоступен) — так HTTP-фан-аут на ноды НЕ держит платёжный вебхук (масштаб 100к).

    **DB-verify (post-commit-гарантия):** действует ТОЛЬКО по актуальному состоянию БД
    (`_filter_resume_ops_by_state`). enqueue стоит внутри транзакции-инициатора; если та
    ОТКАТИТСЯ — джоба (на своём коннекте, после коммита) прочитает прежнее состояние и
    НИЧЕГО на нодах не тронет. Идемпотентно; per-server сбои enable → retry-mesh."""
    enable_device_ids = list(enable_device_ids or [])
    disable_device_ids = list(disable_device_ids or [])
    reset_device_ids = list(reset_device_ids or [])
    res = {"enabled": 0, "disabled": 0, "reset": 0}
    all_ids = list({*enable_device_ids, *disable_device_ids, *reset_device_ids})
    if not all_ids:
        return res

    rows = await conn.fetch(
        """SELECT d.id, COALESCE(d.is_paused, FALSE) AS is_paused,
                  COALESCE(p.billing_period, 'day') AS billing_period,
                  u.user_short, d.panel_email, d.device_short
             FROM devices d JOIN users u ON u.user_id = d.user_id
             LEFT JOIN plans p ON p.id = d.plan_id
            WHERE d.id = ANY($1::text[])""", all_ids)
    state = {str(r["id"]): r for r in rows}
    enable_ids, disable_ids, reset_ids = _filter_resume_ops_by_state(
        state, enable_device_ids, disable_device_ids, reset_device_ids)

    def _email(did):
        r = state.get(str(did))
        if not r or not r["user_short"] or not r["device_short"]:
            return None
        return r.get("panel_email") or users_store.email_for_device(r["user_short"], r["device_short"])

    enable_emails = [e for e in (_email(d) for d in enable_ids) if e]
    if enable_emails:
        _acc, failed = await xray_api.bulk_toggle_on_all_servers(enable_emails, enable=True)
        for sid in failed:
            for e in enable_emails:
                await xray_retry.enqueue_op(
                    conn, "enable", sid, e, error="resume: bulkEnable failed")
        res["enabled"] = len(enable_emails)

    # disable — через общий helper (bulkDisable + audit + инвалидация sub_cache).
    if disable_ids:
        res["disabled"] = await users_store.pause_devices_xray_disable(conn, disable_ids)

    # Месячный reset+carry (origin) — АВТОРИТЕТНО для origin, поэтому после enable.
    for did in reset_ids:
        try:
            await reset_and_carry_origin_quota(conn, int(user_id), str(did))
            res["reset"] += 1
        except Exception as e:
            log.warning("apply_resume_xray reset dev=%s fail: %s", did, e)
    return res


async def enqueue_resume_xray(conn, user_id: int, enable_device_ids=None,
                             disable_device_ids=None, reset_device_ids=None) -> None:
    """Ставит ОТСРОЧЕННУЮ фоновую `provision_resume` (xray-часть резюма вне синхронного
    пути вебхука/кнопки). Отсрочка `_RESUME_XRAY_DEFER_SEC` → воркер берёт задачу уже
    ПОСЛЕ коммита tx-инициатора (вместе с DB-verify = post-commit без протягивания ops).
    Фолбэк: enqueue не удался (Redis недоступен) → инлайн, чтобы не потерять провижн
    (инлайн на том же коннекте видит свои же изменения — провижнит верно). Пусто → no-op."""
    enable_device_ids = list(enable_device_ids or [])
    disable_device_ids = list(disable_device_ids or [])
    reset_device_ids = list(reset_device_ids or [])
    if not (enable_device_ids or disable_device_ids or reset_device_ids):
        return
    from core import arq_client
    job = await arq_client.enqueue(
        "provision_resume", int(user_id),
        enable_device_ids=enable_device_ids,
        disable_device_ids=disable_device_ids,
        reset_device_ids=reset_device_ids,
        _defer_by=_RESUME_XRAY_DEFER_SEC)
    if job is None:
        # Redis недоступен → инлайн, иначе ноды остались бы рассинхронизированы до reconcile.
        await apply_resume_xray(conn, user_id, enable_device_ids,
                                disable_device_ids, reset_device_ids)


async def add_bonus_quota_from_plan(conn, user_id: int, device_id: str,
                                    grant_plan_id) -> float:
    """Суммирование квоты welcome+promo: прибавить квоту тарифа-донора
    (`grant_plan_id`) к `data_quota_gb_bonus` устройства, когда бонусы
    стыкуются (промо ПРОДЛЕВАЕТ существующее welcome-устройство — квота обоих
    складывается: 0.5 приветственный + 2 промо → 2.5). Best-effort: донор без
    квоты / не bypass, устройство не bypass — ничего не делаем (возврат 0), НЕ
    роняем активацию промо. Возврат — добавленные ГБ."""
    if not grant_plan_id:
        return 0.0
    # Донор (grant) и текущий тариф устройства (dev) + тир устройства — один запрос.
    row = await conn.fetchrow(
        """SELECT COALESCE(gp.is_bypass, FALSE) AS grant_bypass,
                  gp.data_quota_gb, gp.quota_tiers, gp.billing_period AS donor_period,
                  dp.billing_period AS target_period, dp.data_quota_gb AS target_base,
                  dp.quota_tiers AS target_tiers,
                  COALESCE(dp.is_bypass, FALSE) AS dev_bypass,
                  COALESCE(d.user_count, 1) AS user_count
             FROM devices d
             JOIN plans dp ON dp.id = d.plan_id
             JOIN plans gp ON gp.id = $1
            WHERE d.id = $2 AND d.user_id = $3""",
        int(grant_plan_id), device_id, int(user_id),
    )
    if row and row["donor_period"] == row["target_period"] == "term":
        target = bypass.tier_quota_gb(row["user_count"], users_store._parse_price_tiers(row["target_tiers"]),
                                      row["target_base"])
        add = bypass.tier_quota_gb(row["user_count"], users_store._parse_price_tiers(row["quota_tiers"]),
                                   row["data_quota_gb"])
        if not target or not add:
            return 0.0
        await conn.execute("UPDATE devices SET data_quota_gb_bonus=data_quota_gb_bonus+$1 WHERE id=$2",
                           float(add), device_id)
        return float(add)
    if not row or not row["grant_bypass"] or not row["dev_bypass"]:
        return 0.0  # донор/устройство не обход-тариф — суммировать нечего
    add = bypass.tier_quota_gb(
        row["user_count"], users_store._parse_price_tiers(row["quota_tiers"]),
        row["data_quota_gb"])
    if not add or add <= 0:
        return 0.0  # у донора нет квоты (безлимит) — ничего не прибавляем
    await add_gb(conn, int(user_id), device_id, add)
    return float(add)


async def buy_gb(conn, user_id: int, device_id: str, gb: int | None = None) -> dict:
    """Докупка ГБ юзером (бот/ЛК): списывает `gb × ₽/ГБ` с баланса и зовёт
    `add_gb` (инкремент пакета + переустановка totalGB на origin). Возврат
    {gb, price, charged, total_gb}. Цена/размер пака — из business_settings
    (`overage_price_per_gb`/`gb_pack_size`), без хардкода. Только для is_bypass
    (иначе DeviceError); недостаточно баланса → InsufficientBalanceError."""
    from stores import bypass_settings
    gb = int(gb) if gb else bypass_settings.gb_pack_size()
    if gb <= 0:
        raise DeviceError("Количество ГБ должно быть положительным")
    # Пред-проверка: устройство юзера и это обход-тариф (иначе не списываем).
    dev = await conn.fetchrow(
        """SELECT COALESCE(p.is_bypass, FALSE) AS is_bypass, d.device_short
             FROM devices d JOIN plans p ON p.id = d.plan_id
            WHERE d.id = $1 AND d.user_id = $2""",
        device_id, user_id,
    )
    if not dev:
        raise DeviceError("Устройство не найдено")
    if not dev["is_bypass"]:
        raise DeviceError("Докупка трафика доступна только для обход-тарифа")
    price = bypass.gb_purchase_price(gb, bypass_settings.overage_price_per_gb())
    bal = float(await conn.fetchval(
        "SELECT (balance_main + balance_bonus)::float8 FROM users WHERE user_id = $1",
        user_id) or 0.0)
    if bal < price:
        raise InsufficientBalanceError(price, bal)
    charged = await users_store.charge_activation(
        conn, user_id, price, "Докупка трафика",
        f"{dev['device_short'] or device_id[:8]}: +{gb} ГБ",
    )
    total_gb = await add_gb(conn, user_id, device_id, gb)
    return {"gb": gb, "price": price, "charged": charged, "total_gb": total_gb}


_BQU_CACHE_KEY = "bqu:origin_used"   # карта email→used_bytes с origin, кэш 5 мин
_BQU_TTL_SEC = 300


async def _origin_used_map_cached() -> dict[str, int]:
    """email → used_bytes (up+down) со всех origin-нод, кэш в Redis 5 мин: один
    вызов панели на ВСЕХ обход-юзеров, а не на каждый показ ЛК (правило ×100k)."""
    import json as _json
    from core import redis_store
    try:
        cached = await redis_store.get(_BQU_CACHE_KEY)
        if cached:
            return _json.loads(cached)
    except Exception:
        pass
    from stores import server_store
    used: dict[str, int] = {}
    try:
        servers = await server_store.get_active_servers()
    except Exception:
        return used
    for s in servers:
        if not s.get("is_origin"):
            continue
        try:
            tr = await xray_api.get_client_traffics(s)
        except Exception as e:
            log.warning("quota used-map %s fail: %s", s.get("name"), e)
            continue
        for email, v in tr.items():
            used[email] = used.get(email, 0) + \
                int(v.get("up", 0) or 0) + int(v.get("down", 0) or 0)
    try:
        await redis_store.setex(_BQU_CACHE_KEY, _json.dumps(used), _BQU_TTL_SEC)
    except Exception:
        pass
    return used


def _quota_from_row(row, used_map: dict[str, int]) -> dict:
    """Строка устройства+тарифа (is_bypass) + карта email→used_bytes → прогресс
    квоты. Чистая обвязка над bypass.tier_quota_gb/effective_quota_gb/
    quota_progress (сама логика — там, тестируется без БД)."""
    base = bypass.tier_quota_gb(
        row["user_count"], users_store._parse_price_tiers(row["quota_tiers"]),
        row["data_quota_gb"])
    total = bypass.effective_quota_gb(base, row["bonus"])
    used_bytes = 0
    if row["user_short"] and row["device_short"]:
        email = row.get("panel_email") or users_store.email_for_device(row["user_short"], row["device_short"])
        used_bytes = used_map.get(email, 0)
    return bypass.quota_progress(used_bytes, total)


async def bypass_quota_usage(conn, user_id: int, device_id: str) -> dict | None:
    """Прогресс по квоте месячного (обход) устройства: {used_gb, total_gb,
    percent}. None если устройство не обход-тарифа (прогресс-бар не рисуем).
    used берём с origin (кэш 5 мин); total = квота тира + докупка."""
    row = await conn.fetchrow(
        """SELECT COALESCE(p.is_bypass, FALSE) AS is_bypass,
                  COALESCE(d.is_bonus, FALSE) AS is_bonus,
                  COALESCE(d.user_count, 1) AS user_count,
                  COALESCE(d.data_quota_gb_bonus, 0) AS bonus,
                  CASE WHEN ap.id IS NULL THEN p.data_quota_gb ELSE ap.quota_gb END data_quota_gb,
                  CASE WHEN ap.id IS NULL THEN p.quota_tiers END quota_tiers, u.user_short, d.panel_email, d.device_short,
                  p.billing_period, d.term_used_bytes
             FROM devices d JOIN plans p ON p.id = d.plan_id
             LEFT JOIN subscriptions sub ON sub.device_id=d.id
             LEFT JOIN subscription_periods ap ON ap.id=sub.active_period_id
             JOIN users u ON u.user_id = d.user_id
            WHERE d.id = $1 AND d.user_id = $2""",
        device_id, user_id,
    )
    if row and row["billing_period"] == "term":
        from stores import term_quota
        return term_quota.progress(row)
    # Бонус-устройство пробного обход-тарифа (is_bonus) тоже имеет квоту на
    # origin — показываем шкалу и для него, не только для «чистых» is_bypass.
    if not row or not (row["is_bypass"] or row["is_bonus"]):
        return None
    return _quota_from_row(row, await _origin_used_map_cached())


async def bypass_quota_bytes(conn, user_id: int, device_id: str) -> tuple[int, int] | None:
    """(used_bytes, total_bytes) для заголовка subscription-userinfo клиента
    (показывает «X из Y ГБ» в приложении). None если устройство не обход-тарифа
    или без квоты (total=0 → «безлимит», заголовок не трогаем)."""
    q = await bypass_quota_usage(conn, user_id, device_id)
    if not q or not q.get("total_gb"):
        return None
    total_b = bypass.quota_bytes(q["total_gb"])
    used_b = int(round(float(q.get("used_gb") or 0) * bypass._GB_BYTES))
    return used_b, total_b


async def bypass_quota_usage_map(conn, user_id: int) -> dict[str, dict]:
    """Прогресс по квоте для ВСЕХ обход-устройств юзера за один вызов: карта
    {device_id: {used_gb, total_gb, percent}}. Один запрос БД + один (кэш 5 мин)
    вызов origin-панели на все устройства — для карточек списка ЛК/бота, не
    fetch на каждую (правило ×100k). Пусто если обход-устройств нет."""
    rows = await conn.fetch(
        """SELECT d.id AS device_id, COALESCE(d.user_count, 1) AS user_count,
                  COALESCE(d.data_quota_gb_bonus, 0) AS bonus,
                  CASE WHEN ap.id IS NULL THEN p.data_quota_gb ELSE ap.quota_gb END data_quota_gb,
                  CASE WHEN ap.id IS NULL THEN p.quota_tiers END quota_tiers, u.user_short, d.panel_email, d.device_short,
                  p.billing_period, d.term_used_bytes
             FROM devices d JOIN plans p ON p.id = d.plan_id
             LEFT JOIN subscriptions sub ON sub.device_id=d.id
             LEFT JOIN subscription_periods ap ON ap.id=sub.active_period_id
             JOIN users u ON u.user_id = d.user_id
            WHERE d.user_id = $1
              AND (p.billing_period='term' OR COALESCE(p.is_bypass, FALSE) OR COALESCE(d.is_bonus, FALSE))""",
        user_id,
    )
    if not rows:
        return {}
    from stores import term_quota
    legacy = [r for r in rows if r["billing_period"] != "term"]
    used_map = await _origin_used_map_cached() if legacy else {}
    result = {r["device_id"]: _quota_from_row(r, used_map) for r in legacy}
    for row in rows:
        if row["billing_period"] == "term" and (q := term_quota.progress(row)):
            result[row["device_id"]] = q
    return result
