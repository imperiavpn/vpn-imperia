"""Оркестратор провижена нод (M4, слой 3) — план-функции + исполнение по SSH.

Чистые (тест = бой): `_vision_inbound_spec`, `make_exit_plan`, `_public_ipv4s`,
`clone_*` — вся логика «что сделать» без сети/БД, покрыта тестами (CI без БД).
Исполнение (`make_exit`/`link_origin`) грузит серверы из БД (`server_store`),
автодетектит IP origin-нод и гоняет шаги через forced-command обёртку
(`core.node_ssh` → `node-agent.sh`).

M3: `make_exit(server_id)` — сокеты → DNAT от всех origin-IP → Vision-инбаунд
`:10443` (общий UUID). Топология: exit держит один Vision-инбаунд, принимающий
DNAT от IP всех origin-мостов; клиентский UUID общий на все ноды (безопасно —
`:10443` открыт только трафику от origin-IP через DNAT `-s`).

M4-rework: **клонирование живого рабочего конфига** вместо хардкода формата.
Форк 3x-ui юзера использует нестандартный формат (плоский vless-outbound, firefox,
форк-поля testseed/finalmask/xhttp-padding, from-cdn на unix-сокете). Чтобы не
дрейфовать от версии форка, оркестратор читает ЭТАЛОН с ноды (`dump-config`) и
клонирует его по-exit, переопределяя ТОЛЬКО идентити-поля (`clone_*`); все
форк-специфичные поля переносятся дословно. Нет эталона → фолбэк на генераторы
(`_from_cdn_inbound_spec`/`_vision_outbound_spec`/`_vision_inbound_spec`), которые
тоже приведены к формату форка. Оговорка: from-cdn инбаунд ОБЯЗАН попасть в БД
панели (`db_insert_inbound`), иначе `/sub` (`get_client_links_grouped`, panel API)
его не увидит и биллинг не привяжет device-клиентов через API.

Всё за флагом `NODE_SSH_ENABLED` (см. node_ssh); без него `run()` вернёт ошибку,
ничего не тронув.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import ipaddress
import json
import logging
import time
import socket
from dataclasses import dataclass, field

from core import config, db, node_ssh
from stores import bypass, server_store, node_tokens

log = logging.getLogger(__name__)


@dataclass
class Step:
    """Один шаг провижена: глагол node-agent.sh + позиционные аргументы."""
    verb: str
    args: list[str] = field(default_factory=list)


@dataclass
class RemoteStep:
    """Шаг мульти-нодового провижена (link_origin): на КАКОЙ ноде что запустить.
    target — роль для читаемости лога ('exit'|'origin'); server_id — куда идёт SSH."""
    target: str
    server_id: int
    verb: str
    args: list[str] = field(default_factory=list)


def _as_obj(v) -> dict:
    """Поле эталона (settings/stream_settings/…) → dict. В dump-config TEXT-колонки
    приходят JSON-СТРОКАМИ (так их хранит панель) — парсим; уже dict → как есть;
    мусор → {}. Терпимо к обоим бэкендам (sqlite/postgres) и версиям форка."""
    if isinstance(v, str):
        try:
            out = json.loads(v)
        except (ValueError, TypeError):
            return {}
        return out if isinstance(out, dict) else {}
    return v if isinstance(v, dict) else {}


def _spec_b64(spec: dict) -> str:
    """Спеку инбаунда → base64(compact JSON) для одной SSH-строки (SSH_ORIGINAL_COMMAND)."""
    return base64.b64encode(json.dumps(spec, separators=(",", ":")).encode()).decode()


def valid_ipv4(s: str) -> bool:
    """Строгая проверка IPv4 (ровно 4 октета 0..255). Чистая (тест=бой) — гейт
    set_node_ingress_ip/set_node_egress_ip до SSH (node-agent is_ipv4 валидирует ещё раз)."""
    parts = (s or "").strip().split(".")
    if len(parts) != 4:
        return False
    for p in parts:
        if not p.isdigit() or len(p) > 3 or not (0 <= int(p) <= 255):
            return False
    return True


def _exit_domain(exit_server: dict) -> str:
    """Домен exit-ноды для serverName Vision (совпадает с cert на ноде). Приоритет —
    `client_host` (поле «Домен» в карточке); пусто → фолбэк на `host` (там IP, он для
    API «быстрее», но у большинства нод домен задан отдельно — подтв. юзером)."""
    return (exit_server.get("client_host") or exit_server.get("host") or "").strip()


# ══════════════════════════════════════════════════════════════════════════════
# Клон-функции (M4-rework, тест = бой): эталон из dump-config → спека по-exit.
# Переопределяем ТОЛЬКО идентити-поля; форк-специфику (плоский outbound, firefox,
# testseed/finalmask, xPaddingBytes/scMaxBufferedPosts) переносим дословно deepcopy.
# ══════════════════════════════════════════════════════════════════════════════
def clone_from_cdn_inbound(tmpl: dict, exit_id: int, name: str, *, port: int,
                           listen: str, path: str) -> dict:
    """Клон from-cdn инбаунда origin для КОНКРЕТНОГО exit из живого эталона.
    Override: remark «<name> | #<exit_id>» (join-ключ /sub), port, listen (сокет),
    tag `in-<port>-tcp` (формат форка — routing ссылается на него), xhttp path.
    `settings.clients=[]` — device-клиентов вешает биллинг через 3x-ui API (эталонные
    клиенты уже стрипнуты в dump-config). Padding/mode/obfs — из эталона."""
    eid = int(exit_id)
    port = int(port)
    settings = copy.deepcopy(_as_obj(tmpl.get("settings")))
    settings["clients"] = []
    settings.setdefault("decryption", "none")
    stream = copy.deepcopy(_as_obj(tmpl.get("stream_settings")))
    stream.setdefault("network", "xhttp")
    xh = stream.setdefault("xhttpSettings", {})
    xh["path"] = path
    spec = {
        "port": port,
        "listen": listen,
        "protocol": tmpl.get("protocol") or "vless",
        "remark": f"{name} | #{eid}",
        "tag": f"in-{port}-tcp",
        "settings": settings,
        "stream_settings": stream,
    }
    for k in ("sniffing", "allocate"):
        v = _as_obj(tmpl.get(k))
        if v:
            spec[k] = v
    return spec


def clone_vision_inbound(tmpl: dict, uuid: str, domain: str, *, port: int = 10443,
                         remark: str = "from-origin-vision",
                         email: str = "bridge-vision") -> dict:
    """Клон Vision-инбаунда exit'а из живого эталона (make_exit). Override:
    serverName=domain, port, tag, listen="" (0.0.0.0 — принимает DNAT на :port;
    конкретный bind-IP эталона на новой ноде не существует). Cert-пути/alpn/sniffing
    — из эталона. `settings.clients=[]`: bridge-клиента (общий UUID, flow=vision)
    вешает `make_exit` ЧЕРЕЗ 3x-ui API (`add_bridge_client`) — так он попадает и в
    реестр панели (client_traffics), а не только в settings (как было бы при SQL).
    `uuid`/`email` в сигнатуре — для совместимости вызова, в спеку не пишутся."""
    port = int(port)
    settings = copy.deepcopy(_as_obj(tmpl.get("settings")))
    settings["clients"] = []            # bridge-клиента вешает make_exit через API
    settings.setdefault("decryption", "none")
    stream = copy.deepcopy(_as_obj(tmpl.get("stream_settings")))
    stream.setdefault("network", "tcp")
    stream.setdefault("security", "tls")
    tls = stream.setdefault("tlsSettings", {})
    tls["serverName"] = domain
    spec = {
        "port": port,
        "listen": "",
        "protocol": tmpl.get("protocol") or "vless",
        "remark": remark,
        "tag": f"inbound-{port}",
        "settings": settings,
        "stream_settings": stream,
    }
    for k in ("sniffing", "allocate"):
        v = _as_obj(tmpl.get(k))
        if v:
            spec[k] = v
    return spec


def clone_to_exit_outbound(tmpl: dict, exit_domain: str, exit_id: int,
                           uuid: str) -> dict:
    """Клон Vision-outbound to-exit-<id> origin из живого эталона (xrayTemplateConfig).
    Override: address/serverName=домен exit'а, id=bridge-UUID, tag=to-exit-<id>.
    Плоский формат форка (`settings.{address,id}`) + фолбэк на mainline `vnext` если
    форк сменится. testseed/finalmask/fingerprint — из эталона (deepcopy)."""
    eid = int(exit_id)
    ob = copy.deepcopy(tmpl if isinstance(tmpl, dict) else {})
    ob["tag"] = f"to-exit-{eid}"
    ob.setdefault("protocol", "vless")
    st = ob.setdefault("settings", {})
    if isinstance(st.get("vnext"), list) and st["vnext"]:
        v0 = st["vnext"][0] if isinstance(st["vnext"][0], dict) else {}
        v0["address"] = exit_domain
        v0.setdefault("port", 443)
        users = v0.get("users") if isinstance(v0.get("users"), list) and v0.get("users") else [{}]
        u0 = users[0] if isinstance(users[0], dict) else {}
        u0["id"] = uuid
        u0.setdefault("flow", "xtls-rprx-vision")
        u0.setdefault("encryption", "none")
        v0["users"] = [u0]
        st["vnext"][0] = v0
    else:
        st["address"] = exit_domain
        st["id"] = uuid
        st.setdefault("port", 443)
        st.setdefault("flow", "xtls-rprx-vision")
        st.setdefault("encryption", "none")
    ss = ob.setdefault("streamSettings", {})
    ss.setdefault("network", "tcp")
    ss.setdefault("security", "tls")
    tls = ss.setdefault("tlsSettings", {})
    tls["serverName"] = exit_domain
    return ob


# ══════════════════════════════════════════════════════════════════════════════
# Фолбэк-генераторы (когда эталона на ноде ещё нет — первый exit/origin). Приведены
# к формату форка юзера, чтобы и фолбэк был валиден: from-cdn на сокете без
# bridge-клиента + форк-поля xhttp; to-exit ПЛОСКИЙ + firefox.
# ══════════════════════════════════════════════════════════════════════════════
def _vision_inbound_spec(uuid: str, domain: str, *, port: int = 10443,
                         remark: str = "from-origin-vision",
                         email: str = "bridge-vision") -> dict:
    """Фолбэк-спека Vision-инбаунда (VLESS+TCP+TLS). listen="" (0.0.0.0) — принимает
    DNAT на :10443 в обход nginx. Cert — стандартные пути ноды appaz. tag=inbound-
    <port>. `clients=[]`: bridge-клиента (общий UUID, flow=vision) вешает `make_exit`
    через 3x-ui API (`add_bridge_client`) — попадает и в реестр панели, а не только в
    settings. `uuid`/`email` в сигнатуре — для совместимости, в спеку не пишутся."""
    return {
        "port": int(port),
        "listen": "",
        "protocol": "vless",
        "remark": remark,
        "tag": f"inbound-{int(port)}",
        "settings": {
            "clients": [],              # bridge-клиента вешает make_exit через API
            "decryption": "none",
            "fallbacks": [],
        },
        "stream_settings": {
            "network": "tcp",
            "security": "tls",
            "tlsSettings": {
                "serverName": domain,
                "alpn": ["h2", "http/1.1"],
                "certificates": [{
                    "certificateFile": "/etc/ssl/private/cert.crt",
                    "keyFile": "/etc/ssl/private/private.key",
                }],
            },
        },
        "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic", "fakedns"]},
        "allocate": {"strategy": "always", "refresh": 5, "concurrency": 3},
    }


def node_stream_for_path(node_stream: dict, path: str) -> dict:
    """stream_settings origin-инбаунда из нода-части CDN-шаблона для КОНКРЕТНОГО exit
    (Фаза 2 sync): deep-copy шаблона + подстановка `xhttpSettings.path` — ЕДИНСТВЕННОЕ
    уникальное внутри stream_settings (port/listen/remark/tag — отдельные колонки,
    синк их не трогает, UPDATE-им только колонку stream_settings). node-agent
    (`sync-from-cdn`) делает ровно то же в jq — чистая функция = боевой инвариант."""
    ss = copy.deepcopy(node_stream or {})
    ss.setdefault("network", "xhttp")
    xh = ss.setdefault("xhttpSettings", {})
    if path:
        xh["path"] = path
    return ss


def _from_cdn_inbound_spec(exit_id: int, name: str, *, port: int, listen: str,
                           path: str, padding: dict) -> dict:
    """Фолбэк-спека from-cdn инбаунда (формат форка). remark «<name> | #<exit_id>»
    (join-ключ /sub). listen — unix-сокет (`/run/xray/from-cdn-<id>.sock,0666`), tag
    `in-<port>-tcp`. Клиентов НЕТ (device вешает биллинг через API). Форк-поля xhttp
    (xPaddingBytes/scMaxBufferedPosts/host) как у рабочего моста."""
    eid = int(exit_id)
    port = int(port)
    return {
        "port": port,
        "listen": listen,
        "protocol": "vless",
        "remark": f"{name} | #{eid}",
        "tag": f"in-{port}-tcp",
        "settings": {"clients": [], "decryption": "none", "encryption": "none"},
        "stream_settings": {
            "network": "xhttp",
            "security": "none",
            "xhttpSettings": {
                "mode": "packet-up",
                "path": path,
                "host": "",
                "xPaddingBytes": "100-1000",
                "xPaddingObfsMode": True,
                "xPaddingKey": padding.get("padding_key", "dc"),
                "xPaddingHeader": "X-Cache",
                "xPaddingPlacement": "queryInHeader",
                "xPaddingMethod": "tokenish",
                "scMaxBufferedPosts": 30,
            },
        },
        "sniffing": {"enabled": False},
    }


def _vision_outbound_spec(uuid: str, exit_domain: str, exit_id: int) -> dict:
    """Фолбэк-спека Vision-outbound to-exit-<id> (ПЛОСКИЙ формат форка + firefox).
    Для xrayTemplateConfig. Тот же UUID, что в Vision-инбаунде exit'а (bridge-UUID)."""
    return {
        "tag": f"to-exit-{int(exit_id)}",
        "protocol": "vless",
        "settings": {
            "address": exit_domain,
            "port": 443,
            "id": uuid,
            "flow": "xtls-rprx-vision",
            "encryption": "none",
        },
        "streamSettings": {
            "network": "tcp",
            "security": "tls",
            "tlsSettings": {"serverName": exit_domain, "alpn": ["h2", "http/1.1"],
                            "fingerprint": "firefox"},
        },
    }


