"""Sprint 3.C: Redis-кеш для /sub + write-behind очередь IP-логов.

Дизайн:
  • sub:resp:{device_id}  — JSON body+headers (TTL ~60s, инвалидируется на
    delete_device / update_device_key)
  • sub:ips:{device_id}   — ZSET {ip → unix_ts}, sliding window 7 дней;
    счётчик уникальных IP = ZCARD после ZREMRANGEBYSCORE
  • sub:ipq               — LIST для write-behind IP-логов;
    arq cron drain_sub_ip_queue раз в 30s сбрасывает в Postgres
    (device_ip_log) batch-UPSERT'ом

Изолирована от sessions/arq/ratelimit — REDIS_DB_SUB_CACHE (по умолчанию 3).

Fail-soft: если Redis недоступен — log.warning + None, /sub откатывается
на DB-path как раньше (Sprint 3.B и до). Никогда не должно ломать /sub.
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import time

from redis.asyncio import Redis
from redis.asyncio.connection import BlockingConnectionPool

from core import config



def _ip_to_subnet(ip: str) -> str:
    """Нормализует IP к подсети (SUB_IP_GROUP_PREFIX_V4/V6).
    Мобильные операторы выделяют IP из одного пула — без группировки
    юзер быстро набивал лимит на смене IP. Возвращает строку вида
    '93.184.216.0/24' (IPv4) или '2606:4700:4700::/64' (IPv6).
    На ошибке парсинга возвращает исходный IP (graceful)."""
    try:
        addr = ipaddress.ip_address(ip)
        prefix = (config.SUB_IP_GROUP_PREFIX_V4 if addr.version == 4
                  else config.SUB_IP_GROUP_PREFIX_V6)
        net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
        return str(net)
    except ValueError:
        return ip

log = logging.getLogger("sub_cache")

# Длина sliding window для IP-счётчика — конфигурируется через config.
_IP_WINDOW_SEC = config.SUB_IP_WINDOW_DAYS * 86400

# TTL кеша рендера /sub. РАНЬШЕ был 60с — это снимало нагрузку только с частых
# ретраев, но НЕ с реального трафика: приложение дёргает /sub раз в минуты-часы,
# т.е. почти каждый запрос был cache-miss → живой веер к ПАНЕЛЯМ всех закреплённых
# нод (на дальних нодах → ConnectTimeout). Тело подписки устройства меняется ТОЛЬКО
# при реальном событии (тариф/серверы/хост-порт инбаунда/ротация ключа/пауза-стоп),
# и ВСЕ эти пути ЯВНО флашат кэш (invalidate_device / invalidate_all_response_cache /
# links_updated_at=NULL + биллинг-флаш пауз/стопов). Значит короткий TTL — лишняя
# перестраховка, создающая почти весь веер. Длинный TTL (деф. 1ч) снимает панель с
# критического пути /sub: устройство ходит на ноду максимум раз в TTL, а не каждые
# несколько минут. Корректность держится на явной инвалидации; TTL ограничен часами
# (не бесконечен), чтобы НЕпокрытый флашем дрейф само-зажил в течение TTL.
# Hot-reload через business_settings.json (`sub_cache_ttl_sec`); пол — 5с.
RESP_CACHE_TTL_SEC = 3600         # дефолт (fallback, если business_settings пуст)
# Phase 3c: обход-тариф БОЛЬШЕ не держим на коротком TTL. Квота «X из Y ГБ» динамична и
# теперь считается СВЕЖЕЙ на каждой отдаче из кэша (web._serve_cached_entry: used из
# 5-мин-кэша origin, total из БД), поэтому тело bypass живёт на том же длинном TTL, что и
# у всех — панель дёргается реже (убран костыль `sub_cache_ttl_bypass_sec`/300с).


def _resp_cache_ttl() -> int:
    """TTL кеша /sub (сек) из business_settings (hot-reload), fallback 3600. ≥5.
    ⚠️ Ключ — ЗАГЛАВНЫМИ `SUB_CACHE_TTL_SEC` (как ВСЕ остальные ключи файла).
    До ноя-2026 читался строчными `sub_cache_ttl_sec` → из-за регистра
    (`business_settings.get` регистрозависим) значение из файла МОЛЧА игнорилось,
    всегда брался дефолт. Единственный был лоу-кейс ключ в коде — исправлен."""
    from core import business_settings as _bs
    return max(5, _bs.get_int("SUB_CACHE_TTL_SEC", RESP_CACHE_TTL_SEC))

# Имя ключа очереди write-behind IP-логов (LIST). Воркер дренирует его
# crom'ом drain_sub_ip_queue каждые 30s.
_IPQ_KEY = "sub:ipq"

# Максимум IP-записей за один drain — защита от unbounded memory при
# деградации воркера. На больше — следующий cron заберёт.
IPQ_DRAIN_MAX = 5000


_pool: BlockingConnectionPool | None = None
_redis: Redis | None = None


async def _get_redis() -> Redis:
    global _pool, _redis
    if _redis is None:
        _pool = BlockingConnectionPool(
            host=config.REDIS_HOST,
            port=config.REDIS_PORT,
            db=config.REDIS_DB_SUB_CACHE,
            max_connections=20,
            timeout=2,
            decode_responses=True,
            socket_timeout=2,
            socket_connect_timeout=2,
        )
        _redis = Redis(connection_pool=_pool)
        log.info("Sub-cache Redis ready (db=%d)", config.REDIS_DB_SUB_CACHE)
    return _redis


# ──────────── Окно обслуживания нод (ночной рестарт x-ui) ────────────
# Пока окно активно, /sub НЕ ходит на панели за пересборкой несвежего тела: панели в
# этот момент перезапускаются и вернули бы НЕПОЛНЫЙ конфиг (часть нод не ответит), а он
# лёг бы в кэш на час. Клиенту отдаём last-good — он этого не замечает. Новый клиент
# (кэша нет вовсе) собирается как обычно: без конфигурации его оставлять нельзя.
_K_MAINT = "sub:maintenance"


async def set_maintenance(ttl_sec: int) -> bool:
    """Включить окно обслуживания на ttl_sec секунд (повторный вызов продлевает/сокращает).
    Сам ключ живёт по TTL — если воркер упадёт посреди прогона, окно закроется само."""
    ttl = max(1, int(ttl_sec or 0))
    try:
        r = await _get_redis()
        await r.set(_K_MAINT, "1", ex=ttl)
        return True
    except Exception as e:                                   # noqa: BLE001
        log.warning("set_maintenance fail: %s", e)
        return False


async def clear_maintenance() -> bool:
    try:
        r = await _get_redis()
        await r.delete(_K_MAINT)
        return True
    except Exception as e:                                   # noqa: BLE001
        log.warning("clear_maintenance fail: %s", e)
        return False


async def maintenance_active() -> bool:
    """Идёт ли сейчас окно обслуживания. Redis недоступен → False (ведём себя как
    обычно: лучше пересобрать, чем отказать)."""
    try:
        r = await _get_redis()
        return bool(await r.get(_K_MAINT))
    except Exception:                                        # noqa: BLE001
        return False


# ──────────── Response cache ────────────

def _resp_key(device_id: str) -> str:
    return f"sub:resp:{device_id}"


async def term_access(pool, device_id):
    """Check paid access before any cache hit, including stale and background paths."""
    async with asyncio.timeout(3):
        return await pool.fetchrow("""
            SELECT s.revision,p.ends_at,p.tier,s.slot_mode,
              (p.starts_at<=statement_timestamp() AND statement_timestamp()<p.ends_at AND NOT coalesce(d.is_paused,false)
               AND NOT d.term_blocked AND NOT coalesce(u.is_deleted,false)
               AND NOT u.subscription_stopped AND NOT u.is_frozen AND NOT u.is_chargeback_banned
               AND s.sync_state IN ('ready','partial')) AS allowed
            FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
              JOIN devices d ON d.id=s.device_id JOIN users u ON u.user_id=d.user_id
            WHERE s.device_id=$1
        """,device_id)


def valid_term_entry(entry, access):
    if access is None:
        return not entry.get("access_revision")
    return (access["allowed"] and entry.get("access_revision")==access["revision"]
            and time.time()<access["ends_at"].timestamp())


async def get_cached_response(device_id: str) -> dict | None:
    """Возвращает {"body": str, "happ_routing": str|None,
    "expires_at_unix": int|None} или None при miss/fail."""
    try:
        r = await _get_redis()
        raw = await r.get(_resp_key(device_id))
        if not raw:
            return None
        return json.loads(raw)
    except Exception as e:
        log.warning("get_cached_response fail (%s): %s", device_id, e)
        return None


async def set_cached_response(device_id: str, body: str,
                              happ_routing: str | None,
                              expires_at_unix: int | None = None,
                              fmt: str = "plain",
                              kind: str | None = None,
                              total_bytes: int = 0,
                              used_bytes: int = 0,
                              announce: str | None = None,
                              ttl: int | None = None,
                              is_bypass: bool = False,
                              user_id: int | None = None,
                              has_tg: bool | None = None,
                              has_email: bool | None = None,
                              access_revision: int | None = None) -> None:
    """Кладём отрендеренное тело /sub в кеш. expires_at_unix кладётся
    рядом чтобы на cache hit headers subscription-userinfo собирались
    без DB-запроса. fmt='plain'|'json' + kind (incy/happ/generic для json) —
    чтобы cache-hit отдал корректный формат/вариант, а не plain-тело
    JSON-клиенту. total_bytes/used_bytes — квота обход-тарифа для заголовка (фолбэк;
    на отдаче из кэша для bypass считается свежей — см. web._serve_cached_entry).
    ttl — явный TTL (сек); None → _resp_cache_ttl() (длинный, единый для всех).
    is_bypass/user_id — чтобы на cache-hit освежить квоту «X из Y ГБ» (Phase 3c). fail-soft."""
    try:
        r = await _get_redis()
        payload = json.dumps({
            "body": body,
            "happ_routing": happ_routing,
            "expires_at_unix": expires_at_unix,
            "access_revision": access_revision,
            "fmt": fmt,
            "kind": kind,
            "total_bytes": int(total_bytes or 0),
            "used_bytes": int(used_bytes or 0),
            "announce": announce,
            # Phase 3 (SWR): built_at — когда собрано (возраст → fresh/stale), stale —
            # soft-флаш «пометить несвежим, но держать как last-good» (serve-stale).
            # Читатели до Phase 3 эти поля игнорят (аддитивно).
            "built_at": time.time(),
            "stale": False,
            # Phase 3c: квота у обход-тарифа ДИНАМИЧНА — на отдаче из кэша считаем свежей
            # (web._serve_cached_entry), total_bytes/used_bytes в теле — лишь фолбэк.
            "is_bypass": bool(is_bypass),
            "user_id": int(user_id) if user_id is not None else None,
            # Способы входа юзера — для «умных» кнопок карточки подписки
            # (web._build_sub_response), чтобы на cache-hit не ходить в БД.
            # None = не считали (легаси-запись) → кнопки по прежней логике.
            "has_tg": (None if has_tg is None else bool(has_tg)),
            "has_email": (None if has_email is None else bool(has_email)),
        })
        _ttl = int(ttl) if (ttl and ttl > 0) else _resp_cache_ttl()
        _ttl = max(5, _ttl)
        if access_revision is not None:
            _ttl = min(_ttl,int((expires_at_unix or 0) - time.time()))
            if _ttl <= 0:
                return
        await r.setex(_resp_key(device_id), _ttl, payload)
    except Exception as e:
        log.warning("set_cached_response fail (%s): %s", device_id, e)


async def invalidate_response(device_id: str) -> None:
    """ЖЁСТКИЙ O(1) сброс кэша ответа /sub (sub:resp:{id}): УДАЛЯЕТ запись (без SCAN'а
    applink-ключей, в отличие от invalidate_device). Для СТАТУС-событий (пауза/стоп/
    чарджбэк/удаление) — следующий /sub ОБЯЗАН пере-оценить статус и отдать stub, а НЕ
    рабочий конфиг из кэша (revenue-утечка). Для КОНФИГ-правок (serve-stale допустим)
    используй мягкий `mark_stale_response`. fail-soft."""
    try:
        r = await _get_redis()
        await r.delete(_resp_key(device_id))
    except Exception as e:
        log.warning("invalidate_response fail (%s): %s", device_id, e)


async def mark_stale_response(device_id: str) -> bool:
    """МЯГКИЙ флаш (Phase 3): помечает запись `stale=True`, НЕ удаляя тело и СОХРАНЯЯ TTL
    (KEEPTTL). Следующий /sub попробует пересобрать, а при неудаче отдаст ЭТО же тело
    (serve-stale) — ни outage, ни thundering-herd. Для КОНФИГ/топология-правок (правка
    ноды, состав тарифа, кнопки «сбросить кэш»). НЕ для паузы/стопа (там жёсткий
    `invalidate_response`). Возвращает True если запись была и помечена. fail-soft."""
    try:
        r = await _get_redis()
        raw = await r.get(_resp_key(device_id))
        if not raw:
            return False                 # записи нет → следующий /sub и так холодный miss
        try:
            d = json.loads(raw)
        except Exception:
            await r.delete(_resp_key(device_id))   # битьё — снести
            return False
        if d.get("stale"):
            return True                  # уже помечена
        d["stale"] = True
        await r.set(_resp_key(device_id), json.dumps(d), keepttl=True)
        return True
    except Exception as e:
        log.warning("mark_stale_response fail (%s): %s", device_id, e)
        return False


# Avoid overwriting a fresh /sub rebuild or resurrecting a key that expired during SCAN.
_MARK_IF_UNCHANGED = """
if redis.call('GET',KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET',KEYS[1],ARGV[2],'KEEPTTL')
return 1
"""


def _stale_updates(keys, values):
    updates, failed = [], 0
    for key, raw in zip(keys, values):
        if raw is None:
            continue
        try:
            if isinstance(raw, Exception):
                raise raw
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("invalid cache entry")
            if not data.get("stale"):
                data["stale"] = True
                updates.append((key, raw, json.dumps(data)))
        except Exception as exc:
            failed += 1
            log.warning("cache_flush read key_ref=%s cause=%s", _cache_ref(key), type(exc).__name__)
    return updates, failed


def _cache_ref(key):
    return hashlib.sha256(str(key).encode()).hexdigest()[:12]


async def _stale_batch(redis, keys, report):
    async with redis.pipeline(transaction=False) as pipe:
        for key in keys:
            pipe.get(key)
        values = await pipe.execute(raise_on_error=False)
    updates, errors = await asyncio.to_thread(_stale_updates, keys, values)
    report["failed"] += errors
    if not updates:
        return
    async with redis.pipeline(transaction=False) as pipe:
        for key, before, after in updates:
            pipe.eval(_MARK_IF_UNCHANGED, 1, key, before, after)
        writes = await pipe.execute(raise_on_error=False)
    for (key, _, _), result in zip(updates, writes):
        if isinstance(result, Exception):
            report["failed"] += 1
            log.warning("cache_flush write key_ref=%s cause=%s", _cache_ref(key), type(result).__name__)
        elif result:
            report["marked"] += 1
        else:
            report["changed"] += 1


async def flush_response_report():
    report = dict(marked=0, failed=0, changed=0, scanned=0, complete=False)
    batch = []

    async def flush():
        try:
            async with asyncio.timeout(6):
                await _stale_batch(redis, batch, report)
        except Exception as exc:
            report["failed"] += len(batch)
            log.error("cache_flush batch_end=%d cause=%s", report["scanned"], type(exc).__name__)
        batch.clear()

    try:
        async with asyncio.timeout(45):
            redis = await _get_redis()
            async for key in redis.scan_iter(match="sub:resp:*", count=256):
                report["scanned"] += 1
                batch.append(key)
                if len(batch) >= 64:
                    await flush()
            if batch:
                await flush()
            report["complete"] = True
    except Exception as exc:
        log.error("cache_flush interrupted scanned=%d marked=%d cause=%s",
                  report["scanned"], report["marked"], type(exc).__name__)
    return report


async def mark_all_stale_response() -> int:
    """Keep the original count API for configuration invalidation."""
    return (await flush_response_report())["marked"]


async def invalidate_device(device_id: str) -> None:
    """Сбрасывает все кеши по этому device_id: response + IP-zset + per-app
    ссылки. Вызывается из delete_device / update_device_key.
    fail-soft — никогда не должно ронять основной flow."""
    try:
        r = await _get_redis()
        await r.delete(_resp_key(device_id), _ips_key(device_id))
        # Кэш per-app ссылок (sub:applink:{device_id}:{app_id}) — все app_id.
        async for key in r.scan_iter(match=f"sub:applink:{device_id}:*", count=100):
            try:
                await r.unlink(key)
            except Exception:
                pass  # мог TTL'ануться между SCAN и UNLINK — норма
    except Exception as e:
        log.warning("invalidate_device fail (%s): %s", device_id, e)


# ──────────── DEBUG-ключи: множество device_id для быстрого exempt в /sub ─────
# Проверки /sub (HWID-enforce, IP-лимит) идут ДО загрузки строки устройства и
# до кэша, поэтому «это debug-ключ?» надо знать дёшево и рано. Держим set в
# Redis (O(1) sismember, у нас и так ≥2 Redis-обращения на /sub). Наполняется
# при создании/удалении debug-ключа в админке. fail-soft: потеря set (флаш
# Redis) = debug-ключ ведёт себя как обычный — не критично, пере-пометить.
_DEBUG_SET_KEY = "sub:debug_ids"


async def mark_debug_device(device_id: str, on: bool) -> None:
    """Добавить/убрать device_id в set debug-ключей. fail-soft."""
    try:
        r = await _get_redis()
        if on:
            await r.sadd(_DEBUG_SET_KEY, device_id)
        else:
            await r.srem(_DEBUG_SET_KEY, device_id)
    except Exception as e:
        log.warning("mark_debug_device fail (%s): %s", device_id, e)


async def is_debug_device(device_id: str) -> bool:
    """True если device_id помечен как debug-ключ. fail-soft → False."""
    try:
        r = await _get_redis()
        return bool(await r.sismember(_DEBUG_SET_KEY, device_id))
    except Exception as e:
        log.warning("is_debug_device fail (%s): %s", device_id, e)
        return False


# ──────────── Load-map cache (глобальная, для порядка выдачи /sub) ────────────
# Карта server_id→нагрузка, по которой /sub сортирует закреплённые серверы
# («наименее нагруженный — первым»). Глобальная (одна на всех), обновляется раз
# в SUB_LOAD_ORDER_TTL_SEC (дефолт сутки): порядок стабилен сутки + один GROUP BY
# в сутки вместо одного на каждый cache-miss. См. server_store.server_load_map_cached.
_LOADMAP_KEY = "sub:loadmap"


async def get_cached_load_map() -> dict[int, int] | None:
    """Закэшированная карта нагрузки {server_id: bytes} или None при miss/fail."""
    try:
        r = await _get_redis()
        raw = await r.get(_LOADMAP_KEY)
        if raw:
            return {int(k): int(v) for k, v in json.loads(raw).items()}
    except Exception as e:
        log.warning("get_cached_load_map fail: %s", e)
    return None


async def set_cached_load_map(m: dict[int, int], ttl: int) -> None:
    """Кладёт карту нагрузки в кэш на ttl секунд. fail-soft."""
    try:
        r = await _get_redis()
        await r.setex(_LOADMAP_KEY, int(ttl),
                      json.dumps({str(k): int(v) for k, v in m.items()}))
    except Exception as e:
        log.warning("set_cached_load_map fail: %s", e)


# ──────────── App-link cache (per device+app) ────────────
# Кэш результата core.app_links.build_app_link по (device_id, app_id): чтобы не
# шифровать/не дёргать crypto-API на каждый показ экрана приложения (общий для
# бота и сайта). device_id — ротируемый UUID, поэтому «Обновить ключ»
# (update_device_key меняет id) автоматически даёт новый ключ кэша →
# перегенерация; delete/rotate дополнительно зовут invalidate_device.
APPLINK_CACHE_TTL_SEC = 30 * 86400  # safety-TTL для осиротевших ключей


def _applink_key(device_id: str, app_id: str) -> str:
    return f"sub:applink:{device_id}:{app_id}"


async def get_cached_applink(device_id: str, app_id: str) -> dict | None:
    """Закэшированный AppLink (как dict) или None при miss/fail."""
    try:
        r = await _get_redis()
        raw = await r.get(_applink_key(device_id, app_id))
        return json.loads(raw) if raw else None
    except Exception as e:
        log.warning("get_cached_applink fail (%s/%s): %s", device_id, app_id, e)
        return None


async def set_cached_applink(device_id: str, app_id: str, data: dict) -> None:
    """Кладёт AppLink (как dict) в кэш. fail-soft."""
    try:
        r = await _get_redis()
        await r.setex(_applink_key(device_id, app_id),
                      APPLINK_CACHE_TTL_SEC, json.dumps(data))
    except Exception as e:
        log.warning("set_cached_applink fail (%s/%s): %s", device_id, app_id, e)


async def invalidate_all_response_cache() -> int:
    """Стирает ВСЕ ключи sub:resp:* в Redis (только рендер-кеш /sub,
    без IP-zset — их трогать не надо). Возвращает число удалённых ключей.

    Вызывается при админских правках, влияющих на генерацию ссылок для
    всех устройств (inbound overrides: host, url_params, port hopping).
    SCAN + UNLINK — non-blocking для больших БД. fail-soft."""
    deleted = 0
    try:
        r = await _get_redis()
        async for key in r.scan_iter(match="sub:resp:*", count=500):
            try:
                await r.unlink(key)
                deleted += 1
            except Exception:
                # Ключ мог TTL'ануться между SCAN и UNLINK — норма.
                pass
    except Exception as e:
        log.warning("invalidate_all_response_cache fail: %s", e)
    return deleted


# ──────────── IP tracking (ZSET) ────────────

def _ips_key(device_id: str) -> str:
    return f"sub:ips:{device_id}"


async def track_ip(device_id: str, ip: str) -> int:
    """Записывает IP-ПОДСЕТЬ в sliding-window ZSET (см. _ip_to_subnet),
    возвращает текущее число уникальных подсетей. fail-soft: при ошибке
    Redis возвращает 0 — web.py откатывается на DB-tracking."""
    try:
        r = await _get_redis()
        now = int(time.time())
        cutoff = now - _IP_WINDOW_SEC
        key = _ips_key(device_id)
        member = _ip_to_subnet(ip)
        # Pipeline: atomic ZADD + ZREMRANGEBYSCORE + ZCARD одним round-trip'ом.
        async with r.pipeline(transaction=False) as p:
            p.zadd(key, {member: now})
            p.zremrangebyscore(key, "-inf", cutoff)
            p.zcard(key)
            # TTL: на случай если устройство удалят без вызова invalidate.
            # +2 дня сверху окна — запас на edge cases.
            p.expire(key, _IP_WINDOW_SEC + 2 * 86400)
            results = await p.execute()
        return int(results[2] or 0)
    except Exception as e:
        log.warning("track_ip fail (%s, %s): %s", device_id, ip, e)
        return 0


async def count_ips(device_id: str) -> int:
    """Только подсчёт уникальных IP в окне, БЕЗ записи нового. Для
    SUB_EXEMPT_IPS — админский IP не должен утяжелять счётчик."""
    try:
        r = await _get_redis()
        now = int(time.time())
        cutoff = now - _IP_WINDOW_SEC
        key = _ips_key(device_id)
        async with r.pipeline(transaction=False) as p:
            p.zremrangebyscore(key, "-inf", cutoff)
            p.zcard(key)
            results = await p.execute()
        return int(results[1] or 0)
    except Exception as e:
        log.warning("count_ips fail (%s): %s", device_id, e)
        return 0


# ──────────── Write-behind IP queue ────────────

async def enqueue_ip_write(device_id: str, ip: str) -> None:
    """Кладём IP-лог в Redis-очередь для batch-INSERT'а из воркера.
    fail-soft — если очередь не работает, IP пропадёт из device_ip_log,
    но Redis ZSET всё ещё ведёт sliding-window счёт.

    Длина очереди ОГРАНИЧЕНА `SUB_IPQ_MAX_LEN` (LPUSH+LTRIM одним pipeline).
    Раньше LPUSH был безлимитным, а дренаж ограничен `IPQ_DRAIN_MAX` за тик
    cron — то есть при деградации воркера (drain не идёт вовсе) или при потоке
    `/sub` выше ёмкости дренажа список рос МОНОТОННО в памяти Redis. Дальше OOM
    валил разом rate-limit (а он на auth fail-open → открывался brute-force),
    sub_cache и очереди arq. Дропаем СТАРЕЙШИЕ записи (хвост списка): IP-лог
    вспомогательный, счёт уникальных IP ведёт ZSET, а не эта очередь.
    """
    try:
        r = await _get_redis()
        payload = json.dumps({"d": device_id, "ip": ip})
        max_len = int(getattr(config, "SUB_IPQ_MAX_LEN", 0) or 0)
        if max_len <= 0:                      # 0 = без ограничения (как раньше)
            await r.lpush(_IPQ_KEY, payload)
            return
        pipe = r.pipeline(transaction=False)  # один round-trip
        pipe.lpush(_IPQ_KEY, payload)
        pipe.ltrim(_IPQ_KEY, 0, max_len - 1)
        await pipe.execute()
    except Exception as e:
        log.warning("enqueue_ip_write fail: %s", e)


async def drain_ip_queue(conn, max_n: int = IPQ_DRAIN_MAX) -> int:
    """Дренируем очередь в Postgres. Вызывается из arq cron каждые 30s.
    Возвращает число обработанных IP-логов. Транзакция per-batch.

    Стратегия: RPOPLPUSH в temp-list НЕ используется (одна нода, нет ризка
    потери). LPOP с COUNT=N — атомарно достаёт N элементов одним round-trip'ом.
    INSERT ... ON CONFLICT (device_id, ip) DO UPDATE last_seen_at = NOW().
    """
    r = await _get_redis()
    items = await r.lpop(_IPQ_KEY, count=max_n)
    if not items:
        return 0
    if isinstance(items, str):  # redis-py возвращает list при count, str без
        items = [items]
    rows = []
    for raw in items:
        try:
            d = json.loads(raw)
            rows.append((d["d"], d["ip"]))
        except Exception:
            continue
    if not rows:
        return 0
    # executemany с ON CONFLICT — последняя запись «выигрывает» (last_seen_at = NOW).
    await conn.executemany(
        """INSERT INTO device_ip_log (device_id, ip)
           VALUES ($1, $2)
           ON CONFLICT (device_id, ip) DO UPDATE SET last_seen_at = NOW()""",
        rows,
    )
    # Остаток очереди — наблюдаемая величина: если он стабильно велик, дренаж
    # не догоняет продюсера (`/sub`), и пора поднимать частоту/батч cron'а.
    if len(items) >= max_n:
        try:
            left = await r.llen(_IPQ_KEY)
            log.warning("drain_ip_queue: батч заполнен (%d), в очереди ещё %d — "
                        "дренаж не догоняет продюсера", len(rows), left)
        except Exception:
            pass
    return len(rows)


async def slot_get(key):
    from core import crypto
    try:
        async with asyncio.timeout(.4):
            raw=await (await _get_redis()).get(key)
        if raw:
            entry=json.loads(raw)
            if not entry.get("stale"):
                value=crypto.decrypt(entry["sealed"])
                if value and entry["sealed"].startswith("f1:"):
                    return value
                log.error("slot cache invalid envelope")
    except Exception as exc:
        log.warning("slot cache read cause=%s",type(exc).__name__)
    return None


async def slot_put(key,body,deadline):
    from stores.slots import seal
    try:
        ttl=min(await asyncio.to_thread(_resp_cache_ttl),int(deadline-time.time()))
        if ttl>0:
            data=json.dumps(dict(sealed=seal(body)))
            async with asyncio.timeout(.4):
                await (await _get_redis()).set(key,data,ex=ttl)
    except Exception as exc:
        log.warning("slot cache write cause=%s",type(exc).__name__)
