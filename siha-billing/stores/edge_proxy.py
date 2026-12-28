"""Раскатка edge-домена на ноду: nginx server-блок + серт (эпик разделения
доменов/IP, LIVE-INFRA).

Нода обслуживает edge-домен ОТДЕЛЬНЫМ nginx server-блоком (`/etc/nginx/conf.d/
edge-<domain>.conf`): свой `server_name <domain>` + ПЕР-ДОМЕННЫЙ серт
(`/etc/ssl/edge/<domain>/`) + `location → мастер`. nginx матчит его по SNI ПЕРЕД
маскировочным `default_server` (`server_name _`) → маскировка ноды НЕ трогается
(блок аддитивный). Серт раздаётся с мастера (выпуск на мастере + раздача).

⚠️ `proxy_pass` ведёт на СТАБИЛЬНЫЙ адрес МАСТЕРА (его IP / master-only хост), а НЕ
на сам roundRobin-домен — иначе петля (домен резолвится и на эту ноду). Host-
заголовок = edge-домен, чтобы мастер отдал нужный vhost.

Этот модуль — ЧИСТАЯ сборка путей и текста server-блока (тест=бой). Запись на ноду
делает node-agent verb `set-edge-site` (bash, офлайн-тест), оркестрация —
`node_orchestrator`/`core.node_ssh`.
"""
from __future__ import annotations

import re

from stores.edge_domains import normalize_domain, valid_domain

EDGE_CERT_DIR_TMPL = "/etc/ssl/edge/{domain}"
EDGE_CONF_TMPL = "/etc/nginx/conf.d/edge-{domain}.conf"

# Какой location проксируем по назначению домена. site/tg_app — весь сайт («/»);
# sub/cdn — только путь подписки «/<SUB_PATH>/».
_ROOT_PURPOSES = ("site", "tg_app")
_SUB_PURPOSES = ("sub", "cdn")
# Маршруты ЛК (кабинет), которые добавляются домену с галкой serve_lk ПОВЕРХ его
# назначения — чтобы ссылка ЛК в боте (`/auth/from_bot/…`) работала через этот домен.
# Кабинет полностью инлайновый (sihaweb НЕ монтирует StaticFiles — весь CSS/JS внутри
# страницы), редирект входа относительный (`location.replace('/cabinet')`), все вызовы
# кабинета — под `/api/`. Поэтому хватает трёх префиксов. Лендинг («/»), `/pricing`,
# `/admin` НАМЕРЕННО не входят → по serve_lk-домену на сайт/админку не попасть.
_LK_LOCATIONS = ("/auth/", "/cabinet", "/api/")


def edge_cert_dir(domain: str) -> str:
    return EDGE_CERT_DIR_TMPL.format(domain=normalize_domain(domain))


def edge_conf_path(domain: str) -> str:
    return EDGE_CONF_TMPL.format(domain=normalize_domain(domain))


def edge_cert_files(domain: str) -> tuple[str, str]:
    """(fullchain, key) пути на НОДЕ для серта edge-домена."""
    d = edge_cert_dir(domain)
    return f"{d}/cert.crt", f"{d}/private.key"


def proxy_location(purpose: str, sub_path: str) -> str:
    """location для проксирования: site/tg_app → '/', sub/cdn → '/<SUB_PATH>/'.
    sub_path валиден (8 букв/цифр) — иначе для sub фолбэк на '/sub/' (легаси путь)."""
    if purpose in _ROOT_PURPOSES:
        return "/"
    sp = (sub_path or "").strip().strip("/")
    if purpose in _SUB_PURPOSES:
        return f"/{sp}/" if (len(sp) == 8 and sp.isalnum() and sp.isascii()) else "/sub/"
    return "/"


def proxy_locations(purpose: str, sub_path: str, *, serve_lk: bool = False) -> list[str]:
    """Список location-путей, которые проксирует edge-блок домена. Базовый — по
    назначению (`proxy_location`). Если serve_lk И база НЕ '/' (sub/cdn) — добавляем
    маршруты ЛК (`_LK_LOCATIONS`), чтобы ссылка ЛК работала через этот домен. База '/'
    (site/tg_app) уже покрывает кабинет → ничего не добавляем. Дедуп, порядок стабилен.
    serve_lk=False → ровно [база] (байт-в-байт прежний одиночный блок). Чистая (тест=бой)."""
    base = proxy_location(purpose, sub_path)
    locs = [base]
    if serve_lk and base != "/":
        for lk in _LK_LOCATIONS:
            if lk not in locs:
                locs.append(lk)
    return locs


def render_locations(locs, body: str) -> str:
    """Собрать один/несколько nginx `location {path} { <body> }` блоков (4-пробельный
    отступ у `location`, тело `body` — уже с 8-пробельным отступом, БЕЗ обрамляющих
    фигурных скобок). Несколько — через пустую строку. Для одного пути вывод байт-в-байт
    совпадает с прежним единственным блоком. Чистая (тест=бой)."""
    blocks = [f"    location {loc} {{\n{body}\n    }}" for loc in locs]
    return "\n\n".join(blocks)


def _master_host(master_addr: str) -> str:
    """Хост мастера из адреса (срезаем scheme/path/порт оставляем для proxy_pass —
    тут возвращаем host[:port] без scheme)."""
    s = (master_addr or "").strip()
    if "://" in s:
        s = s.split("://", 1)[1]
    return s.split("/", 1)[0].strip()


