# landing_store.py — контент главной страницы (лендинга), редактируемый из
# админки. Хранится в landing.json (config_files, вне git; fallback на
# landing.json.example). Тарифы и приложения на лендинге НЕ хранятся здесь —
# они подтягиваются из БД / apps.json; тут только заголовки этих секций и
# полностью редактируемые секции (hero, статистика, шаги, локации, российские
# сервисы, преимущества, FAQ, футер).
#
# load() всегда возвращает полный словарь: пользовательские значения
# накладываются поверх дефолтов (deep-merge), поэтому отсутствующий/битый ключ
# не роняет рендер. Читается на каждый запрос лендинга (дёшево, один инстанс),
# кэш не нужен.

from __future__ import annotations

import json
import logging

from stores import config_files

log = logging.getLogger(__name__)

_FILE = "landing.json"

# Порядок секций на странице (сверху вниз). Тарифы/приложения — авто-секции.
SECTION_ORDER = ("hero", "stats", "steps", "locations", "ru_services",
                 "features", "apps", "pricing", "faq", "footer")


def _example_defaults() -> dict:
    """Дефолты = содержимое landing.json.example (единый источник правды, не
    дублируем структуру в коде). Если example нет/битый — минимальный каркас."""
    try:
        raw = config_files.read_file(_FILE)   # отдаёт .example, если файла нет
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception as e:
        log.warning("landing defaults read failed: %s", e)
    return {"hero": {"visible": True, "title_line1": "{brand_name}",
                     "title_line2": "", "subtitle": "", "marquee": [],
                     "cta_primary": "Подключиться", "cta_secondary": ""}}


def _deep_merge(base: dict, over: dict) -> dict:
    """Рекурсивно накладывает over поверх base (для dict). Списки и скаляры
    заменяются целиком (карточки редактируются как единый список)."""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load() -> dict:
    from stores import project_settings as project
    if project.revision():
        return project.render(project.current("landing"))
    """Полный конфиг лендинга: значения из landing.json поверх дефолтов.
    Никогда не бросает — при ошибке отдаёт дефолты (лендинг всегда рендерится)."""
    defaults = _example_defaults()
    try:
        import os
        path = config_files._safe_path(_FILE)
        if not os.path.exists(path):
            return defaults          # файла нет → чистые дефолты (уже из example)
        with open(path, encoding="utf-8") as f:
            user = json.loads(f.read())
        if not isinstance(user, dict):
            return defaults
        return _deep_merge(defaults, user)
    except Exception as e:
        log.warning("landing load failed, using defaults: %s", e)
        return defaults


def save(data: dict) -> dict:
    """Сохранить конфиг лендинга (валидный JSON, с бэкапом .bak — как все
    config_files). Возвращает {'saved': True}."""
    content = json.dumps(data, ensure_ascii=False, indent=2)
    return config_files.save_file(_FILE, content)


async def save_async(data: dict) -> dict:
    """То же, что `save()`, но блокирующая запись (flock + fsync) уходит в
    отдельный поток — для вызова из async-эндпоинтов админки."""
    content = json.dumps(data, ensure_ascii=False, indent=2)
    return await config_files.save_file_async(_FILE, content)


def section_visible(cfg: dict, name: str) -> bool:
    """Показывать ли секцию: visible != False (по умолчанию показываем).
    Чистая, тестируемая — используется и рендером, и тестами flag-parity."""
    sec = cfg.get(name)
    if not isinstance(sec, dict):
        return False
    return sec.get("visible", True) is not False
