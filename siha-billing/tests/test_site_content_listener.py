"""Регресс: site_content invalidation listener делегирует общему
`redis_store.pubsub_listen_forever` (get_message(timeout=…), на простое → None),
а НЕ слушает через `ps.listen()`.

Раньше `async for … in ps.listen()` + socket_timeout=15с на pubsub-клиенте давали
TimeoutError на каждом простое канала → WARNING «site_content … crashed: Timeout
reading» каждые ~20с (15с таймаут + 5с sleep) и в окне реконнекта могли пропустить
invalidate. Тест фиксирует правильный путь, чтобы не откатиться к ps.listen().
"""
import asyncio

from stores import site_content_store


def test_listener_delegates_to_pubsub_helper(monkeypatch):
    captured: dict = {}

    async def fake_listen(channel, on_message, *, name, logger, on_cycle=None, **kw):
        captured.update(channel=channel, on_message=on_message,
                        on_cycle=on_cycle, name=name)

    # Подменяем общий хелпер — реального Redis в CI нет.
    monkeypatch.setattr("core.redis_store.pubsub_listen_forever", fake_listen)
    asyncio.run(site_content_store.start_invalidation_listener())

    # Подписка на правильный канал через общий хелпер (не ps.listen()).
    assert captured["channel"] == site_content_store._INVALIDATE_CHANNEL
    # on_cycle — сброс кэша на реконнекте (страховка от пропущенного invalidate).
    assert captured["on_cycle"] is site_content_store.invalidate_cache_local


def test_on_message_resets_cache(monkeypatch):
    captured: dict = {}

    async def fake_listen(channel, on_message, *, name, logger, on_cycle=None, **kw):
        captured["on_message"] = on_message

    monkeypatch.setattr("core.redis_store.pubsub_listen_forever", fake_listen)
    asyncio.run(site_content_store.start_invalidation_listener())

    # Колбэк на сообщение сбрасывает TTL-таймстамп кэша → следующий t()
    # перечитает site_content из БД.
    site_content_store._CACHE_LOADED_AT = 12345.0
    captured["on_message"]({"type": "message", "data": "site_content"})
    assert site_content_store._CACHE_LOADED_AT == 0.0
