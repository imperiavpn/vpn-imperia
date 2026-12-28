"""Local text overrides for the public site. Prices always come from the catalogue."""
from __future__ import annotations

import json
import logging

from stores import config_files

log = logging.getLogger(__name__)

_FILE = "landing.json"

def _example_defaults() -> dict:
    from pathlib import Path
    example = Path(__file__).resolve().parents[1] / "landing.json.example"
    return json.loads(example.read_text(encoding="utf-8"))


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


def message(key, **params):
    """Plain text. Only literal placeholders are replaced, without expression evaluation."""
    defaults=_example_defaults()["bot"]
    bot=load().get("bot")
    value=bot.get(key) if isinstance(bot,dict) else None
    if not isinstance(value,str) or not value.strip() or key=="pay_button" and value.count("{amount}")!=1:
        value=defaults[key]
    for name,item in params.items():
        value=value.replace("{"+name+"}",str(item))
    return value
