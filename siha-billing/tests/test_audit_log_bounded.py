"""Тесты audit_log.log_action_bounded — bounded best-effort запись аудита.

Регресс round-3 (M4/M5): провижн-роут `api_server_provision` в конце писал аудит
безлимитным `acquire()+INSERT` в ОТДЕЛЬНЫЙ admin-пул. При зависании (лок таблицы
audit_log от sihacleanup-retention / исчерпание пула) ответ юзеру не уходил — модалка
«три точки» крутилась ~20 мин. `log_action_bounded` ограничивает и acquire, и INSERT
таймаутом и НЕ бросает наверх. БД/сеть не нужны — пул мокаем.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from core import audit_log


class _HangAcquire:
    """acquire()-контекст, чей вход виснет навсегда — эмулирует лок/исчерпание пула."""
    async def __aenter__(self):
        await asyncio.sleep(3600)

    async def __aexit__(self, *exc):
        return False


class _HangPool:
    def acquire(self):
        return _HangAcquire()


class _FakeConn:
    def __init__(self):
        self.calls: list[tuple] = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))


class _OkAcquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


class _OkPool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _OkAcquire(self._conn)


@pytest.mark.asyncio
async def test_bounded_audit_returns_on_hang():
    """Зависший acquire НЕ держит вызывающий роут: возврат за ~timeout, False, без
    исключения (иначе модалка провижена крутилась бы вечно — тот самый баг round-3)."""
    t0 = time.monotonic()
    ok = await audit_log.log_action_bounded(
        _HangPool(), "admin@1.2.3.4", "provision.make-exit",
        target="server_id=1", details={"ok": True}, timeout=0.1)
    dt = time.monotonic() - t0
    assert ok is False
    assert dt < 2.0, f"должны уложиться около timeout, а не висеть: {dt:.2f}s"


@pytest.mark.asyncio
async def test_bounded_audit_writes_on_healthy_pool():
    """Здоровый пул — запись реально проходит (один INSERT в audit_log), возврат True."""
    conn = _FakeConn()
    ok = await audit_log.log_action_bounded(
        _OkPool(conn), "admin@1.2.3.4", "provision.link-origin",
        target="server_id=2", details={"dry_run": False}, timeout=5)
    assert ok is True
    assert len(conn.calls) == 1
    assert "INSERT INTO audit_log" in conn.calls[0][0]


@pytest.mark.asyncio
async def test_bounded_audit_false_when_acquire_raises():
    """Сбой на уровне пула (acquire бросает — напр. пул исчерпан/закрыт) — best-effort:
    False, наверх НЕ бросаем. (Ошибку самого INSERT глотает внутренний log_action —
    там свой fail-soft — так что этот путь про поломку именно acquire/пула.)"""
    class _BoomAcquire:
        async def __aenter__(self):
            raise RuntimeError("pool exhausted")

        async def __aexit__(self, *exc):
            return False

    class _BoomPool:
        def acquire(self):
            return _BoomAcquire()

    ok = await audit_log.log_action_bounded(
        _BoomPool(), "admin@x", "provision.status", target="server_id=3", timeout=5)
    assert ok is False
