"""Per-inbound override host'а: на каждый (server_id, inbound_id) можно
закрепить домен из domain_pool + JSON-патч URL-параметров для vless-ссылки.

xray_api один раз тянет map (server_id, inbound_id) → {host, port, label, url_params}
и резолвит локально без лишних JOIN'ов.
"""

import json
import logging

from core import db


log = logging.getLogger(__name__)


def _parse_url_params(raw: str | None) -> dict:
    """url_params_json в БД хранится как текст JSON-объекта. Парсим в dict."""
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _port_hop_params(port_hop_range: str | None, hop_interval: int | None) -> dict:
    """8.2 v2: возвращает СЫРЫЕ данные Port Hopping. URL-encoded JSON под
    ключ `fm` собирается уже в xray_api — там же по URL'у клиента доступны
    obfs-параметры, которые нужно завернуть вместе с port hopping в один
    `fm`-объект.

    Целевой URI (пример из ТЗ):
        hysteria2://…@host:port?fm=<url_encoded_json>&obfs=salamander&…

    fm JSON:
        {"udp":[{"type":"salamander","settings":{"password":"…"}}],
         "quicParams":{"udpHop":{"ports":"20000-30000","interval":"30"}}}

    Раньше здесь возвращали `{mport, hop-interval}` — sing-box старых сборок
    их читал, но новые Hiddify/sing-box уже ждут `quicParams.udpHop`
    внутри `fm`. Меняем на data-only контракт: `{ports, interval}` — сборку
    формата делает xray_api. Пустой range → {} (порт-хоппинг выключен)."""
    if not port_hop_range:
        return {}
    out: dict = {"ports": port_hop_range}
    if hop_interval:
        # interval — строка (единственный формат в JSON-примере из ТЗ, хотя
        # int тоже валиден). Держим str для 1-в-1 совпадения с образцом.
        out["interval"] = str(int(hop_interval))
    return out


async def list_for_server(conn, server_id) -> list[dict]:
    rows = await conn.fetch(
        """SELECT o.server_id, o.inbound_id, o.inbound_remark, o.inbound_port,
                  o.domain_id, o.url_params_json, o.port_hop_range, o.hop_interval,
                  o.client_template, o.client_stream_json,
                  d.host AS domain_host, d.port AS domain_port,
                  d.label AS domain_label
             FROM inbound_host_overrides o
             LEFT JOIN domain_pool d ON d.id = o.domain_id
            WHERE o.server_id = $1
            ORDER BY o.inbound_id""",
        int(server_id),
    )
    return [dict(r) for r in rows]


async def list_all(conn) -> list[dict]:
    rows = await conn.fetch(
        """SELECT o.server_id, o.inbound_id, o.inbound_remark, o.inbound_port,
                  o.domain_id, o.url_params_json, o.port_hop_range, o.hop_interval,
                  o.client_template, o.client_stream_json,
                  d.host AS domain_host, d.port AS domain_port,
                  d.label AS domain_label
             FROM inbound_host_overrides o
             LEFT JOIN domain_pool d ON d.id = o.domain_id"""
    )
    return [dict(r) for r in rows]


async def get_map() -> dict[tuple[int, int], dict]:
    """{(server_id, inbound_id): {host, port, label, url_params}} — для xray_api.
    Хост подтягивается из активного domain_pool. url_params возвращаются всегда
    (даже если домен не задан) — патч URL-параметров может работать сам по себе."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT o.server_id, o.inbound_id, o.url_params_json,
                      o.port_hop_range, o.hop_interval,
                      o.client_template, o.client_stream_json, o.client_stream_mode,
                      d.host, d.port, d.label
                 FROM inbound_host_overrides o
                 LEFT JOIN domain_pool d ON d.id = o.domain_id AND d.is_active = TRUE"""
        )
    out: dict[tuple[int, int], dict] = {}
    for r in rows:
        url_params = _parse_url_params(r["url_params_json"])
        entry: dict = {"url_params": url_params}
        if r["host"]:
            entry["host"] = r["host"]
            entry["port"] = r["port"]
            entry["label"] = r["label"] or None
        # 8.2: port hopping держим отдельным ключом (не в url_params), чтобы
        # xray_api инжектил mport/hop_interval только в hysteria2-URI.
        hop = _port_hop_params(r["port_hop_range"], r["hop_interval"])
        if hop:
            entry["port_hop"] = hop
        # Клиентская КОНФИГУРАЦИЯ подключения инбаунда: полный streamSettings-override
        # ТОЛЬКО этого инбаунда. Применяется в сборке JSON-профиля ВЕРБАТИМ за флагом
        # SUB_INBOUND_CLIENT_STREAM_ENABLED (см. xray_api._inbound_stream_override /
        # xray_json.merge_client_stream_override). `client_template` — легаси (всегда
        # NULL), абстракция общих шаблонов убрана.
        if (r["client_stream_json"] or "").strip():
            entry["client_stream_json"] = r["client_stream_json"]
        # Режим наследования правки (manual/template/default; NULL=легаси). Нужен, чтобы
        # 'template'/'default' сохранялись даже без своего client_stream_json (резолв —
        # conn_templates.resolve_client_stream по маркеру @tpl инбаунда, в xray_api).
        if (r["client_stream_mode"] or "").strip():
            entry["client_stream_mode"] = r["client_stream_mode"]
        if (entry["url_params"] or "host" in entry or "port_hop" in entry
                or "client_stream_json" in entry or "client_stream_mode" in entry):
            out[(r["server_id"], r["inbound_id"])] = entry
    return out


