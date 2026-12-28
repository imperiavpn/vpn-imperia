"""Typed pool rules from f2f932e. Only JSON transports are supported."""
from __future__ import annotations
import json as _json
import random as _random
from typing import Any
CONN_TYPES = (
    "vless-ws", "vless-grpc", "vless-xhttp", "vless-httpupgrade",
    "vless-reality", "vless-tcp", "hysteria",
)


POOL_KINDS = ("server", "connection", "lifeline", "split")
_BALANCER_STRATEGIES = ("leastLoad", "leastPing", "random", "roundRobin")


def normalize_pool_v2_input(data: dict) -> dict:
    """Чистая: санитизация ввода админки для UPDATE server_pools (пулы v2).
    Возвращает готовые значения колонок (пустое/невалидное → None = «дефолт
    глобальный», кроме pool_kind → 'server'). Тест = боевой путь (endpoint зовёт
    её). Не доверяем сырому вводу: strategy — из белого списка, policy — int≥0."""
    d = data or {}
    kind = (str(d.get("pool_kind") or "server").strip().lower())
    if kind not in POOL_KINDS:
        kind = "server"

    def _str_or_none(v):
        s = str(v or "").strip()
        return s or None

    strat = _str_or_none(d.get("balancer_strategy"))
    if strat is not None:
        # матч без учёта регистра, возвращаем каноническое
        low = {s.lower(): s for s in _BALANCER_STRATEGIES}
        strat = low.get(strat.lower())      # неизвестное → None (глобал)

    def _int_or_none(v):
        if v is None or str(v).strip() == "":
            return None
        try:
            n = int(v)
        except (TypeError, ValueError):
            return None
        return n if n >= 0 else None

    # sort_order — очередь пула в подписке (NOT NULL DEFAULT 0): пусто/мусор → 0,
    # отрицательное допустимо (можно поднять пул выше дефолтных).
    try:
        sort_order = int(d.get("sort_order"))
    except (TypeError, ValueError):
        sort_order = 0

    # inbound_protocol — локальный слушатель контейнера пула. Белый список ВАЛИДНЫХ
    # xray-протоколов: mixed (SOCKS+HTTP, UDP через SOCKS) | socks (SOCKS5, UDP ок) |
    # http (ТОЛЬКО TCP, без UDP). Иначе None = дефолт 'mixed'. ('hybrid' — невалидный
    # протокол xray, убран: ядро клиента падало с «ошибкой конфигурации».)
    ibp = (str(d.get("inbound_protocol") or "").strip().lower())
    ibp = ibp if ibp in ("mixed", "socks", "http") else None

    return {
        "pool_kind": kind,
        "routing_ref": _str_or_none(d.get("routing_ref")),
        "balancer_strategy": strat,
        "observatory_interval": _str_or_none(d.get("observatory_interval")),
        "observatory_interval_happ": _str_or_none(d.get("observatory_interval_happ")),
        "observatory_timeout": _str_or_none(d.get("observatory_timeout")),
        "policy_uplink_only": _int_or_none(d.get("policy_uplink_only")),
        "policy_downlink_only": _int_or_none(d.get("policy_downlink_only")),
        "sort_order": sort_order,
        "inbound_protocol": ibp,
        # container_json — пер-пул оверрайд скелета контейнера (sniffing/log/policy)
        # как JSON-объект; deep-merge поверх глобального container.json. Пусто/не-объект
        # → None (нет оверрайда). Нормализуем в компактную строку.
        "container_json": _json_obj_or_none(d.get("container_json")),
        # split_primary — ПАРНЫЙ пул: какая сторона первой (udp|tcp|токен протокола);
        # пусто → None = глобальный SUB_SPLIT_PRIMARY_PROTO. Нижний регистр.
        "split_primary": ((_str_or_none(d.get("split_primary")) or "").lower() or None),
    }


def _json_obj_or_none(v) -> str | None:
    """Пер-пул container_json → компактная JSON-строка объекта или None. Принимает
    dict или строку; пусто/не-объект/битьё → None (= нет оверрайда). Чистая."""
    if v is None:
        return None
    if isinstance(v, dict):
        return _json.dumps(v, ensure_ascii=False) if v else None
    s = str(v).strip()
    if not s:
        return None
    try:
        parsed = _json.loads(s)
    except (ValueError, TypeError):
        return None
    if isinstance(parsed, dict) and parsed:
        return _json.dumps(parsed, ensure_ascii=False)
    return None


def valid_conn_type(ct: str) -> bool:
    """Пустой ('' = любое подключение) или один из CONN_TYPES."""
    c = (ct or "").strip().lower()
    return c == "" or c in CONN_TYPES


# Ключи переопределений: колонка пула → под каким именем отдаём наружу.
_OVERRIDE_KEYS = (
    "routing_ref",
    "balancer_strategy",
    "observatory_interval",
    "observatory_interval_happ",
    "observatory_timeout",
    "policy_uplink_only",
    "policy_downlink_only",
    "container_json",        # пер-пул оверрайд скелета (JSON-строка объекта) | None
)


