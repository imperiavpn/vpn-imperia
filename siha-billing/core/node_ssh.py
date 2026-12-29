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
import hashlib
import ipaddress
from weakref import WeakValueDictionary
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


_locks = WeakValueDictionary()


def _lock_for(key) -> asyncio.Lock:
    identity = asyncio.get_running_loop(), key
    lock = _locks.get(identity)
    if lock is None:
        lock = _locks[identity] = asyncio.Lock()
    return lock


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


# Match the 30 s UFW recent window with a small margin. Only the master -> EXIT
# transport can be pooled: the agent opens the second hop itself.
UFW_WINDOW = 32
_IDLE_SECONDS = 50
_EDGE = {"edge-route", "set-edge-site"}
_SHARED = _EDGE | {
    "make-lifeline", "ping", "status", "audit-ssh", "harden-ssh", "net-stabilize", "update-agent",
    "install-egress-key", "egress-setup-bek", "net-stabilize-bek", "update-agent-bek",
}
_sessions = {}
_cooldown = {}
_owners = {}


def _address(server):
    host = (server.get("ssh_host") or server.get("host") or "").strip()
    try:
        port = int(server.get("ssh_port") or config.NODE_SSH_PORT)
    except (TypeError, ValueError):
        port = config.NODE_SSH_PORT
    return host, port


@asynccontextmanager
async def sequence(server):
    """Hold both the existing card lock and the physical endpoint across a cascade."""
    sid = int(server.get("id") or 0)
    endpoint = _address(server)
    task = asyncio.current_task()
    if _owners.get(task) == (sid, endpoint):
        yield
        return
    async with _lock_for(sid), _lock_for(endpoint):
        _owners[task] = (sid, endpoint)
        try:
            yield
        finally:
            del _owners[task]


def edge_hosts(host, port):
    root = os.getenv("IMPERIA_OWNER_DIR")
    if root:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            pass  # Hostnames are verified against the configured known_hosts.
        else:
            pin = Path(root) / "edge-hosts" / f"{ip.packed.hex()}-{port}.pub"
            if pin.is_file():
                return str(pin)
    return os.getenv("IMPERIA_EDGE_KNOWN_HOSTS") or config.NODE_SSH_KNOWN_HOSTS


def _discard(endpoint):
    entry = _sessions.pop(endpoint, None)
    if entry:
        _, conn, timer = entry
        timer.cancel()
        conn.close()


@asynccontextmanager
async def _connection(ssh, endpoint, reuse, **kwargs):
    loop, host, port = endpoint
    if not reuse:
        async with ssh.connect(host, port=port, **kwargs) as conn:
            yield conn
        return

    # Invalidate on pin replacement (including atomic rename), account or key change.
    path = kwargs["known_hosts"]
    stat = await asyncio.to_thread(os.stat, path)
    identity = (path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns,
                kwargs["username"], hashlib.sha256(config.NODE_SSH_KEY.encode()).digest())
    cached = _sessions.pop(endpoint, None)
    conn = None
    if cached:
        previous, candidate, timer = cached
        timer.cancel()
        if previous == identity and not candidate.is_closed():
            conn = candidate
        else:
            candidate.close()
    if conn is None:
        conn = await ssh.connect(host, port=port, config=None, **kwargs)
    try:
        yield conn
    except BaseException:
        conn.close()
        raise
    else:
        _sessions[endpoint] = (identity, conn, loop.call_later(_IDLE_SECONDS, _discard, endpoint))


def _refused(endpoint):
    loop = endpoint[0]
    previous = _cooldown.pop(endpoint, None)
    if previous:
        previous.cancel()
    _cooldown[endpoint] = loop.call_later(UFW_WINDOW, _cooldown.pop, endpoint, None)


async def _wait_for_window(endpoint):
    # A cancelled HTTP request must not let the next button click skip the delay.
    timer = _cooldown.get(endpoint)
    if timer:
        await asyncio.sleep(max(0, timer.when() - endpoint[0].time()))


