"""VPN-серверы в БД (управляются админкой) с фолбэком на .env.

Sprint 1.B: servers.password и servers.api_token проходят через
crypto.encrypt/decrypt — в pg_dump видны только Fernet-cipher.
Pass-through режим (SERVERS_FERNET_KEY не задан) сохраняет совместимость
с уже-deployed установками без миграции.
"""

import logging
import time

from core import config

from core import crypto

from core import db


log = logging.getLogger(__name__)

# ── Короткоживущий кэш get_active_servers ────────────────────────────────────
# get_active_servers() зовётся 3–5× на КАЖДЫЙ cache-miss /sub (grouped-ссылки +
# каждый пул + plain + сортировка), каждый раз = полный `SELECT * FROM servers`
# + Fernet-decrypt токена/пароля КАЖДОЙ строки. На 100к юзерах это заметная
# нагрузка на БД и CPU. Серверы меняются РЕДКО (правка в админке), поэтому
# держим процесс-локальный снимок на короткий TTL: один SELECT в TTL вместо
# одного на каждый под-вызов. Инвалидация — по TTL (авто-заживление) + явный
# reset_active_servers_cache() из админки при правке/вкл-выкл/удалении сервера.
# Доп. staleness vs нынешнего ничтожен: ответ /sub и так кэшируется ~300с
# (sub_cache), т.е. правки серверов долетают до клиента на том же горизонте.
_ACTIVE_CACHE_TTL_SEC = 10.0
_active_cache: tuple[float, "int | None", list[dict]] | None = None   # (ts, ver, servers)

# Такой же снимок, но БЕЗ кредов — для get_active_hosts() (proxy_pool). Отдельный кэш,
# потому что это другая проекция строки; TTL, Redis-версия и сброс — те же.
_hosts_cache: tuple[float, "int | None", list[dict]] | None = None    # (ts, ver, hosts)

# Кросс-процессная инвалидация. Снимок жил ТОЛЬКО по TTL (10с) и процесс-локально — админ
# сбрасывал кэш лишь в СВОЁМ процессе, а воркеры/web держали старые параметры сервера
# (host/ssh_port/front_ip) до истечения TTL. Сразу после переезда ноды это давало
# ConnectionRefused/таймауты на устаревший адрес. Теперь версия серверов лежит в Redis:
# мутация в админке её bump'ает (invalidate_servers), а get_active_servers опрашивает её
# (throttled) и роняет снимок во ВСЕХ процессах в пределах _VER_POLL_SEC. Redis недоступен
# → фолбэк на чистый TTL (поведение как раньше). Ключ — общий для всех процессов.
_SERVERS_VER_KEY = "siha:servers:ver"
_VER_POLL_SEC = 2.0
_ver_state: dict = {"ts": 0.0, "ver": None}   # последний опрос Redis-версии (на процесс)


def _cache_valid(cache, *, now: float, ver, ttl: float) -> bool:
    """Чистое решение: годен ли локальный снимок серверов. Годен когда снимок есть, НЕ
    старше ttl, и версия совпадает с Redis. Если версия неизвестна (ver=None, Redis
    недоступен) — решает ТОЛЬКО TTL (fail-soft). cache=(ts, ver, servers)|None. Тест=бой."""
    if cache is None:
        return False
    c_ts, c_ver, _ = cache
    if (now - c_ts) >= ttl:
        return False
    if ver is not None and c_ver != ver:
        return False
    return True


def reset_active_servers_cache() -> None:
    """ЛОКАЛЬНЫЙ сброс снимка (только этот процесс) + форс свежего опроса версии. Для
    КРОСС-процессной видимости правки (воркеры/web) зови invalidate_servers() — она ещё
    и bump'ает Redis-версию."""
    global _active_cache, _hosts_cache
    _active_cache = None
    _hosts_cache = None
    _ver_state["ts"] = 0.0


async def invalidate_servers() -> None:
    """Кросс-процессная инвалидация снимка серверов: локальный сброс + bump Redis-версии
    (прочие процессы уронят свой снимок на следующем опросе ≤ _VER_POLL_SEC). Fail-soft:
    Redis недоступен → хотя бы локальный сброс (прочие — по TTL). Зовётся из админ-мутаций
    сервера (save/delete/toggle/attach-front/detach-front/правка IP)."""
    reset_active_servers_cache()
    try:
        from core import redis_store
        await redis_store.incr(_SERVERS_VER_KEY)
    except Exception as e:  # noqa: BLE001 — инвалидация best-effort, НЕ ронять мутацию
        log.warning("invalidate_servers: bump Redis-версии не удался (%s) — прочие по TTL", e)


async def _servers_version():
    """Текущая версия серверов из Redis (throttled: ≤ раз в _VER_POLL_SEC на процесс).
    Redis недоступен/ошибка → None (вызывающий фолбэкнет на TTL). Пусто в Redis → 0."""
    now = time.monotonic()
    if _ver_state["ver"] is not None and (now - _ver_state["ts"]) < _VER_POLL_SEC:
        return _ver_state["ver"]
    try:
        from core import redis_store
        raw = await redis_store.get(_SERVERS_VER_KEY)
    except Exception:
        return None
    try:
        ver = int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        ver = 0
    _ver_state["ts"] = now
    _ver_state["ver"] = ver
    return ver


