"""Реестр клиентских приложений (INCY / HAPP / v2RayTun) для экрана выбора
приложения в боте и веб-кабинете.

Источник — `core/apps.json` (редактируется через админку → Файлы, как
`routing.json`). Файл **опционален**: при отсутствии/битом JSON отдаём
встроенные дефолты (fail-soft, никогда не падаем). Наборы приложений, бейджи
и store-URL'ы — **пофайлово по ОС** (iOS / Android / Windows), чтобы админ мог
менять состав, подписи и ссылки на магазины без правки кода.

Модуль чистый (без БД/async) — чтобы покрыть тестами и переиспользовать из
`api/web.py` (кабинет + бридж) и `bot/bot.py` (экран выбора)."""

import json
import logging
import os

log = logging.getLogger(__name__)

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_APPS_JSON = os.path.join(_BASE_DIR, "apps.json")

# Встроенные дефолты — используются если core/apps.json нет или он битый.
# store пустой → кнопка «Скачать» скрывается (URL магазинов админ заполняет
# сам через Файлы: в доках apps.json нет — они меняются со временем).
DEFAULT_APPS = {
    "incy":     {"title": "INCY",     "encoder": "incy",     "store": {"iOS": "", "Android": "", "Windows": ""}},
    "happ":     {"title": "HAPP",     "encoder": "happ",     "store": {"iOS": "", "Android": "", "Windows": ""}},
    "v2raytun": {"title": "v2RayTun", "encoder": "v2raytun", "store": {"iOS": "", "Android": "", "Windows": ""}},
}

# Пофайлово по ОС: iOS/Android — INCY(рекомендуемый)/HAPP(топ)/v2raytun;
# Windows — HAPP(рекомендуемый)/v2raytun (без INCY, только 2 приложения).
DEFAULT_OS_LAYOUT = {
    "iOS": [
        {"app": "incy", "badge": "рекомендуемый"},
        {"app": "happ", "badge": "топ"},
        {"app": "v2raytun", "badge": ""},
    ],
    "Android": [
        {"app": "incy", "badge": "рекомендуемый"},
        {"app": "happ", "badge": "топ"},
        {"app": "v2raytun", "badge": ""},
    ],
    "Windows": [
        {"app": "happ", "badge": "рекомендуемый"},
        {"app": "v2raytun", "badge": ""},
    ],
}

# Куда откатываемся, если devices.os не совпал ни с одним ключом os_layout.
# iOS-набор самый полный (3 приложения).
_FALLBACK_OS = "iOS"

# ОС-агностичный пикер (новые устройства без выбора ОС, DEVICE_OS_PICKER_ENABLED=False):
# fp теперь по UA запроса → ОС на подписке стала рудиментом. Эти значения os → «все
# приложения» (объединение по всем ОС).
_ALL_OS_SENTINELS = {"any", "all", "*", "любая"}


def _normalize_os(os_name: str | None) -> str:
    """Приводит произвольную строку ОС (devices.os = 'iOS'/'Android'/'Windows',
    но бывает 'iOS / Mac' и т.п.) к ключу os_layout."""
    s = (os_name or "").strip().lower()
    if s.startswith(("ios", "mac", "iphone", "ipad")):
        return "iOS"
    if s.startswith("android"):
        return "Android"
    if s.startswith("win"):
        return "Windows"
    # Точное совпадение по ключам (кастомная ОС в apps.json) — иначе фолбэк.
    return os_name if os_name in _load()[1] else _FALLBACK_OS


# Кэш разбора apps.json по (путь, mtime_ns, size): /sub дёргает реестр (link_slots,
# store_groups) на КАЖДОЙ отдаче — не перечитываем файл, пока он не изменился.
# Правка через Админку → Файлы меняет mtime → подхват сразу (hot-reload сохранён).
_PARSE_CACHE: dict = {"key": None, "data": None}


def _load() -> tuple[dict, dict]:
    """Читает apps.json → (apps, os_layout) с mtime-кэшем. Fail-soft: любая ошибка
    (нет файла / битый JSON / неверная структура) → встроенные дефолты."""
    try:
        from stores import project_settings
        active=project_settings.current("apps")
        if active is not None:
            return active["apps"],active["os_layout"]
        st = os.stat(_APPS_JSON)
    except OSError:
        return DEFAULT_APPS, DEFAULT_OS_LAYOUT
    key = (_APPS_JSON, st.st_mtime_ns, st.st_size)
    cached = _PARSE_CACHE
    if cached["key"] == key and cached["data"] is not None:
        return cached["data"]
    try:
        with open(_APPS_JSON, encoding="utf-8") as f:
            data = json.load(f)
        apps = data.get("apps") or DEFAULT_APPS
        layout = data.get("os_layout") or DEFAULT_OS_LAYOUT
        if not isinstance(apps, dict) or not isinstance(layout, dict):
            raise ValueError("apps/os_layout должны быть объектами")
        res = (apps, layout)
    except Exception as e:
        log.warning("app_registry: не смог прочитать apps.json (%s) — дефолты", e)
        res = (DEFAULT_APPS, DEFAULT_OS_LAYOUT)
    _PARSE_CACHE["key"] = key
    _PARSE_CACHE["data"] = res
    return res


