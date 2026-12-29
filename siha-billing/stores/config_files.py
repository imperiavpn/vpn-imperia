# config_files.py — РЕДАКТИРОВАНИЕ КОНФИГ-ФАЙЛОВ ИЗ ПАНЕЛИ
#
# Разрешён только белый список файлов (EDITABLE). Перед сохранением:
#   • для .json — проверяем, что это валидный JSON (иначе не сохраняем);
#   • делаем резервную копию <файл>.bak;
#   • защита от выхода за пределы папки бэкенда.
#
# ВАЖНО: .env через веб-UI больше НЕ редактируется — это plain-text
# секреты (DB_PASS, SESSION_SECRET раньше жили там) + бизнес-логика в
# одном файле. Компрометация admin-сессии = запись произвольных
# переменных с рестартом сервисов. Секреты теперь в systemd-creds,
# бизнес-переменные — в business_settings.json (этот файл).
# .env остаётся только для инфры (DB_HOST, REDIS_HOST, LOG_LEVEL и т.п.)
# и редактируется руками через SSH при деплое инстанса.

import asyncio
import os
import json
import shutil

from core import utils

# refactor/project-structure: config_files.py в stores/, редактируемые
# файлы — в core/ и в корне репо. REPO_ROOT — корень репо; относительные
# пути к файлам явно перечислены в EDITABLE.
REPO_ROOT = os.path.realpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
)

