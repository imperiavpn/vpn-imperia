# frontend — HTML/JS/CSS

Статические шаблоны админ-панели. Раньше жили как многострочные
константы в `admin_panel.py` (`DASHBOARD_HTML`, `LOGIN_HTML`, …) — вынесены
в отдельные файлы, читаются один раз при импорте модуля.

| Файл                        | Где рендерится                                    |
|-----------------------------|---------------------------------------------------|
| `admin_dashboard.html`      | GET `/admin` — основная админ-панель               |
| `admin_login.html`          | GET `/admin/login` — форма входа                   |
| `admin_verify_code.html`    | GET `/admin/verify-code` — второй фактор из письма |
| `admin_no_password.html`    | GET `/admin/login` при отсутствующем `ADMIN_PASSWORD_HASH` |

## Как встроено в Python

```python
# api/admin/_common.py  (api/admin_panel.py теперь 13-строчный re-export этого модуля)
_FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"

def _load(name: str) -> str:
    return (_FRONTEND_DIR / name).read_text(encoding="utf-8")

# DASHBOARD_HTML собирается через _load_dashboard() — он подставляет cache-busting
# ?v=<version> на ссылки статики (static/*.js|css), чтобы браузер не держал старый JS.
DASHBOARD_HTML = _load_dashboard()
```

`_load`/`_load_dashboard` вызывается один раз на модуль (при импорте) — эквивалентно
константе. Изменения в HTML требуют перезапуска `sihaadmin` (а статику `static/*` браузер
подхватит по новому `?v=` без правок кэша).

## Статика и ассеты

Помимо HTML-шаблонов тут лежат: `static/*.js` (напр. `admin_dashboard.js` — вся логика
админки) и `static/*.css` — отдаются как статические файлы (см. `_FRONTEND_DIR/"static"` в
`_common.py`), правятся напрямую, cache-busting — по `?v=` из `_load_dashboard()`.

`files/brand/` — бренд сайта (лого-слои `logo-*.webp`, основа широкой раскладки `logo-wide-main.webp`,
дорожки `logo-wire-*.webp` для варианта «втягивание» (`logo-wire-d-wide`/`logo-bl-wide` — цепь d,
дорисованная до SECURE, для широкой раскладки; `logo-bl-ext` — её продолжение для шапок), щит SV
`sv-shield.webp`, фавиконы, `logo-256.png`): картинки владельца с прозрачным фоном, отдаёт **sihaweb** по
`/api/brand/<имя>` (белый список и разметка — `core/brand.py`). Заменить картинку = положить
файл с тем же именем (хеш в `?v=` сменится сам) + рестарт sihaweb. Слои шапки (`brand.HEADER_LAYERS`)
держи в разрешении ≥ ширины лого в шапке × DPR 3 (сейчас 486×346 = ×2 от исходника), иначе мылятся. `files/landing/` —
картинки карточек лендинга, загружаются из админки (`/media/landing/<имя>`); `files/pay/` — картинки
кнопок способов оплаты; `files/bot/` — картинка/видео ЭКРАНОВ БОТА (Админка → Бот → «Картинки экранов»,
разрешён mp4 до 8 МБ, раздаётся `/media/bot/<имя>`, карта экранов — `BOT_SCREEN_MEDIA`). Все три раздела
грузит ОДИН эндпоинт `POST /admin/api/landing/upload` с параметром `kind` (`utils.media_kind` /
`utils.media_upload_spec`) — второго загрузчика не заводим.

## Правки

Правь HTML напрямую в этих файлах. Все стили — Tailwind через CDN
(`cdn.tailwindcss.com`). Иконки — Font Awesome через CDN. Никакой
сборки/бандлера нет.

Если понадобится вынести шаблон с f-string-подстановками — придётся
переехать на Jinja2. Сейчас никаких подстановок нет, только чистый
статический HTML.
