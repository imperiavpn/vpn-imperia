"""Резюм подписки выносит xray-фан-аут в фон (arq `provision_resume`), чтобы
синхронный HTTP на ноды НЕ держал платёжный вебхук (масштаб на 100к).

Проверяем контракт `device_service.enqueue_resume_xray`:
  • пустые списки → ни enqueue, ни инлайн (no-op);
  • enqueue удался → инлайн НЕ зовём (HTTP ушёл в фон);
  • enqueue вернул None (Redis недоступен) → инлайн-фолбэк, чтобы не потерять провижн.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from stores import device_service
from stores.device_service import _filter_resume_ops_by_state


# ═════════ DB-verify фильтр (post-commit-гарантия без протягивания ops) ═════════
# Джоба/фолбэк действуют ТОЛЬКО по актуальному состоянию БД: если tx-инициатор
# откатился — состояние прежнее, действие пропускается (ноды не трогаем зря).

def _st(**devs):
    # devs: id -> (is_paused, billing_period)
    return {k: {"is_paused": v[0], "billing_period": v[1]} for k, v in devs.items()}


def test_filter_enable_only_active():
    # enable применяется только к реально активным (is_paused=False).
    state = _st(a=(False, "day"), b=(True, "day"))
    en, dis, rs = _filter_resume_ops_by_state(state, ["a", "b"], [], [])
    assert en == ["a"]          # b на паузе (tx откатился?) → не включаем
    assert dis == [] and rs == []


def test_filter_disable_only_paused():
    state = _st(a=(True, "day"), b=(False, "day"))
    _en, dis, _rs = _filter_resume_ops_by_state(state, [], ["a", "b"], [])
    assert dis == ["a"]         # b активно → не выключаем


def test_filter_reset_only_active_monthly():
    state = _st(m=(False, "month"), mp=(True, "month"), d=(False, "day"))
    _en, _dis, rs = _filter_resume_ops_by_state(state, [], [], ["m", "mp", "d"])
    assert rs == ["m"]          # mp на паузе, d — подневной → не сбрасываем


def test_filter_unknown_id_dropped():
    # id, которого нет в снимке БД (напр. удалён) — выкидываем из всех списков.
    state = _st(a=(False, "day"))
    en, dis, rs = _filter_resume_ops_by_state(state, ["a", "ghost"], ["ghost"], ["ghost"])
    assert en == ["a"] and dis == [] and rs == []


@pytest.mark.asyncio
async def test_enqueue_resume_xray_empty_is_noop(monkeypatch):
    enq = AsyncMock(return_value=object())
    inline = AsyncMock()
    monkeypatch.setattr("core.arq_client.enqueue", enq)
    monkeypatch.setattr(device_service, "apply_resume_xray", inline)

    await device_service.enqueue_resume_xray(
        None, 1, enable_device_ids=[], disable_device_ids=[], reset_device_ids=[])

    enq.assert_not_called()
    inline.assert_not_called()


@pytest.mark.asyncio
async def test_enqueue_resume_xray_defers_when_enqueue_ok(monkeypatch):
    # enqueue вернул job (truthy) → HTTP в фоне, инлайн не трогаем.
    enq = AsyncMock(return_value=object())
    inline = AsyncMock()
    monkeypatch.setattr("core.arq_client.enqueue", enq)
    monkeypatch.setattr(device_service, "apply_resume_xray", inline)

    await device_service.enqueue_resume_xray(
        None, 42, enable_device_ids=["d1"], reset_device_ids=["d1"])

    enq.assert_awaited_once()
    # user_id позиционно + device-списки kwargs'ами в задачу provision_resume.
    args, kwargs = enq.call_args
    assert args[0] == "provision_resume" and args[1] == 42
    assert kwargs["enable_device_ids"] == ["d1"]
    assert kwargs["reset_device_ids"] == ["d1"]
    # Отсрочка → воркер берёт задачу после коммита tx-инициатора.
    assert kwargs["_defer_by"] == device_service._RESUME_XRAY_DEFER_SEC
    inline.assert_not_called()


@pytest.mark.asyncio
async def test_enqueue_resume_xray_inline_fallback_when_redis_down(monkeypatch):
    # enqueue вернул None (Redis лёг) → инлайн-фолбэк, провижн не теряется.
    enq = AsyncMock(return_value=None)
    inline = AsyncMock()
    monkeypatch.setattr("core.arq_client.enqueue", enq)
    monkeypatch.setattr(device_service, "apply_resume_xray", inline)

    await device_service.enqueue_resume_xray(
        None, 7, disable_device_ids=["d2"])

    enq.assert_awaited_once()
    inline.assert_awaited_once()
    args, _ = inline.call_args
    assert args[1] == 7 and args[3] == ["d2"]  # (conn, user_id, enable, disable, reset)