# Белый список редактируемых файлов.
# `path` — путь относительно REPO_ROOT.
EDITABLE = {
    "business_settings.json": {
        "path": "business_settings.json",
        "label": "Бизнес-настройки (business_settings.json)",
        "kind": "json",
        "restart": False,
        "hint": "Бонусы, лимиты, комиссии, URL'ы. Подхватывается сразу "
                "через Redis pub/sub — все процессы (sihaweb/sihabot/"
                "sihaadmin/sihaworker@) перечитают значения без "
                "рестарта. Должен быть валидным JSON. Пример структуры "
                "— business_settings.json.example в корне репо.",
    },
    "routing.json": {
        "path": "core/routing.json",
        "label": "Маршрутизация (routing.json)",
        "kind": "json",
        "restart": False,
        "hint": "Подхватывается сразу. Должен быть валидным JSON.",
    },
    "routing_bypass.json": {
        "path": "core/routing_bypass.json",
        "label": "Маршрутизация ОБХОДА (routing_bypass.json)",
        "kind": "json",
        "restart": False,
        # Файла ещё нет → редактор открывается содержимым БОЕВОГО routing.json
        # (а не абстрактного .example): владелец правит ДЕЛЬТУ от своих правил —
        # напр. убирает `geosite:category-googleplay` из DirectSites — и сохраняет.
        "fallback": "routing.json",
        "hint": "Отдельный набор правил ТОЛЬКО для контейнеров ОБХОДА "
                "(АВТО-дубли / СВОБОДА / origin-CDN / «Тестирование»). Обычные "
                "контейнеры и пулы подключений остаются на routing.json. Зачем: "
                "правило нужно одним и не нужно другим — напр. "
                "`geosite:category-googleplay` в DirectSites у обычных (не "
                "заблокирован, незачем гнать через туннель), но НЕ у обхода (там "
                "всё через туннель). Структура — как у routing.json; редактор "
                "откроется КОПИЕЙ вашего routing.json, меняйте только нужные "
                "разделы (ProxySites/DirectSites/ProxyIp/DirectIp). "
                "⚠️ Чтобы файл заработал, в business_settings.json поставьте "
                "BYPASS_ROUTING_REF = \"bypass\" (пусто → обход идёт на общих "
                "правилах routing.json). Подхватывается сразу, без рестарта.",
    },
    "ru_direct.json": {
        "path": "core/ru_direct.json",
        "label": "РФ-direct для ПК-клиентов (ru_direct.json)",
        "kind": "json",
        "restart": False,
        "hint": "РФ-direct ЛИТЕРАЛЫ (DirectSites/DirectIp) ТОЛЬКО для desktop-"
                "vanilla (v2raytun Windows/macOS/Linux на sing-box, где geoip:ru/"
                "geosite НЕ работают). Дописываются поверх routing.json после "
                "вырезания гео; мобильным (android/ios) и форкам (HAPP/INCY) НЕ "
                "едет — у них geoip:ru. Матчеры: domain:/full:/regexp:/keyword:, "
                "IP — CIDR v4/v6. Гейт SUB_DESKTOP_RU_DIRECT (business_settings, "
                "деф. True). Подхватывается сразу. Если файла нет — откроется из "
                "ru_direct.json.example.",
    },
    "apps.json": {
        "path": "core/apps.json",
        "label": "Приложения и раскладка по ОС (apps.json)",
        "kind": "json",
        "restart": False,
        "hint": "Экран выбора приложения (бот + кабинет). "
                "store — ссылки скачивания по ОС (iOS/Android/Windows); пусто → "
                "кнопка «Скачать» скрыта. Порядок кнопок приложений = порядок "
                "элементов в os_layout по каждой ОС (переставь строки — "
                "поменяется порядок). badge — подпись под названием "
                "(«рекомендуемый»/«топ», можно очистить). Подхватывается сразу, "
                "без рестарта. Если файла ещё нет — редактор откроется "
                "предзаполненным из core/apps.json.example: заполни и сохрани.",
    },
    "howto.json": {
        "path": "core/howto.json",
        "label": "Инструкция в боте: карточки (howto.json)",
        "kind": "json",
        "restart": False,
        "hint": "Шаги мастера «📖 Инструкция» ПОСЛЕ выбора приложения. Обычно "
                "правится формой: Админка → Бот → «Инструкция» (там же "
                "загружается картинка/видео карточки). Ключ набора: «*» (всем), "
                "«iOS» (любое приложение на iOS), «incy» (INCY везде), "
                "«iOS/incy» (точная пара) — частное важнее общего. Набора нет → "
                "три шага по умолчанию. Подхватывается сразу, без рестарта.",
    },
    "payment_methods.json": {
        "path": "core/payment_methods.json",
        "label": "Способы оплаты (payment_methods.json)",
        "kind": "json",
        "restart": False,
        "hint": "Способы оплаты, которые клиент выбирает в боте и ЛК, и КАКОЙ "
                "провайдер их принимает. Обычно правится через Админка → Платежи "
                "→ «Способы оплаты» (удобная форма); тут — raw JSON. id — свой "
                "короткий ключ; provider: platega | lava; code — код способа У "
                "ПРОВАЙДЕРА (Platega нумерует: 2=СБП, 11=карта, 13=крипта; LAVA "
                "называет словом: sbp/card/sber_pay/mir_pay/mir_card/lava_pay_in). "
                "enabled=false гасит способ, не теряя настройку. Порядок в списке "
                "= порядок кнопок. Пустой список → выбор способа не показываем "
                "(как раньше: способ выбирается на форме провайдера). "
                "Подхватывается сразу. Если файла нет — открывается из "
                "core/payment_methods.json.example.",
    },
    "landing.json": {
        "path": "landing.json",
        "label": "Контент главной страницы (landing.json)",
        "kind": "json",
        "restart": False,
        "hint": "Секции лендинга: hero, статистика, шаги, локации, российские "
                "сервисы, преимущества, FAQ. Каждая секция — visible (показать/"
                "скрыть) + карточки (порядок = порядок в массиве). Тарифы и "
                "приложения подтягиваются автоматически (из БД и apps.json) — "
                "здесь только их заголовки. Обычно правится через Админка → "
                "Лендинг (удобные формы); тут — raw JSON. Подхватывается сразу. "
                "Если файла нет — открывается из landing.json.example.",
    },
    "email_rules.json": {
        "path": "core/email_rules.json",
        "label": "Правила нормализации email (email_rules.json)",
        "kind": "json",
        "restart": True,
        "hint": "REG-049 антифрод. Правила кэшируются в RAM — применятся "
                "после restart sihaweb/sihabot/sihaadmin. Должен быть "
                "валидным JSON.",
    },
    "cdn_templates.json": {
        "path": "core/cdn_templates.json",
        "label": "Шаблоны обхода CDN (cdn_templates.json)",
        "kind": "json",
        "restart": False,
        "hint": "Пара-блоб механизма packet-up на CDN-фронт: {имя: {client_stream, "
                "node_stream}}. client_stream отдаётся клиенту ВЕРБАТИМ (подставляется "
                "только uuid/адрес/host/serverName/path per-exit) — так нода и клиент "
                "берутся из ОДНОЙ записи и не разъезжаются. Фронт выбирает шаблон по "
                "имени (карточка CDN-фронта → «шаблон»). Пусто → дефолты SUB_CDN_* + "
                "params. Подхватывается сразу. Если файла нет — открывается из "
                "cdn_templates.json.example.",
    },
    "container.json": {
        "path": "core/container.json",
        "label": "Скелет JSON-контейнера подписки (container.json)",
        "kind": "json",
        "restart": False,
        "hint": "ГЛОБАЛЬНЫЙ оверрайд скелета контейнера для ВСЕХ клиентов "
                "(INCY/HAPP/v2raytun) и всех контейнеров. Правятся ТОЛЬКО: "
                "inbounds.sniffing (enabled/destOverride — напр. убрать 'quic'/routeOnly), "
                "log (loglevel), policy (levels.0: bufferSize/connIdle/handshake/"
                "uplinkOnly/downlinkOnly). Остальное (outbounds — в Inbounds JSON; "
                "dns/routing — routing.json; observatory/balancer selector — авто из "
                "тегов нод; remarks — имя сервера) НЕ трогается (защищён whitelist'ом). "
                "Deep-merge поверх дефолтов; пер-пул можно переопределить в карточке "
                "пула. Требует флаг SUB_CONTAINER_OVERRIDE_ENABLED. Подхватывается сразу. "
                "Если файла нет — открывается из container.json.example.",
    },
}