def _row_to_server(r) -> dict:
    return {
        "id":        r["id"],
        "name":      r["name"],
        "display_name": r.get("display_name", "") or "",
        "scheme":    r["scheme"],
        "host":      r["host"],
        "port":      int(r["port"]),
        "base_path": r["base_path"] or "",
        "login":     r["login"],
        "password":  crypto.decrypt(r["password"]) or "",
        "api_token": crypto.decrypt(r.get("api_token", "")) or "",
        "client_host": r.get("client_host", ""),
        "is_active": r["is_active"],
        "is_origin": bool(r.get("is_origin", False)),
        "auto_suffix": (r.get("auto_suffix") or "").strip(),
        # SSH-порт для backend forced-command (M4/lifeline); None → глобальный
        # config.NODE_SSH_PORT. Единый источник истины — карточка сервера.
        "ssh_port": (int(r["ssh_port"]) if r.get("ssh_port") is not None else None),
        # panel-over-443: секретный путь на nginx-443 ноды, проксирующий на локальную
        # панель (минует фильтруемый прямой панель-порт). Пусто → ходим прямо. Задаётся
        # кнопкой «proxy панели» в карточке ноды; активен только при PANEL_PROXY_ENABLED.
        "panel_proxy_path": (r.get("panel_proxy_path") or "").strip() or None,
        # «БЕК» (egress): интернет-трафик клиентов этой exit-ноды выходит через бек-сервер
        # (IPIP+SNAT). Бек НЕ отдельная серверная карточка — его host/ssh живут ПОЛЯМИ здесь.
        # Пусто → egress прямой. (Легаси back_server_id оставлен дормантом, не читаем.)
        "bek_host": (r.get("bek_host") or "").strip(),
        "bek_name": (r.get("bek_name") or "").strip(),
        "bek_ssh_port": (int(r["bek_ssh_port"]) if r.get("bek_ssh_port") is not None else None),
    }


def _row_to_host(r) -> dict:
    """Нода БЕЗ кредов: ровно те поля, которые читает выбор хоста
    (`proxy_pool.pool_hosts` → is_active / is_origin / host). `crypto` здесь НЕ
    вызывается — процессу, которому нужен только адрес ноды, пароль и токен панели
    не попадают даже в память.

    Терпима и к asyncpg.Record, и к dict из `config.SERVERS` (фолбэк .env): всё через
    .get(), поэтому отсутствующий ключ не роняет вызов. У .env-записей нет is_active —
    получается False, и `pool_hosts` их отбрасывает, ровно как и до этой функции
    (поведение фолбэка не меняется). ЧИСТАЯ (тест=бой)."""
    return {
        "host":      r.get("host") or "",
        "is_active": bool(r.get("is_active", False)),
        "is_origin": bool(r.get("is_origin", False)),
    }


async def origin_server_ids(conn) -> set[int]:
    """id серверов-мостов (is_origin=TRUE, Phase 5). Провижнятся как обычные ноды
    (клиент на инбаунд from-cdn с uuid=device_id), НО в /sub отдельным контейнером
    НЕ рендерятся — только синтетической СВОБОДА-записью (cdn_ctx). Пусто, если
    мостов нет → no-op для обычного прода (flag-off parity)."""
    rows = await conn.fetch(
        "SELECT id FROM servers WHERE COALESCE(is_origin, FALSE) = TRUE"
    )
    return {int(r["id"]) for r in rows}


async def _origin_filter_sql(conn, plan_id: int) -> str:
    """SQL-фрагмент для резолва серверов тарифа: для НЕ-bypass тарифа отсекает
    origin-ноды (is_origin), для bypass — пустая строка (origin остаётся членом).
    Возвращает готовый безопасный фрагмент (без пользовательского ввода)."""
    is_bypass = await conn.fetchval(
        "SELECT COALESCE(is_bypass, FALSE) FROM plans WHERE id = $1", int(plan_id),
    )
    return "" if is_bypass else " AND COALESCE(s.is_origin, FALSE) = FALSE"


