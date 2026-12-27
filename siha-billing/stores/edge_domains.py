"""Реестр публичных доменов (эпик «разделение доменов/IP», окт-2026).

Домены, через которые клиент заходит к сервису: site (лендинг+веб-ЛК), tg_app
(ЛК как Telegram Mini App), sub (подписка `/<SUB_PATH>/`), cdn (обход). Каждый
домен указывает A-записями на НЕСКОЛЬКО целевых IP (выбранные в админке ноды +
мастер) → блок одного IP не роняет доступ. A-записи: cloudflare → можно
автоматизировать (CF API); selectel → ВРУЧНУЮ (API нет, админка лишь показывает
нужные). Серты ставятся НА целевые серверы кнопкой (acme/LE) — отдельный шаг.

Этот модуль — ЧИСТАЯ логика (валидация/анти-локаут/резолв-для-тарифа/желаемые
A-записи/цели серта) + тонкий async-CRUD. Чистые функции покрыты тестами
(`tests/test_edge_domains.py`), боевой путь (эндпоинты) зовёт ИХ ЖЕ — тест=бой.

⚠️ НЕ путать с `domain_pool` (внутренние per-inbound host-оверрайды) и
`cdn_fronts` (CDN-фронты обхода) — это РАЗНЫЕ сущности.
"""
from __future__ import annotations

import ipaddress
import re

# Допустимые значения (совпадают с CHECK в migrate.py).
PURPOSES = ("site", "tg_app", "sub", "cdn")
PROVIDERS = ("selectel", "cloudflare", "manual")
# Назначения, где пер-тарифные галочки имеют смысл (через какой домен слать /sub).
PER_PLAN_PURPOSES = ("sub", "cdn")

# FQDN: 1..253 символа, метки 1..63 из [a-z0-9-], не начинаются/кончаются на '-',
# минимум две метки (есть точка). Нормализуем в lower заранее.
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(?:\.(?!-)[a-z0-9-]{1,63}(?<!-))+$"
)


# ───────────────────────── Чистые функции (тест=бой) ─────────────────────────
def normalize_domain(name) -> str:
    """lower + strip + срезать случайно введённые scheme/path/port/trailing-dot."""
    s = (name or "").strip().lower()
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/", 1)[0]       # путь
    s = s.split(":", 1)[0]       # порт
    return s.rstrip(".")


def valid_domain(name) -> bool:
    return bool(_DOMAIN_RE.match(normalize_domain(name)))


def valid_purpose(p) -> bool:
    return p in PURPOSES


def valid_provider(p) -> bool:
    return p in PROVIDERS


def purpose_has_plans(p) -> bool:
    """У этого назначения осмысленны пер-тарифные галочки?"""
    return p in PER_PLAN_PURPOSES


def valid_ip(ip) -> bool:
    try:
        ipaddress.ip_address((ip or "").strip())
        return True
    except ValueError:
        return False


def can_remove_target(current_ips, ip_to_remove) -> bool:
    """Анти-локаут: нельзя снять ПОСЛЕДНЮЮ цель домена. True = удаление разрешено.
    `current_ips` — все текущие IP целей (включая удаляемый). Если удаляемого в
    списке нет — True (no-op). Остаться должна хотя бы одна цель."""
    ips = [str(x).strip() for x in current_ips if str(x).strip()]
    tgt = str(ip_to_remove).strip()
    if tgt not in ips:
        return True
    return any(x != tgt for x in ips)


def desired_a_records(targets) -> list[str]:
    """Уникальные IP целей (для показа в Selectel / пуша в CF). `targets` — список
    строк-IP или dict/row с ключом 'ip'. Порядок сохраняется, дубли убираются."""
    seen: set[str] = set()
    out: list[str] = []
    for t in targets:
        raw = t.get("ip") if isinstance(t, dict) else t
        ip = str(raw or "").strip()
        if ip and ip not in seen:
            seen.add(ip)
            out.append(ip)
    return out


def domains_for_plan(domains, plan_id, purpose=None) -> list:
    """Домены, доступные тарифу `plan_id`. Правило: домен БЕЗ пер-тарифных привязок
    (`plan_ids` пуст) доступен ВСЕМ тарифам; иначе — только если plan_id в его
    plan_ids. `purpose` (если задан) дополнительно фильтрует по назначению.
    Выключенные (`enabled=False`) исключаются. `domains` — список dict с ключами
    'purpose', 'enabled', 'plan_ids' (set/list id)."""
    pid = int(plan_id)
    out = []
    for d in domains:
        if purpose is not None and d.get("purpose") != purpose:
            continue
        if not d.get("enabled", True):
            continue
        pids = d.get("plan_ids") or []
        if not pids or pid in {int(x) for x in pids}:
            out.append(d)
    return out


