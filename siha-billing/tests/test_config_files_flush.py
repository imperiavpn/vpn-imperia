"""Регресс: правка конфиг-файла из админки (Админка → Файлы) ОБЯЗАНА сбросить
кэш подписок (`sub:resp`).

Контекст: SUB_CACHE_TTL_SEC поднят до 3600с (длинный кэш /sub). `save_file_and_invalidate`
раньше дёргал только `business_settings.invalidate_global` (hot-reload config), но НЕ
флашил кэш рендера /sub. → правка routing.json / cdn_templates.json / ru_direct.json /
container.json (анти-ТСПУ-ручки) не долетала до клиентов до ЧАСА — «конфиг не работает».
До длинного TTL (60с) это само-лечилось за минуту и было незаметно. Фикс: мягкий
`mark_all_stale_response` (serve-stale) на ЛЮБОМ editable-файле.
"""
import pytest

from stores import config_files


@pytest.mark.asyncio
async def test_file_save_soft_flushes_sub_cache(monkeypatch):
    calls = {"stale": 0}

    async def _fake_save(name, content):
        return {"saved": True, "restart": False}

    async def _fake_stale():
        calls["stale"] += 1
        return 7

    monkeypatch.setattr(config_files, "save_file_async", _fake_save)
    from stores import sub_cache
    monkeypatch.setattr(sub_cache, "mark_all_stale_response", _fake_stale)

    res = await config_files.save_file_and_invalidate("routing.json", "{}")
    assert calls["stale"] == 1                 # кэш /sub сброшен
    assert res["sub_cache_staled"] == 7


@pytest.mark.asyncio
async def test_business_settings_save_flushes_both(monkeypatch):
    """business_settings.json: и hot-reload config (invalidate_global), И флаш /sub
    (sub-флаги SUB_JSON_* рендерятся в тело подписки)."""
    calls = {"stale": 0, "global": 0}

    async def _fake_save(name, content):
        return {"saved": True, "restart": False}

    async def _fake_stale():
        calls["stale"] += 1
        return 3

    async def _fake_global():
        calls["global"] += 1

    monkeypatch.setattr(config_files, "save_file_async", _fake_save)
    from stores import sub_cache
    monkeypatch.setattr(sub_cache, "mark_all_stale_response", _fake_stale)
    from core import business_settings
    monkeypatch.setattr(business_settings, "invalidate_global", _fake_global)

    res = await config_files.save_file_and_invalidate("business_settings.json", "{}")
    assert calls["global"] == 1                # hot-reload значений
    assert calls["stale"] == 1                 # + сброс кэша рендера /sub
    assert res.get("hot_reload") is True


@pytest.mark.asyncio
async def test_flush_failure_does_not_break_save(monkeypatch):
    """Сбой флаша кэша (Redis недоступен) НЕ должен ронять сохранение файла (fail-soft):
    файл уже записан, клиенты подхватят по истечении TTL."""
    async def _fake_save(name, content):
        return {"saved": True, "restart": False}

    async def _boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(config_files, "save_file_async", _fake_save)
    from stores import sub_cache
    monkeypatch.setattr(sub_cache, "mark_all_stale_response", _boom)

    res = await config_files.save_file_and_invalidate("cdn_templates.json", "{}")
    assert res["saved"] is True                # сохранение не упало
