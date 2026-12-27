# bot — Telegram-бот

aiogram 3.x + FSM. Общается с юзером, показывает балансы, ссылки на
подписку, промокоды, платежи. Работает в сервисе `sihabot`.

| Файл             | Ответственность                                                              |
|------------------|-------------------------------------------------------------------------------|
| `bot.py`         | Хендлеры, меню, FSM, точка входа. Запускается как `python -m bot.bot`         |
| `bot_content.py` | Тексты сообщений, лейауты клавиатур, эмодзи, i18n-строки                      |
| `tg_session.py`  | Сессия aiogram через прокси-НОДУ из пула (`stores/proxy_pool`) + сторож: `getMe` раз в `BOT_PROXY_WATCH_SEC`, две неудачи подряд → нода помечается плохой и `bot.session` подменяется на живую БЕЗ рестарта юнита. Раньше `PROXY_URL` был один: нода отвалилась → бот молча переставал получать апдейты. Используют оба бота |
| `support_bot.py` | **Бот поддержки** (сервис `sihasupport`, отдельный токен `SUPPORT_BOT_TOKEN`): клиент в ЛС ↔ топики форума владельца. Оркестрация Telegram; чистая логика — `stores/support_store.py`. **Фаза 2 (веб-livechat):** фоновая подписка на Redis `support.to_forum` (постит сообщения из веб-виджета в топики, лениво создаёт топик) + ответ владельца веб-треду публикуется в `support.web_reply:<thread>` (SSE в браузере) и пишется в `support_messages`; гейт `SUPPORT_WEB_ENABLED`. **Фаза 3 (операторы, гейт `SUPPORT_OPERATORS_ENABLED`):** онбординг (`/op_add`/`/register`), обращение=сессия, ступенчатая раздача «Принять #N» + атомарный claim, топик сессии в группе оператора (редакт-шапка без контактов, реплей только текущей сессии), релей оператор↔клиент + зеркало в форум владельца, кнопка «Закрыть»/`/close` + фон-sweep (авто-закрытие 12ч, очередь, ретеншн архива). **Вложения (скриншоты/файлы/видео):** `_send_media` (send_photo/send_video/send_document по file_id — без скачивания) во всех TG-путях; экстракт — чистая `support_store.media_of`. **Веб-аплоад** (`_handle_web_upload`): читает байты из Redis (base64), `_send_media_bytes` (BufferedInputFile) постит в форум, `_file_id_of_sent` берёт file_id → `set_message_file` → маршрутизация оператору; показ в браузере — через прокси `sihaweb` `/api/support/file`. Фазы 1-3 эпика «Поддержка» (`python -m bot.support_bot`) |

## Бот v2 (гейт `BOT_V2_USERS`, дек-2026)

Новый вид бота раскатывается по списку id (чистая `core.utils.rollout_on`,
`_bot_v2`): оферта с «Принимаю/Не принимаю» ДО создания аккаунта, пополнение без
мусора в переписке (старое сообщение удаляется, сумма и промпт — тоже; ОДНА
кнопка выхода «Главное меню (❌ отменить оплату)»; срок ссылки показан конкретным
временем; по истечении экран меняется и кнопка становится обычной «Главное меню»),
баннер приветствия (`BOT_WELCOME_BANNER`, пусто → `/api/brand/bot-banner.mp4`) и
нижняя клавиатура из одной кнопки «Главное меню» (`BOT_MENU_HOME_ONLY`). Чистые
правила — `bot_content.legal_urls/banner_url/banner_kind/home_only_rows/
pay_expire_line/pay_button_label` и `payments.pay_expire_seconds`; тесты —
`tests/test_bot_v2.py`. Детали — CLAUDE.md → «Бот v2».

## Меню и навигация

- **Главное меню — инлайновое** (`act_main_menu` → `inline_menu_kb("main")`):
  видно в web/desktop Telegram и правится «как страница». Reply-клавиатура
  остаётся выставленной прочими сообщениями (на мобильных — снизу).
