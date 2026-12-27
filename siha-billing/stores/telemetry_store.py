"""Телеметрия клиентских устройств — сбор сырых метаданных о запросах /sub.

Этап исследования (ТЗ «Сбор телеметрии клиентских устройств»): на каждый
GET /sub/{id} пишем сырьё — User-Agent, IP, полный URL, весь блок заголовков —
чтобы понять, какими приложениями/ОС пользуется аудитория (Hiddify, Karing,
v2raytun, Shadowrocket, …), как часто клиенты жмут «обновить» и не расшаривают
ли подписку (одинаковый sub_id, но разные IP/UA). Конечному юзеру в ответ
ничего не попадает.

«Режим логгера»: независимая таблица subscription_telemetry (без FK на
devices) — sub_id хранится как есть, даже если устройство удалят/пересоздадут.
Запись — fire-and-forget из api/web.get_subscription, всё в fail-soft: ошибка
телеметрии НЕ должна ронять выдачу подписки.

Чтение — read-only лента в админ-панели («Исследование логов»).
"""

import json
import logging
import random

from core import config


log = logging.getLogger(__name__)


# Значения могут быть неожиданно большими (некоторые приложения шлют cookie,
# длинные custom-заголовки). Стрижём на этапе записи, чтобы одна строка не
# раздувала таблицу. Пределы — в символах.
_MAX_SUB_ID_LEN = 64
_MAX_UA_LEN = 1024
_MAX_URL_LEN = 2048
_MAX_IP_LEN = 45  # IPv6 max textual length
_MAX_HEADER_VALUE_LEN = 2048
_MAX_HEADERS_JSON_LEN = 16384

# Доля INSERT'ов, на которых запускаем trim. /sub — горячий путь, чистить на
# каждой записи дорого; ~1 из 50 амортизированно держит таблицу в пределах.
_TRIM_PROBABILITY = 0.02


def _truncate(value, limit: int):
    """None → None; иначе str(value) с обрезкой до limit символов."""
    if value is None:
        return None
    s = str(value)
    return s if len(s) <= limit else s[:limit] + "…"


def _sanitize_headers(headers) -> dict:
    """dict/Headers заголовков → плоский dict[str, str] с обрезкой длинных
    значений. Ничего не выбрасываем (этап исследования — важно «не упустить»),
    только стрижём аномально длинные значения."""
    out: dict[str, str] = {}
    try:
        items = list(headers.items())
    except AttributeError:
        return out
    for key, val in items:
        sval = str(val)
        if len(sval) > _MAX_HEADER_VALUE_LEN:
            sval = sval[:_MAX_HEADER_VALUE_LEN] + "…(truncated)"
        out[str(key)] = sval
    return out


def _headers_json(raw_headers) -> str:
    """Готовит JSON-строку заголовков для вставки как $N::jsonb.
    Аварийный предохранитель: если блок аномально большой — сохраняем только
    факт+размер, чтобы не писать мегабайты в одну строку."""
    headers_json = json.dumps(_sanitize_headers(raw_headers or {}), ensure_ascii=False)
    if len(headers_json) > _MAX_HEADERS_JSON_LEN:
        return json.dumps({"_truncated": True, "_len": len(headers_json)})
    return headers_json