def _safe_path(name):
    if name not in EDITABLE:
        raise ValueError("Файл не разрешён для редактирования")
    rel = EDITABLE[name]["path"]
    path = os.path.realpath(os.path.join(REPO_ROOT, rel))
    # Защита от path traversal: разрешённый путь должен быть внутри REPO_ROOT.
    if os.path.commonpath([path, os.path.realpath(REPO_ROOT)]) != os.path.realpath(REPO_ROOT):
        raise ValueError("Недопустимый путь")
    return path


from stores import project_settings as _project


def list_files():
    out = []
    for name, meta in EDITABLE.items():
        path = os.path.join(REPO_ROOT, meta["path"])
        out.append({
            "name": name,
            "form": _project.FILES.get(name),
            "label": meta["label"],
            "kind": meta["kind"],
            "restart": meta["restart"],
            "hint": meta["hint"],
            "exists": os.path.exists(path),
        })
    return out


def read_file(name):
    path = _safe_path(name)
    if not os.path.exists(path):
        # Файла ещё нет (опциональные конфиги вроде apps.json/routing.json,
        # реальные лежат вне git). Показываем содержимое <файл>.example, чтобы
        # редактор открывался не пустым, а с готовой структурой — админ
        # заполняет и сохраняет. Читающий код игнорит лишние ключи (_comment).
        example = path + ".example"
        if os.path.exists(example):
            with open(example, encoding="utf-8") as f:
                return f.read()
        # Нет и .example → мета-ключ `fallback`: открыть содержимым ДРУГОГО
        # editable-файла (routing_bypass.json ← routing.json): владелец правит
        # дельту от своих боевых правил, а не пишет набор с нуля.
        fb = EDITABLE[name].get("fallback")
        if fb and fb != name and fb in EDITABLE:
            return read_file(fb)
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()


def save_file(name, content):
    if name in _project.FILES:
        raise ValueError("Этот раздел редактируется только в форме проекта.")
    path = _safe_path(name)
    meta = EDITABLE[name]

    # Валидация JSON перед записью — чтобы не сломать routing.json
    if meta["kind"] == "json":
        try:
            obj = json.loads(content)
            if name=="business_settings.json" and isinstance(obj,dict):
                if _project.RESERVED.intersection(obj):
                    raise ValueError("Связанные поля доступны только в настройках проекта.")
        except Exception as e:
            raise ValueError(f"Невалидный JSON: {e}") from e

    # Запись под МЕЖПРОЦЕССНЫМ flock'ом + АТОМАРНАЯ подмена.
    # Раньше здесь стоял `open(path, "w")`, который усекает файл до нуля СРАЗУ,
    # а содержимое появляется позже. В это окно параллельный читатель успевал
    # прочитать пустой/обрезанный файл — а `routing.json` читается на КАЖДОМ
    # cache-miss `/sub`: подписка собиралась с дефолтным роутингом и залипала в
    # Redis-кэше на TTL. Для `business_settings.json` это давало обнуление всех
    # бизнес-настроек. Теперь читатель видит либо старую, либо новую ПОЛНУЮ
    # версию, а два одновременных сохранения сериализуются flock'ом.
    with utils.exclusive_file_lock(path + ".lock"):
        # Бэкап — копированием и ДО подмены, чтобы целевой файл ни на миг не
        # исчезал из ФС (rename оставил бы окно «файла нет»).
        if os.path.exists(path):
            try:
                shutil.copy2(path, path + ".bak")
            except Exception:
                pass
        utils.atomic_write_text(path, content)

    return {"saved": True, "restart": meta["restart"]}