- **Левая кнопка у поля ввода — web-app «🌐 Сайт» → Main Mini App (inline).**
  URL — прямой `{CABINET_BASE_URL}/tgapp` (`_mini_app_url`), тот же
  зарегистрированный Main App, что кнопка «Open»; авторизация через initData
  (`GET /tgapp` + `POST /api/auth/tgwebapp`), персональный entry-token не нужен →
  URL статичный. **Важно:** `MenuButtonWebApp` с прямым web-app URL, а НЕ с
  `t.me/<bot>?startapp` — t.me-deep-link из меню-кнопки не запускается (мёртвый
  тап на Telegram Web/десктопе). Ставится **персонально на чат**
  (`_set_site_menu_button` при регистрации `_register_new_tg_user` и в
  `act_cabinet`) ПОВЕРХ глобального дефолта. **Глобальный дефолт
  (`_setup_bot_menu`) — `MenuButtonCommands`, и это не только фолбэк:** на
  Telegram Desktop кнопка быстрых команд «⌘» показывается только когда глоб.
  дефолт = Commands. Поэтому у зарегавшегося юзера уживаются слева «Сайт» (per-
  chat), справа ⌘ (из глоб. Commands), снаружи «Open» (Main App). Дефолт
  web-app'ом убивал бы ⌘ на десктопе (регресс c2c1958, откатан). Команды всегда
  и через набор «/» (`set_my_commands`). Десктоп: чтобы Telegram-webview открывал
  ЛК, `core/security_headers.py` разрешает `frame-ancestors 'self'
  <Telegram-origins>` (`config.TG_WEBAPP_FRAME_ANCESTORS`) и не шлёт
  `X-Frame-Options: DENY`.
- **Кнопка «Open» снаружи (список чатов + профиль бота) — Telegram Main Mini
  App.** Включается юзером в BotFather (Bot Settings → Configure Mini App →
  Enable + URL `{CABINET_BASE_URL}/tgapp`), URL статический — в коде бота не
  ставится. Открывает **авторизованный** ЛК: `api/web.py` `GET /tgapp` читает
  подписанный `initData` из webview и обменивает его на сессию через
  `POST /api/auth/tgwebapp` (`core.auth.validate_tg_webapp_init_data` — подпись
  бота, флаг свежести `TG_WEBAPP_INITDATA_TTL_SEC`). Незарегистрированный юзер →
  лендинг. И «Open», и «Сайт» ведут на один и тот же `/tgapp` (initData);
  отличие только в размещении: «Open» — снаружи (глобальная, из BotFather),
  «Сайт» — персональная per-chat меню-кнопка поверх дефолта `MenuButtonCommands`.
- **Онбординг `/start` — без лишних кликов (сент 2026).** `/start` СРАЗУ создаёт
  ЛК (`_register_new_tg_user`); экран выбора «Создать / Привязать» убран. Привязка
  существующего email-кабинета: deep-link `start=link_<token>` из ЛК, скрытая
  `/attach <token>` (`cmd_attach`, нет в `_base_commands`), слияние 2 ЛК —
  `users_store.attach_tg_via_token`. После welcome (с инлайн-бонусом) шлётся ОДНО
  не-inline сообщение-подсказка `🌐 Сайт — кабинет · ⌘ меню` с `menu_kb` — оно
  переустанавливает reply-клавиатуру (Telegram прячет её после inline-сообщений)
  → закрепляет нижнюю панель и активирует кнопку ⌘; текст в одну строку на
  телефоне, порядок как в боте (слева «Сайт», справа «меню»).
- **Edit-in-place** — `_EditProxy` оборачивает `callback.message` так, что
  первый `.answer()` инлайн-хендлера редактирует текущее сообщение, а не шлёт
  новое. Подключён в `cb_inline_cmd` и `cb_nav_home`; `_NO_EDIT_ACTIONS`
  (только `cabinet` — шлёт 2 сообщения) шлёт новое. `act_*` при этом не меняются.
  «🎁 Получить бонус» (`bonus_subscribe`) теперь тоже edit-in-place: клик правит
  welcome-сообщение на «🎉 Бонус начислён», reply-keyboard follow-up
  (`«🏠 Главное меню»`) шлётся только для команды `/bonus` (когда `message` не
  `_EditProxy`), а не при клике кнопки. Welcome нового юзера
  (`_register_new_tg_user`) — инлайн-сообщение (бонус-оффер) + одно сообщение-
  подсказка с reply-клавиатурой (см. «Онбординг `/start`» выше); лишний
  «👇»-носитель без пользы не шлём.
