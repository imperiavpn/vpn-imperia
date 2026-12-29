"""Shared policy for node deployment. The UI text is never run as shell."""
import ipaddress
import json
import os
import re
import secrets
from core import services, owner
from stores.install_diagnostics import PHASES

EVENTS = {"start":"Начата установка", "ssh":"SSH настроен", "dns":"DNS настроен",
          "ufw":"UFW настроен", "ssl":"Сертификат выпущен", "nginx":"nginx запущен",
          "panel":"Панель установлена", "proxy":"3proxy запущен", "templates":"Шаблоны применены",
          "enroll":"Нода зарегистрирована", "done":"Установка завершена", "error":"Ошибка установки"}

SERVER_HEALTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS node_card_health (
 server_id integer PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
 failed boolean NOT NULL, checked_at timestamptz NOT NULL
);
"""


async def record_checks(conn, started, results):
    # Slow background checks must not overwrite a newer manual test.
    await conn.executemany("""INSERT INTO node_card_health(server_id, failed, checked_at)
        SELECT id, $2, $3 FROM servers WHERE id=$1
        ON CONFLICT(server_id) DO UPDATE SET failed=excluded.failed, checked_at=excluded.checked_at
        WHERE node_card_health.checked_at <= excluded.checked_at""",
        [(row["id"], not row["ok"], started) for row in results])


async def install_servers(conn, *, for_bek=False):
    """Single menu snapshot. Expose a backend IP only for the EXIT picker."""
    query="""SELECT s.id, s.name, s.display_name, s.client_host, s.host,
            s.is_active, COALESCE(h.failed,false) AS failed"""
    if for_bek:
        query+=", NULLIF(trim(s.bek_host),'') AS bek_host"
    query+=" FROM servers s LEFT JOIN node_card_health h ON h.server_id=s.id"
    if for_bek:
        query+=""" WHERE NOT coalesce(s.is_origin,false)
          ORDER BY CASE WHEN COALESCE(h.failed,false) OR NOT s.is_active THEN 0
                        WHEN NULLIF(trim(s.bek_host),'') IS NULL THEN 1 ELSE 2 END,s.id"""
    else:
        query+=" ORDER BY (COALESCE(h.failed,false) OR NOT s.is_active) DESC, s.id"
    rows=await conn.fetch(query)

    def label(value):
        return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069|]", " ", value or "").strip()

    def endpoint(row):
        domain = (row["client_host"] or "").strip()
        if domain and len(domain) <= 253 and all(re.fullmatch(
                r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part) for part in domain.split(".")):
            return domain
        try:
            return str(ipaddress.ip_address(row["host"]))
        except ValueError:
            return ""

    cards=[]
    for r in rows:
        card=dict(id=r["id"],name=label(r["name"]),display_name=label(r["display_name"]),
                  address=endpoint(r),active=r["is_active"],error=r["failed"])
        if for_bek:
            try:
                card["bek"]=str(ipaddress.ip_address(r["bek_host"])) if r["bek_host"] else ""
            except ValueError:
                card["bek"]="привязан"
        cards.append(card)
    return {"servers":cards}


JOURNAL_SCHEMA = """
ALTER TABLE node_install ADD COLUMN IF NOT EXISTS journal_cleared boolean NOT NULL DEFAULT false;
ALTER TABLE node_install_stage ADD COLUMN IF NOT EXISTS recovered boolean NOT NULL DEFAULT false;
ALTER TABLE node_install_stage ADD COLUMN IF NOT EXISTS level text NOT NULL DEFAULT 'info';
ALTER TABLE node_install_stage ADD COLUMN IF NOT EXISTS details text NOT NULL DEFAULT '';
-- Evidence from pre-journal installs can confirm a stage without its exact timestamp.
ALTER TABLE node_install_stage ALTER COLUMN received_at DROP NOT NULL;
CREATE INDEX IF NOT EXISTS node_install_journal_idx ON node_install(id DESC)
 WHERE session_hash IS NOT NULL AND NOT journal_cleared;
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS node_preset (
 id int primary key check(id=1), settings jsonb not null, revision bigint not null default 1
);
CREATE TABLE IF NOT EXISTS node_install (
 id bigserial primary key, token_hash text not null, code_hash text unique,
 expires timestamptz not null, session_hash text unique, ip inet, settings jsonb,
 proxy_used boolean not null default false, events text[] not null default '{}',
 finished boolean not null default false, created timestamptz default now()
);
CREATE TABLE IF NOT EXISTS node_install_stage (
 install_id bigint NOT NULL REFERENCES node_install(id) ON DELETE CASCADE,
 stage text NOT NULL, role text, received_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(install_id,stage)
);
CREATE TABLE IF NOT EXISTS node_dns (
 install_id bigint primary key references node_install(id), fqdn text unique not null,
 zone_id text not null, flag_id bigint not null, record_id text, state text not null default 'pending'
);
""" + JOURNAL_SCHEMA
COMMON = """default deny incoming
default allow outgoing
default deny routed
limit {SSH_PORT}/tcp
allow 80/tcp
allow 443/tcp"""
PANEL = "\nallow 2083/tcp\nallow 2096/tcp"
SUBSCRIPTION = dict(
    subEnable=True, subJsonEnable=True, subEncrypt=True, subPort=2096, subUpdates=12,
    subDomain="", subClashEnable=False, subHwidRejectWithConfig=False,
    subHwidManualImportOnPage=False, subJsonAlwaysArray=False, subRateLimitEnable=False,
    subRateLimit=60, subJsonRoutingRules="", subJsonDns="", subTitle="", subSupportUrl="", subAnnounce="",
)
DEFAULT = dict(**SUBSCRIPTION, ssh=2922, keys=True, email="", extra=[], proxy=False, telegram=False, telegram_direct=False,
               cloudflare=False, zones=[], hopping=False,
               exit=COMMON + "\nallow 443/udp\nallow 1443/udp\nallow 8443/tcp\nallow 2053/tcp" + PANEL,
               bridge=COMMON + PANEL)


def address(raw):
    try:
        addr = ipaddress.IPv4Address(str(raw))
        if addr.is_global and not addr.is_multicast:
            return str(addr)
    except ValueError:
        pass
    raise ValueError("Нужен публичный IPv4.")


def rules(text, port):
    if not isinstance(text, str) or len(text) > 4096:
        raise ValueError("Проверьте размер списка UFW.")
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    fixed = COMMON.splitlines()
    if lines[:4] != fixed[:4] or not set(fixed).issubset(lines):
        raise ValueError("Сохраните три политики, правило SSH в начале списка и доступ к 80/443 TCP.")
    for line in lines[4:]:
        match = re.fullmatch(r"(allow|limit|deny) ([1-9]\d{0,4})(?::([1-9]\d{0,4}))?/(tcp|udp)", line, re.ASCII)
        if not match:
            raise ValueError("UFW — используйте allow, limit или deny и порт, например allow 8443/tcp.")
        action, lo, hi, proto = match.groups()
        start, end = int(lo), int(hi or lo)
        if start > end or end > 65535 or (action == "limit" and hi):
            raise ValueError("Проверьте диапазон портов UFW.")
        if proto == "tcp" and (start <= port <= end or start <= 8888 <= end or
                               action == "deny" and any(start <= n <= end for n in (80, 443))):
            raise ValueError("Конфликт с SSH, 3proxy или HTTP/HTTPS.")
    return [s.replace("{SSH_PORT}", str(port)).split() for s in lines]


def validate_subscription(p):
    from urllib.parse import urlsplit
    if not 1 <= p["subPort"] <= 65535 or p["subPort"] in (80,443,8888,p["ssh"]):
        raise ValueError("Проверьте порт подписки и его конфликт с SSH, nginx или 3proxy.")
    if not 1 <= p["subUpdates"] <= 525600 or not 1 <= p["subRateLimit"] <= 1000:
        raise ValueError("Проверьте интервал обновления и лимит запросов в минуту (1–1000).")
    domain = p["subDomain"]
    if domain and (len(domain)>253 or not all(re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in domain.split("."))):
        raise ValueError("Домен подписки укажите без схемы, порта и пути.")
    for key, limit in (("subTitle",256), ("subSupportUrl",1024), ("subAnnounce",2048)):
        if len(p[key])>limit or re.search(r"[\x00-\x1f\x7f]",p[key]):
            raise ValueError("Проверьте длину и переносы строк в описании подписки.")
    if p["subSupportUrl"]:
        try:
            url = urlsplit(p["subSupportUrl"])
            if url.scheme not in ("http","https") or not url.hostname or url.username is not None or url.port == 0:
                raise ValueError
        except ValueError:
            raise ValueError("Нужен HTTP(S) URL поддержки без реквизитов.") from None
    for field, label in (("subJsonRoutingRules","Профиль маршрутизации"), ("subJsonDns","DNS-серверы")):
        if p[field]:
            try:
                if len(p[field].encode()) > 16384:
                    raise ValueError
                parsed = json.loads(p[field])
                if not isinstance(parsed, (dict,list)):
                    raise ValueError
                p[field] = json.dumps(parsed,ensure_ascii=False,allow_nan=False,separators=(",",":"))
                p[field].encode()
            except (ValueError,RecursionError):
                raise ValueError(label + " — нужен объект или массив JSON до 16 КБ.") from None


def validate(p):
    if not isinstance(p, dict) or set(p) != set(DEFAULT) or any(type(p[k]) != type(v) for k,v in DEFAULT.items()):
        raise ValueError("Некорректный формат пресета.")
    if not 1 <= p["ssh"] <= 65535 or p["ssh"] == 8888:
        raise ValueError("Проверьте порт SSH.")
    validate_subscription(p)
    for key in ("exit", "bridge"):
        rules(p[key], p["ssh"])
    if p["hopping"] and "allow 443/udp" not in p["exit"].splitlines():
        raise ValueError("Для Port Hopping нужен allow 443/udp.")
    if p["email"]:
        services.email(p["email"])
    if len(p["extra"]) > 64 or len(p["zones"]) > 100:
        raise ValueError("Слишком много адресов или зон.")
    p["extra"] = list(dict.fromkeys(address(x) for x in p["extra"]))
    if any(not isinstance(z,str) or not re.fullmatch(r"[a-z0-9.-]{3,242}",z) for z in p["zones"]):
        raise ValueError("Недопустимое имя зоны.")
    if p["cloudflare"] and not p["zones"]:
        raise ValueError("Разрешите хотя бы одну зону.")
    return p


def enabled():
    with owner.db() as c:
        return {r["kind"]: json.loads(r["data"])["values"]
                for r in c.execute("SELECT kind,data FROM integrations WHERE enabled AND kind IN "
                                   "('install-proxy','install-log','cloudflare')")}


def master():
    return address(os.environ.get("IMPERIA_MASTER_IP"))


async def get(conn):
    value = await conn.fetchval("SELECT settings::text FROM node_preset WHERE id=1")
    return {**DEFAULT, **(json.loads(value) if value else {})}


async def password_grant(conn, token, password_hash, ip):
    """Short-lived one-use proof from token-auth, bound to password revision and IP."""
    proof = secrets.token_urlsafe(32)
    await conn.execute("""INSERT INTO node_install(token_hash,code_hash,ip,expires)
        VALUES($1,$2,$3,now()+interval '15 minutes')""",
        owner.digest(token), owner.digest("install:" + password_hash + ":" + proof), address(ip))
    return proof


def snapshot(p, active):
    data = validate(p.copy())
    data["master"] = master()
    for field, kind in (("telegram","install-log"),("proxy","install-proxy"),("cloudflare","cloudflare")):
        data[field] = bool(data[field] and kind in active)
    if not data["cloudflare"]:
        data["zones"] = []
    data["login"] = active["install-proxy"]["PROXY_LOGIN"] if data["proxy"] else ""
    for role in ("exit", "bridge"):
        data[role] = rules(data[role], data["ssh"])
    return data


JOURNAL_SIZES = (20, 30, 50)


async def journal(conn, page=1, size=20):
    if type(page) is not int or page < 1 or type(size) is not int or size not in JOURNAL_SIZES:
        raise ValueError("Проверьте номер страницы и количество записей.")
    # Count and page within one snapshot. Apply LIMIT to installs, never to joined stages.
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        total = await conn.fetchval("""SELECT count(*) FROM node_install
            WHERE session_hash IS NOT NULL AND NOT journal_cleared""")
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages)
        rows = await conn.fetch("""
            WITH recent AS (
                SELECT id,host(ip) AS ip,created,finished,expires<=now() AS expired,events
                FROM node_install WHERE session_hash IS NOT NULL AND NOT journal_cleared
                ORDER BY id DESC LIMIT $1 OFFSET $2
            )
            SELECT i.*,d.fqdn,e.stage,e.role,e.received_at,e.recovered,e.level,e.details
            FROM recent i LEFT JOIN node_dns d ON d.install_id=i.id
            LEFT JOIN node_install_stage e ON e.install_id=i.id
            ORDER BY i.id DESC,e.received_at""", size, (page-1)*size)
    groups = {}
    for r in rows:
        key = r["id"]
        if key not in groups:
            groups[key] = dict(id=key, ip=r["ip"], domain=r["fqdn"], finished=r["finished"],
                               expired=r["expired"], created=r["created"].isoformat(), role=None,
                               stages={}, legacy=r["events"])
        item = groups[key]
        code = r["stage"] or ""
        phase = code.split(":")[1] if code.startswith("diag:") else None
        if code in EVENTS or phase in PHASES:
            item["stages"][code] = dict(label=PHASES[phase][0] if phase else EVENTS[code],
                level="error" if code == "error" else r["level"], details=r["details"] or EVENTS.get(code, ""),
                time=r["received_at"].isoformat() if r["received_at"] else None, recovered=r["recovered"])
            item["role"] = r["role"] or item["role"]
    for item in groups.values():
        stages = item["stages"]
        for code in ["start", *item.pop("legacy"), *(["done"] if item["finished"] else [])]:
            if code in EVENTS and code not in stages:
                stages[code] = dict(label=EVENTS[code], time=None, recovered=True,
                                    level="error" if code=="error" else "info", details=EVENTS[code])
        if not any(k.startswith("diag:") for k in stages) and any(not e["time"] for e in stages.values()):
            item["stages"] = [stages[k] for k in EVENTS if k in stages]
        else:
            # Preserve repeated diagnostics in receipt order even if start/done were recovered.
            item["stages"] = [stages["start"], *(v for k,v in stages.items() if k not in ("start","done"))]
            if "done" in stages:
                item["stages"].append(stages["done"])
        item["warnings"] = sum(s["level"]=="warning" for s in item["stages"])
        item["errors"] = sum(s["level"]=="error" for s in item["stages"])
        if item["errors"]:
            item["status"] = "error"
        elif item["finished"]:
            item["status"] = "warning" if item["warnings"] else "done"
        else:
            item["status"] = "expired" if item["expired"] else "running"
    return dict(installs=list(groups.values()), total=total, page=page, pages=pages, size=size)


async def clear_journal(conn, data):
    scope = data.get("scope")
    if data.get("confirm") is not True:
        raise ValueError("Подтвердите удаление записей журнала.")
    args = [list(EVENTS)]
    if scope == "one":
        key = data.get("id")
        if type(key) is not int or not 1 <= key < 2**63:
            raise ValueError("Некорректный номер установки.")
        condition = "id=$2"
        args.append(key)
    elif scope == "older":
        days = data.get("days")
        if type(days) is not int or not 1 <= days <= 36500:
            raise ValueError("Укажите целое число дней от 1 до 36500.")
        condition = "created < now() - $2::integer * interval '24 hours'"
        args.append(days)
    elif scope == "all":
        condition = "TRUE"
    else:
        raise ValueError("Неизвестный режим очистки журнала.")

    # Keep session state, token delivery guards and DNS foreign keys intact. Remove
    # actual journal details and prevent old sessions from resurfacing via fallback.
    count = await conn.fetchval(f"""
        WITH cleared AS (
            UPDATE node_install SET journal_cleared=true,
              events=ARRAY(SELECT e FROM unnest(events) AS e WHERE NOT (e=ANY($1::text[])))
            WHERE session_hash IS NOT NULL AND NOT journal_cleared
              AND (finished OR expires<=now()) AND {condition}
            RETURNING id
        ), removed AS (
            DELETE FROM node_install_stage s USING cleared c WHERE s.install_id=c.id
        ) SELECT count(*) FROM cleared
        """, *args)
    if scope == "one" and not count:
        raise ValueError("Запись уже удалена или установка ещё активна.")
    return count