async def record(pool, *, sub_id, user_agent=None, ip=None, url=None,
                 raw_headers=None) -> None:
    """Пишет одну запись телеметрии /sub. Fail-soft: любая ошибка гасится в
    лог и наверх НЕ поднимается (вызывается fire-and-forget из get_subscription).

    pool — asyncpg.Pool того же процесса, что обслужил запрос (app.state.db).
    Берём короткий conn на один INSERT.
    """
    if not config.SUB_TELEMETRY_ENABLED:
        return
    try:
        headers_json = _headers_json(raw_headers)
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO subscription_telemetry
                       (sub_id, user_agent, ip, url, raw_headers)
                   VALUES ($1, $2, $3, $4, $5::jsonb)""",
                _truncate(sub_id, _MAX_SUB_ID_LEN),
                _truncate(user_agent, _MAX_UA_LEN),
                _truncate(ip, _MAX_IP_LEN),
                _truncate(url, _MAX_URL_LEN),
                headers_json,
            )
            if random.random() < _TRIM_PROBABILITY:
                await _trim(conn)
    except Exception as e:
        # Не логируем сами заголовки/URL — только факт и sub_id.
        log.warning("Телеметрия /sub не записана (sub_id=%s): %s", sub_id, e)


async def _trim(conn) -> None:
    """Удаляет строки за пределами последних SUB_TELEMETRY_MAX_ROWS по id.
    id BIGSERIAL монотонный → отсечка по (max_id - N), без сортировок и без
    риска удалить свежие записи. При <N строк условие не матчит ничего."""
    max_rows = config.SUB_TELEMETRY_MAX_ROWS
    if max_rows and max_rows > 0:
        await conn.execute(
            """DELETE FROM subscription_telemetry
                WHERE id <= (SELECT MAX(id) - $1 FROM subscription_telemetry)""",
            int(max_rows),
        )


def _row_to_dict(r) -> dict:
    """asyncpg отдаёт JSONB как str (кодек не зарегистрирован) — распарсим
    raw_headers в dict для удобного вывода в админке."""
    d = dict(r)
    raw = d.get("raw_headers")
    if isinstance(raw, str):
        try:
            d["raw_headers"] = json.loads(raw)
        except (ValueError, TypeError):
            d["raw_headers"] = {}
    elif raw is None:
        d["raw_headers"] = {}
    return d


def _with_label(d: dict) -> dict:
    """Человекочитаемая метка устройства = {user_short}_{device_short} (тот же
    ID, что в email клиента xray и в карточке юзера). None, если sub_id не
    матчится на живое устройство (удалено / тестовый sub_id) — тогда UI
    покажет сам sub_id. user_id используется для перехода в карточку юзера."""
    us, ds = d.get("user_short"), d.get("device_short")
    d["label"] = f"{us}_{ds}" if us and ds else None
    return d


# sub_id телеметрии = devices.id. LEFT JOIN'им устройство и юзера, чтобы
# показать {user_short}_{device_short} и уметь открыть карточку юзера.
_SELECT_COLS = (
    "t.id, t.sub_id, t.user_agent, t.ip, t.url, t.raw_headers, "
    "TO_CHAR(t.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS ts, "
    "d.user_id AS user_id, u.user_short AS user_short, d.device_short AS device_short"
)
_FROM_JOINED = (
    "FROM subscription_telemetry t "
    "LEFT JOIN devices d ON d.id = t.sub_id "
    "LEFT JOIN users u ON u.user_id = d.user_id "
)


async def get_recent(conn, *, limit: int = 200, sub_id: str | None = None) -> list[dict]:
    """Последние N записей телеметрии (свежие первыми) — read-only для админки.
    Опциональный фильтр по sub_id (drill-down по конкретному токену)."""
    limit = max(1, min(int(limit), 1000))
    sub_id = (sub_id or "").strip()
    if sub_id:
        rows = await conn.fetch(
            f"SELECT {_SELECT_COLS} {_FROM_JOINED} "
            "WHERE t.sub_id = $1 ORDER BY t.id DESC LIMIT $2",
            sub_id, limit,
        )
    else:
        rows = await conn.fetch(
            f"SELECT {_SELECT_COLS} {_FROM_JOINED} ORDER BY t.id DESC LIMIT $1",
            limit,
        )
    return [_with_label(_row_to_dict(r)) for r in rows]


# Нормализация User-Agent для агрегата «по приложениям»: отрезаем хвост
# `/<длинный-цифровой-device-id>` (Happ/…/Android/17860741775021899610 →
# Happ/…/Android). Короткие версии типа Dalvik/2.1.0 не трогаем (нужно ≥5
# подряд цифр). Для сырой ленты НЕ применяется — там UA как есть (ТЗ).
_UA_NORMALIZE_RE = r"/[0-9]{5,}[^/]*$"


async def get_by_app(conn, *, limit: int = 500) -> list[dict]:
    """Сводка «по приложениям/ОС»: одна строка на нормализованный User-Agent,
    сколько уникальных устройств/IP и всего запросов. Отвечает на главный
    вопрос ТЗ — с каких приложений сидит большинство. Схлопывает дубли."""
    limit = max(1, min(int(limit), 5000))
    rows = await conn.fetch(
        f"""SELECT regexp_replace(COALESCE(user_agent, ''), '{_UA_NORMALIZE_RE}', '') AS app,
                   COUNT(*)               AS hits,
                   COUNT(DISTINCT sub_id) AS uniq_devices,
                   COUNT(DISTINCT ip)     AS uniq_ips,
                   TO_CHAR(MAX(created_at) AT TIME ZONE 'UTC',
                           'YYYY-MM-DD HH24:MI') AS last_seen
              FROM subscription_telemetry
             GROUP BY app
             ORDER BY uniq_devices DESC, hits DESC
             LIMIT $1""",
        limit,
    )
    return [dict(r) for r in rows]


async def get_by_sub(conn, *, limit: int = 1000) -> list[dict]:
    """Сводка «по подпискам/устройствам»: одна строка на sub_id со счётчиками
    запросов, уникальных IP и User-Agent. Много IP/UA на одном токене → сигнал
    расшаривания. Схлопывает 5-10 поллов устройства в одну строку."""
    limit = max(1, min(int(limit), 5000))
    rows = await conn.fetch(
        """SELECT t.sub_id,
                  COUNT(*)                                        AS hits,
                  COUNT(DISTINCT t.ip)                            AS uniq_ips,
                  COUNT(DISTINCT t.user_agent)                    AS uniq_uas,
                  (array_agg(t.user_agent ORDER BY t.id DESC))[1] AS last_ua,
                  (array_agg(t.ip ORDER BY t.id DESC))[1]         AS last_ip,
                  TO_CHAR(MIN(t.created_at) AT TIME ZONE 'UTC',
                          'YYYY-MM-DD HH24:MI') AS first_seen,
                  TO_CHAR(MAX(t.created_at) AT TIME ZONE 'UTC',
                          'YYYY-MM-DD HH24:MI') AS last_seen,
                  d.user_id      AS user_id,
                  u.user_short   AS user_short,
                  d.device_short AS device_short,
                  d.name         AS device_name
             FROM subscription_telemetry t
             LEFT JOIN devices d ON d.id = t.sub_id
             LEFT JOIN users u ON u.user_id = d.user_id
            GROUP BY t.sub_id, d.user_id, u.user_short, d.device_short, d.name
            ORDER BY hits DESC
            LIMIT $1""",
        limit,
    )
    return [_with_label(dict(r)) for r in rows]


async def get_hwid_summary(conn, *, limit: int = 1000) -> list[dict]:
    """HWID-привязки и попытки захода с чужого устройства — для «Исследования
    логов». Одна строка на устройство, у которого есть привязка ИЛИ были
    попытки. Сортировка по числу попыток (сверху те, кого «ломают»)."""
    limit = max(1, min(int(limit), 5000))
    rows = await conn.fetch(
        """SELECT d.id AS sub_id, d.hwid, d.app_name, d.device_os, d.device_model,
                  d.hwid_mismatch_count AS mismatch_count,
                  d.user_id AS user_id, u.user_short, d.device_short,
                  TO_CHAR(d.hwid_bound_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') AS bound_at,
                  TO_CHAR(d.hwid_last_mismatch_at AT TIME ZONE 'UTC',
                          'YYYY-MM-DD HH24:MI') AS last_mismatch
             FROM devices d
             LEFT JOIN users u ON u.user_id = d.user_id
            WHERE d.hwid IS NOT NULL OR COALESCE(d.hwid_mismatch_count, 0) > 0
            ORDER BY d.hwid_mismatch_count DESC NULLS LAST, d.hwid_bound_at DESC NULLS LAST
            LIMIT $1""",
        limit,
    )
    return [_with_label(dict(r)) for r in rows]


async def export_rows(conn, *, sub_id: str | None = None,
                      limit: int = 50000) -> list[dict]:
    """Сырьё для CSV-экспорта (свежие первыми). raw_headers отдаём как есть
    (JSON-строкой из БД) — для ячейки Excel. Опциональный фильтр по sub_id."""
    limit = max(1, min(int(limit), 200000))
    sub_id = (sub_id or "").strip()
    base = (
        "SELECT TO_CHAR(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS ts, "
        "sub_id, ip, user_agent, url, raw_headers FROM subscription_telemetry "
    )
    if sub_id:
        rows = await conn.fetch(
            base + "WHERE sub_id = $1 ORDER BY id DESC LIMIT $2", sub_id, limit,
        )
    else:
        rows = await conn.fetch(base + "ORDER BY id DESC LIMIT $1", limit)
    return [dict(r) for r in rows]


async def count(conn) -> int:
    """Всего записей в ленте (для счётчика в шапке админ-вкладки)."""
    return int(await conn.fetchval("SELECT COUNT(*) FROM subscription_telemetry") or 0)


async def clear(conn) -> None:
    """Полностью очистить ленту телеметрии (кнопка «Очистить» в админке)."""
    await conn.execute("TRUNCATE subscription_telemetry")
