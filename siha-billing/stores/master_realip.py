"""Автосинк master-nginx `real_ip`-сниппета из инвентаря нод (эпик доменов/IP).

Когда клиент заходит на сайт/подписку ЧЕРЕЗ НОДУ (edge-прокси → мастер), master
nginx видит `$remote_addr` = IP НОДЫ. А admin-whitelist (`geo $sihavpn_access_tier`
→ `X-Admin-Tier`) и привязка сессии считают по `$remote_addr`/`X-Real-IP` → без
`real_ip` владелец теряет доступ в админку. Решение — доверить IP нод модулю
`real_ip` на мастере (`set_real_ip_from <ip>` для каждой ноды), тогда
`$remote_addr` снова = реальный клиент.

Список нод ЧУРНИТСЯ (добавляют/удаляют/меняют IP) → держать его руками нельзя.
Этот модуль САМ пересобирает сниппет из `servers` (host активных нод) при
изменении сервера и по кнопке: пишет файл, `nginx -t`, reload; при провале
`nginx -t` — ОТКАТ (возврат прежнего файла), reload не делаем. Гейт —
`MASTER_REAL_IP_AUTOSYNC_ENABLED` (деф. False → ничего не трогаем).

⚠️ Бэкенд должен работать НА МАСТЕРЕ (писать conf + `systemctl reload nginx`).
Чистый `build_real_ip_conf` покрыт тестами (тест=бой).
"""
from __future__ import annotations

import asyncio
import logging
import os

from core import config, db
from stores import server_store
from stores.edge_domains import valid_ip

log = logging.getLogger(__name__)

_HEADER = (
    "# AUTO-GENERATED SihaVPN — доверенные прокси (IP нод) для master-nginx real_ip.\n"
    "# Пересобирается бэкендом при изменении серверов / кнопкой «real_ip нод». РУКАМИ\n"
    "# НЕ ПРАВИТЬ (перезатрётся). Гейт: MASTER_REAL_IP_AUTOSYNC_ENABLED.\n"
)


def build_real_ip_conf(node_ips, extra_trusted=("127.0.0.1", "::1"),
                       *, emit_directives: bool = True) -> str:
    """nginx-сниппет real_ip: `set_real_ip_from <ip>;` для КАЖДОГО валидного IP ноды
    (+ loopback `extra_trusted`) + (опц.) `real_ip_header X-Forwarded-For;` /
    `real_ip_recursive on;`. Дедуп, только валидные IP, порядок сохранён. Чистая
    (тест=бой)."""
    out = [_HEADER]
    seen: set[str] = set()
    for ip in list(node_ips) + list(extra_trusted):
        s = str(ip or "").strip()
        if s and valid_ip(s) and s not in seen:
            seen.add(s)
            out.append(f"set_real_ip_from {s};")
    if emit_directives:
        out.append("real_ip_header X-Forwarded-For;")
        out.append("real_ip_recursive on;")
    return "\n".join(out) + "\n"


async def _run(*argv: str, timeout: int = 20) -> tuple[int, str]:
    """Запустить команду, вернуть (rc, хвост вывода). Не бросает."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except Exception as e:  # noqa: BLE001 — нет бинаря и т.п.
        return 127, f"{type(e).__name__}: {e}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        return 124, f"таймаут ({timeout}с): {' '.join(argv)}"
    return (proc.returncode if proc.returncode is not None else -1), \
           (out or b"").decode("utf-8", "replace")[-2000:]


def node_trusted_ips(servers) -> list[str]:
    """Доверенные IP из списка карточек: `host` (сама нода) И `bek_host` (бек/egress-шлюз,
    если прикреплён) — для КАЖДОЙ ВКЛЮЧЁННОЙ ноды (is_active). Выключенные НЕ доверяем (не
    проксируют; не держим протухшие IP). Дедуп, только валидные IP, порядок (host перед bek).
    Чистая (тест=бой) — реальный `_node_ips` читает `servers` из БД и зовёт её."""
    out: list[str] = []
    seen: set[str] = set()
    for s in (servers or []):
        if not s.get("is_active"):
            continue
        for key in ("host", "bek_host"):               # нода + её бек (оба могут проксировать)
            ip = str(s.get(key) or "").strip()
            if ip and valid_ip(ip) and ip not in seen:
                seen.add(ip)
                out.append(ip)
    return out


async def _node_ips() -> list[str]:
    """IP ВКЛЮЧЁННЫХ нод + их беков из `servers` (см. `node_trusted_ips`). Файл
    пересобирается ЦЕЛИКОМ из этого списка → удалённые/выключенные ноды сами выпадают.
    ⚠️ выключил ноду, но edge-блок на ней ещё живёт → сними его («Снять» в домене), иначе
    заход через неё в админку отвалится (её IP больше не доверенный)."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        servers = await server_store.list_servers(conn)
    return node_trusted_ips(servers)


