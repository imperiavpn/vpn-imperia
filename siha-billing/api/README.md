# api — FastAPI

Публичный веб (кабинет + `/sub`) и админ-панель. Два приложения
(`sihaweb` порт 8000, `sihaadmin` порт 8001), общие компоненты — здесь.

| Файл              | Ответственность                                                                                    |
|-------------------|---------------------------------------------------------------------------------------------------|
| `web.py`          | Публичный кабинет: `/sub/{device_id}` (plain base64 **или** JSON-конфиг при `sub_format='json'`; HWID-замок по `x-hwid`; fire-and-forget телеметрия; `hide-url:1` для UA=incy), `/geo/{name}` (geoip/geosite `.dat`), экран выбора приложения — бридж `GET /app/{app}/{device_id}` (302 на deep-link) + `GET /api/applink` (JSON для кабинета; `core.app_links`), `/cabinet/*`, `/api/payment/*`, магик-ссылки, регистрация. Telegram-вход в ЛК: `/auth/from_bot/{token}` (кнопка «Сайт», entry_token) и Main Mini App «Open» — `GET /tgapp` (лоадер) + `POST /api/auth/tgwebapp` (обмен подписанного `initData` на сессию, `core.auth.validate_tg_webapp_init_data`). **Реле TG для нод** (appaz-vpn bridge): `POST /api/node-notify` (urlencoded `token`/`bot_token`/`chat_id`/`text`/`parse_mode`) — bridge-нода в РФ без доступа к api.telegram.org шлёт TG через мастер, тот форвардит `get_external_client` (→ `PROXY_URL`). Гейт `APPAZ_NOTIFY_RELAY_ENABLED` (деф. False → 404); авторизация = существование `APPAZ_DEPLOY_DIR/<token>` (удалил → 403, revoke); рейт-лимит `APPAZ_NOTIFY_RATE_PER_HOUR` (Redis); валидация — `stores/node_notify`; CSRF-exempt (machine-to-machine) |
| `admin_app.py`    | FastAPI-приложение админки (uvicorn entrypoint), health-checks, `/admin/static` mount             |
| `admin_panel.py`  | Thin re-export пакета `api/admin/*` (см. ниже). Сохранён для обратной совместимости.              |
| `support_widget.py` | **Веб-livechat поддержки (Фаза 2):** `render()` — разметка виджета (плавающая кнопка + панель чата + инлайн CSS/JS), ЕДИНЫЙ источник для лендинга и ЛК. Гейт `SUPPORT_WEB_ENABLED` (off → `''`). Инлайн, т.к. `sihaweb` не монтирует StaticFiles. Эндпоинты виджета — в `web.py`: `POST /api/support/open` (аноним: имя+контакт+Turnstile+IP-лимит; залогиненный: по `user_id`), `POST /api/support/message`, `GET /api/support/history`, `GET /api/support/stream` (**SSE** поверх Redis `support.web_reply:<thread>`). Реле web→форум — Redis `support.to_forum` → `bot/support_bot.py` |

## Пакет `api/admin/`

Раньше `admin_panel.py` был моно-файлом на 3428 строк со всей админкой.
В P3 стадии `feature/tech-hygiene` распилен на sub-роутеры по логическим
группам:

| Модуль                    | Роутов | Содержание                                                           |
|---------------------------|--------|----------------------------------------------------------------------|
| `api/admin/_common.py`    | —      | Импорты, module-state, helpers, HTML-константы. `__all__` для `*`.  |
| `api/admin/auth.py`       | 7      | `/`, `/login`, `/verify-code`, `/logout`                             |
| `api/admin/users.py`      | 26     | `/api/user*` (в т.ч. `/api/user/{uid}/history` — пагинация в модалке), `/api/users*`, tariff_access, allowed_plans |
| `api/admin/servers.py`    | 47     | серверы (+`display_name`), inbounds, pools (↔серверы), plans (+`sub_format`/`price_tiers`), devices, domains (per-server), CDN-фронты, origin sub-proxy/серты |
| `api/admin/payments.py`   | 10     | payments, refund, promo                                              |
| `api/admin/dashboard.py`  | 21     | dashboard, traffic, events, audit, errors, system, config, xray_retry, телеметрия («Исследование логов») |
| `api/admin/content.py`    | 23     | site_content, bot messages/buttons, sub-settings, broadcast, notifications |
| `api/admin/debug_keys.py` | 6      | Debug-ключи: создать «ничейный» ключ под тариф (is_debug, провижен, без биллинга), список/удаление, app-link превью с тумблером крипто/обычная, пер-ключ debug-конфиг (`/api/debug/{plans,list,create,delete,applink,config}`) |

Каждый sub-модуль: `router = APIRouter(prefix="/admin", tags=["admin"])`
+ `from api.admin._common import *` (70 экспортов: `_is_authed`,
`_need_login_json`, `_admin_tier`, HTML, config-модули…).

`api/admin/__init__.py` собирает единый composite router через
`include_router` — тот подключается в `admin_app.py`. Обратная
совместимость: `from api.admin_panel import router` и
`from api.admin_panel import DASHBOARD_HTML/_is_authed/…` продолжают
работать.

## Импорты

`api.*` → `core.*`, `stores.*`, `panel.*`, `bot.bot_content` (только
тексты). Никогда не импортирует `bot.bot` или `workers.*`.

## HTML

Шаблоны админки вынесены в `frontend/admin_*.html` и загружаются один раз
при импорте `admin_panel.py` через хелпер `_load()`. Это чистые
статические HTML — можно редактировать без пересборки Python.

## Запуск

```
uvicorn api.web:app        --host 0.0.0.0 --port 8000
uvicorn api.admin_app:app  --host 127.0.0.1 --port 8001
```
