"""Тесты чистой логики core/node_ssh (build_command / parse_result / guard).
asyncssh НЕ требуется — в модуле ленивый импорт только внутри run()."""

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
