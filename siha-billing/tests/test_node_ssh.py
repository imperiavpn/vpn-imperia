"""Тесты чистой логики core/node_ssh (build_command / parse_result / guard).
asyncssh НЕ требуется — в модуле ленивый импорт только внутри run()."""
import asyncio

import pytest

from core import node_ssh as ns


def test_build_command_ok():
    assert ns.build_command("ping") == "ping"
    assert ns.build_command("migrate-sockets", ["--only=10005"]) == "migrate-sockets --only=10005"
    assert ns.build_command("relay-add-origin", ["1.2.3.4"]) == "relay-add-origin 1.2.3.4"


def test_build_command_rejects_unknown_verb():
    with pytest.raises(ns.NodeSSHError):
        ns.build_command("rm-rf")
    with pytest.raises(ns.NodeSSHError):
        ns.build_command("ping; rm -rf /")  # вся строка не в whitelist


def test_build_command_rejects_control_chars():
    # инъекция доп. команды через перевод строки в аргументе — запрещена
    with pytest.raises(ns.NodeSSHError):
        ns.build_command("relay-add-origin", ["1.2.3.4\nrm -rf /"])


def test_parse_result_valid():
    d = ns.parse_result('{"ok":true,"verb":"ping","msg":"pong"}')
    assert d["ok"] is True and d["verb"] == "ping"


def test_parse_result_last_nonempty_line_wins():
    # обёртка может напечатать шум до JSON — берём последнюю непустую строку
    d = ns.parse_result('noise\n\n{"ok":false,"msg":"x"}\n')
    assert d["ok"] is False and d["msg"] == "x"


def test_parse_result_garbage():
    d = ns.parse_result("not json at all")
    assert d["ok"] is False and d["msg"] == "unparseable"


def test_parse_result_empty():
    assert ns.parse_result("")["ok"] is False
    assert ns.parse_result("   \n  ")["msg"] == "empty output"


def test_parse_result_non_object():
    d = ns.parse_result("[1,2,3]")
    assert d["ok"] is False and d["msg"] == "non-object JSON"


def test_whitelist_matches_agent_verbs():
    # контрольная синхронизация с node-agent.sh
    assert ns.WHITELIST_VERBS >= {
        "ping", "status", "fw-status", "migrate-sockets",
        "relay-add-origin", "relay-del-origin", "create-inbound", "origin-add-exit",
        "dump-config", "restart-xui", "make-lifeline", "update-agent",
        "sync-from-cdn",  # Фаза 2 CDN-шаблонов
    }


def test_run_disabled_by_feature_flag():
    # по умолчанию NODE_SSH_ENABLED=False → run() возвращает ошибку, не трогая сеть/asyncssh
    res = asyncio.run(ns.run({"id": 1, "host": "1.2.3.4"}, "ping"))
    assert res.ok is False
    assert "NODE_SSH_ENABLED" in (res.error or "")


def test_is_transient_ssh_error_network_retryable():
    # боевой кейс link_origin: origin огрызнулся на SSH при рестарте x-ui → ретраим.
    # ConnectionRefused/Reset/Timeout — подклассы OSError.
    assert ns._is_transient_ssh_error(ConnectionRefusedError(111, "refused")) is True
    assert ns._is_transient_ssh_error(ConnectionResetError()) is True
    assert ns._is_transient_ssh_error(TimeoutError()) is True   # в т.ч. asyncio.timeout
    assert ns._is_transient_ssh_error(OSError("network unreachable")) is True

    # транзиентные asyncssh-ошибки распознаём по имени класса (без импорта asyncssh)
    class ConnectionLost(Exception):
        pass
    assert ns._is_transient_ssh_error(ConnectionLost()) is True


def test_is_transient_ssh_error_fatal_not_retryable():
    # auth/ключ/логические — ретрай не поможет, фейлим сразу
    class PermissionDenied(Exception):
        pass
    class KeyImportError(Exception):
        pass
    assert ns._is_transient_ssh_error(PermissionDenied()) is False
    assert ns._is_transient_ssh_error(KeyImportError()) is False
    assert ns._is_transient_ssh_error(ns.NodeSSHError("bad verb")) is False
    assert ns._is_transient_ssh_error(ValueError("nope")) is False