- **Пагинация** — переиспользуемая `_pagination_row(prefix, page, total_pages)`
  (◀ | N/total | ▶; индикатор шлёт `noop`). Устройства:
  `_render_devices_list(user_id, page)` по `_DEV_PAGE_SIZE=5`. История баланса:
  `_render_history(user_id, page)` по `_HIST_PAGE_SIZE=10` (SQL LIMIT/OFFSET).
  Кнопки главного меню: `_paginate_menu_kb(kb, page)` по `_MENU_PAGE_SIZE=5`
  (>5 кнопок → 5 + навигация `menu:page:<n>`).
- **TG ID** строкой под заголовком меню, замазан Telegram-спойлером
  (`<tg-spoiler>` → виден по тапу). Вставляется в коде `_ensure_id_line`
  (в `act_main_menu`); в шаблоне `bot_messages` ID нет.
- **Добавление устройства — edit-in-place, минимум сообщений.** «Добавить
  устройство» (`dev:add` / `cmd:add_device`) → экран `device_add_choose` с 2
  кнопками: «➕ Добавить» (`dev:addquick`, без имени) и «✏️ Задать имя»
  (`dev:addname`). Промпт имени, ОС, тариф, «создаю», выбор приложения — всё
  правит одно и то же сообщение (`_edit_or_answer`, `_os_picker_kb`).
  `dev:addname` кладёт id flow-сообщения в FSM; `fsm_add_name` удаляет введённое
  юзером имя (`message.delete`, в приватном чате можно) и правит flow-сообщение
  на выбор ОС. Новые сообщения — только пополнение баланса, инвайт и уведомления.
- **Экран выбора приложения** (вместо мгновенного QR при добавлении и по кнопке
  «🔗 Получить ссылку и QR-код»): `_app_picker_kb(os, device_id)` строит кнопки из
  `core.app_registry.os_layout(os)` (набор/бейджи пофайлово по ОС) →
  `appsel:{app}:{device_id}`. `cb_app_select` рисует per-app экран **текстом**
  (`_render_app_screen` → `core.app_links.build_app_link_cached`: 🔒 + `<code>`
  ссылка + «Добавить»/«Скачать»-бридж + «📷 Показать QR» + «Назад») — edit-in-place,
  без авто-фото. QR-фото шлётся отдельным сообщением только по кнопке
  «📷 Показать QR» (`cb_app_qr`, `appqr:{app}:{device_id}` — единственное фото,
  с кнопкой 🏠). `appback:{device_id}` → назад к выбору (тоже edit). «Обновить
  ключ» (`cb_dev_upkey`) после ротации UUID тоже открывает picker для нового
  device_id (не открытый QR). Ссылка кэшируется по (device_id, app_id).
  Мастер-флаг `config.APP_PICKER_ENABLED` (False → старый одиночный QR).
  Тексты — `device_add_choose`, `device_pick_app`, `device_app_caption`.
- **Edit-in-place и для admin-inline-кнопок.** `[[…|cmd:action]]` из админки
  правят сообщение на месте, включая `topup` и `add_device` (у них теперь
  кнопка «🏠/Отмена», чтобы не застрять). Новое сообщение шлют только
  `_NO_EDIT_ACTIONS` (`cabinet`, `bonus_subscribe`) и квитанции (ссылка
  оплаты, QR).

## Импорты

`bot.*` → `core.*`, `stores.*`. Никогда не импортирует `api.*` / `workers.*`.

Уведомления юзерам через бот-токен, но **не** из хендлеров, а из
`stores/notifications.py` — общая точка, чтобы веб и воркеры могли слать
пуши без циклического импорта самого бота.
