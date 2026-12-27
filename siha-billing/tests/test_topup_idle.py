"""Тесты чистой логики topup-idle уведомления (stores/topup_idle).

SQL-выборка (topup_idle_candidates) — интеграционная, тут покрываем чистые
хелперы: дедуп-ключ по (пополнение × устройство) и inline-клавиатуру
уведомления.
"""
from __future__ import annotations

from datetime import UTC, datetime

from stores.topup_idle import topup_idle_keyboard, topup_idle_ref_key


# ─────────── topup_idle_ref_key ───────────
def test_ref_key_minute_precision():
    ts = datetime(2026, 9, 12, 11, 1, 30, tzinfo=UTC)
    assert topup_idle_ref_key(ts) == "topupidle-202609121101"


def test_ref_key_includes_device():
    ts = datetime(2026, 9, 12, 11, 1, tzinfo=UTC)
    assert topup_idle_ref_key(ts, "02F7") == "topupidle-202609121101-02F7"


def test_ref_key_distinct_per_device():
    ts = datetime(2026, 9, 12, 11, 1, tzinfo=UTC)
    # одно пополнение, два устройства → два разных ключа (каждое своё сообщение)
    assert topup_idle_ref_key(ts, "02F7") != topup_idle_ref_key(ts, "DD53")


def test_ref_key_distinct_per_topup():
    a = topup_idle_ref_key(datetime(2026, 9, 12, 11, 1, tzinfo=UTC), "02F7")
    b = topup_idle_ref_key(datetime(2026, 9, 15, 9, 30, tzinfo=UTC), "02F7")
    assert a != b  # новое пополнение → новый ключ → уведомление можно снова


def test_ref_key_none():
    assert topup_idle_ref_key(None) == "topupidle-none"
    assert topup_idle_ref_key(None, "02F7") == "topupidle-none-02F7"


# ─────────── topup_idle_keyboard ───────────
def test_keyboard_shape():
    kb = topup_idle_keyboard("abc-123")
    assert kb == {
        "inline_keyboard": [
            [{"text": "🗑 Удалить подписку", "callback_data": "dev:del:abc-123"}],
        ],
    }


def test_keyboard_callback_carries_device_id():
    kb = topup_idle_keyboard("uuid-xyz")
    btn = kb["inline_keyboard"][0][0]
    # роутится в штатный подтверждающий экран бота (cb_dev_del_confirm)
    assert btn["callback_data"] == "dev:del:uuid-xyz"