def _routing_rule(inbound_tag: str, exit_id: int) -> dict:
    """routing-правило <inbound_tag> → to-exit-<id> (field-matcher по inboundTag).
    inbound_tag — РЕАЛЬНЫЙ тег from-cdn инбаунда (`in-<port>-tcp`)."""
    return {"type": "field", "inboundTag": [inbound_tag],
            "outboundTag": f"to-exit-{int(exit_id)}"}


# ── lifeline (пулы v2): выделенный WS TG-only инбаунд для paused/expired ──────
# Клиентский TG-only routing (build_connection_profile telegram_only=True) — лишь
# UX; реальная защита от абуза = серверный whitelist-routing на ноде: «выпускаем
# наружу только Telegram + платёжки + домен сайта, ВСЁ остальное с lifeline-
# инбаунда → block». WS за nginx на :443 (TLS у nginx) — отдельный порт наружу НЕ
# открываем. Домены/IP whitelist — config.lifeline_allow_domains/ips (без хардкода).


def _lifeline_inbound_spec(*, port: int, path: str, socket: str = "",
                           remark: str = "lifeline") -> dict:
    """Спека ВЫДЕЛЕННОГО lifeline-инбаунда (VLESS+WS, security=none — TLS терминирует
    nginx на :443, как обычные ws-каналы ноды; отдельный порт наружу НЕ открываем).
    listen — unix-сокет (`/run/xray/lifeline.sock,0666`), nginx проксирует <path> →
    сокет; пусто → 127.0.0.1 (легаси-фолбэк на TCP-порт). Выделенный (свой tag) — чтобы
    серверный block-routing по его inboundTag не задел обычных клиентов ноды.
    `clients=[]`: общий LIFELINE_UUID вешает `make_lifeline` через 3x-ui API
    (`add_bridge_client`, как make_exit) — так клиент попадает и в `settings.clients`,
    и в реестр `client_traffics` (панель им управляет). remark несёт маркер lifeline —
    по нему инбаунд исключается из ОБЫЧНЫХ device-подписок, отдаётся только через
    lifeline-пул под LIFELINE_UUID. Клиент подключается к https://<домен>:443<path>."""
    p = int(port)
    listen = f"{socket},0666" if socket else "127.0.0.1"
    return {
        "port": p,
        "listen": listen,
        "protocol": "vless",
        "remark": remark,
        "tag": f"in-{p}-ws",
        "settings": {"clients": [], "decryption": "none"},
        "stream_settings": {
            "network": "ws",
            "security": "none",
            "wsSettings": {"path": path, "headers": {}},
        },
        "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
    }


def _lifeline_service_outbounds() -> list[dict]:
    """direct(freedom) + block(blackhole) — гарантируем наличие в xray-шаблоне ноды
    (node-agent добавит недостающие по tag). direct — выход наружу (нода = exit),
    block — режет всё, что НЕ в whitelist, с lifeline-инбаунда."""
    return [
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "block", "protocol": "blackhole"},
    ]


def _lifeline_routing_rules(inbound_tag: str, *, allow_domains, allow_ips=None) -> list[dict]:
    """Серверный whitelist-routing lifeline-инбаунда: пропускаем наружу ТОЛЬКО
    домены/IP из whitelist (Telegram + платёжки + домен сайта) → direct, ВСЁ
    остальное → block. ВСЕ правила scoped по `inboundTag` — чтобы не задеть другие
    инбаунды ноды (иначе catch-all block уронил бы весь трафик). Порядок: whitelist
    РАНЬШЕ catch-all block (xray = первое совпадение). allow_domains — xray domain-
    выражения (geosite:telegram, platega.io, sihavpn.site…); allow_ips — ip-
    выражения (geoip:telegram). Приходят из config.lifeline_allow_domains/ips."""
    t = str(inbound_tag)
    doms = [d for d in (allow_domains or []) if d]
    ips = [p for p in (allow_ips or []) if p]
    rules: list[dict] = []
    if doms:
        rules.append({"type": "field", "inboundTag": [t], "domain": doms, "outboundTag": "direct"})
    if ips:
        rules.append({"type": "field", "inboundTag": [t], "ip": ips, "outboundTag": "direct"})
    rules.append({"type": "field", "inboundTag": [t], "outboundTag": "block"})
    return rules


def make_exit_plan(exit_server: dict, origin_ips, *, bridge_uuid: str,
                   vision_port: int = 10443, remark: str = "from-origin-vision",
                   template: dict | None = None) -> list[Step]:
    """Чистый план «сделать exit»: relay-add-origin на каждый origin-IP → Vision-
    инбаунд. Порядок важен (relay до инбаунда — чтобы DNAT уже принимал). `template`
    (эталон Vision с рабочего exit'а) → клон; нет → генератор. Тестируемо без сети.
    migrate-sockets тут НЕ нужен: Vision-инбаунд :10443 — сырой TCP за DNAT, nginx/
    сокеты не задействованы; перевод каналов ноды на сокеты — отдельная кнопка (иначе
    делали бы лишний disruptive рестарт xray на боевой ноде с клиентами)."""
    steps: list[Step] = []
    for ip in origin_ips or []:
        steps.append(Step("relay-add-origin", [str(ip)]))
    domain = _exit_domain(exit_server)
    if template:
        spec = clone_vision_inbound(template, bridge_uuid, domain,
                                    port=vision_port, remark=remark)
    else:
        spec = _vision_inbound_spec(bridge_uuid, domain, port=vision_port, remark=remark)
    steps.append(Step("create-inbound", [_spec_b64(spec)]))
    return steps


def make_lifeline_plan(server: dict, *, allow_domains, allow_ips, port: int,
                       socket: str, path: str, remark: str = "lifeline",
                       client_uuid: str = "", email: str = "lifeline") -> list[Step]:
    """Чистый план «сделать lifeline»: ОДИН глагол make-lifeline со спекой
    {inbound (VLESS+WS на unix-сокете, clients=[]), outbounds (direct+block),
    routing (whitelist, scoped по inboundTag), path, socket, lifeline_uuid,
    lifeline_email}. Общий LIFELINE_UUID вешает make_lifeline через 3x-ui API
    (`add_bridge_client`, как make_exit) — так клиент попадает и в settings.clients, и
    в реестр client_traffics. `lifeline_uuid`/`lifeline_email` в спеке — НЕ для записи
    клиента (инбаунд остаётся clients=[]), а чтобы node-agent мог САМО-ПОЧИСТИТЬ наш
    lifeline с ЧУЖИХ инбаундов перед API-add (иначе «email already in use»). Тестируемо."""
    inbound = _lifeline_inbound_spec(port=int(port), path=path, socket=socket, remark=remark)
    tag = inbound["tag"]
    spec = {
        "inbound": inbound,
        "outbounds": _lifeline_service_outbounds(),
        "routing": _lifeline_routing_rules(tag, allow_domains=allow_domains, allow_ips=allow_ips),
        "path": path,
        "socket": socket,
        "lifeline_uuid": str(client_uuid or ""),
        "lifeline_email": str(email or "lifeline"),
    }
    return [Step("make-lifeline", [_spec_b64(spec)])]


def _public_ipv4s(raw: str) -> list[str]:
    """Из строки `hostname -I` (или host) выбрать публичные IPv4 (уник, порядок
    сохранён). Отсекает приватные/loopback/link-local/reserved/multicast — на них
    трафик от origin не приходит, DNAT по ним лишний. Тестируемо."""
    out: list[str] = []
    for tok in (raw or "").split():
        try:
            ip = ipaddress.ip_address(tok)
        except ValueError:
            continue
        if ip.version != 4:
            continue
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            continue
        out.append(str(ip))
    return list(dict.fromkeys(out))


def _resolve_host_ips(host: str) -> list[str]:
    """Фолбэк-автодетект IP ноды, если SSH-status не отдал ips: host уже IP →
    вернуть его; иначе DNS-резолв (A-записи), публичные IPv4. Блокирующий резолв —
    редкий фолбэк (админ-кнопка, единицы origin), в event-loop терпимо."""
    host = (host or "").strip()
    if not host:
        return []
    direct = _public_ipv4s(host)
    if direct:
        return direct
    try:
        infos = socket.getaddrinfo(host, None, family=socket.AF_INET)
    except OSError:
        return []
    return _public_ipv4s(" ".join(sorted({i[4][0] for i in infos})))


async def _origin_public_ips(origin: dict) -> list[str]:
    """Egress-IP origin-ноды: ground-truth через `status` обёртки (hostname -I),
    фолбэк — DNS-резолв host. Только публичные IPv4."""
    res = await node_ssh.run(origin, "status")
    if res.ok and res.data:
        ips = _public_ipv4s(str(res.data.get("ips") or ""))
        if ips:
            return ips
    return _resolve_host_ips(origin.get("host") or "")


async def _find_vision_template(servers, *, exclude_id: int,
                                probe_timeout: int = 15, chunk: int = 8) -> dict | None:
    """Эталон Vision-инбаунда с уже рабочего exit'а (read-only dump-config). Первый
    активный не-origin exit (кроме целевого), чей dump вернул `vision`. None — нет
    эталона (первый exit флота) → make_exit возьмёт фолбэк-генератор.

    ПАРАЛЛЕЛЬНО чанками + короткий таймаут: раньше был последовательный обход с
    дефолтным 60с-таймаутом на каждую ноду → на флоте, где у большинства нод ещё нет
    backend-ключа, суммировалось в ~10 мин («висение» make_exit). Чанк ограничивает
    число одновременных SSH (бюджет 2vCPU/4GB); порядок сохранён — берём первый
    `vision` в самом раннем чанке, внутри чанка — по порядку нод."""
    cands = [s for s in servers or []
             if s and not s.get("is_origin") and s.get("is_active")
             and int(s.get("id") or 0) != int(exclude_id)]
    for i in range(0, len(cands), chunk):
        batch = cands[i:i + chunk]
        results = await asyncio.gather(
            *(node_ssh.run(s, "dump-config", timeout=probe_timeout) for s in batch),
            return_exceptions=True)
        for res in results:
            if (not isinstance(res, Exception) and res.ok and res.data
                    and res.data.get("vision")):
                return res.data["vision"]
    return None


# ── Гард от параллельных ЖИВЫХ провижн-прогонов на одну ноду ─────────────────
# Событийный цикл один (sihaadmin) → set-операции атомарны (между проверкой и add нет
# `await`), TOCTOU нет. Убирает гонку: два клика make_exit на одну ноду накладывались
# (node_ssh держит пер-нодовый lock лишь на ОДИН SSH-вызов, между шагами отпускает) →
# залипший ранний прогон досоздавал инбаунд, второй видел «порт уже есть».
_inflight_provision: set[int] = set()


def _try_acquire_provision(server_id: int) -> bool:
    """True — заняли слот провижена ноды; False — на ней уже идёт живой прогон."""
    sid = int(server_id)
    if sid in _inflight_provision:
        return False
    _inflight_provision.add(sid)
    return True


def _release_provision(server_id: int) -> None:
    _inflight_provision.discard(int(server_id))


async def make_exit(server_id, *, dry_run: bool = False, actor: str = "admin") -> dict:
    """Обёртка: гард от параллельных ЖИВЫХ прогонов на одну ноду (dry_run — read-only,
    не гардим), затем `_make_exit_locked`; слот освобождается в finally."""
    if not dry_run and not _try_acquire_provision(server_id):
        return {"ok": False, "server_id": int(server_id),
                "error": "провижн уже идёт на этой ноде — дождитесь завершения"}
    try:
        return await _make_exit_locked(server_id, dry_run=dry_run, actor=actor)
    finally:
        if not dry_run:
            _release_provision(server_id)


