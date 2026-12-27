"""CDN-шаблоны обхода (пара-блоб): единый источник механизма packet-up для
ОДНОГО CDN-фронта — чтобы клиент и origin-инбаунд НЕ разъезжались (ТСПУ меняет
механизм часто, менять надо в одном месте).

Шаблон = именованная запись в `core/cdn_templates.json` (редактируется в
Админка → Файлы, hot-reload, вне git, деплой не затирает — как routing.json):

    {
      "<имя>": {
        "note": "человекочитаемое описание",
        "client_stream": { … streamSettings клиентского xhttp-outbound … },
        "node_stream":   { … stream_settings origin-инбаунда (для Фазы 2 sync) … }
      }
    }

`client_stream` отдаётся клиенту ВЕРБАТИМ (`panel/xray_json.build_cdn_outbound`
подставляет только уникальное: uuid/адрес/host/serverName/path per-exit). Так у
шаблона максимум гибкости (любые поля xhttp/tls/sockopt), а нода и клиент берутся
из ОДНОЙ записи. `node_stream` — нода-часть той же пары: Фаза 2 (кнопка
«Синхронизация инбаундов» в карточке origin, `node_orchestrator.sync_origin_inbounds`
→ глагол `sync-from-cdn`) перезаписывает ею `stream_settings` ВСЕХ from-cdn инбаундов
ноды, сохраняя уникальный path каждого. Так механизм packet-up ноды и клиента —
из одной записи, без ручной правки инбаундов по одному.

Фронт выбирает шаблон по имени: `cdn_fronts.template`. Пусто/нет шаблона →
прежнее поведение (механизм из config.SUB_CDN_* + params фронта).

Чистый парс (`parse_templates`) тестируется без диска; `load()` читает файл через
`stores/config_files` (тот же белый список/бэкап), fail-soft → {}.
"""
from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)

_CONFIG_NAME = "cdn_templates.json"


def parse_templates(raw) -> dict:
    """Сырой JSON-текст/объект → карта шаблонов {имя: {...}}. Мусор/битое → {}.
    Оставляем только записи-объекты (значение — dict). Чистая, тест=бой."""
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for name, tpl in raw.items():
        if isinstance(name, str) and name.strip() and isinstance(tpl, dict):
            out[name.strip()] = tpl
    return out


def client_stream(templates: dict, name: str | None) -> dict | None:
    """streamSettings-блоб клиентской части шаблона `name` (или None, если шаблон
    не задан/не найден/без client_stream). Чистая."""
    return _part(templates, name, "client_stream")


def node_stream(templates: dict, name: str | None) -> dict | None:
    """stream_settings-блоб origin-инбаунда (нода-часть шаблона `name`) — Фаза 2 синка
    инбаундов (`node_orchestrator.sync_origin_inbounds`). None, если шаблон не задан/не
    найден/без node_stream (тогда синкать нечего). Чистая, тест=бой."""
    return _part(templates, name, "node_stream")


def _part(templates: dict, name: str | None, key: str) -> dict | None:
    if not name:
        return None
    tpl = (templates or {}).get(str(name).strip())
    if not isinstance(tpl, dict):
        return None
    v = tpl.get(key)
    return v if isinstance(v, dict) and v else None


def load() -> dict:
    """Прочитать `core/cdn_templates.json` (через config_files: белый список,
    .example-фолбэк). fail-soft → {} (обход работает на дефолтах). Читается на
    сборке /sub — как routing.json; кэш держит вызывающий (одно чтение на подписку)."""
    try:
        from stores import config_files
        return parse_templates(config_files.read_file(_CONFIG_NAME))
    except Exception as e:  # noqa: BLE001 — конфиг опционален, не валим /sub
        log.debug("cdn_templates load fail: %s", e)
        return {}