def _store_url_from_meta(meta: dict, os_key: str) -> str:
    store = meta.get("store") or {}
    if isinstance(store, dict):
        return (store.get(os_key) or "").strip()
    return ""


def all_apps_layout() -> list[dict]:
    """Все приложения (объединение по ВСЕМ ОС) — для OS-агностичного пикера (новые
    устройства без выбора ОС). Дедуп по app_id (первое вхождение держит бейдж/порядок),
    store_url="" (ОС неизвестна → кнопка «Скачать» скрыта; импорт/QR OS-агностичны).
    Чистая (тест=бой)."""
    apps, layout = _load()
    keys = list(layout.keys()) or list(DEFAULT_OS_LAYOUT.keys())
    seen: set[str] = set()
    out: list[dict] = []
    for key in keys:
        for e in (layout.get(key) or []):
            app_id = (e or {}).get("app")
            meta = apps.get(app_id)
            if not app_id or app_id in seen or not isinstance(meta, dict):
                continue
            seen.add(app_id)
            out.append({
                "app_id": app_id,
                "title": meta.get("title", app_id),
                "badge": (e.get("badge") or "").strip(),
                "encoder": meta.get("encoder", app_id),
                "store_url": "",
            })
    return out


def os_layout(os_name: str | None) -> list[dict]:
    """Список приложений для экрана выбора под данную ОС. Каждый элемент:
    ``{app_id, title, badge, encoder, store_url}``. Неизвестные в apps app_id
    из layout пропускаются (fail-soft). Порядок = порядок в os_layout. os_name из
    _ALL_OS_SENTINELS ('any'/'all'/…) → все приложения (OS-агностичный пикер)."""
    if (os_name or "").strip().lower() in _ALL_OS_SENTINELS:
        return all_apps_layout()
    apps, layout = _load()
    key = _normalize_os(os_name)
    entries = (
        layout.get(key)
        or layout.get(_FALLBACK_OS)
        or []
    )
    out: list[dict] = []
    for e in entries:
        app_id = (e or {}).get("app")
        meta = apps.get(app_id)
        if not app_id or not isinstance(meta, dict):
            continue
        out.append({
            "app_id": app_id,
            "title": meta.get("title", app_id),
            "badge": (e.get("badge") or "").strip(),
            "encoder": meta.get("encoder", app_id),
            "store_url": _store_url_from_meta(meta, key),
        })
    return out


def app_meta(app_id: str) -> dict | None:
    """Метаданные приложения по id (title/encoder/store) или None, если такого
    приложения нет в реестре."""
    apps, _ = _load()
    meta = apps.get(app_id)
    if not isinstance(meta, dict):
        return None
    return {
        "app_id": app_id,
        "title": meta.get("title", app_id),
        "encoder": meta.get("encoder", app_id),
        "store": meta.get("store") or {},
        "logo": (meta.get("logo") or "").strip() if isinstance(meta.get("logo"), str) else "",
        "link_slots": _coerce_slots(meta.get("link_slots")),
    }


def _coerce_slots(val) -> int:
    """Число ссылок, которое приложение умеет прикрепить к подписке (1..3).
    Невалидно/не задано → 1 (безопасный минимум — только сайт)."""
    try:
        n = int(val)
    except (TypeError, ValueError):
        return 1
    return max(1, min(3, n))


def link_slots(app_id: str) -> int:
    """Сколько ссылок приложение умеет прикрепить к карточке подписки (1..3).
    Единый источник — apps.json (поле link_slots). Неизвестное/не задано → 1."""
    apps, _ = _load()
    meta = apps.get(app_id)
    if not isinstance(meta, dict):
        return 1
    return _coerce_slots(meta.get("link_slots"))


def store_url(app_id: str, os_name: str | None) -> str:
    """Store-URL приложения под ОС ('' если не задан → кнопка «Скачать» скрыта)."""
    if (os_name or "").strip().lower() in _ALL_OS_SENTINELS:
        return ""
    meta = app_meta(app_id)
    if not meta:
        return ""
    return _store_url_from_meta(meta, _normalize_os(os_name))