def test_retry_delay_linear():
    assert ns._retry_delay(0, 2000) == 2.0
    assert ns._retry_delay(1, 2000) == 4.0
    assert ns._retry_delay(2, 2000) == 6.0
    assert ns._retry_delay(0, 0) == 0.0


# ─────────── фронт-фолбэк (direct-then-front) через фейковый asyncssh ───────────
_OK_WRAP = '{"ok":true,"verb":"ping","msg":"pong"}'


class _FakeConn:
    def __init__(self, stdout):
        self._stdout = stdout

    def close(self):
        pass

    def is_closed(self):
        return False

    async def run(self, command, check=False):
        r = type("R", (), {})()
        r.stdout, r.exit_status = self._stdout, 0
        return r


class _FakeConnectCM:
    """Эмулирует `async with asyncssh.connect(...) as conn`: __aenter__ коннектит
    (или падает, если host в blocked), записывает попытку."""
    def __init__(self, host, port, blocked, attempts, stdout):
        self.host, self.port = host, port
        self.blocked, self.attempts, self.stdout = blocked, attempts, stdout

    def __await__(self):
        return self.__aenter__().__await__()

    async def __aenter__(self):
        self.attempts.append((self.host, self.port))
        if self.host in self.blocked:
            raise ConnectionRefusedError(111, "refused")  # транзиент (OSError)
        return _FakeConn(self.stdout)

    async def __aexit__(self, *a):
        return False


class _FakeAsyncssh:
    def __init__(self, blocked, attempts, stdout=_OK_WRAP):
        self.blocked, self.attempts, self.stdout = set(blocked), attempts, stdout

    def import_private_key(self, key):
        return object()

    def connect(self, host, port=None, username=None, client_keys=None,
                known_hosts=None, connect_timeout=None, **_kw):
        return _FakeConnectCM(host, port, self.blocked, self.attempts, self.stdout)


def _run_with_fake(monkeypatch, server, *, blocked, verb="ping"):
    """Прогоняет ns.run() с фейковым asyncssh; возвращает (NodeResult, attempts).
    Node-front удалён → единственный эндпоинт ПРЯМОЙ (ssh_host|host : ssh_port|NODE_SSH_PORT)."""
    import sys
    attempts: list = []
    monkeypatch.setitem(sys.modules, "asyncssh", _FakeAsyncssh(blocked, attempts))
    monkeypatch.setattr(ns.config, "NODE_SSH_ENABLED", True, raising=False)
    monkeypatch.setattr(ns.config, "NODE_SSH_KEY", "dummy-key", raising=False)
    monkeypatch.setattr(ns.config, "NODE_SSH_RETRY_BACKOFF_MS", 0, raising=False)  # без sleep
    monkeypatch.setattr(ns.config, "NODE_SSH_PORT", 1922, raising=False)
    monkeypatch.setattr(ns, "UFW_WINDOW", 0)
    monkeypatch.delenv("IMPERIA_OWNER_DIR", raising=False)
    monkeypatch.delenv("IMPERIA_EDGE_KNOWN_HOSTS", raising=False)
    monkeypatch.setattr(ns.config, "NODE_SSH_KNOWN_HOSTS", __file__)  # stat only, fake transport
    res = asyncio.run(ns.run(server, verb))
    return res, attempts


def test_run_direct_ok(monkeypatch):
    # прямой host отвечает → один коннект на прямой host:NODE_SSH_PORT
    srv = {"id": 1, "host": "1.2.3.4"}
    res, attempts = _run_with_fake(monkeypatch, srv, blocked=set())
    assert res.ok is True
    assert attempts == [("1.2.3.4", 1922)]


def test_run_direct_blocked_no_failover(monkeypatch):
    # прямой лёг → ретраим ТОЛЬКО прямой (фронт удалён), падаем
    srv = {"id": 1, "host": "1.2.3.4"}
    res, attempts = _run_with_fake(monkeypatch, srv, blocked={"1.2.3.4"})
    assert res.ok is False
    assert {h for h, _ in attempts} == {"1.2.3.4"}


def test_run_custom_ssh_port(monkeypatch):
    # ssh_port на сервере переопределяет NODE_SSH_PORT
    srv = {"id": 1, "host": "1.2.3.4", "ssh_port": 2250}
    res, attempts = _run_with_fake(monkeypatch, srv, blocked=set())
    assert res.ok is True
    assert attempts == [("1.2.3.4", 2250)]
