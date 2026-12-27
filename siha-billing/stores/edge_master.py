"""edge_master.py — server-блок edge-домена НА МАСТЕРЕ (автозамена ручного sub-cdn-host.md).

Мастер — тоже цель A-записей edge-домена (sub/tg_app/site → ноды+мастер). Но его nginx
обслуживает только `service.invalid`; для НОВОГО домена (напр. `deploy.invalid`) на мастере нет
server-блока с его сертом → клиент, попавший на мастер напрямую (или нода, проксирующая
по Host), получает чужой серт (SNI mismatch). Этот модуль пишет на мастере ОТДЕЛЬНЫЙ
server-блок `/etc/nginx/conf.d/edge-master-<domain>.conf` (`server_name <domain>` + серт
домена + proxy на ЛОКАЛЬНЫЙ sihaweb) → мастер отдаёт верный серт и контент.

Серт уже лежит на мастере (его выпускает кнопка «Выпустить серт» и раздаёт на ноды).
Тут — только nginx-блок + `nginx -t` + reload + ОТКАТ (как `master_realip`/`admin_unlock`).
Бэкенд на МАСТЕРЕ. Чистый `build_master_server_block` — тест=бой.
"""
from __future__ import annotations

import asyncio
import logging
import os

from core import config
from stores.edge_proxy import (
    master_cert_paths,
    proxy_locations,
    render_locations,
)
from stores.edge_domains import normalize_domain, valid_domain

log = logging.getLogger(__name__)

_CONF_TMPL = "/etc/nginx/conf.d/edge-master-{domain}.conf"


def master_conf_path(domain: str) -> str:
    return _CONF_TMPL.format(domain=normalize_domain(domain))


def is_master_primary_domain(domain, main_domain) -> bool:
    """True, если `domain` — ГЛАВНЫЙ домен мастера (сам MAIN_DOMAIN или его `www.`-вариант).

    Такой домен УЖЕ обслуживается полным ручным server-блоком мастера
    (`sites-available/service.invalid` с `location /admin`→:8001, `/grafana`→:3000 и т.д.).
    edge-master-блок пишется в `conf.d/`, который подключается РАНЬШЕ `sites-enabled/`,
    поэтому дубль `server_name` → nginx берёт edge-блок (только `location /`→:8000) и
    ИГНОРИРУЕТ основной (warning «conflicting server name … ignored») → `/admin` и
    `/grafana` пропадают (боевой инцидент окт-2026). Значит для главного домена
    edge-раскатку на мастер запрещаем. Чистая (тест=бой)."""
    d = normalize_domain(domain)
    m = normalize_domain(main_domain or "")
    if not d or not m:
        return False
    return d == m or d == f"www.{m}" or f"www.{d}" == m


def conflict_in_nginx_test(nginx_test_output: str, domain: str) -> bool:
    """True, если в выводе `nginx -t` есть предупреждение о ЗАТЕНЕНИИ нашего домена —
    `conflicting server name "<domain>" … ignored`. nginx -t при этом возвращает УСПЕХ
    (rc 0, синтаксис валиден), но новый server-блок дублирует `server_name` существующего
    и nginx его игнорирует — ровно тот инцидент, когда edge-блок затенил основной с
    /admin,/grafana. Поэтому такой «успех» для нас = провал (откатываемся). Второй рубеж
    поверх `is_master_primary_domain` — ловит ЛЮБОЙ домен, совпавший с server_name уже
    существующего блока мастера, не только главный. Чистая (тест=бой)."""
    d = normalize_domain(domain)
    if not d:
        return False
    return f'conflicting server name "{d}"' in (nginx_test_output or "")


def deploy_paths(publish_base_url: str, publish_dir_base: str) -> tuple[str, str]:
    """(url_path, dir) для СТАТИЧЕСКОЙ раздачи appaz (bootstrap-тарбол) на master-блоке
    site-домена. url_path — путь из `APPAZ_PUBLISH_BASE_URL` (деф. `/appaz-deploy/`),
    dir — `APPAZ_PUBLISH_DIR_BASE` со слэшем. Чистая (тест=бой)."""
    from urllib.parse import urlsplit
    p = urlsplit(str(publish_base_url or "")).path.strip("/")
    url_path = f"/{p}/" if p else "/appaz-deploy/"
    dir_ = (str(publish_dir_base or "").rstrip("/") or "/var/www/appaz-deploy") + "/"
    return url_path, dir_