# Единый порядок ОС для кнопок «Скачать» (бот + веб-кабинет + /connect).
STORE_OS_ORDER = (
    ("iOS",     "iOS / Mac", "App Store",   "🍎", "fa-brands fa-apple"),
    ("Android", "Android",   "Google Play", "🤖", "fa-brands fa-google-play"),
    ("Windows", "Windows",   "Windows",     "🪟", "fa-brands fa-windows"),
)

def store_urls(app_id: str) -> list[dict]:
    """Все непустые store-URL приложения по ОС.
    Элемент: {os, label, store_label, emoji, icon, url}.
    Пустые строки пропускаются; кастомные ключи ОС из apps.json тоже попадают."""
    meta = app_meta(app_id)
    if not meta:
        return []
    store = meta.get("store") or {}
    if not isinstance(store, dict):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for os_key, label, store_label, emoji, icon in STORE_OS_ORDER:
        seen.add(os_key)
        url = (store.get(os_key) or "").strip()
        if url:
            out.append({
                "os": os_key,
                "label": label,
                "store_label": store_label,
                "emoji": emoji,
                "icon": icon,
                "url": url,
            })
    for os_key, raw_url in store.items():
        if os_key in seen:
            continue
        url = (raw_url or "").strip()
        if url:
            out.append({
                "os": os_key,
                "label": os_key,
                "store_label": os_key,
                "emoji": "⬇️",
                "icon": "fa-solid fa-download",
                "url": url,
            })
    return out


# Классификатор store-ключа apps.json → (group, option_key, label, icon) по
# ПОДСТРОКАМ (регистронезависимо), в порядке приоритета: специфичное (dmg/apk)
# раньше платформы. Так человекочитаемые ключи ('MacOS dmg', 'Android apk',
# 'App Store (iOS/Mac)') попадают в нужный ВАРИАНТ, а не плодят лишние кнопки.
# (substrings, group, option_key, label, option_icon)
_STORE_MATCH = (
    (("dmg",), "ios_mac", "Mac", "dmg", "fa-brands fa-apple"),
    (("apk",), "android", "APK", "APK", "fa-brands fa-android"),
    (("appstore", "app store", "app-store", "iphone", "ipad", "ios"),
     "ios_mac", "iOS", "App Store", "fa-brands fa-app-store-ios"),
    (("macos", "mac", "osx"), "ios_mac", "Mac", "dmg", "fa-brands fa-apple"),
    (("googleplay", "google play", "google-play", "gplay", "play store", "playstore"),
     "android", "Android", "Google Play", "fa-brands fa-google-play"),
    (("android",), "android", "Android", "Google Play", "fa-brands fa-google-play"),
    (("windows", "win", "exe"), "windows", "Windows", "Windows", "fa-brands fa-windows"),
)

# Метаданные групп (главная кнопка), порядок групп и вариантов внутри группы.
_GROUP_META = {
    "ios_mac": {"label": "iOS / Mac", "emoji": "🍎", "icon": "fa-brands fa-apple"},
    "android": {"label": "Android", "emoji": "🤖", "icon": "fa-brands fa-android"},
    "windows": {"label": "Windows", "emoji": "🪟", "icon": "fa-brands fa-windows"},
}
_GROUP_ORDER = ("ios_mac", "android", "windows")
_OPTION_ORDER = {"ios_mac": ("iOS", "Mac"), "android": ("Android", "APK"), "windows": ("Windows",)}


def _classify_store_key(key_lower: str):
    """store-ключ (lower) → (group, option_key, label, icon) или None (кастомный)."""
    for subs, group, okey, label, icon in _STORE_MATCH:
        if any(s in key_lower for s in subs):
            return (group, okey, label, icon)
    return None