def resolve_pool_overrides(pool: dict | None, defaults: dict) -> dict:
    """Эффективные параметры пула: значение из пула, если задано (не None и не
    пустая строка), иначе — глобальный дефолт. Чистая.

    `pool` — строка server_pools (dict) или None (нет пула → все дефолты).
    `defaults` — словарь глобальных значений (из config): те же ключи
    _OVERRIDE_KEYS (routing_ref может отсутствовать → None).
    """
    out: dict[str, Any] = {}
    for k in _OVERRIDE_KEYS:
        val = (pool or {}).get(k)
        if isinstance(val, str):
            val = val.strip() or None
        out[k] = val if val is not None else defaults.get(k)
    return out


def pool_kind(pool: dict | None) -> str:
    """Тип пула: 'server' (дефолт) | 'connection' | 'lifeline' | 'split'. Неизвестное
    → 'server' (безопасный фолбэк на текущее поведение)."""
    k = ((pool or {}).get("pool_kind") or "server").strip().lower()
    return k if k in POOL_KINDS else "server"


def server_pool_override_map(pools, served_ids) -> dict:
    """Чистая: {server_id: пул-строка} для членов РЕГУЛЯРНЫХ (server) пулов с
    заданным override, пересечённых с серверами обычных контейнеров подписки.
    Нужно, чтобы build_subscription отдал нужному серверу пер-пул overrides
    (стратегия балансировщика/observatory) в build_profile. Тест = боевой путь.

    `pools` — [{"pool": {...колонки...}, "members": [server_id,...]}] в порядке
    ПРИОРИТЕТА (sort_order, id) — как отдаёт pool_store.get_server_pools_with_overrides.
    `served_ids` — iterable server_id, реально попавших в выдачу (обычные контейнеры).
    При пересечении (сервер в двух пулах) выигрывает ПЕРВЫЙ пул по порядку. Значение
    карты — сырая строка пула (build_profile читает из неё balancer_strategy/
    observatory_*/policy_*/container_json, NULL → глобальный дефолт)."""
    served = {int(s) for s in (served_ids or ())}
    out: dict = {}
    for p in pools or []:
        pool = (p or {}).get("pool") or {}
        for sid in (p or {}).get("members") or ():
            try:
                sid = int(sid)
            except (TypeError, ValueError):
                continue
            if sid in served and sid not in out:
                out[sid] = pool
    return out


def split_pair(chosen: dict | None) -> tuple[str, str]:
    """Чистая: из выбранной строки split-пула достаёт пару (udp_type, tcp_type).
    conn_type = UDP-сторона, conn_type2 = TCP-сторона (см. миграцию). Пусто → ''
    (= любое подключение сервера, fail-soft). Токены приводятся к нижнему регистру."""
    c = chosen or {}
    udp = (c.get("conn_type") or "").strip().lower()
    tcp = (c.get("conn_type2") or "").strip().lower()
    return udp, tcp


def split_primary_is_udp(udp_type: str, tcp_type: str, preferred: str) -> bool:
    """Чистая: главная сторона split-контейнера (имя + первый outbound) — UDP?
    `preferred` (SUB_SPLIT_PRIMARY_PROTO): токен протокола (`hysteria`/`vless-ws`…)
    ЛИБО сторона (`udp`/`tcp`). Пусто/не совпало ни с чем → False = TCP-сторона
    главная (прежнее поведение, паритет). Fail-soft: неизвестное значение НЕ роняет,
    а откатывает к tcp. Совпадение с TCP-стороной → тоже tcp (False)."""
    p = (preferred or "").strip().lower()
    if not p:
        return False
    if p in ("udp", "tcp"):
        return p == "udp"
    return p == (udp_type or "").strip().lower()


def least_loaded_server_with_conns(
    conns: list[dict], load_map: dict[int, float],
) -> int | None:
    """Из подключений пула выбирает server_id НАИМЕНЕЕ нагруженного сервера,
    у которого есть хотя бы одно подключение. Нагрузка — из load_map
    (server_id → load); сервер без записи считается наименее нагруженным (0.0),
    как в существующем резолве. Детерминизм при равенстве — по меньшему id.
    Чистая. Пусто → None."""
    server_ids = {int(c["server_id"]) for c in conns if c.get("server_id") is not None}
    if not server_ids:
        return None
    return min(server_ids, key=lambda sid: (float(load_map.get(sid, 0.0)), sid))


def pick_pool_connection(
    conns: list[dict], server_id: int, rng: _random.Random | None = None,
) -> dict | None:
    """Из подключений пула на заданном сервере возвращает РОВНО ОДНО. Если их
    >1 — случайное (без разницы какое, по спеке). Детерминируемо через `rng`
    (для тестов). Чистая. Нет подключений на сервере → None."""
    same = [c for c in conns if int(c.get("server_id", -1)) == int(server_id)]
    if not same:
        return None
    if len(same) == 1:
        return same[0]
    # стабильный порядок кандидатов до выбора (sort_order, id) — воспроизводимо
    same.sort(key=lambda c: (c.get("sort_order", 0), c.get("id", 0)))
    r = rng or _random
    return r.choice(same)


def resolve_pool_connection(
    conns: list[dict], load_map: dict[int, float],
    rng: _random.Random | None = None,
) -> dict | None:
    """Итог для connection/lifeline-пула: наименее нагруженный сервер пула →
    одно его подключение. Композиция двух функций выше. Чистая."""
    sid = least_loaded_server_with_conns(conns, load_map)
    if sid is None:
        return None
    return pick_pool_connection(conns, sid, rng=rng)