async def save_file_async(name, content):
    """`save_file` вне event loop. Использовать из async-кода вместо `save_file`."""
    return await asyncio.to_thread(save_file, name, content)


async def set_business_key(key, value):
    """Правка ОДНОГО ключа business_settings.json из ФОРМЫ админки.

    Чтобы удобные формы («Способы оплаты» и т.п.) не заставляли владельца
    лезть в raw-редактор Файлов за одним флагом. Переиспользует штатные
    read_file/save_file_and_invalidate (бэкап + атомарная запись + Redis
    hot-reload), поэтому отдельной механики хранения не появляется.
    value=None удаляет ключ.

    Read-modify-write без общего lock'а: это редкое админ-действие (а flock
    внутри save_file нельзя обернуть снаружи — повис бы на том же файле).
    """
    content = read_file("business_settings.json")
    try:
        data = json.loads(content) if content.strip() else {}
    except Exception as e:
        raise ValueError(f"business_settings.json битый, правка ключа отменена: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("business_settings.json должен быть JSON-объектом")
    if value is None:
        data.pop(key, None)
    else:
        data[key] = value
    return await save_file_and_invalidate(
        "business_settings.json", json.dumps(data, ensure_ascii=False, indent=2) + "\n")


async def save_file_and_invalidate(name, content):
    """Обёртка над save_file + hot-reload триггер для business_settings.json.

    После записи файла публикует Redis-invalidate в соответствующий канал
    (сейчас — только business_settings.invalidate). Другие файлы
    (routing.json, email_rules.json) остаются как раньше: routing.json
    подхватывается сразу web-хендлером при чтении, email_rules.json
    требует рестарта.

    Использовать вместо save_file в async-эндпоинтах админки, где
    доступен await."""
    # Блокирующая часть (flock + copy2 + fsync×2) уходит в отдельный ПОТОК:
    # это системные вызовы, и в async-хендлере админки они вставали бы в event
    # loop — ровно тот антипаттерн, который зафиксирован в аудите (L8). Под
    # flock'ом вызов может ещё и ждать конкурентное сохранение.
    result = await save_file_async(name, content)
    if name == "business_settings.json":
        try:
            from core import business_settings
            await business_settings.invalidate_global()
            result["hot_reload"] = True
        except Exception as e:
            # Не мешаем сохранению — файл записан, но hot-reload не долетел.
            # Все процессы всё равно подхватят на следующем рестарте.
            import logging
            logging.getLogger("config_files").warning(
                "business_settings.invalidate_global fail: %s (файл записан, "
                "процессы подхватят при рестарте)", e,
            )
    # ⚠️ Правка конфиг-файла, влияющего на РЕНДЕР /sub (routing.json, cdn_templates.json,
    # ru_direct.json, container.json + sub-флаги в business_settings), ОБЯЗАНА сбросить
    # кэш подписок. Иначе при длинном SUB_CACHE_TTL_SEC (деф. 3600с) клиенты получают
    # СТАРЫЙ конфиг до истечения TTL — до ЧАСА, и анти-ТСПУ правка (CDN-шаблон/роутинг/
    # ru_direct) не долетает → «конфиг не работает». До длинного TTL (60с) это
    # само-лечилось за минуту и было незаметно. МЯГКИЙ флаш (mark_all_stale → serve-stale,
    # БЕЗ thundering herd и без простоя: держим last-good, устройства пересобираются по
    # одному на рефреше): правка КОНФИГА, не статуса. Делаем на ЛЮБОЙ editable-файл —
    # редкое админ-действие, дешевле перестраховаться, чем забыть новый sub-влияющий файл
    # (landing/email не влияют на /sub, лишний soft-флаш безвреден). fail-soft: сбой
    # флаша НЕ мешает сохранению (клиенты подхватят по TTL).
    try:
        from stores import sub_cache
        result["sub_cache_staled"] = await sub_cache.mark_all_stale_response()
    except Exception as e:
        import logging
        logging.getLogger("config_files").warning(
            "mark_all_stale_response fail после save %s: %s "
            "(файл записан; клиенты подхватят по истечении TTL)", name, e,
        )
    return result
