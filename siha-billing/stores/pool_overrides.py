"""Пулы v2 — чистые функции (за флагом SUB_POOL_V2_ENABLED).

Тестируемый путь = боевой: вся логика «пула подключений» и пер-пул
переопределений — здесь, чистыми функциями; /sub и xray_json зовут именно их.

Термины:
- «Пул подключений» (pool_kind='connection'): в пуле лежат конкретные
  подключения (server_id + conn_type). На /sub берётся НАИМЕНЕЕ нагруженный
  сервер пула → ОДНО его подключение из списка (если их >1 на сервере — рандом).
  JSON-подписка такого пула — без observatory/балансировщика (одно подключение).
- Пер-пул переопределения: routing_ref / balancer_strategy /
  observatory_interval(+HAPP) / policy_uplink_only / policy_downlink_only.
  NULL в колонке пула → глобальный SUB_JSON_* конфиг (без хардкода).
"""
from __future__ import annotations

import json as _json
import random as _random
from urllib.parse import parse_qs as _parse_qs
from urllib.parse import unquote as _unquote
from urllib.parse import urlparse as _urlparse
from typing import Any


# Типы подключений (conn_type в pool_connections). Стабильные токены — по ним
# админ кладёт подключение в пул, а /sub матчит URI сервера.
CONN_TYPES = (
    "vless-ws", "vless-grpc", "vless-xhttp", "vless-httpupgrade",
    "vless-reality", "vless-tcp", "hysteria",
)


def conn_type_of(uri: str) -> str:
    """Чистая: тип подключения по подписочному URI (vless://…/hysteria://…).
    reality определяется по security=reality (независимо от type=tcp). Неизвестное
    → ''. Матчинг pool_connections.conn_type ↔ реальные инбаунды сервера."""
    u = (uri or "").strip()
    low = u.lower()
    if low.startswith(("hysteria://", "hysteria2://", "hy2://")):
        return "hysteria"
    if not low.startswith("vless://"):
        return ""
    try:
        qs = _parse_qs(_urlparse(u).query)
    except Exception:
        return ""
    sec = (qs.get("security") or [""])[0].strip().lower()
    typ = (qs.get("type") or ["tcp"])[0].strip().lower()
    if sec == "reality":
        return "vless-reality"
    if typ in ("ws", "websocket"):
        return "vless-ws"
    if typ == "grpc":
        return "vless-grpc"
    if typ == "xhttp":
        return "vless-xhttp"
    if typ == "httpupgrade":
        return "vless-httpupgrade"
    return "vless-tcp"


def _uri_fragment(uri: str) -> str:
    """remark (fragment после #) URI, urldecoded. Пусто → ''."""
    try:
        return _unquote(_urlparse(uri).fragment or "")
    except Exception:
        return ""


def is_pool_marked(uri: str) -> bool:
    """URI-подключение помечено директивой `| pool` (спец-подключение только для
    пула, вне обычных контейнеров). Матчинг — через общий parse_conn_marker
    (терпим к 3x-ui суффиксу `-<email>`), единый источник правды по маркерам."""
    from stores.bypass import parse_conn_marker      # без цикла (bypass чистый)
    return parse_conn_marker(_uri_fragment(uri)).get("kind") == "pool"


# Суффиксы, которые дописывает `xray_api._apply_override_to_urls._variant` к
# hysteria2-профилям при порт-хоппинге (прямой :port vs хоп-диапазон). В имени
# контейнера они не нужны — режем.
_HOP_VARIANT_SUFFIXES = (" (443)", " (hop)")


def conn_display_name(uri: str, email: str | None = None) -> str:
    """Имя контейнера пула подключений = имя подключения ДО '|' (без директивы
    pool/only/double/#id). Пусто → '' (вызывающий фолбэкнет на имя сервера).
    НИКОГДА не имя пула — по требованию: клиент видит имя подключения, не пула.

    Чистим артефакты сборки ссылки, чтобы имя совпадало с remark инбаунда на ноде:
    - хвост ` (443)`/` (hop)` — порт-хоп-варианты hysteria (см. `_variant` в
      xray_api); дописывается в самый конец фрагмента;
    - `-<email>` — суффикс 3x-ui (если email известен);
    - всё после '|' — директива (`| pool` и т.п.).
    Порядок: сначала режем хвост-вариант, затем email, затем split по '|'."""
    frag = _uri_fragment(uri)
    if not frag:
        return ""
    for suf in _HOP_VARIANT_SUFFIXES:
        if frag.endswith(suf):
            frag = frag[: -len(suf)]
            break
    if email and frag.endswith("-" + email):
        frag = frag[: -(len(email) + 1)]
    return frag.split("|", 1)[0].strip()


def _is_port_hop_uri(uri: str) -> bool:
    """URI с включённым порт-хоппингом (диапазон портов). Порт-хоп добавляет
    к hysteria: `ports=`(наш формат) / устар. `mport=`, ЛИБО `fm=`(finalmask
    JSON с quicParams.udpHop — второй профиль из `xray_api._apply_override_to_urls`,
    его имя оканчивается на ' (hop)'). Для одиночного подключения пула нужен
    БАЗОВЫЙ коннект на реальном порту ноды (обычно 443), а не хоп-вариант."""
    try:
        qs = _parse_qs(_urlparse(uri).query)
    except Exception:
        return False
    return bool(qs.get("ports") or qs.get("mport") or qs.get("fm"))


def pick_uri_for_conn(uris: list[str], conn_type: str,
                      rng: _random.Random | None = None,
                      prefer_pool: bool = False) -> str | None:
    """Чистая: из URI сервера выбирает один под conn_type. Пустой conn_type →
    любой (первый). Нет совпадения → None. При нескольких совпадениях (частый
    случай: порт-хоп дублирует hysteria — базовый :443 + хоп-диапазон) —
    предпочитаем БАЗОВЫЙ без port-hop (реальный порт ноды); если базовых
    несколько — случайный из них (rng для теста).

    prefer_pool=True (выбор для пула подключений): среди совпадений по conn_type
    сначала берём помеченные `| pool` (спец-подключение под пул, напр. Gemini-
    xHTTP), и только если таких нет — обычные. Так пул выбирает своё подключение,
    даже если на сервере есть обычное того же типа (обычное отсекается из
    контейнеров, а пул тянет именно pool-меченое)."""
    if not uris:
        return None
    ct = (conn_type or "").strip().lower()
    if not ct:
        if prefer_pool:
            marked = [u for u in uris if is_pool_marked(u)]
            if marked:
                return marked[0]
        return uris[0]
    matches = [u for u in uris if conn_type_of(u) == ct]
    if not matches:
        return None
    if prefer_pool:
        marked = [u for u in matches if is_pool_marked(u)]
        if marked:
            matches = marked
    if len(matches) == 1:
        return matches[0]
    # Приоритет: базовые (без port-hop) → хоп-варианты как фолбэк.
    base = [u for u in matches if not _is_port_hop_uri(u)]
    pool = base or matches
    if len(pool) == 1:
        return pool[0]
    return (rng or _random).choice(pool)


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