async def run(server: dict, verb: str, *args, timeout: int | None = None, bulk_panel: bool = False) -> NodeResult:
    """Execute one forced command. Once handed to AsyncSSH it must never be replayed."""
    if not config.NODE_SSH_ENABLED:
        return NodeResult(ok=False, error="NODE_SSH_ENABLED=false")
    host, port = _address(server)
    if not host:
        return NodeResult(ok=False, error="у сервера нет host/ssh_host")
    if not config.NODE_SSH_KEY:
        return NodeResult(ok=False, error="NODE_SSH_KEY не задан (credstore)")
    try:
        command = build_command(verb, ["--stdin"] if verb == "set-edge-site" else list(args))
    except NodeSSHError as exc:
        return NodeResult(ok=False, error=str(exc))

    shared = verb in _SHARED or (bulk_panel and verb == "set-panel-proxy")
    retries = max(1, int(config.NODE_SSH_RETRIES))
    if shared:
        retries = min(retries, 2)
    endpoint = (asyncio.get_running_loop(), host, port)
    pin_error = ("edge_host_key" if verb in _EDGE else
                 "Ключ SSH ноды не подтверждён или изменился. Проверьте отпечаток в «Домены доступа → Ключ SSH».")
    async with sequence(server):
        try:
            import asyncssh
        except ImportError:
            return NodeResult(ok=False, error="asyncssh не установлен")
        try:
            client_key = await asyncio.to_thread(asyncssh.import_private_key, config.NODE_SSH_KEY)
        except Exception as exc:
            return NodeResult(ok=False, error=f"ключ: {type(exc).__name__}")

        for attempt in range(retries):
            if shared:
                await _wait_for_window(endpoint)
            sent = False
            try:
                hosts = await asyncio.to_thread(edge_hosts, host, port) if shared else config.NODE_SSH_KNOWN_HOSTS
                # Registration runs separately without access to the owner's pin store.
                # Preserve one-shot connections there. Never pool an unchecked transport.
                enrollment = verb in {"install-egress-key", "egress-setup-bek"} and not os.getenv("IMPERIA_OWNER_DIR")
                if shared and not hosts and not enrollment:
                    _discard(endpoint)
                    return NodeResult(ok=False, error=pin_error)
                async with asyncio.timeout(timeout or config.NODE_SSH_TIMEOUT):
                    async with _connection(asyncssh, endpoint, shared and bool(hosts),
                                           username=config.NODE_SSH_USER, client_keys=[client_key],
                                           known_hosts=hosts, connect_timeout=config.NODE_SSH_CONNECT_TIMEOUT) as conn:
                        sent = True
                        if verb == "set-edge-site" or (verb == "update-agent" and args):
                            res = await conn.run(verb + " --stdin", input=str(args[0]) + "\n", check=False)
                        else:
                            res = await conn.run(command, check=False)
            except Exception as exc:
                name = type(exc).__name__
                if sent:
                    return NodeResult(ok=False, error=f"{verb}: результат неизвестен ({name}), команда не повторялась")
                if shared and (name == "HostKeyNotVerifiable" or isinstance(exc, FileNotFoundError)):
                    _discard(endpoint)
                    return NodeResult(ok=False, error=pin_error)
                refused = isinstance(exc, ConnectionRefusedError) or getattr(exc, "errno", None) == 111
                if shared and refused:
                    _refused(endpoint)
                retry = refused if shared else _is_transient_ssh_error(exc)
                if not retry or attempt + 1 >= retries:
                    return NodeResult(ok=False, error=f"{name}: {exc}")
                delay = UFW_WINDOW if shared else _retry_delay(attempt, config.NODE_SSH_RETRY_BACKOFF_MS)
                log.warning("node_ssh connect %s:%d %s: %s, повтор через %.1f с", host, port, verb, name, delay)
                if not shared:
                    await asyncio.sleep(delay)
                continue

            stdout = res.stdout or ""
            data = parse_result(stdout)
            status = res.exit_status if res.exit_status is not None else -1
            return NodeResult(ok=bool(data.get("ok")) and status == 0,
                              exit_status=status, data=data, stdout=stdout)