def build_edge_server_block(domain: str, *, purpose: str, sub_path: str,
                            master_addr: str, max_body_mb: int = 25,
                            serve_lk: bool = False) -> str:
    """Текст nginx server-блока для edge-домена. domain/master валидируются
    вызывающим; тут ещё раз чистим. proxy_pass → https://<master> (стабильный адрес
    мастера), Host = edge-домен. serve_lk=True у sub/cdn-домена добавляет маршруты ЛК
    (`/auth/`,`/cabinet`,`/api/`) ПОВЕРХ пути подписки; serve_lk=False → байт-в-байт
    прежний одиночный блок."""
    dom = normalize_domain(domain)
    cert, key = edge_cert_files(dom)
    mhost = _master_host(master_addr)
    body_mb = max(1, int(max_body_mb or 25))
    body = (f"        proxy_pass https://{mhost};\n"
            "        proxy_ssl_server_name on;\n"
            f"        proxy_ssl_name {dom};\n"
            "        proxy_ssl_verify on;\n"
            "        proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;\n"
            "        proxy_ssl_verify_depth 4;\n"
            f"        proxy_set_header Host {dom};\n"
            "        proxy_set_header X-Real-IP $remote_addr;\n"
            "        proxy_set_header X-Forwarded-For $remote_addr;\n"
            "        proxy_set_header X-Forwarded-Proto $scheme;\n"
            "        proxy_http_version 1.1;\n"
            "        proxy_read_timeout 120s;")
    locations = render_locations(
        proxy_locations(purpose, sub_path, serve_lk=serve_lk), body)
    return f"""# AUTO-GENERATED SihaVPN edge-proxy ({dom}, {purpose}). Правится из админки.
# Отдельный server-блок: nginx матчит по SNI ПЕРЕД маскировочным default_server.
server {{
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name {dom};

    ssl_certificate     {cert};
    ssl_certificate_key {key};
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers on;
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 1d;
    ssl_session_tickets off;

    client_max_body_size {body_mb}m;
    add_header X-Content-Type-Options "nosniff" always;

    location ~* ^/(admin|api/admin|grafana)(/|$) {{ return 404; }}
    location ~ "^/appaz-deploy/[a-f0-9]{{16,64}}/(bootstrap[.]sh|appaz-vpn[.]tar[.]gz(?:[.]sha256)?|backend_node_key[.]pub)$" {{
        limit_except GET {{ deny all; }}
        access_log off;
        error_log /dev/null emerg;
        proxy_max_temp_file_size 0;
        proxy_set_header Cookie "";
        proxy_set_header Authorization "";
{body}
    }}
    location ~* ^/appaz-deploy(?:/|$) {{ access_log off; return 404; }}
    location ~ ^/api/node/(?:token-auth|enroll-bek|egress-pubkey|server-flags|install/(?:start|preset|servers|zones|dns|proxy|telegram|event|finish))$ {{
        limit_except GET POST {{ deny all; }}
        access_log off;
        error_log /dev/null emerg;
        client_max_body_size 64k;
        client_body_buffer_size 64k;
        proxy_set_header Cookie "";
        proxy_set_header Authorization "";
{body}
    }}
    location ~* ^/api/node(/|$) {{ return 404; }}
    location = /.well-known/imperia-edge-check {{
{body}
    }}
{locations}
}}
"""


def master_cert_paths(domain: str, master_cert_dir: str = "",
                      default_tmpl: str = "/etc/letsencrypt/live/{domain}") -> tuple[str, str]:
    """(fullchain, privkey) пути серта домена НА МАСТЕРЕ (бэкенд читает их локально
    и раздаёт на ноды). `master_cert_dir` (пер-домен, напр.
    `/etc/letsencrypt/live/sihavpn.site-0001`) важнее дефолт-шаблона. certbot-
    конвенция: `fullchain.pem` + `privkey.pem`. ⚠️ certbot при пересоздании серта
    даёт суффикс `-0001` → дефолт-шаблон `<domain>` может не совпасть, тогда
    задаётся master_cert_dir в карточке домена."""
    d = (master_cert_dir or "").strip().rstrip("/")
    if not d:
        d = default_tmpl.format(domain=normalize_domain(domain)).rstrip("/")
    return f"{d}/fullchain.pem", f"{d}/privkey.pem"


def valid_master_addr(master_addr: str) -> bool:
    """Адрес мастера для proxy_pass: host или host:port (IP/домен), без пробелов.
    Пустой/мусор → False (не раскатываем, иначе битый блок)."""
    h = _master_host(master_addr)
    if not h or " " in h:
        return False
    host = h.rsplit(":", 1)[0] if ":" in h and h.rsplit(":", 1)[1].isdigit() else h
    # домен ИЛИ IPv4-подобное — лёгкая проверка (строгую делает nginx -t на ноде)
    return bool(re.match(r"^[A-Za-z0-9._-]+$", host))


def deploy_ok(domain: str, master_addr: str, purpose: str) -> tuple[bool, str]:
    """Можно ли раскатывать? Чистая проверка входных (domain/master/purpose).
    (ok, причина-ошибки|'')."""
    if not valid_domain(domain):
        return False, "неверное имя домена"
    if purpose not in (_ROOT_PURPOSES + _SUB_PURPOSES):
        return False, "неверное назначение"
    if not valid_master_addr(master_addr):
        return False, "не задан/неверен адрес мастера (EDGE_MASTER_ADDR) для proxy_pass"
    return True, ""