def fill_rule_label(purpose: str) -> str:
    """Человекочитаемое правило авто-набора целей по назначению (для UI/аудита)."""
    if purpose == "cdn":
        return "только origin-ноды"
    if purpose == "site":
        return "все ноды (вкл. origin) + мастер"
    return "ноды без origin + мастер"            # tg_app, sub


def _node_matches_purpose(is_origin: bool, purpose: str) -> bool:
    """Берём ли ноду в авто-набор домена: site → все; cdn → ТОЛЬКО origin;
    tg_app/sub → все КРОМЕ origin."""
    if purpose == "cdn":
        return is_origin
    if purpose == "site":
        return True
    return not is_origin


def _purpose_includes_master(purpose: str) -> bool:
    """Добавлять ли IP мастера в A-записи: site/tg_app/sub — да; cdn — нет (там
    origin + при желании CNAME на CF)."""
    return purpose in ("site", "tg_app", "sub")


def parse_ip_list(raw) -> list[str]:
    """Распарсить список IP из строки (разделители `, ; пробел/перевод`) или списка.
    Только валидные IP, дедуп, порядок сохранён. Для `EDGE_MASTER_IPS` (IP мастера,
    которые идут в A-записи site-доменов)."""
    items = raw if isinstance(raw, list | tuple) else re.split(r"[,\s;]+", str(raw or ""))
    out: list[str] = []
    seen: set[str] = set()
    for x in items:
        ip = str(x or "").strip()
        if ip and valid_ip(ip) and ip not in seen:
            seen.add(ip)
            out.append(ip)
    return out


def node_targets_for_domain(servers, purpose, *, master_ips=()) -> tuple[list[dict], list[dict]]:
    """Авто-набор целей (A-записей) домена из инвентаря нод («пустить через ноды»).
    Правило по назначению (`_node_matches_purpose`/`_purpose_includes_master`):
      • site       → ВСЕ включённые ноды (ВКЛ. origin) + `master_ips`;
      • tg_app/sub → включённые ноды БЕЗ origin + `master_ips`;
      • cdn        → ТОЛЬКО origin-ноды (мастер НЕ добавляем; CNAME на CF — отдельно).
    IP берём из `server.host` — он должен быть ЛИТЕРАЛЬНЫМ IP (`client_host` — домен,
    для A-записи не годится). Возврат: `(targets, skipped)`, где targets —
    `[{ip, server_id}]` (master → server_id=None), skipped — подходящие включённые
    ноды, чей host НЕ IP (их добавить вручную). Только НАБОР — идемпотентный ADD и
    «лишнее удалить вручную» решает вызывающий (гибкость + анти-снос ручных целей).
    Чистая (тест=бой)."""
    targets: list[dict] = []
    skipped: list[dict] = []
    seen: set[str] = set()
    for s in servers:
        if not s.get("is_active"):
            continue
        if not _node_matches_purpose(bool(s.get("is_origin")), purpose):
            continue
        ip = str(s.get("host") or "").strip()
        name = s.get("display_name") or s.get("name") or f"#{s.get('id')}"
        if not valid_ip(ip):
            skipped.append({"server_id": s.get("id"), "name": name, "host": ip})
            continue
        if ip in seen:
            continue
        seen.add(ip)
        targets.append({"ip": ip, "server_id": s.get("id")})
    if _purpose_includes_master(purpose):
        for mip in (master_ips or []):
            ip = str(mip or "").strip()
            if valid_ip(ip) and ip not in seen:
                seen.add(ip)
                targets.append({"ip": ip, "server_id": None})
    return targets, skipped


def pick_sub_domain(domains, sticky_id, counter: int) -> tuple[dict | None, int | None]:
    """Выбрать ПОДПИСНОЙ edge-домен (purpose=sub) для устройства — хост URL /sub,
    round-robin по тарифу. `domains` — [{id, name}] (уже отфильтрованы под тариф,
    enabled). Закреплённый (`devices.sub_edge_domain_id`) если ещё в списке — держим;
    иначе round-robin по counter (ротация по клиентам), persist новый id. Пусто →
    (None, None) → вызывающий падает на легаси (cdn_fronts role_sub / мастер).
    Возврат (domain, persist_id): persist=id для записи, если стики не стоял/протух,
    иначе None. Зеркалит `bypass.pick_sub_front`. Чистая (тест=бой)."""
    ds = [d for d in (domains or []) if d and d.get("name")]
    if not ds:
        return None, None
    if sticky_id:
        for d in ds:
            if d.get("id") == sticky_id:
                return d, None               # закреплён и жив — не трогаем
    idx = (int(counter) if counter else 0) % len(ds)
    return ds[idx], ds[idx].get("id")