async def set_override(conn, server_id: int, inbound_id: int,
                       domain_id: int | None,
                       remark: str | None = None,
                       port: int | None = None,
                       url_params_json: str | None = None) -> None:
    """Устанавливает/сбрасывает override для (server_id, inbound_id).
    domain_id=None → возвращаемся к server.host.
    url_params_json — строка JSON-объекта или None (тогда не трогаем)."""
    await conn.execute(
        """INSERT INTO inbound_host_overrides
              (server_id, inbound_id, inbound_remark, inbound_port, domain_id, url_params_json)
           VALUES ($1, $2, $3, $4, $5, $6)
           ON CONFLICT (server_id, inbound_id) DO UPDATE
              SET domain_id       = EXCLUDED.domain_id,
                  inbound_remark  = COALESCE(EXCLUDED.inbound_remark, inbound_host_overrides.inbound_remark),
                  inbound_port    = COALESCE(EXCLUDED.inbound_port, inbound_host_overrides.inbound_port),
                  url_params_json = COALESCE(EXCLUDED.url_params_json, inbound_host_overrides.url_params_json),
                  updated_at      = NOW()""",
        int(server_id), int(inbound_id), remark, port,
        int(domain_id) if domain_id else None, url_params_json,
    )


async def set_url_params(conn, server_id: int, inbound_id: int,
                         url_params_json: str | None) -> None:
    """Только URL-патч, без трогания host/port/domain."""
    await conn.execute(
        """INSERT INTO inbound_host_overrides (server_id, inbound_id, url_params_json)
           VALUES ($1, $2, $3)
           ON CONFLICT (server_id, inbound_id) DO UPDATE
              SET url_params_json = EXCLUDED.url_params_json,
                  updated_at      = NOW()""",
        int(server_id), int(inbound_id), url_params_json,
    )


async def set_client_stream(conn, server_id: int, inbound_id: int,
                            client_stream_json: str | None,
                            mode: str | None = None) -> None:
    """Клиентская КОНФИГУРАЦИЯ подключения инбаунда: полный `streamSettings`-override
    ТОЛЬКО этого инбаунда (`client_stream_json`, None=сброс) + `mode` (режим наследования
    правки шаблона по @tpl: manual/template/default, None=легаси). Легаси-поле
    `client_template` всегда зануляем. EXCLUDED без COALESCE — очистка должна занулять
    (сброс одним кликом). Применяется в /sub (xray_api._effective_client_stream)."""
    await conn.execute(
        """INSERT INTO inbound_host_overrides
              (server_id, inbound_id, client_template, client_stream_json, client_stream_mode)
           VALUES ($1, $2, NULL, $3, $4)
           ON CONFLICT (server_id, inbound_id) DO UPDATE
              SET client_template    = NULL,
                  client_stream_json = EXCLUDED.client_stream_json,
                  client_stream_mode = EXCLUDED.client_stream_mode,
                  updated_at         = NOW()""",
        int(server_id), int(inbound_id), (client_stream_json or None), (mode or None),
    )


async def set_port_hop(conn, server_id: int, inbound_id: int,
                       port_hop_range: str | None,
                       hop_interval: int | None) -> None:
    """8.2: сохранить/сбросить port hopping для (server_id, inbound_id).
    port_hop_range=None → фича выключена (оба поля NULL). В отличие от
    set_url_params здесь EXCLUDED без COALESCE — очистка должна занулять."""
    await conn.execute(
        """INSERT INTO inbound_host_overrides
              (server_id, inbound_id, port_hop_range, hop_interval)
           VALUES ($1, $2, $3, $4)
           ON CONFLICT (server_id, inbound_id) DO UPDATE
              SET port_hop_range = EXCLUDED.port_hop_range,
                  hop_interval   = EXCLUDED.hop_interval,
                  updated_at     = NOW()""",
        int(server_id), int(inbound_id), port_hop_range,
        int(hop_interval) if hop_interval else None,
    )


async def delete_override(conn, server_id: int, inbound_id: int) -> None:
    await conn.execute(
        "DELETE FROM inbound_host_overrides WHERE server_id=$1 AND inbound_id=$2",
        int(server_id), int(inbound_id),
    )


async def delete_for_server(conn, server_id) -> None:
    await conn.execute("DELETE FROM inbound_host_overrides WHERE server_id=$1", int(server_id))


async def invalidate_subscription_caches(conn) -> tuple[int, int]:
    """Инвалидация после админской правки inbound override (host, url_params,
    port hopping). Иначе /sub отдаёт устаревший `devices.key_string` до 1h
    (SUB_REFRESH_SECONDS) и Redis-кеш до SUB_CACHE_TTL_SEC → изменения не подхватываются.

    ⚠️ МЯГКИЙ флаш (mark_all_stale → serve-stale), НЕ жёсткий delete-all: при длинном
    SUB_CACHE_TTL_SEC (деф. 3600с) жёсткий флаш всех записей → все устройства одновременно
    hard-miss → синхронная пересборка через панели = thundering herd = шторм таймаутов
    (ровно симптом, который длинный TTL должен был УБРАТЬ). Soft держит last-good и
    пересобирает по одному (бэкофф SUB_REBUILD_BACKOFF_SEC на устройство) — правка
    инбаунда это КОНФИГ-смена, serve-stale допустим (доктрина Phase 3).

    Возвращает (devices_reset, redis_keys_staled). fail-soft на Redis."""
    # asyncpg conn.execute() возвращает command tag вида "UPDATE N" — парсим.
    tag = await conn.execute(
        "UPDATE devices SET links_updated_at = NULL "
        "WHERE links_updated_at IS NOT NULL"
    )
    try:
        devices_reset = int(tag.rsplit(" ", 1)[-1])
    except (ValueError, IndexError):
        devices_reset = 0

    from stores import sub_cache

    redis_staled = await sub_cache.mark_all_stale_response()
    return devices_reset, redis_staled