def deploy_static_location(url_path: str, deploy_dir: str) -> str:
    """nginx `location` для СТАТИЧЕСКОЙ раздачи appaz (alias, НЕ sihaweb). Нужна на
    site-мастер-блоке deploy-домена: бек тянет bootstrap-тарбол `/appaz-deploy/<TOKEN>/`
    через зарубежную ноду, а это nginx-статика из `/var/www/appaz-deploy/`, которую
    `location /`→sihaweb не отдаёт. Чистая (тест=бой)."""
    up = "/" + str(url_path or "").strip("/") + "/"
    dd = (str(deploy_dir or "").rstrip("/") or "/var/www/appaz-deploy") + "/"
    return (
        "    location " + up + " {\n"
        "        alias " + dd + ";\n"
        "        autoindex off;\n"
        "        limit_except GET HEAD { deny all; }\n"
        "        default_type application/octet-stream;\n"
        '        add_header Cache-Control "no-store";\n'
        '        add_header X-Content-Type-Options "nosniff";\n'
        "    }"
    )


def build_master_server_block(domain: str, *, purpose: str, sub_path: str,
                              fullchain: str, privkey: str,
                              upstream: str = "127.0.0.1:8000",
                              max_body_mb: int = 25,
                              serve_lk: bool = False,
                              deploy_url_path: str = "", deploy_dir: str = "") -> str:
    """nginx server-блок на МАСТЕРЕ для edge-домена: серт домена + proxy на локальный
    sihaweb. location'ы по назначению (site/tg_app → '/', sub/cdn → '/<SUB_PATH>/') +
    при serve_lk у sub/cdn — маршруты ЛК (`/auth/`,`/cabinet`,`/api/`) — как у нод-блока,
    но на 127.0.0.1 (не https-мастер). `/admin` и лендинг намеренно НЕ проксируем
    (админка/сайт только на service.invalid). serve_lk=False → байт-в-байт прежний блок.
    Для `purpose=site` с заданными deploy_url_path/deploy_dir добавляет СТАТИЧЕСКИЙ
    `location /appaz-deploy/` (bootstrap-тарбол для бека через deploy-домен — иначе он
    ушёл бы в `location /`→sihaweb и отдал 404). Чистая (тест=бой)."""
    dom = normalize_domain(domain)
    body_mb = max(1, int(max_body_mb or 25))
    body = (f"        proxy_pass http://{upstream};\n"
            "        proxy_set_header Host $host;\n"
            "        proxy_set_header X-Real-IP $remote_addr;\n"
            "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
            "        proxy_set_header X-Forwarded-Proto $scheme;\n"
            "        proxy_http_version 1.1;\n"
            "        proxy_read_timeout 120s;")
    locations = render_locations(
        proxy_locations(purpose, sub_path, serve_lk=serve_lk), body)
    # Deploy-домен (site): добавить СТАТИЧЕСКУЮ раздачу bootstrap-тарбола (nginx alias,
    # а не sihaweb). nginx матчит более специфичный `/appaz-deploy/` раньше `/`.
    if purpose == "site" and deploy_url_path and deploy_dir:
        locations = locations + "\n\n" + deploy_static_location(deploy_url_path, deploy_dir)
    return f"""# AUTO-GENERATED SihaVPN edge-master ({dom}, {purpose}). Правит бэкенд (edge_master).
# Мастер отдаёт верный серт для <{dom}> и проксирует на локальный sihaweb.
server {{
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name {dom};

    ssl_certificate     {fullchain};
    ssl_certificate_key {privkey};
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers on;
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 1d;
    ssl_session_tickets off;

    client_max_body_size {body_mb}m;
    add_header X-Content-Type-Options "nosniff" always;

    # Prometheus-метрики наружу не отдаём: vmagent скрейпит 127.0.0.1:8000
    # напрямую (loopback, не через nginx), поэтому публичный /metrics нужен
    # только сканерам (аудит дек-2026).
    location = /metrics {{
        return 404;
    }}

{locations}
}}
"""


async def _run(*argv: str, timeout: int = 20) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except Exception as e:  # noqa: BLE001
        return 127, f"{type(e).__name__}: {e}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        return 124, f"таймаут ({timeout}с)"
    return (proc.returncode if proc.returncode is not None else -1), \
           (out or b"").decode("utf-8", "replace")[-2000:]


async def _restore(path: str, current: str) -> None:
    """Вернуть прежнее состояние файла (откат): восстановить содержимое или удалить."""
    try:
        if current:
            with open(path, "w", encoding="utf-8") as f:
                f.write(current)
        else:
            os.remove(path)
    except Exception as e:  # noqa: BLE001
        log.warning("edge_master rollback %s: %s", path, e)