async def _make_exit_locked(server_id, *, dry_run: bool = False, actor: str = "admin") -> dict:
    """Превратить ноду в Vision-релей exit. Грузит exit + origin-серверы, автодетектит
    egress-IP origin-нод, берёт эталон Vision с рабочего exit'а (dump-config) и клонит
    его (нет эталона → генератор), гоняет план через forced-command обёртку.
    Идемпотентно. dry_run → только вернуть план (read-only dump/status допустимы).

    Возврат: {ok, server_id, origin_ips, cloned, steps:[…]} или {ok:False,error}."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        exit_srv = await server_store.get_server(conn, server_id)
        if not exit_srv:
            return {"ok": False, "error": f"сервер #{server_id} не найден"}
        if exit_srv.get("is_origin"):
            return {"ok": False, "error": "нельзя делать exit из origin-ноды (снимите флаг «мост»)"}
        origin_ids = await server_store.origin_server_ids(conn)
        origins = [await server_store.get_server(conn, oid) for oid in sorted(origin_ids)]
        all_srv = await server_store.list_servers(conn)
    origins = [o for o in origins if o]
    if not origins:
        return {"ok": False, "error": "нет ни одной origin-ноды (нужен хотя бы один мост)"}

    origin_ips: list[str] = []
    for o in origins:
        origin_ips.extend(await _origin_public_ips(o))
    origin_ips = list(dict.fromkeys(origin_ips))
    if not origin_ips:
        return {"ok": False, "error": "не удалось определить IP ни одной origin-ноды"}

    if not config.NODE_BRIDGE_UUID and not dry_run:
        return {"ok": False, "error": "NODE_BRIDGE_UUID не задан (credstore)"}

    template = await _find_vision_template(all_srv, exclude_id=int(server_id))
    plan = make_exit_plan(exit_srv, origin_ips, bridge_uuid=config.NODE_BRIDGE_UUID,
                          vision_port=config.NODE_VISION_PORT, template=template)
    if dry_run:
        return {"ok": True, "dry_run": True, "server_id": int(server_id),
                "origin_ips": origin_ips, "cloned": template is not None,
                "steps": [{"verb": s.verb, "args": s.args} for s in plan]}

    results: list[dict] = []
    for s in plan:
        res = await node_ssh.run(exit_srv, s.verb, *s.args)
        msg = (res.data or {}).get("msg")
        results.append({"verb": s.verb, "ok": res.ok, "msg": msg, "error": res.error})
        log.info("make_exit srv=%s actor=%s step=%s ok=%s msg=%s err=%s",
                 server_id, actor, s.verb, res.ok, msg, res.error)
        if not res.ok:
            return {"ok": False, "error": f"шаг «{s.verb}» не прошёл: {res.error or msg}",
                    "server_id": int(server_id), "origin_ips": origin_ips, "steps": results}

    # Vision-инбаунд создан (clients=[]) → повесить bridge-клиента ЧЕРЕЗ 3x-ui API
    # (не сырым SQL): так он попадает и в реестр панели (client_traffics), виден в
    # UI и корректно раздаётся. Инбаунд резолвится по порту (NODE_VISION_PORT).
    from panel import xray_api  # локальный импорт — не тянуть panel в чистый тест-путь
    bc_ok, bc_msg = await xray_api.add_bridge_client(
        exit_srv, port=config.NODE_VISION_PORT, uuid=config.NODE_BRIDGE_UUID)
    results.append({"verb": "add-bridge-client", "ok": bc_ok, "msg": bc_msg,
                    "error": None if bc_ok else bc_msg})
    log.info("make_exit srv=%s actor=%s step=add-bridge-client ok=%s msg=%s",
             server_id, actor, bc_ok, bc_msg)
    if not bc_ok:
        return {"ok": False, "error": f"bridge-клиент не добавлен через API: {bc_msg}",
                "server_id": int(server_id), "origin_ips": origin_ips, "steps": results}

    return {"ok": True, "server_id": int(server_id), "origin_ips": origin_ips,
            "cloned": template is not None, "steps": results}


async def make_lifeline(server_id, *, dry_run: bool = False, actor: str = "admin") -> dict:
    """Обёртка: гард от параллельных ЖИВЫХ прогонов на одну ноду (dry_run — read-only,
    не гардим), затем `_make_lifeline_locked`; слот освобождается в finally."""
    if not dry_run and not _try_acquire_provision(server_id):
        return {"ok": False, "server_id": int(server_id),
                "error": "провижн уже идёт на этой ноде — дождитесь завершения"}
    try:
        return await _make_lifeline_locked(server_id, dry_run=dry_run, actor=actor)
    finally:
        if not dry_run:
            _release_provision(server_id)


async def _make_lifeline_locked(server_id, *, dry_run: bool = False, actor: str = "admin") -> dict:
    """Поднять на ноде ВЫДЕЛЕННЫЙ lifeline-инбаунд (VLESS+WS за nginx на :443) +
    серверный whitelist-routing (Telegram+платёжки+сайт → direct, остальное → block,
    scoped по inboundTag) + повесить общий LIFELINE_UUID через 3x-ui API. Whitelist —
    из config.lifeline_allow_domains/ips (business_settings). Идемпотентно (повторный
    прогон обновит routing/whitelist). dry_run → только план.

    Возврат: {ok, server_id, steps:[…]} или {ok:False, error}."""
    if not config.LIFELINE_UUID and not dry_run:
        return {"ok": False, "error": "LIFELINE_UUID не задан (config/.env)"}
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        srv = await server_store.get_server(conn, server_id)
    if not srv:
        return {"ok": False, "error": f"сервер #{server_id} не найден"}

    port = int(config.NODE_LIFELINE_PORT)
    plan = make_lifeline_plan(
        srv, allow_domains=config.lifeline_allow_domains(),
        allow_ips=config.lifeline_allow_ips(), port=port,
        socket=config.NODE_LIFELINE_SOCKET, path=config.NODE_LIFELINE_PATH,
        client_uuid=config.LIFELINE_UUID, email=config.LIFELINE_EMAIL)
    if dry_run:
        return {"ok": True, "dry_run": True, "server_id": int(server_id),
                "steps": [{"verb": s.verb, "args": s.args} for s in plan]}

    results: list[dict] = []
    for s in plan:
        res = await node_ssh.run(srv, s.verb, *s.args)
        msg = (res.data or {}).get("msg")
        results.append({"verb": s.verb, "ok": res.ok, "msg": msg, "error": res.error})
        log.info("make_lifeline srv=%s actor=%s step=%s ok=%s msg=%s err=%s",
                 server_id, actor, s.verb, res.ok, msg, res.error)
        if not res.ok:
            return {"ok": False, "error": f"шаг «{s.verb}» не прошёл: {res.error or msg}",
                    "server_id": int(server_id), "steps": results}

    # lifeline-инбаунд создан (clients=[]) → повесить общий LIFELINE_UUID через 3x-ui API
    # (как make_exit → add_bridge_client): клиент попадает и в settings.clients, и в реестр
    # client_traffics (панель им управляет). add_bridge_client само-чинит рассинхрон:
    # settings-only клиент от прошлых версий он снимет и добавит начисто. flow="" (WS,
    # не Vision). Резолв по номинальному порту с ретраем (панель за nginx после рестарта).
    from panel import xray_api  # локальный импорт — не тянуть panel в чистый тест-путь
    lc_ok, lc_msg = await xray_api.add_bridge_client(
        srv, port=port, uuid=config.LIFELINE_UUID, email=config.LIFELINE_EMAIL, flow="")
    results.append({"verb": "add-lifeline-client", "ok": lc_ok, "msg": lc_msg,
                    "error": None if lc_ok else lc_msg})
    log.info("make_lifeline srv=%s actor=%s step=add-lifeline-client ok=%s msg=%s",
             server_id, actor, lc_ok, lc_msg)
    if not lc_ok:
        return {"ok": False, "error": f"lifeline-клиент не добавлен через API: {lc_msg}",
                "server_id": int(server_id), "steps": results}

    return {"ok": True, "server_id": int(server_id), "steps": results}


def _agent_target_name(s: dict) -> str:
    return s.get("display_name") or s.get("name") or f"#{s.get('id')}"


def partition_agent_targets(servers: list[dict]) -> tuple[list[dict], list[dict]]:
    """Разделить ноды на (eligible, skipped) для обновления агента. Трогаем ТОЛЬКО
    ВКЛЮЧЁННЫЕ (`is_active`) ноды с ssh-хостом. **Выключенная нода — «оставляем»**: её
    НЕ должно быть в батче — иначе отключённый/мёртвый хост × ретраи × NODE_SSH_TIMEOUT
    выбивает шлюзовой таймаут (504) и топит результаты живых нод. Безадресную тоже
    пропускаем (ssh невозможен). skipped несёт причину. Чистая (тест = боевой путь)."""
    eligible: list[dict] = []
    skipped: list[dict] = []
    for s in servers:
        row = {"server_id": s.get("id"), "name": _agent_target_name(s)}
        if not s.get("is_active"):
            skipped.append({**row, "reason": "выключен"})
        elif not str(s.get("ssh_host") or s.get("host") or "").strip():
            skipped.append({**row, "reason": "нет ssh-хоста"})
        else:
            eligible.append(s)
    return eligible, skipped


# Process-wide cap for concurrent admin requests in the same event loop.
_BULK_LIMIT = 8
_bulk_slots = {}


async def run_bulk(items, work, *, operation, failure, limit=_BULK_LIMIT, total=None):
    """Bound queue + work time, keep input order and preserve partial reports."""
    loop = asyncio.get_running_loop()
    group = (loop, limit)
    slots = _bulk_slots.setdefault(group, asyncio.Semaphore(limit))
    deadline = loop.time() + (total if total is not None else max(1, config.NODE_PROVISION_TIMEOUT - 15))

    async def one(item):
        async with asyncio.timeout_at(deadline), slots:
            if loop.time() >= deadline:
                raise TimeoutError
            return await work(item)

    outcomes = await asyncio.gather(*(one(item) for item in items), return_exceptions=True)
    for i, outcome in enumerate(outcomes):
        if isinstance(outcome, BaseException):
            item = items[i]
            cause = type(outcome).__name__
            trace = outcome.__traceback__
            while trace and trace.tb_next:
                trace = trace.tb_next
            location = f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}" if trace else "queue"
            target = item.get("id", item.get("server_id")) if hasattr(item, "get") else item
            log.error("bulk op=%s target=%s index=%d cause=%s location=%s", operation, target, i, cause, location)
            reason = ("Истёк лимит времени. Проверьте состояние перед повтором."
                      if isinstance(outcome, TimeoutError) else f"Ошибка операции ({cause})")
            outcomes[i] = failure(item, reason)
    return outcomes


def _node_row(srv):
    return {"server_id": srv.get("id"), "name": _agent_target_name(srv)}


def _failed_node(srv, reason):
    return {**_node_row(srv), "ok": False, "error": reason, "msg": reason}


def _relay_spec(srv, verb, options):
    spec = {"bek_host": str(srv["bek_host"]).strip(), "bek_ssh_port": int(srv.get("bek_ssh_port") or 22)}
    if verb == "update-agent":
        url = (config.NODE_BEK_DEPLOY_BASE_URL or config.NODE_DEPLOY_BASE_URL or "").strip()
        if url:
            spec["base_url"] = url
    else:
        spec.update(options)
    return spec


async def _linked_bulk(servers, verb, arg, *, include_beks=True, options=None):
    exits = [_node_row(s) for s in servers]
    backs = {
        i: dict(exit_id=s["id"], exit_name=_agent_target_name(s), bek_host=s["bek_host"])
        for i, s in enumerate(servers) if include_beks and str(s.get("bek_host") or "").strip()
    }

    def failed(i, reason):
        log.error("bulk op=%s server=%s failure=%s", verb, servers[i]["id"], reason)
        if "ok" not in exits[i]:
            exits[i].update(ok=False, error=reason, msg=reason)
        if i in backs and "ok" not in backs[i]:
            backs[i].update(ok=False, msg=reason)

    async def one(i):
        srv, row = servers[i], exits[i]
        # Same task holds the EXIT lock from the first command to the last relay.
        async with node_ssh.sequence(srv):
            async with asyncio.timeout(_bulk_timeout()):
                result = await node_ssh.run(srv, verb, arg)
            row.update(ok=result.ok, msg=(result.data or {}).get("msg"), error=result.error)
            if not result.ok:
                log.warning("bulk op=%s server=%s exit_failed rc=%s", verb, srv["id"], getattr(result, "exit_status", None))
            if i not in backs:
                return
            if not result.ok and (verb == "update-agent" or result.error):
                backs[i].update(ok=False, skipped=True, msg="Пропущено из-за сбоя EXIT")
                return
            response = await _run_bek_verb_via_exit(
                srv, verb + "-bek", _relay_spec(srv, verb, options), timeout=_bulk_timeout())
            backs[i].update(ok=bool(response.get("ok")), msg=response.get("msg") or response.get("error"))
            if not backs[i]["ok"]:
                log.warning("bulk op=%s server=%s relay_failed", verb, srv["id"])

    await run_bulk(range(len(servers)), one, operation=verb, failure=failed)
    return exits, list(backs.values())


async def update_all_agents(*, actor: str = "admin", include_beks: bool = True) -> dict:
    """Обновить node-agent (deploy/) на ВКЛЮЧЁННЫХ нодах ОДНОЙ операцией — глагол
    `update-agent` по forced-command SSH (нода сама тянет свежий тарбол с мастера
    и подменяет deploy/). Выбор раздачи задаётся в «Токены нод». Ноды обновляются параллельно,
    ошибка одной не рвёт остальные. Идемпотентно. Единый источник нод — таблица
    `servers` (SSH-порт из карточки, `node_ssh` берёт `server.ssh_port`).
    **Выключенные (is_active=false) и безадресные ноды ПРОПУСКАЕМ** (см.
    `partition_agent_targets`) — не трогаем и не вешаем на них батч. Каждый прогон
    ограничен пер-нодовым потолком времени, чтобы недоступная ВКЛЮЧЁННАЯ нода не
    выбила шлюзовой 504. Возврат: {ok, updated, failed, results:[…], skipped:[…]}."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        default = await node_tokens.get_agent_default(conn)
        try:
            url = await asyncio.to_thread(node_tokens.agent_release, await node_tokens.list_db(conn),
                                            config.APPAZ_PUBLISH_DIR_BASE, config.APPAZ_PUBLISH_BASE_URL,
                                            default=default)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "code": "select_agent_token"}
        servers = await server_store.list_servers(conn)

    eligible, skipped = partition_agent_targets(servers)
    if not eligible:
        return {"ok": False, "updated": 0, "failed": 0, "results": [], "skipped": skipped,
                "error": "Нет включённых нод с ssh-хостом (все выключены/без адреса)."}

    results, backs = await _linked_bulk(eligible, "update-agent", url, include_beks=include_beks)
    failed = sum(not r["ok"] for r in results)
    bek_failed = sum(not r["ok"] for r in backs)
    log.info("update_all_agents actor=%s exits=%d backs=%d failures=%d",
             actor, len(results), len(backs), failed + bek_failed)
    return {"ok": not (failed or bek_failed), "updated": len(results) - failed,
            "failed": failed, "results": results, "skipped": skipped, "bek_results": backs}


