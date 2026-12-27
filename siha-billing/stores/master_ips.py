"""Реестр ПУБЛИЧНЫХ IP МАСТЕРА с флагами (ноя-2026).

Зачем: у мастера может быть НЕСКОЛЬКО IPv4 (старый заблокирован ТСПУ → докупили новый,
но старый убрать нельзя). Нужно в админке:
  • видеть список IP мастера;
  • на каждый IP галочки **входящий** (inbound) / **исходящий** (outbound);
  • на будущее — маршрутизация (`routing`, напр. «в админку только с этого IP»).

Семантика флагов:
  • `inbound`  — гейт ТОЛЬКО для БЭКЕНДА: ставить ли этот IP в авто-A-записи доменов.
    Сам IP принимает входящий трафик ВСЕГДА (флаг не трогает файрвол/nginx) — он лишь
    говорит «не прописывай заблокированный IP в DNS автоматически».
  • `outbound` — выходит ли IP в интернет (для будущей маршрутизации исходящего).

Инварианты (чистая `normalize_and_validate`, тест=бой):
  • ≥1 IP;
  • ОДИН IP → обе галочки принудительно True (снимать нельзя);
  • ≥2 IP → хотя бы ОДИН `inbound` (иначе некуда ставить A-записи) И хотя бы ОДИН
    `outbound` (иначе нет выхода в интернет).

Только чистые решения + тонкий async-CRUD. Таблица `master_ips`.
"""
from __future__ import annotations

from stores.edge_domains import valid_ip


# ───────────────────────── Чистая логика ────────────────────────────────────
def _clean_rows(rows) -> list[dict]:
    """Нормализовать вход: валидные уникальные IP, флаги → bool, routing → dict.
    Порядок сохранён, дубликаты/мусор выкинуты."""
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows or []:
        ip = str((r or {}).get("ip", "")).strip()
        if not ip or not valid_ip(ip) or ip in seen:
            continue
        seen.add(ip)
        rt = (r or {}).get("routing")
        out.append({
            "ip": ip,
            "inbound": bool((r or {}).get("inbound", True)),
            "outbound": bool((r or {}).get("outbound", True)),
            "routing": rt if isinstance(rt, dict) else {},
            "note": str((r or {}).get("note", "") or "")[:200],
        })
    return out


def normalize_and_validate(rows) -> tuple[bool, str, list[dict]]:
    """(ok, error, normalized). Применяет инварианты (см. docstring модуля).
    error непустой → НЕ сохранять, показать текст юзеру. ok=True → normalized готов к записи."""
    clean = _clean_rows(rows)
    if not clean:
        return False, "Нужен хотя бы один валидный IP мастера.", []
    if len(clean) == 1:
        # Один IP — обе галочки всегда стоят (снимать нечего и опасно).
        clean[0]["inbound"] = True
        clean[0]["outbound"] = True
        return True, "", clean
    if not any(r["inbound"] for r in clean):
        return False, ("Хотя бы один IP должен быть «входящим» — иначе бэкенду некуда "
                       "ставить A-записи доменов."), []
    if not any(r["outbound"] for r in clean):
        return False, ("Хотя бы один IP должен быть «исходящим» — иначе у мастера нет "
                       "выхода в интернет."), []
    return True, "", clean


def inbound_ips(rows) -> list[str]:
    """IP мастера с `inbound=True` — ровно те, что бэкенд ставит в авто-A-записи."""
    return [r["ip"] for r in _clean_rows(rows) if r.get("inbound")]


def outbound_ips(rows) -> list[str]:
    """IP мастера с `outbound=True` (выход в интернет)."""
    return [r["ip"] for r in _clean_rows(rows) if r.get("outbound")]


# ───────────────────────── Async-CRUD (таблица master_ips) ───────────────────
async def list_ips(conn) -> list[dict]:
    """Все IP мастера с флагами, порядок — по дате добавления. fail-soft → []."""
    try:
        rows = await conn.fetch(
            "SELECT ip, inbound, outbound, COALESCE(routing, '{}'::jsonb) AS routing, "
            "COALESCE(note,'') AS note FROM master_ips ORDER BY created_at, ip")
    except Exception:  # noqa: BLE001 — таблицы может не быть до миграции
        return []
    import json as _json
    out = []
    for r in rows:
        rt = r["routing"]
        if isinstance(rt, str):
            try:
                rt = _json.loads(rt)
            except Exception:  # noqa: BLE001
                rt = {}
        out.append({"ip": r["ip"], "inbound": bool(r["inbound"]),
                    "outbound": bool(r["outbound"]),
                    "routing": rt if isinstance(rt, dict) else {},
                    "note": r["note"]})
    return out


async def save_ips(conn, rows) -> tuple[bool, str]:
    """Заменить весь набор IP мастера на `rows` (валидируя инварианты) АТОМАРНО.
    Возвращает (ok, error). error непустой → ничего не записано."""
    ok, err, clean = normalize_and_validate(rows)
    if not ok:
        return False, err
    import json as _json
    async with conn.transaction():
        keep = [r["ip"] for r in clean]
        # Удаляем убранные IP.
        if keep:
            await conn.execute(
                "DELETE FROM master_ips WHERE ip <> ALL($1::text[])", keep)
        else:
            await conn.execute("DELETE FROM master_ips")
        for r in clean:
            await conn.execute(
                "INSERT INTO master_ips (ip, inbound, outbound, routing, note) "
                "VALUES ($1,$2,$3,$4::jsonb,$5) "
                "ON CONFLICT (ip) DO UPDATE SET inbound=$2, outbound=$3, "
                "routing=$4::jsonb, note=$5",
                r["ip"], r["inbound"], r["outbound"],
                _json.dumps(r["routing"]), r["note"])
    return True, ""


async def get_inbound_master_ips(conn) -> list[str]:
    """IP мастера для авто-A-записей = inbound из таблицы. Пусто (нет таблицы/записей) →
    [] (вызывающий фолбэчит на config.EDGE_MASTER_IPS)."""
    return inbound_ips(await list_ips(conn))
