"""Пул доменов (host + опциональный port + label).

Из этого пула админ назначает host'ы конкретным inbound'ам конкретных серверов
через таблицу inbound_host_overrides. Заменяет старый bypass_store.
"""

import logging

from core import db


log = logging.getLogger(__name__)


def _row_to_dict(r) -> dict:
    d = dict(r)
    # port в БД INTEGER NULL — отдаём как int|None
    if d.get("port") is None:
        d["port"] = None
    else:
        d["port"] = int(d["port"])
    return d


async def list_all(conn) -> list[dict]:
    rows = await conn.fetch(
        "SELECT * FROM domain_pool ORDER BY sort_order, id"
    )
    return [_row_to_dict(r) for r in rows]


async def list_global(conn) -> list[dict]:
    """Глобальные домены (server_id IS NULL) — доступны любому серверу. Раздел
    «Домены» в админке показывает именно их; per-server — в редакторе сервера."""
    rows = await conn.fetch(
        "SELECT * FROM domain_pool WHERE server_id IS NULL ORDER BY sort_order, id"
    )
    return [_row_to_dict(r) for r in rows]


async def list_server_domains(conn, server_id: int) -> list[dict]:
    """Домены/IP, привязанные к конкретному серверу (для редактора сервера)."""
    rows = await conn.fetch(
        "SELECT * FROM domain_pool WHERE server_id = $1 ORDER BY sort_order, id",
        int(server_id),
    )
    return [_row_to_dict(r) for r in rows]


async def list_active(conn) -> list[dict]:
    """Только активные — для UI dropdown'ов и резолва хоста. Возвращает и
    server_id: глобальные (NULL) годятся любому inbound-у, per-server —
    только inbound-ам своего сервера (фильтрует фронт)."""
    rows = await conn.fetch(
        "SELECT * FROM domain_pool WHERE is_active = TRUE ORDER BY sort_order, id"
    )
    return [_row_to_dict(r) for r in rows]


async def get_active_map() -> dict[int, dict]:
    """{domain_id: row} только для активных доменов. Кешер для xray_api."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        rows = await list_active(conn)
    return {r["id"]: r for r in rows}


async def add(conn, host: str, port: int | None, label: str = "",
              server_id: int | None = None) -> int:
    next_order = await conn.fetchval("SELECT COALESCE(MAX(sort_order)+1, 0) FROM domain_pool")
    return await conn.fetchval(
        """INSERT INTO domain_pool (host, port, label, is_active, sort_order, server_id)
           VALUES ($1, $2, $3, TRUE, $4, $5) RETURNING id""",
        host.strip(), port if port else None, (label or "").strip(), next_order,
        int(server_id) if server_id else None,
    )


async def update(conn, did, host: str, port: int | None, label: str = "") -> None:
    await conn.execute(
        "UPDATE domain_pool SET host=$1, port=$2, label=$3 WHERE id=$4",
        host.strip(), port if port else None, (label or "").strip(), int(did),
    )


async def delete(conn, did) -> None:
    await conn.execute("DELETE FROM domain_pool WHERE id=$1", int(did))


async def replace_server_ips(conn, server_id: int, ips) -> int:
    """Заменить ДОП-IP карточки (`domain_pool` с этим server_id) на `ips` — снести протухшие
    от прошлого владельца карточки и добавить реальные IP ЭТОЙ ноды. Зовётся из enroll-exit.
    Глобальные домены (server_id IS NULL) и доп-IP ДРУГИХ карточек НЕ трогаем. Возвращает
    число добавленных. Пустой `ips` → только чистка."""
    sid = int(server_id)
    await conn.execute("DELETE FROM domain_pool WHERE server_id=$1", sid)
    added = 0
    for ip in (ips or []):
        host = str(ip or "").strip()
        if host:
            await add(conn, host, None, "", server_id=sid)
            added += 1
    return added


async def toggle(conn, did) -> bool:
    await conn.execute(
        "UPDATE domain_pool SET is_active = NOT is_active WHERE id=$1", int(did),
    )
    return await conn.fetchval("SELECT is_active FROM domain_pool WHERE id=$1", int(did))