def pick_lk_domain(domains, counter: int) -> dict | None:
    """Выбрать edge-домен для ССЫЛКИ ЛК в боте (кнопка «Личный кабинет») — round-robin.
    `domains` — [{id, name}] (уже отфильтрованы: enabled И serve_lk). БЕЗ sticky:
    ссылка ЛК генерится заново на каждое нажатие (в отличие от /sub, зашитой в клиент),
    поэтому просто крутим по counter. Пусто → None (вызывающий падает на CABINET_BASE_URL).
    Чистая (тест=бой)."""
    ds = [d for d in (domains or []) if d and d.get("name")]
    if not ds:
        return None
    return ds[(int(counter) if counter else 0) % len(ds)]


def cert_targets(targets) -> list[dict]:
    """Серверы для установки серта на домен: [{server_id, ip, is_master}]. Мастер =
    server_id NULL → is_master=True. Дедуп по (server_id, ip). `targets` — список
    dict/row с ключами 'server_id','ip'."""
    seen: set = set()
    out: list[dict] = []
    for t in targets:
        sid = t.get("server_id")
        ip = str(t.get("ip") or "").strip()
        key = (sid, ip)
        if ip and key not in seen:
            seen.add(key)
            out.append({"server_id": sid, "ip": ip, "is_master": sid is None})
    return out


# ───────────────────────── Async CRUD (тонкий слой над БД) ───────────────────
# Эндпоинты зовут эти функции; они — поверх чистых правил выше. Не покрыты CI-БД
# тестами (Postgres в CI не поднимается), но чистая логика покрыта отдельно.

async def list_domains(conn) -> list[dict]:
    """Все домены + их цели (ip/server_id) + привязанные plan_ids. Один проход."""
    rows = await conn.fetch("SELECT * FROM edge_domains ORDER BY purpose, name")
    out = []
    for r in rows:
        d = dict(r)
        tg = await conn.fetch(
            "SELECT id, server_id, ip FROM edge_domain_targets "
            "WHERE domain_id = $1 ORDER BY (server_id IS NULL), id",
            d["id"])
        d["targets"] = [dict(t) for t in tg]
        pl = await conn.fetch(
            "SELECT plan_id FROM edge_domain_plans WHERE domain_id = $1", d["id"])
        d["plan_ids"] = [int(p["plan_id"]) for p in pl]
        out.append(d)
    return out


async def get_domain(conn, domain_id: int) -> dict | None:
    r = await conn.fetchrow("SELECT * FROM edge_domains WHERE id = $1", int(domain_id))
    if not r:
        return None
    d = dict(r)
    tg = await conn.fetch(
        "SELECT id, server_id, ip FROM edge_domain_targets WHERE domain_id = $1 "
        "ORDER BY (server_id IS NULL), id", d["id"])
    d["targets"] = [dict(t) for t in tg]
    pl = await conn.fetch(
        "SELECT plan_id FROM edge_domain_plans WHERE domain_id = $1", d["id"])
    d["plan_ids"] = [int(p["plan_id"]) for p in pl]
    return d


async def sub_domains_for_plan(conn, plan_id) -> list[dict]:
    """Включённые sub-домены, доступные тарифу — ОДНИМ запросом (без N+1, под нагрузку):
    домен без пер-тарифных привязок доступен ВСЕМ; иначе — только если plan_id в его
    привязках. Для round-robin хоста /sub (`pick_sub_domain`). Возврат [{id, name}]
    по id."""
    rows = await conn.fetch(
        """
        SELECT d.id, d.name
        FROM edge_domains d
        WHERE d.purpose = 'sub' AND COALESCE(d.enabled, TRUE) = TRUE
          AND (NOT EXISTS (SELECT 1 FROM edge_domain_plans p WHERE p.domain_id = d.id)
               OR EXISTS (SELECT 1 FROM edge_domain_plans p
                          WHERE p.domain_id = d.id AND p.plan_id = $1))
        ORDER BY d.id
        """,
        int(plan_id))
    return [{"id": r["id"], "name": r["name"]} for r in rows]


