"""Process-wide guard for the local Python entry points, not an OS sandbox."""
import os
import sys
import shlex
from pathlib import Path

from core import imperia

_TARGETS = {(imperia.HOST, port) for port in (imperia.PG_PORT, imperia.REDIS_PORT)}
_installed = False
_unit_tests = False


def is_unit_test():
    return _unit_tests


def check_target(host, port):
    if (host, port) not in _TARGETS:
        raise PermissionError("VPN Imperia: outbound network disabled")


def _guard(event, args):
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        addr = args[1]
        if not isinstance(addr, tuple):
            raise PermissionError("VPN Imperia: local IPC disabled")
        # Windows builds socketpair() with a private loopback connection.
        if sys.platform == "win32" and event == "socket.connect" and addr[0] == "127.0.0.1":
            import socket
            if sys._getframe(1).f_code is getattr(socket.socketpair, "__code__", None):
                return
        check_target(*addr[:2])
    elif event == "socket.getaddrinfo":
        check_target(*args[:2])
    elif event in ("socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"):
        raise PermissionError("VPN Imperia: DNS disabled")
    elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.startfile"):
        if event == "subprocess.Popen" and _unit_tests:
            # The existing suite checks JS syntax and Git tags in a temp repo.
            argv = args[1]
            if isinstance(argv, str):
                argv = shlex.split(argv, posix=False)
            exe = Path(args[0] or argv[0].strip('"')).stem.lower()
            if exe == "node" and argv[1:2] == ["--check"]:
                return
            if (exe == "git" and argv[1:2] == ["-C"] and len(argv) > 3
                    and argv[3] in {"init", "config", "add", "commit", "tag", "rev-parse",
                                    "log", "show", "show-ref", "for-each-ref"}):
                return
        raise PermissionError("VPN Imperia: external command disabled")


def install(*, unit_tests=False):
    global _installed, _unit_tests
    if unit_tests:
        _unit_tests = True
        _TARGETS.clear()
    if _installed:
        return
    for name in list(os.environ):
        if name.upper().startswith("PG") or name.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                             "PROMETHEUS_MULTIPROC_DIR", "EMAIL_RULES_PATH"}:
            os.environ.pop(name)
    if sys.platform == "win32":
        # Proactor's ConnectEx can bypass socket.connect for numeric addresses.
        import asyncio
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    sys.addaudithook(_guard)
    _installed = True