async def server_load_map() -> dict[int, int]:
    """server_id → суммарный трафик (up+down, байты) за окно
    `SMART_ROUTING_LOAD_WINDOW_HOURS` (дефолт 24ч). Единая метрика нагрузки
    сервера: сортировка выдачи подписки «самый свободный сервер — первым» (и
    JSON-контейнеры, и plain-ссылки). Раньше окно было 30 дней — новый сервер
    месяц оставался «самым свободным» и на него лило всех; 24ч разгружает его за
    сутки. Сервер без снапшотов = 0 = самый свободный. Fail-soft: при ошибке
    пусто → порядок остаётся по sort_order."""
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT server_id,
                          COALESCE(SUM(delta_up_bytes + delta_down_bytes), 0)::bigint AS load
                     FROM device_traffic_snapshots
                    WHERE captured_at > NOW() - make_interval(hours => $1)
                    GROUP BY server_id""",
                int(config.SMART_ROUTING_LOAD_WINDOW_HOURS),
            )
        return {int(r["server_id"]): int(r["load"] or 0) for r in rows}
    except Exception as e:
        log.warning("server_load_map fail: %s", e)
        return {}


async def server_load_map_cached() -> dict[int, int]:
    """`server_load_map` с кэшем в Redis на `SUB_LOAD_ORDER_TTL_SEC` (дефолт
    сутки). Используется ТОЛЬКО для сортировки выдачи `/sub` («наименее
    нагруженный из закреплённых — первым»): порядок обновляется раз в сутки, а
    не на каждый рефреш, и дешевле (один GROUP BY в сутки глобально, не на
    каждый cache-miss на 100к юзерах). НАЗНАЧЕНИЕ серверов
    (`resolve_servers_for_plan` / ребаланс) кэш НЕ трогает — там свежая
    нагрузка. Fail-soft: при ошибке Redis — прямой расчёт. Пустую карту не
    кэшируем (мог быть транзиентный сбой — иначе сутки без сортировки)."""
    from stores import sub_cache
    cached = await sub_cache.get_cached_load_map()
    if cached is not None:
        return cached
    m = await server_load_map()
    if m:
        await sub_cache.set_cached_load_map(m, int(config.SUB_LOAD_ORDER_TTL_SEC))
    return m


async def plan_member_servers(conn, plan_id: int) -> set[int]:
    """МЕМБЕРШИП тарифа = все server_id из `plan_servers` ∪ серверов пулов
    `plan_pools`. **БЕЗ фильтра `is_active`** — это принципиально.

    Нужно `/sub`, чтобы отсечь из `assigned_server_ids` сервер, который УБРАЛИ
    ИЗ ТАРИФА (изменилось членство), НЕ добавляя новые (без ребаланса). Критерий
    отсечения — именно членство, а НЕ доступность: временно ВЫКЛЮЧЕННЫЙ
    (`is_active=FALSE`) или недоступный сервер, который ОСТАЁТСЯ членом тарифа,
    сюда попадает и потому НЕ отсекается из assigned — он лишь отфильтруется на
    рендере (`get_active_servers`), а когда поднимется, снова окажется в выдаче
    (self-healing). Отсекать выключенного члена из assigned нельзя — потеряли бы
    его навсегда (не ребалансим на /sub → назад бы не вернулся).

    Отдельно от `resolve_servers_for_plan` (тот берёт ОДИН наименее нагруженный
    на пул — для НАЗНАЧЕНИЯ нового устройства). Пусто = у тарифа нет биндингов
    вовсе (misconfigured) → вызывающий трактует как «не валидируем, отдаём как
    есть» (fail-soft), а не «выкинуть все»."""
    rows = await conn.fetch(
        """SELECT server_id FROM plan_servers WHERE plan_id = $1
           UNION
           SELECT ps.server_id
             FROM pool_servers ps
             JOIN plan_pools pp ON pp.pool_id = ps.pool_id
            WHERE pp.plan_id = $1""",
        int(plan_id),
    )
    return {int(r["server_id"]) for r in rows}


async def get_active_servers() -> list[dict]:
    """Только включённые серверы — для xray_api. Безопасно при любой ошибке.
    Кэшируется процесс-локально на _ACTIVE_CACHE_TTL_SEC (см. выше): на cache-miss
    /sub зовётся 3–5×, без кэша каждый раз = полный SELECT + Fernet-decrypt всех
    строк. Возвращаем свежий список-обёртку над кэш-словарями (dict'ы read-only у
    вызывающих; фильтр `_resolve_servers` и так делает list-comprehension)."""
    global _active_cache
    now = time.monotonic()
    ver = await _servers_version()   # Redis-версия (кросс-процесс); None → только TTL
    if _cache_valid(_active_cache, now=now, ver=ver, ttl=_ACTIVE_CACHE_TTL_SEC):
        return list(_active_cache[2])
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM servers WHERE is_active = TRUE ORDER BY sort_order, id"
            )
        servers = [_row_to_server(r) for r in rows] if rows else list(config.SERVERS)
    except Exception as e:
        log.warning("Не смог прочитать серверы из БД, использую .env: %s", e)
        # НЕ кэшируем фолбэк на .env — чтобы при восстановлении БД сразу перечитать.
        return list(config.SERVERS)
    _active_cache = (now, ver, servers)
    return list(servers)


async def get_active_hosts() -> list[dict]:
    """Включённые ноды БЕЗ кредов — для выбора прокси-хоста (`proxy_pool`).

    Зачем отдельно от `get_active_servers()`: тому нужен `SELECT *` и Fernet-decrypt
    пароля/токена КАЖДОЙ строки (их потребитель — xray_api). Процессу, которому нужен
    лишь адрес ноды (бот поддержки: support_bot → tg_session → proxy_pool), креды нод
    не нужны вообще, а он их получал. Побочный эффект того же места: без
    SERVERS_FERNET_KEY это давало 7 ERROR core.crypto на каждый старт sihasupport
    (аудит дек-2026) — хотя ломаться там было нечему.

    Кэш и инвалидация — как у `get_active_servers()`: процесс-локальный снимок на
    _ACTIVE_CACHE_TTL_SEC + Redis-версия (`_servers_version`), сброс через
    `reset_active_servers_cache()` / `invalidate_servers()`. Fail-soft тоже совпадает:
    при ошибке БД — проекция `config.SERVERS`, и такой снимок НЕ кэшируем (чтобы при
    восстановлении БД перечитать сразу)."""
    global _hosts_cache
    now = time.monotonic()
    ver = await _servers_version()   # Redis-версия (кросс-процесс); None → только TTL
    if _cache_valid(_hosts_cache, now=now, ver=ver, ttl=_ACTIVE_CACHE_TTL_SEC):
        return list(_hosts_cache[2])
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT host, is_active, is_origin FROM servers "
                "WHERE is_active = TRUE ORDER BY sort_order, id"
            )
        hosts = ([_row_to_host(r) for r in rows] if rows
                 else [_row_to_host(s) for s in config.SERVERS])
    except Exception as e:
        log.warning("Не смог прочитать хосты нод из БД, использую .env: %s", e)
        return [_row_to_host(s) for s in config.SERVERS]
    _hosts_cache = (now, ver, hosts)
    return list(hosts)


async def list_servers(conn) -> list[dict]:
    rows = await conn.fetch("SELECT * FROM servers ORDER BY sort_order, id")
    servers = [_row_to_server(r) for r in rows]
    # Членство в пулах (M2M) одним запросом — без N+1. Один сервер может быть
    # в нескольких пулах, поэтому pool_ids/pool_names — списки.
    mem = await conn.fetch(
        """SELECT ps.server_id, ps.pool_id, sp.name AS pool_name
             FROM pool_servers ps JOIN server_pools sp ON sp.id = ps.pool_id
            ORDER BY sp.name, sp.id"""
    )
    by_server: dict[int, list[tuple]] = {}
    for m in mem:
        by_server.setdefault(int(m["server_id"]), []).append(
            (int(m["pool_id"]), m["pool_name"]),
        )
    for s in servers:
        pairs = by_server.get(int(s["id"]), [])
        s["pool_ids"] = [p[0] for p in pairs]
        s["pool_names"] = [p[1] for p in pairs]
    return servers


async def get_server(conn, server_id) -> dict | None:
    r = await conn.fetchrow("SELECT * FROM servers WHERE id = $1", int(server_id))
    return _row_to_server(r) if r else None


def _ssh_port_val(data: dict):
    """SSH-порт из формы: положительное целое → int, иначе None (пусто = глобальный
    config.NODE_SSH_PORT). Единый источник истины — карточка сервера."""
    raw = str(data.get("ssh_port") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


async def add_server(conn, data: dict) -> int:
    next_order = await conn.fetchval("SELECT COALESCE(MAX(sort_order)+1, 0) FROM servers")
    return await conn.fetchval(
        """INSERT INTO servers (name, display_name, scheme, host, port, base_path, login, password, api_token, client_host, is_active, sort_order, is_origin, auto_suffix, ssh_port)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15) RETURNING id""",
        data["name"], (data.get("display_name") or "").strip(),
        data.get("scheme", "https"), data["host"], int(data.get("port", 2053)),
        data.get("base_path", ""), data.get("login", "admin"),
        crypto.encrypt(data.get("password", "admin")),
        crypto.encrypt(data.get("api_token", "")),
        data.get("client_host", ""), bool(data.get("is_active", True)), next_order,
        bool(data.get("is_origin", False)), (data.get("auto_suffix") or "").strip() or None,
        _ssh_port_val(data),
    )


async def enroll_update_connection(conn, server_id, *, host: str, port: int,
                                   base_path: str, login: str, api_token: str,
                                   ssh_port, name: str = "", display_name: str = "",
                                   client_host: str = "") -> None:
    """Саморегистрация ноды (enroll-exit edit): обновить панель-подключение карточки
    (host/port/base_path/login/api_token/ssh_port). ТЕХНИЧЕСКОЕ `name` (hostname ноды)
    обновляем, если передано непустым (нода шлёт `hostname` — техническое имя из
    приглашения/переименования); КЛИЕНТСКОЕ `display_name` — только если владелец выбрал
    флаг при поднятии (непусто). **ВКЛЮЧАЕМ карточку** (`is_active=TRUE`): нода переподнялась и
    зарегистрировалась → должна быть живой (была выключена — включаем). Пулы НЕ трогаем.
    api_token шифруется."""
    await conn.execute(
        """UPDATE servers SET host=$1, port=$2, base_path=$3, login=$4, api_token=$5,
                              ssh_port=$6, is_active=TRUE,
                              name = COALESCE(NULLIF($7, ''), name),
                              display_name = COALESCE(NULLIF($8, ''), display_name),
                              client_host = COALESCE(NULLIF($9, ''), client_host)
            WHERE id=$10""",
        host, int(port), base_path, login, crypto.encrypt(api_token),
        (int(ssh_port) if ssh_port else None),
        (name or "").strip(), (display_name or "").strip(),
        (client_host or "").strip(), int(server_id))


async def update_server(conn, server_id, data: dict) -> None:
    await conn.execute(
        """UPDATE servers SET name=$1, display_name=$2, scheme=$3, host=$4, port=$5, base_path=$6,
                              login=$7, password=$8, api_token=$9, client_host=$10, is_active=$11,
                              is_origin=$12, auto_suffix=$13, ssh_port=$14 WHERE id=$15""",
        data["name"], (data.get("display_name") or "").strip(),
        data.get("scheme", "https"), data["host"], int(data.get("port", 2053)),
        data.get("base_path", ""), data.get("login", "admin"),
        crypto.encrypt(data.get("password", "admin")),
        crypto.encrypt(data.get("api_token", "")),
        data.get("client_host", ""), bool(data.get("is_active", True)),
        bool(data.get("is_origin", False)),
        (data.get("auto_suffix") or "").strip() or None, _ssh_port_val(data), int(server_id),
    )


async def delete_server(conn, server_id) -> None:
    await conn.execute("DELETE FROM servers WHERE id = $1", int(server_id))


async def toggle_server(conn, server_id) -> bool:
    await conn.execute(
        "UPDATE servers SET is_active = NOT is_active WHERE id = $1", int(server_id)
    )
    return await conn.fetchval("SELECT is_active FROM servers WHERE id = $1", int(server_id))


# ─────────────── Пулы серверов (Smart Routing) ───────────────
async def list_pools(conn) -> list[dict]:
    """Все пулы + число серверов и их имена (для карточки пула)."""
    rows = await conn.fetch(
        """SELECT p.id, p.name, p.description, p.created_at,
                  COALESCE((SELECT COUNT(*) FROM pool_servers WHERE pool_id=p.id), 0) AS server_count
             FROM server_pools p
            ORDER BY p.id"""
    )
    # Серверы каждого пула одним запросом (без N+1) — id + отображаемое/тех. имя.
    mem = await conn.fetch(
        """SELECT ps.pool_id, ps.server_id, s.name,
                  COALESCE(NULLIF(s.display_name, ''), s.name) AS shown
             FROM pool_servers ps JOIN servers s ON s.id = ps.server_id
            ORDER BY s.sort_order, s.id"""
    )
    by_pool: dict[int, list[tuple]] = {}
    for m in mem:
        by_pool.setdefault(int(m["pool_id"]), []).append(
            (int(m["server_id"]), m["shown"]),
        )
    out = []
    for r in rows:
        pairs = by_pool.get(int(r["id"]), [])
        out.append({
            "id": r["id"], "name": r["name"],
            "description": r["description"] or "",
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "server_count": int(r["server_count"]),
            "server_ids": [p[0] for p in pairs],
            "server_names": [p[1] for p in pairs],
        })
    return out


async def get_server_pools(conn, server_id: int) -> list[int]:
    """pool_id'ы, которым принадлежит сервер (для редактора сервера)."""
    rows = await conn.fetch(
        "SELECT pool_id FROM pool_servers WHERE server_id = $1", int(server_id),
    )
    return [int(r["pool_id"]) for r in rows]