async def harden_ssh_all_nodes(*, dry_run: bool = False, actor: str = "admin") -> dict:
    """Отключить вход по паролю (sshd) на ВКЛЮЧЁННЫХ нодах ОДНОЙ операцией — forced-
    command SSH. `dry_run=True` → глагол `audit-ssh` (ТОЛЬКО показать эффективное
    состояние `sshd -T` + конкурентов, ничего не менять). `dry_run=False` → `harden-ssh`
    (нейтрализовать конкурирующий `PasswordAuthentication yes` + cloud-init off + sshd -t
    + reload + сверка `sshd -T`). **Анти-локаут — в самом глаголе** (нет ключа в
    authorized_keys → НЕ отключаем). Ноды ПАРАЛЛЕЛЬНО, пер-нодовый потолок; выключенные/
    безадресные пропускаем (`partition_agent_targets`). Требует свежий node-agent на нодах
    (сначала «Обновить агент»). Возврат: {ok, ok_count, failed, results:[…], skipped:[…], dry_run}."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        servers = await server_store.list_servers(conn)
    eligible, skipped = partition_agent_targets(servers)
    if not eligible:
        return {"ok": False, "ok_count": 0, "failed": 0, "results": [], "skipped": skipped,
                "error": "Нет включённых нод с ssh-хостом (все выключены/без адреса)."}
    per_node = _bulk_timeout()

    async def _one(srv: dict) -> dict:
        row = {"server_id": srv.get("id"), "name": _agent_target_name(srv)}
        try:
            if dry_run:
                res = await asyncio.wait_for(node_ssh.run(srv, "audit-ssh"), timeout=per_node)
            else:
                res = await asyncio.wait_for(
                    node_ssh.run(srv, "harden-ssh", _spec_b64({"dry_run": False})),
                    timeout=per_node)
            d = res.data or {}
            return {**row, "ok": bool(res.ok),
                    "passwordauthentication": d.get("passwordauthentication"),
                    "password_open": d.get("password_open"),
                    "ssh_socket_active": d.get("ssh_socket_active"),  # audit: socket-активация (Ubuntu 24.04)?
                    "persistent_sshd": d.get("persistent_sshd"),      # harden: switched/skip (перевод на постоянный sshd)
                    "changed": d.get("changed"),
                    "competing": d.get("competing_yes_files"),
                    "msg": d.get("msg"), "error": res.error}
        except TimeoutError:
            return {**row, "ok": False, "error": f"таймаут >{per_node}с (нода недоступна?)"}

    results = await run_bulk(eligible, _one, operation="audit-ssh" if dry_run else "harden-ssh",
                             failure=_failed_node)
    failed = sum(1 for r in results if not r["ok"])
    for r in results:
        log.info("harden_ssh_all_nodes srv=%s dry=%s actor=%s ok=%s pw=%s err=%s",
                 r["server_id"], dry_run, actor, r["ok"], r.get("passwordauthentication"), r.get("error"))
    return {"ok": failed == 0, "ok_count": len(results) - failed, "failed": failed,
            "results": results, "skipped": skipped, "dry_run": dry_run}


# ───────────── Стабилизация сети нод («шумные соседи») + агент беков ──────────
def beks_from_servers(servers) -> list[dict]:
    """ЧИСТАЯ: у каких ВКЛЮЧЁННЫХ exit-нод привязан бек (поле `bek_host`). Возвращает
    [{exit_id, exit_name, bek_host, bek_ssh_port}] — по ним гоним бек-операции ЧЕРЕЗ exit.
    Тест=бой."""
    out = []
    for s in servers or []:
        bh = str(s.get("bek_host") or "").strip()
        if not bh:
            continue
        if not bool(s.get("is_active", True)):
            continue
        out.append({
            "exit_id": s.get("id"),
            "exit_name": _agent_target_name(s),
            "bek_host": bh,
            "bek_ssh_port": int(s.get("bek_ssh_port") or 22),
        })
    return out


def net_stabilize_spec(*, dry_run: bool = True, detect: bool = False,
                       accept_ra_off: bool = False, swap_enable: bool = True) -> dict:
    """ЧИСТАЯ: опции для глагола `net-stabilize` (локально или в `*-bek`). Тест=бой."""
    return {"dry_run": bool(dry_run), "detect": bool(detect),
            "accept_ra_off": bool(accept_ra_off), "swap_enable": bool(swap_enable)}


def _bulk_timeout():
    # Each link gets up to half of the handler budget per hop, including UFW and connect.
    budget = max(1, (config.NODE_PROVISION_TIMEOUT - 10) / 2)
    return min(budget, node_ssh.UFW_WINDOW + config.NODE_SSH_CONNECT_TIMEOUT + config.NODE_SSH_TIMEOUT)


# Every relay command opens a new second hop in the existing node agent. Keep at
# most five attempts in one UFW window, even across concurrent admin requests.
_relay_windows = {}


async def _reserve_relay(address):
    loop = asyncio.get_running_loop()
    key = loop, address
    slots = _relay_windows.setdefault(key, [])

    def release():
        slots.remove(timer)
        if not slots:
            _relay_windows.pop(key, None)

    if len(slots) >= 5:
        await asyncio.sleep(max(0, slots[0].when() - loop.time()))
        # Timer callbacks can run before the waiting coroutine resumes.
        slots = _relay_windows.setdefault(key, [])
    timer = loop.call_later(node_ssh.UFW_WINDOW, release)
    slots.append(timer)


async def _run_bek_verb_via_exit(exit_srv: dict, bek_verb: str, spec: dict, *, timeout: float) -> dict:
    """One bounded sequence on the same EXIT. Never retry a dispatched relay."""
    from stores import egress_key as _egk
    priv = _egk.egress_private_openssh(config.SERVERS_FERNET_KEY)
    if not priv:
        return {"ok": False, "error": "egress-ключ не деривится (SERVERS_FERNET_KEY пуст)"}
    address = (spec["bek_host"], spec["bek_ssh_port"])
    relay = (asyncio.get_running_loop(), "relay", address)
    step = "очередь SSH"
    try:
        async with asyncio.timeout(timeout), node_ssh.sequence(exit_srv):
            async with node_ssh._lock_for(("relay", address)):
                await node_ssh._wait_for_window(relay)
                step = "install-egress-key"
                ik = await node_ssh.run(exit_srv, step, _spec_b64({"key": priv}))
                if not ik.ok:
                    return {"ok": False, "error": f"{step} на exit не прошёл: {ik.error or (ik.data or {}).get('msg') or ''}"}
                step = "окно UFW бэка"
                await _reserve_relay(address)
                step = bek_verb
                r = await node_ssh.run(exit_srv, bek_verb, _spec_b64(spec))
                # EXIT already received the verb. Delay only the next independent request.
                if not r.ok and (r.data or {}).get("rc") == 255:
                    tail = str(r.data.get("tail") or r.data.get("msg") or "").lower()
                    if "connection refused" in tail or "errno 111" in tail:
                        node_ssh._refused(relay)
    except TimeoutError:
        return {"ok": False, "error": f"{step}: таймаут каскада {timeout:g} с, автоматического повтора нет"}
    return {"ok": bool(r.ok), "msg": (r.data or {}).get("msg") or r.error or "", "data": r.data or {}}


async def _exit_srv(server_id) -> dict | None:
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        return await server_store.get_server(conn, server_id)


def nightly_restart_plan(servers: list[dict]) -> list[dict]:
    """ЧИСТАЯ (тест=бой): какие ноды перезапускаем ночью и в каком порядке.

    Берём ВКЛЮЧЁННЫЕ ноды с адресом (те же правила, что у остальных агент-операций),
    порядок — по id, чтобы прогон был предсказуемым и ноды не «прыгали» между ночами."""
    eligible, _skipped = partition_agent_targets(servers or [])
    return sorted(eligible, key=lambda s: int(s.get("id") or 0))


def restart_wave_size(n: int, *, gap_sec: float, window_sec: float) -> int:
    """ЧИСТАЯ (тест=бой): сколько нод перезапускать ОДНОВРЕМЕННО, чтобы весь прогон
    уложился в `window_sec`.

    По одной ноде в минуту — это 80 нод = 80 минут. Поэтому делим на ГРУППЫ: в минуту
    стартует целая группа, групп не больше, чем влезает в окно. 7 нод при окне 60 мин →
    по 1 (прогон 7 минут, минимальный одновременный обрыв); 80 нод → по 2 (40 минут)."""
    n = max(0, int(n or 0))
    if n <= 0:
        return 1
    gap = max(1.0, float(gap_sec or 0) or 1.0)
    slots = max(1, int(float(window_sec or 0) // gap))
    return max(1, -(-n // slots))                     # ceil(n / slots)


def restart_waves(plan: list[dict], size: int) -> list[list[dict]]:
    """ЧИСТАЯ (тест=бой): разбить план на группы по `size` нод (порядок сохраняем)."""
    size = max(1, int(size or 1))
    return [plan[i:i + size] for i in range(0, len(plan or []), size)]


def maintenance_ttl_sec(waves: int, *, gap_sec: float, lead_sec: float,
                        tail_sec: float, per_node_sec: float) -> int:
    """ЧИСТАЯ (тест=бой): на сколько включать окно обслуживания /sub.

    Окно должно накрыть: минуту ДО первой группы (клиенты успеют получить последний
    «спокойный» конфиг), весь прогон (паузы между группами + время последней группы) и
    хвост после него, пока панели поднимаются."""
    waves = max(0, int(waves or 0))
    if waves <= 0:
        return max(1, int(lead_sec + tail_sec))
    body = (waves - 1) * max(0.0, float(gap_sec or 0)) + max(0.0, float(per_node_sec or 0))
    return max(1, int(lead_sec + body + tail_sec))


def _nightly_cfg() -> dict:
    """Числа прогона из конфига (hot), с безопасными дефолтами."""
    def _num(name: str, default: float) -> float:
        try:
            v = float(getattr(config, name, default) or 0)
        except (TypeError, ValueError):
            return float(default)
        return v if v > 0 else float(default)

    return {
        "gap": _num("NODE_NIGHTLY_RESTART_GAP_SEC", 60),
        "window": _num("NODE_NIGHTLY_RESTART_WINDOW_MIN", 60) * 60.0,
        "lead": _num("NODE_NIGHTLY_RESTART_LEAD_SEC", 60),
        "tail": _num("NODE_NIGHTLY_RESTART_TAIL_SEC", 300),
    }


async def restart_nodes_nightly(*, actor: str = "cron", gap_sec: float | None = None) -> dict:
    """Ночной профилактический рестарт x-ui на нодах — ГРУППАМИ, в окне обслуживания.

    Зачем: панель 3x-ui изредка тихо деградирует (отвечает «record not found» на живых
    клиентов) и лечится рестартом; ночной прогон закрывает это до того, как клиент
    напишет в поддержку. Перезапускаем ТОЛЬКО x-ui (глагол `restart-xui`, он уже есть),
    а не сервер целиком: это секунды, а не перезагрузка ОС.

    Группами, а не по одной: по ноде в минуту 80 нод растянулись бы на 80 минут, поэтому
    `restart_wave_size` подбирает размер группы под окно `NODE_NIGHTLY_RESTART_WINDOW_MIN`
    (деф. 60 мин). Внутри группы — параллельно, между группами — пауза
    `NODE_NIGHTLY_RESTART_GAP_SEC`: одновременный рестарт ВСЕХ нод оборвал бы VPN у всех
    клиентов разом.

    Окно обслуживания /sub (`sub_cache.set_maintenance`) включается за
    `NODE_NIGHTLY_RESTART_LEAD_SEC` до первой группы и держится ещё
    `NODE_NIGHTLY_RESTART_TAIL_SEC` после последней: всё это время /sub отдаёт last-good
    из кэша и НЕ ходит к перезапускающимся панелям (иначе в кэш лёг бы неполный конфиг).
    Новому клиенту (кэша нет) конфиг всё равно собирается — без него оставлять нельзя.

    Гейты: `NODE_NIGHTLY_RESTART_ENABLED` + `NODE_SSH_ENABLED`."""
    if not getattr(config, "NODE_NIGHTLY_RESTART_ENABLED", False):
        return {"ok": True, "skipped": "disabled", "restarted": 0}
    if not config.NODE_SSH_ENABLED:
        return {"ok": False, "error": "NODE_SSH_ENABLED=false", "restarted": 0}
    cfg = _nightly_cfg()
    if gap_sec is not None:
        cfg["gap"] = max(0.0, float(gap_sec))
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        servers = await server_store.list_servers(conn)
    targets = nightly_restart_plan(servers)
    per_node = max(30, min(int(config.NODE_SSH_TIMEOUT), 120))
    size = restart_wave_size(len(targets), gap_sec=cfg["gap"], window_sec=cfg["window"])
    waves = restart_waves(targets, size)

    from stores import sub_cache
    ttl = maintenance_ttl_sec(len(waves), gap_sec=cfg["gap"], lead_sec=cfg["lead"],
                              tail_sec=cfg["tail"], per_node_sec=per_node)
    await sub_cache.set_maintenance(ttl)
    log.info("nightly restart: нод=%s, групп=%s по %s, пауза %.0fс, окно кэша /sub %sс",
             len(targets), len(waves), size, cfg["gap"], ttl)
    if targets and cfg["lead"] > 0:
        await asyncio.sleep(cfg["lead"])              # минута «тишины» до первого рестарта

    async def _one(srv: dict) -> dict:
        row = {"server_id": srv.get("id"), "name": _agent_target_name(srv)}
        started = time.monotonic()
        try:
            res = await asyncio.wait_for(node_ssh.run(srv, "restart-xui"), timeout=per_node)
            row.update(ok=bool(res.ok), error=res.error)
        except TimeoutError:
            row.update(ok=False, error=f"таймаут >{per_node}с")
        except Exception as e:                        # noqa: BLE001 — одна нода не валит прогон
            row.update(ok=False, error=f"{type(e).__name__}: {e}"[:200])
        row["took_s"] = round(time.monotonic() - started, 1)
        # дольше остальных? это сигнал — видно в логе без захода на ноду
        log.info("nightly restart %s: ok=%s за %.1fс", row["name"], row.get("ok"), row["took_s"])
        return row

    results: list[dict] = []
    try:
        for i, wave in enumerate(waves):
            results.extend(await asyncio.gather(*[_one(s) for s in wave]))
            if cfg["gap"] > 0 and i + 1 < len(waves):
                await asyncio.sleep(cfg["gap"])
    finally:
        # Прогон мог закончиться раньше расчётного окна (или упасть) — доживаем ровно
        # «хвост» после последней группы, а не до конца первоначального TTL.
        await sub_cache.set_maintenance(int(cfg["tail"]))
    failed = [r for r in results if not r.get("ok")]
    log.info("nightly_node_restart actor=%s нод=%s групп=%s не удалось=%s",
             actor, len(results), len(waves), len(failed))
    return {"ok": not failed, "restarted": len(results) - len(failed),
            "failed": len(failed), "waves": len(waves), "wave_size": size,
            "maintenance_ttl_s": ttl, "results": results}


async def stabilize_net_all_nodes(*, dry_run: bool = True, accept_ra_off: bool = False,
                                  include_beks: bool = True, actor: str = "admin") -> dict:
    """Стабилизировать сеть на ВКЛЮЧЁННЫХ exit-нодах (глагол `net-stabilize`, forced-command)
    + (include_beks) на их БЕКАХ через exit (`net-stabilize-bek`, egress-ключ). dry_run — только
    план. Требует NODE_SSH_ENABLED. Пер-нодовый потолок, параллельно. Возврат {ok, ok_count,
    failed, results, bek_results, skipped, dry_run}."""
    if not config.NODE_SSH_ENABLED:
        return {"ok": False, "error": "NODE_SSH_ENABLED=false"}
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        servers = await server_store.list_servers(conn)
    eligible, skipped = partition_agent_targets(servers)
    spec = net_stabilize_spec(dry_run=dry_run, accept_ra_off=accept_ra_off)
    results, bek_results = await _linked_bulk(eligible, "net-stabilize", _spec_b64(spec),
                                               include_beks=include_beks, options=spec)
    failed = sum(1 for r in results if not r["ok"]) + sum(1 for r in bek_results if not r["ok"])
    ok_count = (len(results) - sum(1 for r in results if not r["ok"])) + \
               (len(bek_results) - sum(1 for r in bek_results if not r["ok"]))
    log.info("stabilize_net_all actor=%s dry=%s exits=%s beks=%s failed=%s",
             actor, dry_run, len(results), len(bek_results), failed)
    return {"ok": failed == 0, "ok_count": ok_count, "failed": failed,
            "results": results, "bek_results": bek_results, "skipped": skipped, "dry_run": dry_run}


async def stabilize_net_node(server_id, *, dry_run: bool = True, accept_ra_off: bool = False,
                             actor: str = "admin") -> dict:
    """Стабилизировать сеть ОДНОЙ ноды (карточки) — для проверки до прогона на всех. Глагол
    `net-stabilize` по forced-command SSH. Возвращает report (хвост вывода скрипта)."""
    if not config.NODE_SSH_ENABLED:
        return {"ok": False, "error": "NODE_SSH_ENABLED=false"}
    srv = await _exit_srv(server_id)
    if not srv:
        return {"ok": False, "error": f"нода #{server_id} не найдена"}
    per_node = _bulk_timeout()
    spec = net_stabilize_spec(dry_run=dry_run, accept_ra_off=accept_ra_off)
    try:
        res = await asyncio.wait_for(node_ssh.run(srv, "net-stabilize", _spec_b64(spec)), timeout=per_node)
    except TimeoutError:
        return {"ok": False, "error": f"таймаут >{per_node}с (нода недоступна?)"}
    d = res.data or {}
    log.info("stabilize_net_node srv=%s dry=%s actor=%s ok=%s", server_id, dry_run, actor, res.ok)
    return {"ok": bool(res.ok), "msg": d.get("msg"), "error": res.error,
            "report": d.get("report"), "dry_run": dry_run}


async def stabilize_net_bek(bek_host: str, bek_ssh_port, *, via_exit_id, dry_run: bool = True,
                            accept_ra_off: bool = False, actor: str = "admin") -> dict:
    """Стабилизировать сеть ОДНОГО бека через указанный exit (`via_exit_id` — назначенный ИЛИ
    релейный exit, если назначенный недоступен). egress-ключ универсален → любой exit рулит
    любым беком. Требует NODE_SSH_ENABLED."""
    if not config.NODE_SSH_ENABLED:
        return {"ok": False, "error": "NODE_SSH_ENABLED=false"}
    ex = await _exit_srv(via_exit_id)
    if not ex:
        return {"ok": False, "error": f"exit #{via_exit_id} не найден"}
    per_node = _bulk_timeout()
    spec = {"bek_host": str(bek_host or "").strip(), "bek_ssh_port": int(bek_ssh_port or 22),
            **net_stabilize_spec(dry_run=dry_run, accept_ra_off=accept_ra_off)}
    r = await _run_bek_verb_via_exit(ex, "net-stabilize-bek", spec, timeout=per_node)
    log.info("stabilize_net_bek bek=%s via_exit=%s actor=%s ok=%s", bek_host, via_exit_id, actor, r.get("ok"))
    return {**r, "via_exit_id": via_exit_id, "bek_host": bek_host, "dry_run": dry_run}


async def update_agent_bek(bek_host: str, bek_ssh_port, *, via_exit_id,
                           base_url: str | None = None, actor: str = "admin") -> dict:
    """Обновить node-agent ОДНОГО бека через указанный exit (`via_exit_id`) — РЕЛЕЙ БАЙТАМИ:
    exit упаковывает СВОЙ свежий deploy/ и отдаёт беку по egress-ключу (глагол recv-agent),
    бек НЕ ходит в HTTP (убрана флапающая цепочка download). Поэтому exit должен быть свежим
    (каскад «Обновить агент» обновляет exit ПЕРЕД беком). Для случая, когда назначенный exit
    недоступен и нужно обновить агента перед сменой exit — указать релейный exit.
    `base_url` — ОПЦИОНАЛЬНЫЙ фолбэк: если у бека ещё СТАРЫЙ агент без recv-agent (переход),
    exit один раз подтянет его через HTTP update-agent <base_url>, чтобы завести recv-agent;
    дальше идёт только релей. Пусто → без HTTP-фолбэка (старый бек попросит переподнять)."""
    if not config.NODE_SSH_ENABLED:
        return {"ok": False, "error": "NODE_SSH_ENABLED=false"}
    ex = await _exit_srv(via_exit_id)
    if not ex:
        return {"ok": False, "error": f"exit #{via_exit_id} не найден"}
    per_node = _bulk_timeout()
    url = (base_url or config.NODE_BEK_DEPLOY_BASE_URL or config.NODE_DEPLOY_BASE_URL or "").strip()
    spec = {"bek_host": str(bek_host or "").strip(), "bek_ssh_port": int(bek_ssh_port or 22)}
    if url:
        spec["base_url"] = url  # разовый HTTP-фолбэк для старого бека без recv-agent
    r = await _run_bek_verb_via_exit(ex, "update-agent-bek", spec, timeout=per_node)
    log.info("update_agent_bek bek=%s via_exit=%s actor=%s ok=%s", bek_host, via_exit_id, actor, r.get("ok"))
    return {**r, "via_exit_id": via_exit_id, "bek_host": bek_host}


async def update_bek_agents_all(*, base_url: str | None = None, actor: str = "admin") -> dict:
    """Обновить node-agent на БЕКАХ ВКЛЮЧЁННЫХ exit-нод через их exit (каскад к «Обновить агент»).
    Для каждого exit с `bek_host` → update-agent-bek через этот exit. Требует NODE_SSH_ENABLED."""
    if not config.NODE_SSH_ENABLED:
        return {"ok": False, "error": "NODE_SSH_ENABLED=false", "results": []}
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        servers = await server_store.list_servers(conn)
    beks = beks_from_servers(servers)
    if not beks:
        return {"ok": True, "updated": 0, "failed": 0, "results": [], "note": "беков нет"}

    async def _one(info: dict) -> dict:
        row = {"exit_id": info["exit_id"], "exit_name": info["exit_name"], "bek_host": info["bek_host"]}
        r = await update_agent_bek(info["bek_host"], info["bek_ssh_port"],
                                   via_exit_id=info["exit_id"], base_url=base_url, actor=actor)
        return {**row, "ok": bool(r.get("ok")), "msg": r.get("msg") or r.get("error")}

    results = await run_bulk(beks, _one, operation="update-agent-bek",
                             failure=lambda b, reason: dict(b, ok=False, msg=reason))
    failed = sum(1 for r in results if not r["ok"])
    return {"ok": failed == 0, "updated": len(results) - failed, "failed": failed, "results": results}


# ══════════════════════════════════════════════════════════════════════════════
# M4: link_origin — «веер» origin → N exit'ов (мульти-exit).
#
# Origin фанит на каждый exit ОТДЕЛЬНЫМ путём: N from-cdn инбаундов (xHTTP на
# unix-сокете, packet-up+padding, path /exit-<exit_id>) → N routing-правил → N
# Vision-outbound'ов (to-exit-<exit_id> → домен exit'а:443, DNAT→:10443). Клиентский
# UUID общий. Remark инбаунда ОБЯЗАН быть «<имя> | #<exit_id>» — join-ключ /sub
# (bypass.parse_conn_marker/bypass_render_plan уже раскидывают клиента по нему).
# Origin-сторона (inbound на сокете + xrayTemplateConfig outbound/routing +
# nginx-локейшн на unix-сокет) живёт в 3x-ui — правится глаголом origin-add-exit;
# exit-сторона (принять DNAT от этого origin) — relay-add-origin.
#
# M4-rework: спеки берутся КЛОНИРОВАНИЕМ живого эталона origin (dump-config), а не
# хардкодом. Уже размеченные exit'ы (маркер «| #<id>» на origin) пропускаем — не
# дублируем ручной/прошлый провижн; порт/сокет/путь детерминированы по exit_id.
# ══════════════════════════════════════════════════════════════════════════════
def _padding_cfg() -> dict:
    """Padding-константы xHTTP-инбаунда моста из config (SUB_CDN_*), без хардкода.
    Должны совпадать у клиента и origin-инбаунда (см. appaz-vpn CLAUDE.md). Нужны
    только фолбэк-генератору — клон берёт padding из эталона."""
    return {"padding_key": config.SUB_CDN_PADDING_KEY}


def _origin_add_exit_spec(bridge_uuid: str, exit_server: dict, *, base_port: int,
                          padding: dict, path_prefix: str = "/exit-",
                          templates: dict | None = None) -> dict:
    """Композитная спека для глагола origin-add-exit: inbound + outbound + routing +
    socket (для nginx-локейшна). Порт/сокет/путь ДЕТЕРМИНИРОВАНЫ по exit_id (идемпо-
    тентно при смене состава exits). `templates` (from dump-config) → клон эталона;
    нет → фолбэк-генераторы."""
    eid = int(exit_server["id"])
    name = (exit_server.get("display_name") or exit_server.get("name") or f"#{eid}").strip()
    path = f"{path_prefix}{eid}"
    port = int(base_port) + eid
    sock = f"/run/xray/from-cdn-{eid}.sock"
    listen = f"{sock},0666"
    domain = _exit_domain(exit_server)
    tmpl = templates or {}
    if tmpl.get("from_cdn"):
        inbound = clone_from_cdn_inbound(tmpl["from_cdn"], eid, name, port=port,
                                         listen=listen, path=path)
    else:
        inbound = _from_cdn_inbound_spec(eid, name, port=port, listen=listen,
                                         path=path, padding=padding)
    if tmpl.get("to_exit"):
        outbound = clone_to_exit_outbound(tmpl["to_exit"], domain, eid, bridge_uuid)
    else:
        outbound = _vision_outbound_spec(bridge_uuid, domain, eid)
    return {
        "exit_id": eid,
        "path": path,
        "port": port,
        "socket": sock,
        "inbound": inbound,
        "outbound": outbound,
        "routing": _routing_rule(inbound["tag"], eid),
    }


def link_origin_plan(origin: dict, exits: list[dict], origin_ip: str, *,
                     bridge_uuid: str, base_port: int, padding: dict,
                     path_prefix: str = "/exit-",
                     templates: dict | None = None) -> list[RemoteStep]:
    """Чистый план «связать origin со всеми (новыми) exit'ами»:
      0) migrate-sockets НА origin (идемпотентно; гарантирует /run/xray +
         RuntimeDirectory drop-in для сокет-инбаундов);
      1) relay-add-origin <origin_ip> НА каждом exit (принять DNAT от этого origin);
      2) origin-add-exit <spec> --no-restart НА origin (from-cdn инбаунд на сокете +
         Vision-outbound + routing + nginx-локейшн на сокет), БЕЗ рестарта x-ui;
      3) ОДИН restart-xui НА origin в конце (батч: N exit'ов → 1 рестарт = 1 моргание
         у клиентов на мосту, а не N подряд).
    Порт/сокет/путь — по exit_id (детерминированно, уник). Тестируемо без сети."""
    oid = int(origin["id"])
    steps: list[RemoteStep] = [
        RemoteStep("origin", oid, "migrate-sockets", []),
    ]
    for ex in exits:
        steps.append(RemoteStep("exit", int(ex["id"]), "relay-add-origin", [str(origin_ip)]))
    for ex in exits:
        spec = _origin_add_exit_spec(bridge_uuid, ex, base_port=int(base_port),
                                     padding=padding, path_prefix=path_prefix,
                                     templates=templates)
        steps.append(RemoteStep("origin", oid, "origin-add-exit",
                                [_spec_b64(spec), "--no-restart"]))
    # Финальный ОДИН рестарт x-ui на origin (origin-add-exit его отложили --no-restart'ом).
    # Только если есть что связывать — иначе рестарт был бы впустую.
    if exits:
        steps.append(RemoteStep("origin", oid, "restart-xui", []))
    return steps


async def _origin_templates(origin: dict) -> tuple[dict, set[int]]:
    """dump-config origin → (templates{from_cdn,to_exit}, linked_exit_ids). SSH-фейл /
    старый агент без dump-config → ({}, set()): фолбэк на генераторы, ничего не скипаем.
    linked — exit_id'ы уже размеченных from-cdn инбаундов (парсим маркеры через
    bypass.parse_conn_marker — тестируемый боевой путь), чтобы не дублировать."""
    res = await node_ssh.run(origin, "dump-config")
    if not (res.ok and res.data):
        return {}, set()
    templates = {"from_cdn": res.data.get("from_cdn"), "to_exit": res.data.get("to_exit")}
    linked: set[int] = set()
    for rk in (res.data.get("remarks") or []):
        mk = bypass.parse_conn_marker(rk)
        if mk.get("kind") == "exit" and mk.get("exit_id") is not None:
            linked.add(int(mk["exit_id"]))
    return templates, linked


def partition_ready_exits(exits: list[dict],
                          vision_present: dict) -> tuple[list[dict], list[int]]:
    """Разбить exit'ы на ГОТОВЫЕ (есть Vision-инбаунд) и не готовые. link_origin
    создаёт exit-связь ТОЛЬКО для готовых: без Vision-инбаунда нода не принимает
    тоннель (to-exit outbound был бы в пустоту), поэтому её пропускаем. vision_present
    — {exit_id: bool} из dump-config. Возврат (ready, no_vision_ids). Тест = бой."""
    ready: list[dict] = []
    no_vision: list[int] = []
    for e in exits:
        if vision_present.get(int(e["id"])):
            ready.append(e)
        else:
            no_vision.append(int(e["id"]))
    return ready, no_vision


def classify_stale_exits(linked: set[int], servers_by_id: dict[int, dict],
                         to_exit_addrs: dict[int, str] | None = None, *,
                         relink: bool = True, force_repoint=None) -> dict:
    """Чистая классификация СВЯЗАННЫХ (на origin) exit'ов на 4 корзины (тест = бой).
    Вход: `linked` — exit_id'ы размеченных на origin from-cdn инбаундов (маркер «| #<id>»);
    `servers_by_id` — {id: server} из БД; `to_exit_addrs` — {exit_id: address} адресов
    outbound'ов to-exit-<id> на origin (из dump-config). Корзины:
      • gone     — exit_id нет в БД (сервер удалён) → связь мёртвая;
      • disabled — сервер есть, но НЕ активный exit (is_active=False ЛИБО is_origin=True);
      • repoint  — активный exit, но адрес to-exit-<id> на origin ≠ текущему домену в БД
                   (сменился домен/IP), ЛИБО exit ∈ force_repoint. ТОЛЬКО при relink (иначе
                   удалять нечем заменить — клиент потеряет exit; смена домена остаётся в keep);
      • keep     — валидная связь, не трогаем.
    `force_repoint` — exit_id'ы, КОТОРЫЕ ТОЧНО надо пере-связать (адрес сменился — известно
    из enroll), БЕЗ сверки с `to_exit_addrs`: нужно, когда агент origin СТАРЫЙ и не отдаёт
    `to_exit_addrs` (тогда detect по адресу не срабатывает, а `linked` из remarks — есть).
    gone/disabled удаляются БЕЗ пере-создания; repoint удаляется и пере-создаётся link'ом
    (link_origin пропускает уже-связанные → без удаления дрейф домена не чинится)."""
    addrs = to_exit_addrs or {}
    forced = {int(x) for x in (force_repoint or ())}
    gone: list[int] = []
    disabled: list[int] = []
    repoint: list[int] = []
    keep: list[int] = []
    for eid in sorted(int(x) for x in linked):
        srv = servers_by_id.get(eid)
        if not srv:
            gone.append(eid)
            continue
        if not srv.get("is_active") or srv.get("is_origin"):
            disabled.append(eid)
            continue
        cur = str(addrs.get(eid) or addrs.get(str(eid)) or "").strip()
        want = _exit_domain(srv)
        addr_changed = bool(cur and want and cur != want)
        if relink and (addr_changed or eid in forced):
            repoint.append(eid)
            continue
        keep.append(eid)
    return {"gone": gone, "disabled": disabled, "repoint": repoint, "keep": keep}


async def link_origin(origin_id, *, dry_run: bool = False, actor: str = "admin") -> dict:
    """Обёртка: гард от параллельных ЖИВЫХ прогонов на эту origin-ноду (dry_run — не
    гардим), затем `_link_origin_locked`; слот освобождается в finally."""
    if not dry_run and not _try_acquire_provision(origin_id):
        return {"ok": False, "origin_id": int(origin_id),
                "error": "провижн уже идёт на этой ноде — дождитесь завершения"}
    try:
        return await _link_origin_locked(origin_id, dry_run=dry_run, actor=actor)
    finally:
        if not dry_run:
            _release_provision(origin_id)


async def clean_origin_exits(origin_id, *, dry_run: bool = True, relink: bool = True,
                             actor: str = "admin", force_repoint=None,
                             force_all: bool = False) -> dict:
    """Снять с origin-ноды НЕДЕЙСТВИТЕЛЬНЫЕ связи с exit'ами (три кейса —
    `classify_stale_exits`) и, при relink, пере-связать активные.

    Зачем: `link_origin` ИДЕМПОТЕНТНО пропускает уже-размеченные exit'ы (маркер «| #<id>»),
    поэтому сам по себе НЕ чинит: (1) exit удалён из БД, (2) exit выключен, (3) у exit'а
    сменился домен/IP (адрес to-exit-<id> на origin устарел) — во всех трёх на origin
    остаётся мёртвая/неверная связь. Эта операция их детектит и удаляет
    (`origin-del-exit`, --no-restart → один финальный restart). Кейс (3) после удаления
    пере-создаётся через `_link_origin_locked` (уже с новым доменом) при relink=True.

    dry_run=True (деф.) — только классификация, НИЧЕГО не трогаем. relink=False — только
    чистка стейла (gone/disabled); смена домена тогда НЕ трогается (repoint требует relink,
    иначе удалили бы связь без замены → клиент потерял бы exit). За флагом NODE_SSH_ENABLED.
    Гард от параллельных ЖИВЫХ прогонов — тот же слот, что у link_origin."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        origin = await server_store.get_server(conn, origin_id)
        if not origin:
            return {"ok": False, "error": f"сервер #{origin_id} не найден"}
        if not origin.get("is_origin"):
            return {"ok": False, "error": "сервер не помечен origin (нет флага «мост»)"}
        all_srv = await server_store.list_servers(conn)
    servers_by_id = {int(s["id"]): s for s in all_srv}

    # dump-config origin → размеченные exit'ы (linked) + пер-exit адреса to-exit-<id>.
    res = await node_ssh.run(origin, "dump-config")
    if not (res.ok and res.data):
        return {"ok": False, "origin_id": int(origin_id),
                "error": res.error or "dump-config не удался (старый агент? нода недоступна?)"}
    linked: set[int] = set()
    for rk in (res.data.get("remarks") or []):
        mk = bypass.parse_conn_marker(rk)
        if mk.get("kind") == "exit" and mk.get("exit_id") is not None:
            linked.add(int(mk["exit_id"]))
    to_exit_addrs = res.data.get("to_exit_addrs") or {}

    # force_all → принудительно пере-связать ВСЕ размеченные exit'ы (когда агент origin старый
    # и не отдаёт to_exit_addrs → detect по адресу не работает; кнопка «Пере-связать
    # принудительно»). classify отфильтрует gone/disabled, остальным выставит repoint.
    _force = set(linked) if force_all else force_repoint
    buckets = classify_stale_exits(linked, servers_by_id, to_exit_addrs, relink=relink,
                                   force_repoint=_force)
    to_delete = buckets["gone"] + buckets["disabled"] + buckets["repoint"]

    base = {"origin_id": int(origin_id), "linked": sorted(linked),
            "relink": bool(relink), **buckets}
    if dry_run:
        return {"ok": True, "dry_run": True, **base,
                "msg": (f"удалить: {len(to_delete)} "
                        f"(нет в БД {len(buckets['gone'])}, выкл {len(buckets['disabled'])}, "
                        f"сменился домен {len(buckets['repoint'])}); оставить {len(buckets['keep'])}"
                        + ("; затем пере-связать активные" if relink else ""))}
    if not to_delete and not relink:
        return {"ok": True, "dry_run": False, **base,
                "msg": "недействительных связей не найдено"}

    if not _try_acquire_provision(origin_id):
        return {"ok": False, **base,
                "error": "провижн уже идёт на этой ноде — дождитесь завершения"}
    try:
        deleted: list[dict] = []
        for eid in to_delete:
            spec = _spec_b64({"exit_id": int(eid)})
            r = await node_ssh.run(origin, "origin-del-exit", spec, "--no-restart")
            msg = (r.data or {}).get("msg")
            deleted.append({"exit_id": int(eid), "ok": r.ok, "msg": msg, "error": r.error})
            log.info("clean_origin_exits origin=%s actor=%s del exit=%s ok=%s msg=%s err=%s",
                     origin_id, actor, eid, r.ok, msg, r.error)
            if not r.ok:
                return {"ok": False, **base, "deleted": deleted,
                        "error": f"origin-del-exit #{eid} не прошёл: {r.error or msg}"}
        # Применяем удаления ОДНИМ рестартом (origin-del-exit шли --no-restart). Пропускаем,
        # если relink сам пере-создаст и рестартнёт (repoint-кейс) — его финальный рестарт
        # применит и удаления; иначе (чистка без пере-связки) рестартим здесь.
        relink_result = None
        if relink:
            relink_result = await _link_origin_locked(origin_id, dry_run=False, actor=actor)
            # Если link ничего не связал (нет готовых exit'ов) — он НЕ рестартил, а у нас
            # есть неприменённые удаления → добиваем рестартом.
            if to_delete and not relink_result.get("steps"):
                await node_ssh.run(origin, "restart-xui")
        elif to_delete:
            await node_ssh.run(origin, "restart-xui")
        ok = all(d["ok"] for d in deleted) and (relink_result is None or relink_result.get("ok", True))
        msg = (f"удалено связей: {len(deleted)}"
               + (f"; пере-связано: {len(relink_result.get('exit_ids') or []) if relink_result else 0}"
                  if relink else ""))
        # ⚠️ Пере-связка не прошла → явно это называем + частая причина (socket-sshd рвёт SSH
        # на рестарте xray → ConnectionRefused на origin-add-exit; лечится persistent-sshd).
        # Если при этом удалили repoint-exit'ы — они СЕЙЧАС БЕЗ связи (отвязаны, не пере-созданы).
        if relink and relink_result and not relink_result.get("ok"):
            _rerr = str(relink_result.get("error") or "")
            if buckets.get("repoint"):
                _stranded = ", ".join(f"#{e}" for e in buckets["repoint"])
                msg += (f"\n⚠️ ПЕРЕ-СВЯЗКА НЕ ПРОШЛА — exit {_stranded} сейчас БЕЗ связи с origin "
                        f"(отвязан, не пере-создан). Причина: {_rerr}")
            else:
                msg += f"\n⚠️ ПЕРЕ-СВЯЗКА НЕ ПРОШЛА: {_rerr}"
            if "ConnectionRefused" in _rerr or "Errno 111" in _rerr:
                msg += ("\n→ origin на socket-sshd рвёт SSH при рестарте xray. Обнови node-agent "
                        "origin + «SSH: закрыть пароль» (persistent sshd), затем повтори.")
        return {"ok": bool(ok), "dry_run": False, **base, "deleted": deleted,
                "relink_result": relink_result, "msg": msg}
    finally:
        _release_provision(origin_id)