async def _write_and_reload(path: str, conf: str, *, conflict_domain: str = "") -> dict:
    """Записать conf + `nginx -t` + reload; провал -t → ОТКАТ (прежний файл/удаление).
    `conflict_domain` (если задан): после успешного `nginx -t` проверяем, не затенил ли
    новый блок существующий `server_name` этого домена (warning «conflicting server name»,
    rc всё равно 0) — если да, тоже ОТКАТ (не оставляем затеняющий блок)."""
    try:
        with open(path, encoding="utf-8") as f:
            current = f.read()
    except FileNotFoundError:
        current = ""
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "msg": f"не прочитать {path}: {type(e).__name__}"}
    if current.strip() == (conf or "").strip():
        return {"ok": True, "changed": False}
    try:
        if conf:
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(conf)
            os.replace(tmp, path)
        else:
            os.remove(path)
    except FileNotFoundError:
        return {"ok": True, "changed": False}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "msg": f"не записать {path}: {type(e).__name__}: {e}"}
    rc, out = await _run("nginx", "-t")
    if rc != 0:
        await _restore(path, current)
        return {"ok": False, "changed": False, "msg": f"nginx -t провал — откат. {out.strip()[-300:]}"}
    # Второй рубеж: синтаксис ок, но блок ЗАТЕНИЛ существующий server_name → откат.
    if conflict_domain and conflict_in_nginx_test(out, conflict_domain):
        await _restore(path, current)
        return {"ok": False, "changed": False,
                "msg": (f'server_name "{normalize_domain(conflict_domain)}" уже обслуживается '
                        "другим nginx-блоком мастера — edge-блок затенил бы его (вместе с "
                        "/admin, /grafana). Откат, мастер не тронут.")}
    rc2, out2 = await _run("systemctl", "reload", "nginx")
    return {"ok": rc2 == 0, "changed": True,
            "msg": "" if rc2 == 0 else f"reload провал: {out2.strip()[-200:]}"}


async def sync_master_block(domain: str, *, purpose: str, sub_path: str,
                            master_cert_dir: str = "", serve_lk: bool = False) -> dict:
    """Настроить master-блок edge-домена (серт домена + proxy на sihaweb). Серт должен
    уже лежать на мастере (кнопка «Выпустить серт»). serve_lk — добавить маршруты ЛК у
    sub/cdn-домена. Не бросает — результат в полях."""
    if not valid_domain(domain):
        return {"ok": False, "msg": "неверный домен"}
    # ГЛАВНЫЙ домен мастера НЕЛЬЗЯ раскатывать edge-блоком на мастер: он затенит основной
    # server-блок (с /admin, /grafana) → админка/графана отвалятся (боевой инцидент окт-2026).
    if is_master_primary_domain(domain, getattr(config, "MAIN_DOMAIN", "")):
        return {"ok": False,
                "msg": (f"{normalize_domain(domain)} — главный домен мастера; он уже "
                        "обслуживается основным nginx-блоком (с /admin, /grafana). edge-блок "
                        "для него на мастере затенил бы этот блок и уронил админку — раскатка "
                        "на мастер запрещена. На ноды главный домен раскатывать можно.")}
    fc, kp = master_cert_paths(domain, master_cert_dir or "", config.EDGE_CERT_MASTER_TMPL)
    if not os.path.isfile(fc) or not os.path.isfile(kp):
        return {"ok": False, "msg": f"серт мастера не найден ({fc}). Сначала «Выпустить серт»."}
    port = getattr(config, "WEB_PORT", 8000) or 8000
    # Для site-домена — статическая раздача bootstrap-тарбола (deploy-домен для бека).
    du_path, du_dir = deploy_paths(
        getattr(config, "APPAZ_PUBLISH_BASE_URL", ""),
        getattr(config, "APPAZ_PUBLISH_DIR_BASE", ""))
    conf = build_master_server_block(
        domain, purpose=purpose, sub_path=sub_path, fullchain=fc, privkey=kp,
        upstream=f"127.0.0.1:{port}", serve_lk=serve_lk,
        deploy_url_path=du_path, deploy_dir=du_dir)
    r = await _write_and_reload(master_conf_path(domain), conf,
                                conflict_domain=normalize_domain(domain))
    log.info("edge_master sync dom=%s purpose=%s ok=%s changed=%s",
             normalize_domain(domain), purpose, r.get("ok"), r.get("changed"))
    return r


async def remove_master_block(domain: str) -> dict:
    """Снять master-блок edge-домена (при «Снять»)."""
    if not valid_domain(domain):
        return {"ok": False, "msg": "неверный домен"}
    return await _write_and_reload(master_conf_path(domain), "")