async def set_server_pools(conn, server_id: int, pool_ids: list[int]) -> None:
    """REPLACE членства сервера в пулах (обратная сторона пул-редактора).
    DELETE+INSERT по server_id в транзакции — симметрично update_pool."""
    async with conn.transaction():
        await conn.execute(
            "DELETE FROM pool_servers WHERE server_id = $1", int(server_id),
        )
        if pool_ids:
            await conn.executemany(
                "INSERT INTO pool_servers (pool_id, server_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                [(int(pid), int(server_id)) for pid in pool_ids],
            )


async def get_pool_with_servers(conn, pool_id: int) -> dict | None:
    """Один пул + server_ids для чекбоксов в редакторе."""
    row = await conn.fetchrow(
        "SELECT id, name, description FROM server_pools WHERE id = $1", int(pool_id),
    )
    if not row:
        return None
    server_rows = await conn.fetch(
        "SELECT server_id FROM pool_servers WHERE pool_id = $1", int(pool_id),
    )
    return {"id": row["id"], "name": row["name"],
            "description": row["description"] or "",
            "server_ids": [int(r["server_id"]) for r in server_rows]}


async def create_pool(conn, *, name: str, description: str = "",
                      server_ids: list[int] | None = None) -> int:
    """INSERT server_pools + INSERT pool_servers одной транзакцией."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Название пула обязательно")
    async with conn.transaction():
        pool_id = await conn.fetchval(
            "INSERT INTO server_pools (name, description) VALUES ($1, $2) RETURNING id",
            name, description or "",
        )
        if server_ids:
            await conn.executemany(
                "INSERT INTO pool_servers (pool_id, server_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                [(pool_id, int(sid)) for sid in server_ids],
            )
    return int(pool_id)


async def update_pool(conn, pool_id: int, *, name: str, description: str,
                      server_ids: list[int]) -> None:
    """UPDATE server_pools + REPLACE pool_servers (DELETE + INSERT)."""
    async with conn.transaction():
        await conn.execute(
            "UPDATE server_pools SET name=$1, description=$2 WHERE id=$3",
            (name or "").strip(), description or "", int(pool_id),
        )
        await conn.execute("DELETE FROM pool_servers WHERE pool_id = $1", int(pool_id))
        if server_ids:
            await conn.executemany(
                "INSERT INTO pool_servers (pool_id, server_id) VALUES ($1, $2)",
                [(int(pool_id), int(sid)) for sid in server_ids],
            )


async def delete_pool(conn, pool_id: int) -> None:
    """DELETE server_pools каскадит на pool_servers и plan_pools."""
    await conn.execute("DELETE FROM server_pools WHERE id = $1", int(pool_id))


# ─────────────── Smart Routing (resolve servers for plan) ───────────────
async def get_plan_bindings(conn, plan_id: int) -> dict:
    """{server_ids, pool_ids} — для UI редактора тарифа."""
    server_rows = await conn.fetch(
        "SELECT server_id FROM plan_servers WHERE plan_id = $1", int(plan_id),
    )
    pool_rows = await conn.fetch(
        "SELECT pool_id FROM plan_pools WHERE plan_id = $1", int(plan_id),
    )
    return {
        "server_ids": [int(r["server_id"]) for r in server_rows],
        "pool_ids":   [int(r["pool_id"])   for r in pool_rows],
    }


async def plans_using_pool(conn, pool_id: int) -> list[int]:
    """plan_id'ы тарифов, которые ссылаются на пул (для авто-ресинка assigned
    при изменении состава/удалении пула)."""
    rows = await conn.fetch(
        "SELECT plan_id FROM plan_pools WHERE pool_id = $1", int(pool_id),
    )
    return [int(r["plan_id"]) for r in rows]


async def plans_using_server(conn, server_id: int) -> list[int]:
    """plan_id'ы тарифов, затронутых изменением/удалением сервера: он прямой
    `plan_server` ИЛИ входит в пул, привязанный к тарифу (для авто-ресинка)."""
    rows = await conn.fetch(
        """SELECT plan_id FROM plan_servers WHERE server_id = $1
           UNION
           SELECT pp.plan_id
             FROM plan_pools pp
             JOIN pool_servers ps ON ps.pool_id = pp.pool_id
            WHERE ps.server_id = $1""",
        int(server_id),
    )
    return [int(r["plan_id"]) for r in rows]


async def set_plan_bindings(conn, plan_id: int, *, server_ids: list[int],
                             pool_ids: list[int]) -> None:
    """REPLACE plan_servers + plan_pools для тарифа. Всё в одной транзакции."""
    async with conn.transaction():
        await conn.execute("DELETE FROM plan_servers WHERE plan_id = $1", int(plan_id))
        await conn.execute("DELETE FROM plan_pools   WHERE plan_id = $1", int(plan_id))
        if server_ids:
            await conn.executemany(
                "INSERT INTO plan_servers (plan_id, server_id) VALUES ($1, $2)",
                [(int(plan_id), int(sid)) for sid in server_ids],
            )
        if pool_ids:
            await conn.executemany(
                "INSERT INTO plan_pools (plan_id, pool_id) VALUES ($1, $2)",
                [(int(plan_id), int(pid)) for pid in pool_ids],
            )


def _fmt_bytes(n: int) -> str:
    """Байты → «12.3GB» / «450.1MB» / «12345B» — для traceability-логов
    resolve_servers_for_plan. Небольшой хелпер только для читабельности лога;
    точное число тоже пишем."""
    n = int(n or 0)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f}GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.1f}MB"
    if n >= 1024:
        return f"{n / 1024:.1f}KB"
    return f"{n}B"


async def resolve_servers_for_plan(conn, plan_id: int, *, pool_ids=None) -> list[int]:
    """Smart Routing: собирает set серверов, куда попадёт новое устройство.

    Логика:
      1. Все server_id из `plan_servers` (прямая привязка).
      2. Для каждого pool в `plan_pools`: наименее нагруженный active сервер.
         Метрика load — сумма `delta_up_bytes + delta_down_bytes` из
         `device_traffic_snapshots` за окно `SMART_ROUTING_LOAD_WINDOW_HOURS`
         (дефолт 24ч, единая с /sub-сортировкой и гистерезисом). Сервер без снапшотов
         (delta=0) = самый свободный, приоритетный. Раньше здесь был
         COUNT(*) снимков — это proxy на «сколько раз trafic_collector
         сходил», но не отражает реальный трафик; на серверах с меньшим
         числом устройств но большим их трафиком метрика была искажена.
      3. Union по всем — уникальный set (dict.fromkeys сохраняет порядок).

    Тариф без явных биндингов (ни plan_servers, ни plan_pools) → **пустой
    список**. Раньше здесь был backward-compat fallback на «все active-
    серверы», но он маскировал misconfigured-тарифы (устройство молча
    попадало на все серверы). Теперь пустой резолв — явная ошибка на уровне
    device_service.add_device.

    Фильтр: только active-серверы (`is_active=TRUE`). Deactivated в пуле —
    молча пропускаем, следующий пул-сервер по load-очереди.

    Беклог 8.3: каждый выбор из пула логируется INFO с сортированным списком
    кандидатов и их load — админ может по логу восстановить почему рекламный
    Rebalance переставил устройство с server X на server Y.
    """
    # Phase 5: origin/байпас-ноды (is_origin) — НЕ обычные exit'ы (инбаунд from-cdn
    # без прямого TLS). Для НЕ-bypass тарифа их нельзя выдавать как серверы: origin
    # с 0 трафика = «наименее нагруженный» → пул отдавал бы его обычным клиентам
    # первым (баг: обычный клиент садился на обход-ноду). Для bypass-тарифа origin —
    # член пула (рендерится как CDN-контейнер), оставляем. Решает флаг тарифа.
    origin_filter = await _origin_filter_sql(conn, plan_id)

    direct = await conn.fetch(
        f"""SELECT ps.server_id
             FROM plan_servers ps
             JOIN servers s ON s.id = ps.server_id
            WHERE ps.plan_id = $1 AND s.is_active = TRUE{origin_filter}""",
        int(plan_id),
    )
    direct_ids = [int(r["server_id"]) for r in direct]
    if direct_ids:
        log.info("[SmartRouting] plan_id=%s direct plan_servers=%s",
                 plan_id, direct_ids)

    pool_rows = await conn.fetch(
        """SELECT pp.pool_id, sp.name AS pool_name,
                  COALESCE(sp.pool_kind, 'server') AS pool_kind
             FROM (SELECT pool_id FROM plan_pools WHERE plan_id=$1 AND $2::int[] IS NULL
                   UNION ALL SELECT unnest($2::int[])) pp
             JOIN server_pools sp ON sp.id = pp.pool_id""",
        int(plan_id),pool_ids,
    )

    picked_from_pools: list[int] = []
    for pr in pool_rows:
        pid = int(pr["pool_id"])
        pool_name = pr["pool_name"] or f"#{pid}"
        # Пулы v2: connection/lifeline-пул НЕ добавляет серверы в assigned. Раньше
        # сюда клали ВСЕ серверы пула — но тогда они рендерились как ОБЫЧНЫЕ
        # контейнеры (баг: «из одного пула добавились обе ноды»), а сервер-пул
        # рядом должен давать РОВНО ОДИН. Connection-пул даёт ОДИН доп-контейнер
        # своим путём (`api/web._pool_connection_profiles`): он сам выбирает
        # наименее нагруженный сервер пула и ПРОВИЖИТ клиента на лету
        # (`get_client_links_grouped` → `_v32_sync_attachments`), поэтому в
        # assigned их держать не нужно (и вредно — засоряет обычную выдачу).
        if (config.SUB_POOL_V2_ENABLED
                and pr["pool_kind"] in ("connection", "lifeline")):
            log.info("[SmartRouting] Пул %r (%s): не добавляем в assigned "
                     "(доп-контейнер + провижн на лету в /sub)",
                     pool_name, pr["pool_kind"])
            continue
        candidates = await conn.fetch(
            f"""SELECT s.id, s.name, s.sort_order,
                      COALESCE(l.load_bytes, 0)::bigint AS load_bytes
                 FROM pool_servers ps
                 JOIN servers s ON s.id = ps.server_id
                LEFT JOIN (
                    SELECT server_id,
                           SUM(delta_up_bytes + delta_down_bytes) AS load_bytes
                      FROM device_traffic_snapshots
                     WHERE captured_at > NOW() - make_interval(hours => $2)
                     GROUP BY server_id
                ) l ON l.server_id = s.id
                WHERE ps.pool_id = $1 AND s.is_active = TRUE{origin_filter}
                ORDER BY COALESCE(l.load_bytes, 0), s.sort_order, s.id""",
            pid, int(config.SMART_ROUTING_LOAD_WINDOW_HOURS),
        )
        if not candidates:
            log.info("[SmartRouting] Пул %r (id=%s): нет active-серверов "
                     "— пропускаю", pool_name, pid)
            continue
        picked = candidates[0]
        cand_repr = ", ".join(
            f"{c['name']} (load: {_fmt_bytes(c['load_bytes'])})"
            for c in candidates
        )
        log.info("[SmartRouting] Пул %r: %s -> Выбран %s",
                 pool_name, cand_repr, picked["name"])
        picked_from_pools.append(int(picked["id"]))

    # Uniquify preserving order: direct first, then pools.
    resolved = list(dict.fromkeys(direct_ids + picked_from_pools))
    log.info("[SmartRouting] plan_id=%s резолв → %s",
             plan_id, resolved or "ПУСТО (misconfigured — тариф без биндингов)")
    return resolved


def sticky_resolution(current_assigned, direct_ids, pools) -> list[int]:
    """ЛИПКИЙ резолв для ПРОПАГАЦИИ конфигурации тарифа (НЕ ребаланс нагрузки).
    Чистая функция (без БД) — боевой путь = тестовый.

    В отличие от `resolve_servers_for_plan` (всегда берёт наименее нагруженный
    сервер пула — это НАЗНАЧЕНИЕ, для add_device / update_key), тут по пулу
    сохраняется УЖЕ выбранный сервер, пока он остаётся членом пула. Так изменение
    конфигурации подхватывается, но существующие устройства НЕ перекидываются по
    нагрузке (ночной ребаланс выключен):
      • `direct_ids` (прямые plan_servers, active) — отдаём ВСЕГДА (добавили прямую
        ноду → появилась у всех; убрали → исчезла);
      • на каждый пул: `kept = current_assigned ∩ members`; если непусто — оставляем
        `kept` (липко, сервер не двигаем); иначе — `least_loaded` (текущего члена
        убрали из пула / устройство новое → выбираем наименее нагруженный).
    Итог — `direct ∪ per-pool` (uniq, порядок сохранён).

    `pools` = [{"members": set[int] (active-члены пула), "least_loaded": int|None}]."""
    assigned = {int(x) for x in (current_assigned or [])}
    out: list[int] = [int(x) for x in (direct_ids or [])]
    for pool in pools or []:
        members = {int(x) for x in pool.get("members") or ()}
        if not members:
            continue
        kept = assigned & members
        if kept:
            out.extend(sorted(kept))  # липко: сохраняем текущий выбор пула
        elif pool.get("least_loaded") is not None:
            out.append(int(pool["least_loaded"]))
    return list(dict.fromkeys(out))


async def plan_routing_data(conn, plan_id: int, *, pool_ids=None) -> tuple[list[int], list[dict]]:
    """Данные для `sticky_resolution`, тянутся ОДИН раз на план (не на устройство):
    `(direct_ids, pools)`, где `pools = [{"pool_id", "members": set[int],
    "least_loaded": int|None}]`. Только active-серверы. Та же метрика нагрузки и
    сортировка, что в `resolve_servers_for_plan` (`ORDER BY load, sort_order`)."""
    # Phase 5: origin-ноды не выдаём НЕ-bypass тарифу (см. resolve_servers_for_plan).
    origin_filter = await _origin_filter_sql(conn, plan_id)
    direct = await conn.fetch(
        f"""SELECT ps.server_id
             FROM plan_servers ps
             JOIN servers s ON s.id = ps.server_id
            WHERE ps.plan_id = $1 AND s.is_active = TRUE{origin_filter}""",
        int(plan_id),
    )
    direct_ids = [int(r["server_id"]) for r in direct]

    if pool_ids is not None:
        pool_rows = await conn.fetch("""
            SELECT id AS pool_id FROM server_pools WHERE id=ANY($1::int[])
              AND (NOT $2::boolean OR coalesce(pool_kind,'server') NOT IN ('connection','lifeline'))
            ORDER BY id
        """,pool_ids,bool(config.SUB_POOL_V2_ENABLED))
    else:
        pool_rows = await conn.fetch("SELECT pool_id FROM plan_pools WHERE plan_id = $1",int(plan_id))
    pools: list[dict] = []
    for pr in pool_rows:
        pid = int(pr["pool_id"])
        cands = await conn.fetch(
            f"""SELECT s.id,
                      COALESCE(l.load_bytes, 0)::bigint AS load_bytes
                 FROM pool_servers ps
                 JOIN servers s ON s.id = ps.server_id
                LEFT JOIN (
                    SELECT server_id,
                           SUM(delta_up_bytes + delta_down_bytes) AS load_bytes
                      FROM device_traffic_snapshots
                     WHERE captured_at > NOW() - make_interval(hours => $2)
                     GROUP BY server_id
                ) l ON l.server_id = s.id
                WHERE ps.pool_id = $1 AND s.is_active = TRUE{origin_filter}
                ORDER BY COALESCE(l.load_bytes, 0), s.sort_order, s.id""",
            pid, int(config.SMART_ROUTING_LOAD_WINDOW_HOURS),
        )
        members = {int(c["id"]) for c in cands}
        least = int(cands[0]["id"]) if cands else None
        pools.append({"pool_id": pid, "members": members, "least_loaded": least})
    return direct_ids, pools


async def resolve_servers_for_plan_sticky(
    conn, plan_id: int, current_assigned, *, pool_ids=None,
) -> list[int]:
    """Одноразовый липкий резолв для устройства: собирает `plan_routing_data` и
    зовёт `sticky_resolution`. В hot-loop (ресинк тарифа) НЕ использовать —
    там `plan_routing_data` тянется один раз на план, а `sticky_resolution`
    крутится per-device в питоне."""
    direct_ids, pools = await plan_routing_data(conn, plan_id, pool_ids=pool_ids)
    return sticky_resolution(current_assigned, direct_ids, pools)


async def apply_hysteresis_filter(
    conn, plan_id: int, proposed_new_ids: list[int],
    currently_assigned: list[int], device_id: str | None = None, *, pool_ids=None,
) -> list[int]:
    """Беклог 8.3.2: анти-ping-pong для ночного rebalance'а.

    Проблема: `resolve_servers_for_plan` для каждого пула возвращает
    наименее нагруженный сервер СЕЙЧАС. При разнице 5GB между серверами
    и юзере с 5GB трафика — резолв ночь-1 переносит юзера на менее
    нагруженный → к следующей ночи юзерский трафик перевешивает разницу
    → резолв ночь-2 возвращает обратно → флаппинг + рвущиеся сессии.

    Решение — два порога:
      1. Гистерезис: если разница нагрузки текущий-vs-кандидат
         < SMART_ROUTING_MIN_DIFF_BYTES — оставляем на текущем.
      2. Ping-pong защита: если трафик юзера за
         SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS > (ΔLoad / 2) —
         оставляем на текущем (юзер собой перевесит разницу).

    Применяется ТОЛЬКО в ночном cron'е (actor='nightly'). Ручной rebalance
    из админки и manual override игнорируют пороги — админ может форсировать
    любое перемещение для теста или починки состояния.

    Direct plan_servers (не пул) не подпадают под фильтр: их привязка
    явная, не поводится на нагрузку. Фильтр смотрит только на per-pool
    замену (current_in_pool → candidate_in_pool).

    Возвращает финальный список server_id: id'шки из proposed_new_ids, где
    per-pool кандидат заменён обратно на current при непройденных порогах.

    device_id опционально — без него ping-pong защиту (порог 2) применить
    нельзя (нет данных по трафику), проверяем только гистерезис (порог 1).
    """
    from core import config as _cfg

    if not _cfg.SMART_ROUTING_HYSTERESIS_ENABLED:
        return list(proposed_new_ids)

    proposed_set = {int(x) for x in proposed_new_ids}
    assigned_set = {int(x) for x in (currently_assigned or [])}
    if not assigned_set:
        # Свежесозданное устройство — нет current, нечего сравнивать.
        return list(proposed_new_ids)
    if proposed_set == assigned_set:
        return list(proposed_new_ids)

    pool_rows = await conn.fetch(
        """SELECT pp.pool_id, sp.name AS pool_name,
                  ARRAY(SELECT server_id
                          FROM pool_servers
                         WHERE pool_id = pp.pool_id) AS server_ids
             FROM (SELECT pool_id FROM plan_pools WHERE plan_id=$1 AND $2::int[] IS NULL
                   UNION ALL SELECT unnest($2::int[])) pp
             JOIN server_pools sp ON sp.id = pp.pool_id""",
        int(plan_id),pool_ids,
    )
    if not pool_rows:
        return list(proposed_new_ids)

    load_rows = await conn.fetch(
        """SELECT server_id,
                  COALESCE(SUM(delta_up_bytes + delta_down_bytes), 0)::bigint AS load
             FROM device_traffic_snapshots
            WHERE captured_at > NOW() - make_interval(hours => $1)
            GROUP BY server_id""",
        int(_cfg.SMART_ROUTING_LOAD_WINDOW_HOURS),
    )
    load_by_sid: dict[int, int] = {
        int(r["server_id"]): int(r["load"] or 0) for r in load_rows
    }

    device_bytes = 0
    if device_id:
        window_days = int(_cfg.SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS)
        # asyncpg: интервал через make_interval, чтобы не строить SQL-подстроку.
        row = await conn.fetchrow(
            """SELECT COALESCE(SUM(delta_up_bytes + delta_down_bytes), 0)::bigint AS bytes
                 FROM device_traffic_snapshots
                WHERE device_id = $1
                  AND captured_at > NOW() - make_interval(days => $2)""",
            device_id, window_days,
        )
        device_bytes = int(row["bytes"] or 0) if row else 0

    result_set = set(proposed_set)
    min_diff = int(_cfg.SMART_ROUTING_MIN_DIFF_BYTES)

    for pr in pool_rows:
        pool_id = int(pr["pool_id"])
        pool_name = pr["pool_name"] or f"#{pool_id}"
        pool_servers = {int(x) for x in (pr["server_ids"] or [])}
        if not pool_servers:
            continue

        current_in_pool = list(assigned_set & pool_servers)
        proposed_in_pool = list(proposed_set & pool_servers)
        if not current_in_pool or not proposed_in_pool:
            # Пул новый или устройство никогда не было в этом пуле — резолв
            # делает первичное размещение, порогов тут применять нельзя.
            continue

        current_sid = current_in_pool[0]
        candidate_sid = proposed_in_pool[0]
        if current_sid == candidate_sid:
            continue

        current_load = load_by_sid.get(current_sid, 0)
        candidate_load = load_by_sid.get(candidate_sid, 0)
        delta = current_load - candidate_load
        if delta <= 0:
            # Кандидат по нагрузке не лучше — оставляем текущий (странная
            # ситуация: resolve выбрал что-то не то; защищаемся от неё).
            log.info(
                "[SmartRouting] hysteresis: пул %r device=%s current=%s "
                "(load=%s) <=vs candidate=%s (load=%s), ΔLoad=%s — не улучшение, "
                "оставляем текущий",
                pool_name, device_id, current_sid, _fmt_bytes(current_load),
                candidate_sid, _fmt_bytes(candidate_load), _fmt_bytes(delta),
            )
            result_set.discard(candidate_sid)
            result_set.add(current_sid)
            continue

        if delta < min_diff:
            log.info(
                "[SmartRouting] hysteresis: пул %r device=%s "
                "current=%s (load=%s) vs candidate=%s (load=%s), "
                "ΔLoad=%s < min_diff=%s — отменен: разница слишком мала",
                pool_name, device_id,
                current_sid, _fmt_bytes(current_load),
                candidate_sid, _fmt_bytes(candidate_load),
                _fmt_bytes(delta), _fmt_bytes(min_diff),
            )
            result_set.discard(candidate_sid)
            result_set.add(current_sid)
            continue

        # Ping-pong защита: перенос осмыслен только если сам юзер весит
        # меньше половины разницы. Иначе после переноса candidate станет
        # тяжелее current на > Δ/2 — на следующую ночь резолв вернёт обратно.
        half_delta = delta // 2
        if device_bytes > half_delta:
            log.info(
                "[SmartRouting] ping-pong: пул %r device=%s "
                "user_traffic(%dd)=%s > ΔLoad/2=%s — отменен: трафик юзера "
                "слишком велик для безопасного переноса (флаппинг риск)",
                pool_name, device_id,
                int(_cfg.SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS),
                _fmt_bytes(device_bytes), _fmt_bytes(half_delta),
            )
            result_set.discard(candidate_sid)
            result_set.add(current_sid)
            continue

        log.info(
            "[SmartRouting] rebalance: пул %r device=%s current=%s "
            "(load=%s) → candidate=%s (load=%s), ΔLoad=%s, user_traffic=%s — "
            "оба порога пройдены, переносим",
            pool_name, device_id,
            current_sid, _fmt_bytes(current_load),
            candidate_sid, _fmt_bytes(candidate_load),
            _fmt_bytes(delta), _fmt_bytes(device_bytes),
        )

    # Сохраняем порядок исходного proposed насколько возможно; заменённые
    # current-ID'шки добавляем в конец (для nightly diff это не важно — rebalance
    # работает с set'ами).
    return list(dict.fromkeys(
        [x for x in proposed_new_ids if x in result_set]
        + [x for x in result_set if x not in proposed_new_ids]
    ))