async def repoint_exit_on_all_origins(exit_id, *, actor: str = "enroll") -> dict:
    """Пере-связать exit `exit_id` на ВСЕХ origin-нодах, где он размечен — после смены его
    IP/домена (enroll edit). ФОРС: не ждём detect по `to_exit_addrs` (на старом агенте origin
    его нет), а передаём `force_repoint={exit_id}` → classify помечает его repoint, если он в
    `linked` (linked читается из remarks — есть и у старого агента). За NODE_SSH_ENABLED
    (внутри clean_origin_exits/link_origin). Best-effort: сбой одной origin не роняет другие."""
    if not config.NODE_SSH_ENABLED:
        return {"ok": False, "skipped": True, "msg": "NODE_SSH_ENABLED off"}
    eid = int(exit_id)
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        servers = await server_store.list_servers(conn)
    origins = [s for s in servers if s.get("is_origin") and s.get("is_active")
               and int(s["id"]) != eid]
    results = []
    for o in origins:
        try:
            r = await clean_origin_exits(int(o["id"]), dry_run=False, relink=True,
                                         actor=actor, force_repoint={eid})
            results.append({"origin_id": int(o["id"]), "ok": r.get("ok"),
                            "repoint": r.get("repoint"), "msg": r.get("msg")})
            log.info("repoint_exit_on_all_origins exit=%s origin=%s ok=%s repoint=%s",
                     eid, o["id"], r.get("ok"), r.get("repoint"))
        except Exception as e:  # noqa: BLE001 — одна origin не должна ронять остальные
            log.warning("repoint_exit exit=%s origin=%s failed: %s", eid, o["id"], e)
            results.append({"origin_id": int(o["id"]), "ok": False, "error": str(e)})
    return {"ok": True, "exit_id": eid, "origins": results}


