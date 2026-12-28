"""SSH-клиент бэкенда к нодам (M4, forced-command).

Бэкенд ходит на ноды по SSH ТОЛЬКО через forced-command обёртку
`appaz-vpn/deploy/node-agent.sh` (least privilege): ключ бэкенда на ноде привязан
к этому скрипту, поэтому реально можно запустить лишь глагол из whitelist, а не
произвольный root-шелл. Операция уходит одной строкой в `SSH_ORIGINAL_COMMAND`
(«<verb> <args…>»), ответ — одна JSON-строка от обёртки.

Здесь: чистые `build_command`/`parse_result` (тестируемые, без asyncssh) + async
`run()` (asyncssh, ленивый импорт — модуль грузится и без пакета; тесты чистых
функций asyncssh не требуют, в проде пакет установлен). Ключ — из credstore
(`config.NODE_SSH_KEY`), порт — `config.NODE_SSH_PORT`. Фича за флагом
`NODE_SSH_ENABLED` (по умолчанию off). Пер-нодовый lock: не два прогона разом.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
import logging
import os
from dataclasses import dataclass, field

from core import config

log = logging.getLogger(__name__)

# ДОЛЖЕН совпадать с whitelist в appaz-vpn/deploy/node-agent.sh
WHITELIST_VERBS: frozenset[str] = frozenset({
    "ping", "status", "fw-status", "migrate-sockets",
    "relay-add-origin", "relay-del-origin", "create-inbound", "origin-add-exit",
    "dump-config", "restart-xui", "make-lifeline", "update-agent",
    "sync-from-cdn",  # Фаза 2 шаблонов: перезапись stream_settings from-cdn по node_stream
    "set-sub-proxy",  # Часть 2: location /<SUB_PATH>/ на origin → proxy на мастер (подписка через CDN)
    "set-panel-proxy",  # panel-over-443: location /<proxy_path>/ на 443 → локальная панель 3x-ui (надёжный путь мастер→панель)
    "edge-route",
    "set-edge-site",  # Эпик доменов/IP: отдельный nginx server-блок edge-домена + серт → proxy на мастер
    "audit-ssh",      # read-only: эффективный sshd -T (passwordauth/root/port) + конкуренты yes
    "harden-ssh",     # реально отключить вход по паролю (нейтрализовать first-wins yes + verify sshd -T)
    "origin-del-exit",  # снять связь origin↔exit (удалить from-cdn инбаунд + to-exit outbound/routing)
    "list-ips",       # read-only: IP ноды для мульти-IP finalize (ips/taken/free/nginx_ip/egress)
    "set-ingress-ip",  # привязать nginx к IP (ВХОД) неинтерактивно (bind-nginx-ip.sh HTTP_IP=<ip>)
    "set-egress-ip",  # единый ВЫХОДНОЙ IP (set-egress-ip.sh EGRESS=<ip>, src у default-route)
    "egress-gw",       # НА БЕКЕ: IPIP-шлюз egress (MASQUERADE + ufw-lockdown)
    "egress-via",      # НА EXIT: egress клиентов → IPIP → бек (connmark + policy-route)
    "install-egress-key",  # положить egress-приватный ключ на EXIT (чтобы exit ходил SSH на беки)
    "egress-setup-bek",    # НА EXIT: прокинуть egress-gw на бек по egress-ключу (мастер→exit→бек)
    "unhide-inbounds",  # сделать все инбаунды видимыми в панели (user_id→админ; баг «id 1 скрыт»)
    "net-stabilize",       # стабилизация сети ноды против «шумных соседей» (пин шлюза + neigh-лимиты + swap)
    "net-stabilize-bek",   # НА EXIT: прогнать net-stabilize на беке по egress-ключу (мастер→exit→бек)
    "update-agent-bek",    # НА EXIT: обновить node-agent на беке — РЕЛЕЙ БАЙТОВ (exit пакует свой deploy/ → recv-agent на беке, без HTTP)
})


class NodeSSHError(Exception):
    """Ошибка построения команды / доступа (не сетевая — те кладём в NodeResult.error)."""


@dataclass
class NodeResult:
    ok: bool
    exit_status: int = -1
    data: dict = field(default_factory=dict)
    error: str | None = None
    stdout: str = ""


def build_command(verb: str, args: list[str] | None = None) -> str:
    """«<verb> <args…>» для SSH_ORIGINAL_COMMAND. Валидирует verb по whitelist и
    запрещает переводы строк / NUL в аргументах (single-line команда, защита от
    инъекции доп. команд)."""
    if verb not in WHITELIST_VERBS:
        raise NodeSSHError(f"verb не в whitelist: {verb!r}")
    parts = [verb]
    for a in (args or []):
        s = str(a)
        if any(c in s for c in ("\n", "\r", "\0")):
            raise NodeSSHError("аргумент содержит управляющий символ")
        parts.append(s)
    return " ".join(parts)


def parse_result(stdout: str) -> dict:
    """Последняя непустая строка вывода обёртки — JSON {ok, verb, msg, …}.
    Пусто → {ok:False,'empty output'}; нераспарсиваемо → {ok:False,'unparseable',raw}."""
    line = ""
    for ln in (stdout or "").splitlines():
        if ln.strip():
            line = ln.strip()
    if not line:
        return {"ok": False, "msg": "empty output"}
    try:
        d = json.loads(line)
    except (ValueError, TypeError):
        return {"ok": False, "msg": "unparseable", "raw": line}
    if not isinstance(d, dict):
        return {"ok": False, "msg": "non-object JSON", "raw": line}
    d.setdefault("ok", False)
    return d


_locks: dict[int, asyncio.Lock] = {}


def _lock_for(server_id: int) -> asyncio.Lock:
    lk = _locks.get(server_id)
    if lk is None:
        lk = _locks[server_id] = asyncio.Lock()
    return lk


# Транзиентные (ретраебельные) vs фатальные SSH-ошибки. Имена — чтобы не тянуть
# asyncssh в модуль (ленивый импорт). ConnectionRefused/Reset/Timeout — подклассы OSError.
_FATAL_SSH_ERR_NAMES: frozenset[str] = frozenset({
    "PermissionDenied", "KeyImportError", "KeyExchangeFailed", "NodeSSHError",
})
_TRANSIENT_SSH_ERR_NAMES: frozenset[str] = frozenset({
    "ConnectionLost", "DisconnectError", "ChannelOpenError", "ProtocolError",
})


def _is_transient_ssh_error(exc: BaseException) -> bool:
    """True — сетевой/транзиентный сбой СОЕДИНЕНИЯ (есть смысл ретраить: нода на секунды
    огрызается — рестарт x-ui грузит мелкий VPS, окно недоступности). False — фатальные
    (auth/ключ) и логические. `ConnectionRefusedError`/`ConnectionResetError`/`TimeoutError`
    (в т.ч. от `asyncio.timeout`) — подклассы OSError. Чистая, тестируемая."""
    name = type(exc).__name__
    if name in _FATAL_SSH_ERR_NAMES:
        return False
    if isinstance(exc, OSError):
        return True
    return name in _TRANSIENT_SSH_ERR_NAMES


def _retry_delay(attempt: int, backoff_ms: int) -> float:
    """Линейный backoff перед попыткой №(attempt+1): 1×,2×,3×… от базы (сек)."""
    return max(0.0, int(backoff_ms)) / 1000.0 * (attempt + 1)


_edge_sessions = {}


def edge_hosts(host,port):
    if os.getenv("IMPERIA_OWNER_DIR"):
        import ipaddress
        ip=ipaddress.ip_address(host)
        filename=f"{ip.packed.hex()}-{port}.pub"
        pin=Path(os.environ["IMPERIA_OWNER_DIR"])/"edge-hosts"/filename
        if pin.is_file():
            return str(pin)
    return os.getenv("IMPERIA_EDGE_KNOWN_HOSTS") or config.NODE_SSH_KNOWN_HOSTS


@asynccontextmanager
async def _connection(ssh,edge,host,**kwargs):
    if not edge:
        async with ssh.connect(host,**kwargs) as conn:
            yield conn
        return
    # The per-server lock serializes channels. Never reuse an unverified connection.
    loop=asyncio.get_running_loop()
    path=kwargs["known_hosts"]
    key=(loop,host,kwargs["port"],path,os.stat(path).st_mtime_ns)
    cached=_edge_sessions.pop(key,None)
    if cached:
        conn,expiry=cached
        expiry.cancel()
    if not cached or conn.is_closed():
        conn=await ssh.connect(host,config=None,**kwargs)
    try:
        yield conn
    except BaseException:
        conn.close()
        raise
    else:
        def expire():
            _edge_sessions.pop(key,None)
            conn.close()
        _edge_sessions[key]=(conn,loop.call_later(50,expire))


async def run(server: dict, verb: str, *args, timeout: int | None = None) -> NodeResult:
    """Выполнить глагол на ноде через forced-command обёртку. Сериализовано
    пер-нодовым локом. НЕ бросает на сетевых/ssh-ошибках — кладёт их в
    `.error`; `.ok` = (обёртка вернула ok И exit_status==0)."""
    if not config.NODE_SSH_ENABLED:
        return NodeResult(ok=False, error="NODE_SSH_ENABLED=false")
    # Единственный эндпоинт — ПРЯМОЙ host ноды (ssh_host|host). Node-front (SSH через front_ip)
    # удалён; бек-SSH строит псевдосервер {host: bek_host, ssh_port: bek_ssh_port} у вызывающего.
    _ssh_host = (server.get("ssh_host") or server.get("host") or "").strip()
    if not _ssh_host:
        return NodeResult(ok=False, error="у сервера нет host/ssh_host")
    try:
        _ssh_port = int(server.get("ssh_port") or config.NODE_SSH_PORT)
    except (TypeError, ValueError):
        _ssh_port = config.NODE_SSH_PORT
    endpoints = [(_ssh_host, _ssh_port, "direct")]
    host = endpoints[0][0]  # основной host — только для лога импорта ключа ниже
    if not config.NODE_SSH_KEY:
        return NodeResult(ok=False, error="NODE_SSH_KEY не задан (credstore)")
    try:
        edge=verb in ("set-edge-site","edge-route")
        hosts=edge_hosts(host,_ssh_port) if edge else config.NODE_SSH_KNOWN_HOSTS
        if edge and not hosts:
            return NodeResult(ok=False,error="Не подтверждён ключ SSH ноды для домена доступа")
        command = build_command(verb, ["--stdin"] if verb=="set-edge-site" else list(args))
    except NodeSSHError as e:
        return NodeResult(ok=False, error=str(e))

    sid = int(server.get("id") or 0)
    to = timeout or config.NODE_SSH_TIMEOUT
    retries = max(1, int(config.NODE_SSH_RETRIES))
    async with _lock_for(sid):
        try:
            import asyncssh  # ленивый импорт: модуль грузится и без пакета
        except ImportError:
            return NodeResult(ok=False, error="asyncssh не установлен")
        try:
            client_key = asyncssh.import_private_key(config.NODE_SSH_KEY)
        except Exception as e:  # noqa: BLE001 — битый ключ фатален, не ретраим
            log.warning("node_ssh run(%s, %s): ключ не импортирован: %s", host, verb, e)
            return NodeResult(ok=False, error=f"ключ: {type(e).__name__}: {e}")

        # Единственный (прямой) эндпоинт: полный таймаут + ретраи.
        last_err: BaseException | None = None
        for ep_host, ep_port, ep_label in endpoints:
            ep_retries = min(retries,2) if edge else retries
            ep_to = to
            for attempt in range(ep_retries):
                try:
                    async with asyncio.timeout(ep_to):
                        async with _connection(asyncssh,edge,ep_host,
                            port=ep_port,
                            username=config.NODE_SSH_USER,
                            client_keys=[client_key],
                            known_hosts=hosts,
                            connect_timeout=config.NODE_SSH_CONNECT_TIMEOUT,  # недоступный порт фейлит быстро, не висит весь ep_to
                        ) as conn:
                            if verb == "set-edge-site":
                                res = await conn.run(command, input=str(args[0]) + "\n", check=False)
                            elif verb == "update-agent" and args:
                                # Keep the distribution token out of SSH command logs.
                                res = await conn.run("update-agent --stdin", input=str(args[0]) + "\n", check=False)
                            else:
                                res = await conn.run(command, check=False)
                except Exception as e:  # noqa: BLE001 — сетевые/ssh/таймаут → в .error
                    if edge and (type(e).__name__=="HostKeyNotVerifiable" or isinstance(e,FileNotFoundError)):
                        return NodeResult(ok=False,error="edge_host_key")
                    last_err = e
                    # Фатал (auth/ключ) одинаков на всех эндпоинтах (один forced-command
                    # ключ, один node sshd) — не ретраим и не идём на другой эндпоинт.
                    if not _is_transient_ssh_error(e):
                        log.warning("node_ssh run(%s[%s], %s) fail: %s", ep_host, ep_label, verb, e)
                        return NodeResult(ok=False, error=f"{type(e).__name__}: {e}")
                    # Транзиент + есть ещё попытки на ЭТОМ эндпоинте → backoff и ретрай
                    # (нода на секунды огрызается, напр. рестарт x-ui; глаголы идемпотентны).
                    if attempt + 1 < ep_retries:
                        delay = _retry_delay(attempt, config.NODE_SSH_RETRY_BACKOFF_MS)
                        if edge and isinstance(e, ConnectionRefusedError):
                            delay=32  # UFW recent window is 30s. Earlier retries extend it.
                        log.warning("node_ssh run(%s[%s], %s) попытка %s/%s: %s — ретрай через %.1fс",
                                    ep_host, ep_label, verb, attempt + 1, ep_retries, e, delay)
                        await asyncio.sleep(delay)
                        continue
                    break  # эндпоинт исчерпан → выход (эндпоинт один)
                else:
                    # соединение и команда прошли — разбираем ответ обёртки
                    stdout = res.stdout or ""
                    data = parse_result(stdout)
                    exit_status = res.exit_status if res.exit_status is not None else -1
                    return NodeResult(
                        ok=bool(data.get("ok")) and exit_status == 0,
                        exit_status=exit_status,
                        data=data,
                        stdout=stdout,
                    )
        # все эндпоинты исчерпаны (предохранитель: обычно выход из except/else выше)
        return NodeResult(ok=False,
                          error=f"{type(last_err).__name__}: {last_err}" if last_err else "ssh: нет попыток")