async def lk_link_domains(conn) -> list[dict]:
    """Включённые домены с галкой serve_lk — для round-robin хоста ССЫЛКИ ЛК в боте
    (`pick_lk_domain`). Возврат [{id, name}] по id."""
    rows = await conn.fetch(
        "SELECT id, name FROM edge_domains "
        "WHERE COALESCE(serve_lk, FALSE) = TRUE AND COALESCE(enabled, TRUE) = TRUE "
        "ORDER BY id")
    return [{"id": r["id"], "name": r["name"]} for r in rows]


async def create_domain(conn, *, name: str, purpose: str, dns_provider: str,
                        proxied: bool = False, notes: str = "",
                        master_cert_dir: str = "", cname_target: str = "",
                        serve_lk: bool = False) -> int:
    """Создать домен. Валидацию (имя/purpose/provider) делает вызывающий через
    чистые функции ДО вызова (чтобы вернуть юзеру понятную ошибку)."""
    return await conn.fetchval(
        "INSERT INTO edge_domains (name, purpose, dns_provider, proxied, notes, "
        "master_cert_dir, cname_target, serve_lk) VALUES ($1,$2,$3,$4,$5,$6,$7,$8) "
        "RETURNING id",
        normalize_domain(name), purpose, dns_provider, bool(proxied),
        (notes or "").strip()[:255] or None,
        (master_cert_dir or "").strip()[:255] or None,
        normalize_domain(cname_target) or None, bool(serve_lk))


async def update_domain(conn, domain_id: int, *, purpose: str, dns_provider: str,
                        proxied: bool, enabled: bool, notes: str = "",
                        master_cert_dir: str = "", cname_target: str = "",
                        serve_lk: bool = False) -> None:
    await conn.execute(
        "UPDATE edge_domains SET purpose=$2, dns_provider=$3, proxied=$4, "
        "enabled=$5, notes=$6, master_cert_dir=$7, cname_target=$8, serve_lk=$9 "
        "WHERE id=$1",
        int(domain_id), purpose, dns_provider, bool(proxied), bool(enabled),
        (notes or "").strip()[:255] or None,
        (master_cert_dir or "").strip()[:255] or None,
        normalize_domain(cname_target) or None, bool(serve_lk))


async def set_master_cert_dir(conn, domain_id: int, path: str) -> None:
    """Проставить пер-домен путь каталога серта на мастере (после выпуска кнопкой)."""
    await conn.execute(
        "UPDATE edge_domains SET master_cert_dir = $2 WHERE id = $1",
        int(domain_id), (path or "").strip()[:255] or None)


async def delete_domain(conn, domain_id: int) -> None:
    await conn.execute("DELETE FROM edge_domains WHERE id = $1", int(domain_id))


async def add_target(conn, domain_id: int, *, ip: str, server_id=None) -> None:
    """Добавить целевой IP домену (идемпотентно по (domain_id, ip))."""
    await conn.execute(
        "INSERT INTO edge_domain_targets (domain_id, server_id, ip) "
        "VALUES ($1,$2,$3) ON CONFLICT (domain_id, ip) DO UPDATE SET server_id = $2",
        int(domain_id), (int(server_id) if server_id is not None else None),
        (ip or "").strip())


async def remove_target(conn, domain_id: int, ip: str) -> bool:
    """Снять целевой IP. Анти-локаут (`can_remove_target`): последнюю цель снять
    нельзя → возвращает False и НЕ трогает БД. True = снято (или цели и так не было)."""
    rows = await conn.fetch(
        "SELECT ip FROM edge_domain_targets WHERE domain_id = $1", int(domain_id))
    current = [r["ip"] for r in rows]
    if not can_remove_target(current, ip):
        return False
    await conn.execute(
        "DELETE FROM edge_domain_targets WHERE domain_id = $1 AND ip = $2",
        int(domain_id), (ip or "").strip())
    return True


async def set_plans(conn, domain_id: int, plan_ids) -> None:
    """Переустановить пер-тарифные галочки домена (REPLACE). Пусто → доступен всем."""
    await conn.execute(
        "DELETE FROM edge_domain_plans WHERE domain_id = $1", int(domain_id))
    for pid in {int(p) for p in (plan_ids or [])}:
        await conn.execute(
            "INSERT INTO edge_domain_plans (domain_id, plan_id) VALUES ($1,$2) "
            "ON CONFLICT DO NOTHING", int(domain_id), pid)