async def sync_origin_inbounds(origin_id, node_stream: dict, *, dry_run: bool = True,
                               actor: str = "admin") -> dict:
    """Фаза 2 CDN-шаблонов: перезаписать `stream_settings` ВСЕХ from-cdn инбаундов
    origin по нода-части шаблона (`node_stream`), СОХРАНЯЯ уникальное (path каждого +
    колонки port/listen/remark/tag). Один глагол `sync-from-cdn` на ноду → ОДИН
    restart x-ui (моргание каналов на секунды, как link_origin). `dry_run=True` (дефолт)
    — нода только считает, что изменит, ничего не пишет и не рестартит. За NODE_SSH_ENABLED.

    node_stream шаблон должен быть ПОЛНЫМ stream_settings (network/security/xhttp/sockopt)
    — его крафтит юзер в cdn_templates.json как рабочую пару к client_stream; тут лишь
    минимальный гард (dict + xhttpSettings). Логика подстановки path — `node-agent`
    (jq), инвариант — чистая `node_stream_for_path`."""
    if not isinstance(node_stream, dict) or not node_stream:
        return {"ok": False, "error": "пустой node_stream шаблона"}
    if "xhttpSettings" not in node_stream:
        return {"ok": False,
                "error": "node_stream без xhttpSettings — не похоже на from-cdn инбаунд"}
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        origin = await server_store.get_server(conn, origin_id)
    if not origin:
        return {"ok": False, "error": f"сервер #{origin_id} не найден"}
    if not origin.get("is_origin"):
        return {"ok": False, "error": "сервер не помечен origin (нет флага «мост»)"}
    spec = _spec_b64({"node_stream": node_stream, "dry_run": bool(dry_run)})
    r = await node_ssh.run(origin, "sync-from-cdn", spec)
    if not r.ok:
        return {"ok": False, "origin_id": int(origin_id), "dry_run": bool(dry_run),
                "error": r.error or (r.data or {}).get("msg") or "sync-from-cdn не удался",
                "data": r.data}
    return {"ok": True, "origin_id": int(origin_id), "dry_run": bool(dry_run),
            "data": r.data}