def store_groups(app_id: str) -> list[dict]:
    """Сгруппированные store-ссылки для ВЛОЖЕННЫХ кнопок «Скачать».
    Элемент: ``{group, label, emoji, icon, options:[{key,label,icon,url}]}``.
    Группа с >1 вариантом → подменю (iOS/Mac → App Store|dmg; Android → Google
    Play|APK). Ключи store классифицируются по ПОДСТРОКАМ (dmg/apk/appstore/ios/
    android/win) — 'MacOS dmg'/'Android apk'/'App Store' попадают в нужный вариант.
    Неопознанные ключи → отдельная кнопка (ничего не теряем). Чистая (тест=бой)."""
    meta = app_meta(app_id)
    if not meta:
        return []
    store = meta.get("store") or {}
    if not isinstance(store, dict):
        return []
    buckets: dict[str, dict] = {}        # group → {option_key: option-dict}
    custom: list[tuple[str, str]] = []
    for k, v in store.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        url = v.strip()
        if not url:
            continue
        cls = _classify_store_key(k.strip().lower())
        if cls:
            group, okey, label, icon = cls
            opts = buckets.setdefault(group, {})
            opts.setdefault(okey, {"key": okey, "label": label, "icon": icon, "url": url})
        else:
            custom.append((k, url))
    out: list[dict] = []
    for group in _GROUP_ORDER:
        opts_by_key = buckets.get(group)
        if not opts_by_key:
            continue
        order = _OPTION_ORDER.get(group, ())
        options = [opts_by_key[k] for k in order if k in opts_by_key]
        options += [o for k, o in opts_by_key.items() if k not in order]
        g = _GROUP_META[group]
        out.append({"group": group, "label": g["label"], "emoji": g["emoji"],
                    "icon": g["icon"], "options": options})
    for orig, url in custom:
        out.append({"group": orig.lower(), "label": orig, "emoji": "⬇️",
                    "icon": "fa-solid fa-download",
                    "options": [{"key": orig, "label": orig,
                                 "icon": "fa-solid fa-download", "url": url}]})
    return out


def store_options(app_id: str) -> list[dict]:
    """ПЛОСКИЙ список вариантов «Скачать» приложения — для ручного отбора.

    Элемент: ``{key, label, icon, url, group, store_key}`` (`store_key` — ключ
    как он записан в apps.json). Порядок — как у `store_groups` (группы, внутри
    — варианты), кастомные ключи в конце. Нужен там, где набор кнопок задаёт
    ВЛАДЕЛЕЦ (мастер инструкции: у iPhone только App Store, у Mac — App Store и
    dmg), а не платформа. Чистая (тест=бой).
    """
    out: list[dict] = []
    store = (app_meta(app_id) or {}).get("store") or {}
    raw_by_url = {str(v).strip(): str(k).strip()
                  for k, v in store.items() if isinstance(k, str) and isinstance(v, str)}
    for g in store_groups(app_id):
        for o in g.get("options", []):
            out.append({**o, "group": g.get("group", ""),
                        "store_key": raw_by_url.get(o.get("url", ""), o.get("key", ""))})
    return out


def is_known_app(app_id: str) -> bool:
    """Есть ли app_id в реестре (для валидации callback/эндпоинтов)."""
    apps, _ = _load()
    return app_id in apps


def app_id_by_title(title: str | None) -> str | None:
    """app_id по title (регистронезависимо) или None. Для лендинга: карточка БЕЗ
    явного app_id сопоставляется с apps.json по названию (INCY/HAPP/v2RayTun) →
    единый источник ссылок без ручной правки landing.json."""
    if not title:
        return None
    apps, _ = _load()
    t = str(title).strip().lower()
    for aid, meta in apps.items():
        if isinstance(meta, dict) and str(meta.get("title") or aid).strip().lower() == t:
            return aid
    return None


# ─── Мастер инструкции (бот v2): ОС → приложение → шаги ───
# Экран «Выберите устройство для подключения» берёт набор ОС ОТСЮДА (тот же
# `os_layout` из apps.json, что и пикер приложений) — отдельного списка ОС не
# заводим, иначе он разъедется с реестром.
_OS_GROUP = {"iOS": "ios_mac", "Android": "android", "Windows": "windows"}


def os_keys() -> list[str]:
    """Ключи ОС из `os_layout` (порядок = порядок в apps.json). Чистая (тест=бой)."""
    _, layout = _load()
    keys = [k for k in layout if isinstance(k, str) and k.strip()]
    return keys or list(DEFAULT_OS_LAYOUT.keys())


def os_label(os_key: str | None) -> str:
    """Подпись кнопки ОС: «🍎 iOS / Mac» / «🤖 Android» / «🪟 Windows».
    Кастомный ключ из apps.json → он сам (с ⬇️). Чистая (тест=бой)."""
    g = _GROUP_META.get(_OS_GROUP.get(str(os_key or ""), ""))
    if g:
        return f"{g['emoji']} {g['label']}"
    return f"⬇️ {os_key}" if os_key else "⬇️"


def store_group_for_os(app_id: str, os_key: str | None) -> dict | None:
    """Группа ссылок «Скачать» ИМЕННО под эту ОС (шаг 1 инструкции показывает
    кнопки только нужной платформы: Android → Google Play + APK). Нет ссылок у
    этой платформы → None (кнопок скачивания не будет). Чистая (тест=бой)."""
    want = _OS_GROUP.get(_normalize_os(os_key))
    if not want:
        return None
    for g in store_groups(app_id):
        if g.get("group") == want:
            return g
    return None
