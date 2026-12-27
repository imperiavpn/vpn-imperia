"""Phase 5 — CRUD CDN-фронтов (таблица cdn_fronts): клиентские домены
cdn*.edge.invalid → провайдер (Yandex/Selectel/Timeweb) + origin-сервер + метод
аплоада (OPTIONS/GET, per-front). Мульти-провайдер отказоустойчивость.

Функции принимают `conn` первым аргументом (caller делает acquire) — как в
stores/inbound_overrides_store. Стики-выбор фронта для юзера — чистая
stores/bypass.pick_front (тестируется отдельно), сюда не дублируется.
"""
from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)


def _parse_params(raw):
    """cdn_fronts.params (JSONB) → dict. asyncpg отдаёт JSONB строкой — парсим;
    пусто/битый → {} (фронт работает на дефолтах SUB_CDN_* из config)."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


async def list_fronts(conn, *, enabled_only: bool = False) -> list[dict]:
    """Все CDN-фронты (или только включённые), отсортированы для стабильного
    round-robin/стики-выбора (sort_order, domain). params (механизм обхода
    per-front) распарсен в dict."""
    q = ("SELECT id, domain, provider, uplink_method, origin_server_id, "
         "enabled, sort_order, testing, template, test_path, test_uuid, "
         "role_bypass, role_sub, params FROM cdn_fronts")
    if enabled_only:
        q += " WHERE enabled = TRUE"
    q += " ORDER BY sort_order, domain"
    rows = await conn.fetch(q)
    out = []
    for r in rows:
        d = dict(r)
        d["params"] = _parse_params(d.get("params"))
        d["plan_ids"] = []
        out.append(d)
    # Пер-тарифная привязка role_sub-хоста (cdn_front_plans): пусто = фронт для всех
    # тарифов. Один запрос на все фронты (их немного). fail-soft: таблицы ещё нет
    # (миграция не прошла) → у всех plan_ids=[] (= для всех, прежнее поведение).
    try:
        prows = await conn.fetch("SELECT front_id, plan_id FROM cdn_front_plans")
        pmap: dict = {}
        for pr in prows:
            pmap.setdefault(pr["front_id"], []).append(int(pr["plan_id"]))
        for d in out:
            d["plan_ids"] = pmap.get(d["id"], [])
    except Exception as e:  # noqa: BLE001
        log.warning("list_fronts plan_ids skip: %s", e)
    return out


async def add_front(conn, *, domain: str, provider: str = "",
                    uplink_method: str = "OPTIONS",
                    origin_server_id: int | None = None,
                    sort_order: int = 0, testing: bool = False,
                    template: str = "", test_path: str = "", test_uuid: str = "",
                    role_bypass: bool = True, role_sub: bool = False,
                    params: dict | None = None) -> int:
    """Добавить/обновить фронт по домену (idempotent через ON CONFLICT). id.
    params — механизм обхода per-front (JSON path/uplink/padding/sc*), правится
    в карточке фронта; None → NULL (дефолты SUB_CDN_* из config).
    testing=True → фронт «в тесте»: не идёт в АВТО/СВОБОДУ, только отдельным
    контейнером «Тестирование» тарифам с cdn_testing (см. stores/bypass).
    template — имя CDN-шаблона (core/cdn_templates.json): задан → client_stream
    отдаётся клиенту вербатим; пусто → дефолты SUB_CDN_* + params.
    test_path — для фронта «в тесте»: ПУТЬ инбаунда origin, через который
    тоннелить тест (пусто → СВОБОДА-вход). См. stores/bypass.testing_front_containers."""
    params_json = json.dumps(params) if params else None
    return await conn.fetchval(
        """
        INSERT INTO cdn_fronts (domain, provider, uplink_method, origin_server_id, sort_order, testing, template, test_path, test_uuid, role_bypass, role_sub, params)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb)
        ON CONFLICT (domain) DO UPDATE SET
            provider         = EXCLUDED.provider,
            uplink_method    = EXCLUDED.uplink_method,
            origin_server_id = EXCLUDED.origin_server_id,
            sort_order       = EXCLUDED.sort_order,
            testing          = EXCLUDED.testing,
            template         = EXCLUDED.template,
            test_path        = EXCLUDED.test_path,
            test_uuid        = EXCLUDED.test_uuid,
            role_bypass      = EXCLUDED.role_bypass,
            role_sub         = EXCLUDED.role_sub,
            params           = EXCLUDED.params
        RETURNING id
        """,
        domain, provider, uplink_method, origin_server_id, sort_order, testing,
        (template or ""), (test_path or ""), (test_uuid or ""),
        bool(role_bypass), bool(role_sub), params_json,
    )


async def set_enabled(conn, front_id: int, enabled: bool) -> None:
    await conn.execute(
        "UPDATE cdn_fronts SET enabled = $1 WHERE id = $2", enabled, front_id,
    )


async def set_front_plans(conn, front_id: int, plan_ids) -> None:
    """Переустановить пер-тарифную привязку role_sub-фронта (REPLACE). Пусто →
    фронт доступен ВСЕМ тарифам (строки удаляются). Касается только выбора хоста
    подписки; role_bypass этим не гейтится. fail-soft: таблицы нет → молча пропуск."""
    try:
        await conn.execute(
            "DELETE FROM cdn_front_plans WHERE front_id = $1", int(front_id))
        for pid in {int(p) for p in (plan_ids or [])}:
            await conn.execute(
                "INSERT INTO cdn_front_plans (front_id, plan_id) VALUES ($1, $2) "
                "ON CONFLICT DO NOTHING", int(front_id), pid)
    except Exception as e:  # noqa: BLE001
        log.warning("set_front_plans skip front=%s: %s", front_id, e)


async def delete_front(conn, front_id: int) -> None:
    await conn.execute("DELETE FROM cdn_fronts WHERE id = $1", front_id)