def sub_proxy_spec(sub_path: str, master: str, *, dry_run: bool = True,
                   remove: bool = False) -> dict:
    """Спека для node-agent `set-sub-proxy` (Часть 2: подписка через CDN).
    remove=True → снять фичу (sub_path/master не нужны). Иначе валидируем sub_path
    (РОВНО 8 букв/цифр, reuse bypass.valid_sub_path) и master (хост; из URL срезаем
    схему/путь). Бросает ValueError на невалид. Чистая, тест=бой."""
    if remove:
        return {"remove": True, "dry_run": bool(dry_run)}
    sp = bypass.valid_sub_path(sub_path)
    if not sp:
        raise ValueError("sub_path должен быть РОВНО 8 букв/цифр")
    m = (master or "").strip().rstrip("/")
    if "://" in m:
        m = m.split("://", 1)[1]
    m = m.split("/")[0]
    if not (m and len(m) <= 253 and all(c.isalnum() or c in ".-" for c in m)):
        raise ValueError("master — хост (буквы/цифры/.-)")
    return {"sub_path": sp, "master": m, "dry_run": bool(dry_run)}


async def push_sub_proxy(origin_id, sub_path: str, master: str, *,
                         dry_run: bool = True, remove: bool = False,
                         actor: str = "admin") -> dict:
    """Назначить/снять на origin-ноде nginx location /<SUB_PATH>/ → proxy на мастер
    (Часть 2). Один глагол `set-sub-proxy`: сниппет + идемпотентный include в
    server-блок appaz, `nginx -t` + ОТКАТ при провале. dry_run=True (дефолт) — нода
    только показывает, что изменит (ничего не пишет/не reload'ит). remove=True —
    снять (чистый откат фичи на ноде). За NODE_SSH_ENABLED."""
    try:
        spec = sub_proxy_spec(sub_path, master, dry_run=dry_run, remove=remove)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        origin = await server_store.get_server(conn, origin_id)
    if not origin:
        return {"ok": False, "error": f"сервер #{origin_id} не найден"}
    if not origin.get("is_origin"):
        return {"ok": False, "error": "сервер не помечен origin (нет флага «мост»)"}
    r = await node_ssh.run(origin, "set-sub-proxy", _spec_b64(spec))
    base = {"origin_id": int(origin_id), "dry_run": bool(dry_run),
            "remove": bool(remove)}
    if not r.ok:
        return {"ok": False, **base,
                "error": r.error or (r.data or {}).get("msg") or "set-sub-proxy не удался",
                "data": r.data}
    return {"ok": True, **base, "data": r.data}


def panel_proxy_spec(proxy_path: str, allow_ip: str = "", *,
                     dry_run: bool = True, remove: bool = False) -> dict:
    """Спека для node-agent `set-panel-proxy` (panel-over-443: доступ мастера к панели
    ноды через её nginx на 443). remove=True → снять (proxy_path не нужен). Иначе
    валидируем proxy_path (16-128 букв/цифр — длинный секрет, зеркало regex ноды) и
    опц. allow_ip (IP мастера для `allow; deny all;`). Бросает ValueError на невалид.
    Чистая, тест=бой."""
    if remove:
        return {"remove": True, "dry_run": bool(dry_run)}
    pp = (proxy_path or "").strip()
    if not (16 <= len(pp) <= 128 and pp.isalnum() and pp.isascii()):
        raise ValueError("proxy_path должен быть 16-128 букв/цифр (латиница)")
    spec = {"proxy_path": pp, "dry_run": bool(dry_run)}
    ip = (allow_ip or "").strip()
    if ip:
        if not (3 <= len(ip) <= 45 and all(c in "0123456789abcdefABCDEF:." for c in ip)):
            raise ValueError("allow_ip — IP-адрес")
        spec["allow_ip"] = ip
    return spec


async def push_panel_proxy(server_id, proxy_path: str, allow_ip: str = "", *, server=None,
                           dry_run: bool = True, remove: bool = False,
                           actor: str = "admin") -> dict:
    """Назначить/снять на ноде (ЛЮБОЙ, не только origin — панели на всех нодах) nginx
    location /<proxy_path>/ на 443 → ЛОКАЛЬНАЯ панель 3x-ui (panel-over-443). Глагол
    `set-panel-proxy`: сниппет + идемпотентный include в server-блок appaz, `nginx -t`
    + ОТКАТ. dry_run=True (деф.) — нода только показывает. remove=True — снять. На
    ЖИВОМ (не dry) успехе пишем `servers.panel_proxy_path` (set → proxy_path, remove →
    NULL) + сбрасываем кэш активных серверов, чтобы `_base_url` сразу пошёл новым путём.
    За NODE_SSH_ENABLED."""
    try:
        spec = panel_proxy_spec(proxy_path, allow_ip, dry_run=dry_run, remove=remove)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    pool = await db.get_pool()
    bulk_panel = server is not None
    if not bulk_panel:
        async with pool.acquire() as conn:
            server = await server_store.get_server(conn, server_id)
    if not server:
        return {"ok": False, "error": f"сервер #{server_id} не найден"}
    r = await node_ssh.run(server, "set-panel-proxy", _spec_b64(spec), bulk_panel=bulk_panel)
    base = {"server_id": int(server_id), "dry_run": bool(dry_run),
            "remove": bool(remove)}
    if not r.ok:
        return {"ok": False, **base,
                "error": r.error or (r.data or {}).get("msg") or "set-panel-proxy не удался",
                "data": r.data}
    # Живой (не dry) успех → фиксируем per-server путь, чтобы _base_url пошёл через 443.
    if not dry_run:
        new_val = None if remove else spec["proxy_path"]
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE servers SET panel_proxy_path = $1 WHERE id = $2",
                    new_val, int(server_id))
            await server_store.invalidate_servers()
        except Exception as e:                        # noqa: BLE001 — SSH уже применён
            log.error("panel-proxy persistence server=%s cause=%s", server_id, type(e).__name__)
            return {"ok": False, **base, "error": "SSH выполнен, не удалось сохранить путь панели или обновить кэш"}
    return {"ok": True, **base, "data": r.data}


async def unhide_inbounds(server_id, *, actor: str = "admin") -> dict:
    """Сделать ВСЕ инбаунды ноды видимыми в панели (глагол `unhide-inbounds`): форк 3x-ui
    скоупит inbounds/list по user_id токена → инбаунд с чужим user_id СКРЫТ («id 1 занят, а
    в панели пусто»). НЕ удаляет (владелец сам решит, что это). За NODE_SSH_ENABLED."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        server = await server_store.get_server(conn, server_id)
    if not server:
        return {"ok": False, "error": f"сервер #{server_id} не найден"}
    r = await node_ssh.run(server, "unhide-inbounds")
    if not r.ok:
        return {"ok": False, "server_id": int(server_id),
                "error": r.error or (r.data or {}).get("msg") or "unhide-inbounds не удался",
                "data": r.data}
    return {"ok": True, "server_id": int(server_id), "data": r.data}


async def list_node_ips(server_id, *, actor: str = "admin") -> dict:
    """read-only: IP ноды для мульти-IP finalize С МАСТЕРА (глагол `list-ips`):
    {ips, taken (заняты инбаундами), free (кандидаты под ВХОД/nginx), nginx_ip
    (текущий вход), egress (текущий выход)}. Ничего не меняет. За NODE_SSH_ENABLED."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        server = await server_store.get_server(conn, server_id)
    if not server:
        return {"ok": False, "error": f"сервер #{server_id} не найден"}
    r = await node_ssh.run(server, "list-ips")
    if not r.ok:
        return {"ok": False, "server_id": int(server_id),
                "error": r.error or (r.data or {}).get("msg") or "list-ips не удался"}
    d = r.data or {}
    return {"ok": True, "server_id": int(server_id),
            "ips": d.get("ips") or [], "taken": d.get("taken") or [],
            "free": d.get("free") or [], "nginx_ip": d.get("nginx_ip") or "",
            "egress": d.get("egress") or "",
            "has_xray_config": bool(d.get("has_xray_config"))}


async def _set_node_ip(server_id, verb: str, ip: str, *, dry_run: bool) -> dict:
    """Общий путь set-ingress-ip/set-egress-ip: валидируем IP, резолвим ноду, шлём
    глагол с `{ip,dry_run}`. nginx -t / ipify-проверка + авто-откат живут на ноде."""
    ip = (ip or "").strip()
    if not valid_ipv4(ip):
        return {"ok": False, "error": f"не IPv4: {ip!r}"}
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        server = await server_store.get_server(conn, server_id)
    if not server:
        return {"ok": False, "error": f"сервер #{server_id} не найден"}
    r = await node_ssh.run(server, verb, _spec_b64({"ip": ip, "dry_run": bool(dry_run)}))
    base = {"server_id": int(server_id), "ip": ip, "dry_run": bool(dry_run), "verb": verb}
    if not r.ok:
        return {"ok": False, **base,
                "error": r.error or (r.data or {}).get("msg") or f"{verb} не удался",
                "data": r.data}
    return {"ok": True, **base, "data": r.data}


async def set_node_ingress_ip(server_id, ip: str, *, dry_run: bool = True,
                              actor: str = "admin") -> dict:
    """Привязать nginx ноды к IP (ВХОД) неинтерактивно (глагол `set-ingress-ip` →
    bind-nginx-ip.sh HTTP_IP=<ip>). IP должен быть на ноде и СВОБОДЕН от инбаундов.
    nginx -t + авто-откат на ноде. dry_run=True (деф.) — только план. За NODE_SSH_ENABLED."""
    return await _set_node_ip(server_id, "set-ingress-ip", ip, dry_run=dry_run)


async def set_node_egress_ip(server_id, ip: str, *, dry_run: bool = True,
                             actor: str = "admin") -> dict:
    """Единый ВЫХОДНОЙ IP ноды (глагол `set-egress-ip` → set-egress-ip.sh EGRESS=<ip>,
    src у default-route). ipify-проверка + авто-откат на ноде. dry_run=True (деф.) —
    только план. За NODE_SSH_ENABLED."""
    return await _set_node_ip(server_id, "set-egress-ip", ip, dry_run=dry_run)


def egress_tunnel_spec(exit_id: int) -> dict:
    """Детерминированные параметры IPIP-туннеля egress для exit-ноды (чистая, тест=бой).
    /30 из 10.201.0.0/16 по exit_id → ОДИН бек обслуживает МНОГО exit'ов без коллизий
    (свой туннель/подсеть на каждого). back=.1, exit=.2. Имя на беке уникально
    (siha-egr-<id>), на exit одно (siha-egress; у exit'а один бек). table/fwmark фикс."""
    n = int(exit_id)
    off = (n * 4) & 0xFFFF                      # в пределах /16; шаг 4 → /30-выравнивание
    o3, o4 = (off >> 8) & 0xFF, off & 0xFF
    back_ip = f"10.201.{o3}.{o4 + 1}"
    exit_ip = f"10.201.{o3}.{o4 + 2}"
    return {
        "exit_tun_name": "siha-egress",
        "back_tun_name": f"siha-egr-{n}",
        "back_cidr": f"{back_ip}/30",
        "exit_cidr": f"{exit_ip}/30",
        "back_ip": back_ip,
        "exit_ip": exit_ip,
        "table_id": 51,
        "fwmark": "0x1",
    }


def _master_ips() -> list[str]:
    """IPv4 МАСТЕРА (из EDGE_MASTER_ADDR) для policy-route exception на egress-нодах: их трафик
    к мастеру должен идти ПРЯМО (main), а не через egress-туннель — иначе у deploy-прокси ноды
    (проксирует бутстрап бека на мастер) запрос к мастеру ушёл бы на заблокированный бек. Пусто
    (адрес не задан/не резолвится) → без исключения (прежнее поведение)."""
    addr = _url_host(config.EDGE_MASTER_ADDR)
    if not addr:
        return []
    try:
        infos = socket.getaddrinfo(addr, None, socket.AF_INET)
    except OSError:
        infos = []
    # Registration may see only localhost. Fall back to the configured public addresses.
    from stores.edge_domains import parse_ip_list
    from stores.edge_inventory import public
    candidates=[info[4][0] for info in infos] + parse_ip_list(config.EDGE_MASTER_IPS)
    return sorted({ip for ip in candidates if valid_ipv4(ip) and public(ip)})


def _url_host(u) -> str:
    """Голый host из URL/адреса (без схемы/userinfo/порта/пути)."""
    s = str(u or "").strip()
    s = s.split("://", 1)[-1].split("@", 1)[-1].split("/", 1)[0]
    return s.split(":", 1)[0].strip()


def _master_hosts() -> list[str]:
    """ХОСТ(ы) мастера/раздачи для direct-правила egress-ноды — нода резолвит их САМА (её IP
    назначения), надёжнее master-резолва (_master_ips): у мастера хост мог дать другой/пустой IP
    (боевой баг ноя-2026 — update-agent на egress-ноде таймаутил). Берём EDGE_MASTER_ADDR +
    host(NODE_DEPLOY_BASE_URL); не-IP, непустые, уникальные (IP и так идут в master_ips)."""
    out: list[str] = []
    for raw in (config.EDGE_MASTER_ADDR, config.NODE_DEPLOY_BASE_URL):
        h = _url_host(raw)
        if h and not valid_ipv4(h) and h not in out:
            out.append(h)
    return out


def _peer_ip(server: dict) -> str:
    """Публичный IP сервера для IPIP-remote: host если IPv4, иначе DNS-резолв host."""
    h = (server.get("host") or "").strip()
    if valid_ipv4(h):
        return h
    try:
        import socket
        return socket.gethostbyname(h)
    except Exception:  # noqa: BLE001 — не резолвится → вызывающий вернёт ошибку
        return ""


def _bek_pseudo_server(exit_server_id, bek_host: str, bek_ssh_port) -> dict:
    """Псевдо-сервер для node_ssh.run на БЕК (бек НЕ серверная карточка — SSH по host+port).
    id синтетический (отрицательный) — чтобы пер-нодовый lock не пересёкся с реальными."""
    try:
        port = int(bek_ssh_port or config.NODE_SSH_PORT)
    except (TypeError, ValueError):
        port = config.NODE_SSH_PORT
    return {"id": -abs(int(exit_server_id)), "name": f"bek-of-{exit_server_id}",
            "host": bek_host, "ssh_port": port}