async def sync_real_ip_conf(*, dry_run: bool = False, actor: str = "admin") -> dict:
    """Пересобрать master-nginx real_ip-сниппет из активных нод → записать
    `config.MASTER_REAL_IP_CONF_PATH` → `nginx -t` → reload. Провал `nginx -t` →
    ОТКАТ (прежний файл), без reload. Идемпотентно (нет изменений → не пишем). За
    `MASTER_REAL_IP_AUTOSYNC_ENABLED`. НЕ бросает — результат в полях."""
    if not config.MASTER_REAL_IP_AUTOSYNC_ENABLED:
        return {"ok": False, "skipped": True,
                "msg": "MASTER_REAL_IP_AUTOSYNC_ENABLED выключен (бэкенд не трогает nginx)"}
    if os.getenv("IMPERIA_EDGE_SYNC")=="1":
        # The helper trusts only enabled ingress nodes on access vhosts.
        # No trust for egress gateways or on the primary admin vhost.
        from stores.edge_inventory import public
        import json
        try:
            pool=await db.get_pool()
            ips=sorted({public(r["host"]) for r in await pool.fetch(
                "SELECT host FROM servers WHERE is_active") if public(r["host"])})
            reader,writer=await asyncio.open_unix_connection('/run/imperia-edge.sock')
            try:
                writer.write(json.dumps(dict(op='realip',trusted=ips,dry=dry_run)).encode()+b'\n')
                await writer.drain()
                reply=await asyncio.wait_for(reader.readline(),30)
            finally:
                writer.close()
                await writer.wait_closed()
            if reply not in (b'CHANGED\n',b'SAME\n'):
                raise ValueError
            changed=reply==b'CHANGED\n'
            return dict(ok=True,count=len(ips),changed=changed,dry_run=dry_run,
                        msg=('Предпросмотр' if dry_run else 'Список обновлён' if changed else 'Список актуален')
                        +f' · IP активных нод: {len(ips)}'+('' if dry_run else ' · nginx -t OK'))
        except Exception as exc:
            log.warning('real_ip helper: %s',type(exc).__name__)
            return dict(ok=False,msg="Обработчик real_ip недоступен или nginx отклонил изменения.")
    path = config.MASTER_REAL_IP_CONF_PATH
    node_ips = await _node_ips()
    conf = build_real_ip_conf(node_ips, emit_directives=config.MASTER_REAL_IP_EMIT_DIRECTIVES)
    try:
        with open(path, encoding="utf-8") as f:
            current = f.read()
    except FileNotFoundError:
        current = ""
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "msg": f"не прочитать {path}: {type(e).__name__}: {e}"}

    if current.strip() == conf.strip():
        return {"ok": True, "changed": False, "count": len(node_ips),
                "msg": f"real_ip уже актуален ({len(node_ips)} нод)"}
    if dry_run:
        return {"ok": True, "changed": True, "dry_run": True, "count": len(node_ips),
                "conf": conf, "msg": f"dry-run: обновит до {len(node_ips)} нод"}

    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(conf)
        os.replace(tmp, path)                       # атомарная замена
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "msg": f"не записать {path}: {type(e).__name__}: {e}"}

    rc, out = await _run("nginx", "-t")
    if rc != 0:                                     # невалидно → ОТКАТ
        try:
            if current:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(current)
            else:
                os.remove(path)
        except Exception as e:  # noqa: BLE001
            log.warning("real_ip rollback failed %s: %s", path, e)
        log.warning("real_ip sync nginx -t fail (by=%s): %s", actor, out)
        return {"ok": False, "count": len(node_ips),
                "msg": f"nginx -t провал — откат, nginx не тронут. {out.strip()[-500:]}"}

    rc2, out2 = await _run("systemctl", "reload", "nginx")
    ok = rc2 == 0
    log.info("real_ip sync by=%s nodes=%s reload_rc=%s", actor, len(node_ips), rc2)
    return {"ok": ok, "changed": True, "count": len(node_ips),
            "msg": (f"real_ip обновлён: {len(node_ips)} нод, nginx reload ✓" if ok
                    else f"конфиг записан, но reload провал: {out2.strip()[-500:]}")}