def egress_setup_bek_spec(bek_host: str, bek_ssh_port, gw_args: dict) -> dict:
    """Спека для глагола `egress-setup-bek` на EXIT (мастер→exit→бек; IP бека заблокирован для
    мастера напрямую). Exit зайдёт SSH на бек egress-ключом и прогонит `egress-gw` с gw_args
    (та же спека, что и прямой egress-gw). Чистая (тест=бой)."""
    try:
        port = int(bek_ssh_port or config.NODE_SSH_PORT)
    except (TypeError, ValueError):
        port = config.NODE_SSH_PORT
    return {"bek_host": str(bek_host or "").strip(), "bek_ssh_port": port,
            "gw_spec": dict(gw_args or {})}


async def push_egress_back(exit_server_id, *, bek_host=None, bek_ssh_port=None,
                           dry_run: bool = True, remove: bool = False,
                           actor: str = "admin") -> dict:
    """«Привязать/отвязать бек»: поднять IPIP-egress exit→бек на ОБОИХ концах по SSH.
    Бек — ПОЛЯ на карточке exit (`servers.bek_host`/`bek_ssh_port`), НЕ отдельная карточка;
    SSH на бек идёт по host+port тем же backend-ключом. `bek_host`/`bek_ssh_port`-override
    (из «Привязать бек»/enroll ДО сохранения) важнее сохранённых полей. Бек (глагол egress-gw:
    MASQUERADE+ufw-lockdown) + exit (egress-via: connmark+policy-route). Порядок: apply —
    СПЕРВА бек (шлюз готов), потом exit; remove — СПЕРВА exit, потом бек. Если на apply бек не
    поднялся — exit НЕ трогаем. dry_run (деф.) — план. За NODE_SSH_ENABLED."""
    if not config.NODE_SSH_ENABLED:
        return {"ok": False, "skipped": True, "error": "NODE_SSH_ENABLED=false"}
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        exit_srv = await server_store.get_server(conn, exit_server_id)
    if not exit_srv:
        return {"ok": False, "error": f"exit-сервер #{exit_server_id} не найден"}
    _bh = (bek_host if bek_host is not None else exit_srv.get("bek_host") or "").strip()
    _bp = bek_ssh_port if bek_ssh_port is not None else exit_srv.get("bek_ssh_port")
    if not _bh:
        return {"ok": False, "error": "бек не привязан к этой ноде (пусто bek_host)"}
    back_srv = _bek_pseudo_server(exit_server_id, _bh, _bp)
    exit_peer, back_peer = _peer_ip(exit_srv), _peer_ip(back_srv)
    if not valid_ipv4(exit_peer) or not valid_ipv4(back_peer):
        return {"ok": False,
                "error": f"не удалось определить IP концов (exit={exit_peer!r}, бек={back_peer!r})"}
    spec = egress_tunnel_spec(int(exit_server_id))
    back_ssh = int(back_srv["ssh_port"])
    gw_args = {"peer_ip": exit_peer, "tun_name": spec["back_tun_name"],
               "tun_local": spec["back_cidr"], "tun_remote": spec["exit_ip"],
               "ssh_ports": str(back_ssh), "dry_run": bool(dry_run), "remove": bool(remove)}
    import os
    direct_ips=_master_ips()
    if os.environ.get("IMPERIA_EDGE_SYNC")=="1" and not remove:
        from stores import edge_inventory
        async with pool.acquire() as c:
            inventory=await edge_inventory.sync(c)
        direct_ips=[x["ip"] for x in inventory["items"] if x["present"] and ":" not in x["ip"]]
        if inventory["warning"] or not direct_ips:
            return {"ok":False,"error":"Не удалось подтвердить IPv4 мастера для исключений IPIP"}
    via_args = {"peer_ip": back_peer, "tun_name": spec["exit_tun_name"],
                "tun_local": spec["exit_cidr"], "tun_remote": spec["back_ip"],
                "table_id": spec["table_id"], "fwmark": spec["fwmark"],
                "master_ips": direct_ips,      # к мастеру — прямо (не через туннель): IP (master-резолв)
                "master_hosts": _master_hosts(),  # + ХОСТ(ы): нода резолвит САМА (надёжнее master-резолва)
                "dry_run": bool(dry_run), "remove": bool(remove)}
    base = {"dry_run": bool(dry_run), "removed": bool(remove),
            "exit_server_id": int(exit_server_id), "bek_host": _bh,
            "tunnel": {"exit": spec["exit_cidr"], "back": spec["back_cidr"]}}

    async def _run(srv, verb, args):
        r = await node_ssh.run(srv, verb, _spec_b64(args))
        return {"ok": bool(r.ok), "msg": (r.data or {}).get("msg") or r.error or ""}

    async def _run_bek_gw(args):
        """Бек-сторона (egress-gw). EGRESS_VIA_EXIT_ENABLED → мастер→exit→бек (IP бека
        заблокирован для мастера напрямую): сперва кладём egress-ключ на exit (идемпотентно),
        затем exit сам заходит на бек и гонит egress-gw. Иначе — легаси мастер→бек напрямую."""
        if config.EGRESS_VIA_EXIT_ENABLED:
            from stores import egress_key as _egk
            _priv = _egk.egress_private_openssh(config.SERVERS_FERNET_KEY)
            if not _priv:
                return {"ok": False, "via_exit": True,
                        "msg": "egress-ключ не деривится (SERVERS_FERNET_KEY пуст) — мастер→exit→бек невозможен"}
            ik = await node_ssh.run(exit_srv, "install-egress-key",
                                    _spec_b64({"key": _priv}))
            if not ik.ok:
                return {"ok": False, "via_exit": True,
                        "msg": f"install-egress-key на exit не прошёл: {ik.error or (ik.data or {}).get('msg') or ''}"}
            spec = egress_setup_bek_spec(_bh, back_ssh, args)
            r = await node_ssh.run(exit_srv, "egress-setup-bek", _spec_b64(spec))
            return {"ok": bool(r.ok), "via_exit": True,
                    "msg": (r.data or {}).get("msg") or r.error or ""}
        return await _run(back_srv, "egress-gw", args)            # легаси: мастер→бек напрямую

    base["via_exit"] = bool(config.EGRESS_VIA_EXIT_ENABLED)
    if remove:
        via_res = await _run(exit_srv, "egress-via", via_args)   # сперва снять маршрутизацию на exit
        gw_res = await _run_bek_gw(gw_args)                       # затем бек (всегда, даже если exit частично)
        return {**base, "ok": bool(via_res["ok"] and gw_res["ok"]), "gw": gw_res, "via": via_res}
    gw_res = await _run_bek_gw(gw_args)                           # сперва поднять шлюз на беке
    if not gw_res["ok"]:
        return {**base, "ok": False, "gw": gw_res,
                "via": {"ok": False, "msg": "пропущен — бек-шлюз не готов"},
                "error": "egress-gw (бек) не удался — exit не трогали (egress остался прямым)"}
    via_res = await _run(exit_srv, "egress-via", via_args)        # затем пустить egress на exit
    out = {**base, "ok": bool(via_res["ok"]), "gw": gw_res, "via": via_res}
    if not via_res["ok"]:
        # бек подняли, а egress-via на EXIT упал → явный top-level error (иначе диагностика
        # показывала success-msg бека и маскировала реальную причину на exit).
        out["error"] = f"egress-via на exit не удался: {via_res.get('msg') or 'см. логи ноды'}"
    return out


async def push_edge_site(server_id, domain: str, *, purpose: str, sub_path: str,
                         master_addr: str, cert_pem: str = "", key_pem: str = "",
                         dry_run: bool = True, remove: bool = False,
                         serve_lk: bool = False, actor: str = "admin") -> dict:
    """Раскатать/снять edge-домен на НОДЕ (server_id): ОТДЕЛЬНЫЙ nginx server-блок
    (`server_name <domain>` → proxy на СТАБИЛЬНЫЙ адрес мастера) + ПЕР-ДОМЕННЫЙ серт.
    Верб `set-edge-site`: conf.d + /etc/ssl/edge/<domain>/, nginx -t + ОТКАТ.
    dry_run=True (деф.) — нода только показывает, что изменит. remove=True — снять.
    За NODE_SSH_ENABLED. conf строит edge_proxy, серт читает вызывающий (с мастера).
    Маскировочный appaz-блок ноды и её собственный серт (/etc/ssl/private) НЕ трогаются."""
    from stores import edge_proxy
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        srv = await server_store.get_server(conn, server_id)
    base = {"server_id": int(server_id), "domain": edge_proxy.normalize_domain(domain),
            "dry_run": bool(dry_run), "remove": bool(remove)}
    if not srv:
        return {"ok": False, **base, "error": f"сервер #{server_id} не найден"}
    if remove:
        spec = {"domain": base["domain"], "remove": True, "dry_run": bool(dry_run)}
    else:
        ok, msg = edge_proxy.deploy_ok(domain, master_addr, purpose)
        if not ok:
            return {"ok": False, **base, "error": msg}
        if not cert_pem or not key_pem:
            return {"ok": False, **base, "error": "пустой серт/ключ (не прочитан с мастера)"}
        conf = edge_proxy.build_edge_server_block(
            domain, purpose=purpose, sub_path=sub_path, master_addr=master_addr,
            serve_lk=serve_lk)
        spec = {"domain": base["domain"], "conf": conf,
                "cert": cert_pem, "key": key_pem, "dry_run": bool(dry_run)}
    r = await node_ssh.run(srv, "set-edge-site", _spec_b64(spec))
    if not r.ok:
        return {"ok": False, **base,
                "error": r.error or (r.data or {}).get("msg") or "set-edge-site не удался",
                "data": r.data}
    return {"ok": True, **base, "data": r.data}


async def _link_origin_locked(origin_id, *, dry_run: bool = False, actor: str = "admin") -> dict:
    """Связать origin-мост со всеми активными exit-нодами (мульти-exit веер).
    Грузит origin + exits, автодетектит egress-IP origin, читает эталоны+уже-связанные
    exit'ы (dump-config), клонит спеки по-exit, гоняет link_origin_plan через
    forced-command обёртку. Уже размеченные exit'ы пропускает (идемпотентно).
    dry_run → только план. За флагом NODE_SSH_ENABLED."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        origin = await server_store.get_server(conn, origin_id)
        if not origin:
            return {"ok": False, "error": f"сервер #{origin_id} не найден"}
        if not origin.get("is_origin"):
            return {"ok": False, "error": "сервер не помечен origin (нет флага «мост»)"}
        all_srv = await server_store.list_servers(conn)
    exits_all = [s for s in all_srv if s.get("is_active") and not s.get("is_origin")]
    if not exits_all:
        return {"ok": False, "error": "нет активных exit-нод для связывания"}

    origin_ips = await _origin_public_ips(origin)
    if not origin_ips:
        return {"ok": False, "error": "не удалось определить egress-IP origin-ноды"}
    origin_ip = origin_ips[0]

    if not config.NODE_BRIDGE_UUID and not dry_run:
        return {"ok": False, "error": "NODE_BRIDGE_UUID не задан (credstore)"}

    templates, linked = await _origin_templates(origin)
    exits = [e for e in exits_all if int(e["id"]) not in linked]
    if not exits:
        return {"ok": True, "origin_id": int(origin_id), "origin_ip": origin_ip,
                "exit_ids": [], "skipped": sorted(linked), "skipped_no_vision": [],
                "steps": [], "msg": "все активные exit'ы уже связаны с origin"}

    # Гард готовности exit: связываем ТОЛЬКО ноды с Vision-инбаундом (их сделали
    # exit'ом через make_exit). Нет Vision → нода не принимает тоннель (to-exit
    # outbound был бы в пустоту) → пропускаем. Проверяем dump-config каждого кандидата.
    vision_present: dict[int, bool] = {}
    for e in exits:
        r = await node_ssh.run(e, "dump-config")
        vision_present[int(e["id"])] = bool(r.ok and r.data and r.data.get("vision"))
    exits, no_vision = partition_ready_exits(exits, vision_present)
    if not exits:
        return {"ok": True, "origin_id": int(origin_id), "origin_ip": origin_ip,
                "exit_ids": [], "skipped": sorted(linked),
                "skipped_no_vision": sorted(no_vision), "steps": [],
                "msg": "нет готовых exit'ов (нет Vision-инбаунда — сначала «Сделать exit»)"}

    plan = link_origin_plan(origin, exits, origin_ip, bridge_uuid=config.NODE_BRIDGE_UUID,
                            base_port=config.NODE_ORIGIN_INBOUND_BASE_PORT,
                            padding=_padding_cfg(), templates=templates)
    if dry_run:
        return {"ok": True, "dry_run": True, "origin_id": int(origin_id),
                "origin_ip": origin_ip, "exit_ids": [int(e["id"]) for e in exits],
                "skipped": sorted(linked), "skipped_no_vision": sorted(no_vision),
                "cloned": bool(templates.get("from_cdn")),
                "steps": [{"target": s.target, "server_id": s.server_id,
                           "verb": s.verb, "args": s.args} for s in plan]}

    srv_by_id = {int(e["id"]): e for e in exits}
    srv_by_id[int(origin["id"])] = origin
    results: list[dict] = []
    for s in plan:
        server = srv_by_id.get(s.server_id)
        res = await node_ssh.run(server, s.verb, *s.args)
        msg = (res.data or {}).get("msg")
        results.append({"target": s.target, "server_id": s.server_id,
                        "verb": s.verb, "ok": res.ok, "msg": msg, "error": res.error})
        log.info("link_origin origin=%s actor=%s %s@%s ok=%s msg=%s err=%s",
                 origin_id, actor, s.verb, s.server_id, res.ok, msg, res.error)
        if not res.ok:
            return {"ok": False, "error": f"шаг «{s.verb}» на #{s.server_id} не прошёл: "
                    f"{res.error or msg}", "origin_id": int(origin_id), "steps": results}
    return {"ok": True, "origin_id": int(origin_id), "origin_ip": origin_ip,
            "exit_ids": [int(e["id"]) for e in exits], "skipped": sorted(linked),
            "skipped_no_vision": sorted(no_vision),
            "cloned": bool(templates.get("from_cdn")), "steps": results}
