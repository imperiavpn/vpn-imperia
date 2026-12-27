# SihaVPN — handoff для нового чата (v2)

Скопируй этот файл целиком как первое сообщение нового чата (или приложи как контекст).

---

## Ленивая активация подписки (эпик окт-2026, под флагом)

**Списываем при ПЕРВОМ `/sub`, не при создании.** Гейт `DEFERRED_ACTIVATION_ENABLED`
(business_settings, hot, **дефолт False** — выкат под флагом; включить в админке после
проверки на debug-подписке). Колонка `devices.activated_at` (NULL=pending/не оплачена,
NOT NULL=активна; бэкофилл migrate проставил всем существующим `NOW()` → при OFF поведение
не меняется).

- **Создание** (`device_service.add_device`): без гейта баланса и без списания,
  `activated_at=NULL`, провижн на xray как обычно, в истории «Добавлена подписка» без
  цены. Платным `expires`/charge отложены; free — `expires` ставим при создании
  (free-клок от создания), но «Активирована» запишется при первом /sub.
- **Первый `/sub`** (`web._get_subscription_impl` на cache-miss → `device_service.activate_device`
  под advisory-lock + re-check): pro-rata остатка суток / сетка / 0(free) → `activated_at=NOW()`,
  «Активирована подписка» (на подписку **2 записи**). Не хватает → pending + пауза
  (`is_paused=TRUE`, xray не трогаем → /sub отдаёт lifeline); следующий /sub с деньгами
  активирует. Инвариант pending: `expires_at IS NULL` → платная, задан → бесплатная.
- **Биллинг/топап/бонус пропускают pending** (`AND d.activated_at IS NOT NULL`):
  `billing._BULK_BILLING_SQL`, `bypass_billing._SELECT`, `maybe_resume_subscription`,
  `billing._CONVERT_BONUS_SQL`, `workers/bonus_lifecycle._SELECT`,
  `device_service.resume_monthly_devices_on_topup`.
- **Возобновление паузы/стопа — тоже по `/sub`, НЕ на пополнении** (тот же флаг, фикс
  double-charge окт-2026). Приостановленная биллингом подписка (`is_paused` partial /
  глобальный `subscription_stopped`) с ✓автопродлением оживает при первом `/sub` после
  пополнения, а не мгновенно на топапе (иначе списывалось дважды: топап + `/sub`).
  - При флаге `users_store.maybe_resume_subscription` НЕ возобновляет/не списывает
    (топап, admin-правка баланса, удаление) — только `recalc_expires_at`; паузу снимает
    `/sub`. Флаг OFF → прежнее мгновенное возобновление пополнением.
  - Решение «пробудить» — чистая `activation.sub_wake_action` → `activate`/`resume`/`none`
    (тест=бой), хук в `web._get_subscription_impl` (cache-miss). Возобновление —
    `device_service.resume_device_on_sub` (advisory-lock + re-check): pro-rata суток /
    месяц по сетке через `_reactivate_paused_device_prorata`/`_monthly`, снятие паузы
    ЭТОЙ подписки, xray enable. Не хватает → остаётся на паузе (lifeline).
  - ⚠️ ✗автопродление НЕ оживляем по `/sub` (возврат — тумблером автопродления, он
    списывает сразу; отдельная кнопка «Возобновить» УБРАНА, окт-2026 — `show_resume_button`
    всегда False). Глобальный `subscription_stopped` конвертим в per-device паузу
    (прочие активные не-предоплаченные/не-бонус подписки юзера → `is_paused=TRUE`), иначе
    снятый стоп отдал бы их `/sub` бесплатно. Бонус/пробные и предоплаченные (expires в
    будущем, в т.ч. месячная, оплаченная до конца месяца) `/sub`-резюм НЕ списывает
    (`is_bonus`-гейт + `billing.drop_prepaid_on_resume`).
  - **sihabypass (05:00) тоже НЕ воскрешает приостановленную месячную** при флаге:
    `bypass.plan_monthly_actions(deferred=True)` даёт для `was_paused` action `'hold'`
    (no-op) — иначе ночной прогон списал бы месяц без реального /sub (и мимо правила).
    АКТИВНУЮ месячную при истечении продлевает как прежде (обычный авто-ренью
    используемой подписки). Флаг OFF → прежнее воскрешение пополнением/ночью.
  - **Перф-гейт:** `resume_device_on_sub` зовём с /sub только при balance>0 (paused-
    подписка с нулём иначе жгла бы lock_user+запросы на каждый /sub). Активацию не трогает.
- **Уведомления о подключении устройства** (`SUB_CONNECT_NOTIFY_ENABLED`, hot, дефолт True,
  fire-and-forget на /sub, дедуп `notification_log`): «✅ Подписка активирована» при активации
  (`notify_subscription_activated`) + «📱 В подписку добавлено новое устройство (N из M)» при
  новом HWID-слоте месячной N-HWID (`count>=2`, `notify_device_added`); первый слот (count=1)
  шлёт ТОЛЬКО при повторном добавлении (`already_active` — после «Обновить ключ»/сброса слотов),
  на свежей активации count=1 закрыт «активирована» (`hwid_connections.notify_on_slot`). Описание
  — `hwid_connections.device_desc(fp)` из HWID-заголовков.
  `_hwid_gate` → 3-й элемент `slot_event`. Требует `SUB_HWID_ENABLED`. Тексты — bot_messages
  (`sub_activated_tg`/`sub_device_added_tg`).
  - Уведомление об активации показывает **сумму списания** строкой «💳 Списано X₽» ПЕРЕД
    описанием приложения (только при `amount>0`; бесплатная/бонусная — без строки, чистая
    `notifications.activation_charge_line`) и счётчик слотов «Подключено 1 из N» (N =
    `devices.user_count`, прокидывается из `activate_device` return → `web.py` вызова).
    Тест `test_sub_activated_notify`.
- **Тексты** (бот+ЛК подтверждение): «активируется при первом подключении… спишется за
  остаток суток» вместо «спишется сейчас» (флаг через `/api/device/add_quote` → `q.deferred`);
  ЛК-подтверждение «устройство»→«подписка».
- **Часть 3** (уже созданные, не использованные): `scripts/report_unactivated_devices.py`
  (via `sihabackfill@`) — отчёт по `last_online_at IS NULL` для ручного возврата +
  `REPORT_APPLY=true` метит платные pending.
- Чистое — `stores/activation.py` (+`tests/test_activation.py`). **Known edges:** реф-CPA
  инвайтеру начисляется при создании (не активации); per-device UI-статус «ожидает
  активации» — полиш (пока pending показывается как обычная).

---

## Ссылки приложений/подписки + привязка аккаунта (эпик ноя-2026)

Три связанные фичи. Весь новый код — за флагами (прод по умолчанию = прежнее
поведение); детали в CLAUDE.md (профильные блоки).

**1. Единый источник ссылок приложений — `apps.json`.** `app_registry.store_groups(app_id)`
даёт ВЛОЖЕННЫЕ группы кнопок «Скачать»: `iOS / Mac`→App Store|dmg, `Android`→Google
Play|APK, `Windows`. Ключи `store` регистронезависимы (iOS/Mac/MacOS/dmg, Android/APK/…),
у группы с >1 ссылкой — подменю, с одной — прямая ссылка; кастомные ключи → своя кнопка.
Зовут ОДНУ функцию: бот (`_render_app_screen`/`cb_app_download`/`cb_app_download_group`;
URL кнопок бота фильтруются по http(s)/tg), ЛК (`/api/applink` → `groups`), `/connect`,
лендинг (карточка с `app_id` → ссылки отсюда, ручные `link_*` не нужны; `logo` — тоже из
apps.json). `app_registry._load()` кэширует разбор по mtime. Конвенция ключей —
`core/apps.json.example`. Скачивание больше НЕ привязано к ОС (fp по UA — ОС рудимент).

**2. Модалка привязки аккаунта в ЛК.** Залогиненному юзеру БЕЗ почты — bottom-sheet
«Запасной вход»: привязать почту (штатная форма `link-email`, переиспользование),
«Позже» (session), «Больше не показывать» (localStorage 30 дней — dismiss только на
фронте). В форму почты добавлен «— или — / Continue with Google» (GSI, когда почты нет).
Пункт меню ⋯ «Привязать Google» (когда Google не привязан). Бэкенд — существующий
`POST /api/auth/link_google`. Apple ID отложен (нужен Apple Developer: Services ID/Team
ID/Key ID/.p8) — по решению владельца пока НЕ делаем.

**2b. Привязать Google из Telegram Mini App → через системный браузер + One-Tap (ноя-2026).**
Внутри webview мини-аппа Google блокирует OAuth (`disallowed_useragent` → белый экран), поэтому
в мини-аппе пункт «Привязать Google» теперь НЕ прячется и НЕ показывает подсказку, а уводит в
СИСТЕМНЫЙ браузер залогиненным и сам поднимает там One-Tap. Поток: `_openGoogleInBrowser()`
(`gsi_setup_block`) → `GET /api/auth/browser_entry?then=linkgoogle` (авторизация текущей сессией-
кукой) выдаёт РАЗОВУЮ entry-ссылку `/auth/from_bot/{token}?then=linkgoogle` (мята через
`stores/entry_tokens.py` — тот же `entry_token`-механизм, что «Личный кабинет» из бота) →
открываем `Telegram.WebApp.openLink` (мобильный мини-апп → системный браузер; десктоп-iframe →
`web_app_open_link` postMessage; иначе `window.open`); Telegram WebApp SDK в мини-аппе
подгружается на лету. Намерение `then` несём QUERY-параметром (allowlist `entry_tokens.cabinet_dest`
→ `/cabinet?linkgoogle=1`), а НЕ #-якорем — резолвер `auth_from_bot` делает `location.replace('/cabinet')`
и фрагмент теряется. В браузере ЛК по `?linkgoogle=1` сам вызывает `google.accounts.id.prompt()`
(One-Tap, `data-use_fedcm_for_prompt`); не поднялся за 4с → fallback-кнопка в модалке. Привязка —
прежний `POST /api/auth/link_google` (только в браузере). `stores/entry_tokens.py` — единый источник
конвенции Redis-ключей (бот-писатель оставлен как есть, резолвер и новый веб-писатель — через модуль).
Тесты — `tests/test_entry_tokens.py` (чистые: allowlist/редирект/URL).

**2c. Привязка Google сохраняет почту + считается запасным входом (ноя-2026).** Раньше `link_google`
писал только `google_id`, поэтому после привязки: (а) приглашение «Привязать почту» не исчезало
(`has_email` оставался False), (б) привязанную Google-почту нигде не было видно. Теперь: новая
DISPLAY-ONLY колонка `users.google_email` (НЕ login-email, НЕ UNIQUE; миграция idempotent) — `link_google`
кладёт туда `claims.email` (email_verified уже проверен; `COALESCE(NULLIF($2,''),…)`, устойчив к
не-смигрированной БД через `except asyncpg.UndefinedColumnError`). **google_email — БЭКЕНД-ONLY, визуально
= ЕДИНАЯ «Почта»**: для юзера нет «почта» vs «гугл-почта» (разделение чисто для матчинга входа). Показываем
`email ∨ google_email` как обычную «Почта» БЕЗ метки «Google» (ЛК — вторая строка шапки ⋯-меню; админка —
altParts + поиск по `google_email`). **Отдельного пункта «Привязать Google» НЕТ** — Google живёт ВНУТРИ
формы «Привязать почту» (`google_in_form_block`); в меню — «Привязать почту» (`menu_link_email`).
`_gsi_available = not has_google`. Приглашение/`is_tg_only` при `google_id` не показываем (Google = запасной
вход). Вход через Google открывает СУЩЕСТВУЮЩИЙ аккаунт по почте без пароля (`create_or_get_google_user`
шаг 2). Сообщения Google-флоу — тост `gToast()` (`#g-toast`), не `alert()`. ⚠️ Деплой: миграция
(`google_email`) → `sihamigrate` + рестарт sihaweb.

**2d. Имперсонизация ЛК из админки (`ADMIN_IMPERSONATE_ENABLED`, hot, деф. False).** Админ входит
в ЛК юзера «глазами юзера» (просмотр + ПОЛНЫЙ доступ к действиям). Кнопка «войти в ЛК» в карточке
юзера (`admin_dashboard.js impersonateUser`) → пароль админа (`uiPrompt password`) →
`POST /admin/api/users/{uid}/impersonate` (`api/admin/users.py`): гейт флага + `security_utils.
admin_password_check_async` (bcrypt) + аудит (`user.impersonate`) → одноразовый Redis-токен `imp:<tok>`
(TTL 300с) → `{CABINET_BASE_URL}/impersonate/{tok}`. Админка открывает в **iframe-модалке**
(`openImpersonateModal`) + кнопка «в новой вкладке» (фолбэк). Cabinet-роут `web.admin_impersonate`
(тот же гейт) потребляет токен GETDEL → обычная сессия юзера (`create_session_cookie`, SameSite=None как
`auth_from_bot`) + НЕ-httponly маркер `siha_imp` → баннер «Режим администратора» в ЛК (`imp_banner`,
«Выйти» = `cabinetLogout`, снимает сессию+`siha_imp`). ⚠️ Админка (`api.admin_app`) и ЛК (`api.web`) —
РАЗНЫЕ origin: для iframe нужны `ADMIN_IMPERSONATE_FRAME_ORIGIN` (.env, origin админки) в CSP
`frame-ancestors` ЛК + `CABINET_BASE_URL` в `frame-src` (обе в `core/security_headers.py`); пусто →
iframe не поднимется, работает только «в новой вкладке». Деплой: `ADMIN_IMPERSONATE_ENABLED=true` +
`ADMIN_IMPERSONATE_FRAME_ORIGIN=<origin админки>` (.env) + рестарт sihaweb/sihaadmin. **Фикс ноя-2026**
(админка на `www.`, ЛК на голом домене → «сайт заблокирован»): эндпоинт заранее считает `frameable`
(`security_headers.origin_can_frame_cabinet`, те же правила, что CSP); нет → iframe не создаётся, модалка
пишет строку для .env; да → два одноразовых токена (`url` для iframe, `url_tab` для «новой вкладки»,
которая раньше вела на уже съеденный iframe токен). Тест — `tests/test_impersonate_frame.py`.

**3. «Умные» ссылки карточки подписки (`SUB_LINK_SMART_ENABLED`, hot, деф. False).** Набор
кнопок = `[сайт, бот, бот-поддержки]`, усечённый до числа слотов приложения (apps.json
`link_slots`): 1→сайт, 2→сайт+бот, 3→сайт+бот+поддержка. ЕДИНСТВЕННОЕ исключение:
1 слот + только TG (нет почты) → бот. Итого: v2raytun(1) TG→бот/иначе сайт; HAPP(2) всегда
сайт+бот; INCY(3) всегда сайт+бот+поддержка. «Сайт» = `CABINET_BASE_URL/?login=1` → лендинг
авто-открывает модалку входа (`LOGIN_AUTO_OPEN`→`openAuth('login')`), БЕЗ токенов. Чистая
логика — `stores/sub_buttons.py` (тест=бой); `web._build_sub_response` берёт has_tg/has_email
из кэш-записи `/sub` (кладутся на cache-miss хелпером `_user_auth_methods`, мемоизация на
запрос — на cache-hit в БД не ходим), слоты — `app_registry.link_slots` (UA→app через
`_KIND_TO_APP`). Пустой заголовок → кнопка скрыта. Приоритет над `SUB_LOGIN_LINK_ENABLED`.
⚠️ Раскатка: заполнить `link_slots` (incy=3, happ=2, v2raytun=1) в apps.json → включить флаг.

---

## Бот v2 — новый вид бота под гейтом (дек-2026)

**Зачем.** Владелец показал макет конструктора и попросил: оферта при старте,
чистая переписка при пополнении, баннер, короткое нижнее меню — но «пока не дошло
до клиентов, пока сам не протестирую на своём тестовом аккаунте». Поэтому ВСЁ под
одним гейтом раскатки + свой тумблер у каждой части.

**Гейт.** `BOT_V2_USERS` (hot, пусто = никому) через ЕДИНУЮ чистую
`core.utils.rollout_on(raw, *ids)` — ту же, что гейтит выбор способа оплаты
(`payments.method_picker_on` переведён на неё, второй копии нет). Матчит и
`user_id`, и `tg_id`. В боте — `_bot_v2()`.

**Что внутри.**
1. **Оферта до аккаунта** (`BOT_OFFER_ENABLED`, деф. True). `/start` у незнакомого
   tg_id: баннер + `offer_prompt` (ссылки `/terms` и `/privacy` — чистая
   `bot_content.legal_urls`) + «Принимаю»/«Не принимаю». Аккаунт создаётся ТОЛЬКО
   по «Принимаю» (`_register_new_tg_user` из `cb_offer_accept`); реферер едет в
   `callback_data`, отдельной колонки согласия нет намеренно. Боты уже отсекаются
   silent-drop'ом `from_user.is_bot` (REG-014).
2. **Экран пополнения.** Старое сообщение удаляется и шлётся новое (решение
   владельца: дешевле, чем правка с разными типами сообщений); удаляются и
   введённая сумма, и промпт «Введите сумму…» (`prompt_mid`/`prompt_chat` в FSM).
   Кнопки: «Оплатить» → ОДНА кнопка выхода «🏠 Главное меню (❌ отменить оплату)»
   (удалить + сразу главное меню; дек-2026 владелец убрал отдельную «Отменить
   оплату» — уход с экрана и есть отмена, подпись в `bot_content.pay_button_label`).
   Срок счёта: ОДНА `asyncio`-задача на платёж (`_expire_pay_message`), потолок
   `_PAY_EXPIRE_MAX`=500 на воркер, без поллинга; по истечении экран меняется на
   `pay_expired`, кнопка выхода становится обычной «🏠 Главное меню». Сколько
   ждать — чистая `payments.pay_expire_seconds` (понимает `"HH:MM:SS"` и секунды,
   кламп 60с…6ч, фолбэк `BOT_PAY_EXPIRE_MIN`=15 мин); те же секунды идут в ТЕКСТ —
   `bot_content.pay_expire_line(secs, now)` пишет «действует до 21:45 (~15 мин)»
   вместо прежнего «ограниченное время». Название провайдера клиенту не
   показываем (и в ЛК тоже): строка «Оплата — СБП/карта/ЕРИП/USDT через Platega»
   убрана, осталось «Зачисление автоматическое» — способы видны кнопками.
3. **Баннер** (`BOT_WELCOME_BANNER`): пусто → наш `/api/brand/bot-banner.mp4`
   (~275 КБ, зацикленный ролик 12 с 800×450). Третья редакция (дек-2026): первая
   была просто анимацией лого, вторая — сменой из 5 сцен, и обе владельцу не
   подошли («нет анимации, только слайдшоу»; плюс сцена «безлимитный трафик»
   обещала то, чего нет на обход-тарифах). Сейчас это ОДИН живой кадр:
   слева лого + подпись, сменяющаяся по кругу («высокая скорость» → «много
   стран» → «поддержка 24/7»), справа знак и линии к странам с непрерывным
   потоком, импульсы вокруг узлов, эквалайзер, плывущий свет. Собран из слоёв
   `core/brand.py` — отдельных картинок не рисовали; файл в
   `frontend/files/brand/`, тип в `brand.ASSETS`. ⚠️ Адрес несёт `?v=<хеш файла>`
   (`brand.asset_version` → `bot_content.banner_url(raw, base, version)`):
   Telegram кэширует по URL, и без версии бот слал СТАРЫЙ ролик из кэша даже
   после деплоя нового файла (дек-2026). ⚠️ Пересборка: период всех
   анимаций — 12 с или делитель (6/4/3/2), фазы вшивать в keyframes, а не в
   `animation-delay` (скриншотер кадров его перетирает) — иначе цикл со стыком.
   `off` → без баннера, иначе свой адрес. Чистые
   `bot_content.banner_url` + `banner_kind` (gif/mp4 → `send_animation`).
   ⚠️ **Баннер уходит ОДНИМ сообщением с текстом экрана** (дек-2026): владелец
   сравнил со другими ботами — «почему у меня видео отдельно, текст отдельно, а у
   них цельное сообщение?». Теперь `_send_banner(bot, chat_id, caption=text,
   reply_markup=kb)` шлёт медиа С ПОДПИСЬЮ и кнопками и возвращает True → второй
   `send_message` не зовётся; попутно «Принимаю» на оферте удаляет ВЕСЬ экран
   (раньше баннер оставался сиротой, т.к. удалялся только текст). Подпись к медиа
   у Telegram ограничена 1024 единицами UTF-16 (обычное сообщение — 4096), решает
   чистая `bot_content.banner_caption_fits` (эмодзи считаются за 2); не влезло /
   баннера нет / Telegram не принял медиа → фолбэк на прежние ДВА сообщения, текст
   экрана с кнопками доходит в любом случае. Тесты — `tests/test_bot_v2.py`
   (`banner_caption_fits` + боевые дефолты `offer_prompt`/`welcome` влезают).
4. **Нижнее меню** (`BOT_MENU_HOME_ONLY`, деф. True): одна кнопка «Главное меню» —
   чистая `bot_content.home_only_rows` берёт существующую кнопку `main_menu` из
   `bot_buttons`; нет такой — меню прежнее. ⚠️ Служебная подсказка
   «🌐 Кабинет · ⌘ меню» (ею ставилась нижняя reply-клавиатура) при v2 НЕ
   отправляется: иначе `/start` = два сообщения вместо одного (дек-2026,
   владелец считал их вместе с баннером — выходило три). Клавиатуру поставит
   любой следующий экран бота; вне v2 подсказка прежняя.
5. **Картинка/видео на экранах меню** (`BOT_SCREEN_MEDIA`, hot, JSON-карта
   «экран → адрес», деф. пусто): экран меню уходит ОДНИМ сообщением «медиа +
   подпись + инлайн-кнопки». По умолчанию на всех экранах наш бренд-баннер,
   карта нужна лишь для исключений: `{"balance":"off"}` — экран без медиа,
   `{"main_menu":"/media/pay/m.png"}` — своя картинка, `{"*":"off"}` —
   выключить всё без деплоя. Чистая `bot_content.screen_media_url`
   (ключ экрана > `*` > дефолт; битый JSON → дефолт), метод отправки —
   `banner_kind`, адрес с версией — `brand.asset_version` (Telegram кэширует
   медиа ПО URL). Имя экрана = имя action'а, прокидывается в
   `_EditProxy(screen=…)` из точек входа (кнопка нижнего меню, `cmd:<action>`,
   `nav:home`, `menu:page`, `/menu`).
   ⚠️ **Карта правится формой: Админка → Бот → «Картинки экранов»** (дек-2026).
   Список экранов — чистая `bot_content.screen_media_slots` (`ACTIONS` + экраны
   мастера инструкции), значения — `bot_content.normalize_screen_media`
   (неизвестный экран / негодный адрес отвергаются и перечисляются в ответе;
   адрес проверяет та же `payments.method_icon`). Сохранение — штатный
   `config_files.set_business_key("BOT_SCREEN_MEDIA", …)`; пустая карта удаляет
   ключ. Эндпоинты `GET|POST /admin/api/bot/screen-media`, аудит
   `bot.screen_media`. Файл грузится тем же загрузчиком, что картинки лендинга
   и кнопок оплаты (`POST /admin/api/landing/upload`, `kind=bot`): типы и
   потолок — чистая `utils.media_upload_spec` (для `bot` разрешён mp4, лимит
   8 МБ, svg нет — Telegram его не показывает), отдача — `GET /media/{kind}/
   {name}` (тип — `utils.media_content_type`). ⚠️ nginx мастера: base64-тело
   ≈ ×1.37 от файла, при дефолтном `client_max_body_size 1m` ролик больше
   ~700 КБ отвалится 413 (форма пишет об этом прямым текстом) — поднять лимит
   для `/admin/api/landing/upload` либо грузить файлы поменьше.
   ⚠️ Навигация ВГЛУБЬ (подписки/баланс/история) работает поверх той же
   картинки через ОДИН патч `types.Message.edit_text`
   (`bot._msg_edit_text_media_aware`): у медиа-сообщения `editMessageText`
   отвечает «there is no text in the message to edit», а вызовов `edit_text`
   в боте ~380 — правило в одной точке. Текстовое сообщение → прежний путь
   байт-в-байт; та же картинка → правка подписи; другая → `editMessageMedia`
   (соответствие сообщение→URL держим в памяти процесса `_SCREEN_MEDIA_SEEN`,
   Telegram отдаёт `file_id`, а не URL). Текст длиннее 1024 UTF-16 (Правила,
   Политика, Соглашение, длинная история) → экран ТЕКСТОВЫЙ, медиа-сообщение
   снимается, чтобы не было дубля. Текстовое сообщение в медиа превратить
   нельзя → экран пересоздаётся: сперва новое медиа, `delete` прежнего —
   только после успеха.
6. **«📖 Инструкция» — пошаговый мастер подключения** (`act_instruction`,
   callbacks `hw:os` / `hw:a:<osIdx>` / `hw:s:<шаг>:<osIdx>:<app>`).
   Пять экранов: выбор устройства (ОС — ключи `os_layout` из `apps.json`,
   чистые `app_registry.os_keys`/`os_label`; в callback едет ИНДЕКС, т.к. ключ
   ОС может содержать пробелы) → выбор приложения (`os_layout(os)`) → шаг 1
   «Установите приложение» (кнопки магазинов ТОЛЬКО выбранной платформы —
   чистая `app_registry.store_group_for_os`: Android → Google Play + APK) →
   шаг 2 «Добавьте подписку» (на каждую подписку РЯД ИЗ ДВУХ кнопок:
   `copy_text` «📋 1/2 Тариф» — Telegram сам кладёт ссылку в буфер, и
   «➕ Добавить» — существующий бридж `/app/<app>/<device>` (302 → deep-link,
   импорт в приложение одним нажатием); своих модалок у Telegram нет, поэтому
   «копировать или добавить сразу» сделано рядом кнопок, а не под-экраном.
   ⚠️ В буфер уходит **ЗАШИФРОВАННАЯ под приложение** ссылка — та же, что на
   штатном экране подписки и в админке (`app_links.build_app_link_cached` по
   (device_id, app_id), общий кэш с ЛК), а не сырой URL /sub; нет deep-link
   (HAPP без crypt5-API) → ряд из одной кнопки и сырой URL в буфере (фолбэк
   билдера). Подпись — чистая `bot_content.sub_copy_label(with_add=True)`,
   занятые слоты ОДНИМ запросом `hwid_connections.used_slots_map`, адрес —
   ЕДИНЫЙ `device_service._sub_url` (edge-домен тарифа / role_sub-фронт),
   шифрование идёт ВНЕ соединения с БД (коннект пула не держим);
   подписок нет → `instruction_no_sub` + «➕ Добавить подписку») → шаг 3
   «Подключитесь» (поддержка + главное меню). Навигация — «⬅️ Назад / Далее ➡️»,
   не больше `_HOWTO_SUBS_MAX`=6 подписок на шаге 2. Картинка на КАЖДЫЙ шаг —
   карта `BOT_SCREEN_MEDIA` (имена экранов = имена текстовых ключей), экран
   уходит одним сообщением «медиа + подпись + кнопки» (`_EditProxy(screen=…)`).
   Тумблер — `BOT_INSTRUCTION_BUTTON` (hot, деф. True). ⚠️ Кнопки НЕТ в
   `bot_buttons`/`DEFAULT_BUTTONS` (сеялка `sihamigrate` показала бы её ВСЕМ
   юзерам, а идёт раздельное версионирование): ряд дописывает чистая
   `bot_content.with_instruction_rows`, вызываемая в `act_main_menu`
   (`_instruction_kb_rows`) под гейтом `_bot_v2` — на УЖЕ собранных рядах, т.к.
   меню может прийти из разметки `[[…|cmd:…]]` текста `main_menu` вместо
   `bot_buttons`. Миграция для появления кнопки НЕ нужна; тексты — в админке.

   ⚠️ **Шаги мастера РЕДАКТИРУЕМЫЕ (дек-2026): Админка → Бот → «Инструкция»**,
   файл `core/howto.json` (в git только `.example`, реальный gitignored,
   правится и в Файлах). Карточки — НАБОРОМ на связку: `<ОС>/<app>` →
   `<app>` → `<ОС>` → `*` (частное важнее общего, чистая
   `bot_content.howto_set_key`); набора нет → `DEFAULT_HOWTO_STEPS` = прежние
   три шага байт-в-байт. Зачем: «INCY на iPhone» ≠ «INCY на Android» (там
   App Store и смена региона, тут APK). Карточка: `text` (или `text_key` из
   `bot_messages`), `media` (своя картинка/видео; пусто → `BOT_SCREEN_MEDIA` по
   `howto_screen_name`, `off` → без медиа), `blocks` (ГОТОВЫЕ ряды кнопок:
   `stores`/`subs`/`support` — бот собирает их прежним кодом), `buttons`
   (свои ссылки, только http/https/tg — чужая схема роняет весь экран).
   Навигация считается по ДЛИНЕ набора, формат callback прежний
   (`hw:s:<шаг>:<osIdx>:<app>`), шаг больше не ограничен 1..3; на карточке с
   `subs` без подписок по-прежнему `instruction_no_sub`. Эндпоинты
   `GET|POST /admin/api/bot/howto`, аудит `bot.howto`, запись —
   `config_files.save_file_async` (кэш /sub не трогаем). Чистые —
   `howto_steps`/`howto_card`/`normalize_howto`/`howto_set_options`/
   `howto_button_url` + загрузчик `load_howto` (mtime-кэш), тесты —
   `tests/test_bot_v2.py`.

   ⚠️ **Дополнение (дек-2026): настраиваемый ПЕРВЫЙ экран + без «➕ Добавить».**
   Кнопки устройств задаются там же (`devices`: `{key, title, os}`): `title` —
   подпись со своим эмодзи (📱 Андроид, 🍎 iOS, 💻 macOS, 🖥 Windows, 🐧 Linux
   — `DEFAULT_OS_EMOJI`/`os_button_label`), `os` — чьи приложения и магазины
   показывать (ключ `os_layout` из apps.json), `key` — имя набора карточек.
   Две кнопки с одним `os`, но разными `key` = «iOS и macOS отдельно, приложения
   общие, шаги разные»; списка нет → платформы apps.json, как было. Резолв набора
   стал `<кнопка>/<app>` → `<кнопка>` → `<ОС>/<app>` → `<app>` → `<ОС>` → `*`.
   Блок `subs_copy` (только копирование зашифрованной ссылки) — ДЕФОЛТ шага 2;
   `subs` (копирование + «➕ Добавить») доступен галочкой в форме. Чистые —
   `howto_devices`/`os_button_label`/`normalize_howto_devices` (тест=бой).
   ⚠️ **Набор ссылок «Скачать» — тоже у кнопки** (`stores`, дек-2026): список
   подписей/ключей в нужном порядке («App Store», «dmg», «Google Play», «APK»,
   «Windows» или свой ключ apps.json). Пусто → платформенная группа, как было.
   Так iPhone показывает только App Store, а Mac — App Store и dmg; будущее
   тестовое приложение добавляется строкой в apps.json и выбирается здесь же.
   Чистые — `app_registry.store_options` + `bot_content.howto_store_options`
   (тест=бой). Подписи вариантов сокращены до «APK» и «dmg» (видны и в ЛК,
   на лендинге и в `/connect` — они из одного реестра).

7. **Добавление подписки: сперва предлагаем существующую**
   (`BOT_ADD_SUGGEST_EXISTING`, hot, деф. True; `_maybe_suggest_existing` в
   `_offer_app_pick`). Среди подписок юзера на ТОМ ЖЕ тарифе ищем, куда
   подключиться без второй оплаты: свободное место (чистая
   `hwid_connections.pick_slot_candidate` — максимум свободных, приостановленные
   пропускаем, `used==0` учитываем: «подписка есть и не подключена») → кнопка
   ведёт в штатный экран подписки (`cb_dev_qr`); мест нет и тариф месячный с
   сеткой → «Докупить место» в существующий экран смены числа пользователей
   (`cb_dev_users` → `change_user_count`), доплата — чистая
   `bypass.next_tier_upsell` (разница тиров), рядом цена отдельной подписки.
   «➕ Всё равно новую подписку» (`dev_sug:new`) продолжает обычный флоу — выбор
   клиента не блокируем. Данные — `device_service.list_user_devices` + ОДИН
   `hwid_connections.used_slots_map` (своего SQL/таблиц/экранов не заводили;
   `dev_sug:slot|tier` лишь сбрасывают FSM и делегируют существующим
   обработчикам). Только БОТ — в ЛК нет гейта `_bot_v2`.

**Тексты** (`bot_messages`, правятся в админке): `offer_prompt`, `offer_declined`,
`pay_expired`, `instruction`, `instruction_app`, `instruction_step1..3`,
`instruction_no_sub` (плейсхолдер `{app}`), `add_suggest_slot`/`add_suggest_tier`
(предложение существующей подписки; прежние дефолты двух первых экранов
перезаписывает ОДНОРАЗОВЫЙ апгрейд в `sihamigrate` — только если владелец их не
правил). **Тесты** —
`tests/test_bot_v2.py`. **Раскатка:** `BOT_V2_USERS=<свой id>` → проверить на
тестовом аккаунте → `all`.

⚠️ **Раздельное версионирование (правило владельца, дек-2026):** всё сделанное в
боте после коммита `7b74208` обязано быть за `_bot_v2` — обычный юзер видит
прежний бот байт-в-байт (в т.ч. экран оплаты без строки срока и без кнопки
выхода, меню без «Инструкции», приветствие без баннера). Для всех идут только
правила комплаенса (имя платёжного провайдера клиенту не показываем). Гейт
снимается ТОЛЬКО по явной команде владельца.

## Бренд сайта: щит SV + анимированный лого (ноя-2026)

Картинки владельца как есть (снят фон → прозрачные, ничего не перерисовано), модуль
`siha-billing/core/brand.py`, ассеты `siha-billing/frontend/files/brand/`:
- **Знак — щит SV** (`sv-shield.webp`): исходный щит владельца задумывался как «SVS», но
  вторая (большая) S была сломана — её нижний конец въезжал в рамку подтёком. Владельцу
  показаны 2 починки (SV — без большой S, SVS — конец S срезан вдоль рамки с зазором; рамка
  восстановлена зеркалом правой стороны щита), выбран **SV**. Буквы SV затем **опущены в центр
  щита** (выбор владельца из 3 вариантов: зазор сверху = зазору снизу по оси; монограмма −3%,
  иначе руки V ложились на сужающуюся книзу рамку). Он же — фавикон: `favicon-32.png`
  (в `<link>` всех страниц сайта/ЛК/лоадера Mini App), `apple-touch-icon.png` (180, фон
  #111827), `favicon.ico` (16/32/48; корневой `/favicon.ico` — заодно фавикон админки),
  `favicon-64.png` (иконка браузерных пушей ЛК), `logo-256.png` (`/logo.png`, JSON-LD
  `Organization.logo`). `/favicon.svg` оставлен для совместимости. Иконки на сайте — телефон-
  макет главной (84px) и модалка входа (38px).
- **Лого «SIHA VPN SECURE»** — слои WebP одного кадра, анимация ~2.7 с, цикл **30 с**
  (`brand.PERIOD_SEC`), первый прогон через 1 с; `prefers-reduced-motion` → статика.
  - **«diverge»** (`logo-main/tr/bl/sec.webp`): цепи плавно расходятся → SECURE делает оборот
    (rotateY 360°) → цепи сходятся. **Шапки** лендинга/doc-страниц (44px, с 640px — 52px) и ЛК
    (44px) — `stretch=1.8`: лого **длиннее в 1.8 раза при той же высоте** (так попросил владелец),
    высота шапок прежняя. Футер лендинга — статичный 40px без растяжения. При расхождении цепей
    внутренняя нижняя цепь d (её конец в покое уходит под SECURE) «выезжает из-под SECURE»: её
    продолжение — отдельный слой `logo-bl-ext.webp`, едет вместе с bl, но обрезан неподвижной
    `clip-path` у конца d (`brand.BL_EXT_CLIP_X`) → в покое не виден, при сдвиге появляется.
    **Резкость (фикс «SECURE размыто, во время круга чётко»):** слои лежали урезанными до 169×120,
    а растянутая ×1.8 шапка на ретине требует до ~400 px по ширине → браузер растягивал слои в 2+
    раза (во время оборота слой сжат по ширине — поэтому казался чётким). Теперь слои шапки
    (`brand.HEADER_LAYERS`: main/tr/bl/bl-ext/sec) — ×2 от полного исходника 243×173 (Lanczos), у
    букв (основа, SECURE) — лёгкая резкость края по альфе; форма/цвет — исходные. SECURE (белая
    надпись) дополнительно очищен от шума сжатия исходника: тёмные полупрозрачные пиксели = фон
    (покрытие по светлоте), пыль/«эхо» дальше ~2 px от букв обнулены. Дорожки «retract»
    и слои «wide» — полный исходник без апскейла (телефон мелкий). Размеры шапок — единые
    `brand.header_logo_html()` (`HEADER_H`/`HEADER_H_SM`/`HEADER_STRETCH`); тест
    `test_header_layers_sharp_on_retina` не даст снова урезать слои.
  - **«retract»** — вариант владельца «цепи втягиваются в точки и вытягиваются обратно»: каждая
    из 4 дорожек — своя картинка (`logo-wire-a..d.webp`, их объединение = слои tr/bl) под
    SVG-маской: толстый штрих по осевой ОТ ПИНА, `stroke-dashoffset` 0→длина (втянулась в пин,
    пин виден всегда) → SECURE делает оборот → обратно. Осевые сняты с картинки (геодезическое
    расстояние от пина) — константы `brand.WIRES`; без `pathLength` (старые Safari не масштабируют
    штрихи) — у каждой дорожки свои keyframes с абсолютной длиной.
  - **Раскладка «wide»** (`layout="wide"`, телефон-макет главной, 30px): «SIHA VPN» в одну строку,
    «SECURE» по центру под ней. Основа `logo-wide-main.webp` (кадр 430×116): SIHA и VPN разрезаны
    по пустой строке, связка «левая ножка H ↔ правая палочка V» убрана (ножка H выпрямлена, верх V
    выровнен); слои цепей и SECURE — те же картинки кадра 243×173, поставленные в точки
    `brand.WIDE_PLACE` (в SVG — `translate`, маски `userSpaceOnUse` едут вместе с группой).
    Цепь d в оригинале уходила под SECURE, а в «wide» SECURE сдвинут → d **дорисована до SECURE**
    (сечением и цветами параллельной цепи c, тот же скруглённый конец): `logo-wire-d-wide.webp` +
    осевая `brand.WIRE_D_WIDE` (своя длина/keyframes), для статики — `logo-bl-wide.webp`. Длина d —
    по пропорциям верхней пары (владелец): внутренняя цепь короче внешней — линия d кончается на
    15 px раньше линии c, за ней одна точка (штамп точки «•••» цепи c), как у b относительно a.
  - **Телефон-макет не синхронен с шапкой:** лого в телефоне стартует на полцикла позже
    (`brand.PHONE_DELAY_SEC` = 16 с: шапка 1/31/61 с…, телефон 16/46/76 с…) — задержка анимации
    у каждого лого своя через custom property `--sb-dl` (`logo_html(delay=)`, дефолт `DELAY_SEC`).
  - **Щит в телефоне «дышит»** (`icon_html(84, pulse=True)`, стиль `brand.icon_css()` в
    `_LOGO_STYLE`): мягкое свечение (размытая копия щита за ним) плавно появляется и гаснет, щит
    чуть увеличивается (`PULSE_SCALE`=1.05) — **в противофазе** (щит больше всего, когда свечения
    нет), медленно: цикл `PULSE_SEC`=6 с. Анимируются только transform/opacity (дёшево),
    `prefers-reduced-motion` → статика.
  - **Лоадер Mini App** (`web._TGAPP_LOADER_HTML`, «Открываем личный кабинет…» при открытии ЛК в
    Telegram): тот же анимированный лого, что в шапках (`brand.loader_logo_html()`: 72 px, ×1.8,
    старт через 0.2 с — лоадер виден недолго), над текстом. Лого+текст — один flex-column блок,
    центр блока (верх лого … низ текста) ровно в центре экрана.
- **Серверы телефона-макета** — `web._HERO_SERVERS` (флаг, название, пинг мин–макс): Латвия,
  Нидерланды, Франция (110–140), Финляндия (95–115), США; строки и JS случайного пинга строятся из
  одного списка (`_hero_server_rows`/`_hero_ping_js`), флаги — SVG `_flag_svg` (эмодзи-флаги на
  Windows = буквы), ≥150 мс — жёлтым.
- **Раздача — `/api/brand/<имя>?v=<хеш>`** (sihaweb, белый список `brand.ASSETS`): префикс
  `/api/` проксируют edge-домены ЛК (serve_lk), поэтому лого/фавикон видны и там (корневые
  `/favicon.ico`/`/logo.png` edge не проксирует). Актуальный `?v` → `immutable` на год, иначе
  сутки. Замена картинки = положить файл с тем же именем (хеш сменится сам) + рестарт sihaweb.
- Старый временный лого (`frontend/files/favicon.png`/`logo.png`, SVG-щит с галочкой) удалён;
  промежуточные знаки (сломанный щит VS, щит «siha VPN») из ассетов убраны.
- Аватарки ботов (SECURE/NEWS/SUPPORT/CHAT/LOG/LOGs/TICKETs, PNG + GIF/MP4, вариант «retract»)
  ставятся вручную через BotFather, в репо не лежат.

## Monorepo layout (действующее состояние на момент паузы)

**Последний архитектурный шаг перед Code Freeze — проект переведён в
формат monorepo.** Весь текущий Python-бэкенд теперь живёт в подпапке
`siha-billing/`. В корне репозитория остались только общие для монорепы
артефакты.

```
vpn-billing/                       ← корень монорепы (git-remote)
├── siha-billing/                  ← Python-бэкенд (ЛК + бот + admin)
│   ├── api/                       — FastAPI: web.py, admin_*.py, admin/*
│   ├── bot/                       — aiogram-бот (bot.py, bot_content.py)
│   ├── core/                      — config, db, crypto, ratelimit, auth,
│   │                                business_settings, redis_store, JSON
│   ├── stores/                    — users, devices, payments, billing,
│   │                                promo, servers, sub_cache, notifications
│   ├── panel/                     — xray_api / xray_retry / xray_reconcile /
│   │                                xray_anti_share (взаимодействие с 3x-ui)
│   ├── workers/                   — arq_worker, notify_balance, broadcast,
│   │                                traffic_collector
│   ├── frontend/                  — HTML-шаблоны + static (admin JS/CSS)
│   ├── scripts/                   — migrate.py, systemd-шаблоны, утилиты
│   ├── tests/                     — pytest, AsyncMock для asyncpg
│   ├── requirements.txt / requirements-dev.txt
│   ├── ruff.toml                  — конфиг линтера (3 разумных ignore)
│   ├── .env.example               — шаблон .env (карта инфры)
│   ├── business_settings.json.example
│   ├── README.md                  — README Python-бэкенда
│   ├── TESTING.md                 — план тестов + REG-регрессии
│   └── ROADMAP.md                 — детальная roadmap эпиков
├── docs/                          ← общая документация (в т.ч. runbook'и)
│   └── runbooks/
│       ├── monorepo-migration.md  ← как обновить systemd после этого коммита
│       ├── systemd-creds-backup.md
│       ├── migrate-to-siha-user.md
│       ├── secrets-migration-s3-proxy.md
│       ├── pgbackrest-restore.md
│       └── vds-resize-tuning.md
├── ansible/                       ← деплой-роли (общая инфра для монорепы)
├── .github/                       ← CI: siha-billing job с
│                                    working-directory: siha-billing
├── CLAUDE.md                      ← правила проекта для AI-агента
├── HANDOFF.md                     ← этот файл
└── README.md                      ← обзор монорепы (короткий)
```

### Правила монорепы

- **Компоненты — независимы.** Каждый под-компонент (сейчас
  `siha-billing/`; в перспективе будут Go-микросервисы) имеет свой
  `README.md`, свою систему зависимостей, свои конфиги, свою тестовую
  папку. Не тащим пакеты из одного компонента в другой напрямую —
  только через сеть/RPC.
- **CI по компонентам.** `.github/workflows/ci.yml` содержит job
  `lint-and-test (siha-billing)` с `defaults.run.working-directory:
  siha-billing`. Новые Go-микросервисы получат свой job (или
  отдельный workflow) с собственным `working-directory`.
- **Общие артефакты в корне.** `docs/`, `ansible/`, `CLAUDE.md`,
  `HANDOFF.md` — про монорепу целиком.
- **Прод-развёртывание.** Клон в `/opt/vpn_billing/backend`, юниты
  systemd теперь имеют `WorkingDirectory=/opt/vpn_billing/backend/siha-billing`
  (см. runbook `docs/runbooks/monorepo-migration.md` — сделать один
  раз при первом деплое `main` после этого коммита).
- **venv не переезжает.** `/opt/vpn_billing/backend/venv/` остаётся в
  корне монорепы (тяжёлый артефакт, не в git). Юниты подтягивают
  interpreter абсолютным путём.

---

## Code Freeze (историческое + действующая заморозка infra-задач)

> **UPDATE.** Недельный Code Freeze завершён. Эпик «Глобальный рефакторинг
> тарифов/пулов/нод» **стартовал**: в проде блок «Подписка v2» (HWID,
> телеметрия, гео-файлы, JSON-подписка, display_name/пулы↔серверы/домены —
> см. раздел «Подписка v2» ниже) и Smart Routing v2 (8.1–8.3). **Что
> остаётся в силе из этой секции** — ЖЁСТКАЯ заморозка трёх ручных
> infra-задач (siha user, S3/PROXY в credstore, host-key бэкап): их по-прежнему
> НЕ предлагать без явной команды.

**Статус (исторический).** `feature/tech-hygiene` слита в `main`. Все три
эпика P0/P1/P2/P3 из tech-hygiene закрыты и задеплоены на прод. Плюс monorepo
layout выше. Тогда проект уходил в недельный Code Freeze — сейчас он завершён
(см. UPDATE).

### Что зафиксировано в архитектуре (снимок mainline)

1. **Модульная админка `api/admin/*`.** Монолит `admin_panel.py` (380KB)
   распилен на 6 sub-router'ов с `APIRouter(prefix="/admin")`:
   ```
   api/admin/
       __init__.py       # собирает главный router через include_router
       _common.py        # 27 shared модулей + HTML-константы + helpers
       auth.py           # 175 строк — login/logout/2FA
       users.py          # 597 — CRUD, поиск, topup, merge
       servers.py        # 889 — servers + pools + inbounds + xray
       payments.py       # 407 — платежи + рефанды + рефералка
       dashboard.py      # 689 — KPI + Chart.js + логи
       content.py        # 332 — файлы + site_content + рассылки
   ```
   Роутеры цепляются алиасами (`_r_auth`, `_r_payments`, …) — коллизия
   имён с `_common.__all__` (`auth` = core.auth, `payments` =
   stores.payments).

2. **Вынесенная статика.** HTML лежит в `frontend/*.html` (DASHBOARD,
   LOGIN, VERIFY_CODE, NO_PASSWORD), подтягивается через `_load()` при
   импорте `_common.py`. Никакого HTML внутри Python-строк.

3. **Строгие explicit imports.** `from ._common import *` устранён во
   всех sub-модулях. Каждый файл импортирует конкретный кортеж имён.
   Скрипт-рефакторинг (`scratchpad/explicit_imports.py`, AST-based)
   применялся один раз — на будущее держим руками. Ruff теперь честно
   проверяет F401 в каждом файле, IDE "go to definition" работает.

4. **Идеальный ruff — никаких костылей в конфиге.** `ruff.toml`
   содержит **только 3 разумных ignore**:
   - `E501` (line-length — legacy),
   - `E402` (`import` не в начале — `scripts/*`, `core/config.py`),
   - `B008` (`_env_int("X", DEFAULT)` — наш паттерн).

   Убраны все временные заглушки (`UP007`, `UP015`, `UP017`, `UP038`,
   `UP045`, `F541`, `B904`, `B905`, `B007`, `E701`) и `per-file-ignores`
   для `api/admin/*.py`. Автофиксом ruff'а обошлись 75/84 warnings,
   вручную (`from e`, разбиение one-liner if-return) — оставшиеся 9.

5. **Pytest с моками для async — CI без Postgres.** GitHub Actions
   гоняет `ruff check` + `pytest tests/` на чистом раннере без
   testcontainers. Async-логика покрыта через `unittest.mock.AsyncMock`
   для asyncpg conn:
   - `tests/test_server_store_async.py` (11 тестов) — hysteresis
     (disabled, no_pools, порог 1 min_diff, порог 2 ping-pong,
     оба пройдены) + resolve_servers_for_plan (empty, direct, pool
     least-loaded, direct+pool dedup).
   - `tests/test_device_service_async.py` (4 теста) —
     `rebalance_device` not_found, `plan_id=NULL` skip, регрессия
     8.3.3 hotfix2 (пустые set-и force_add/force_remove НЕ считаются
     override_mode), контракт `RebalanceResult`.
   Всего 55 тестов, время прогона ~0.3s. Итого: **`pytest tests/`** →
   55 passed, **`ruff check .`** → All checks passed.

6. **Hot-reload `business_settings.json` через Redis.** Файл создаётся
   через админку → «Файлы». `core/business_settings.py` реализует
   load + Redis pub/sub. В `core/config.py` — PEP 562 `__getattr__` на
   уровне модуля: обращения `config.BONUS_SUBSCRIBE`,
   `config.MIN_TOPUP_AMOUNT`, `config.CABINET_BASE_URL` резолвятся
   динамически. Изменение через админку долетает до всех процессов
   (sihaweb/sihabot/sihaadmin/sihaworker@) **без рестарта**.
   Изолированный pubsub-клиент (`core/redis_store.create_pubsub_client()`)
   не шарится с `BlockingConnectionPool` — иначе disconnect'ы утекают
   connection'ы (инцидент `ed1eb6e`).

   Важно для тестов: **hot-reload переменные** патчатся через
   `bs._settings`, а **статические** (`SMART_ROUTING_*`,
   `REDIS_HOST/PORT`) — через `monkeypatch.setattr(config, "NAME", ...)`.

7. **Секреты через systemd-creds.** `_secret()` в `core/config.py`
   читает по приоритету: `$CREDENTIALS_DIRECTORY/<name>` → env → `.env`.
   `.env` не редактируется через веб-UI (`stores/config_files.EDITABLE`
   не содержит `.env`). Runbook бэкапа host-key —
   `docs/runbooks/systemd-creds-backup.md`.

### Инфраструктурные задачи — ЖЁСТКО ЗАМОРОЖЕНЫ до конца следующего эпика

Ручные инфраструктурные задачи **официально отложены** до завершения
следующего крупного этапа разработки (Global Refactor тарифов/пулов/нод).
Runbook'и готовы и лежат в `docs/runbooks/`, но применять их СЕЙЧАС
**нельзя** без явной команды пользователя — это операции с окном
простоя, тратить его до следующего эпика нецелесообразно.

**Замороженный список:**

- **Переезд процессов на dedicated user `siha`** —
  `docs/runbooks/migrate-to-siha-user.md`. Сейчас все юниты
  (sihaweb/sihabot/sihaadmin/sihaworker@/sihamigrate/sihanotify-balance)
  работают от `root`. Планово — после Global Refactor.
- **Перенос `S3_ACCESS_KEY` / `S3_SECRET_KEY` / `PROXY_URL` из .env в
  credstore** — `docs/runbooks/secrets-migration-s3-proxy.md`. Требует
  drop-in'ов во всех юнитах + рестарт.
- **Бэкап systemd-creds host-key** —
  `docs/runbooks/systemd-creds-backup.md`. Одноразовая операция, должна
  быть выполнена ДО миграции на новый хост.

**Исключение из заморозки** — только один runbook разрешается применить
СЕЙЧАС: `docs/runbooks/monorepo-migration.md`. Это разовое обновление
`WorkingDirectory=` в юнитах, обязательное для того, чтобы прод-код
после мержа этого коммита в main продолжил стартовать. Без него sihaweb
не найдёт `core/config.py`.

**Директива для будущего Claude / нового чата.** Если видишь три
замороженных пункта — **не предлагай их выполнить**. Не собирай
TaskCreate «уточнить у пользователя», не пиши «между делом можно
сделать X». Только когда пользователь явно скажет «делаем этап
инфры» или следующий эпик Global Refactor завершён.

### Цель следующего спринта (после Code Freeze)

**«Глобальный рефакторинг логики тарифов, пулов серверов и нод»**

Скоуп — единый пересмотр domain-модели маршрутизации клиента к
инфраструктуре. Не отдельные исправления, а **пересмотр контракта**
между:

- `plans` (тарифы) — что покупает клиент,
- `server_pools` + `pool_servers` (логические группы серверов) — как
  инженеры описывают инфраструктуру,
- `plan_servers` + `plan_pools` (биндинги) — как тариф резолвится в
  серверы,
- `servers` (физические ноды 3x-ui) — куда физически идёт клиент,
- `devices.assigned_server_ids` / `synced_server_ids` — целевое vs
  фактическое размещение (pull-based GC из 8.3.3),
- `apply_hysteresis_filter` (8.3.2) — anti-flap для ночного cron.

**Что ожидается пересмотреть** (детали задаст пользователь в новом
чате):

- Модель pool'а: сейчас плоский `pool_servers(pool_id, server_id)` без
  весов/приоритетов. Возможно нужны capacity limits, priority tiers,
  region tags, failover chains.
- `resolve_servers_for_plan` — сейчас выбирает по one metric (сумма
  трафика за 24h). Может понадобиться multi-metric (RTT, latency, PPS,
  cost per GB).
- Приватные тарифы (`is_private` + `user_allowed_plans`) — сейчас
  бинарный флаг. Возможен переход к RBAC (роли, cohorts, feature
  flags per user).
- Пересмотр `rebalance_device` diff'а — сейчас 3 категории
  (`to_add`, `to_instant_remove`, `to_defer_remove`), возможно нужен
  4-й (`to_migrate_with_grace`) для явных миграций.
- Ноды (`servers`) — метаданные (регион, ISP, upstream capacity,
  cost, health status).
- UI админки — «Инфраструктура» скорее всего надо перекраивать целиком.

**Промпт для нового чата** (пользователь пришлёт в первом сообщении):

> Свежий чат, продолжаем после Code Freeze. Прочитай `HANDOFF.md`
> (секция «Code Freeze» + все Roadmap), особенно текущую модель
> `plans` / `server_pools` / `plan_servers` / `plan_pools` /
> `devices.assigned_server_ids/synced_server_ids` (П.14, 8.1, 8.2,
> 8.3, 8.3.1, 8.3.2, 8.3.3). Готовы к «Глобальному рефакторингу логики
> тарифов, пулов серверов и нод». Никаких infra-миграций (siha user,
> S3/PROXY в credstore, host-key бэкап) в этом спринте — они отложены.

---

## Историческое: рефакторинг `refactor/project-structure` + этап tech-hygiene (feature/tech-hygiene)

**Что произошло.** С июля 2026 года монолит из 60+ `.py`-файлов в корне
раскладывался по логическим пакетам. Ветка `refactor/project-structure`
слита в mainline (7 коммитов + smoke на проде). Дальше в
`feature/tech-hygiene` — этапы 1 (P0 + P2: `notifications` в `stores`,
`create_pubsub_client`, `business_settings.json`, closing `.env` from UI,
`systemd-creds` backup runbook) и 2 (P1 + P2 + P3: hot-reload,
runbook'и переезда на siha, тесты, GitHub Actions, PR-template).

**Новая раскладка (см. `README.md` для полного описания):**

```
api/          web.py, admin_app.py, admin_panel.py
bot/          bot.py, bot_content.py
core/         config, db, crypto, metrics, auth, ratelimit, mail,
              redis_store, business_settings, JSON-конфиги, .lua
stores/       users, servers, devices, promo, payments, billing,
              notifications, notifications_store, sub_cache/settings,
              site_content, inbound_overrides, config_files, domains
panel/        xray_api, xray_retry, xray_reconcile, xray_anti_share
workers/      arq_worker, notify_balance, broadcast, traffic_collector
frontend/     admin_dashboard.html, admin_login.html, ...
scripts/      migrate.py + one-shot утилиты + systemd/
```

**Правило слоёв:** `core → stores → panel → workers/api/bot`. Никогда
наверх. `README.md` содержит карту импортов. Тесты в `tests/` (pytest).

**Ключевые архитектурные решения этого эпика:**

1. **HTML вынесен из `admin_panel.py` в `frontend/*.html`.** Загрузка
   через `_load()` при импорте. Размер `admin_panel.py`: 380KB → 158KB.

2. **Секреты через `systemd-creds`.** `_secret()` в `core/config.py`
   читает из `$CREDENTIALS_DIRECTORY/<name>` → env → .env. Никакого
   plain-text на проде. `.env` больше не редактируется через веб-UI
   (`stores/config_files.EDITABLE` не содержит `.env`). Инструкция
   добавления нового секрета — `CLAUDE.md` → «Секреты и креды», runbook
   бэкапа host-key — `docs/runbooks/systemd-creds-backup.md`.

3. **Бизнес-настройки в `business_settings.json` с hot-reload.** Файл
   создаётся через админку (`/admin → Файлы → business_settings.json`).
   `core/business_settings.py` реализует load + Redis pub/sub. В
   `core/config.py` — PEP 562 `__getattr__` в module scope: обращения
   `config.BONUS_SUBSCRIBE`, `config.MIN_TOPUP_AMOUNT`,
   `config.CABINET_BASE_URL` и др. резолвятся динамически. Изменение
   через админку долетает до всех процессов (sihaweb/sihabot/sihaadmin/
   sihaworker@) без рестарта.

4. **Изолированный Redis для pub/sub.** `core/redis_store.create_pubsub_client()`
   создаёт выделенный `Redis(...)`-клиент без `BlockingConnectionPool` —
   долгоживущий pubsub НЕ шарится с shared pool (иначе disconnect'ы
   утекают connection'ы и entry_tokens валятся с «No connection
   available», как было в инциденте `ed1eb6e`).

5. **Все процессы всё ещё работают от `root`.** Переезд на dedicated
   user `siha` — отдельный этап 2b, runbook в
   `docs/runbooks/migrate-to-siha-user.md`. Не сделан «планово, после
   стабилизации».

6. **CI.** `.github/workflows/ci.yml` — `ruff check` + `pytest`. Тесты
   в `tests/`: `test_business_settings.py`, `test_config_files.py`
   (включая защиту от path traversal), `test_redis_store.py`. Не
   покрыто (отдельный эпик): async-логика `rebalance_device`,
   `apply_hysteresis_filter`, `resolve_servers_for_plan` — требует mock
   asyncpg conn.

**Что осталось в бэклоге после этапа 2:**
- Переезд на dedicated user `siha` (runbook готов, применить в
  maintenance window).
- Перенос `S3_ACCESS_KEY`/`S3_SECRET_KEY`/`PROXY_URL` из `.env` в
  credstore (runbook готов, `docs/runbooks/secrets-migration-s3-proxy.md`).
- Тесты для async-путей (`rebalance_device`, hysteresis) — нужен
  asyncpg mock или testcontainers.
- Legacy ruff cleanup: 60+ UP/F401/B904 предупреждений сейчас в
  ignore, разгребать по мере правок файлов.

---

## Что за проект

**SihaVPN** — биллинг и личный кабинет VPN на базе 3x-ui. Бот в Telegram, веб-ЛК на сайте, единая БД, антифрод-блоки идентификаторов, ACID merge аккаунтов.

Домен: `https://sihavpn.site`. Бот: `@SihaVPN_bot`. Хостинг: VDSina-Moscow.

## Стек

- **Python 3.12**, asyncio.
- **aiogram 3.x** — Telegram-бот (`bot.py`).
- **FastAPI + uvicorn** — `web.py` (юзер-ЛК и публичные страницы) + `admin_panel.py` (админ-панель).
- **asyncpg + PostgreSQL 16** — БД. Все схемы и идемпотентные ALTER'ы в `migrate.py`. Никакого ORM.
- **PgBouncer** (transaction mode) — между приложением и Postgres. В `db.py` `statement_cache_size=0` для совместимости.
- **Redis** (4 логические БД: arq=0, ratelimit=1, sessions=2, sub_cache=3) — `redis_store.py`.
- **arq workers** — `arq_worker.py`. Драинит `xray_pending_ops` (retry-mesh для 3x-ui операций) и другие задачи. Запускается через `sihaworker@1..N.service` (несколько инстансов).
- **httpx** — клиент 3x-ui API (`xray_api.py`), Platega, Resend, UniSender, Cloudflare Turnstile.
- **Prometheus / Grafana** — метрики (`metrics.py`).

Production systemd-юниты: `sihaweb.service` (ЛК :8000), `sihaadmin.service` (админка :8001), `sihabot.service`, `sihaworker@N.service` (arq — все crons: `retry_xray_ops`, `enforce_anti_share`, `collect_traffic`, `cleanup_promocodes`, полный список в «Cron schedule» ниже), `sihanotify-balance.service` (11:00 МСК уведомления о балансе), `sihamigrate.service` (`Type=oneshot` — синхронный прогон `migrate.py`). Nginx фронт → sihaweb/sihaadmin. Секреты — **systemd encrypted credentials** (не plain `.env`), см. раздел «Инфраструктура» ниже.

## Поддержка (sihasupport) — эпик «Поддержка» (замена LivegramBot)

Своя поддержка: собственный бот + форум-топики вместо стороннего LivegramBot (там
всё в одном чате → путаница, кому ответил). Сервис `sihasupport` (отдельный токен
`SUPPORT_BOT_TOKEN` в credstore, polling как `sihabot`), админ форум-супергруппы
владельца (`SUPPORT_FORUM_CHAT_ID`, Topics ON, право Manage Topics).

**Фаза 1 (СДЕЛАНО):** один владелец. Клиент пишет боту в ЛС → находим/создаём ТРЕД
по `tg_user_id` → топик «Тикет #N · Имя» + «шапка» (кто) → копируем сообщения
клиента в топик. Владелец пишет в топике → бот по (форум, `message_thread_id`)
находит тред → шлёт текст клиенту в ЛС. Чистая логика — `stores/support_store.py`
(тест=бой, `tests/test_support_store.py`), Telegram-оркестрация — `bot/support_bot.py`.
Антифлуд — `ratelimit.check("support_tg_msg")` (20/мин/юзер, fail-open). Escape +
size-cap текста клиента перед постингом в форум. Гейт `SUPPORT_TG_ENABLED=false` =
бот не запускается. Флаги — `core/config.py` (`SUPPORT_BOT_TOKEN`/
`SUPPORT_FORUM_CHAT_ID`/`SUPPORT_TG_ENABLED`/`SUPPORT_MSG_MAX_LEN`). Выкат —
`scripts/systemd/sihasupport.service.example`.

**Само-восстановление удалённого топика (важно, окт-2026).** Если ВЛАДЕЛЕЦ удалил
топик треда вручную, в `support_threads.forum_thread_id` остаётся ссылка на
несуществующий топик. Раньше бот постил туда и падал на `Bad Request: message
thread not found` → сообщения клиента МОЛЧА терялись, новые тикеты не создавались
(тред уже `open`, так что `_open_thread` не звался). Теперь доставка в форум идёт
через `_deliver_client_to_forum`, который на `is_topic_deleted_error` ПЕРЕСОЗДАЁТ
топик (`_recreate_forum_topic`: новый `create_forum_topic` + `set_forum_topic` +
шапка) и повторяет отправку. Покрывает TG-текст/медиа и веб-текст/аплоад. Детект
ошибки — чистая `support_store.is_topic_deleted_error` (тест=бой). Экстренный обход
без деплоя: `UPDATE support_threads SET status='closed' WHERE status='open';` —
следующее сообщение клиента создаст свежий тред+топик.

**«Тред vs сессия» (ядро):** ТРЕД — на человека (архив владельца/админов, Фаза 1).
СЕССИЯ — эпизод обращения (единица работы оператора) — Фаза 3; оператор видит
только текущую сессию (повторное обращение → новая сессия, старую переписку НЕ
видит). **Ограничение Telegram:** в одном форуме нельзя скрыть топик от участника,
поэтому форум = архив владельца/админов, а операторы в форум НЕ входят — работают в
личных группах-форумах, куда бот relay'ит только положенное.

**Фаза 2 (СДЕЛАНО):** веб-livechat — виджет на лендинге и в ЛК (плавающая кнопка +
панель чата), единый источник разметки `api/support_widget.py` (`render()`;
`SUPPORT_WEB_ENABLED=false` → виджет не рендерится, эндпоинты отвечают 404). Инлайн
(как `_LANDING_JS`), т.к. `sihaweb` не монтирует StaticFiles. Поток:
  - **Аноним (лендинг):** форма имя+контакт+**Turnstile** (math-капча если
    Turnstile не настроен) → `POST /api/support/open` (verify + строгий IP-лимит
    `support_web_open_ip` ≈3/час) → веб-тред (`person_kind='web'`, `web_session` в
    httponly-куке `siha_sup`). Залогиненный (ЛК) — без капчи, тред по `user_id`,
    **сливается с его TG-тредом** (если есть открытый).
  - **Клиент пишет:** `POST /api/support/message` (лимит `support_web_msg` 20/мин +
    size-cap) → запись в `support_messages` → publish Redis `support.to_forum` →
    бот постит в топик форума (лениво создаёт топик+шапку на первом сообщении).
  - **Владелец отвечает в топике:** бот по `reply_targets(thread)` шлёт в TG-ЛС
    (если `tg_user_id`) И/ИЛИ в веб (пишет в `support_messages` + publish
    `support.web_reply:<thread>` → `sihaweb` стримит по **SSE** `GET
    /api/support/stream`). История — `GET /api/support/history`.
  - **Синк ЛК↔TG (важно).** `reply_targets.web` истинно при `web_session` **ИЛИ
    `user_id`**: у залогиненного ВСЕГДА есть ЛК-виджет (SSE авторизуется по
    user_id), поэтому ответ владельца зеркалится в ЛК, даже если клиент писал из
    TG. Без `user_id` в условии был баг: клиент с открытым TG-тредом пишет из ЛК →
    `web_session` к треду не привязан (`/api/support/open` не зовётся, раз тред
    уже найден по user_id) → ответ уходил ТОЛЬКО в TG. Плюс свои TG-сообщения
    веб-капабл клиента бот дозеркаливает в виджет через `_publish_web_event(…,
    direction="in")` + пишет в `support_messages` (channel `tg`), чтобы в ЛК была
    полная переписка (виджет рисует по `direction`: `in`=справа, `out`=слева).
    Веб-отправленные сообщения в TG НЕ эхоятся (идут только в форум; эхо своего же
    сообщения клиенту не нужно). Поэтому, когда ответ владельца приходит в TG, а
    последнее сообщение клиента было из ВЕБА (его в TG нет), к ответу добавляется
    префикс-подсказка `SUPPORT_TG_WEB_REPLY_PREFIX` (деф. «💬 Ответ на ваше
    сообщение с сайта:», hot-reload; пусто → без префикса) — чтобы клиент понял
    контекст. Решает `support_store.tg_reply_with_context` по
    `last_inbound_channel(thread)` (канал последнего `direction='in'`).
  - **⚠️ Резолв треда — user_id, затем ФОЛБЭК на web_session (фикс окт-2026).**
    `_support_resolve_thread`/`/api/support/open` ищут тред залогиненного СНАЧАЛА по
    `user_id`, а при промахе — по `web_session`-куке (`path=/`, общая лендинг↔ЛК).
    Баг: тред, созданный АНОНИМНО на лендинге (user_id=NULL, ключ web_session), у
    потом-залогиненного искался ТОЛЬКО по user_id → None → виджет пустой (ни своего
    сообщения, ни ответа оператора), хотя тред есть по web_session. Найдя анонимный
    тред у залогиненного — доклеиваем `user_id` (`support_store.attach_user_id`,
    best-effort под partial-UNIQUE), чтобы дальше находился по обоим ключам.
  - **⚠️ Слияние дубль-тредов одного человека (фикс окт-2026, «переписка исчезает
    после ответа оператора»).** Частичные UNIQUE (`uq_support_threads_open_*`) ловят
    дубль только ВНУТРИ одного ключа, не меж-ключевой: человек мог держать ДВА
    открытых треда — создан анонимно по `web_session` (лендинг без логина) И отдельно
    по `user_id`/TG. `_support_resolve_thread` прыгал между ними по состоянию логина:
    ответ оператора → `touch_thread` → idle-реконнект SSE → `loadHistory` резолвил
    ДРУГОЙ (пустой) тред → переписка «исчезала» + сообщения клиента уходили не туда.
    Фикс: резолв ищет тред по ОБОИМ ключам (`by_user`/`by_web`); если это РАЗНЫЕ
    открытые треды — **сливает в один** (`support_store.merge_open_threads`): журнал и
    сессии перецепляются на главный, пустые ключи главного заполняются из дубля, дубль
    ЗАКРЫВАЕТСЯ — БЕЗ потери сообщений. Главный выбирает чистая
    `support_store.pick_primary_thread` (тред с топиком форума важнее → больше
    сообщений → меньший id; тест=бой). Self-heal: срабатывает на первом же
    `/api/support/*` после деплоя; идемпотентно (дубль закрыт → больше не находится).
    В главный топик идёт служебная заметка владельцу (`_support_publish_to_forum
    kind='note'` → бот постит БЕЗ эха клиенту/роутинга в сессию). Финдеры
    (`find_open_thread_by_*`) детерминированы (`ORDER BY (forum_thread_id IS NULL),
    id`). Регресс — `tests/test_support_store.py::test_pick_primary_*`.
  - **🔒 УТЕЧКА (фикс окт-2026): анонимный тред по web_session НЕ приклеивается к
    залогиненному.** Баг: `web_session` — это КУКА БРАУЗЕРА, а не удостоверение
    личности. Прежний «фолбэк на web_session у залогиненного» (+`attach_user_id`
    /merge) на ОБЩЕМ браузере/устройстве отдавал чужой аноним-контент (видео,
    сообщения) тому, кто залогинился следом (и наоборот — аноним мог найти тред
    аккаунта по той же куке). Фикс, тремя слоями:
    (1) `_support_resolve_thread` учитывает `web_session` ТОЛЬКО для анонима — чистая
    `support_store.web_session_applies(uid)` = `uid is None` (залогиненный резолвится
    строго по `user_id`, анонимный тред по куке не клеит/не мёрджит);
    (2) `find_open_thread_by_web_session` отдаёт ТОЛЬКО анонимные треды
    (`AND user_id IS NULL`) — тред аккаунта по куке не находится;
    (3) кука поддержки `siha_sup` СБРАСЫВАЕТСЯ при смене auth-состояния
    (`_clear_support_cookie` в `_set_session_cookie` на логине + `/api/auth/logout`) —
    анонимная кука не переносится на залогинившегося и не «возвращается» после логаута.
    ⚠️ Побочно: залогинившийся больше НЕ видит свою ДО-логинную анонимную переписку
    (цена приватности; вернуть безопасно можно только по совпадению контакта аккаунта).
    Остаточный предел: два АНОНИМА на одном браузере всё ещё делят тред по куке (нет
    личности; ограничено авто-закрытием 12ч). Тест — `test_support_store.web_session_applies`.
  - **SSE анти-DoS:** ≤`SUPPORT_SSE_MAX_PER_IP` коннектов/IP (Redis-счётчик с TTL),
    принудительный реконнект по `SUPPORT_SSE_IDLE_SEC` (EventSource переоткроет сам),
    heartbeat `SUPPORT_SSE_HEARTBEAT_SEC`, `X-Accel-Buffering: no` (nginx не буферит).
  - **⚠️ Рестарт sihaweb и SSE — нужен `--timeout-graceful-shutdown`.** Живой
    SSE-коннект `/api/support/stream` не завершается сам (висит до `SUPPORT_SSE_IDLE_SEC`),
    поэтому uvicorn на SIGTERM БЕЗ флага `--timeout-graceful-shutdown` ждёт его закрытия
    бесконечно → `systemctl restart sihaweb` висит до systemd `TimeoutStopSec` (деф. 90с)
    → SIGKILL → ≥2 мин недоступности → ЛОЖНЫЙ CRITICAL `SihawebDown` (`up==0 for 2m`).
    Лечение — `ExecStart … uvicorn api.web:app … --timeout-graceful-shutdown 10` (см.
    `scripts/systemd/sihaweb.service.example`): рестарт ~10с, висящие стримы гасятся,
    EventSource на клиенте переоткрывается сам. Это проявилось с запуском SSE-виджета
    (раньше без живых стримов рестарт был мгновенным). Проверка флага на проде:
    `systemctl show sihaweb -p ExecStart -p TimeoutStopUSec`.
  - Имена Redis-каналов — ЕДИНЫЙ источник `support_store.TO_FORUM_CHANNEL` /
    `web_reply_channel(id)` (и web, и бот). Текст входящих рендерится как
    `textContent` (XSS-safe) → веб-методы НЕ экранируют (escape под TG — у бота).
  - **⚠️ CSRF на `/api/support/*` ВКЛЮЧЁН (окт-2026, было exempt).** Сессионная
    кука `SameSite=None` (нужна для iframe Telegram) долетает на cross-site POST,
    поэтому без CSRF сторонний сайт мог бы ОТ ИМЕНИ залогиненного юзера слать
    сообщения/грузить файлы в поддержку (impersonation в приватном форуме
    владельца; read-only-утечки нет — ответ cross-origin не читается). `open`/
    `message`/`upload` теперь требуют double-submit `X-CSRF-Token`; виджет сам
    бутстрапит `siha_csrf` (`ensureCsrf`→`GET /api/csrf`) и шлёт заголовок (и в
    сыром upload). Аноним-open вдобавок прикрыт Turnstile + IP-rate-limit. Регресс
    — `tests/test_support_widget.py::test_csrf_double_submit_wired`.
  - **Виджет перечитывает историю при КАЖДОМ открытии/реконнекте/возврате вкладки
    (окт-2026).** `openPanel`→`loadHistory` (не однократно), SSE-`reconnect` при
    открытой панели → `loadHistory`, `visibilitychange` (возврат из фона) →
    `loadHistory`. Чинит баг «ответ дошёл в TG, но не в ЛК»: SSE эфемерен (засыпает
    на мобиле/в фоне, idle-реконнект), а раньше история грузилась ОДИН раз → ответы
    владельца, пришедшие пока виджет закрыт/в фоне, в вебе терялись (в TG приходили
    всегда — отсюда «видно только если запустить бота»). Серверная доставка в веб
    (`reply_targets.web`) была верна и раньше — баг был чисто клиентский.
    **Перерисовка снапшота НЕ-деструктивна (окт-2026):** `loadHistory` делает
    `wipe+render` ТОЛЬКО если сервер вернул тред С сообщениями; пустой/None-ответ на
    реконнекте (транзиентный промах резолва) больше НЕ стирает видимую переписку, и
    анонимный чат не откатывается в интро, если уже открыт (`hasThread`). Вместе с
    серверным слиянием дубль-тредов (выше) это убирает «переписка исчезла».
  - **Разделитель «непрочитано» + скролл при открытии (окт-2026).** При ЯВНОМ открытии
    чата (`openPanel`→`loadHistory(true)`): есть непрочитанные ответы поддержки — перед
    первым вставляется линия «непрочитано» и лента скроллится к нему (видно начало первого
    непрочитанного + граница старое/новое); нет — листаем вниз. «Непрочитанное» = первое
    сообщение `direction='out'` с `created_at` позже `client_last_read_at` (снимок ДО
    stamp'а) — чистая `support_store.first_unread_id` (тест=бой), отдаётся полем
    `first_unread_id` в `GET /api/support/history`. `prev_read_at IS NULL` (легаси/только TG)
    → None → вниз. На `reconnect`/`visibilitychange` `loadHistory()` БЕЗ флага → без
    разделителя (клиент уже в чате, линию в середину активной сессии не вставляем).
  - **⚠️ Нуджи «вам ответили» / «обращение закрыто» + «пишите в поддержку» (окт-2026,
    гейт `SUPPORT_REPLY_NUDGE_ENABLED`, hot, деф. True).** Ответ оператора/владельца
    клиенту, который сейчас НЕ в канале, где увидит — нотифицируем БЕЗ дублей:
    • **Part 1 (ВПН-бот)** — когда ответ НЕ ушёл клиенту в бот поддержки
      (`tg_delivered=False`: бот не запущен/заблокирован ИЛИ веб-тред без TG-origin)
      и юзер зарегистрирован (`thread.user_id`): `notify_user` (от имени `sihabot`,
      `BOT_TOKEN` в юните sihasupport) «📩 вам ответили» + кнопка `SUPPORT_URL`.
      `notify_user` сам резолвит `users.tg_id`, поэтому **веб-клиент с привязанным ТГ
      ТОЖЕ получает нудж в основной бот** (не только TG-origin тред — фикс окт-2026).
    • **Part 2 (колокольчик ЛК → браузер-тост)** — когда ответ НЕ ушёл в бот поддержки
      (веб-тред ИЛИ бот заблокирован): `notifications_store.create(kind='personal')` →
      существующий опрос `/api/notifications` + `Notification` API в ЛК показывает тост.
    • **Part 3 (закрытие)** — `_close_session_action` (ручное + авто-12ч) шлёт клиенту
      «✅ обращение закрыто» (бот поддержки → иначе ВПН-бот+колокольчик; + SSE в виджет).
    **Анти-спам** — чистая `support_store.should_nudge` (тест=бой): один нудж на ПЕРИОД
    НЕПРОЧИТАННОГО; re-arm, когда клиент прочитал/открыл чат (`client_last_read_at`:
    web — на `GET /api/support/history`, TG — на `/start`/сообщении клиента в бот
    поддержки) ИЛИ (TG-канал) в бот пришло другое сообщение после нуджа
    (`notifications.last_push_at`). Колокольчик гасится при чтении чата (`web_notif_id`).
    Новые колонки `support_threads`: `client_last_read_at`, `tg_nudge_at`, `web_nudge_at`,
    `web_notif_id`. **Part 4 (ВПН-бот):** нераспознанный свободный текст в `sihabot`
    (`bot.on_text`, ветка `not res`) больше не молчит — отвечает `unknown_message`
    (bot_messages, правится в админке) со ссылкой на поддержку. Тесты —
    `tests/test_support_store.py::test_should_nudge_*`.
  Файлы: `api/support_widget.py` (виджет), эндпоинты в `api/web.py`, веб-методы в
  `stores/support_store.py`, реле в `bot/support_bot.py`. Тесты —
  `tests/test_support_widget.py` + веб-часть `tests/test_support_store.py`.
  - **⚠️ Фокусируемые инпуты виджета — `font-size:16px` (iOS, окт-2026).** iOS
    Safari/Telegram-WebView при фокусе инпута с `font-size<16px` авто-зумит страницу →
    вёрстка фикс-панели «ломается/увеличивается». `#siha-sup-text`/`#siha-sup-intro input`
    держим на 16px. Правило общее — любой новый фокус-инпут в мобильном оверлее ≥16px.
  - **Веб-аплоад: ретрай + блоб не удаляем до успеха (окт-2026).** Два фото подряд иногда
    упирались во флуд-контроль Telegram на 2-м медиа → `_deliver_client_to_forum`→None,
    а `_handle_web_upload` УЖЕ удалял Redis-блоб → `file_id` не проставлялся → на reload
    битая картинка («отправил 2, дошло одно»). Теперь при сбое — пауза 2с + одна повторная
    попытка; блоб удаляем ТОЛЬКО после успешной отправки (иначе доживает до TTL).
  - **Подсказка-бабл над кнопкой:** всплывает через ~2.5с (авто-прячется через 9с),
    крестик скрывает навсегда (`localStorage`), клик открывает чат. Текст —
    `SUPPORT_WEB_NUDGE_TEXT` (hot-reload через business_settings, дефолт «Есть
    вопрос? Напишите нам 👋»; пусто → только кнопка без бабла).

**Поддержка Ф2 — веб-аплоад вложений (СДЕЛАНО, хранилище = Telegram).** В виджете
«скрепка» (гейт `SUPPORT_WEB_UPLOAD_ENABLED`, деф. True): картинки/логи/json/pdf и
видео. **У нас на диске НИЧЕГО не хранится — только `file_id`** (Telegram хранит байты
бессрочно, бесплатно; поэтому ретеншн «100МБ/7дн» НЕ нужен). Поток:
  - Браузер шлёт файл **сырым телом** `POST /api/support/upload?name=<имя>`
    (Content-Type = тип файла; без python-multipart — его в проде нет). Категория и
    потолок считаем СЕРВЕРНО: `support_store.upload_category` (по расширению, затем
    MIME; SVG/HTML/exe отклоняются — анти-XSS) + `upload_cap_bytes`. Лимиты
    (business_settings): `SUPPORT_UPLOAD_MAX_IMAGE_MB`/`_FILE_MB`=5, `_VIDEO_MB`=20
    (≤ лимита скачивания ботом `getFile` — 20МБ). Лимит `support_web_upload` 10/мин.
    Тело читаем со строгим потолком (рвём поток, content-length не доверяем).
  - Запись в `support_messages` (`file_id=NULL`, `file_type`/`file_name`/`file_size`)
    → байты в Redis base64 (`upload_blob_key(msg_id)`, TTL 600с) → publish
    `support.to_forum` `{kind:"upload", msg_id}`.
  - **Бот** (`_handle_web_upload`): читает байты из Redis → шлёт в форум владельца
    (`BufferedInputFile`) → берёт `file_id` из отправленного сообщения →
    `set_message_file` → маршрутизирует оператору (Ф3) → DEL ключа. Байты живут
    только на хэндовер (секунды).
  - **Показ в браузере:** `GET /api/support/file/{msg_id}` (`sihaweb`): доступ ТОЛЬКО
    владельцу треда (по `web_session`/`user_id`), `getFile`+стрим через
    **`SUPPORT_BOT_TOKEN`** (нужен в юните `sihaweb`!) и `PROXY_URL`. Картинки/видео —
    inline, остальное — `attachment` + `octet-stream` + `nosniff` (нельзя залить .html
    и открыть под нашим доменом). Виджет рендерит по `file_type`+`id` (img/video/ссылка).
  - Это заодно включило показ медиа-ответов владельца/оператора в ВЕБ-виджете (раньше
    была текстовая метка): `_publish_web_event`/`message_public` несут `id`/`file_type`/
    `file_name`. TG-путь (клиент/владелец/оператор шлют фото/видео/файл) — как прежде по
    `file_id`.
  - **Деплой:** `SUPPORT_BOT_TOKEN` добавить в credentials юнита `sihaweb` (как у
    `sihasupport`); nginx `client_max_body_size` ≥ 25m для `/api/support/upload` (иначе
    413 до бэкенда). Миграция — новые колонки `file_name`/`file_size`.
  Чистые хелперы — `support_store.upload_category`/`upload_cap_bytes`/`web_upload_label`/
  `upload_blob_key`/`media_of` (+video); тесты — `tests/test_support_store.py`.
  - **UX виджета (окт-2026):** файл не улетает мгновенно при выборе — сначала
    **предпросмотр** (`#siha-sup-preview`: миниатюра+имя+размер+×), отправка по кнопке
    ➤. Вставка картинки из буфера **Ctrl+V** (`paste`→`stageFile`) и drag&drop на панель.
    На телефоне `accept="image/*,video/*,…"` открывает нативную галерею/камеру. Своя
    отправленная картинка рисуется из локального blob (objectURL) — прокси не нужен;
    у картинок из истории/ответов оператора `img.onerror` даёт ссылку-фолбэк вместо
    «битой» иконки. Клик по картинке → **лайтбокс** (`#siha-sup-lb`: полноэкранный
    просмотр с крестиком, закрытие ×/Esc/клик по фону), а не новая вкладка без кнопки
    закрытия. **⚠️ CSP:** локальный предпросмотр и отправленная картинка — это
    `blob:`-URL, поэтому `core/security_headers.py` обязан держать `img-src … blob:`
    (+`media-src 'self' blob:` для видео); без этого браузер блокирует blob-картинки и
    они показываются «битыми», пока страница не перезагрузится (подтянет уже с прокси).
    Всё — `api/support_widget.py` (инлайн JS), тесты `test_support_widget.py`.
  - **Моб-UX панели (окт-2026):** (1) при открытой панели — подложка `#siha-sup-backdrop`
    (только мобилка, `innerWidth≤480`) + `body.overflow:hidden`: страница позади не
    скроллится/не тапается, тап по подложке закрывает чат. (2) Клавиатура: `adjustPanel`
    по `visualViewport` подгоняет панель под видимую область (шапка вверху, поле ввода над
    клавиатурой, лента между ними скроллится) — вместо «уехавшей» за клавиатуру панели.
    (3) Плавающая кнопка+бабл **прячутся, пока открыта ЧУЖАЯ модалка** кабинета/лендинга
    (`anyHostModalOpen` следит за `#backdrop`/`#auth-backdrop`/`.modal-active`/`body.overflow`
    через `MutationObserver`) — раньше FAB/бабл висели поверх модалок устройства/подтверждения.

**Фаза 3 (СДЕЛАНО):** операторы. Гейт `SUPPORT_OPERATORS_ENABLED` (деф. False) —
без него поток идёт напрямую владельцу (Ф1/Ф2). Обращение = **СЕССИЯ**.
  - **Онбординг:** владелец в форуме — `/op_add <tg_id> [имя]` / `/op_del <tg_id>` /
    `/op_list`; оператор создаёт СВОЮ группу-форум (Темы ON), добавляет бота админом
    (Управление темами) и пишет там `/register` (бот ловит `group_chat_id`).
  - **Раздача (ступенчато, first-accept-wins):** сообщение клиента без открытой
    сессии → `create_session` → `_dispatch_session` шлёт «✅ Принять #N» свободным
    операторам: сначала `SUPPORT_DISPATCH_FIRST_K` самым «отдохнувшим» (сортировка
    `pick_dispatch_targets` по `last_active_at`, NULL=первым), через
    `SUPPORT_DISPATCH_ESCALATE_MIN` мин — ВСЕМ свободным (слот = активных сессий <
    `max_slots`). Нет свободных → пинг владельцу в топик + очередь. Анти-спам
    повторной раздачи — `last_dispatch_at` (не чаще раза в ESCALATE_MIN, в sweep).
  - **Claim** — атомарный `UPDATE … WHERE operator_id IS NULL` (`claim_session`):
    первый выиграл → бот создаёт топик «Сессия #N» в ЕГО группе + РЕДАКТ-шапку +
    реплей текущей сессии; проигравший → «уже взято».
  - **Релей:** оператор пишет в топике сессии → клиенту (TG/веб по `reply_targets`)
    + зеркало в форум владельца («👤 Оператор:»). Клиент пишет → в топик оператора.
  - **Приватность (жёсткое требование):** оператор видит ТОЛЬКО свою текущую сессию
    (реплей — окно по времени `session_messages(thread, opened_at)`; старые сессии
    того же клиента не видны → повторное обращение = новая сессия без истории).
    Шапка РЕДАКТ (`thread_header_operator`) — БЕЗ имени/`@username`/`tg_id`/почты
    (по ним увели бы клиента), только «Сессия #N» + баланс + внутренний `user_short`.
    Полная шапка (с контактами) — только в форуме ВЛАДЕЛЬЦА/админов.
  - **Жизненный цикл:** `max_slots`=`SUPPORT_OPERATOR_MAX_SLOTS` (5). Закрытие —
    кнопка «🔒 Закрыть»/`/close` ИЛИ авто через `SUPPORT_SESSION_IDLE_HOURS` (12),
    если оператор ответил последним и клиент молчит (`should_autoclose`). При
    закрытии бот **удаляет топик сессии в группе оператора** (= «скрыть»); форум
    владельца хранит всё. Sweep (фон рядом с polling, `SUPPORT_SWEEP_INTERVAL_SEC`):
    авто-закрытие + добор очереди + ретеншн архива `SUPPORT_ARCHIVE_TTL_DAYS`
    (0=вечно — под будущую ИИ-первую линию; >0 → удаляет топик главного форума +
    закрывает тред старше N дней).
    - **⚠️ Топики ГЛАВНОГО форума удаляются ТОЛЬКО здесь (ретеншн, TTL>0).**
      Закрытие сессии трёт лишь топик в группе ОПЕРАТОРА (`_delete_session_topic`
      → `op.group_chat_id`), не главный форум. Если топики владельца пропадают
      «непонятно почему» — значит `SUPPORT_ARCHIVE_TTL_DAYS>0` (business_settings/
      .env); дефолт 0 (вечно). Sweep теперь ЛОГИРУЕТ `warning` на каждую пачку
      удалений (имя ключа + «поставь 0»), чтобы причина была видна в
      `journalctl -u sihasupport`.
    - **⚠️ Если СООБЩЕНИЯ пропадают, а ТОПИК цел (0 messages) — это НЕ наш код.**
      Клиентские TG-сообщения журналируются ТОЛЬКО после успешного поста в форум
      (`if sent is not None`), ответы оператора зеркалятся (`_operator_reply`),
      ошибки доставки логируются (`_safe_call`). Пустой топик при целом журнале +
      без ошибок = сообщения удалены Telegram'ом ПОСЛЕ отправки. Главный подозреваемый —
      **«Автоудаление сообщений» в настройках форум-супергруппы** (Telegram-настройка,
      не наш код): сносит сообщения по таймеру, топики оставляет. Лечение — выключить
      автоудаление в настройках группы.
    - **Восстановление архива из журнала — команда `/sync`.** Владелец пишет `/sync`
      ВНУТРИ топика тикета → бот заново выкладывает ВСЮ переписку из durable-журнала
      `support_messages` (источник правды: его же видят оператор и ЛК-клиент). Текст —
      с префиксом роли (`forum_archive_line`), медиа — по `file_id`
      (`forum_archive_caption`). Хелперы чистые (тест=бой); бэкофилл —
      `_backfill_forum_from_journal`. ⚠️ Сначала выключи автоудаление, иначе
      восстановленное снова сотрётся. (Переписка НИКОГДА не теряется в БД — форум лишь
      зеркало журнала.)
    - **Диагностика пропаж:** `_recreate_forum_topic` логирует `warning` «топик
      пересоздан (тикет #N, старый удалён)» — бот сам топики форума не трёт, поэтому
      пересоздание = кто-то удалил топик вручную; `journalctl -u sihasupport | grep
      'топик пересоздан'` покажет частоту и тикеты.
    - **Пометка доставки ответа оператора.** Зеркало ответа оператора в архив-форум
      несёт строку `✓ доставлено` / `⚠️ НЕ доставлено клиенту` (`support_store.
      delivery_mark`, по финальному `delivered` из `_operator_reply`: TG-ЛС и/или веб-SSE) —
      владелец видит статус без логов. Касается НОВЫХ ответов; бэкофилл `/sync` статус
      не проставляет (в журнале его нет).
  - **Ограничение Telegram (напоминание):** операторов НЕ добавляем в форум
    владельца (там нет пер-топик-ACL) — они работают в своих группах, бот —
    единственный шлюз, который обеспечивает приватность.

### `support_threads` — тред поддержки (Фаза 1)
`id BIGSERIAL PK` (= номер тикета «Тикет #N»), `person_kind` (tg|web|user),
`tg_user_id`, `user_id` (платформенный, если опознан по `users.tg_id`),
`web_session` (под Ф2), `forum_chat_id`, `forum_thread_id` (message_thread_id
топика), `title`, `status` (open|closed), `created_at`, `last_msg_at` (TIMESTAMPTZ).
Индексы: `(forum_chat_id, forum_thread_id)` + частичные UNIQUE на
`tg_user_id`/`user_id`/`web_session` WHERE `status='open'` («один открытый тред на
человека», NULL не конфликтуют → форсит слияние веб+TG в Ф2).

### `support_operators` — операторы поддержки (Фаза 3)
`tg_user_id BIGINT PK`, `name`, `role` (`owner`|`admin`|`operator`), `group_chat_id
BIGINT` (личная группа-форум оператора, ловится на `/register`), `max_slots INT=5`,
`active BOOL`, `last_active_at TIMESTAMPTZ` (для «отдохнувший первым»), `created_at`.
Индекс `active WHERE active`.

### `support_sessions` — сессия (эпизод обращения, Фаза 3)
`id BIGSERIAL PK` (= «Сессия #N»), `thread_id` (→ support_threads), `operator_id`
(NULL до claim), `operator_topic_id` (топик в группе оператора, удаляется при
закрытии), `status` (`unassigned`|`assigned`|`closed`), `opened_at`, `assigned_at`,
`operator_last_reply_at`/`client_last_msg_at` (для авто-закрытия 12ч),
`last_dispatch_at` (анти-спам раздачи), `closed_at`, `close_reason`. Индексы:
`(thread_id, id)`, `status`, частичные по `operator_id`/`operator_topic_id`. Один
тред (человек) = много сессий во времени; оператор видит ТОЛЬКО свою (окно по
`opened_at`).

### `support_messages` — журнал сообщений треда (Фаза 2)
`id BIGSERIAL PK`, `thread_id BIGINT` (→ support_threads.id), `session_id BIGINT`
(NULL, под Ф3), `direction VARCHAR(8)` (`in`=клиент→нам | `out`=нам→клиент),
`sender_role VARCHAR(16)` (`client`|`owner`|`operator`|`system`), `channel
VARCHAR(8)` (`web`|`tg`), `text TEXT`, `file_id VARCHAR(256)` (NULL),
`file_type VARCHAR(12)` (NULL, `photo`|`video`|`document`), `file_name VARCHAR(256)`
(NULL), `file_size BIGINT` (NULL), `tg_message_id BIGINT` (NULL),
`created_at TIMESTAMPTZ`. Индекс `(thread_id, id)`. Нужен веб-виджету: история при
открытии (`GET /api/support/history`) + журнал под будущую ИИ-первую линию. Пишутся
**веб-сообщения обеих сторон** (клиент из виджета + ответ владельца веб-треду);
чистые TG-only треды тут НЕ дублируем (их архив — форум).
**Вложения (скриншоты/файлы/видео) — хранилище Telegram:** `file_id`/`file_type`
хранят Telegram file_id и тип (тот же бот → file_id переиспользуется в любом чате БЕЗ
скачивания/хранения байтов у нас); `file_name`/`file_size` — для подписи/скачивания
(веб-аплоад). И TG, и ВЕБ. Детали веб-аплоада — ниже, «Поддержка Ф2 — веб-аплоад».

## База данных — актуальная архитектура

### `users` — главная таблица
Колонки (важные):
- `user_id BIGINT PRIMARY KEY DEFAULT nextval('users_user_id_seq')` — **компактные** ID (1, 2, 3, ...) после миграции REG-031. Sequence создан REG-029, после `compact_user_ids.py` пересажен на старт 1. REG-044 убрал хардкод 10^13 в migrate.py который возвращал sequence обратно на 10^13.
- `tg_id BIGINT UNIQUE` — Telegram ID юзера (может быть NULL для email-only).
- `email VARCHAR UNIQUE`, `email_verified_at TIMESTAMP`, `password_hash` — email-канал.
- `canonical_email VARCHAR(255) UNIQUE` — REG-049 антифрод. Нормализованный вид (`John.Doe+spam@GMAIL.com` / `john@googlemail.com` → `johndoe@gmail.com`). Правила в `email_rules.json`. UNIQUE constraint добавлен вручную после `scripts/backfill_canonical_email.py`.
- `login VARCHAR UNIQUE` — для админ-созданных ЭК без email.
- `google_id VARCHAR(255) UNIQUE` — Google-вход (sub из JWT). `google_email VARCHAR(255)` (ноя-2026) — почта Google, **DISPLAY-ONLY** (НЕ login-email, НЕ UNIQUE): показывается в ЛК «какой Google привязан» + `google_id` считается запасным входом (приглашение «Привязать почту» не навязываем). Пишет `link_google` при привязке. См. «2c. Привязка Google сохраняет почту».
- `user_short CHAR(7)` — **Knuth multiplicative** scramble от user_id: `format((user_id * 158003017 + 123456789) % 2^28, '07X')`. Биекция на [0, 268M-1], защита от enumeration (REG-032). Используется в email клиента 3x-ui (`{user_short}_{device_short}`).
- `balance_main`, `balance_bonus` — раздельный баланс (B-эпик).
- `bonus_given BOOLEAN` — получал ли TG-бонус (`BONUS_SUBSCRIBE` или `BONUS_SUBSCRIBE_PROMO` в PROMO-режиме).
- `email_bonus_given BOOLEAN` — получал ли email-бонус (BONUS_EMAIL_REGISTRATION 5₽).
- `is_deleted BOOLEAN`, `is_inactive BOOLEAN`, `inactive_since`, `broadcast_failures` — soft-delete и health TG-доставки.
- `resurrected_at TIMESTAMP`, `resurrected_via VARCHAR(8)` — REG-023/024: 7-дневное окно смены email/TG после reactivation. `via='tg'` → можно сменить только email; `via='email'` → только TG. После однократной смены обнуляются (one-shot).
- `invited_by BIGINT` — user_id инвайтера. **Окт-2026: write-when-NULL (не write-once).** Раньше (REG-046) ставился СТРОГО при INSERT новой строки → existing юзер по `?start=ref_XYZ`, Google-регистрация и реактивация реф НЕ получали. Теперь единый `users_store.attribute_referral(conn, user_id, inviter)` пишет `invited_by`, если он ещё `NULL` (БЕЗ перезатирания — промо-код/прежний реферер сохраняются), с self-guard и дневным cap КРОМЕ партнёров (`referral_cap_applies`). Промо-код-путь (`promo_store`) не ломается (тоже `IS NULL`).
- `referral_first_device_bonus_given BOOLEAN` — REG-043: выдан ли CPA инвайтеру за первое устройство ЭТОГО реферала (PROMO=True). Под lock'ом реферала.
- `referral_first_topup_bonus_given BOOLEAN` — REG-043: то же для первого пополнения (PROMO=False). Rename из legacy `referral_bonus_given`.
- `referral_activated_notified BOOLEAN` — REG-043: отправлено ли уведомление об активности (PROMO=False). Совмещается с CPA first_topup — не шлём два пуша на одно событие.
- `referral_revshare_total NUMERIC(12,2)` — REG-043: суммарный RevShare выплаченный по этому рефералу. Для аналитики (cap в v2 не введён).

### `identity_history` — вечный антифрод-blocklist
```
id BIGSERIAL PK
user_id BIGINT REFERENCES users(user_id) ON DELETE CASCADE
identity_type VARCHAR(8)  -- 'tg' | 'email' | 'phone'
identity_value VARCHAR(255)
received_bonus BOOLEAN
linked_at TIMESTAMP, bonus_at TIMESTAMP
```
- Помнит **все** когда-либо привязанные tg_id/email конкретного user_id.
- При hard_delete юзера — стирается CASCADE (полный сброс).
- При soft_delete — остаётся (защита от повторного бонуса).
- При unlink_tg / change_email — outgoing identity архивируется (REG-028).
- `remember_identity` идемпотентна: UPSERT + inheritance received_bonus.
- `identity_received_bonus(type, value)` — был ли когда-либо бонус.
- `mark_identity_bonused(uid, type, value)` — помечает ОДНУ identity (REG-042). Не общий флаг — отдельно TG и email.

### `transactions` — история операций + action-логи
- `type` ∈ {`topup`, `refund`, `bonus`, `charge`, `action`, ...}.
- `action`-записи — события «Email привязан», «Email сменён», «Telegram привязан», «Telegram отвязан» (REG-041). Видно в ЛК → «История» и админке → «События».
- Индексы под ORDER BY: `idx_transactions_user_created (user_id, created_at DESC)` покрывает историю ЛК/админ-модалки без sort in-memory; `idx_transactions_user_type_created (user_id, type, created_at DESC)` — фильтры «Пополнения / Списания / Действия». Без композитов на юзере с сотнями тыс. транзакций LIMIT-запрос вырождается в SEQ SCAN + sort.
- История в админ-модалке юзера пагинируется через `GET /admin/api/user/{uid}/history?offset=&limit=` (infinite scroll в `detail-body`), первые 100 приезжают вместе с `get_user_detail`. В title action-транзакций трейлящий 4-символьный short_id обрезается `REGEXP_REPLACE(title, ' [A-Z0-9]{4}$', '')` — ID уже дублируется в description мелким текстом.

### `transaction_items` — разбивка транзакции по устройствам (блок D + история v2)
- **История v2:** детализация теперь и у ПАУЗ/ВОЗОБНОВЛЕНИЙ, не только списаний.
  Колонки `hours INT` (за сколько часов остатка дня списано — pro-rata) и
  `amount_num NUMERIC` (сумма по устройству, ₽; <0 = списание). Пауза в
  `_BULK_BILLING_SQL` пишет ОДНУ транзакцию на юзера («Устройства приостановлены
  (N)») + items на каждое устройство (было по одной транзакции на устройство).
  Возобновление (`maybe_resume_subscription`, `_reactivate_paused_device_prorata`)
  и активация пишут items через `charge_activation(items=...)`. `/api/history`
  и стартовый payload отдают `items` в каждой транзакции (`_attach_tx_items`,
  один запрос на страницу) → ЛК рендерит: одно устройство — детали инлайн,
  несколько — под «Детали (N)» (`_txItemLine`/`toggleInlineDetails`, без fetch).
- Одна строка = одно устройство юзера, участвовавшее в «Списании за день».
- Поля: `transaction_id` (FK), `device_id`/`device_short`/`device_name`,
  `plan_id`/`plan_name`, `price_per_day`. `device_name`/`plan_name`/
  `price_per_day` — денормализация: если тариф позже переименовали
  или устройство удалили, historical view остаётся стабильным.
- Пишется одним CTE в `stores/billing.py` вместе с основной транзакцией
  (`inserted_charged` RETURNING id → `inserted_items` JOIN devices JOIN
  plans). ON DELETE CASCADE — orphan-строк не остаётся при force-delete
  админом.
- Читается endpoint'ом `GET /api/transaction/{id}/items` (auth: cookie
  session, 404 на кросс-юзер). В ЛК на карточке «Списание за день»
  кнопка «▸ Детали» разворачивает список; результат кэшируется в
  `txnDetailsCache` JS-объекте (повторные клики не делают fetch).

### Partial billing (частичное списание, `devices.is_paused`)
Раньше `stores/billing.py` работал по принципу «всё или ничего»: если
`balance < daily_cost` (суммы за ВСЕ устройства), не списывал ничего и
останавливал весь ЛК. Баг: юзер с 4 устройствами × 3.33₽ и балансом 10₽
терял все 4, хотя хватало на 3.

**Новая логика (cumulative-fit от старых к новым):**
- Устройства сортируются по `created_at ASC`. Считается cumulative-sum
  цен; первые N, чья сумма ≤ баланса, — активны, остальные (новейшие) —
  приостанавливаются (`is_paused=TRUE`).
- Пример: 4×3.33, баланс 10 → активны 3 (9.99₽ списано), 4-е на паузу,
  баланс → 0.01. Следующий день: 0.01 < 3.33 → не хватает даже на
  старейшее → `keep_count=0` → **полный стоп** (`subscription_stopped=TRUE`,
  все устройства disable через `stop_subscription_xray_disable`).
- Единый источник правила — `billing.fit_device_count(prices, budget)`
  (та же логика в SQL `_BULK_BILLING_SQL` и в
  `users_store.maybe_resume_subscription`). Тесты: `tests/test_partial_billing.py`.

**Статус-бейдж ЛК — три состояния** (`_render_status_badge`/`_render_expires_badge`,
`sub_status` в `_render_cabinet_response`): `active` (зелёный «Активен») /
`warning` (жёлтый «Пополните баланс» — `days_left <= 1` при наличии устройств
ИЛИ есть приостановленные) / `stopped` (красный «Остановлен» —
`subscription_stopped=TRUE`). Раньше был бинарный active/stopped — при
`balance < daily_cost` до полуночного cron показывал зелёный, что вводило в
заблуждение.

**Объявления подписки (announce) — 3 приоритета:** (0) стоп/пауза/HWID-блок —
`announce_override` на отдельных путях `/sub` (перекрывает всё); (1) **собственное
объявление ТАРИФА** — колонка `plans.announce TEXT`, правится в карточке тарифа
(поле «Объявление в подписке»); (2) общее `bot_messages.subscription_announce`
(fallback). `get_subscription` резолвит `sub_announce = plan.announce or None` →
`_build_sub_response(announce_override=…)`; пусто → общее. Кэшируется в
`sub_cache` (ключ `announce`), TTL 60с.

**subscription-userinfo header (клиент показывает «X из Y ГБ» + дату):**
`_build_sub_response(total_bytes,used_bytes)` — квота обход-тарифа
(`device_service.bypass_quota_bytes`) и потраченное (обновляется на /sub-miss,
кэш 60с). `expire` = `d.expires_at` (бонус/месячное устройство — свой срок,
стекается с промо-днями) либо `u.subscription_expires_at`. total=0 → безлимит.
Поля `total_bytes`/`used_bytes`/`announce`/`expires_at_unix` лежат в `sub_cache`.

**Колонки `devices`:** `is_paused BOOLEAN DEFAULT FALSE`, `paused_at TIMESTAMP`,
`auto_renew BOOLEAN NOT NULL DEFAULT TRUE` (F3 автопродление),
`delete_on_expiry BOOLEAN NOT NULL DEFAULT FALSE` (отложенное удаление активной
оплаченной подписки — удаляется в биллинге по истечении оплаченного периода; partial
индекс `idx_devices_delete_on_expiry`).
Приостановленное устройство: disable в 3x-ui (`pause_devices_xray_disable`,
bulkDisable) + `/sub` отдаёт stub с announce `subscription_paused_announce`
(2 фейковых vless на 127.0.0.1) вместо реального конфига + в ЛК бейдж
«На паузе» (янтарный, `d.is_paused` в device-list JS). Более старые
устройства того же юзера работают штатно.

**Транзакции billing.py:** `Списание за день (частично)` (за активные
устройства, если часть на паузе), `Устройство приостановлено` (amount=0,
per-device), плюс прежние `Списание за день` / `Подписка остановлена`.

**Resume (`maybe_resume_subscription`) — при пополнении/правке баланса:**
теперь работает и для полного стопа, и для partial. Восстанавливает
устройства от старых к новым, пока хватает баланса; не поместившиеся
помечает `is_paused=TRUE` + bulkDisable (закрывает щель «снят stopped, но
xray-клиент disable»). Раньше при partial-паузе устройство никогда не
возвращалось на пополнении — исправлено.
⚠️ **При `DEFERRED_ACTIVATION_ENABLED` этот путь ВЫКЛючен** — возобновление
перенесено с пополнения на первый `/sub` (`device_service.resume_device_on_sub`),
`maybe_resume_subscription` тогда делает только `recalc_expires_at`. См. раздел
«Ленивая активация подписки» → «Возобновление паузы/стопа — тоже по `/sub`».

**⚡ xray-часть резюма — В ФОНЕ (arq `provision_resume`), не в вебхуке (окт-2026, масштаб 100к).**
Платёжный вебхук (`api_payment_webhook` → `apply_payment_status` → `add_balance` →
`maybe_resume_subscription`) РАНЬШЕ держал синхронный HTTP-фан-аут на все ноды (bulkEnable
помещающихся + bulkDisable + месячный reset&carry) прямо в обработчике запроса — на 100к это
боттлнек (ответ 200 ждёт N нод). Теперь `maybe_resume` и `_reactivate_paused_device_monthly`
делают ТОЛЬКО БД (баланс/списание/`is_paused`/`expires` — источник правды) синхронно, а
xray-провижн (enable/disable по device_id + месячный reset&carry) ставят фоновой
`device_service.enqueue_resume_xray` → arq-джоба `provision_resume` (`workers/arq_worker.py`,
исполняет `device_service.apply_resume_xray`). Так же вынесены и кнопочные пути
(`_reactivate_paused_device_monthly`/`_reactivate_paused_device_prorata`). Ноды
досинхронизируются за ~секунду; `/sub` и так читает БД.

**Post-commit-гарантия без протягивания ops (окт-2026).** enqueue стоит ВНУТРИ транзакции
-инициатора (`apply_payment_status`→`add_balance` оборачивают `maybe_resume` в одну tx —
атомарность денег не ломаем, протягивать ops через 10+ вызывающих `add_balance` на денежном
пути рискованно). Чтобы джоба не тронула ноды по ОТКАТИВШЕЙСЯ tx, она **DB-verify**:
`apply_resume_xray` читает АКТУАЛЬНОЕ состояние БД и действует только по нему
(`_filter_resume_ops_by_state` — чистая, тест: enable лишь по `is_paused=False`, disable лишь
по `is_paused=True`, reset лишь по активным месячным). Плюс enqueue с отсрочкой
`_RESUME_XRAY_DEFER_SEC=3с` → воркер берёт задачу уже ПОСЛЕ коммита (коммит — мс), не читает БД
до него. Итог: tx закоммитилась → джоба применит; откатилась → БД прежняя → джоба no-op. Это
строже наивного «enqueue после commit» (переживает и краш между commit и enqueue — чинит
reconcile). Фолбэк: enqueue не удался (Redis лёг) → ИНЛАЙН на том же коннекте (видит свои же
изменения — провижнит верно). per-server сбои enable → retry-mesh (`xray_pending_ops`), общий
бэкстоп — reconcile. Идемпотентно. Тест — `tests/test_resume_xray_defer.py`.

**🧠 Аудит памяти (окт-2026) — FSM бота переведён на RedisStorage.** Был
`Dispatcher(storage=MemoryStorage())`: aiogram v3 MemoryStorage — in-process
`defaultdict`, куда запись создаётся на КАЖДОГО юзера, тронувшего бота, и НИКОГДА не
удаляется (даже после `clear()`), + не шарится между инстансами, + теряется на рестарте →
рост RAM с кумулятивным числом юзеров. Теперь `bot._build_fsm_storage()` → `RedisStorage`
(db `REDIS_DB_BOT_FSM=4`) с `state_ttl=data_ttl=BOT_FSM_TTL_SEC` (6ч): заброшенные flow-стейты
сами протухают (bounded), шарятся, переживают рестарт. Fallback на MemoryStorage, если
Redis недоступен (бот не падает).

**ГЛАВНАЯ находка аудита — НЕ утечка, а базовый размер: `import aiogram` ≈ 408 МБ (окт-2026,
починено bump'ом pydantic).** По per-process RSS на проде `sihabot` держал ~460 МБ — и сразу
после рестарта столько же, значит это не рост со временем, а постоянный baseline импорта.
Профилировка: `import aiogram` (bare `__init__`) = +408 МБ на pydantic **2.9.2** — он строит
schema-валидаторы всех ~1000 Telegram-моделей на импорте и держит в RAM. Фикс: pydantic
**2.13.5** (2.10+ строит схемы ЛЕНИВО, deferred) → `import aiogram` **149 МБ**, процесс sihabot
**~460→~192 МБ**, `api.web` **~136→~64 МБ**. aiogram допускает `pydantic<2.14`, fastapi 0.115.6
совместим, вся тест-сюита (1047) зелёная. Экономия ~250 МБ на боте + ~70 на web + меньше на
admin/worker — критично на 4 ГБ и для мульти-инстанса на 100к. `pydantic==2.13.5` в
requirements; деплой — `venv/bin/pip install -r requirements.txt` + рестарт ВСЕХ siha-сервисов.

Остальной код-ревью на утечки чист: Prometheus-лейблы bounded (enum'ы; `xray_*`/
`bot_actions_total` вообще не эмитятся), rate-limit и sub_cache — Redis (не in-memory),
module-кэши keyed по server-id/TTL, httpx-клиенты — синглтоны (`core/http_client`) либо
`async with`, нет `lru_cache`, per-request `create_task` на /sub завершаются и GC'атся,
Redis 2 МБ / Postgres 82 МБ (не при чём). Остаточный медленный рост — нормальный RSS-creep
долгоживущих Python-процессов (периодический рестарт; у sihabot — `RuntimeMaxSec=7d` drop-in).

**МЕСЯЧНЫЕ (`billing_period='month'`, СВОБОДА/обход) — отдельная модель возобновления
(окт-2026).** НЕ идут в подневной cumulative-fit resume (`billing.resume_billable` держит
их вне него: `price_per_day=0` «влезал» в любой бюджет → воскресали бесплатно). Единая
операция «месячное продление» (`device_service._reactivate_paused_device_monthly`): списать
месяц по сетке ТАРИФА (`bypass.monthly_resume_price(user_count, price_tiers)` — чистая, тест;
цена только из `price_tiers`, 3-й арг глобальной сетки опционален и игнорируется),
`expires_at=next_monthly_expiry(skip_first_day)` (исключаем день активации),
un-pause + снятие `subscription_stopped`, **reset&carry квоты** на origin
(`device_service.reset_and_carry_origin_quota` — та же `bypass.carry_bonus_gb`, что
`sihabypass._reset_and_carry`: сброс used + перенос докупленного ГБ за вычетом перерасхода;
per-device IO-обёртка, batch — у воркера) + xray enable. `set_ar=True` (тумблер
автопродления) → включить автопродление; `set_ar=False` (/sub-резюм `resume_device_on_sub`)
→ автопродление не трогаем. Требует баланс ≥ месяца (`InsufficientBalanceError`).

Пути возобновления месячного:
- **✓автопродление, при пополнении — МГНОВЕННО.** `maybe_resume_subscription` первым проходом
  зовёт `device_service.resume_monthly_devices_on_topup` (от старых к новым, бюджет делится
  последовательно; `bypass.monthly_resume_on_topup` — цена>0 и баланса хватает; СВОБОДА
  `price≤0` НЕ воскрешаем) ДО подневного cumulative-fit (уменьшает баланс → подневные видят
  остаток). Плюс backstop — `sihabypass` раз в сутки.

**Пробные/промо/подарочные (prepaid — будущий `expires_at`) НЕ списываются на топап
(окт-2026 fix).** `maybe_resume_subscription` раньше включал prepaid-устройства в подневной
cumulative-fit → при `subscription_stopped` пополнение списывало за них pro-rata сразу
(«клиент добавил пробное, пополнил — деньги списались, триал стал платным»). Теперь чистая
`billing.drop_prepaid_on_resume(devs, now)` (тест=бой) убирает устройства с `expires_at > now`
из кандидатов на resume — ЗЕРКАЛО prepaid-гейта подневного биллинга (`_BULK_BILLING_SQL`:
`expires_at IS NULL OR expires_at <= NOW()`). Prepaid активны и оплачены (бесплатны) до срока:
баланс юзера остаётся на месте до конца триала; конверсия в тариф-приёмник
(`bonus_convert_plan_id`) — ТОЛЬКО по истечении (cron `sihabonus`/подневной backstop), не на
пополнение. Касается и пробного, и промо/подарочного (все с `is_bonus`/будущим expires_at).
- **✗автопродление — возврат ТУМБЛЕРОМ автопродления** (`set_auto_renew` → разовое месячное
  продление + включение автопродления). ⚠️ Отдельная кнопка «Возобновить» УБРАНА (окт-2026):
  `device_service.show_resume_button(...)` теперь ВСЕГДА возвращает False (как лишняя и как
  вектор double-charge при ленивой активации). Вернуть для месячных ✗автопродления — правка
  `show_resume_button`. `resume_device`/`dev:resume`/`POST /api/device/resume` оставлены легаси,
  но из UI не вызываются.

Тексты списания в боте/ЛК/эндпойнте берут `res["span"]` («за месяц»/«за остаток дня»);
подсказка на кнопке ЛК (`resume-note`) переключается по `isMonthly`. Тесты —
`test_bypass.py::test_resume_price_*`/`test_resume_on_topup_*`,
`test_device_status_dots.py::test_resume_btn_*`.

**Аудит для rollback:** `stop_subscription_xray_disable` пишет
`action='billing_xray_disable'`, `pause_devices_xray_disable` —
`action='billing_xray_pause'` (details.emails/servers/device_ids). Оба
фильтруют `is_paused=FALSE` (уже приостановленные не переотключаются, чтобы
rollback полного стопа не «воскресил» легитимно приостановленное).
`scripts/rollback_billing.py` читает оба action'а: enable emails + снимает
`is_paused` у затронутых device_ids.

**Pro-rata (посуточное списание за остаток дня, `stores/prorate.py`, флаг
`PRORATE_ENABLED=true`).** Биллинг в 00:00 списывает за ПОЛНЫЙ день; при
активации устройства В СЕРЕДИНЕ дня берём плату только за остаток — по ПОЛНЫМ
часам до полуночи (`full_hours_until_midnight`: 12:00→12, 12:01→11), округляя
ВНИЗ до `PRORATE_ROUND_STEP=0.10` (`floor_to_step`; 2.19→2.10). Формула —
`prorate_amount(daily_price, now)`. Списание — `users_store.charge_activation`
(обёртка над `charge_balance` main→bonus + запись `transactions` type=expense).
Точки: (1) `device_service.add_device` — гард стал ЛЁГКИМ (требуем баланс только
за pro-rata нового устройства, не за полный день всех; `InsufficientBalanceError`
несёт pro-rata сумму), списываем за остаток дня, `maybe_resume` НЕ зовём (он бы
пере-оценил fit по полной цене и приостановил только что оплаченное устройство —
вместо этого снимаем `subscription_stopped` напрямую); (2)
`maybe_resume_subscription` — списываем Σ pro-rata за устройства, СТАВШИЕ активными
на пополнении. Набор — чистая `billing.devices_to_charge_on_resume(was_stopped,
fit_ids, resumed_ids)`: при ГЛОБАЛЬНОМ стопе (`subscription_stopped=TRUE`) — ВСЕ
поместившиеся `fit_ids` (раньше была поблажка: остаток дня бесплатно — **убрана**
сен-2026); при partial — только вышедшие из `is_paused` (`resumed_ids`). Устройства
`auto_renew=FALSE` не трогаются (отфильтрованы в выборке; ручной стоп автопродления
= бесплатно, как и просили). Ретро-списаний нет (только остаток текущего дня).
Инвариант: pro-rata ≤ полная дневная ≤ total, в минус не уходим. Устройство активно до
ближайшего 00:00, там — обычный полный биллинг.

**Добавление устройства в ЛК — создание ОТЛОЖЕНО до выбора приложения + подтверждение
(окт-2026).** Раньше `generateDevice(os)` создавал устройство (и списывал) сразу при
выборе ПЛАТФОРМЫ, потом открывался выбор приложения — абонент, бросивший на экране
приложения, получал созданное+оплаченное устройство (+мелькала рудиментарная модалка
«Генерируем ключи»). Теперь при `APP_PICKER_ENABLED`: выбор платформы только запоминает
`_pendingAdd={os,name,planId,userCount}` и открывает выбор приложения (`openAppPicker(null,…)`,
device_id ещё нет); реальное создание — в `selectApp` → `_confirmAndCreateDevice`: сперва
модалка-подтверждение (`uiConfirm`, кнопка «Добавить») с **тарифом, ставкой ₽/день и суммой
списания сейчас**, и только на «Добавить» → `POST /api/device/add` → ссылка под выбранное
приложение. Гард `_addInFlight` от двойного создания; `insufficient_balance` → `openTopupModal`.
Числа берём с сервера: `GET /api/device/add_quote?plan_id&user_count` (read-only, ничего не
создаёт) → чистая `device_service.add_quote` (зеркало ветки `required` в `add_device`: месячный —
цена по сетке тир×user_count; подневный — pro-rata за остаток суток ПО ВРЕМЕНИ СЕРВЕРА, чтобы
совпало с реальным списанием). Тест — `tests/test_prorate.py::test_add_quote_*`. `APP_PICKER_ENABLED=
False` сохраняет старый путь (создать сразу + показать ключ). Trial/partner-флоу не затронуты
(там устройство бесплатное/создаётся раньше, app-picker с реальным device_id).
**В БОТЕ (`bot/bot.py`) — тот же отложенный флоу (окт-2026):** после выбора тарифа/числа
пользователей — не `_create_device_and_finish`, а `_offer_app_pick` (выбор приложения через
`_app_picker_kb(os,"new")`, FSM-стейт `AddDevice.waiting_confirm`). `cb_app_select` при
`device_id=="new"` → `_confirm_deferred_add`: экран подтверждения (тариф + сумма через
`add_quote`) с кнопками «✅ Добавить» (`dev_addok`) / «« Другое приложение» (`dev_addpickback`) /
«❌ Отмена» (`dev_addcancel`). Создание — только в `cb_add_ok` (чистит FSM РАНО — гард от
двойного тапа), затем экран выбранного приложения. Trial/partner в боте не затронуты.

**«Остаток подписки» при нулевом списании — «неопределено» (не «без ограничений»).**
`utils.format_subscription_left(DAYS_INFINITE)` теперь возвращает «неопределено» (ЛК + бот,
единый источник): «без ограничений» вводило в заблуждение — у бонус/пробного устройства
есть срок истечения, просто баланс не списывается. Тест — `test_cabinet_status`.

**Смена тарифа — только на СТАРШИЙ (дороже) + pro-rata доплата.**
`change_device_plan`: `prorate.is_downgrade(old, new)` → на младший тариф нельзя
(ошибка «создайте новое устройство»); равная цена — не даунгрейд. При апгрейде
АКТИВНОГО устройства списываем pro-rata разницу `(new−old)×часы/24` за остаток
дня (paused — без списания, новая цена вступит в 00:00); требуем баланс ≥ доплаты
(иначе `InsufficientBalanceError`). Пикеры (бот `cb_dev_plan_pick`, ЛК
`populatePlanSelect`) показывают только тарифы дороже текущего.
Тесты: `tests/test_prorate.py`.

**Автопродление (F3, `devices.auto_renew BOOLEAN DEFAULT TRUE`).** Устройство с
`auto_renew=FALSE` НЕ продлевается: в ближайший биллинг (00:00) выключается
(`_BULK_BILLING_SQL` CTE `norenew_off` → `is_paused=TRUE` + xray bulkDisable +
транзакция «Устройство отключено», БЕЗ списания и БЕЗ notify_devices_paused;
исключено из бюджетного cumsum через `AND auto_renew=TRUE` в `device_price`).
`maybe_resume_subscription` НЕ авто-возобновляет `auto_renew=FALSE` устройства
(фильтр в devs-запросе) — включает только тумблер. `device_service.set_auto_renew`:
выкл → просто флаг (доживает до 00:00); вкл выключенного устройства →
реактивирует СРАЗУ (un-pause + xray enable + pro-rata за остаток дня, требует
баланс). UI: бот `dev:view` кнопка «🔁 Автопродление: ✅/❌» (`dev:autorenew:<id>`),
ЛК тумблер в manage-modal (`POST /api/device/autorenew`). Правило биллинга —
чистая `billing.device_billing_action` (зеркало SQL, тест
`tests/test_partial_billing.py`).

**Отложенное удаление активной оплаченной подписки (`devices.delete_on_expiry`,
окт-2026).** Защита импульсивного удаления: клиент купил подписку и сразу удалил —
терял оплаченный период. Теперь «Удалить» решается чистой
`device_service.delete_decision(is_paused, activated)`:
- **immediate** — на паузе (деньги не списываются) ИЛИ не активирована (pending,
  `activated_at IS NULL`): удаляем СРАЗУ (`delete_device`), терять нечего;
- **deferred** — активная оплаченная: `request_delete` ставит `auto_renew=FALSE` +
  `delete_on_expiry=TRUE` и НЕ трогает xray — подписка доживает оплаченный период
  (сутки/месяц) и удаляется в биллинге:
  - ПОДНЕВНАЯ — в `run_billing` (00:00): CTE `norenew_off` ИСКЛЮЧает
    `delete_on_expiry` (не паузит), после прогона отдельный SELECT активных
    подневных `delete_on_expiry` → `delete_device` поштучно (xray + снапшот + история);
  - МЕСЯЧНАЯ — в `sihabypass` (05:00): `bypass.plan_monthly_actions` при истечении
    отдаёт `action='delete'` (вместо `expire`), воркер зовёт `delete_device`.
Сброс флага — `set_auto_renew` (оба тумблера) и `_reactivate_paused_device_*`:
явное включение автопродления / возобновление ОТМЕНЯЕТ запланированное удаление;
ручное выключение автопродления (тумблер, без «Удалить») флаг НЕ ставит → обычная
пауза в конце периода. Текст подтверждения — `delete_confirm_prompt(is_paused,
auto_renew, billing_period, activated)` → `(text, offer_disable_autorenew, deferred)`:
месячная «до конца месяца», подневная «до конца суток», «будет удалена автоматически
после истечения оплаченного периода». UI: бот `cb_dev_del_confirm`/`cb_dev_del_apply`
(кнопка «🗑 Удалить в конце периода» при deferred) + карточка `_device_view_text`
(«удалится после истечения оплаченного периода»); ЛК `deleteConfirmText`/
`deleteCurrentDevice` (`POST /api/device/delete` → `{deferred, msg}`) + бейдж карточки
«🗑 удалится после оплаченного периода». Чистые `delete_decision`/
`device_billing_action(delete_on_expiry=)`/`plan_monthly_actions` (action `delete`) —
тесты `test_delete_confirm.py`/`test_partial_billing.py`/`test_bypass.py`. Частичный
индекс `idx_devices_delete_on_expiry` (WHERE delete_on_expiry) — дешёвый ежедневный
SELECT помеченных.

**Кнопка «Возобновить» на приостановленном устройстве (партия #7).** Сценарий:
ночью partial billing остановил устройство (не хватило на все), но на pro-rata
за остаток дня баланса хватает — раньше юзер мог только ДОБАВИТЬ новое устройство
(тоже pro-rata), а вернуть старое — нет. Теперь `device_service.resume_device`
(un-pause + pro-rata + xray enable) через общий `_reactivate_paused_device_prorata`
(выделен из `set_auto_renew`; дополнительно снимает `subscription_stopped`).
`InsufficientBalanceError` при балансе < pro-rata. UI: бот `dev:resume:<id>`
(`_device_actions_kb` первым рядом), ЛК `POST /api/device/resume` + кнопка в
manage-modal. Кнопка видна ТОЛЬКО при `is_paused AND auto_renew` (пауза от
выключенного автопродления → тумблер автопродления, не вторая кнопка). Гарды —
`tests/test_device_resume.py`. Также: в списке устройств бота
(`_render_devices_list`) статус-префикс по общей двухуровневой модели
(`device_service.device_display_status`/`device_status_dot`): `🟢` активно /
`🔴` глобальный стоп или partial-пауза от нехватки / `⏸` ручная пауза
(auto_renew=FALSE). Заголовок списка — «активно X из Y» (было «(N)»).
Регрессии сен-2026 (`tests/test_device_status_dots.py`): (1) при глобальном
стопе (`users.subscription_stopped=TRUE`) устройства НЕ is_paused и показывались
`🟢` — теперь красятся `🔴`; (2) точка главного меню (`menu_status_dot`)
зажигала `🟡` из-за ручных пауз — теперь `🟡` только при partial-паузе от
нехватки средств, ручная пауза тревогой не считается. В ЛК счётчик устройств —
тоже «Активно X из Y» (активно = не глобальный стоп и не на паузе).

### Auto-delete (устройства + soft-delete юзеров)
- Воркер `workers/auto_delete.py`, systemd-таймер `sihaautodelete.timer` (03:30 МСК, oneshot). Категория задачи — best-effort/оптимизация, не биллинг: задержка нескольких часов допустима.
- Задача проходит всю базу SQL-запросами кандидатов (`stores/auto_delete.py`), никаких per-user счётчиков — линейная нагрузка на 50k+ юзеров.
- **Устройства.** ЛК юзера остановлен ≥`AUTO_DELETE_DEVICE_LK_STOPPED_DAYS` (14 по умолчанию) → все его устройства снимаются с VPN-панелей и удаляются из БД тем же путём что кнопка «удалить» в модалке админа (`users_store.delete_device` + `xray_api.remove_client_by_email` + `sub_cache.invalidate_device` + `xray_retry.enqueue_op` при фейле). За 48ч и 24ч до deadline юзер получает `auto_dev_warn` (TG + email-promo + ЛК-inbox), дедуп в `notification_log` по `ref_key=devauto-{48|24}h-{stopped_date}` — при восстановлении и повторной остановке дата обновится, warn'ы отправятся заново.
- **Простаивающие устройства (ЛК активен).** Отдельная фаза `notify_unused`: устройство неактивно ≥`AUTO_DELETE_DEVICE_UNUSED_NOTIFY_DAYS` (7) → уведомление `auto_dev_unused`. Само устройство НЕ удаляется. Cadence — недельная (`ref_key={device_id}-{iso-week}`). **Текст/кнопка ПО ПЕРИОДУ (окт-2026):** ПОДНЕВНАЯ → «списывается {price}₽/день, удали кнопкой ниже» (`dev:del:`); МЕСЯЧНАЯ → «списание раз в месяц, отключите автопродление, чтобы не списалось за следующий месяц» (кнопка `dev:arenoff:`) — у месячной `price_per_day=0` → «0₽/день» вводил в заблуждение (жалоба). Месячную с УЖЕ выключенным автопродлением НЕ шлём (`notifications.should_notify_unused` + зеркальный SQL-фильтр `_SQL_UNUSED_DEVICES`: `NOT (billing_period='month' AND auto_renew=FALSE)` — не тащим из БД). Чистые `notifications.should_notify_unused`/`unused_notification_kind`/`unused_month_keyboard` (тест `tests/test_notify_topup_kb.py`); bot_messages-ключи месячного текста — `auto_dev_unused_month_tg`/`_subj`. Метрика активности: `last_active = COALESCE(GREATEST(last_/sub, last_traffic_snapshot_with_delta>0, devices.last_online_at), created_at)` — **три** сигнала. `subscription_telemetry` может быть подрезана (`SUB_TELEMETRY_MAX_ROWS=50k`, trim по id), а клиент может месяцами не дёргать `/sub` (кеширует локально) при активном использовании — тогда правдивая метрика это трафик из `device_traffic_snapshots`. **Третий сигнал (сен-2026): `devices.last_online_at`** — панельное «Был в сети» из `POST /panel/api/clients/lastOnline` (unix ms), которое часовой `traffic_collector` пишет в БД (`xray_api.get_last_online` → `last_online_updates`, обновление только вперёд/по максимуму среди панелей; `last_online_ms_to_dt`: 0=никогда, эвристика ms/s). Ловит **факт подключения** (хендшейк), даже без трафика и без `/sub` → убирает ложные «устройство давно не подключалось» у тех, кто коннектится, но почти не льёт байты. Флаг `TRAFFIC_TRACK_ONLINE` (дефолт True; старая панель без эндпоинта → fail-soft пусто). Тесты — `tests/test_last_online.py`.
- **Отдельное уведомление «пополнил, но устройство >суток не в сети»** (сен-2026,
  НЕ трогает 7-дневный notify_unused). `workers/notify_topup_idle.py` +
  `sihanotify-topup-idle.timer` (11:20). Только пополнявшим
  (`transactions.type='income'`), у кого есть устройство с `last_online_at`
  старше 24ч или NULL (и созданное >24ч назад). Тайминг «через сутки после
  пополнения» = окно последнего пополнения `[24ч,48ч)` назад → при суточном
  запуске ровно одно уведомление на пополнение. **Шлётся ПО-УСТРОЙСТВЕННО**
  (кандидаты не агрегируются на юзера): одно компактное сообщение на устройство
  + inline-кнопка «🗑 Удалить устройство» (`topup_idle.topup_idle_keyboard` →
  callback `dev:del:{id}`). Дедуп на пару пополнение×устройство
  (`ref_key=topupidle-<время пополнения>-<device_short>`). Кнопка ведёт в
  штатный подтверждающий экран бота (`cb_dev_del_confirm`), который даёт
  ВЫБОР: «🗑 Удалить (в конце периода при deferred / сейчас при immediate)»
  (`dev:delok:` → `device_service.request_delete`) или «🔁 Отключить автопродление»
  (`dev:arenoff:` → `device_service.set_auto_renew(...,False)`: подписка доживает
  оплаченный период и встаёт на паузу, сохраняется). **Отложенное удаление
  (окт-2026):** активную оплаченную подписку `request_delete` НЕ удаляет сразу
  (`delete_on_expiry`, см. блок «Отложенное удаление» выше), pending/паузу — сразу.
  **Текст — СТАТУС/ПЕРИОД-ЗАВИСИМЫЙ** — чистая `device_service.delete_confirm_prompt(
  is_paused, auto_renew, billing_period, activated)` → `(text, offer, deferred)` (тест
  `tests/test_delete_confirm.py`), общая для бота и зеркалится в JS ЛК
  (`deleteConfirmText`): НА ПАУЗЕ / не активирована → короткий вопрос (immediate);
  активная → «оплачено до конца {суток|месяца}, удалится автоматически после истечения
  периода»; активная+автопродление ВКЛ → плюс предложить выключить автопродление.
  Выборка —
  `stores/topup_idle.py` (`topup_idle_candidates` + чистые
  `topup_idle_ref_key`/`topup_idle_keyboard`, тест `tests/test_topup_idle.py`),
  отправка — `notifications.notify_device_topup_idle` (bot_messages `topup_idle_tg`/
  `topup_idle_subj`, шаблон теперь `{device_short}`). Флаги
  `NOTIFY_TOPUP_IDLE_ENABLED` (дефолт False=dry-run),
  `NOTIFY_TOPUP_IDLE_IDLE_HOURS`/`_TOPUP_MIN_HOURS`/`_TOPUP_MAX_HOURS`. Разовый
  прогон по всем пополнявшим (окно off, отправка force) —
  `scripts/notify_topup_idle_once.py` → `sihabackfill@notify_topup_idle_once`.
- **Юзеры (soft-delete).** Все три условия одновременно: `is_inactive=TRUE` (бот заблокирован — `bump_broadcast_failure`/`mark_inactive`), `balance < MIN(price_per_day активных публичных тарифов)` (не 0! — юзер после первого пополнения обычно имеет копейки/бонусы, `= 0` практически не срабатывает; fallback `config.PRICE_PER_DEVICE`), `MIN(days_since_inactive_since, days_since_subscription_stopped_at) ≥ AUTO_DELETE_USER_INACTIVE_DAYS` (30). Удаление через `users_store.soft_delete_user` (тот же путь что режим 1 «soft» в модалке админа): `is_deleted=TRUE`, `tg_id` и `bonus_given` сохраняются (welcome-бонусы повторно не выдадутся). Warn'ы за 48ч/24ч — `auto_user_warn` (TG best-effort + email + ЛК-inbox), `ref_key=useauto-{48|24}h-{iso-week}`.
- **Feature-flags:** `AUTO_DELETE_DEVICES_ENABLED=false` и `AUTO_DELETE_USERS_ENABLED=false` (оба дефолт `false`). При выключенных — dry-run: воркер проходит выборки и логирует «удалил бы X устройств / Y юзеров», уведомления не шлёт, ничего не трогает. Включать по одному после проверки dry-run.
- **Аудит:** каждое реальное действие → `audit_log` с `who='auto_delete'`, `action='device.auto_delete'` / `user.auto_soft_delete`. Ошибка на одном юзере/устройстве изолирована в try/except, весь проход не падает.

### Retention / cleanup (workers/cleanup.py, sihacleanup.timer)
- Ежедневный воркер в **04:00 МСК** (после sihaautodelete 03:30). Категория — обслуживание, не биллинг: задержка часов допустима.
- **Удаляет старше N дней** (`CLEANUP_RETENTION_DAYS=60` по умолчанию) из: `device_traffic_snapshots`, `notification_log`, `audit_log`, `subscription_telemetry`, `device_ip_log`. Батчами по `CLEANUP_BATCH_SIZE=10000` через `WHERE ctid IN (SELECT ctid ... LIMIT $2)` — без локов на всю таблицу.
- **Таблица `notifications` (колокольчик ЛК)** — отдельным горизонтом `NOTIFY_INAPP_TTL_DAYS=14` (не общий retention): удаляем только системные (`created_by='system'`: balance/devices_paused/nudge/авто-удаление) старше TTL; `notification_views` уходят каскадом (FK). Ручные admin-кампании (`created_by='admin'`) НЕ трогаем. Раньше эта таблица не чистилась вовсе → системные personal-уведомления копились навсегда (и админ-список «Уведомления в ЛК» рос). Вместе с TTL в `notify_personal` (`expires_at=now+TTL` по умолчанию) колокольчик теперь и гаснет у юзера, и выметается из БД.
- **НЕ трогает:** `transactions` (история юзера в ЛК/боте), `payments` (финансы), `devices_history` (админская история удалений).
- **Архив трафика:** перед DELETE'ом `device_traffic_snapshots` агрегирует `SUM(delta_up/down_bytes) GROUP BY device_id` и прибавляет в `devices.lifetime_traffic_up_bytes` / `lifetime_traffic_down_bytes` (BIGINT, DEFAULT 0). Сумма не теряется — MV `user_traffic_total` читает `SUM(recent snapshots) + SUM(archived lifetime)`, юзер продолжает видеть «всего X ГБ» в админке.
- **REFRESH MV `user_traffic_total`** перенесён сюда из `traffic_collector` — раз в сутки вместо каждых 30 мин. На 50k юзеров без retention это был full-scan миллиардов строк каждые полчаса; теперь после cleanup таблица максимум ~420M строк, REFRESH идёт секунды.
- **Feature-flag `CLEANUP_ENABLED=false`** по умолчанию → dry-run: только `SELECT COUNT(*)` и лог «удалил бы X строк из tableY», ничего не трогает. Включать после проверки логов.
- **`collect_traffic` разряжен до каждых 2 часов** (было 30 мин): `cron(hour={0,2,4,6,...,22}, minute={0}, second={45})`. На 50k юзеров записей в БД в 4 раза меньше (12 запусков/сутки вместо 48). Списание в 00:00 не использует трафик — сдвиг снапшота на 2 часа безопасен.
- **httpx-логгер приглушён до WARNING** в `core/config.py` (при импорте): убирает `HTTP Request: METHOD URL "HTTP/1.1 200 OK"` из journal (тысячи строк в час на 50k юзеров).
- **Уровень наших логгеров** — через `LOG_LEVEL` в `.env` (`INFO` дефолт, для дебага можно `DEBUG`; рестарт сервисов подхватит). Только для наших `logging.getLogger("..." )` — httpx/httpcore остаются WARNING всегда.
- **journal retention 3 дня / 500MB** через drop-in `/etc/systemd/journald.conf.d/siha.conf` (`scripts/systemd/journald-siha.conf`): `SystemMaxUse=500M`, `MaxRetentionSec=3day`. Что наступит раньше — то триггерит удаление старых записей. Диск не переполняется даже при INFO-уровне на 50k юзеров.

### Приветствия и welcome-бонус-flow
- Единый стиль приветствий закреплён в `CLAUDE.md` → «Приветствия в сообщениях юзерам». Три ключа в `bot_messages`: `welcome` (для `/start`, с {full_name} и «добро пожаловать в SihaVPN»), `greeting_bonus_reminder` (для 11:05 push, с {full_name}), `greeting_existing` (для остальных уведомлений юзерам, без имени).
- `greeting_existing` шлётся **ОТДЕЛЬНЫМ сообщением ОДИН раз в сутки** перед первым уведомлением-напоминанием, а НЕ приклеивается к каждому пушу (иначе при нескольких уведомлениях за день дублировался). Механика: `notify_user(..., greet=True)` перед TG-отправкой зовёт `stores/notifications._maybe_send_daily_greeting`. Дедуп — **атомарный claim**: `INSERT … greeting_daily … ON CONFLICT (user_id,kind,ref_key) DO NOTHING RETURNING 1` (ref_key=`date.today()`), шлём только если claim выиграл, при фейле отправки claim снимаем → следующий пуш за день повторит. Так убрана гонка `asyncio.gather` (`_phase_notify_unused` шлёт все device-unused конкурентно): у юзера с ≥2 простаивающими устройствами приветствие раньше слалось ДВАЖДЫ — параллельные `_maybe_send_daily_greeting` на разных pooled-conn проходили check-then-act (`already_sent`→оба FALSE→оба шлют). `greet=True` у `notify_nudge_*`, `notify_devices_deletion_warning`, `notify_user_deletion_warning`, `notify_device_unused`. `notify_balance_low`/`notify_devices_paused` приветствие не шлют (как и раньше). Тест: `tests/test_notify_greeting_daily.py`.
- **Простой устройства без завышенного числа.** `notify_device_unused` больше НЕ пишет «не подключалось N дней»: число фактически равнялось ВОЗРАСТУ устройства (сигналы активности вычищаются ретеншеном 30д-окно/60д retention → расчёт откатывался на `created_at`). Теперь дефолт — «💤 Устройство {device_short} давно не подключалось» (`_AUTO_DEV_UNUSED_TG`, email, in-app в `workers/auto_delete.py`). `{days}` в ctx оставлен для обратной совместимости с admin-кастомизированными шаблонами.
- **Кнопка «🏠 Главное меню» в topup-пушах.** `_topup_inline_kb()` — третья кнопка `cmd:main_menu` (ловит глобальный `cmd:`-диспетчер бота). Появляется в `notify_devices_paused` и `notify_balance_low`. Тест: `tests/test_notify_topup_kb.py`.
- **Статус паузы виден в боте и админке.** Бот: `_device_status_label(is_paused, auto_renew)` (bot.py) — «🟢 Активно» / «⏸ На паузе (пополните баланс)» / «⏸ Отключено (автопродление выкл)»; строка в карточке (`_device_view_text`) + префикс «⏸ » в списке (`_render_devices_list`). Тест: `tests/test_device_status_label.py`. Админ-карточка юзера: `get_user_detail` отдаёт `is_paused`/`auto_renew`, `admin_dashboard.js` рисует оранжевый чип «⏸ на паузе».
- Дефолт `welcome` обновляется миграцией `_seed_bot_content`: (а) если текст ещё старый (`_OLD_WELCOME_TEXT`) — сброс на новый дефолт; (б) если админ отредактировал welcome через UI и убрал каноническое приветствие — one-shot **дописывает «универсальное приветствие» сверху** (`UPDATE ... SET text = <приветствие> || E'\n\n' || text WHERE key='welcome' AND position('Ассаламу' in text)=0`, идемпотентно). Кастомный текст админа сохраняется, дублирования «добро пожаловать» нет (используется universal-формулировка «…мир вашему дому и добра!»).

### Bonus reminder (workers/notify_bonus_reminder.py, sihanotify-bonus.timer)
- Ежедневный воркер в **11:05 МСК** (между sihanotify-balance 11:00 и sihanotify-nudges 11:15). Три отправки за жизнь юзера: **дни 1, 4, 11** после регистрации (SQL-окно 24ч для каждого этапа, дедуп через `notification_log.ref_key='bonus-{N}-{created_date}'`).
- Кандидаты: `is_deleted=FALSE AND is_inactive=FALSE AND tg_id IS NOT NULL AND bonus_given=FALSE AND created_at попадает в окно`. Юзеры без TG не считаются — welcome-бонус привязан к TG-каналу.
- Сообщение: приветствие `greeting_bonus_reminder` + тело `bonus_reminder_body` (динамическая сумма `{bonus_subscribe}` из `BONUS_SUBSCRIBE_PROMO` / `BONUS_SUBSCRIBE` по `PROMO_MODE`) + inline-клавиатура зеркальная `bot.subscribe_kb()` («📢 Подписаться на канал» + «✅ Я подписался!» → callback `check_sub_bonus` уже обрабатывается в bot.py).
- `notify_user` расширен параметром `tg_reply_markup: dict|None=None` — обратная совместимость сохранена.
- Feature-flag `NOTIFY_BONUS_REMINDER_ENABLED=false` дефолт → dry-run (логирует «отправил бы X», ничего не шлёт).

### Динамические бонусы в ЛК (реф-блок + TG-attach)
- `_render_cabinet` теперь принимает `promo_mode`, `first_device_bonus`, `welcome_bonus_amount`, `has_welcome_bonus` (последние два — для блока «🎁 Привяжи Telegram»).
- **Реф-блок** «Пригласи друга» рендерится через `ref_promo_headline` / `ref_promo_body` — в Python выбирается ветка:
  - `promo_mode=True AND CPA_FIRST_DEVICE_BONUS_RUB>0` → CPA-текст «за первое устройство друга»
  - иначе → стандарт «за первое пополнение», хвост про revshare-процент показываем только при `REFERRAL_REVSHARE_PERCENT>0`
- **Блок «🎁 Привяжи Telegram — получи X₽»** появляется у `email-only` юзеров которые ещё не получили welcome-бонус (`is_email_only AND not has_welcome_bonus AND welcome_bonus_amount>0`). Кнопка идёт на ту же модалку что «Привязать Telegram» в ⋯-меню (`openLinkTgModal()`). Скрывается автоматически если у юзера уже есть `tg_id` или бонус уже выдан.
- **Идентификатор аккаунта в ⋯-меню** (шапка ЛК): read-only строка «Telegram ID: …» (приоритет) либо «Почта: …», если TG не привязан. Чистая `web._account_identity(tg_id, email)` (TG важнее почты; нет ни того ни другого → строку не рисуем), значения приходят в `_render_cabinet(tg_id=, email=)` из `_render_cabinet_response`, рендер экранируется (`html.escape`), `user-select:all` для копирования в поддержку. Тест `tests/test_cabinet_status.py::test_identity_*`.
- **`notify_nudge_no_balance`** тоже адаптирован под PROMO_MODE — в текстах реф-предложения не показываем «0% с каждого пополнения» когда revshare выключен.

### `audit_log` — админские действия + rollback-source-of-truth
Кто, когда, что сделал. `who VARCHAR` (admin-id или `user:tg_id`), `action VARCHAR`, `target`, `details JSONB`. Индексы: `idx_audit_log_ts(ts DESC)`, `idx_audit_log_action(action, ts DESC)`.

**Actions, которые кладут билллинг/rollback (никакой ручной запуск, только автоматика):**
- `action='billing_xray_disable'`, `who='billing'`, `target=<user_id::text>`, `details={'emails':[...], 'servers':[<active id at time>]}`
  — пишется в `stop_subscription_xray_disable` (`stores/users_store.py`) ДО HTTP-вызова `bulk_toggle_on_all_servers(enable=False)`. Одна запись на юзера (полный стоп ЛК). Фильтр `is_paused=FALSE` — уже приостановленные устройства не переотключаются. Единственный источник правды для `scripts/rollback_billing.py`: он читает WHERE `ts BETWEEN окно` и enable ровно эти emails. Ошибочные эвристики «включить все устройства юзера» исключены.
- `action='billing_xray_pause'`, `who='billing'`, `target=<user_id::text>`, `details={'emails':[...], 'servers':[...], 'device_ids':[...]}`
  — пишется в `pause_devices_xray_disable` при partial billing (приостановка новейших устройств). rollback читает оба action'а и, для pause-записей, дополнительно снимает `devices.is_paused` у `device_ids`.
- `action='billing_xray_enable'`, `who='rollback_billing'`, `target='batch'`, `details={window_from, window_to, emails_count, user_ids}`
  — пишется самим rollback после успешного bulkEnable, для последующего разбора «что и когда откатили».
- После отката соответствующие `billing_xray_disable`-записи получают `details.rolled_back_at=NOW()` (идемпотентно — повторный rollback тем же окном ничего не делает).

### `notification_log` — дедупликация P.2 уведомлений
UNIQUE(user_id, kind, ref_key). Cron `notify_balance.py` шлёт через TG (fallback email если configured + `ENABLE_PROMO_EMAILS=true`).

### `blacklisted_domains` — REG-049 антифрод регистрации
```
domain    TEXT PRIMARY KEY
added_at  TIMESTAMP DEFAULT NOW()
reason    TEXT
```
- Управляется через админку → вкладка «Антифрод» (GET/POST/DELETE `/admin/api/blacklisted_domains`).
- Первый уровень блокировки при регистрации по email. Второй уровень — pip-пакет `disposable-email-domains` (~3000 community-провайдеров, lazy-load через `domain_blacklist.py`).
- Помощник `domain_blacklist.is_blocked_domain(conn, domain) → (bool, reason)`.

### `devices`, `device_traffic_snapshots`, `device_ip_log`, `payments`, `plans`, `tariff_access`, `bot_messages`, `bot_buttons`, `servers`, `xray_pending_ops`, `subscriptions` — стандартные.

### `payments.provider` теперь также `'admin'` (REG-045)
**Выбор способа оплаты у нас (ноя-2026).** Бот и ЛК показывают кнопки способов из реестра реестр **`core/payment_methods.json`** (`{id,title,emoji,provider,code,enabled}`; правится формой **Админка → Платежи → «Способы оплаты»** — вкл/выкл, селект провайдера с автоподстановкой кода, порядок кнопок, добавить/удалить; либо тем же файлом в Файлы; в git только `.example`). `code` — СТРОКА: Platega числом (2/11/13), LAVA словом (sbp/card/sber_pay/mir_pay/mir_card/lava_pay_in), платёж создаётся сразу выбранным методом: Platega — `POST /transaction/process` + `paymentMethod`, LAVA — `POST /business/invoice/create` + `includeService` (подпись `Signature` по сырому телу; вебхук `/api/payment/webhook/lava` → общая обработка `web._process_payment_callback`, та же что у Platega; ключи `LAVA_SHOP_ID`/`LAVA_SECRET_KEY`/`LAVA_WEBHOOK_SECRET` в credstore). Раскатка — `PAYMENT_METHOD_PICKER_USERS` (пусто=никому, `all`=всем, иначе список user_id). `payments.provider` пишется из метода, `meta.method` — его id. Провайдер `lava` в реестре валиден, но вызов ещё не реализован (нет документации) → выбор такого метода даёт ошибку `provider_off`. Чистые `payments.parse_methods`/`method_by_id`/`method_picker_on` (`tests/test_payment_methods.py`).

⚠️ **Потерянный платёж (ноя-2026):** запись в `payments` создаётся ПОСЛЕ успешного ответа Platega, поэтому при обрыве/ReadTimeout ПОСЛЕ отправки (повтор запрещён — был бы второй платёж) транзакция у Platega есть, а у нас нет. Вебхук теперь ВОССТАНАВЛИВАЕТ такую запись из самого колбэка (`PAYMENT_WEBHOOK_SELFHEAL_ENABLED`, hot, деф. True; плательщик — из `payload` «user:<id>», чистая `payments.user_id_from_payload`), иначе оплата такого платежа не начислялась бы. Поиск платежа по ID транзакции/user_id — вкладка «Платежи» (`GET /admin/api/payments?q=`), т.к. без поиска список обрезан последними 100.

При ручном пополнении через админку endpoint `/admin/api/user/topup` создаёт `INSERT INTO payments (provider='admin', status='confirmed', provider_payment_id='admin-<hex>')` и вызывает `users_store.apply_topup_referral_rewards` — та же логика что и Platega webhook. Различать источник можно по `provider = 'admin'` vs `'platega'`.

### Все FK на `users(user_id)` — `ON DELETE CASCADE`
Hard_delete юзера стирает devices/transactions/payments/notifications/identity_history.

### `connection_templates` — «Шаблоны подключений» (эпик ноя-2026)
`connection_templates(id SERIAL PK, name, enabled BOOL DEF TRUE, is_fallback BOOL DEF FALSE,
inbound_json TEXT, fp_rules_json TEXT, client_stream_json TEXT, sort_order INT, created_at, updated_at)` +
`UNIQUE INDEX … (is_fallback) WHERE is_fallback` (одна глобальная fp-fallback-строка).
`inbound_json` — универсальный блоб инбаунда (payload 3x-ui `/panel/api/inbounds/add`);
`fp_rules_json` — грид OS/app→[[fp,вес]]; `client_stream_json` — правка клиентского
`streamSettings` ШАБЛОНА (наследуется инбаундами по `@tpl`, см. ниже). CRUD+чистые —
`stores/conn_templates.py`. Шаблоны
создаются инбаундами НА НОДЕ через 3x-ui API (нода `deploy/apply-templates.sh` или бэкенд-кнопка
«Применить шаблоны»), remark несёт маркер `@tpl<id>`. На /sub uTLS-fp подменяется по UA
устройства (пер-шаблон `@tpl` или глоб-fallback) взвешенным round-robin ПОВЕРХ кэша
(`SUB_FP_PER_DEVICE_ENABLED`, деф. False). Админка — вкладка «Шаблоны подключений»
(`api/admin/conn_templates.py`). См. также фикс «правка инбаунда привязана к типу транспорта»
(`xray_api._override_transport_matches`) и bugfix «скрытый инбаунд id 1» (node-agent
`unhide-inbounds`).

**Правка подключения в ШАБЛОНЕ — резолв по `@tpl` (`SUB_TEMPLATE_CLIENT_STREAM_ENABLED`, hot,
деф. True).** Клиентская правка `streamSettings` задаётся в карточке шаблона
(`connection_templates.client_stream_json`) и применяется к инбаундам этого шаблона по маркеру
`@tpl<id>` — НЕ по транспорту, поэтому два инбаунда одного транспорта, но РАЗНЫХ шаблонов,
получают каждый свою правку (ушёл баг «рандомно выбирает»). У инбаунда — режим
`inbound_host_overrides.client_stream_mode`: `manual` (своя правка, гейт транспорта) / `template`
(от шаблона живьём) / `default` (нода-дефолт) / NULL=легаси (своя-или-шаблон). Чистые —
`conn_templates.resolve_client_stream`/`validate_client_stream_json`/`client_stream_map`; боевой
резолв — `xray_api._effective_client_stream` (карта шаблонов в contextvar). Админка: поле в
карточке шаблона + у инбаунда кнопки «Подтянуть правку шаблона»/«Сбросить к дефолту» + бейдж
источника. Деф. True безопасен (нет правок шаблонов → легаси manual-only). Тесты —
`test_conn_templates`/`test_template_client_stream`.

### Новые таблицы (эпики П.4 / П.6 / П.13 / П.14)
- **`site_content(key, lang, value, title, placeholders, updated_at, updated_by)`** — П.4 i18n. PK(key,lang), CHECK lang IN ('ru','en'). Тексты лендинга/ЛК/модалок; `site_content_store.t(key, lang, **params)` с in-memory кэшем TTL 1h + Redis pub/sub `site_content.invalidate`.
- **`promo_codes(code PK VARCHAR(20), bonus_amount, max_uses NULL=∞, current_uses, expires_at NULL=never, created_at, created_by)`** + **`user_promo_activations(user_id FK CASCADE, code, activated_at, bonus_credited, PK(user_id,code))`** — П.13. Нет FK на `promo_codes.code` (cleanup сохраняет историю активаций). Бонус на `balance_bonus`, cooldown 6h, cron `cleanup_promocodes` 03:20.
- **Smart Routing (П.14):** `server_pools(id, name UNIQUE, description)`, `pool_servers(pool_id, server_id, PK)`, `plan_servers(plan_id, server_id, PK)`, `plan_pools(plan_id, pool_id, PK)`. Все FK ON DELETE CASCADE.
- **Пулы v2 (за `SUB_POOL_V2_ENABLED`/`SUB_LIFELINE_ENABLED`, дефолт OFF; на этом
  проде connection-пулы включены на тест-тарифах).** Гибкие «пулы подключений» +
  пер-пул переопределения подписки. Актуальное состояние (после ревизий сен-2026):

  **Схема (аддитивно, NULL→глобальный конфиг).** `server_pools` +колонки:
  `pool_kind` ('server'|'connection'|'lifeline'|'split', DEFAULT 'server'), `routing_ref`,
  `balancer_strategy`, `observatory_interval`, `observatory_interval_happ`,
  **`observatory_timeout`** (таймаут ping-зонда, NULL→`SUB_JSON_OBSERVATORY_TIMEOUT`),
  `policy_uplink_only`, `policy_downlink_only`, **`sort_order`** (DEFAULT 0 — очередь
  пул-контейнеров в /sub), **`inbound_protocol`** (локальный listener контейнера
  пула, 'mixed'|'hybrid', NULL='mixed'), **`container_json`** TEXT (пер-пул оверрайд
  скелета контейнера — JSON-объект sniffing/log/policy, deep-merge поверх глобального
  `core/container.json`; NULL=нет; см. блок «Редактируемый JSON скелета» ниже),
  **`split_primary`** VARCHAR (ПАРНЫЙ пул: какая сторона первой — 'udp'|'tcp'|токен
  протокола; NULL→глобальный `SUB_SPLIT_PRIMARY_PROTO`). Таблица
  `pool_connections(id, pool_id FK, server_id FK, conn_type, conn_type2, sort_order,
  created_at)` — конкретные подключения connection/lifeline/split-пула (`conn_type2` —
  TCP-сторона ПАРНОГО split-пула, NULL у прочих типов).

  **Пер-пул стратегия балансировщика РЕГУЛЯРНЫХ (server) пулов (окт-2026) — ТЕПЕРЬ
  действует.** Раньше `build_subscription` звал `build_profile` без `overrides`, поэтому
  `balancer_strategy`/`observatory_*`/`container_json` регулярного пула были мертвы (контейнер
  брал глобаль). Проводка достроена: `pool_store.get_server_pools_with_overrides(plan_id)`
  тянет регулярные пулы тарифа с НЕпустым override + их active-серверы; чистая
  `pool_overrides.server_pool_override_map(pools, served_ids)` → `{server_id: пул-строка}`
  (первый пул по `sort_order,id` при пересечении); `web._get_subscription_impl` строит карту
  (gate `SUB_POOL_V2_ENABLED` + есть обычные контейнеры, fail-soft) и передаёт в
  `build_subscription(server_overrides=)`, а та — в `build_profile(overrides=)`. Итог: один
  регулярный пул = `leastPing`, другой = `leastLoad`. ⚠️ Эффект ТОЛЬКО на МУЛЬТИТРАНСПОРТНОМ
  сервере пула (у одиночного транспорта `build_profile` делает `single_outbound` без
  балансировщика → стратегия ни на что). connection/split — без балансировщика, стратегия
  неприменима. Additive: нет пула с override → `overrides=None` → байт-в-байт прежняя выдача.

  **Пер-пул `container_json`/`policy`/`routing_ref` — на пуле ЛЮБОГО типа (окт-2026).** Та же
  карта `server_overrides` несёт всю строку пула, поэтому у контейнера «Обычного» пула теперь
  применяются и `container_json` (скелет, при `SUB_CONTAINER_OVERRIDE_ENABLED` — `_resolve_container_override`),
  и `policy` (`_policy(overrides)`), и `routing_ref`: `build_subscription` на такой сервер грузит
  per-pool `routing_<ref>.json` (мемо на вызов, fail-soft → глобальный `routing.json`) и отдаёт его
  как `happ_routing` в `build_profile`. Запрос `get_server_pools_with_overrides` ловит пул с любым из
  этих полей (добавлен `routing_ref IS NOT NULL`). UI: редактор пер-пул настроек (strategy +
  `pool-ov`: routing/policy/скелет) показан для ВСЕХ типов пулов; локальный inbound-listener —
  только у connection/lifeline/split (у «Обычного» inbound берётся по типу клиента). Сервер вне
  пула / прямой `plan_server` → `overrides=None` → глобальные настройки. Тесты —
  `test_pool_overrides.test_server_pool_override_map_*`,
  `test_cdn_reserve.test_subscription_server_pool_{strategy_override,container_json}`.

  **Типы.** `server` — контейнер наименее нагруженного сервера пула (ОДИН, как
  раньше). `connection` — ДОП-контейнер: наименее нагруженный сервер пула → ОДНО
  его подключение нужного `conn_type`, без observatory/балансировщика и БЕЗ
  АВТО-дублей. `lifeline` — TG-only контейнер для paused/expired. `split` — ПАРНЫЙ
  (за `SUB_POOL_SPLIT_ENABLED`): наименее нагруженный сервер пула → ДВА его
  подключения в ОДНОМ контейнере, tcp→`conn_type2`-сторона (напр. VLESS WS TLS),
  udp→`conn_type`-сторона (напр. Hysteria), БЕЗ observatory (выбор по network
  детерминированный). Пара с ОДНОГО сервера = один exit-IP (важно для игр: TCP+UDP
  сессии с одного IP). `xray_json.build_split_profile`+`split_routing_rules`,
  `pool_overrides.split_pair`, `pool_store.get_split_pools_for_plan`. fail-soft: одна
  сторона не поднялась → одиночный контейнер по другой. Какая сторона ПЕРВАЯ (имя +
  `outbounds[0]`, INCY-имя/пинг) — ПЕР-ПУЛ `split_primary` (карточка пула → «Первым
  показывать»), фолбэк глобальный `SUB_SPLIT_PRIMARY_PROTO` (токен протокола или
  `udp`/`tcp`; деф. tcp; fail-soft). ⚠️ весь udp (вкл. QUIC 443)
  → udp-сторона; автофейловера нет.

  **Connection-пул в /sub (`api/web._pool_connection_profiles`).**
  - По ОДНОМУ доп-контейнеру на каждый connection-пул тарифа. **Порядок в подписке —
    по ЗОНАМ (не ручной `sort_order`)**, `build_subscription`: зона 1 — осн. пулы/
    прямые серверы (`normals`); зона 2 — пулы подключений (`pool_profiles`); зона 3 —
    АВТО-дубли обхода (`autos`); зона 4 — origin-СВОБОДА (`origins` + per-exit). Внутри
    зоны первым идёт наименее нагруженный (сортировка уже в `_resolve_servers`).
    Работает и на bypass-, и на обычных тарифах. Поле «Очередь в подписке» из
    редактора пула убрано (sort_order шлётся 0; `get_connection_pools_for_plan`
    ORDER BY sort_order,id → фактически по id).
  - **Имя контейнера = имя ПОДКЛЮЧЕНИЯ** (remark до `|`, `pool_overrides.
    conn_display_name`; чистит 3x-ui суффикс `-<email>` и порт-хоп-хвост
    ` (443)`/` (hop)` из `xray_api._variant`), НИКОГДА имя пула; пусто → имя сервера.
  - **Маркер `| pool`** (`stores/bypass.parse_conn_marker` kind 'pool'): спец-
    подключение (напр. чисто-xHTTP/WS для Gemini) в обычные контейнеры НЕ попадает
    (`build_subscription` пропускает), отдаётся ТОЛЬКО через пул; выбирается
    приоритетно (`pick_uri_for_conn(prefer_pool=True)`/`_filter_eligible_by_conn`).
  - **Порт-хоп:** `pick_uri_for_conn`/`_is_port_hop_uri` ловят `ports=`/`mport=`/
    `fm=` → пул берёт БАЗОВЫЙ профиль на реальном порту, не хоп-диапазон.
  - **Провижн — ВЫБОРОЧНЫЙ, on-demand (НЕ через assigned).** `resolve_servers_
    for_plan` для connection/lifeline-пулов НЕ кладёт серверы в `assigned_server_ids`
    (иначе они рендерились бы обычными контейнерами — баг «из одного пула обе ноды»;
    server-пул рядом обязан давать РОВНО ОДИН). Клиент привязывается на лету при
    сборке ссылок: если сервер пула НЕ отдаётся обычными контейнерами (`served_ids`)
    → `get_client_links_grouped(conn_types=)` привязывает клиента ТОЛЬКО к инбаунду
    нужного типа (`_filter_eligible_by_conn`, предпочитая `| pool`; attach+detach =
    ровно одно подключение); если сервер уже отдаётся — не трогаем. Несколько пулов
    на одном сервере → conn_types объединяются в один синк. Классификатор —
    `xray_api._conn_type_of_inbound`. Легаси-устройства с засорённым assigned чинятся
    «Обновить ключ».
  - **Reconcile НЕ сносит доп-контейнер conn-пула** (фикс, для игровых/доп-пулов).
    Т.к. сервер connection/lifeline-пула НАМЕРЕННО отсутствует в `assigned_server_ids`,
    а `reconcile` брал его как единственный источник правды, соло-подключение (напр.
    HYSTERIA игрового пула на наименее нагруженном сервере, которого нет среди
    server-пул серверов) считалось orphan → REMOVE, и клиент терял доп-подключение.
    Теперь `reconcile` собирает per-plan членов connection/lifeline-пулов
    (`pool_connections`) и не трогает клиента на этих серверах
    (`xray_reconcile._should_remove_from_server`, тест `test_reconcile.py`). Настоящие
    orphan'ы (сервер ни в assigned, ни в conn-пуле; либо устройства нет в БД) сносятся
    как раньше.

  **Lifeline (`_lifeline_sub`, за `SUB_LIFELINE_ENABLED`+`LIFELINE_UUID`).** В путях
  stopped/paused `get_subscription` (только json) перед base64-stub: `get_lifeline_
  pool` → наименее нагруженный сервер → `build_connection_profile(telegram_only=True)`
  через ОБЩИЙ `LIFELINE_UUID` (не глушится bulkDisable) + `LIFELINE_EMAIL`. **Ссылку
  lifeline-клиента строит `xray_api.get_lifeline_links(server_id)` — READ-ONLY, БЕЗ провижна,
  по `_is_lifeline_inbound`. НЕ через `get_client_links_grouped`: тот фильтрует инбаунды через
  `_eligible_inbounds`, который ПРЯЧЕТ lifeline-инбаунд от device-подписок → для самого
  lifeline-клиента давал пусто (боевой регресс сен-2026: lifeline перестал отдаваться
  paused/stopped после того, как lifeline-инбаунд скрыли из eligible). Плюс grouped звал
  `_v32_sync_attachments` на каждый /sub, а `clients/get` для шаред-lifeline-клиента =
  'record not found' → sync падал.
  **Источник ссылки (2026-09-24, ФИКС «показывает, но не коннектит»): синтетическая
  VLESS+WS+TLS к публичному nginx (:443) через `xray_api.build_lifeline_link`, строго из
  lifeline-инбаунда.** Причина: lifeline-инбаунд на ноде — VLESS+WS+`security=none` за
  unix-сокетом (TLS терминирует nginx, `node_orchestrator._lifeline_inbound_spec`:
  «клиент → https://<домен>:443<path>»). И панельная подписка `/clients/links`, и ручной
  `_build_links` отдавали ссылку «как в инбаунде» — `security=none` на сокет/:10007 →
  клиент ПОКАЗЫВАЛ подписку, но НЕ коннектил (нет пинга/ТГ; на проде видно как «vless ws
  none» вместо «vless ws tls»). Теперь `build_lifeline_link` синтезирует tls-инбаунд (как
  `build_exit_plain_links`): host/port/url_params уважают `inbound_host_override`, по
  умолчанию домен сервера + :443. `get_lifeline_links` итерирует ТОЛЬКО lifeline-инбаунды
  (`_is_lifeline_inbound`) → панельная подписка и smear-guard в сборке БОЛЬШЕ НЕ участвуют
  (утечки в ссылке нет by construction). Тест — `tests/test_lifeline_links.py`
  (ws+tls+:443, только lifeline-инбаунд, override host/port, non-ws→None).
  **Смаз (`_lifeline_email_smeared`)** теперь лишь ЛОГируется (WARNING) как сигнал ops
  перепрогнать make-lifeline (общий UUID на обычном инбаунде — утечка на уровне xray, но
  НЕ в нашей ссылке); на выбор ссылки не влияет.
  **Админ-превью в sihaadmin (фикс 2026-09-24):** `_lifeline_sub`/`_lifeline_diag` брали
  `app.state.db` web-приложения, которого в процессе sihaadmin нет → AttributeError,
  маскировался под «stub» (превью ВСЕГДА показывало stub независимо от реального lifeline).
  Переведены на общий `db.get_pool()` (как server_store) — работает и в web, и в admin.
  Клиентский routing: Telegram → proxy (lifeline), остальное →
  direct (юзер серфит в обход VPN; платёжки/сайт открываются напрямую). TG матчится не только
  `geosite:telegram`/`geoip:telegram` (зависят от geo-файла клиента), но и ЯВНЫМ списком
  доменов+CIDR Telegram (`xray_json._TELEGRAM_*`) — иначе на форках с неполным geo MTProto
  (по IP) уходил в direct.
  ⚠ Реальная защита от абуза — СЕРВЕРНЫЙ whitelist-routing lifeline-инбаунда на ноде
  (пропускаем Telegram+платёжки+домен сайта → direct, ВСЁ остальное → block);
  клиентский TG-only — лишь UX. **Серверная часть автоматизирована (SSH-оркестрация,
  сен-2026):** глагол node-agent `make-lifeline` + `node_orchestrator.make_lifeline`
  (кнопка «Сделать lifeline» в карточке сервера) — поднимает ВЫДЕЛЕННЫЙ lifeline-
  инбаунд (VLESS+WS на unix-сокете `/run/xray/lifeline.sock`, `security=none`, TLS у
  nginx, без нового порта наружу) + nginx WS-локейшн (`NODE_LIFELINE_PATH`, snippet
  `siha-lifeline-locations.conf` + include) + серверный whitelist-routing (scoped по
  `inboundTag` — НЕ задевает другие инбаунды; правила из `config.lifeline_allow_domains/
  ips`, business_settings: дефолт `geosite:telegram,platega.io,lava.top,lava.ru,
  sihavpn.site` / `geoip:telegram`) + общий `LIFELINE_UUID`. Инбаунд
  исключён из обычных device-подписок (`xray_api._is_lifeline_inbound`, маркер
  `NODE_LIFELINE_INBOUND_MARKER='lifeline'`). Деплой — «Развёртывание lifeline» ниже.
  **Боевые фиксы (сен-2026, после раскатки на 5 нод):**
  (1) *Клиент — через 3x-ui API (`add_bridge_client`), КАК make_exit.* node-agent создаёт
  lifeline-инбаунд с `clients=[]`, а общий `LIFELINE_UUID` вешает БЭКЕНД через
  `add_bridge_client(port=NODE_LIFELINE_PORT, flow="")` — API пишет клиента И в
  `settings.clients` (xray-ядро), И в реестр `client_traffics` (панель: вкладка «Клиенты»,
  удаление/тумблер). Резолв инбаунда по порту с ретраем (`NODE_PANEL_READY_TRIES`).
  **Панель = API КЛИЕНТ-СУЩНОСТЕЙ (`/panel/api/clients/*`):** клиент — самостоятельная
  сущность по email, привязанная к N инбаундам. **Источник правды и идемпотентность —
  `_v32_get` (`clients/get`), а НЕ `clientStats`/`settings`** (панель их синтезирует → врут).
  Логика `add_bridge_client`: сущность привязана РОВНО к целевому инбаунду → «exists»;
  привязана НЕ туда (размазана) → снести целиком `_v32_delete` (`clients/del` — со ВСЕХ
  инбаундов) и создать начисто `_bridge_clients_add`; нет — создать; страховка на гонку —
  `_looks_like_dup_email` → `clients/del`+повтор.
  **UN-SMEAR через `clients/del`, НЕ через легаси `/panel/api/inbounds/{id}/delClient/{uuid}` —
  тот на этой панели ОТДАЁТ 404** (боевой баг nl#4, подтверждён логом `[lldiag]`:
  `delClient inbound=2..6 … HTTP 404` → un-smear молча снимал 0, `clients/add` падал
  «email already in use: lifeline»). Прежний подход (`_purge_email_from_others` через delClient
  + сырой SQL `db_purge_lifeline_from_others`) УБРАН как ошибочный. Заодно чинит **«клиента
  не видно на панели» (Amsterdam)**: старая идемпотентность по `clientStats` говорила «exists»,
  хотя сущности не было → `clients/add` не звался; теперь `_v32_get`=None → создаём → виден.
  `db_drop_orphan_clients` (node-agent, ОСТАЁТСЯ) — снимает settings-only остаток с САМОГО
  lifeline-инбаунда перед add. Тесты — `siha-billing/tests/test_bridge_client.py`
  (сценарии entity: absent/exactly/smeared/dup-retry).
  **История граблей (важно, чтобы не повторить):** сначала клиента пробовали писать сырым
  SQL в `settings.clients` — но панель ведёт клиента в `client_traffics`, а SQL реестр не
  создавал → клиент виден в инбаунде, но НЕ во вкладке «Клиенты» и не удаляется; попытка
  досоздать реестр вторым SQL (`db_ensure_client_traffics`) падала на части нод (схема/
  constraint) — всё это откатано в пользу API-add (как и работал оркестратор изначально;
  make_exit так вешает bridge-клиента). ⚠️ **НЕ чистить клиентов
  «по пустому id»:** у Hysteria2-клиентов в 3x-ui `id`/`password` пусты ШТАТНО — это живые
  юзеры (боевой инцидент: чуть не снесли ~30 Hysteria-клиентов на inbound-3; empty-id-
  удаление откатано). Панельная ошибка «inbound N: empty client ID» при ручном Save
  клиента — квирк UI на Hysteria-инбаунде, а НЕ коррупция; удалением клиентов её не «чинят».
  (2) *Seed
  xray-шаблона на ванильной
  exit-ноде.* `xrayTemplateConfig` в `settings` есть только на origin (deploy.sh
  ROLE=bridge его кастомит); на exit-нодах строки НЕТ (компилированный дефолт 3x-ui)
  → `db_find_template_key` возвращал пусто → make-lifeline падал «не нашёл xray-шаблон».
  Теперь `db_ensure_template_key` засидивает `xrayTemplateConfig` из ЖИВОГО
  `/usr/local/x-ui/bin/config.json` (сохраняет outbounds/routing/policy/dns/api,
  вырезает клиентские инбаунды — 3x-ui до-инжектит из БД), затем добавляет
  lifeline outbounds/routing. Офлайн-тесты — `deploy/tests/test-xui-db.sh`.

  **Обход (bypass) + провижн exit-входов.** СВОБОДА берёт exit, которого НЕТ в
  авто-дублях (`bypass_render_plan`: исключаем авто-exit'ы, из оставшихся —
  наименьший exit_id; фолбэк на первый авто). Клиент на origin привязывается ТОЛЬКО
  к используемым exit-входам (2 авто + 1 СВОБОДА = 3, не все 4): `xray_api.
  get_origin_exit_links` за ОДИН fetch инбаундов даёт карту exit→inbound, решает
  used-exit'ы (callback → `bypass_render_plan`), синкает клиента к их инбаундам
  (attach+detach), отдаёт ссылки; `_client_links_for_server(prefetched_inbounds=)`
  переиспользует уже прочитанные инбаунды (без повторного GET). Fail-soft: карта
  пуста/ошибка → keep=None = провижн всех.

  **Per-exit фильтр теперь и в ГЕНЕРИЧЕСКОМ провижне (окт-2026, не только /sub).**
  Раньше per-exit набор считал ТОЛЬКО `/sub` (`get_origin_exit_links`), а
  `add_client_to_all_servers` / `update_client_uuid_on_all_servers` (add_device,
  «обновить ключ»/ротация, смена тарифа, ребаланс, reprovision квоты, месячный
  renew, retry-mesh, backfill) привязывали нового клиента ко ВСЕМ eligible-входам
  origin (включая «тест»-инбаунды без маркера) — /sub досинкал позже, но в панели
  клиент «висел на всех». Фикс: у обеих функций — параметр
  `bypass_assigned_exits: set[int]` (exit-серверы = assigned − origin); на origin-ноде
  (`server.get("is_origin")`) eligible сужается хелпером `xray_api._filter_origin_eligible`
  → чистая `bypass.origin_keep_inbound_ids(assigned_exits, [{exit_id,inbound_id}])`
  (= авто-дубли совпавших exit'ов + одна СВОБОДА, ТОТ ЖЕ набор, что /sub). Fail-soft:
  `None` / origin без размеченных `| #<id>` входов → keep=None → фильтр не применяется
  (поведение как раньше, не хуже). Exit-ноды (non-origin) не затрагиваются. Маркер
  exit читается СТРОГО как `#<id>` после `|` (`parse_conn_marker`), поэтому тестовые
  входы обязаны иметь `| #<id>` в remark, иначе считаются «тест» и клиенту не отдаются.
  Full-provision пути берут exits из локального `servers_filter − origin` (устройства
  в БД ещё нет при add_device); origin-only reprovision — из `devices.assigned_server_ids`
  (`device_service._assigned_exit_ids`). Тесты: `tests/test_bypass.py::test_origin_keep_
  inbound_ids_*`, `tests/test_eligible_inbounds.py::test_filter_origin_eligible_*`.

  **Кэш /sub.** Полная сборка (походы на ноды, включая пул/обход-провижн) — ТОЛЬКО
  на cache-miss; на cache-hit отдаётся готовое Redis-тело. TTL — business_settings
  `SUB_CACHE_TTL_SEC` (⚠️ ЗАГЛАВНЫМИ — `business_settings.get` регистрозависим; до ноя-2026
  код читал строчными и значение из файла молча игнорилось; hot-reload, **дефолт 3600с**, пол 5с; `stores/sub_cache.
  _resp_cache_ttl`) — ЕДИНЫЙ для всех, включая обход. Прежний короткий bypass-TTL (300с ради
  свежести квоты) УБРАН в Phase 3c: квота «X из Y ГБ» динамична и считается свежей на КАЖДОЙ
  отдаче из кэша (`web._serve_cached_entry`: used из 5-мин-кэша origin, total из БД; 1 дешёвый
  indexed-запрос только у bypass), поэтому тело bypass живёт на длинном TTL как у всех.

  **Почему длинный TTL (ноя-2026, фикс JSON-ConnectTimeout'ов).** PLAIN-ветка и так
  гейтит панель-синк `links_updated_at`/`SUB_REFRESH_SECONDS`=1ч (между — отдаёт durable
  `key_string` без похода на ноду). JSON-ветка такого гейта НЕ имеет → ре-синкала панели
  на КАЖДЫЙ cache-miss. При старом TTL (60/300с) почти каждый реальный /sub (клиент
  дёргает раз в минуты-часы) = miss = живой веер к панелям всех нод → на дальних нодах
  (US/FI из РФ, лоссовый/фильтруемый путь) периодический ConnectTimeout (журнал `fmt:
  json`). Длинный Redis-TTL снимает панель с горячего пути JSON так же, как
  `SUB_REFRESH_SECONDS` для PLAIN: устройство ходит на ноду ≤ раз в TTL, а не каждые
  минуты. Корректность — на ЯВНОЙ инвалидации (все мутирующие пути флашат кэш), поэтому
  TTL ограничен часами (не бесконечен — непокрытый флашем дрейф само-зажил бы за TTL).
  Альтернатива из прошлого «recommended next step» (кэшировать сырые JSON-`groups` +
  гейт `need_refresh`) НЕ понадобилась — длинный TTL проще и без расшифрованных токенов
  в Redis. Главный рычаг к 100к — именно это (панель OFF горячего пути), не частота
  клиентских опросов.

  **⚠️ Биллинг-флаш (пререквизит длинного TTL).** Раньше `_BULK_BILLING_SQL` ставил
  устройства на паузу/стоп в SQL БЕЗ флаша кэша → при длинном TTL клиент продолжал бы
  получать рабочую конфигурацию ИЗ КЭША до истечения TTL (revenue-утечка; при 60с — 1мин,
  при 1ч — час). Теперь `run_billing` (подневной) и `bypass_billing` expire (месячный)
  зовут `sub_cache.invalidate_response` (лёгкий O(1) delete resp-ключа, не полный
  `invalidate_device` со SCAN'ом) для впервые приостановленных/остановленных/
  отключённых-автопродлением. Множество id — чистая `billing.pause_flush_ids`
  (`tests/test_billing_cache_flush.py`). Устройства впервые остановленных юзеров резолвятся
  по `user_id` (у них /sub гейтится `users.subscription_stopped`). НЕ опускай TTL обратно
  в 60с и НЕ убирай этот флаш — одно без другого ломает либо нагрузку, либо корректность.

  **keepalive пула к панелям** (`XRAY_KEEPALIVE_EXPIRY_SEC`, деф. 30с) — вместо httpx-
  дефолта 5с: idle-соединение к дальней панели иначе умирало за 5с, и каждый веер платил
  свежий TCP+TLS handshake. См. `core/http_client`.

  **panel-over-443 (Phase 2, ноя-2026) — надёжный путь мастер→панель.** Остаток, который
  длинный TTL НЕ закрывает: ПЕРВЫЙ build и походы на панель после изменений всё равно идут
  по фильтруемому прямому панель-порту (`server.port`, не 443) → на дальних нодах (US/FI из
  РФ) ConnectTimeout. 443 у ноды работает надёжно (по нему идёт VPN). SSH-туннель не годится
  (ключ бэкенда с `no-port-forwarding` — харденинг). Решение: на ноде nginx-443 проксирует
  СЕКРЕТНЫЙ путь на ЛОКАЛЬНУЮ панель `127.0.0.1:<webPort>`; мастер ходит к панели через
  `https://host:443/<panel_proxy_path>/<base_path>/...`. Колонка `servers.panel_proxy_path`
  (per-server, NULL=ходим прямо) + гейт `PANEL_PROXY_ENABLED` (деф. False) → чистая
  `xray_api.panel_base_url(server, enabled)` строит URL (`_base_url` делегирует ей; тест=бой
  `test_panel_base_url`). Node-agent глагол `set-panel-proxy` (сниппет+include как
  `set-sub-proxy`, авто-детект webPort из БД 3x-ui, опц. `allow_ip`=IP мастера → `allow;
  deny all;`, nginx -t + ОТКАТ, dry_run/remove; offline-тест `test-set-panel-proxy.sh`,
  в whitelist node-agent + `core/node_ssh`). Бэкенд: `node_orchestrator.panel_proxy_spec`
  (чистая, тест=бой) + `push_panel_proxy` (SSH + на живом успехе пишет `panel_proxy_path` +
  сбрасывает кэш активных серверов). Админка: кнопка «Назначить/Снять proxy панели (443)» в
  модалке провижна КАЖДОЙ ноды (`POST /admin/api/server/{id}/set-panel-proxy`,
  `secrets.token_hex(16)`-путь, переиспользует существующий — идемпотентно). Config:
  `PANEL_PROXY_PORT`=443, `PANEL_PROXY_MASTER_IP` (опц. для allow). **Выкат:** dry-run на
  ноде → живьём (`NODE_SSH_ENABLED`) → проверить `curl https://host/<path>/<base_path>/` до
  панели → `PANEL_PROXY_ENABLED=true`. ⚠️ Подписной порт панели у ноды должен слушать
  localhost (3x-ui `webListen=127.0.0.1`, как `isolate_panel_behind_nginx`).

  **«Фронт» (сменный входной IP, анти-блок) — УДАЛЁН (ноя-2026, решение владельца: фича не доработана).** Убрано целиком: `stores/front.py`, node-front фолбэк в `core/node_ssh`/`xray_api._base_url`, флаги `NODE_FRONT_*`, колонки `servers.front_*`, эндпоинты attach/detach-front, node-agent `allow-front`/`set-front-relay`, `setup-front.sh`, `run_front`/«Это ФРОНТ?» в init-server. `client_host` (общий домен клиентов) сохранён. Восстановить — git-история.

  **БЕК — интернет-egress exit-ноды через бек-сервер по IPIP (ноя-2026).** Отдельная фича
  (НЕ фронт): интернет-трафик КЛИЕНТОВ exit-ноды выходит через бек-сервер (чистый IP, SNAT) —
  назначение видит IP бека. VPN-вход и управление exit'а остаются на его IP. Оба в одной стойке
  ДЦ → IPIP без шифрования (выбор владельца). Kernel-only, БЕЗ правки live-xray: EXIT — IPIP +
  **connmark** (входящие соединения метятся → ответы по main-IP) + policy-route (всё НОВОЕ
  исходящее = egress xray-freedom → туннель → бек); БЕК — MASQUERADE туннель→WAN + ufw default
  deny incoming (+SSH +всё от exit). Скрипт `appaz-vpn/deploy/setup-egress.sh` (ROLE=gw|via),
  глаголы node-agent `egress-gw`/`egress-via`. **Бек — ПОЛЯ на карточке exit** (ноя-2026, НЕ
  отдельный сервер; легаси `back_server_id` дропнут): `servers.bek_host`/`bek_ssh_port`/`bek_up_at`.
  `node_orchestrator.push_egress_back` берёт бек из этих полей (или override), SSH-ит на бек по
  host+port через `_bek_pseudo_server` (поднимает ОБА конца; apply — сперва бек, потом exit; бек
  не поднялся → exit НЕ трогаем; remove — наоборот), адреса /30 детерминированно по exit-id
  (`egress_tunnel_spec`, один бек на много exit'ов). Endpoint `POST /api/server/{id}/egress-back`
  (тело `{bek_host?, bek_ssh_port?, remove?, dry_run?}`, SSRF-guard) + поля host/SSH-порт и кнопки
  «План/Привязать-Перепривязать/Отвязать» в модалке провижна. Гейт `EGRESS_BACK_ENABLED` (деф.
  False → dry-run). Тесты — `test-setup-egress.sh`, `test_node_orchestrator::test_egress_tunnel_spec_*`/
  `test_bek_pseudo_server`. **Саморегистрация ноды на мастере (ноя-2026, `NODE_ENROLL_ENABLED`,
  деф. off):** `init-server.sh` «Это БЕК?» → `run_back` ставит backend-ключ, спрашивает «Прикрепить
  бек к карточке EXIT по id?» → POST `/api/node/enroll-bek` (bek_host/bek_ssh_port → поля карточки +
  push_egress_back). `deploy.sh` (конец, exit) → «Добавить/обновить карточку на мастере? новая/
  изменить id?» → POST `/api/node/enroll-exit` (панель-креды ноды; new → is_active=false; если у
  карточки есть бек — перезаводим туннель). Авторизация — деплой-токен (dir-gated). Чистые —
  `stores/node_enroll` (`test_node_enroll`) + `appaz-vpn/deploy/lib/enroll.sh` (`test-enroll.sh`).

  **Стабилизация сети нод («шумные соседи» хостера, ноя-2026).** HostVDS и подобные держат ноды
  в общем L2 → neigh-таблица забивается чужими `fe80::` → GC вытесняет шлюз → IPIP рвётся, обрывы
  ~раз в час. `appaz-vpn/deploy/net-stabilize.sh` (идемпотентно, авто-детект): пин MAC IPv4-шлюза
  `nud permanent` + neigh-лимиты v4+v6 (`/etc/sysctl.d/99-siha-neigh.conf`) + persist boot
  (systemd-oneshot `siha-neigh-pin.service`) + swap-если-нет-и-RAM-мала + ufw-логи off. ⚠️
  **IPv6-дружественно: `accept_ra` НЕ трогаем** (деф.; `STABILIZE_ACCEPT_RA_OFF=1` опц.). Запуск:
  бутстрап (`init-server.sh`, все роли) + кнопка **«Стабилизировать сеть»** (Серверы) → глагол
  `net-stabilize` на exit + каскад на беки через exit (`net-stabilize-bek`). **Бек — только через
  exit** (IP заблокирован): `net-stabilize-bek`/`update-agent-bek` (ssh egress-ключом, host-key
  НЕ пинним); `via_exit_id` = РЕЛЕЙНЫЙ exit, если назначенный недоступен (ключ универсален).
  **«Обновить агент» каскадит на беки** (`update-agent-bek`). **Обновление агента бека — РЕЛЕЙ
  БАЙТОВ (ноя-2026):** раньше бек ТЯНУЛ тарбол HTTP'ом (`update-agent <deploy-URL>`) — цепочка
  флапала (ConnectionRefused/таймаут >60с). Теперь exit **упаковывает СВОЙ `deploy/`**
  (`tar|base64`) и пайпит беку глагол **`recv-agent`** на stdin по egress-ключу — бек в HTTP НЕ
  ходит. ⚠️ exit отдаёт СВОЙ агент → каскад обновляет exit ПЕРЕД беком. **Переход:** у уже
  поднятого бека старый агент без `recv-agent` → exit ОДИН раз подтянет его через HTTP
  `update-agent` (если задан `NODE_BEK_DEPLOY_BASE_URL`→фолбэк `NODE_DEPLOY_BASE_URL`), иначе
  просит переподнять бек (bootstrap); дальше — только релей. Чистые — `node_orchestrator.
  beks_from_servers`/`net_stabilize_spec` (`test_node_orchestrator`); offline — `test-net-stabilize.sh`,
  `test-egress-via-exit.sh` (update-agent-bek relay + recv-agent + HTTP-фолбэк). `deploy.sh` не
  трогался (SHA без изменений); `recv-agent` — глагол exit→бек, НЕ в master-whitelist.
  **Гигиена логов (шаги 6–8, ноя-2026).** Боевой кейс Riga: nginx писал КАЖДЫЙ запрос VPN-каналов
  (xHTTP packet-up — тысячи в минуту) → `access.log` 13 ГБ → диск 100% → PostgreSQL панели PANIC →
  мастеру 401, после ребута 502 (НЕ взлом). Теперь nginx пишет access.log **только 4xx/5xx**
  (`map $status $appaz_loggable` + `access_log … if=`; fail2ban матчит только их → защита цела,
  поэтому НЕ `access_log off`), logrotate `appaz-nginx` (maxsize 100M) если своей ротации нет,
  journald ≤300M. Новые ноды — шаблон `appaz-vpn/nginx/nginx.conf`; существующие — тот же патч в
  `net-stabilize.sh` (бэкап + `nginx -t` + откат). Раскатка: «Опубликовать все» → «Обновить агент» →
  «Стабилизировать сеть». DETECT отдаёт `nginx_log_filtered`/`nginx_access_mb`/`disk_use_pct`.
  **Аудит всех нод (ноя-2026) нашёл главный корень:** на образах HostVDS выключен `logrotate.timer` →
  не ротировалось НИЧЕГО (access.log 3–17 ГБ на каждом exit, syslog до 1 ГБ). Стабилизация теперь ещё:
  включает logrotate.timer, ротирует лог node-agent, выключает rsyslog (дубль journald; только если
  fail2ban `[sshd]` на `backend=systemd` или fail2ban нет; + `ForwardToSyslog=no`), запрещает apt
  хранить .deb (`APT::Keep-Downloaded-Packages "false"` + `apt-get clean`). Env-выключатели:
  `LOGROTATE_TIMER_ON`/`RSYSLOG_OFF`/`APT_NO_CACHE`. DETECT: `logrotate_timer`/`rsyslog`/`apt_deb_cache`.
  Шаг 13 — **snapd purge** (образы VDSina: snapd+LXD ~0.4 ГБ; только если в snap лишь lxd/core*/snapd,
  LXD пуст и apt удаляет лишь snapd) + apt-pin `siha-no-snapd`; с кнопки мастера — фоном через
  `systemd-run` (node-agent `SNAPD_PURGE_BG=1`: таймаут SSH ≤40 с не должен оборвать dpkg).
  Аудит «мусора» на ноде — `appaz-vpn/deploy/disk-audit.sh` (ТОЛЬКО ЧТЕНИЕ; `bash
  /opt/appaz-vpn/deploy/disk-audit.sh`), offline — `test-disk-audit.sh`.

  **Multi-IP finalize С МАСТЕРА (ноя-2026).** Пост-настройку multi-IP ноды (ВХОД = nginx на
  один IP, ВЫХОД = единый egress src) теперь можно гнать с мастера по SSH, не заходя на ноду
  («купил IP → назначил вход/выход из админки»). `appaz-vpn/deploy/bind-nginx-ip.sh` и
  `set-egress-ip.sh` получили НЕИНТЕРАКТИВНЫЙ режим (env `HTTP_IP`/`EGRESS` + `APPAZ_NONINTERACTIVE=1`
  + `DRY_RUN`); интерактив как было (fallback). Глаголы node-agent: `list-ips` (read-only
  авто-детект — ips/taken/free/nginx_ip/egress), `set-ingress-ip <b64{ip,dry_run}>`,
  `set-egress-ip <b64{ip,dry_run}>` (в whitelist node-agent + `core/node_ssh`). Бэкенд —
  `node_orchestrator.list_node_ips`/`set_node_ingress_ip`/`set_node_egress_ip` + чистая
  `valid_ipv4` (тест=бой), эндпоинты `/api/server/{id}/{list-ips,set-ingress-ip,set-egress-ip}`,
  секция «Multi-IP: вход/выход» в карточке ноды (кнопка «Показать IP ноды» → селекты ВХОД/ВЫХОД
  → применить; dry-run по чекбоксу модалки). nginx -t / ipify-проверка + авто-откат живут В
  СКРИПТАХ (мастер не дублирует). Шаги net-tune/hopping/mask (1/3/4 finalize) пока только НА
  НОДЕ. Нужен `NODE_SSH_ENABLED`; раскатка нового node-agent — `publish.sh` + `update-agent-all.sh`.
  Офлайн-тест глаголов — `appaz-vpn/deploy/tests/test-node-ips.sh`.

  **Phase 3 — событийный кэш /sub (stale-while-revalidate, ноя-2026).** «Сбросить» кэш
  теперь двух видов (чистая логика — `stores/sub_swr.py`, тест=бой):
    • **ЖЁСТКИЙ** (`sub_cache.invalidate_response` — delete) — для СТАТУС-событий
      (пауза/стоп/чарджбэк/удаление): следующий /sub ОБЯЗАН пере-оценить статус и отдать
      stub, serve-stale недопустим (revenue-утечка). Биллинг-флаш (Phase 1) + ручная
      реактивация (`_reactivate_paused_device_*` → invalidate_response) — жёсткие.
    • **МЯГКИЙ** (`sub_cache.mark_stale_response` — `stale=True`, KEEPTTL, тело остаётся
      last-good) — для КОНФИГ/топология-правок: на /sub запись `stale` пересобирается, а
      при неудаче/нагрузке отдаётся ЭТО же тело (serve-stale) — ни outage, ни
      thundering-herd. `mark_all_stale_response` (SCAN) — кнопка «Сбросить кэш подписок»
      (вкладка Серверы); пер-нода — `POST /admin/api/server/{id}/flush-cache` (устройства
      с нодой в `assigned_server_ids`) + кнопка в карточке ноды.
  Хит-ветка /sub через `sub_swr.swr_state` (fresh → отдаём; stale → _prev + пересборка).
  **Бэкофф** пересборки несвежей записи — Redis-лок `sub:rebuild:{id}` на
  `SUB_REBUILD_BACKOFF_SEC` (деф. 180с) НА УСТРОЙСТВО: упавшую ноду не долбим каждый
  рефреш, пока лок держится — serve-stale. serve-stale при неудаче пересборки: JSON
  пустой/упал → last-good того же вида (не деградируем на plain); plain пусто → last-good
  вместо 404. Общий рендер хита/serve-stale — `web._serve_cached_entry`. ⚠️ Серв-стейл
  бывает только у активных устройств (статус-события жёстко удаляют запись, paused/stopped
  вообще не кэшируются как рабочие) → отдать last-good активному безопасно.

  **Phase 3c — квота отвязана от тела (bypass на длинном TTL).** Раньше обход-тариф держали
  на коротком TTL (300с) ради свежести «X из Y ГБ» (квота зашита в тело, освежалась только
  пересборкой) — костыль. Теперь `set_cached_response` пишет `is_bypass`+`user_id` в запись, а
  `web._serve_cached_entry` на КАЖДОЙ отдаче (хит/serve-stale) для bypass пересчитывает квоту
  свежей (`device_service.bypass_quota_bytes`: used из 5-мин-кэша origin, total из БД; обычные
  без квоты не платят). total_bytes/used_bytes в теле — лишь фолбэк. Итог: bypass живёт на
  едином длинном TTL (панель дёргает реже), квота всегда точная, короткий bypass-TTL/
  `sub_cache_ttl_bypass_sec` удалён. Памяти Redis bypass теперь как у обычных (не больше).

  **Fail-soft: /sub НИКОГДА не отдаёт 500 (окт-2026).** Боевой `/sub` обязан всегда
  отдать конфигурацию, а раньше cache-miss путь (~7 `db.acquire()` + сетевой рефреш
  ссылок с нод) не был обёрнут — любой транзиентный сбой БД/xray/Redis на miss'е →
  необработанное исключение → 500 (ловил Grafana `SihaHttp5xxSpike`). Теперь:
  (1) тонкая обёртка `get_subscription` → `_get_subscription_impl` в try; любая ошибка →
  `_sub_failsoft_response`: последний Redis-кэш → `devices.key_string` (durable last-good,
  переживает протухание Redis/рестарт) → stub, всегда **200**, метрика
  `sub_requests_total{status=error_fallback}`; (2) сам рефреш ссылок с нод
  (`get_client_links_from_all_servers`) обёрнут в try → при сбое оставляем прошлые ссылки
  из `key_string` («использую кэш»), а не роняем запрос. Тест — `tests/test_sub_failsoft.py`.
  Первопричина intermittent-500 — транзиентные сбои на cache-miss (не таймаут); обёртка
  делает их невидимыми для клиента (отдаём кэш). Пул БД `DB_POOL_MAX=10` — если под 100к
  начнёт упираться, поднять + добавить `command_timeout`/acquire-timeout (пока не нужно).

  **Где что.** Чистое ядро — `stores/pool_overrides.py` (`resolve_pool_overrides`,
  `pool_kind`, `least_loaded_server_with_conns`, `pick_pool_connection`,
  `resolve_pool_connection`, `conn_type_of`/`conn_display_name`/`is_pool_marked`,
  `pick_uri_for_conn(prefer_pool)`, `normalize_pool_v2_input`; +тесты
  `test_pool_overrides`). DB — `stores/pool_store.py` (`get_connection_pools_for_plan`/
  `get_connection_pool_for_plan`/`get_lifeline_pool`). Провижн — `panel/xray_api.py`
  (`get_client_links_grouped(conn_types=, keep_inbound_ids=)`, `get_origin_exit_links`,
  `_conn_type_of_inbound`, `_filter_eligible_by_conn`, `_client_links_for_server
  (prefetched_inbounds=)`; +тесты `test_xray_api_pool`). Админка — `api/admin/
  servers.py` (`POST /api/pool/v2` через `normalize_pool_v2_input`, `GET /api/pool/
  {id}/connections`, `POST`/`DELETE /api/pool/connection`; модалка — поля pool_kind/
  overrides/sort_order/inbound_protocol/подключения).
  **NB:** локальный inbound контейнера — `mixed`/`hybrid` (SOCKS+HTTP на
  127.0.0.1, общий `_INBOUNDS`) — это НЕ протокол VPN-подключения (оно в outbound).

  **Развёртывание lifeline (ops, после мержа кода):**
  1. `git pull` на проде + `systemctl restart sihaweb sihabot sihaadmin
     sihaworker@1 sihaworker@2` (config.py менялся — статический импорт).
  2. **Админка → Файлы → business_settings.json** (без SSH): `LIFELINE_UUID`
     (сгенерировать `uuidgen`), при желании `LIFELINE_EMAIL`, `LIFELINE_ALLOW_
     DOMAINS/IPS` (whitelist). `SUB_LIFELINE_ENABLED` пока `false`.
  3. **Републиш node-agent на ноды** (глагол `make-lifeline` новый) — `publish.sh`
     на мастере, затем **Админка → «Обновить агент»** (одна кнопка,
     `update_all_agents` по всем нодам) / `deploy/update-agent.sh` на нодах.
     (`NODE_SSH_ENABLED=true`.) После фиксов сен-2026 обязательно обнови агент
     ДО повторного «Сделать lifeline» (seed-шаблона и client-in-settings — в агенте).
  4. На выбранных нодах (все или часть) — карточка сервера → «три точки» →
     **Dry-run** «Сделать lifeline» (сверить план) → живой прогон. Идемпотентно —
     на нодах, где lifeline-инбаунд уже создан старой версией БЕЗ клиента, повторный
     прогон допишет `LIFELINE_UUID` в `settings.clients` и рестартнёт x-ui.
  5. Админка → создать `lifeline`-пул (pool_kind='lifeline') + добавить туда эти
     сервера (pool_connections).
  6. Файлы → business_settings.json → `SUB_LIFELINE_ENABLED: true` (hot-reload).
  7. Проверить: у paused/expired устройства (json-тариф) `/sub` отдаёт lifeline-
     контейнер; тест-клиент подключается, Telegram работает, прочее — режется
     (серверный block). Валидация whitelist — открыть платёжку/сайт через lifeline.
  Менял whitelist после провижна? Повтори «Сделать lifeline» (routing на ноде — не
  hot-reload, перечитывается прогоном). `NODE_LIFELINE_PORT/SOCKET/PATH` — .env-
  инфра с рабочими дефолтами, трогать не нужно.

  **Осталось / TODO по пулам:**
  - **Пер-пул гейт по версии приложения** (пул AmneziaWG показывать только клиентам
    v2raytun/HAPP/INCY нужных версий) — НЕ реализовано, нужен ввод: реальные UA-
    строки этих клиентов + версии, где AmneziaWG появился (парсинг версии из UA).
  - **Lifeline — код готов (сен-2026)**, осталось ops-развёртывание (см. выше) +
    боевая проверка whitelist/подключения на первой ноде.
  - **Живая валидация** connection-пулов на тест-тарифах при флаге ON (идёт).
- **Приватные тарифы (П.14):** `plans.is_private BOOLEAN DEFAULT FALSE` + `user_allowed_plans(user_id, plan_id, granted_at, granted_by, PK(user_id,plan_id))`.
- **In-app уведомления (П.6):** `notifications(id, kind IN ('ad','info','personal'), title, body, target_user_id NULL, max_views NULL, max_unique_users NULL, expires_at NULL, is_active, created_by)` + CHECK `kind<>'personal' OR target_user_id IS NOT NULL`; `notification_views(notification_id FK CASCADE, user_id FK CASCADE, viewed_at, dismissed_at, PK)`. Store — `notifications_store.py`. **≠ `notification_log`** (тот дедупает TG/email пуши П.2, это — in-app messaging для ЛК).
- **A.2 — исключение test/family из аналитики (2026-09-23):** `users.excluded_from_analytics
  BOOLEAN NOT NULL DEFAULT FALSE`. Тумблер/чип в карточке юзера + бейдж «вне стат.» в списке;
  `POST /admin/api/user/set_excluded` (audit `user.set_excluded`). Фильтр во ВСЕЙ аналитике
  дашборда через 2 чистых хелпера (тест=бой): `users_store.analytics_exclude_sql(alias)` (запрос
  с JOIN users) и `analytics_exclude_subquery(col)` (payments/transactions/snapshots — подзапрос
  по user_id). Применено в `api/admin/dashboard.py`: KPI (users/active_30d/income/traffic),
  графики по дням (topup/traffic/reg), все 3 топ-5, топ юзеров по трафику. Операционные счётчики
  (devices/servers/errors/очереди платежей), лента событий и per-сервер ранкинг трафика —
  НЕ фильтруются намеренно. НЕ влияет на биллинг/подписку. Prometheus-метрика
  `sihavpn_users_excluded_total` из плана — пока не сделана (опционально).
- **A.1 — split расхода bonus/main (2026-09-23):** `transactions.spent_from_main` /
  `spent_from_bonus` (NUMERIC, NULL для строк до внедрения / не-charge — бэкфилл невозможен).
  Заполняются в `users_store.charge_activation` (все pro-rata) и подневном биллинге
  (`billing.py` `inserted_charged`). Порядок — ОСНОВНОЙ, потом бонусный: чистый
  `users_store.split_charge(to_charge, main, bonus)` (тест=бой, его же зовёт `charge_balance`);
  SQL подневного повторяет формулу `LEAST(bm,cost)`/`GREATEST(cost-bm,0)`. Дашборд
  (`/api/dashboard` → блок `spend`): «% на бонусах» (юзеры, тратившие за 30д ТОЛЬКО бонус),
  «ARPU платящих» (`SUM(spent_from_main)/платящих`), bonus-burn vs main-burn — 2 KPI-карточки;
  test/family исключены (A.2). Считает только строки с НЕ-NULL split. График bonus/main
  ПО ДНЯМ из плана — пока не сделан (опц.).
- **Админ-превью подписки (2026-09-23):** `GET /admin/api/device/{id}/sub_preview` — что
  РЕАЛЬНО отдаётся клиенту по устройству/тарифу в 3 состояниях. **active** — точные
  последние отданные байты из кэша `/sub` (`sub_cache.get_cached_response`, read-only,
  без побочек; miss → подсказка обновить подписку). **paused / insufficient** — считаются
  НА ЛЕТУ боевыми `_lifeline_sub` (JSON+флаг+пул → lifeline) и `_sub_stub_lines` (иначе
  stub), БЕЗ провижна/телеметрии/кэша. plain → base64 декодится в vless-строки, json —
  pretty. UI: кнопка «👁 превью» у устройства в карточке юзера → динамическая модалка с
  3 вкладками. Стаб вынесен в чистые `web._sub_stub_lines`/`_sub_stub_b64` (тест=бой,
  переиспользуются в /sub и превью). Диагностика lifeline/паузы без curl.
  **Причина stub (2026-09-24):** когда paused/stopped падает на stub (а не lifeline),
  превью показывает ПОЧЕМУ — `web._lifeline_diag(device)` пошагово повторяет проверки
  `_lifeline_sub` (флаг / LIFELINE_UUID / sub_format=json / есть lifeline-пул / есть
  активные подключения / выбрался сервер / `get_lifeline_links` вернул ссылки) и отдаёт
  короткую причину в поле `diag` stub-панели. Чистое решение — `web._lifeline_diag_reason`
  (тест=бой). Частый корень «нет пинга/ТГ на паузе»: не создан пул `kind='lifeline'` с
  сервером, где стоит lifeline-инбаунд.
  **Нешифрованная ссылка подписки (2026-10-27):** превью отдаёт поле
  `device.sub_url` — канонический URL подписки устройства из `device_service._sub_url`
  (тот же билдер, что в /sub: хост = CDN-sub-домен role_sub/edge-реестр либо мастер, +
  `SUB_PATH`). Клиенту ссылка уходит crypt-обёрткой (`app_links`), а в превью она ОТКРЫТАЯ
  для диагностики (вставить в curl/браузер и сверить выдачу) — строка с кнопкой
  «Копировать» над вкладками. `_sub_url` упал (резолв хоста) → `sub_url=null`, панель
  показывает предупреждение, превью не падает.
- **Смена тарифа подневный → МЕСЯЧНЫЙ (2026-09-23):** `change_device_plan` теперь умеет
  daily→month, СОХРАНЯЯ ту же ссылку (`device_id` не меняется, клиент не переимпортирует;
  `/sub` пере-рендерит новый тариф сам). Ветка `new_plan.billing_period=='month'` разово
  списывает МЕСЯЦ по сетке цен (тир 1, `bypass.bypass_price`) + `expires_at =
  next_monthly_expiry(skip_first_day=True)` + `user_count=1` + `is_paused=FALSE` + ресинк
  серверов/квоты — та же логика, что в `add_device` для месячного. Гейт `prorate.monthly_switch_blocked`
  (тест=бой): разрешён ТОЛЬКО daily→month; month→month/month→day — нет (для младшего/между
  месячными — новое устройство). UI: месячные тарифы теперь показаны в списке «Сменить
  тариф» (бот + ЛК) с ценой «от N₽/мес», когда текущий тариф подневный.
  Оверлапа «лишнего дня» НЕТ: месяц не включает сегодня (`skip_first_day`, см. ниже) —
  сегодня остаётся за дневным (уже оплачено), месяц идёт с завтра.
- **Месячная активация: сегодня НЕ входит в месяц (2026-09-23).** У месячного (в отличие
  от дневного, где считается остаток дня) день покупки бесплатный → `next_monthly_expiry`
  получил флаг `skip_first_day` (+1 день к сроку). Применён ТОЛЬКО при АКТИВАЦИИ:
  `add_device` (новое месячное) и `change_device_plan` (daily→month). ПРОДЛЕНИЕ
  (`sihabypass` от `current_expiry`), bonus-конверсия и смена кол-ва пользователей —
  БЕЗ флага. Тест=бой `test_next_expiry_skip_first_day_adds_one_day`.

## Phase 5 — БС/обход-тариф через CDN (⚡ БОЕВОЙ на проде, ветка влита в main)

Месячный тариф с обходом блокировок через CDN-фронтинг (XHTTP+Padding, схема
проверена вживую: клиент → Yandex CDN → origin nginx OPTIONS→POST → xray → exit).

> **СТАТУС (проверено на проде 2026-09-20 по коду+рантайму, НЕ по докам).** Фича
> **боевая и работает** (тариф СВОБОДА держит ТСПУ при жёстких блокировках).
> Флаги эффективно **ON** (заданы в `.service`-юнитах, не в drop-in): доказано
> рантаймом — `sihabypass` пишет `dry_run: False`, `/sub` реально отдаёт CDN.
> Флаг-OFF-паритет как инвариант КОДА сохраняется (дефолты в `config.py` = OFF,
> для отката/новых инсталляций), но на ЭТОМ проде он снят осознанно. Подтверждено:
> - **БД:** тариф `СВОБОДА` (id74, `month`,`is_bypass`,`built_in_reserve`,
>   `cdn_standalone`, json, 20ГБ, `price_tiers` 1→200…6→600, `quota_tiers`
>   20…60); ещё 3 обход-тарифа (ПРОМО/Приветственный бонус/PremiumTest);
>   `cdn_fronts`: `cdn.siha.one`→origin #5 (OPTIONS, enabled); origin `#5
>   VDSina-Origin-ru-1` (`is_origin`, auto_suffix «(АВТО🏳️/📵LTE)»); 12
>   месячных/обход-устройств (10 active / 2 paused).
> - **Провижн нод по SSH БОЕВОЙ:** `NODE_SSH_ENABLED=true`, `NODE_SSH_KEY`+
>   `NODE_BRIDGE_UUID` в credstore; `link_origin` реально создал per-exit
>   инбаунды на origin — в `/sub` видны пути `/exit-1../exit-3` на `cdn.siha.one`.
> - **`/sub` вживую** (устройство СВОБОДА) отдаёт: обычные контейнеры + **АВТО-
>   дубли** «…(АВТО🏳️/📵LTE)» с `fallbackTag:cdn-reserve` (outbound `cdn.siha.one`
>   xhttp packet-up + `xPaddingObfsMode/Key/Header/Method/Placement` +
>   `uplinkHTTPMethod:OPTIONS` + `sc*`) + отдельный контейнер **СВОБОДА**
>   (`cdn-svoboda`, чистый CDN без observatory). Для INCY/HAPP/v2raytun.
> - **uTLS-фингерпринт CDN-обход-outbound'ов — ОТКАЧЕН в OFF (2026-09-24):**
>   утром `cdn-reserve`/`cdn-svoboda` стали нести `tlsSettings.fingerprint` из
>   `SUB_CDN_FINGERPRINT` (дефолт `chrome`) + честь пер-фронт
>   `cdn_fronts.params.fingerprint`. Это дало РЕГРЕСС: в карточке фронта
>   `cdn.siha.one` лежало залежавшееся `qq`, `build_cdn_outbound` начал его
>   honor'ить → СВОБОДА/АВТО поехали с `fingerprint:qq`, и HAPP на LTE умер
>   («не грузится, пинга нет»), тогда как INCY и HAPP-на-WiFi терпели qq. Обход
>   годами жил БЕЗ фингерпринта (клиент слал свой дефолтный ClientHello — и это
>   проходило). Починка: **дефолт `SUB_CDN_FINGERPRINT` → пусто (выкл)** и
>   **пер-фронт override УБРАН** — фингерпринт теперь только глобальный, стародавнее
>   значение в карточке фронта не может втащить его молча. Пусто → поля нет.
>   Диагностика по логам origin nginx подтвердила: реальные `/exit-N` через CDN
>   отдавали 200 (nginx/сокеты/exit живы) — ломал именно клиентский фингерпринт.
>   `xray_json.build_cdn_outbound`, `core/config.py`.
> - **xHTTP-keepalive на CDN-обход-outbound'ах — ОПЦИЯ, дефолт OFF (2026-09-24):**
>   `build_cdn_outbound` умеет добавлять `extra.xmux` за ОТДЕЛЬНЫМ флагом
>   `SUB_CDN_XHTTP_KEEPALIVE` (**дефолт False**). Почему off: эталонная
>   CDN-инструкция клиента идёт БЕЗ mux/xmux (только packet-up+padding), и HAPP
>   на WiFi работает без него — xmux (мультиплекс/reuse) через CDN может мешать.
>   Включать только как эксперимент при реальных HAPP idle-обрывах; НЕ путать с
>   `SUB_JSON_XHTTP_KEEPALIVE` (основные не-CDN xhttp-каналы). NB: «HAPP: WiFi ок,
>   LTE нет» — это НЕ keepalive, а операторский DPI-блок фронта (лечится ротацией
>   фронт-домена).
> - **Месячный биллинг** `sihabypass.timer` (05:00) — ежедневно, `dry_run:False`,
>   keep/expire/renew отрабатывает.
>
> Плановый файл `~/.claude/plans/woolly-whistling-marble.md` со списком «осталось
> M3/create_inbound/…» — **УСТАРЕЛ**: всё перечисленное реализовано и в проде.
> Осталось только продуктовое развитие (мульти-провайдер фронты, health-check),
> не «доведение до боевого».

Исторический контекст ниже (механика за флагом) остаётся верным описанием того,
КАК это работает; слова «дефолт OFF / main не тронут» относятся к моменту
разработки — сейчас влито в main и включено на проде.

**Схема БД (аддитивно, `scripts/migrate.py`):**
- `plans`: `billing_period VARCHAR(8) DEFAULT 'day'` ('day'|'month'), `is_bypass`,
  `built_in_reserve`, `cdn_standalone`, `data_quota_gb`, **`price_tiers JSONB`**
  (сетка цен помесячно `{"1":200,...}` — редактируется в карточке тарифа. ⚠️ С окт-2026
  цена берётся **ИСКЛЮЧИТЕЛЬНО** из этой сетки тарифа: нет сетки / нет тира → тир НЕ
  продаётся (bypass_price→None), БЕЗ отката на глобальную `BYPASS_TIER_PRICES`/
  `_DEFAULT_TIER_PRICES` — требование владельца. `effective_tier_prices` возвращает
  только сетку тарифа и декодит сырую JSONB-строку asyncpg), **`quota_tiers JSONB`**
  (per-тир override квоты трафика `{"2":25,...}` в ГБ — своя квота на число
  пользователей вместо общей `data_quota_gb`; пусто/нет тира → общая квота;
  `bypass.tier_quota_gb(user_count, quota_tiers, data_quota_gb)`).
  **Квота дробная** (`data_quota_gb`/`data_quota_gb_bonus` — `DOUBLE PRECISION`,
  мигрированы из INTEGER): бонус-тариф может иметь 0.5 ГБ. Раньше INTEGER +
  `parseInt`/`int()` в форме/сохранении резали 0.5→0 (=«без лимита») либо роняли
  сохранение — теперь `parseFloat`/`float()`; вся арифметика в `bypass.py`
  (`_num_gb`/`_clean_gb`: целое→int для UI без «.0», дробное→float; `quota_bytes`
  округляет до байта). `sudo systemctl start sihamigrate` обязателен (смена типа).
- `servers.is_origin BOOLEAN` — origin/байпас-нода (обычный сервер + флаг; весь
  провижн/трафик переиспользуется). Origin — член пула, балансировщик его выбирает.
- `devices`: `expires_at TIMESTAMPTZ` (месячные), `data_quota_gb_bonus`,
  `user_count` (тир N), **`cdn_front_id` FK cdn_fronts** (закреплённый round-robin
  фронт ОБХОДА — профиль клиента не прыгает между refresh'ами; старт раздачи CDN по
  авто-дублям), **`sub_front_id` FK cdn_fronts** (закреплённый фронт ПОДПИСКИ, role_sub:
  хост URL /sub; назначается при создании/обновлении ключа — Часть 2), **`is_debug BOOLEAN`**
  (debug-ключ из админки — см. ниже), **`debug_config JSONB`** (пер-ключ
  экспериментальный конфиг debug-ключа: `disable_geo_strip`/`container_override` —
  см. ниже).
- `cdn_fronts(id, domain UNIQUE, provider, uplink_method, origin_server_id FK,
  enabled, sort_order, **testing BOOLEAN**, **template VARCHAR** (имя CDN-шаблона из
  cdn_templates.json), **test_path VARCHAR** (для «в тесте»: путь инбаунда origin, через
  который тоннелить тест; пусто → СВОБОДА-вход), **test_uuid VARCHAR(36)** (фикс-UUID
  тест-клиента: контейнер теста идёт под ним, клиент на инбаунд не довешивается → 1 клиент
  на тест-инбаунде), **role_bypass BOOLEAN (деф. TRUE)**, **role_sub BOOLEAN (деф. FALSE)**,
  **params JSONB**)` + **`cdn_front_plans(front_id FK, plan_id FK, PK(front_id,plan_id))`**
  — пер-тарифная привязка role_sub-хоста подписки (окт-2026): фронт БЕЗ строк доступен
  ВСЕМ тарифам как хост /sub, со строками — только перечисленным (как `edge_domain_plans`).
  Касается ТОЛЬКО роли role_sub; role_bypass (АВТО/СВОБОДА) не гейтится. Чистая
  `bypass.fronts_for_plan`, `cdn_fronts_store.set_front_plans` + `list_fronts` отдаёт
  `plan_ids`; фильтр в `device_service._resolve_sub_front_domain`; UI — чекбоксы «Для каких
  тарифов» в карточке фронта. Клиентские CDN-домены →
  провайдер/origin; `params` = механизм обхода per-front (path/uplink/padding/sc*),
  правится в карточке фронта; пусто → дефолты `SUB_CDN_*` из config. **`testing=TRUE`** —
  фронт «в тесте»: не идёт в АВТО/СВОБОДУ, отдаётся отдельным контейнером «Тестирование»
  (см. ниже). **Роли (`SUB_CDN_ROLES_ENABLED`, деф. True):** `role_bypass` — участвует в
  обходе (АВТО/СВОБОДА); `role_sub` — хост URL подписки. У origin с ≥2 `role_bypass`
  фронтами авто-дубли одного клиента раздаются по РАЗНЫМ CDN (чистая
  `bypass.distribute_exit_fronts`: 2 дубля → 2 CDN, 1 → следующий по кругу, старт — sticky
  `cdn_front_id`); одиночный фронт → как было. `device_hwids(device_id, hwid, first_seen, PK)` — N-HWID замок
  (cap = devices.user_count).
- `plans`: **`cdn_testing BOOLEAN`** — в этом байпас-тарифе отдавать тестируемые
  CDN-фронты отдельными контейнерами «Тестирование» (рядом с `built_in_reserve`
  АВТО / `cdn_standalone` СВОБОДА).

**/sub (per-exit модель по маркерам, актуальная):** origin-нода размечается
инбаундами `from-cdn | #<exit_id>` — каждый CDN-вход знает, через какой exit
выходит. `/sub` (`bypass.parse_conn_marker` + `bypass.bypass_render_plan` →
`xray_json.build_subscription(bypass_ctx=)`): для assigned-серверов, у которых
есть совпадающий origin-вход, строится **АВТО-дубль** (fallbackTag через
КОНКРЕТНЫЙ вход → выходной IP не меняется при failover), плюс один контейнер
**СВОБОДА** (имя = display_name origin). origin-ноды из нормального рендера
исключаются. Приставка АВТО — per-node (`servers.auto_suffix`, поле в карточке
сервера) с фолбэком на business_settings. Маркеры на ОБЫЧНЫХ инбаундах:
`Имя | only` (отдельным простым контейнером, не в JSON-балансировщике) и
`Имя | double` (и в контейнере, и отдельным) — Variant A (простой
single-outbound контейнер, имя = часть до `|`); так отдаётся кастомное
подключение (напр. VLESS-WS без security для проводного). Фронт origin —
round-robin sticky (`devices.cdn_front_id`). Старые слои
(`origin_fronts`/`cdn_ctx` в build_subscription) оставлены для тестов/совместимости,
но `/sub` использует `bypass_ctx`.

**Раздача CDN по авто-дублям (Часть 1, окт-2026).** У фронта роли
`cdn_fronts.role_bypass`/`role_sub` (`SUB_CDN_ROLES_ENABLED`, деф. True). Балансировщик
выбирает ОДНУ origin-ноду; `bypass.distribute_exit_fronts` раздаёт её `role_bypass`
фронты по авто-дублям: ≥2 фронта + >1 дубля → РАЗНЫЕ CDN (по одному на дубль, round-robin
от sticky-старта `cdn_front_id`); 1 дубль → следующий по кругу; одиночный фронт → как было.
`_auto[exit]` несёт пер-exit `front_domain`/`front_params`/`template_stream`; xray_json
берёт их с фолбэком на общий фронт контейнера. OFF → один фронт на устройство.

**Новый путь подписки + хост CDN (Часть 2, окт-2026, деф. OFF).** `SUB_PATH`
(business_settings, 8 букв/цифр) — альтернативный путь вместо `/sub` (`/sub` остаётся
навсегда). `SUB_HOST_CDN_ENABLED` (деф. False): ON → новые ссылки используют `SUB_PATH`,
хост = домен role_sub-фронта устройства (`devices.sub_front_id`, sticky; назначается при
создании/обновлении ключа, ротация на update-key сбрасывает `sub_front_id`) либо мастер.
Единый async-билдер `device_service._sub_url(device_id, conn=None)` (ЛК/бот/трайл идут
через него; **debug-ключи ТОЖЕ** — карта debug показывает боевую ссылку + отдельную
«мастер (raw)» `_sub_url_master` для curl-диагностики), чистые `bypass.build_sub_url`/`valid_sub_path`.
Доп. маршрут `/<SUB_PATH>/{device_id}` регистрируется в `lifespan` (смена SUB_PATH →
рестарт sihaweb). Смысл: CDN фронтит origin→master; блокируют CDN → A-запись домена
переназначают на мастер, ссылка продолжает работать (нужны мульти-cert на мастере +
origin nginx-location). **Origin nginx-location автоматизирован** (окт-2026): кнопка в
карточке origin → `node_orchestrator.push_sub_proxy` → node-agent `set-sub-proxy` (сниппет
+ include в appaz, `nginx -t` + откат; `dry_run`/`remove`; пура `sub_proxy_spec`, тест
`test_node_orchestrator`, офлайн `appaz-vpn/deploy/tests/test-set-sub-proxy.sh`). Мастер-
location + мульти-cert — рунбук `docs/runbooks/sub-cdn-host.md`.

**Короткий HEX12 vless-id + ленивая миграция существующих (анти-ТСПУ, окт-2026).**
ТСПУ блокирует длинные UUID в путях. `device_id` в проекте = vless-id на нодах = компонент
URL `/<SUB_PATH>/<id>`. **Новые/ротируемые** устройства уже короткие при `SHORT_UUID_ENABLED`
(`utils.gen_vless_id`=`secrets.token_hex(6)`; `_gen_unique_device_id` проверяет уникальность по
`id ∪ client_uuid`). **Существующие длинные** — ЛЕНИВАЯ НЕВИДИМАЯ миграция (гейт
`SHORT_UUID_MIGRATE_EXISTING`, деф. False), БЕЗ смены URL и БЕЗ disruption.
- **Схема БД:** новая колонка `devices.client_uuid VARCHAR(36)` (nullable). NULL = vless-id на
  нодах == `device_id` (легаси/новые короткие). Задан = короткий HEX12 vless-id ПОСЛЕ миграции
  (URL/`device_id` остаётся длинным). Эффективный vless-id = `COALESCE(client_uuid, id)`
  (`stores/short_uuid.effective_vless_id`).
- **Почему это работает без смены URL:** нода — источник правды для СУЩЕСТВУЮЩЕГО клиента
  (`_v32_sync_attachments` НЕ перезаписывает его id по email), поэтому `/sub` отдаёт id ноды.
  `client_uuid` в БД нужен лишь чтобы ПЕРЕ-создание клиента (reconnect/reconcile/retry) не
  вернуло длинный `device_id` — везде в провижне/сборке конфига `/sub` передаётся эффективный id.
- **Механика:** на `/sub`-рефреше у длинного устройства без `client_uuid`
  (`short_uuid.needs_node_migration`) запускаем `device_service.migrate_node_uuid` **В ФОНЕ**
  (`web._fire_short_migration` fire-and-forget + Redis-лок `short_mig:<id>` + кап `_SHORT_MIG_MAX`
  на воркер) — НЕ блокируя ответ (2 прохода по нодам = секунды, у клиента таймаут). На ЭТОМ
  запросе отдаём длинный; короткий — на следующем рефреше (бэкфон проставил `client_uuid` +
  сбросил `key_string`/кэш). **single** (`user_count<=1`): in-place ротация vless-id
  (`update_client_uuid_on_all_servers`). **multi** (>1, N-HWID): СНАЧАЛА держим старый длинный id
  живым под `email(old)` (`add_client_to_all_servers`), чтобы ещё не обновившиеся устройства ТОЙ
  ЖЕ подписки не отвалились, потом ротируем канонический email на короткий. `email(old)` владелец
  удаляет ВРУЧНУЮ позже — reconcile их не трогает (не матчат формат per-device email). Fail-soft +
  идемпотентно: сбой любой ноды → `client_uuid` НЕ пишем, миграция повторится на следующем `/sub`.
- **Полный шорт URL** (device_id→HEX12) — позже, когда юзер САМ нажмёт «Обновить ключ»:
  `update_device_key` ротирует с ЭФФЕКТИВНОГО `old_uuid` (client_uuid or id), пишет новый короткий
  `device_id` и сбрасывает `client_uuid=NULL`; старая ссылка умирает штатно (клиент переимпортирует).
- Чистое ядро + тесты — `stores/short_uuid.py` (`test_short_uuid`) + `test_reconcile`
  (re-add мигрированного по короткому id). OFF → миграция не запускается (kill-switch). Включать
  ПОСЛЕ `SHORT_UUID_ENABLED`, убедившись что короткий id аутентифицируется на нодах (живой коннект).

**Флаги тарифа РАЗВЕДЕНЫ (сен-2026, фикс бага).** `plans.built_in_reserve` (АВТО-дубли)
и `plans.cdn_standalone` (СВОБОДА) в per-exit модели теперь НЕЗАВИСИМЫ: web.py гейтит
`auto_exits` по `built_in_reserve`, `svoboda` по `cdn_standalone` при сборке `bypass_ctx`.
Раньше per-exit модель их игнорировала (всегда отдавала оба) → баг «сняли СВОБОДУ, но
АВТО-дубли тоже пропали». Теперь: АВТО без СВОБОДЫ, СВОБОДА без АВТО, или оба — по галкам.
Регресс — `test_cdn_reserve.test_bypass_ctx_auto_without_svoboda`.

**Тестируемые CDN-фронты → контейнеры «Тестирование» (сен-2026).** Новый CDN проверяют
на реальных устройствах, не подмешивая в боевой обход: у фронта галка «в тесте»
(`cdn_fronts.testing`), у байпас-тарифа — «Тестируемый CDN» (`plans.cdn_testing`).
Тогда `/sub` (`bypass.split_fronts_by_testing` + `testing_front_containers`) отдаёт по
ОТДЕЛЬНОМУ контейнеру «Тестирование» на КАЖДЫЙ тестовый фронт origin-ноды (несколько →
`Тестирование-1/-2…`), туннель через тот же exit-вход, что и СВОБОДА, но по тест-домену
и его механизму (front_params). **Тестовые фронты НИКОГДА не идут в АВТО/СВОБОДУ**
(split на входе), а боевые — не попадают в «Тестирование». Ограничение: у origin-ноды
нужен ≥1 БОЕВОЙ фронт (через него выбирается origin и провижн) — тест отдаётся
дополнительно к нему. Снял галку «в тесте» → фронт вернулся в обычную ротацию.
Имя правится `BYPASS_TESTING_NAME` (business_settings, дефолт «Тестирование»). Тесты —
`test_bypass.test_split_fronts_by_testing`/`test_testing_front_containers`,
`test_cdn_reserve.test_bypass_ctx_testing_containers`.
⚠️ **Тест-фронт ДОЛЖЕН быть привязан к origin-ноде** (`cdn_fronts.origin_server_id`): он
фильтруется по `origin_server_id == origin`, иначе в подписку не попадёт (частый «не
добавляется», когда origin = «не привязан»).

**Через какой инбаунд origin тоннелить тест — пер-фронт `cdn_fronts.test_path` (окт-2026).**
Раньше тест всегда шёл через СВОБОДА-вход origin. Теперь у тест-фронта можно задать ПУТЬ
конкретного инбаунда origin (`test_path`, карточка CDN-фронта → «Тест: путь инбаунда
origin»): тест туннелится через ИМЕННО этот инбаунд — **в т.ч. служебный/тестовый БЕЗ
маркера `| #id`** — и клиент довешивается на него при провижне. Так CDN-фронт
обкатывается на существующем сервере, без отдельного exit. Реализация: `get_origin_exit_links`
строит `path_map {path: inbound_id}` по eligible-инбаундам origin и принимает
`extra_keep_paths` (пути тест-фронтов → в keep-набор провижна), возвращает 3-й элемент
`path_map`; `web.get_subscription` собирает `_test_paths` и прокидывает их; чистая
`testing_front_containers(valid_paths=)` выбирает `test_path` если он в `path_map`, иначе
fail-soft на СВОБОДА-вход; пусто → СВОБОДА-вход (прежнее поведение). `params.path` фронта
для контейнера по-прежнему вырезается (путь только через `test_path`). БД: `ALTER TABLE
cdn_fronts ADD COLUMN test_path VARCHAR(255) DEFAULT ''`. Тесты —
`test_bypass.test_testing_front_containers_test_path`,
`test_eligible_inbounds.test_inbound_path_extracts_xhttp_ws`.

**ФИКС-UUID тест-клиента — `cdn_fronts.test_uuid` (окт-2026).** Проблема: без него тест-
контейнер шёл под UUID устройства, и `extra_keep_paths` довешивал КАЖДОЕ cdn_testing-устройство
на тест-инбаунд → там копились десятки клиентов (должен быть один — тестовый). С `test_uuid`:
контейнер идёт под этим фикс-UUID (а не устройства), и клиент на инбаунд НЕ довешивается (web.py
исключает фронт из `_test_paths`) → на тест-инбаунде ровно 1 клиент (владелец добавляет этот UUID
в панели ноды сам). Реализация: `testing_front_containers` кладёт `uuid` в спеку; `xray_json`
testing-loop берёт `_t.get("uuid") or bctx["uuid"]`. БД: `ALTER TABLE cdn_fronts ADD COLUMN
test_uuid VARCHAR(36) DEFAULT ''`. Тест — `test_bypass.test_testing_front_containers_test_uuid`.
UI: поле «Тест: UUID тест-клиента» + шаблон обхода стал выпадающим списком (`_loadCdnFrontTemplates`
из `cdn_templates.json` по записям с `client_stream`). ⚠️ Накопившиеся до этого лишние клиенты на
тест-инбаундах чистятся вручную в панели ноды (оставить только тест-UUID).

**PLAIN-подписка обхода (не-JSON, `sub_format='plain'`) — per-exit ссылки (ROUND 5).**
Раньше plain отдавал origin-входы `from-cdn` СЫРЫМ инбаундом (`security=none` + свой домен)
— у клиента не работало (к nginx origin на :443 нужен TLS). Теперь `api/web._bypass_plain_links`
(гейт `SUB_CDN_ENABLED and is_bypass`): origin убирается из обычного рендера, и на КАЖДЫЙ
`from-cdn | #<exit_id>` эмитятся отдельные РАБОЧИЕ ссылки — по одной на хост из
`SUB_BYPASS_PLAIN_HOSTS` (`own`=свой домен origin, прямой тест тоннеля; `cdn`=CDN-фронт,
боевой путь; дефолт оба). Ссылка — `xray_api.build_exit_plain_links` (чистая):
vless + `type=xhttp` + **`security=tls`** + `path=/exit-N` + `mode=packet-up`; форк-параметры
packet-up (padding/`uplinkHTTPMethod`/`sc*`, 1:1 с рабочим `xray_json.build_cdn_outbound`)
идут в query-параметр **`extra`** (URL-encoded JSON = `xhttpSettings.extra`) — плоские
xhttp-поля клиент игнорирует, читает из `extra`; без него плоская ссылка давала клиентские
дефолты → рукопожатие packet-up не сходилось, нет пинга. Имя «<exit display_name> ·
<свой домен|CDN>». БЕЗ AUTO (в отличие от JSON).
Релей `from-origin-vision` сюда не попадает (не origin-вход + `_eligible_inbounds` прячет).
Обычные (не-origin) серверы устройства — как раньше. Fail-soft: ошибка → обычный рендер.
Тесты — `bypass.plain_host_labels` + `build_exit_plain_links` (`tests/test_bypass.py`).
**Фикс окт-2026 (тест-входы):** привязка клиента теперь через `xray_api.get_origin_exit_links`
(keep = ВСЕ размеченные exit'ы, identity-decide) вместо `get_client_links_grouped` БЕЗ keep.
Раньше grouped привязывал клиента ко ВСЕМ eligible-инбаундам origin, включая ТЕСТОВЫЕ/
служебные (по конвенции админа у них в имени нет ни `|`, ни `#` → `parse_conn_marker`
`kind='normal'`) — клиент висел на тест-входах в панели. get_origin_exit_links делает attach
только к `| #id`-входам и DETACH остальных, поэтому тест-входы к клиенту не привязываются.

**Механизм обхода (метод аплоада / padding / sc*) — ПЕР-ФРОНТ, включая plain (сен-2026).**
`_bypass_plain_links` резолвит механизм тем же `bypass.front_params` (колонка
`cdn_fronts.uplink_method` + `params` поверх дефолтов `SUB_CDN_*`), что и JSON-подписка
(`resolve_origin_fronts`→`build_cdn_outbound`). Раньше в plain-пути стоял хардкод
`config.SUB_CDN_UPLINK_METHOD` → пер-фронт метод в plain НЕ долетал («бэкенд слал только
OPTIONS»). **Повод: ТСПУ на LTE глушит аплоад по методу `OPTIONS`** (на WiFi проходит,
короткое соединение живёт, длинный аплоад режется → «нет пинга»). Лечение — переключить
фронт на **POST**: Админка → CDN-фронты → «uplink метод» (в дропдаун добавлен `POST` рядом
с `OPTIONS`/`GET`; backend валидирует OPTIONS/GET/POST/PUT/PATCH/HEAD). На стороне CDN
(Selectel/Yandex) разрешить `POST` в списке методов ресурса; origin nginx `map OPTIONS→POST`
POST пропускает как есть (`default $request_method`). Тесты —
`test_cdn_reserve.test_cdn_outbound_uplink_post_tspu_bypass`,
`test_bypass.test_front_params_uplink_post_tspu`.

**Расширенные `params` фронта + карта единого источника (сен-2026).** `params` фронта
(`build_cdn_outbound` + `_XHTTP_OVERRIDABLE`) теперь задаёт и КЛИЕНТСКИЕ поля (ноде
совпадать не нужно): `alpn`, `fingerprint` (пер-фронт важнее глобального
`SUB_CDN_FINGERPRINT`; ⚠️ вернули пер-фронт по запросу — старый `qq` в params снова
применится), `sockopt`, и схему packet-up, которую origin-инбаунд НЕ задаёт
(`uplinkHTTPMethod`, `uplinkDataPlacement`/`sessionIDPlacement`/`seqPlacement` — клиент
решает). `xPadding*`/`mode`/`path` — по-прежнему ДОЛЖНЫ совпадать с инбаундом (менять
только вместе с нодой). **Единый источник на слой (без рассинхрона):** outbound —
`params` фронта; DNS-геосплит+routing — `routing.json` (bypass-контейнер honor'ит его,
`build_standalone_cdn_profile`); policy — `SUB_JSON_POLICY_*`; observatory —
`SUB_JSON_OBSERVATORY_*`+пер-пул. Полная карта — корневой `CLAUDE.md` → «Карта
конфигурации обхода». Тесты — `test_cdn_reserve.test_cdn_outbound_client_side_params_alpn_sockopt`,
`*_fingerprint_per_front_over_global`, `*_packet_up_placement_params`.

**CDN-шаблоны обхода (пара-блоб — сен-2026).** ТСПУ меняет механизm packet-up
часто → чтобы нода и клиент не разъезжались, механизм = ОДНА запись. `core/cdn_templates.json`
(Админка → Файлы, hot-reload, вне git, деплой не затирает; `stores/config_files` +
`.example`) = карта `{имя: {client_stream, node_stream, note}}`. Колонка **`cdn_fronts.template`**
(VARCHAR) — фронт выбирает шаблон по имени.

- **Фаза 1 (клиент).** Задан шаблон → `client_stream` отдаётся клиенту ВЕРБАТИМ:
  `build_cdn_outbound(template_stream=)` берёт streamSettings блоба, подставляя только
  уникальное (uuid/адрес + `xhttpSettings.host`/`.path` per-exit + `tlsSettings.serverName`);
  `params`/дефолты SUB_CDN_* игнорируются. Пусто → прежнее поведение (params+config).
  Резолв — `stores/cdn_templates.py` (`parse_templates`/`client_stream`, чистые); прокидка —
  `bypass.resolve_origin_fronts`/`testing_front_containers` несут ИМЯ, web.py грузит файл раз
  и резолвит блоб в `bypass_ctx.template_stream` (+ per-testing).
- **Фаза 2 (нода) — РЕАЛИЗОВАНО.** Кнопка «Синхронизировать инбаунды ноды» в карточке
  origin (модалка провижна) перезаписывает `stream_settings` ВСЕХ from-cdn инбаундов ноды
  нода-частью (`node_stream`) выбранного шаблона, СОХРАНЯЯ уникальный `xhttpSettings.path`
  каждого (единственное уникальное ВНУТРИ stream_settings; port/listen/remark/tag —
  отдельные колонки, не трогаются). Цепочка: `POST /admin/api/origin/{id}/sync-inbounds`
  `{template, dry_run}` → `cdn_templates.node_stream` → `node_orchestrator.sync_origin_inbounds`
  → SSH-глагол **`sync-from-cdn`** (node-agent.sh: один проход по инбаундам, jq-подстановка
  path, UPDATE колонки stream_settings, ОДИН `restart x-ui` на всё). Инвариант подстановки —
  чистая `node_orchestrator.node_stream_for_path` (тест=бой). `dry_run=true` (дефолт кнопки —
  чекбокс модалки) — нода только считает `{scanned,updated,skipped}`, ничего не пишет/не
  рестартит; живая запись ТОЛЬКО при `NODE_SSH_ENABLED`. Инбаунд с пустым path пропускается
  (не клобберим); уже совпадающий — не считается изменённым (идемпотентно). Так механизм
  packet-up ноды приводится к тому же blob'у, что client_stream того же шаблона — единый
  источник, без ручной правки инбаундов по одному (альтернатива клонированию из живого
  эталона `node_orchestrator.clone_from_cdn_inbound`, которое остаётся для СОЗДАНИЯ новых exit).

Тесты — `test_cdn_templates` (client_stream/node_stream), `test_node_orchestrator`
(`node_stream_for_path`), `test_cdn_reserve.test_cdn_outbound_template_stream_verbatim`,
offline `appaz-vpn/deploy/tests/test-sync-from-cdn.sh` (боевой глагол на фейковой БД).

**Клиентская КОНФИГУРАЦИЯ подключения инбаунда (окт-2026, под флагом
`SUB_INBOUND_CLIENT_STREAM_ENABLED`, hot, деф. True — безопасно: без сохранённой правки выдача
байт-в-байт прежняя).** Владелец в разделе Inbounds ВИДИТ ПОЛНЫЙ клиентский outbound, который
КАЖДЫЙ инбаунд отдаёт в JSON-подписке (populated-редактор «Конфигурация подключения (JSON)»), и
может переопределить его целиком ТОЛЬКО для этого подключения — без хардкода клиентских
stream-настроек (xhttp keepalive, fingerprint, alpn, mux, multiMode, sockopt и т.п.). Это ответ на
запрос «хочу видеть и править реальный конфиг каждого подключения», а не абстрактные шаблоны-фрагменты
(прежняя модель `inbound_templates.json` + дропдаун «Шаблон» УБРАНА — путала).
- **Показ (populated):** `/admin/api/inbounds/all` рендерит на каждый инбаунд полный клиентский
  proxy-outbound (`xray_api.render_inbound_client_outbound` → `_build_link_for_inbound` +
  `uri_to_outbound`, uuid/пароль — плейсхолдер) БЕЗ контейнерного boilerplate (dns/policy/routing/
  socks-инбаунды/observatory/balancer — они едины на всю подписку и правятся отдельно: policy —
  `SUB_JSON_POLICY_*`, dns/routing — `routing.json`). `client_outbound_json` = что реально уйдёт
  (с применённой правкой), `client_outbound_default_json` = нода-дефолт (для «Сбросить»).
- **Хранение:** `inbound_host_overrides.client_stream_json TEXT` — полный `streamSettings`-override
  ТОЛЬКО этого инбаунда (NULL = нода-дефолт). `set_client_stream` на сохранении нормализует вход
  (принимает полный outbound → берёт `streamSettings`, или голый streamSettings) через
  `xray_api._inbound_stream_override` (одна точка истины — ею же инжектит выдача). Колонка
  `client_template` — ЛЕГАСИ (абстракция шаблонов убрана), всегда NULL.
- **Применение (вербатим + идентичность):** правка едет в URI приватным параметром **`_sihastream`**
  (b64 JSON = полный streamSettings), который `panel/xray_json._stream_settings` применяет ВЕРБАТИМ
  через `merge_client_stream_override`: клиентские поля владельца — как есть, НО идентичность ноды
  (`network`/`security`/`host`/`serverName`/`path`/`serviceName` + reality-ключи) ВСЕГДА берётся из
  нода-базы (иначе правка заморозила бы host/путь и порвала рукопожатие при смене домена инбаунда).
  `_sihastream` в итоговый конфиг не попадает. Инъекция — `xray_api._apply_override_to_urls` (за
  `apply_client_stream`), JSON-путь: `get_client_links_grouped(apply_client_stream=True)` (из JSON-ветки
  `web.get_subscription`) → `_client_links_for_server` → `_apply_overrides_to_links`.
  - **ВСЕ транспорты, включая hysteria (баг-фикс окт-2026).** Раньше `uri_to_outbound` для hysteria
    строил outbound напрямую, минуя `_stream_settings`/`_decode_sihastream`, а в
    `merge_client_stream_override` не было ветки hysteria → правка инбаунда hysteria молча
    игнорилась (бейдж есть, превью и выдача — нода-дефолт). Теперь hysteria-ветка `uri_to_outbound`
    декодит `_sihastream` и зовёт `merge_client_stream_override`; hysteria-ветка merge держит ИЗ НОДЫ
    `hysteriaSettings.auth`/`version` + `finalmask` (salamander-обфускация), serverName — из tls-блока;
    клиентское (udpIdleTimeout/fingerprint/allowInsecure) — из правки. ⚠️ auth в превью = плейсхолдер-
    UUID (`_PREVIEW_UUID`), поэтому форс auth из ноды КРИТИЧЕН. Тесты — `test_merge_hysteria_*`,
    `test_uri_to_outbound_hysteria_applies_override`.
  - **ПУЛ-подключения (баг-фикс окт-2026).** `_pool_connection_profiles` звал `get_client_links_grouped`
    БЕЗ `apply_client_stream=True` → правка инбаунда в пулах подключений (в т.ч. игровые hysteria-пулы)
    не применялась ни на каком транспорте. Теперь оба вызова (served/solo) передают `apply_client_stream=
    True`. ⚠️ У уже-сохранённой правки инбаунда в пуле она НАЧНЁТ применяться после деплоя — проверить/
    «Сбросить к стандарту» при сомнении (идентичность ноды форсится, коннект не рвётся).
- **Безопасность выдачи (JSON):** нет сохранённой правки у инбаунда ИЛИ флаг OFF (глобальный
  kill-switch) → `_sihastream` не добавляется → **выдача байт-в-байт прежняя** (xhttp keepalive
  `_XHTTP_PACKET_UP_KEEPALIVE` на месте). Легаси-панели (не v3.2) правку не получают.
- **Та же правка применяется и к PLAIN (vless) подписке — `SUB_PLAIN_CLIENT_STREAM_ENABLED`
  (hot, деф. FALSE; окт-2026).** Запрос владельца: «иногда отдаю vless, когда JSON ломается, чтобы
  клиенты не остались без VPN — vless должен отдавать те же правки». `_sihastream` в plain не годится
  (обычный vless-клиент его игнорит), поэтому клиентские поля правки кладутся ПРЯМО в query панельной
  ссылки чистой `panel/xray_json.client_stream_url_patch(network, security, override_ss)`:
  `tlsSettings.fingerprint→fp`, `alpn(list)→alpn(csv)`, reality `fingerprint→fp`/`spiderX→spx`,
  xhttp `mode→mode` и `xhttpSettings.extra→` query-параметр **`extra`** (JSON ВЕРБАТИМ — типы
  значащие: `"65536"`/`0`/`""` НЕ нормализуем, ровно как `build_exit_plain_links`). `network`/`security`
  берутся из ПАНЕЛЬНОЙ ссылки (у xhttp за nginx нода `security=none`, а клиент `tls` — важно читать
  из ссылки, не из ноды). Идентичность ноды (host/path/sni/транспорт/reality-ключи) НЕ трогаем —
  остаётся из панельной ссылки. **Безопасно по построению:** plain получает ТОТ ЖЕ effective-конфиг,
  что и JSON (у обоих — `merge` той же правки), а JSON уже рабочий. Инбаунд БЕЗ правки / флаг OFF →
  plain-ссылка байт-в-байт прежняя. Боевой путь — `xray_api._apply_override_to_urls(
  plain_client_stream=True)`, прокинут из `get_client_links_from_all_servers` (/sub-refresh) +
  `add_client_to_all_servers`/`update_client_uuid_on_all_servers` (провижн/ротация, пишут
  `key_string`), флаг читается там через `config.SUB_PLAIN_CLIENT_STREAM_ENABLED`. ⚠️ Деф. FALSE:
  packet-up боевой, vless — аварийный fallback; включать осознанно и проверить импорт на клиенте.
- Чистое ядро+тесты — `panel/xray_json.merge_client_stream_override`, `client_stream_url_patch`,
  `xray_api._inbound_stream_override`/`render_inbound_client_outbound`
  (`tests/test_inbound_client_stream.py`). Проверка «байт-в-байт» на реальном устройстве —
  `scripts/verify_inbound_client_stream.py` (via `sihabackfill@`). URL-патч (`url_params`) и его
  эндпоинт остаются для обратной совместимости, но из UI убраны — новый редактор их замещает.

**JSON-подписка: xhttp `extra`/`mode` из НОДЫ (`SUB_JSON_XHTTP_FROM_LINK`, hot, деф. FALSE; окт-2026).**
Диагноз (боевой кейс окт-2026): владелец меняет xhttp на ноде (xmux.maxConnections 4→2,
scMaxEachPostBytes), в PLAIN это доходит (ссылка несёт `extra` панели всегда), а в JSON НЕТ —
`_stream_settings` для xhttp берёт packet-up из зашитой константы `_XHTTP_PACKET_UP_KEEPALIVE`
(«JSON почти не почувствовал ноду»). Фикс: при флаге `_stream_settings` читает `extra`/`mode`
из query панельной ссылки (= реальный `xhttpSettings` ноды, как упаковал 3x-ui) и накрывает ими
скелет → JSON отдаёт те же packet-up-поля, что plain. ⚠️ node↔client МОГУТ отличаться штатно
(совпадать обязаны лишь `xPadding*`/`mode`); флаг делает их 1:1 с нодой. Ссылка без `extra`
(не-packet-up xhttp) → скелет (фолбэк). Клиентская правка инбаунда (`_sihastream`) мерджится
ПОВЕРХ. Деф. FALSE = прежний скелет; включать осознанно (JSON — основной формат), проверить
импорт. Тесты — `test_inbound_client_stream.py::test_stream_settings_xhttp_from_link_*`.

**Редактируемый JSON скелета контейнера (`SUB_CONTAINER_OVERRIDE_ENABLED`, hot, деф. FALSE; окт-2026).**
Запрос владельца: «нужна возможность править универсальные (для всех 3 клиентов) настройки контейнера
как JSON — отключить quic в sniffing / выключить sniffing для некоторых подключений, и на будущее».
Вместо колонки на каждое поле — **deep-merge JSON-патч по whitelist'у**. **Редактируются:** `inbounds`
(sniffing: enabled/destOverride/routeOnly), `log` (loglevel), `policy` (levels.0). **Авто-части защищены**
(ключи из оверрайда игнорятся): `outbounds` (Inbounds JSON), `dns`/`routing.rules` (routing.json/
ru_direct.json), `routing.balancers[].selector`/`fallbackTag` + `burstObservatory.subjectSelector`
(из тегов нод), `remarks`/`meta` (имя сервера). observatory interval/timeout + balancer strategy —
в структурных пер-пул полях / `SUB_JSON_*` (там auto-части мешают, в JSON не кладём). **Два уровня
(deep-merge):** глобальный `core/container.json` (Админка → Файлы, hot; в git только `.example`;
применяется ко ВСЕМ контейнерам) → пер-пул `server_pools.container_json` (только пулы подключений,
`build_connection_profile`). Серверные balancer-контейнеры (`build_profile` через `build_subscription`,
без overrides) получают ТОЛЬКО глобальный. **`_deep_merge`:** список словарей (`inbounds`) → по индексу
(патч inbounds[0] не переписывая); список скаляров (`destOverride`/`alpn`) или пустой → ЗАМЕНА целиком
(иначе нельзя убрать `quic`). `inbounds` мерджим только у форков (у vanilla `inbounds:[]` — листенер не
навязываем, второй bind 10808 на десктопе ронял бы VPN). Чистые — `xray_json.apply_container_override`/
`_deep_merge`/`load_container_override`(кэш по mtime, нет файла→{})/`_resolve_container_override`
(глобаль+пер-пул). Вызов в конце 3 билдеров (`build_profile`/`build_connection_profile`/
`build_standalone_cdn_profile`) за флагом. Пер-пул правится в карточке пула → «Оверрайд скелета
контейнера (JSON)»; валидация JSON — в `/admin/api/pool/v2` + `pool_overrides.normalize_pool_v2_input`.
Прежняя колонка `route_only` влилась сюда (`inbounds[0].sniffing.routeOnly`) — удалена. Тесты —
`test_xray_json.py` (`deep_merge`/`apply_container_override`/`build_*_container_override`/
`load_container_override`), `test_pool_overrides.py` (`container_json`). Деф. FALSE → байт-в-байт.

⚠️ **Маркер `#<id>` парсится ПРЕФИКСОМ, а не всей строкой.** 3x-ui при генерации
клиентской ссылки дописывает к remark инбаунда суффикс `-<email>`, поэтому фрагмент
приходит не `from-cdn | #4`, а `from-cdn | #4-6727982_8D30`. `parse_conn_marker`
матчит `#<id>` в начале директивы (за ним конец строки или не-цифра) и `only`/`double`
как первый токен (за ним конец или `-<email>`) — иначе `exit_id` был пуст и ни АВТО,
ни СВОБОДА не рендерились (баг сен-2026, `tests/test_bypass.py`). После правки рендера
существующие устройства подтянут АВТО/СВОБОДА не мгновенно: серверный кэш `/sub` — 60с
(`sub_cache.RESP_CACHE_TTL_SEC`), но сам клиент HAPP авто-обновляет подписку раз в 6ч —
нужен ручной refresh в клиенте или ротация ключа.

⚠️ **JSON-контейнер логирования (`SUB_JSON_LOGLEVEL`, дефолт `none`, hot-reload).** Раньше
HAPP-контейнерам (`client_kind=="happ"`) жёстко проставлялся `log:{loglevel:"warning"}`, а
incy/v2raytun `log`-поля не получали вовсе — но **без явного `log` xray логирует как
`warning` по умолчанию**, так что писали логи ВСЕ. Логи копились на устройстве (обычная
«очистка кэша» не удаляла, только «очистить все данные») и в какой-то момент роняли старт
ядра: у клиента «пинг есть, интернета нет» (перемежающийся, ярче всего на HAPP-Android).
Теперь `panel/xray_json._apply_log_level` ставит `log:{loglevel:config.SUB_JSON_LOGLEVEL}`
**всем** клиентам; дефолт `none` (логи не пишутся), пустое значение флага → поле `log` не
добавляется. Флаг — **hot-reload** (business_settings, `_HOT_KEYS`): можно поднять до
`info`/`debug` в админке на короткий дебаг и вернуть `none` без рестарта; следующий
/sub-рендер применит (серверный кэш `/sub` — 60с; клиент подтянет по авто-апдейту или
ручному refresh). Правится и в `.env`. Миграция не нужна. Отдельно: призрак «Encrypted #N»
в HAPP — crypt5-дубликат подписки от кнопки «Добавить» (`APP_LINK_HAPP_CRYPT5_ENABLED`);
лечится либо выключением флага в админке, либо руками (не жать «Добавить» повторно,
удалять дубли).

**Debug-ключи (админка → «Debug-ключи», `api/admin/debug_keys.py`).** «Ничейный»
ключ под выбранным тарифом для проверки, что именно отдаёт `/sub` разным клиентам.
`device_service.add_debug_device` — провижн как обычное устройство (живые ссылки),
владелец — служебный юзер `users_store.ensure_debug_user` (login `__debug_keys__`),
строка помечена `devices.is_debug=TRUE`. Такие ключи: НЕ биллятся (`billing.py` +
`bypass_billing.py` фильтруют `is_debug`), не истекают, освобождены в `/sub` от
HWID-enforce и IP-лимита (ранний `sub_cache.is_debug_device` — Redis-set
`sub:debug_ids`, наполняется при create/delete). Владельца нельзя soft-delete
(нет `subscription_stopped`). В UI: список + curl-команды на каждый UA
(incy/happ/v2raytun/generic) + app-link превью с тумблером крипто/обычная
(`build_app_link(..., crypto=True|False|None)` — override не трогает боевые
`APP_LINK_*`). Удаление — `delete_device` (снимает клиента с серверов) + srem из set.

**Пер-ключ ЭКСПЕРИМЕНТАЛЬНЫЙ конфиг (`devices.debug_config` JSONB, окт-2026).** Чтобы
обкатать новое поведение `/sub` на СВОЁМ ключе до раскатки: в карточке debug-ключа —
чекбокс «Не резать гео (полный Xray-конфиг для v2raytun desktop)» + textarea «Оверрайд
скелета контейнера (JSON: inbounds/log/policy)». Сохраняется в `devices.debug_config`
(`POST /admin/api/debug/config`), применяется ТОЛЬКО к этому ключу (обычных не касается;
/sub для debug и так обходит кэш → видно сразу). Нормализация — чистая
`xray_json.sanitize_debug_config` (whitelist, тест=бой). `disable_geo_strip` → web.py
считает `keep_geo` (`debug_keep_geo`: пер-ключ важнее глобального дефолта
`SUB_DEBUG_DISABLE_GEO_STRIP`) и прокидывает в `_routing_for_client` + 5 билдеров +
`_pool_connection_profiles`; `container_override` → `apply_container_override` поверх
каждого контейнера (даже если глобальный `SUB_CONTAINER_OVERRIDE_ENABLED` off). Действует
на JSON-тарифе (plain скелета не имеет). Цель v1 — проверить, поднимет ли v2raytun desktop
ядро Xray (а не sing-box) с полным гео и заработает ли голос. Детали — CLAUDE.md «Подписка».

**Пулы: стратегия/observatory — только глобальные (окт-2026).** Пер-пул колонки
`server_pools.balancer_strategy/observatory_interval/observatory_timeout` НИКОГДА не
применялись: observatory/балансировщик есть только у мультитранспортного контейнера
сервера (`build_profile`), а он собирается в `build_subscription` без пер-пул `overrides`
(обычный пул → один least-loaded сервер обычным контейнером; connection/split → вообще
без observatory). Эти поля убраны из UI пула; `SUB_JSON_BALANCER_STRATEGY`/`SUB_JSON_
OBSERVATORY_*` — глобальные. (`routing_ref`/`policy_*`/`inbound_protocol`/`container_json`/
`split_primary` остаются — они живые для connection/split/lifeline.)

**/sub (предыдущая модель, `panel/xray_json.build_subscription` + `api/web.py`):**
origin-нода из тарифа рендерится НЕ как обычный контейнер (её прямые ссылки
бесполезны — инбаунд from-cdn без TLS), а как **CDN-контейнер**: единственный
xHTTP-outbound через фронт, **имя = display_name сервера** (без хардкода «СВОБОДА»),
внизу списка. CDN-домены фронта раздаются **round-robin** (`redis INCR cdn:front_rr`
на первом /sub) и закрепляются в `devices.cdn_front_id`. Чистая логика —
`stores/bypass.resolve_origin_fronts` (стики + round-robin + merge params) и
`front_params`/`pick_front_round_robin` (тесты `tests/test_bypass.py`,
`tests/test_cdn_reserve.py`). Старая модель (АВТО-дубли/СВОБОДА по флагам через
`cdn_ctx`) оставлена в `xray_json` для обратной совместимости, но /sub её не зовёт.

**Месячный биллинг:** `stores/bypass` — `bypass_price`(сетка N→цена),
`next_monthly_expiry` (тот же день следующего месяца в 12:00; февраль/
несуществующий день → +30д хардкодом), `monthly_renewal_decision`,
`plan_monthly_actions`; воркер `workers/bypass_billing.py` (юнит `sihabypass`,
`BYPASS_BILLING_ENABLED=false` = dry-run). Подневный `_BULK_BILLING_SQL` исключает
`billing_period='month'`.
- **Стоп месячной подписки — в истории ЛК (2026-09).** При `action='expire'` (истёк +
  нет денег / снят автопродление) воркер пишет amount-0 `transactions(type='action')`
  «Месячная подписка остановлена» — только для ВПЕРВЫЕ останавливаемых (`_SELECT` тянет
  `was_paused`; иначе давно истёкшее устройство спамило бы запись каждый ежедневный прогон).
  Текст — чистая `bypass.monthly_expire_note(device_short, auto_renew)` (ветвится по
  auto_renew: недобор → «пополните счёт»; тумблер снят → «автопродление выключено»). Тест —
  `test_bypass.py::test_expire_note_*`.

**Покупка месячного (`device_service.add_device(user_count=)`):** тариф с
`billing_period='month'` списывается РАЗОВО по сетке ТАРИФА (`effective_tier_prices`
плана → `bypass_price(user_count)`; окт-2026 — только сетка тарифа, без фолбэка на
глобальную); ставит
`devices.expires_at = next_monthly_expiry(now)` + `devices.user_count`. Нет цены
за выбранный тир → DeviceError. Клиент ВЫБИРАЕТ число пользователей при покупке:
ЛК (`add-step1-modal` → `#monthly-users-block`, `onAddPlanChange/onAddUsersChange`)
и бот (FSM `AddDevice.waiting_users`, `dev_addusers:{n}`) шлют `user_count` в
`/api/device/add`. Цена/лейбл тарифа: месячный показывается как «от N ₽/мес»
(минимальный тир) — в ЛК (`_addPlanLabel`), боте (`_plan_button_label`) и
админ-списке (`_planPriceLabel`); подневный фильтр `price>0` в ЛК-селекте
дополнен `|| billing_period==='month'` (иначе месячный с price_per_day=0
прятался). `get_plans`/`get_plans_for_user`/`get_plan` отдают
`billing_period/is_bypass/price_tiers/data_quota_gb`.

**Защиты целостности тарифов/тиров (окт-2026, чистые в `stores/bypass.py`, тест=бой):**
- **Кривой тариф НЕ показывается клиенту.** `bypass.plan_sellable(plan, has_binding=)` —
  клиенту не предлагается тариф, который не заработает: (1) месячный обход-тариф БЕЗ
  валидной сетки цен (клиент выбрал бы тир без цены → `tier_unavailable`); (2) ЛЮБОЙ
  тариф БЕЗ привязанных серверов/пулов (`plan_servers∪plan_pools` пусты → `/sub`
  пустой). Фильтр — в `users_store.get_plans`/`get_plans_for_user` ТОЛЬКО при
  `active_only=True` (клиентский список), `has_binding` — один запрос
  `plan_servers∪plan_pools`; админ (`active_only=False`) видит такой тариф, чтобы
  починить. Подневный с нодами — всегда продаётся.
- **Нельзя убрать тир, который используют подписки.** `bypass.tiers_missing_for_devices(
  new_grid, used_counts)` — при сохранении МЕСЯЧНОГО тарифа (`api/admin/servers.
  api_plans_save`) сверяем новую сетку с `user_count` действующих устройств; убираемый
  используемый тир → отказ (иначе подписки повисли бы `tier_unavailable`). В UI карточки
  тарифа используемые тиры залочены: номер readonly, вместо «×» — замок с подсказкой
  (`used_tiers` из `GET /api/plan/{id}/bindings`, `admin_dashboard.js:_priceTierRowHtml/
  renderPriceTiers`). Серверная проверка — авторитет, UI — предотвращение.
- **Нельзя удалить тариф в использовании** — `api_plans_delete` блокирует, если на тариф
  ссылаются устройства (было и раньше).

**Изменение числа пользователей (`device_service.change_user_count`):** кнопка в
карточке месячного устройства (ЛК `#manage-users-block`/`changeDeviceUsers`; бот
`dev:users:`/`dev:setusers:`). Повышение тира → доплата разницы по сетке (полная,
до конца оплаченного месяца), понижение → без возврата, сразу. Endpoint
`/api/device/change_users`. Обновляет `devices.user_count`, чистит sub-кэш
(hwid-cap = user_count берётся в /sub из свежей БД).

**Смена тарифа (`device_service.change_device_plan`):** после смены зовёт
`rebalance_device(actor="plan_change")` — перерешает серверы нового тарифа,
провижнит клиента, перегенеривает key_string и чистит кэш → /sub подхватывает
смену сразу (раньше требовалось ручное «Обновить ключ»). Для месячного тарифа
смена тарифа не предлагается — только изменение числа пользователей.

**Кабинет-бейдж (`_compute_sub_status`):** warning `any_paused` считает только
паузы от нехватки баланса (`is_paused AND auto_renew`); осознанно выключенное
пользователем автопродление (`is_paused AND NOT auto_renew`) «Пополните баланс»
не зажигает.

**Резолвинг серверов (`server_store.resolve_servers_for_plan` +
`plan_routing_data`):** origin-ноды (is_origin) выдаются в резолв ТОЛЬКО
bypass-тарифам (`_origin_filter_sql`: для не-bypass добавляет
`AND is_origin=FALSE`). Иначе origin с 0 трафика = «наименее нагруженный» член
пула → обычный клиент садился на обход-ноду (баг сен-2026). Для bypass origin
остаётся членом (рендерится как CDN-контейнер). Уже осевшие на origin легаси-
устройства чинятся сами: assigned без origin → /sub отдаёт без него, pull-GC
снимает клиента с origin. Рекомендация: держать origin в ОТДЕЛЬНОМ пуле под
bypass-тариф, не смешивать с обычными.

**Кабинет (`web._compute_sub_status` + `users_store.calculate_daily_cost`):**
`calculate_daily_cost` считает только ПОДНЕВНЫЕ устройства
(`billing_period='day'`) — месячные оплачены отдельно, иначе кабинет уводил бы
юзера в «остановлено». `_compute_sub_status(has_active_monthly=)`: при
`subscription_stopped`, но живом месячном устройстве, бейдж = жёлтый «Пополните
баланс» (подневные на паузе, месячное активно), а не красный «Остановлен».

**«Остаток подписки» = прогноз ПОСЛЕДНЕЙ отключённой подписки (окт-2026, v3).**
v2 (ниже, история) считал `floor(balance/eff) + prepaid_дальней_месячной` — грубо: не
симулировал ни продления месячных, ни гибель дневных, а амортизация месяц/30 в баланс-ранвей
искажала смешанный набор. Теперь остаток — ПОЛНЫЙ ранвей набора (чистые, `core/utils.py`):
- `forecast_days_left(balance, daily_cost, monthly)` и `_ex` (+approx) — посуточная симуляция:
  дневные живут общим бюджетом (на старте дня не хватило на `daily_cost` → отключились ВСЕ
  дневные); КАЖДАЯ месячная бесплатно обслуживает предоплату (`due` дней из `expires_at`), по
  истечении продлевается пока хватает баланса (**+31 день — ОЦЕНКА месяца**, реальное продление
  календарное 28–31 → прогноз С ПРОДЛЕНИЕМ оценочный, `approx=True`). Возврат — день отключения
  ПОСЛЕДНЕЙ подписки (max по всем). Инвариант: предоплаченная доживает срок при ЛЮБОМ балансе
  (не падает в 0 из-за нехватки на следующее продление). `cap=FORECAST_CAP(3660)` → ∞.
- `subscription_card_numbers(forecast, balance, has_active=)` → `(eff_daily_cost, days_left,
  approx)`: склейка дисплей-цены (`effective_daily_cost`, прежняя: подневные + месячные/30) +
  прогноза + правил ∞ (нет платных, но есть активное бесплатное → ∞; cap → ∞).
- `bypass.forecast_rows(device_rows, default_grid=, price_per_device=, now=)` — разложение строк
  устройств: `daily_all`(дисплей, вкл. паузу) / `daily_active`(прогноз) / `monthly_pairs`[(due,
  price)] / `monthly_prices` / `monthly_days_left` / `has_paid`. Бонус/пауза/месячная-без-тира —
  в прогноз не идут (не списываются).
IO-слой — `users_store.subscription_overview(conn, user_id, balance)` ОДНИМ запросом (заменил
`calculate_effective_daily_cost`[2 зпр.] + счётчики[1] → теперь 1 проход): `eff_daily_cost/
days_left/days_approx/device_count/active_count/funds_paused`. Call-sites: ЛК (`api/web.py`,
переиспользует уже загруженный `db_devices` — 0 доп. запросов) + 2 места бота (`act_balance`,
`act_main_menu`). `format_subscription_left(days, approx=)` метит «≈» и в дневном диапазоне
(месяцы/годы уже с «≈»; ∞/0 — без). `_balance_color`/`_days_left_color`/`_compute_sub_status`
трактуют `days_left<0`(∞) как ОК. **Пер-подписка на карточке месячной:**
`device_service.monthly_sub_left_label(device, now)` — «осталось N дней» до истечения (точно из
`expires_at`, без «≈»); ЛК (строка `sub_left_label` под ценой карточки) + бот (`_device_view_text`).
Тесты: `test_cabinet_status.py` (`forecast_days_left[_ex]`/`subscription_card_numbers`/
`format…approx`/∞/цвета), `test_bypass.py` (`forecast_rows`), `test_device_status_dots.py`
(`monthly_sub_left_label`). `calculate_effective_daily_cost` УДАЛЁН
(заменён `subscription_overview`); легаси `subscription_days_left`/`effective_days_left`
оставлены (тесты/совместимость, но НЕ в боевом пути ЛК/бота).

_v2 (история): `effective_daily_cost`(подневные + ПЛАТНЫЕ месячные/30) + `subscription_days_left`
(floor(balance/eff) + prepaid дальней месячной; eff==0 и активное → ∞). Чинил «0 дней» красным у
месячного-only (daily_cost считал лишь подневные). Заменён v3 (точнее: симуляция вместо prepaid-
добавки)._

**БИЛЛИНГ НЕ ТРОГАЕТ БОНУСНЫЕ (любые — подневные/месячные) устройства (окт-2026).**
is_bonus-устройство целиком ведёт bonus-пайплайн: почасовой `sihabonus`/`bonus_lifecycle`
(в час истечения КОНВЕРТИТ в тариф-приёмник `is_bonus→FALSE` + списывает, либо отключает при
недоборе) + daily backstop `_CONVERT_BONUS_SQL`. Обычный биллинг его НЕ списывает/не паузит и
топап за него НЕ списывает — гейт `is_bonus=FALSE` добавлен во ВСЕ денежные пути:
- подневный `_BULK_BILLING_SQL` (device_price CTE) — `AND NOT is_bonus`;
- месячный `bypass_billing._SELECT` — `is_bonus=FALSE`;
- топап-ресюм `maybe_resume_subscription` (devs) — `AND NOT is_bonus`;
- топап-ресюм месячных `resume_monthly_devices_on_topup` — `AND NOT is_bonus`.
Конверсия (`sihabonus`/daily-backstop) снимает `is_bonus` и ставит `expires_at` (месяц→NOW,
подневный→NULL) → ПОСЛЕ этого устройство обычное и попадает в биллинг штатно. Без гейтов
биллинг/топап мог списать за ещё-бонусное устройство как за обычное (боевой баг с пробными).
После отключения/конверсии — штатно: ✓автопродление → мгновенный ресюм на топапе, ✗ → кнопка
«Возобновить» / новое устройство.

## Реле TG-уведомлений для нод (appaz-vpn bridge через мастер) — сделано, деф. OFF

**Зачем.** Bridge-нода (CDN-origin в РФ) НЕ имеет прямого доступа к
`api.telegram.org` (РКН-блок), поэтому не могла слать владельцу логин/пароль
панели и статус установки в Telegram. Теперь нода POST'ит на **мастер** (этот
билинг-хост, он же раздаёт `appaz-deploy`), а мастер форвардит в Telegram через
свой `PROXY_URL` (`core.http_client.get_external_client` уже проксирует
`api.telegram.org`). Работает многократно, пока жив deploy-токен.

**Эндпоинт.** `POST /api/node-notify` (`api/web.py`), тело
`application/x-www-form-urlencoded`: `token`, `bot_token`, `chat_id`, `text`,
опц. `parse_mode`. Парсинг тела — вручную (`urllib.parse.parse_qs`, без
зависимости python-multipart). CSRF-exempt (machine-to-machine: авторизация не
cookie-сессией). Секреты (`bot_token`/`chat_id`/`text`) **не логируются** —
только префикс токена (8 симв.), `reason` и исход.

**Авторизация = deploy-токен ноды.** Пока на мастере жива директория раздачи
`<APPAZ_DEPLOY_DIR>/<token>` (деф. `/var/www/appaz-deploy/<token>`), реле
работает. **Revoke:** `rm -rf <APPAZ_DEPLOY_DIR>/<token>` — одним движением
убивает и bootstrap (404), и реле (403). Токен ограничен hex
(`stores/node_notify.valid_relay_token`) → `os.path.join` физически не выходит
за каталог (анти-path-traversal); вторая страховка — `os.path.basename`.

**Эшелоны защиты (по порядку в web.py):** гейт `APPAZ_NOTIFY_RELAY_ENABLED`
(hot, деф. **False** → 404, инертно до включения) → формат полей
(`validate_relay_request`) → существование директории токена (403 revoked) →
рейт-лимит `APPAZ_NOTIFY_RATE_PER_HOUR`/час на токен (Redis `INCR`+`EXPIRE`,
429; Redis-сбой = fail-open по рейту, доставку не роняем) → форвард в TG.
Чистая валидация — `stores/node_notify` (тест=бой, `tests/test_node_notify.py`,
17 тестов).

**Нода-сторона (appaz-vpn).** `deploy/master/bootstrap-node.sh.template`
выводит `NOTIFY_RELAY_URL` (origin из `@BASE_URL@` + `/api/node-notify`) и
`NOTIFY_RELAY_TOKEN` (последний сегмент пути `@BASE_URL@`) и **экспортирует** их
до tmux → наследуют `init-server.sh`/`deploy.sh`/`notify.sh`. `deploy/lib/
notify.sh`: `_tg_send` **сначала** пробует реле (`_tg_send_relay`, успех = HTTP
2xx от мастера), при неудаче (403 revoked / мастер недоступен) — фолбэк на
прямой путь или `NOTIFY_PROXY` (как раньше). `tg_save_config` персистит
`NOTIFY_RELAY_URL`/`_TOKEN` в `/etc/appaz/notify.env`. `deploy.sh` **не менялся**
(sha256 прежний) — реле несут `notify.sh` + bootstrap-шаблон. Git-путь
(`deploy/bootstrap.sh`, без мастера) реле не получает — там нет `BASE_URL`.

**Деплой:** билинг — merge в main + `git pull` + `restart sihaweb` (эндпоинт +
config), затем включить `APPAZ_NOTIFY_RELAY_ENABLED=true` в Админка → Файлы →
business_settings. Нода — на мастере `publish.sh` заново (ноды тянут новый
тарбол/bootstrap). Диагностика — лог sihaweb `node-notify …`.

## M4 — SSH-оркестрация нод (авто-провижн мульти-exit) — код готов (M1–M5), боевой прогон = M6

**Зачем.** Ручной провижн exit/origin-нод (сокеты, DNAT/Vision, from-cdn
инбаунды, outbound/routing, nginx-локейшны) не масштабируется, а через панель
3x-ui нельзя править NAT и сажать inbound на сокет → бэкенд ходит на ноды по
**SSH** для root-операций, **forced-command** (ограниченный ключ), кнопками в
карточке сервера. Инвариант: **всё за флагом `NODE_SSH_ENABLED` (дефолт false) —
без него бэкенд на ноды не ходит и ничего не меняет.**

**Топология.** exit держит Vision-инбаунд `:10443`, принимающий DNAT от IP всех
origin-нод (клиентский UUID общий — безопасно, `:10443` открыт только трафику от
origin-IP через DNAT `-s`). origin «веерит» на N exit'ов: N from-cdn инбаундов
(path `/exit-<id>`) → N routing-правил → N Vision-outbound'ов. Remark from-cdn
инбаунда = **`<имя> | #<exit_id>`** — join-ключ, по которому `/sub`
(`bypass.parse_conn_marker`/`bypass_render_plan`) раскидывает клиента (АВТО-дубли
+ СВОБОДА). Это ровно то, что раньше делалось руками (рунбук
`appaz-vpn/docs/09-unix-sockets-and-fastpath.md` §Часть 2, Шаги A/B/C).

**Слои.**
- **Нода:** `appaz-vpn/deploy/node-agent.sh` — forced-command обёртка (ключ
  бэкенда привязан к скрипту; whitelist глаголов, audit, flock). Глаголы:
  `ping`/`status`/`fw-status`/`dump-config` (read-only), `migrate-sockets` (→
  `migrate-unix-sockets.sh`), `relay-add-origin`/`relay-del-origin` (→
  `enable-exit-relay.sh`, DNAT/ufw), `create-inbound` (INSERT инбаунда в БД
  3x-ui), `origin-add-exit` (from-cdn инбаунд **на unix-сокете** + Vision-outbound
  + routing в xrayTemplateConfig + nginx-локейшн **на сокет** `proxy_pass
  http://unix:…:;`; флаг `--no-restart` откладывает рестарт x-ui → `restart_pending`),
  `restart-xui` (ОДИН финальный рестарт x-ui для батча `link_origin`: N exit'ов → 1
  рестарт = 1 моргание клиентов моста, а не N). Общие DB-хелперы — `appaz-vpn/deploy/lib/xui-db.sh` (детект
  sqlite|postgres — **ground-truth**: явный `XUI_DB_TYPE` (env/файлы) главный, иначе
  выбираем бэкенд, где РЕАЛЬНО лежат инбаунды панели (`_xui_probe_dbtype`), а не слепой
  sqlite (устойчивость для нод без env). **Подтверждённая причина боевого бага #2/#3 —
  НЕ детект БД** (там `XUI_DB_TYPE=postgres` был задан), а **`user_id`**: `db_insert_inbound`
  хардкодил `user_id=1`, а форк 3x-ui скоупит `inbounds/list` по юзеру API-токена — при
  админе `user_id=2` инбаунд с `user_id=1` был СКРЫТ в панели/API (xray-ядро его грузит,
  а панель прячет → `add_bridge_client` «не найден на панели», хотя строка в postgres
  есть). Фикс: `user_id` берётся у СУЩЕСТВУЮЩИХ инбаундов (не 1); а если инбаунд на порту
  уже создан старой версией с чужим `user_id` — `db_insert_inbound` его **само-ремонтит**
  (`UPDATE user_id`, rc=3), `create-inbound` рестартит x-ui, чтобы панель перечитала.
  `create-inbound` эмитит `db=<backend>` в msg/audit; `db_get/set_setting`,
  `db_find_template_key`, `db_row_json`; офлайн-тест `deploy/tests/test-xui-db.sh` без
  реальной БД). Установка ключа — `deploy/install-backend-key.sh`; при поднятии ноды
  `deploy.sh` зовёт его **сам**, если передан env `BACKEND_NODE_PUBKEY` (нод-ограниченный
  forced-command ключ бэкенда, НЕ личный ключ входа на мастер) — `master/node-cmd.sh`
  инжектит pubkey в команду ноды. Завести/обновить ключ в credstore (`NODE_SSH_KEY`) и
  разложить pubkey (переезд, «минимум телодвижений») — `siha-billing/scripts/setup_node_ssh_key.sh`.
- **SSH-клиент:** `core/node_ssh.py` (asyncssh, ключ из credstore `NODE_SSH_KEY`,
  пер-нодовый lock, чистые `build_command`/`parse_result` + whitelist).
- **Оркестратор:** `stores/node_orchestrator.py` — **клон-функции** (тест=бой)
  `clone_from_cdn_inbound`/`clone_vision_inbound`/`clone_to_exit_outbound` +
  фолбэк-генераторы `_from_cdn_inbound_spec`/`_vision_outbound_spec`/
  `_vision_inbound_spec` (в формате форка) + `_routing_rule`/`make_exit_plan`/
  `link_origin_plan` + `make_exit(server_id)`/`link_origin(origin_id)` (автодетект
  egress-IP origin через `status`, чтение эталонов через `dump-config`).
- **Админка:** `POST /admin/api/server/{id}/provision/{verb}`
  (`api/admin/servers.py`, verb ∈ make-exit|link-origin|migrate-sockets|status,
  body `{dry_run}`) + кнопка «три точки» на карточке сервера
  (`frontend/admin_dashboard.html`/`.js`), модалка с Dry-run.
  - **Модалка НИКОГДА не висит бесконечно (round-3).** Провижн-роут обёрнут в
    `asyncio.timeout(NODE_PROVISION_TIMEOUT=150с)`, а ВТОРИЧНАЯ запись аудита в конце
    идёт через `audit_log.log_action_bounded(app.state.db, …, timeout=NODE_AUDIT_TIMEOUT=5с)`
    — bounded best-effort. Раньше здесь был безлимитный `acquire()+INSERT` в ОТДЕЛЬНЫЙ
    admin-пул (`app.state.db`, `api/admin_app.py`); при локе таблицы `audit_log`
    (её же чистит `sihacleanup` retention) / исчерпании пула он висел, а `log_action`
    fail-soft ловит только исключения, не зависший `await` → модалка крутилась ~20 мин,
    хотя make_exit уже отработал (в логе `step=add-bridge-client`, но нет
    `POST … 200 OK`). Теперь ответ ≤5с после шагов; аудит best-effort (не успел →
    `log.warning`, провижн всё равно возвращается). Побочно чинит путаницу
    «create-inbound: exists хотя создал»: зависание открывало окно для второго клика
    (гард снят, make_exit уже вернул), тот видел инбаунд на :10443 → идемпотентный
    «exists»; без зависания второго прогона нет.

**Конфиг (`core/config.py`, всё `_env`/`_secret`):** `NODE_SSH_ENABLED` (флаг),
`NODE_SSH_PORT`=1922, `NODE_SSH_USER`=root, `NODE_SSH_TIMEOUT`=60,
`NODE_SSH_RETRIES`=4/`NODE_SSH_RETRY_BACKOFF_MS`=2000 (ретрай транзиентных отказов
SSH-соединения — origin огрызается `ConnectionRefused` при рестарте x-ui; боевой баг
link_origin падал на 3-м exit'е),
`NODE_SSH_KNOWN_HOSTS`, `NODE_SSH_KEY` (credstore), `NODE_BRIDGE_UUID` (credstore
— общий UUID релея; выставить = уже используемому bridge-UUID),
`NODE_VISION_PORT`=10443, `NODE_ORIGIN_INBOUND_BASE_PORT`=8010,
`NODE_AUDIT_TIMEOUT`=5, `NODE_PROVISION_TIMEOUT`=150 (бюджеты времени провижн-роута,
round-3 — модалка всегда получает ответ), `NODE_PANEL_READY_TRIES`=8/
`NODE_PANEL_READY_DELAY_MS`=1500 (ретрай резолва Vision-инбаунда в
`add_bridge_client` — переждать рестарт x-ui от `create-inbound`). Новая зависимость
`asyncssh` в `requirements.txt`.

**`add_bridge_client` устойчив к рестарту x-ui (боевой баг #2/#3).** `make_exit` после
`create-inbound` (тот делает `systemctl restart x-ui`) сразу резолвит Vision-инбаунд
:10443 через panel API. Панель за nginx на ~секунды отдаёт 502/пустой список, хотя
inbound уже в БД (SQL INSERT) → раньше `add_bridge_client` падал «Vision-инбаунд на
:10443 не найден на панели» нон-детерминированно (кто выиграл гонку с рестартом —
проходил). Теперь резолв по порту ретраится (`panel/xray_api._resolve_inbound_by_port`,
`NODE_PANEL_READY_TRIES`×`NODE_PANEL_READY_DELAY_MS`, экспоненты нет — фикс. шаг) и
ждёт, пока панель поднимется; коннект-эксепшн в момент рестарта тоже ретраится.

**Клонирование живого конфига (rework, текущая сессия).** Форк 3x-ui юзера
использует нестандартный формат (ПЛОСКИЙ vless-outbound `settings.{address,id}`
вместо `vnext`; `fingerprint:firefox`; форк-поля `testseed`/`finalmask`/
`echConfigList`; from-cdn инбаунд на **unix-сокете** без bridge-клиента; форк-поля
xhttp `xPaddingBytes`/`scMaxBufferedPosts`; tag `in-<port>-tcp`). Чтобы не
дрейфовать от версии форка и не хардкодить формат, оркестратор читает ЖИВОЙ эталон
с ноды (`dump-config`: from-cdn инбаунд с маркером, Vision-инбаунд, to-exit
outbound из шаблона — клиенты стрипаются) и КЛОНИРУЕТ его по-exit, переопределяя
только идентити (remark `<имя> | #<id>`, домен/serverName, port, socket, path,
tag). Нет эталона (первый exit/origin флота) → фолбэк-генераторы (тоже в формате
форка). Оговорка: from-cdn инбаунд ОБЯЗАН попасть в БД панели (`db_insert_inbound`),
иначе `/sub` (`get_client_links_grouped`, panel API) его не увидит и биллинг не
привяжет device-клиентов через 3x-ui API. Порт from-cdn = `base_port + exit_id`
(детерминированно, идемпотентно при смене состава exits); уже размеченные exit'ы
(маркер `| #<id>` на origin) `link_origin` пропускает — не дублирует ручной провижн
(напр. рабочий #4 не трогается). **Гард готовности exit:** `link_origin` дампит
каждый exit (`dump-config`) и связывает ТОЛЬКО ноды с Vision-инбаундом (их сделали
exit'ом через `make_exit`); без Vision — нода не принимает тоннель, exit-связь не
создаётся (`partition_ready_exits` → `skipped_no_vision`). Порядок: сначала
«Сделать exit» (make_exit создаёт Vision-TLS релей — клон эталона Vision, где есть,
иначе `_vision_inbound_spec`; `dump-config` матчит Vision по `flow=vision` И
`NOT reality`, т.к. REALITY тоже использует этот flow), потом «Связать с exit'ами».
Backfill СУЩЕСТВУЮЩИХ bypass-устройств на новые
from-cdn инбаунды — отдельный follow-up (новые провижнятся сами через
`add_client_to_all_servers`).

**Чистка недействительных связей origin↔exit (Task A, окт-2026).** Идемпотентный
пропуск уже-размеченных exit'ов в `link_origin` — палка о двух концах: он НЕ чинит
три кейса, когда связь на origin стала неверной: (1) exit удалён из БД, (2) exit
выключен (`is_active=false`/стал origin), (3) **сменился домен/IP exit'а** (частый
кейс: тот же `server_id`, но перезаписали данные ноды — адрес `to-exit-<id>` на origin
устарел, а «Связать» его пропускает → клиент ходит на старый IP). Обратка
`origin-add-exit` — глагол **`origin-del-exit <b64{exit_id}> [--no-restart]`**: удаляет
from-cdn инбаунд (`DELETE … remark LIKE '%| #<id>'`, суффикс-матч `#5`≠`#50`) + outbound
`to-exit-<id>` и его routing-правило из xray-шаблона (jq-анти-коллизия `to-exit-5`≠
`to-exit-50`); nginx-локейшн `/exit-<id>` НЕ трогается (детерминирован по id → при
пере-связке переиспользуется, у мёртвого exit безвреден). Детект кейса (3) —
`dump-config` теперь отдаёт **`to_exit_addrs`** `{exit_id: address}` (адрес каждого
`to-exit-<id>`), бэкенд сравнивает с доменом exit в БД (`_exit_domain`). Чистая
`node_orchestrator.classify_stale_exits(linked, servers_by_id, to_exit_addrs, relink)` →
корзины `gone/disabled/repoint/keep` (repoint помечается ТОЛЬКО при relink — удаление без
пере-создания потеряло бы exit). Async `clean_origin_exits(origin_id, dry_run, relink)`:
`dump-config` → classify → `origin-del-exit` на gone+disabled+repoint (`--no-restart`) →
при relink `_link_origin_locked` пере-создаёт активные (включая repoint — уже с новым
доменом) + его финальный `restart-xui`; гард слота провижна тот же, что у `link_origin`.
Endpoint `POST /api/origin/{id}/clean-exits {dry_run,relink}` (деф. оба нужных —
`dry_run=true` безопасный план, `relink=true`) → кнопка «Убрать недействительные связи»
в модалке провижна origin (+чекбокс relink). Тесты — `tests/test_node_orchestrator.py`
(`classify_stale_exits`), офлайн `appaz-vpn/deploy/tests/test-origin-del-exit.sh`.

**Боевой прогон make_exit вскрыл фиксы (sep-2026):**
1. **⚠️ Мостовой Vision-релей НЕ отдаётся клиентам.** Vision-инбаунд `from-origin-
   vision` (:10443) — ТОЛЬКО для тоннеля origin→exit (ufw пускает :10443 лишь с
   origin-IP), но `_eligible_inbounds` раздавал его клиентам в `/sub` (аттач +
   ссылка на каждый eligible-инбаунд). Фикс: `panel/xray_api._is_bridge_relay_inbound`
   исключён из `_eligible_inbounds`. **Матч ПО ИМЕНИ (маркер в remark из
   `NODE_BRIDGE_INBOUND_MARKERS`, дефолт `from-origin-vision,origin-exit`), а НЕ по
   vless+tcp+tls** — чтобы будущий КЛИЕНТСКИЙ vless+tcp+tls inbound без маркера не
   спрятать (round-1 прятал по сигнатуре — заменено по просьбе юзера).
2. **bridge-клиент — через 3x-ui API, не SQL.** `clone_vision_inbound`/
   `_vision_inbound_spec` создают Vision-инбаунд с `clients=[]`; `make_exit` после
   `create-inbound` вешает общий bridge-клиента (flow=vision, `limitIp=0`) через
   `xray_api.add_bridge_client(server, port=NODE_VISION_PORT, uuid=NODE_BRIDGE_UUID)`
   (`POST /panel/api/clients/add`) → клиент попадает в реестр панели `client_traffics`
   (виден/считается), а не только в `settings`.
3. **`make_exit_plan` без `migrate-sockets`.** Exit-нода для Vision-DNAT сокеты не
   нужны (это отдельная кнопка); лишний шаг делал disruptive рестарт xray на боевой
   ноде. Теперь план = `relay-add-origin`×N → `create-inbound` → (API) bridge-client.
4. **⚠️ Фикс ~10-мин «висения» make_exit.** `_find_vision_template` дампил каждый
   активный exit ПОСЛЕДОВАТЕЛЬНО с дефолтным таймаутом 60с → на флоте без backend-ключа
   суммировалось в ~10 мин. Теперь ПАРАЛЛЕЛЬНО чанками (по 8) + короткий `timeout=15` +
   ранний выход (`asyncio.gather`).
5. **Гард от параллельных прогонов на одну ноду.** `node_ssh` держит пер-нодовый lock
   лишь на ОДИН SSH-вызов (между шагами отпускает), `make_exit`/`link_origin` и
   admin-роут от параллельных кликов не защищены → гонка (залипший прогон при 10-мин
   висении досоздавал :10443 после ручного удаления, второй видел «порт уже есть»).
   Фикс: `_inflight_provision: set[int]` (`_try_acquire_provision`/`_release_provision`)
   в живых `make_exit`/`link_origin` — второй прогон на ту же ноду сразу
   `{ok:False,"провижн уже идёт…"}`; dry_run не гардим.
6. **Дедуп дублей DNAT** (`appaz-vpn/deploy/enable-exit-relay.sh`): зачистка живых
   fast-правил теперь схлопывает и ДУБЛИ валидного origin (накапливались за прогоны,
   `ufw reload` не схлопывал; безвредны, но копились). Нода-скрипт → нужен республиш.

**Тесты:** `tests/test_node_ssh.py`, `tests/test_node_orchestrator.py` (чистые
функции + клон-контракты на эталон-фикстуре из реального #4 + контракт
remark↔`parse_conn_marker`); bash — `bash -n` + sqlite-шимы.

**M6 (боевой прогон, делает человек).** Требуется на проде: `pip install -r
requirements.txt` (asyncssh); `NODE_SSH_KEY` + `NODE_BRIDGE_UUID` в credstore;
forced-command ключ на нодах (`install-backend-key.sh`); включить
`NODE_SSH_ENABLED`. Порядок: `dump-config` (эталон снят) → **Dry-run** link-origin
(сверить, что формат совпал с живым) → live link-origin на origin → make-exit на
новых exit'ах → сквозная проверка Vision-пути + `/sub`. Сначала один exit, потом
раскатка. **Пошаговый рунбук с путями прода — `appaz-vpn/docs/11-node-ssh-
orchestration-deploy.md`** (раздача `/opt/vpn_billing/appaz-deploy` → publish →
обновление агента на нодах через `deploy/update-agent.sh` — лёгкий re-fetch только
`deploy/` из тарбола, без полного ре-деплоя; git на ноде НЕ нужен → биллинг
`/opt/vpn_billing/backend` git pull + restart sihaadmin → Dry-run/live в админке).

## Партнёрка блогеров + 3-й бонус-режим (ветка `claude/yandex-cdn-xhttp-bypass-2z34ro`)

Эпик: дать блогерам зарабатывать на привлечении (персональный промокод + выводимый
в USDT реф-заработок) и заменить два нелюбимых бонус-режима третьим — «пробный
доступ» (новичок жмёт кнопку → короткая бесплатная подписка, без денег на баланс).

### Схема БД (scripts/migrate.py, идемпотентно)
- **Реестр IP мастера (ноя-2026):** `master_ips(ip PK VARCHAR(45), inbound BOOL,
  outbound BOOL, routing JSONB, note, created_at)`. Несколько IPv4 у мастера (старый
  блокнут ТСПУ → докупили новый, старый не убрать). `inbound` — гейт **авто-A-записей**
  (не файрвол: IP принимает входящий трафик всегда; снятая галочка = не прописывать
  заблокированный IP в DNS), `outbound` — выход в интернет, `routing` — на будущее
  (пер-IP маршрутизация). Инварианты — чистая `stores/master_ips.normalize_and_validate`
  (≥1 IP; один IP → обе галочки; ≥2 → ≥1 inbound И ≥1 outbound; тест=бой). Админка:
  вкладка «Домены доступа» → карточка «IP мастера» + модалка (`/admin/api/master-ips`,
  `/save`). Авто-A-записи (`node_targets_for_domain`) берут `get_inbound_master_ips`
  (фолбэк на `EDGE_MASTER_IPS`). Будущая маршрутизация (напр. «в админку только с этого
  IP») — расширять `routing` + энфорс.
- **Реестр публичных доменов (эпик «разделение доменов/IP», окт-2026):**
  `edge_domains(id, name UNIQUE, purpose site|tg_app|sub|cdn, dns_provider
  selectel|cloudflare|manual, proxied BOOL, enabled BOOL, notes)` +
  `edge_domain_targets(id, domain_id FK, server_id FK NULL=мастер, ip VARCHAR(45),
  UNIQUE(domain_id,ip))` + `edge_domain_plans(domain_id FK, plan_id FK, PK)`. Домен
  указывает A-записями на НЕСКОЛЬКО целевых IP (ноды+мастер) → блок одного IP не
  роняет доступ. Чистая логика — `stores/edge_domains.py` (валидация имени/
  provider/purpose, анти-локаут `can_remove_target`, `desired_a_records`,
  `domains_for_plan`, `cert_targets`; тест=бой `tests/test_edge_domains.py`).
  A-записи: cloudflare → автоматизируемо (CF API); selectel → вручную (API нет,
  админка показывает нужные). Серты — кнопкой на целевые серверы (acme/LE,
  live-infra, отдельный шаг). НЕ путать с `domain_pool` (per-inbound host-оверрайды)
  и `cdn_fronts` (CDN-фронты обхода). Дизайн/фазы — `docs/epics/domain-ip-cf-admin.md`.
  **Админка (сделано):** вкладка «Домены доступа» (`api/admin/edge_domains.py`: CRUD +
  target add/remove с анти-локаутом + пер-тарифные галочки; UI в
  `frontend/admin_dashboard.*`). **2.1 (сделано):** read-only «версия прода»
  (`/admin/api/system/version` — commit/branch/prod-ok-тег/точка отката/dirty из git +
  `.deploy/rollback_point`) + виджет во вкладке «Система». **НЕ сделано (live-infra,
  следующий шаг):** CF-пуш A-записей (Selectel вручную).
- **Откат бэкенда ИЗ АДМИНКИ (✅ ноя-2026, вкладка «Система» под карточкой версии):**
  одна кнопка «Откатить выбранную» + повторный ввод пароля вместо SSH-команды. SSH-откат
  (`scripts/ops/rollback.sh`) остаётся фолбэком (админка недоступна / пароль забыт).
  **Что показываем для отката:** последние `ADMIN_ROLLBACK_KEEP` (деф.5) `prod-ok-*` тегов
  (их ставит `deploy.sh` на каждый успешный деплой) + ВСЕ закреплённые ⭐ (файл
  `.deploy/pinned`). ⭐ ставится кнопкой-звёздочкой в списке и держит версию доступной,
  даже когда она уйдёт из последних; незакреплённые старше keep прунятся из архива
  (автоматом в конце `deploy.sh` → `scripts/prune_rollback_tags.py --apply`, чистая логика —
  `deploy_versions.prune_targets`). **Безопасность (все слои):** гейт `ADMIN_ROLLBACK_ENABLED`
  (.env, деф. **False** — разрушительный тумблер НЕ из business_settings, как
  `AUTO_DELETE_*`/`CLEANUP_ENABLED`); повторный bcrypt-пароль (constant-time, вне loop);
  **target ТОЛЬКО из показанного списка** — чистая `deploy_versions.target_allowed` (анти-RCE:
  произвольный ref из веба запрещён = checkout чужого кода); backstop `deploy_ops.trigger_rollback`
  (target ∈ реальные prod-ok теги); audit_log на каждую попытку (успех/отказ/причина).
  **Запуск — ДЕТАЧЕМ** (`systemd-run --no-block --unit=siha-rollback-<ts>`): `rollback.sh`
  рестартит в т.ч. `sihaadmin` (сам обслуживающий запрос воркер) → синхронно ждать нельзя;
  админка возвращает имя юнита (`journalctl -u …`) и перечитывает карточку версии через ~45с.
  Эндпоинты (`api/admin/edge_domains.py`): `GET /admin/api/rollback/versions`,
  `POST /admin/api/rollback/{pin,run}`. Чистое — `stores/deploy_versions.py`
  (`select_versions`/`prune_targets`/`target_allowed`/`normalize_pinned`, тест=бой
  `tests/test_deploy_versions.py`); боевой git/systemd-слой — `stores/deploy_ops.py`
  (тест на реальном temp-git `tests/test_deploy_ops.py`). **Включить:** `ADMIN_ROLLBACK_ENABLED=true`
  в .env + `systemctl restart sihaadmin` (когда механизм проверен). БД откат НЕ трогает
  (миграции аддитивны; разрушительную чинит pgBackRest — как и у SSH-rollback.sh).
- **Раскатка edge-домена на ноды — серт+прокси (✅ сделано, live-infra):** кнопки «Dry-run/
  Раскатать живьём/Снять» в карточке домена. Серт берётся с МАСТЕРА (`edge_proxy.master_cert_paths`
  — пер-домен `edge_domains.master_cert_dir`, напр. `…/sihavpn.site-0001/`, иначе дефолт
  `EDGE_CERT_MASTER_TMPL`), конфиг строит `edge_proxy.build_edge_server_block` (отдельный
  nginx server-блок, proxy_pass на `EDGE_MASTER_ADDR` — СТАБИЛЬНЫЙ адрес мастера, НЕ roundRobin,
  иначе петля), раздача — `node_orchestrator.push_edge_site` → node-agent `set-edge-site`
  (`/etc/nginx/conf.d/edge-<domain>.conf` + `/etc/ssl/edge/<domain>/`, nginx -t + ОТКАТ; НЕ
  трогает маскировочный appaz-блок и `/etc/ssl/private` ноды). Эндпоинт
  `/admin/api/edge-domain/deploy`, dry-run деф., за `NODE_SSH_ENABLED`. Чистое — `stores/
  edge_proxy.py` (тест=бой), офлайн `appaz-vpn/deploy/tests/test-set-edge-site.sh`. Мастер —
  отдельно (рунбук sub-cdn-host.md). Верб на ноды — publish.sh + update-agent.
- **Pre-flight edge-домена (✅ 2026-10, админка):** кнопки «Проверить цели/кандидатов» в
  карточке домена → `POST /admin/api/edge-domain/preflight` (`scope=targets|candidates`).
  С мастера `curl --resolve <domain>:443:<ip>` по каждой цели: верный ли серт (SNI
  домена, не маскировка) + доходит ли запрос до мастера (не 502/не петля). Пробит `/`
  (site/tg_app) либо `/<SUB_PATH>/__preflight` (sub/cdn); `/admin` НАМЕРЕННО не проверяет
  (whitelist — отдельный слой, с IP мастера не воспроизводится). Чистое — `stores/
  edge_preflight.py` (`probe_path`/`classify_probe`/`summarize`/`sort_results`, тест=бой).
  Ловит мульти-IP/битый серт/петлю ДО того, как клиент попадёт на сломанную ноду.
- **Мульти-IP нода (✅ 2026-10):** на ноде с несколькими IP `bind-nginx-ip.sh` биндит
  `listen <IP>:443` (конкретный), поэтому wildcard `listen 443` edge-блока терял SNI на
  этом сокете (битый серт на 1 из N IP). node-agent `set-edge-site` теперь детектит
  такие IP (`edge_detect_listen_ips` из `nginx -T`) и переписывает `listen 443` →
  `listen <IP>:443` по каждому (`edge_rewrite_listen`, IPv6 сохраняется, идемпотентно;
  override `APPAZ_EDGE_LISTEN_IPS`). Офлайн-тест `test-set-edge-site.sh` (кейсы 7/8).
- **Мастер-блок edge-домена — АВТО (✅ 2026-10, вытеснил ручной sub-cdn-host.md):** мастер
  тоже цель A-записей, но его nginx знает только `sihavpn.site` → для нового домена нет
  server-блока с его сертом (клиент на мастере получал чужой серт). `stores/edge_master.py`
  пишет на мастере `/etc/nginx/conf.d/edge-master-<domain>.conf` (`server_name <domain>` +
  серт домена + proxy на локальный sihaweb; `/admin` НЕ проксирует) + `nginx -t` + reload +
  ОТКАТ. Серт берётся с мастера (кнопка «Выпустить серт»). `build_master_server_block` —
  чистая (тест=бой); вызов из `/deploy` (живьём sync, remove — снять, dry — анонс). ⚠️ БЕЗ
  `http2 on;` — nginx мастера старше нод, не знает директиву.
  - **⚠️ ГЛАВНЫЙ домен НЕЛЬЗЯ раскатывать edge-блоком на мастер (фикс инцидента окт-2026).**
    Если завести сам `MAIN_DOMAIN` (`sihavpn.site`) как edge-домен, `sync_master_block`
    писал на мастере `conf.d/edge-master-sihavpn.site.conf` с `server_name sihavpn.site` +
    только `location /`→:8000. `conf.d/*` грузится РАНЬШЕ `sites-enabled/*` → дубль
    `server_name` → nginx берёт edge-блок и ИГНОРИРУЕТ основной (`[warn] conflicting server
    name … ignored`), где живут `location /admin`→:8001 и `/grafana/`→:3000 → **админка и
    графана отдавали `{"detail":"Not Found"}`** (их ловил `location /`→sihaweb), ЛК/сайт/
    подписки работали (они и так на :8000). Фикс — гейт `edge_master.is_master_primary_domain`
    (главный домен и его `www.` → `sync_master_block` отказывает: «раскатка на мастер
    запрещена, на ноды можно»). На НОДЫ главный домен раскатывать МОЖНО (нода проксирует
    `/`→мастер, у неё нет своего /admin — конфликта нет). Восстановление на живом мастере:
    `mv /etc/nginx/conf.d/edge-master-<MAIN_DOMAIN>.conf /root/…disabled && nginx -t &&
    systemctl reload nginx`. Тест — `test_edge_master.is_master_primary_domain`.
- **CF-автопуш A-записей (✅ 2026-10):** `POST /admin/api/edge-domain/dns-push` (dry-run
  деф.) — `cloudflare.push_domain_a_records`/`push_domain_cname` (reconcile по реестру
  целей, create/update/delete). Только `dns_provider='cloudflare'` (Selectel/manual —
  вручную). Токен `CF_API_TOKEN` принимает запросы ТОЛЬКО с IP мастера → бэкенд на мастере.
- **СТРОГОЕ удаление edge-домена (2026-10-27):** `POST /admin/api/edge-domain/delete`
  СНАЧАЛА снимает всё созданное — A-записи Cloudflare (`cloudflare.delete_domain_records`
  — снимает ВСЕ A/CNAME имени; `push_domain_a_records([])` отказывал «нет целевых IP», для
  этого отдельная функция + чистая `records_to_delete` = только A/CNAME, чужие TXT/MX/AAAA
  не трогаем, тест=бой), edge-блоки нод (`push_edge_site remove=True`), master-блок. Любая
  проваленная задача снятия → ошибка НЕ глотается, строка реестра НЕ удаляется (иначе на
  мёртвый домен остались бы висеть записи/блоки). Удаление строки — ТОЛЬКО когда снятие
  A-записей И раскатки прошло. `force=true` — удалить строку несмотря на провал (мусор
  снять вручную); `cleanup=false` — снести лишь строку. Не-CF DNS (ручной) не блокирует
  (снять программно нельзя — предупреждение), SSH выкл → нод-блоков живьём нет (пропуск).
  UI: при провале модалка показывает причины и предлагает «Удалить принудительно».
- **Ссылка ЛК в боте через edge-домен (`serve_lk`, 2026-10-27).** Кнопка «Личный кабинет»
  в боте может отдавать ссылку (`/auth/from_bot/<token>`) через edge-домен, а не через
  `CABINET_BASE_URL` (sihavpn.site) — чтобы при блоке основного домена вход в ЛК жил на
  запасных. **Колонка `edge_domains.serve_lk BOOLEAN DEFAULT FALSE`** + галка в карточке
  домена. Две части:
  • **Хост ссылки (бот):** `bot._lk_base_url` при `LK_EDGE_DOMAINS_ENABLED` (hot, деф.
    False) round-robin'ит по доменам с `serve_lk` (`edge_domains.lk_link_domains` +
    чистая `pick_lk_domain`, счётчик `lk:rr` в Redis), иначе/сбой → `CABINET_BASE_URL`
    (fail-soft). БЕЗ sticky — ссылка ЛК генерится заново на каждое нажатие (в отличие от
    /sub, зашитой в клиент).
  • **Домен проксирует кабинет:** у `serve_lk`-домена edge-блок (ноды) и master-блок
    проксируют маршруты ЛК `/auth/`,`/cabinet`,`/api/` ПОВЕРХ назначения (у sub — поверх
    пути подписки). Лендинг (`/`), `/pricing`, `/admin` НАМЕРЕННО не проксируются → по
    домену на сайт/админку не попасть, только кабинет по ссылке из бота. Кабинет
    самодостаточен (sihaweb НЕ монтирует StaticFiles — CSS/JS инлайн), вход редиректит
    относительно (`location.replace('/cabinet')`), кука first-party на этом домене → всё
    работает в пределах одного хоста. Чистые `edge_proxy.proxy_locations`/`render_locations`
    (serve_lk=False → блок байт-в-байт прежний, безопасный дефолт; тест=бой); прокинуто
    через `build_edge_server_block`/`build_master_server_block`/`push_edge_site`/
    `sync_master_block`/`/deploy`. `site`/`tg_app` уже проксируют `/` → serve_lk там
    только включает домен в round-robin ссылки, блок не меняет.
  **Выкат:** галка serve_lk у домена → «Раскатать живьём» (ноды+мастер получат маршруты
  ЛК) → pre-flight → `LK_EDGE_DOMAINS_ENABLED=true`. Снял галку/флаг → ссылка снова на
  CABINET_BASE_URL (но маршруты на домене снимутся лишь следующей «Раскаткой»).
- **Короткий HEX12 id подписки/клиента против ТСПУ (`SHORT_UUID_ENABLED`, 2026-10-31).**
  ТСПУ начало блокировать длинные UUID в путях. В проекте `device_id` = vless `id` на ВСЕХ
  нодах = компонент URL подписки `/<SUB_PATH>/<id>` — ОДНО значение. Бэкенд уже САМ генерит
  его (`add_client_to_all_servers(device_id, …)` прописывает на панели; 3x-ui НЕ генерит).
  Флаг `SHORT_UUID_ENABLED` (hot, деф. False) делает НОВЫЕ/ротируемые `device_id` короткими
  **HEX12** (`utils.gen_vless_id(short)` = `secrets.token_hex(6)`) вместо uuid4 → короткий id
  в пути. **Обоснование:** Xray-docs `config/inbounds/vless.md` — vless `id` может быть любой
  строкой <30 байт, xray маппит её в UUIDv5; нода (inbound) и клиент (outbound) несут ОДНУ
  строку → один UUID → auth совпадает (issue XTLS/Xray-core#158). `device_service.
  _gen_unique_device_id` проверяет уникальность ДО провижна (HEX12=48 бит, коллизия на 100k
  ничтожна, фолбэк uuid4). Касается ТОЛЬКО новых/ротируемых (add_device/add_debug/
  update_device_key); существующие длинные НЕ трогаются. Чистые `utils.gen_vless_id`/
  `is_short_vless_id` (тест=бой `tests/test_vless_id.py`). OFF → uuid4 как раньше.
  **Миграция старых (2.3, НЕ авто — отдельный шаг):** массовая ротация длинных через
  `update_device_key` (меняет id на всех панелях + новая ссылка). ⚠️ т.к. id = URL подписки,
  ротация МЕНЯЕТ ссылку → клиент ДОЛЖЕН переимпортировать (как «Обновить ключ»: старая
  ссылка умирает). Поэтому миграция — осознанный выкат ПОСЛЕ проверки, что ноды принимают
  короткий id, с уведомлением клиентов (бот/ЛК). Выкат фичи: деплой → `SHORT_UUID_ENABLED=true`
  → добавить тест-устройство, проверить импорт на INCY/HAPP/v2raytun на всех нодах → затем
  миграция старых. ⚠️ если на какой-то ноде старый xray без маппинга строка→UUID — короткий
  id там не заработает (обновить xray на ноде).
- **Токены заведения нод (2.2, сделано):** таблица `node_tokens(token PK, label,
  enroll_ssh BOOL, created_at)` — метаданные токенов раздачи appaz (сами токены =
  каталоги `/<APPAZ_PUBLISH_DIR_BASE>/<TOKEN>/`). Чистое — `stores/node_tokens.py`
  (`valid_token`/`publish_env`/`merge_tokens`/`oneliner`, тест=бой). Админка (вкладка
  «Токены нод», `api/admin/node_tokens.py`): список токенов (скан FS + метаданные БД),
  пер-токен тумблер **enroll_ssh** (класть ли `backend_node_key.pub` → `publish.sh`
  `PUBLISH_PUBKEY=1|0`), кнопка **«Опубликовать»** (подпроцесс `publish.sh` фикс-argv,
  токен строго hex → без инъекции). Пути — `APPAZ_PUBLISH_DIR_BASE`/`_BASE_URL`/
  `APPAZ_REPO_DIR` (business_settings, hot). Audit на toggle/publish.
  - **Добавление/удаление + ПАРОЛЬ на токен (ноя-2026).** В `node_tokens` добавлены
    `password_hash TEXT` (bcrypt, NULL=без пароля) + `password_set_at`. Новая таблица
    `node_token_pw_confirms(id PK — секрет email-ссылки, token, kind set|reset|remove,
    new_hash, expires_at, used_at, created_at)` — одноразовые подтверждения смены пароля.
    Админка: **create** (`/admin/api/node-token/create` — hex + publish), **delete**
    (`/admin/api/node-token/delete` — rmtree раздачи + метаданные), **password/request**
    (set/remove требуют админ-пароль, reset — восстановление; шлёт email-ссылку на
    `ADMIN_EMAIL`). Когда у токена задан пароль — ПОЛНЫЙ гейт поднятия: bootstrap
    спрашивает пароль → `POST /api/node/token-auth` (мастер bcrypt-верифицирует → HMAC-тикет
    `node_token_auth.make_ticket`, TTL 2ч) → `enroll-exit/enroll-bek` требуют `X-Token-Ticket`
    (`verify_ticket`; TG-реле НЕ гейтим — не ломать уже поднятые ноды). Активация пароля —
    по клику email-ссылки (`GET /api/node-token/pw-confirm?id=` на публичном sihaweb).
    Kill-switch `NODE_TOKEN_PASSWORD_ENABLED` (hot, деф. True). Чистое — `stores/node_token_auth.py`
    (`make_ticket`/`verify_ticket`/`hash_password`/`check_password`/`gen_token`/`confirm_usable`,
    `tests/test_node_token_auth.py`). Нода — шаг авторизации в `bootstrap-node.sh.template`
    (env `NODE_TOKEN_PASSWORD`) + тикет в `lib/enroll.sh`; offline `deploy/tests/test-token-auth.sh`.
    ⚠️ После раската — «Опубликовать все» (новый bootstrap). Детали — CLAUDE.md.
  - **Имена карточки + флаги (ноя-2026).** Таблица `server_flags(id, label, sort_order, created_at)`
    — управляемый на мастере список КЛИЕНТСКИХ имён карточек (флаги, напр. «🇳🇱 Нидерланды»);
    колонка `servers.bek_name` (техническое имя бека). `servers.name`=техническое (hostname),
    `display_name`=клиентское. Админка: «Токены нод» → «Флаги серверов» (`/admin/api/server-flags/*`).
    Нода тянет токен-gated `GET /api/node/server-flags`, при поднятии показывает номерами → мастер
    резолвит `flag_choice` в display_name (`server_flags.pick_flag`, строго из списка). enroll-exit
    EDIT обновляет `name`=hostname; enroll-bek пишет `bek_name`; egress-back сохраняет bek_name.
    Чистое — `stores/server_flags.py` (`tests/test_server_flags.py`); нода — `lib/enroll.sh`
    (offline `test-enroll.sh`). deploy.sh → SHA256 пересчитан.
  - **Пер-токен BASE_URL раздачи (ноя-2026, для бека с заблокированным IP).** Колонка
    `node_tokens.base_url TEXT` (NULL=глобальный). Зачем: бек с заблокированным IP не достучится
    до мастера напрямую, поэтому для ЕГО токена ставим **deploy-домен** (A-записи = IP зарубежных
    нод с edge-прокси `purpose=site` на мастер) — и команда ноды (`curl <BASE_URL>/<TOKEN>/bootstrap.sh`),
    и нода→мастер API (enroll/templates/notify) идут через него. `_run_publish` при заданном
    base_url прокидывает его в `BASE_URL` и выводит `MASTER_API_HOST` = host этой базы
    (`node_tokens.host_of`); пусто → глобальные `APPAZ_PUBLISH_BASE_URL` + `EDGE_MASTER_ADDR`
    (обратная совместимость). Чистые — `node_tokens.valid_base_url`/`host_of` (тест=бой). Правится
    в карточке токена (поле «BASE_URL раздачи») + при создании токена. ⚠️ deploy-домен должен
    (а) быть на Cloudflare с A-записями IP зарубежных нод, (б) те ноды должны иметь edge-прокси
    `purpose=site` на мастер (`/appaz-deploy/` + `/api/node/` в :443 vhost мастера), (в) при их
    egress-настройке на бек — master-direct routing (`ip rule to <master> table main`), чтобы
    bootstrap/enroll шли на мастер ПРЯМО, а не в туннель к беку. Нужен `sudo systemctl start
    sihamigrate.service` (новая колонка).
- `users.is_partner BOOL` — админ включает блогеру (создание промокодов + вывод USDT).
- `users.trial_granted BOOL` — one-shot флаг «пробный доступ получен».
- `promo_codes.kind VARCHAR(16) DEFAULT 'balance'` (`balance`|`partner`) +
  `owner_user_id BIGINT`; `bonus_amount` теперь NULLable (у партнёрских кодов NULL).
- `partner_earnings` — реф-заработок 10%: `id, partner_id, referral_id,
  source_payment_ref, amount_rub, state, rate_rub_usdt, amount_usdt, accrued_at,
  converted_at, clawback_debited (bool — converted-начисление уже пересчитано в долг
  партнёра при возврате, идемпотентность), debt_offset_rub (сколько из pending ушло на
  гашение долга партнёра)`. **state:** `pending|converted` (приход) → при возврате
  пишется ОТДЕЛЬНАЯ строка `refund` с `amount_rub<0` (строка прихода НЕ мутируется), а
  исходный pending помечается `refunded`; `voided` — легаси-снятие; `debt` — строка
  долга. **CHECK `amount_rub >= 0 OR state IN ('refund','debt')`** (migrate.py): раньше
  был жёсткий `amount_rub >= 0`, из-за чего возврат (отрицательная строка) падал с
  `partner_earnings_amount_rub_check`, и весь возврат в админке откатывался; ослаблен
  идемпотентным DROP/ADD. Индексы: pending по accrued_at, по partner_id, по
  source_payment_ref (для отката).
- `users.partner_debt_rub DECIMAL(12,2)` — скрытый долг партнёра (возврат реферала
  после конвертации начисления в USDT); гасится из будущих начислений. См. «Скрытый
  долг партнёра» в разделе партнёрки.
- `partner_withdrawals` — дебет сейфа: `id, partner_id, amount_usdt (на руки),
  commission_usdt, network, address, memo, state (requested|paid|rejected), created_at,
  paid_at, admin_note`. Внутренний перевод в ЛК = строка `paid` `network='internal'`.

### Бонус-режимы (`core/config.py`)
`BONUS_MODE` (business_settings) — единый enum `cpa|revshare|sub_trial`, вытеснил
булев `PROMO_MODE`. Back-compat: пусто/мусор → выводим из старого `PROMO_MODE`
(True=cpa, False=revshare) через чистую `resolve_bonus_mode`. `PROMO_MODE` теперь
ПРОИЗВОДНОЕ (True ⟺ 'cpa') — все прежние call-sites работают. `bonus_mode()` /
`balance_bonus_enabled()` — хелперы (hot-reload). В `sub_trial` баланс-бонусы
(welcome за подписку/регистрацию) выключены — заменены пробной подпиской.

### Персональные промокоды (kind='partner') — `stores/promo_store.py`
Активация: делает активировавшего рефералом владельца (`invited_by=owner`, только
если ещё не чей-то реферал) + сразу выдаёт бонус-подписку на `PARTNER_PROMO_SUB_DAYS`
дней тарифа `PARTNER_PROMO_PLAN_ID` (grant-free-days, без денег). `create_partner_code`
(только is_partner), `validate_partner_code` (превью), `activate_partner_code`
(атомарно: cooldown + consume + реферал + выдача; extend существующего устройства
или новое). Вход: бот `_try_activate_promo`, ЛК `/api/promo/activate` (+
`/api/promo/partner_confirm` для «продлить/новое»), админ-кнопка «промокод» в карточке.
**Самообслуживание (M9):** партнёр сам создаёт/удаляет СВОИ vanity-коды (латиница
A-Z/цифры 3–20) — до `PARTNER_MAX_CODES` (дефолт 5, антиспам). `promo_store`:
`partner_create_own_code` (лимит `can_create_code` + `create_partner_code`),
`partner_delete_own_code` (по владению), `list_partner_codes`/`count_partner_codes`.
Вход: ЛК-модалка «Мои промокоды» (`/api/partner/create_code|delete_code`), бот
`/partner` → «🎟 Мои промокоды» (FSM `PartnerFSM.new_code`). Награда по коду —
глобальная (`PARTNER_PROMO_SUB_DAYS/PLAN_ID`), не на код.
**Цензура кода:** `promo_store.blocked_code_reason(code)` — чистая, блокирует
известную брань (EN + рус. транслит) + зарезервированные `RAMADAN`/`MARSHO`
(просьба владельца) регистро-независимой ПОДСТРОКОЙ. Гейт стоит в `validate_manual`
→ покрывает ВСЕ ручные пути (партнёрский vanity, админский ручной, подарочный);
`generate_code` ре-роллит редкое совпадение. Список `_BLOCKED_SUBSTRINGS` заведомо
неполон и правится в коде (`stores/promo_store.py`, НЕ business_settings — это
статический фильтр), тест `tests/test_promo_censor.py`. Юзеру — короткое «Такой
промокод недоступен, выберите другой» (не раскрывает слово/список).

### Пробный доступ (sub_trial) — `stores/trial_store.py`
Кнопка «Получить пробный доступ» видна при `bonus_mode()=='sub_trial'` И
`created_at >= MODE3_TRIAL_SINCE` (go-live datetime; пусто → off у ВСЕХ) И
`NOT trial_granted` (чистая `trial_button_visible`). Нажатие → `grant_trial`
(атомарный one-shot claim `UPDATE ... WHERE NOT trial_granted RETURNING` +
grant-free-days на `MODE3_TRIAL_PLAN_ID`/`_SUB_DAYS`, минуя имя/тариф) → экран выбора
приложения. Surfaces: бот welcome (`_trial_button_row`→`trial:start`→`trial:os:*`),
ЛК баннер над устройствами (`/api/trial/grant`). Лендинг (pre-auth) уводит в бота.
Пришедшие ДО go-live уже получили старый 100₽-бонус → кнопку не видят.

**Бонус-оффер в welcome — МОД-РЕЖИМ, не вшит в текст.** Текст `welcome` (bot_messages) =
только приветствие; бонус-CTA рисуется КОДОМ по `bonus_mode()`: cpa → строка-оффер
«Дарим N₽ за подписку» (`bot_content.format_bonus_offer_line`, чистая+тест) + кнопка
`bonus_subscribe` из reply-меню; sub_trial → кнопка «Получить бонус» (пробный,
`_trial_button_row`); revshare → ничего. НЕ хардкодить сумму/кнопку бонуса в тексте
welcome — иначе в sub_trial висел бы старый оффер 100₽ (что и было; чинится сбросом
welcome к дефолту). `/start` теперь тоже прячет `bonus_subscribe`-кнопку из текста при
`not balance_bonus_enabled()` (как `act_main_menu`). Промокод: команда `/promo` доступна
всегда; кнопка «🎫 Ввести промокод» БОЛЬШЕ не вшивается кодом во все меню (раньше
`_promo_button_row` в welcome + главном меню → «висела везде»). Теперь это управляемое
действие `cmd:promo` (в `bot_content.ACTIONS`, значок в пикере редактора bot_messages):
админ вставляет `[[🎫 Ввести промокод|cmd:promo]]` в текст нужного сообщения. Роутинг —
`cb_inline_cmd` спец-веткой (нужен FSM, как `add_device`/`topup`) → `_open_promo_fsm`
(общий с `cb_promo_enter`/`promo:enter`, тот же activation-flow, что `/promo`).

**Цвет инлайн-кнопок (Bot API 9.4 `style`).** aiogram поднят `3.13.1 → 3.31.0` (в 3.25.0
появилось поле `InlineKeyboardButton.style`). Синтаксис в `bot_messages` расширен 3-м
опциональным сегментом: `[[Текст|cmd:NAME|синий]]` / `[[Текст|url:…|красный]]`. Telegram
поддерживает ТОЛЬКО три стиля — `primary`(🔵синий) / `success`(🟢зелёный) / `danger`(🔴красный);
фиолетового/розового/жёлтого в API нет. Разбор ярлыка — чистая `bot_content.resolve_button_style`
(рус/англ/emoji → значение API или None, +тест). Сборка кнопки — `bot._inline_btn` (ставит
`style` только если `InlineKeyboardButton.model_fields` его знает → graceful degradation, если
aiogram ещё старый; старые клиенты Telegram тоже просто покажут дефолтный цвет). В админ-редакторе
bot_messages — подсказка синтаксиса + чипы «🔵/🟢/🔴/✖ без цвета» (`appendBtnColor` красит
последнюю `[[…]]`-кнопку в тексте). ⚠️ ДЕПЛОЙ: нужен `pip install -r requirements.txt` (aiogram
3.31.0) + рестарт `sihabot`, иначе `style` игнорируется (кнопки без цвета, но не падает).

**Цвет КОДОВЫХ кнопок** (меню/баланс/устройство — не редактируются в bot_messages) —
централизованно по `callback_data`: мапы `bot._CB_STYLE_EXACT`/`_CB_STYLE_PREFIX` + чистая
`_cb_style` + пост-процессор `_colorize_kb` (проставляет `style` кнопкам по cb, пропускает
url/без-cb и уже покрашенные — напр. админский `[[…|цвет]]`). Применён в `inline_menu_kb`
(главное меню/помощь), `balance_kb`, клавиатуре устройства; `_HOME_BTN` (🏠 Главное меню,
shared-объект) покрашен синим глобально. Текущая раскраска: 🏠 Главное меню + 💬 Поддержка +
📲 QR + 👥 Изменить кол-во = синий; 💰 Баланс + 📱 Устройства + 💸 Пополнить + ▶️ Возобновить +
➕ Докупить трафик = зелёный; 🗑 Удалить = красный. Менять набор — только в этих двух мапах
(единый источник). +8 тестов.

**Вознаграждение рефералки в боте — тоже МОД-РЕЖИМ, не вшито в текст.** Строки
«а вы получаете:» в `invite_friend_intro` (bot_messages) заменены единым плейсхолдером
`{ref_reward}`, который `act_invite_friend` заполняет из `bot_content.referral_reward_line`
(чистая+тест) по `config.bonus_mode()`: cpa → «N₽ когда друг подключит первое устройство»
(CPA за первое устройство, `CPA_FIRST_DEVICE_BONUS_RUB`); revshare/sub_trial → «N₽ за
первое пополнение от M₽ + P% с каждого пополнения навсегда» (`REFERRAL_FIRST_TOPUP_BONUS_RUB`
/ `..._THRESHOLD_RUB` / `REFERRAL_PERCENT`). При переключении BONUS_MODE текст рефералки
пересобирается сам — переписывать не надо. ⚠️ Текст admin-редактируемый: на проде, если
`invite_friend_intro` кастомизирован в БД со старыми хардкод-строками, сбросить его к дефолту
(или вставить `{ref_reward}` вместо строк вознаграждения), иначе авто-адаптации не будет.
Прочие плейсхолдеры (`{first_topup_bonus}`/`{ref_percent}`/…) остались доступны для ручной
сборки текста.

**Редактор bot_messages — честная карточка + «Сбросить к стандарту».** `bot_messages` в
БД — замороженный снимок (сидируется `ON CONFLICT DO NOTHING`, раньше `update_message` менял
только `text`), поэтому `title`/`placeholders`/дефолтный текст в БД со временем ДРЕЙФОВАЛИ
от кода — админ видел устаревшие подсказки (без нового `{ref_reward}`) и не мог понять, «та
ли это версия». Теперь `bot_content._message_view` (чистая+тест) отдаёт `title`+`placeholders`
ВСЕГДА из кода (источник правды), `text` из БД, плюс флаги `customized`/`is_default`/`orphan`
(+`default_text`). `list_messages` строит карточки через неё и добавляет осиротевшие ключи
(есть в БД, нет в коде → «не используется»). В админ-редакторе — бейдж
`по умолчанию`/`изменено`/`не используется` и кнопка «Сбросить к стандарту» (endpoint
`POST /admin/api/bot/message/reset` → `bot_content.reset_message`: для ключа кода возвращает
свежие text+title+placeholders, для осиротевшего — удаляет строку; инвалидирует кэш).
`update_message` теперь тоже обновляет title/placeholders (снимок не дрейфует). Так решается
«не понятно, та ли это сообщение и нужно ли»: старый кастом (напр. `invite_friend_intro` со
старыми хардкод-строками) виден как «изменено» → один клик «Сбросить» переводит на `{ref_reward}`.

**ЛК: нативные `confirm()` → кастомная модалка `uiConfirm`** (`api/web.py`, `#ui-confirm-modal`,
Promise<bool>). Нативный `confirm()`/`prompt()` сворачивают Telegram-webview → все 6
подтверждений (продлить/удалить промокод/выйти со всех/отвязать TG/ротация ключа/удалить
устройство) переведены на модалку. Текст — plain (`textContent`+`white-space:pre-line`,
без HTML-инъекции из имён устройств/кодов).

### Grant-free-days (общий примитив, `stores/device_service.py`)
`add_device(free_days=N)` — `expires_at=now+N`, `auto_renew=TRUE` (НЕ False — иначе
`norenew_off` CTE сразу выключит), без списания; prepaid-gate в `_BULK_BILLING_SQL`
(`device_price WHERE expires_at IS NULL OR <= NOW()`) не списывает пока подписка
активна, по истечении — штатно входит в биллинг. `stack_free_days` — стек дней
(триал 1д + промокод 3д = 4д, любой порядок). `extend_device_free_days` — продление.

### Реф-заработок 10% + сейф + вывод (`stores/users_store.py`, `stores/partner_store.py`)
- Роутинг (M2): `apply_topup_referral_rewards` — если inviter `is_partner` →
  `accrue_partner_earning` (pending RUB, привязка к payment) ВМЕСТО начисления в
  `balance_bonus`. Чистая `revshare_destination(is_partner)`. `REFERRAL_REVSHARE_PERCENT`
  3→10.
- **Партнёр = ТОЛЬКО 10% в сейф, никаких обычных реф-бонусов.** После accrue сейфа
  `apply_topup_referral_rewards` делает `if inviter_is_partner: return` — партнёрскому
  инвайтеру НЕ начисляется CPA-50₽ за первое пополнение, balance-revshare и
  activation-пуш. Аналогично `device_service.add_device` обнуляет `inviter_id` при
  партнёрском инвайтере (нет first_device CPA / activation). Партнёрский реферал
  (пришёл по промокоду/ссылке партнёра) в обычной реф-программе не участвует.
  Раньше партнёру капал ещё и CPA-50₽ «Бонус за приведённого друга» (баг).
- Откат (M3): возврат реферала в окне → `void_partner_earnings_for_payment` (чарджбэк,
  `stores/chargeback.py`) / `_for_referral` (refund, `api/admin/payments.py`); только
  `pending` (чистая `is_earning_clawbackable`), `converted` иммунны.
- Конвертация (M4): cron `sihapartner-convert.timer` (08:00 и 20:00 МСК, дважды в день) → `workers/partner_convert.py`:
  `pending` старше `PARTNER_CONVERT_DELAY_DAYS` (дефолт 3, динамич.) → USDT по курсу
  Rapira (`core/rapira.py`, кэш в Redis, fail-soft) → `converted`. `PARTNER_CONVERT_ENABLED=false`=dry-run.
- Сейф/вывод (M7): доступно = Σ converted.amount_usdt − Σ (requested|paid).(amount+
  commission). Вывод: gross с сейфа, net = gross − комиссия сети (TON/BEP20=1,
  TRC20/ERC20=2 USDT, `WITHDRAW_COMMISSION_*`); гейт net>0 (минимума НЕТ) + gross≤доступно;
  memo для TON НЕобязателен (M10: пустой → модалка-подтверждение на фронте «на биржу
  memo обязателен»); заметка «вручную до `WITHDRAW_MANUAL_ETA_DAYS` сут». **Фронт-валидация
  адреса по сети** (M10, `_PARTNER_ADDR_JS` в web.py): TON — CRC16 friendly/raw, TRC20 —
  base58check (SHA-256d), ERC20/BEP20 — формат 0x+40hex (идентичны → модалка «сеть верна?»);
  крипто-ошибка → fail-open (не блокируем). Перевод
  в ЛК: USDT→RUB по курсу (без комиссии) → `balance_main`. Surfaces: бот `/partner`
  (FSM), ЛК карта «Партнёрам»→модалка (`/api/partner/*`), админ-очередь заявок на
  вкладке «Платежи» (paid/reject, reject снимает hold).
- **История в ЛК: три вкладки + «Подробнее» (2026-09).** Модалка «Партнёрам» → секция
  «История» разбита на вкладки:
  - **Начисления** — все `partner_earnings`, 2-строчные строки с иконкой направления:
    входящая (pending/converted, зелёная ↓, `+сумма`) vs исходящая (`voided` = реферал
    вернул платёж в окне, красная ↑, `−сумма`, подпись «возврат реферала») — клиент видит,
    почему сумма ушла. Клик → детали (реферал маск., `#id`, статус, сумма/время начисления;
    для converted — время конвертации/курс/USDT; для voided — «реферал вернул платёж»).
  - **Конвертация** — ОПЕРАЦИИ автоконвертации, а не отдельные строки: converted-начисления
    сгруппированы по прогону cron `(converted_at, rate)` (конвертер помечает всю пачку
    одним `NOW()`+курсом в одном UPDATE). Строка = «дата · N трз» / `Σ₽ → Σ USDT`; клик →
    детали операции (дата, курс, итоги, кол-во) + список входящих транзакций (каждая:
    `#id`, реферал, сумма, дата). Отдельной таблицы операций конвертации НЕТ — восстановлена
    группировкой (без миграции).
  - **Выводы** — `partner_withdrawals` (внешние заявки + internal-переводы в ЛК). Строка =
    «сеть · дата» / `net USDT` + статус (в обработке/выплачено/отклонено); клик → детали
    (направление, gross/комиссия/net, адрес/memo для внешних, даты, admin_note).
  - **Цвета/фильтры (сен-2026):** приход зелёный, любой минус (возврат) красный,
    возвращённый приход серый. Над списком — фильтр по статусу (Начисления:
    заморожено/сконвертировано/возвраты/возвращённые) + период (С/По, `<input type=date>`),
    фильтрация клиентская по `item.ymd` (`YYYY-MM-DD`, добавлено в history_item/
    withdrawal_item/группы конвертаций); лимиты выдачи подняты (history/conv 300, wd 200).
  Данные — `/api/partner/summary` (только сводка/коды/сети, БЕЗ истории). История —
  ОТДЕЛЬНЫЙ пагинированный `GET /api/partner/history?tab=accr|conv|wd&offset&limit&status&
  date_from&date_to` (ленивая подгрузка порциями по 20, кнопка «Показать ещё» — чтобы не
  тянуть всё разом при плохом интернете/большом объёме; фильтры статус/период — теперь
  СЕРВЕРНЫЕ). Дата+**время** в строках, в МСК (`AT TIME ZONE 'Europe/Moscow'`). Конвертация
  пагинируется ПО ОПЕРАЦИЯМ (группам `converted_at`). Чистые шейпы/группировка
  (тест=бой, `tests/test_partner.py`): `partner_store.history_item` / `group_conversions` /
  `withdrawal_item`; async (offset/limit/фильтры, `{items, has_more}`) — `partner_history` /
  `partner_conversions` / `partner_withdrawals_history`. Модалка деталей — `partner-detail-modal` (z-70, поверх
  партнёрской, `openModal` стекается — не закрывает нижнюю). ID операций — числовой
  BIGSERIAL `#id` (компактно/дёшево на масштабе; партнёр видит только свои — API фильтрует
  по `partner_id`).
- **Прозрачность в админке (2026-09).** В карточке юзера (модалка) — аккордеон
  «Партнёрка / Рефералы»: кем приглашён (inviter), список его рефералов (с бейджем
  «пополнял»), а для партнёра — баланс (pending RUB / available+earned USDT / кол-во
  рефералов) и все его промокоды (код, kind, бонус, использования, активность).
  Данные — `users_store.get_user_transparency` (встроен в `get_user_detail` под ключом
  `transparency`); имена/email РЕАЛЬНЫЕ (админ-view, без маскировки, в отличие от
  клиентского `mask_identity`). Кнопка «открыть» рядом с рефералом/инвайтером ведёт в
  их карточку. Рендер — `admin_dashboard.js::openUserDetail` (секция `referral`).

### Флаги (все `_env`/business_settings, hot-reload)
`BONUS_MODE`, `REFERRAL_REVSHARE_PERCENT`=10, `PARTNER_CONVERT_ENABLED`,
`PARTNER_CONVERT_DELAY_DAYS`=3, `PARTNER_PROMO_SUB_DAYS`=3/`_PLAN_ID`,
`MODE3_TRIAL_SUB_DAYS`=1/`_PLAN_ID`/`_SINCE`, `WITHDRAW_COMMISSION_TON|BEP20|TRC20|ERC20`,
`WITHDRAW_MANUAL_ETA_DAYS`=3, `RAPIRA_RATE_URL|SYMBOL|TTL_SEC|TIMEOUT_SEC`.
Тесты — `tests/test_partner.py` (чистые: revshare-роутинг, откат, rub↔usdt, стек дней,
resolve_bonus_mode, гейт кнопки триала, маскировка, превью вывода).

### Follow-up: бонусные тарифы (карточка) + подарочные коды + фиксы A/B
Настройка бонусов переехала **В КАРТОЧКУ ТАРИФА** (минимум правок файлов). Новые колонки:
`plans.bonus_role` (`welcome`|`promo`|NULL — синглтон, гарантирует `api_plans_save`),
`plans.bonus_days`, `plans.bonus_convert_to_plan_id` (приёмник); `devices.is_bonus` (бадж) +
`devices.bonus_convert_plan_id` (СНИМОК приёмника на момент выдачи); `promo_codes.grant_plan_id`
+ `kind='gift'`. Config-ключи `MODE3_TRIAL_PLAN_ID`/`PARTNER_PROMO_*` больше не нужны — грант
берёт тариф по роли (`users_store.get_bonus_plan(role)`); в config остались `BONUS_MODE`,
`MODE3_TRIAL_SINCE`.
- **Жизненный цикл.** Пробный/промо/подарок выдают устройство `is_bonus=TRUE` с баджем
  «🎁 Бонус» (ЛК `web.py:7377`, бот `_render_devices_list`). По истечении `expires_at` суточный
  `run_billing` ПЕРЕД `_BULK_BILLING_SQL` конвертирует его в приёмник
  (`convert_expired_bonus_devices` + чистая `bonus_conversion_target`): `plan_id=приёмник,
  is_bonus=FALSE, expires_at=NULL` → дальше обычный биллинг (деньги+автопродление → продление;
  нет денег → пауза; снят автопродление → пауза). Бадж авто-меняется на Сутки/Месяц приёмника.
  `bonus_convert_plan_id IS NULL` → не конвертим (паритет grant-free-days). Fire-and-forget
  resync assigned по тарифам-приёмникам.
- **Почасовой `sihabonus` (точность ±1ч + напоминания).** Поверх подневного backstop —
  воркер `workers/bonus_lifecycle.py` (`sihabonus.timer`, раз в час): в час истечения бонуса
  конвертит в приёмник и СРАЗУ списывает — месяц по сетке (`bypass.bypass_price`), день
  pro-rata за остаток (`prorate.prorate_amount`); нет денег / снят автопродление → пауза
  (`pause_devices_xray_disable`). За ~12/4/1ч (`BONUS_REMINDER_HOURS`) шлёт
  `notify_bonus_expiry` ТОЛЬКО при недоборе баланса на списание (дедуп по
  `{device_id}:{bucket}` через `notification_log`; auto_renew off / хватает денег → молчим).
  Чистые решения — `stores/bonus_lifecycle.py` (`parse_reminder_hours`/`bonus_reminder_bucket`/
  `bonus_lifecycle_charge`/`reminder_underfunded`, тесты в `test_partner.py`); срок/остаток
  (`is_expired`/`hours_left`) считаются в SQL (tz-safe, без naive/aware сравнений).
  `BONUS_LIFECYCLE_ENABLED=false` = dry-run. При enabled — основной путь: конвертит в течение
  часа, к 00:00 устройство уже `is_bonus=FALSE` → backstop-конверсия ничего не находит,
  двойного списания нет. Месячный приёмник: `expires_at=next_monthly_expiry` (renew) / `NOW()`
  (pause) → дальше штатный `sihabypass`; подневный: `expires_at=NULL` → штатный 00:00.
  - **Уведомление о ПАУЗЕ (2026-09).** При `action=pause` (нет денег / снят автопродление)
    воркер шлёт `notify_bonus_paused` (kind `bonus_paused`, one-shot `{device_id}:paused`):
    раньше приходило только «за час до», а само отключение — молча. Текст ветвится по
    `auto_renew` (выключен → «включи тумблер»; хватало бы денег → «пополни на N₽ и Возобновить»
    + `_topup_inline_kb`).
  - **Сброс квоты при конверсии renew (2026-09).** `_apply_conversion` при renew ставит
    `data_quota_gb_bonus=0` и зовёт `device_service.reprovision_origin_quota` (remove+add
    клиента на origin по НОВОМУ тарифу-приёмнику): сбрасывает потраченный трафик и ставит квоту
    приёмника (напр. 20 ГБ). Раньше на origin оставалась старая бонусная 0.5 ГБ, а ЛК/клиент
    показывали 20 ГБ — расхождение источника истины. Гейт: только `SUB_CDN_ENABLED` +
    `plans.is_bypass` + активное (не paused) устройство.
  - **Переход тарифа и пауза — в истории ЛК (2026-09).** Раньше конверсия бонуса писала
    `transactions` только при renew СО списанием (`charge_activation` → expense «Окончание
    бонуса»). Теперь «переход тарифа» виден ВСЕГДА, даже без денег: `_apply_conversion` при
    renew-бесплатно/pause пишет amount-0 `transactions(type='action')`, тексты — чистая
    `bonus_lifecycle.bonus_convert_note(action, device_short, receiver_name, auto_renew)`
    (pause → «Окончание бонуса — устройство приостановлено» + причина/призыв пополнить; иначе
    нейтральный «переход на тариф X»). Backstop-конверсия 00:00
    (`billing.convert_expired_bonus_devices`) пишет тот же нейтральный переход (`action='convert'`).
    Дублей нет: конвертит ровно один путь (hourly ИЛИ backstop). Тест — `test_bonus_lifecycle.py`.
- **Подарочный код (Feature E, `kind='gift'`).** Админский, фикс. дата окончания =
  `promo_codes.expires_at` (тот же cutoff = валидность кода И срок устройства): активировал
  16.09 или 10.10 — устройство до 16.10. Бонус-тариф — `grant_plan_id` (селект в форме промо,
  дефолт роль `promo`). `create_gift_code`/`activate_gift_code`/`validate_gift_code`; выдача —
  `add_device(bonus_until=...)` (абсолютный срок). Для Рамадан/Курбан-байрам.
- **Bug A (ложь «продлено»).** Кандидат на продление — ТОЛЬКО `is_bonus=TRUE` (было «не на
  паузе» → ложный вопрос без бонус-устройства). Нет бонусного → сразу новое. Продление
  реактивирует паузу бесплатно (`_set_bonus_expiry_reactivate`). Бот — inline-выбор
  «продлить/создать» (`promo:pext`/`promo:pnew`). Чистая `can_extend_bonus`.
- **Защита от дурака — вопрос «новая/продлить» + выбор при 2+ + нельзя продлить паузу
  (окт-2026).** Исходный баг: юзер применял промокод к платной/конвертированной подписке НА
  ПАУЗЕ (месячная СВОБОДА) и бесплатно её воскрешал (`extend_device_free_days` реактивирует
  паузу). Кандидаты — чистая `promo_store.eligible_bonus_for_extend(bonus_devices)`: бонусные
  (`is_bonus=TRUE`), АКТИВНЫЕ (`expires_at` NULL/в будущем) И **НЕ на паузе** (на паузе →
  исключаем: конвертировалась в платный тариф), отсортированы по `created_at` (старое=пробное
  первым). Поток (бот/веб одинаково):
  - **0 кандидатов** → сразу НОВАЯ промо-подписка (вопрос не задаём — продлевать нечего;
    веб — `choose_partner` с `devices:[]`, фронт открывает выбор ОС);
  - **≥1 кандидат** → вопрос **«Создать новую / Продлить существующую»**. «Новая» → новое
    устройство (выбор ОС). «Продлить»:
    - **1 кандидат** → ПОДТВЕРЖДЕНИЕ «точно продлить {short}?» → продление;
    - **2+ кандидата** → ВЫБОР какую продлить → ПОДТВЕРЖДЕНИЕ «точно эту?» → продление
      (чтобы по невнимательности не продлить не ту — критично для admin-промокодов «кто
      угодно»).
  `pick_promo_extend_target` = `eligible[0]` or None (хелпер для случаев без выбора).
  Боевые пути: бот `_try_activate_promo` (0→new, ≥1→`_promo_new_or_extend_kb`);
  `cb_promo_extend_list` (`promo:pexlist`) — «Продлить» → 1: экран подтверждения, 2+:
  `_promo_extend_choice_kb`; `cb_promo_extend` (`promo:pext`) — выбор конкретной (2+) →
  подтверждение; `cb_promo_extend_confirmed` (`promo:pextc`) — продление. Три шага повторно
  валидируют paused/истёкшее/принадлежность (закрыта старая/подделанная кнопка). Веб
  `/api/promo/activate` (partner+gift) всегда отдаёт `choose_partner` с `devices` (пусто=0
  или список, `_promo_eligible_payload`); фронт `activatePromo`: 0→OS-picker, ≥1→`uiConfirm`
  «Продлить существующую/Создать новую», продлить→(1: подтверждение; 2+: перебор с
  подтверждением) → `partner_confirm(action='extend')`. **`partner_confirm` при `extend`
  валидирует** eligibility (своя + is_bonus + не на паузе + не истекла) ДО начисления —
  закрыта дыра «extend любого device_id через API».
  Тест — `tests/test_promo_extend.py` (`eligible_bonus_for_extend` + `pick_promo_extend_target`).
- **Bug B (тихий сейф).** `apply_topup_referral_rewards`: партнёрское начисление в сейф
  вынесено ВЫШЕ гейта `if PROMO_MODE: return` → партнёр получает 10% при ЛЮБОМ бонус-режиме
  (раньше в cpa-режиме сейф молчал). Чистые `revshare_amount`, `partner_accrual_gated_by_mode`.
- **Переход на sub_trial + бонус за подписку старым.** Кнопка «Получить бонус» (sub_trial):
  теперь в ГЛАВНОМ меню бота + ЛК-баннере, видимость гейтится наличием welcome-тарифа
  (`trial_store.user_trial_state`; дни из `bonus_days`, не из config). Денежный бонус за
  подписку на канал СОХРАНЁН для СТАРЫХ юзеров (рег. до `MODE3_TRIAL_SINCE`, ещё не получивших):
  авто-начисляется СОБЫТИЙНО при заходе в бота, если подписан
  (`bot._maybe_grant_legacy_channel_bonus` fire-and-forget из `act_main_menu`; атомарный
  SQL-claim + throttle раз/сутки через `users.channel_bonus_checked_at`;
  `legacy_channel_bonus_amount`=`BONUS_SUBSCRIBE`, НЕ гейтится `balance_bonus_enabled`). Новые
  (после go-live) получают только 1-дневный триал. Приёмник конверсии — подневный (→ подневной
  биллинг, expires_at=NULL) ИЛИ месячный (→ следующий sihabypass спишет за месяц / поставит
  паузу, конверсия ставит expires_at=NOW(); чистая `billing.bonus_convert_reset_expiry`). У
  бонус-тарифа «цена/день» не обязательна.
Тесты — `tests/test_partner.py` (+ `bonus_conversion_target`, `can_extend_bonus`,
`gift_extend_expiry`, `revshare_amount`, `legacy_channel_bonus_eligible`).

## Критичная бизнес-логика

### Антифрод (REG-024 → REG-042 разделение)
- **TG-бонус** (25₽): `act_bonus_subscribe` / `callback_check_sub_bonus`. Защита 2 уровня под lock'ом — `users.bonus_given` + `identity_received_bonus('tg', tg_id)`. После выдачи — `mark_identity_bonused(uid, 'tg', tg_id)`.
- **Email-бонус** (5₽): `api_auth_verify`. Защита 2 уровня под lock'ом — `users.email_bonus_given` + `identity_received_bonus('email', email)`. После — `mark_identity_bonused(uid, 'email', email)`.
- **Разделение каналов** (REG-042): юзер получивший email-бонус может ещё получить TG-бонус (привязав чистый TG), и наоборот. mark_identity_bonused помечает ОДНУ identity, не все.
- **Outgoing архивация** (REG-028): `unlink_tg` и `link_email_confirm change-path` ДО обнуления полей вызывают `remember_identity` с `received_bonus = users.bonus_given`. Гарантия что «выброшенный» tg_id/email навсегда в blocklist.
- **Inheritance** в `remember_identity` (REG-027): новая запись наследует `received_bonus=TRUE` если в history уже была TRUE по тому же type/value (даже на удалённом user_id).
- **Sync в ensure_user**: при INSERT нового TG-юзера, если `identity_received_bonus('tg', tg_id)=TRUE` → сразу `UPDATE users SET bonus_given=TRUE`.

### Merge аккаунтов (`attach_tg_via_token`) — ACID + умная логика
- Балансы: оба=0 разрешено, один>0 другой=0 разрешено (keep = тот у кого баланс), оба>0 → `support_needed`.
- `email_user.tg_id` ≠ sender_tg_id (уже привязан другой TG) → `already_used`.
- `sender.email` ≠ `email_user.email` (TG-юзер уже имеет свой email) → `tg_has_other_email` (REG-035).
- При merge: UPDATE drop = NULL по конфликтующему UNIQUE-полю, потом UPDATE keep (`email`, `tg_id`, `username`, `password_hash COALESCE`, `email_verified_at COALESCE`, `bonus_given OR`, `email_bonus_given OR`).
- UPDATE `transactions/payments → keep`, DELETE `devices/notification_log` от drop, перенос `tariff_access ON CONFLICT DO NOTHING`, `identity_history.user_id = keep`, DELETE `users WHERE drop`.
- Всё в одной `conn.transaction()` — ACID.
- `_drop_had_resources` (devices/transactions/payments EXISTS) определяет: возвращать `merged=True` или `False`. Пустой drop = простое «привязан», без текста «Аккаунты объединены» (REG-039).

### Soft-delete / Hard-delete / Reactivation
- `soft_delete_user`: устройства DELETE, `is_deleted=TRUE`, `phone/magic_token/password_hash/balance` NULL/0. `tg_id/email/bonus_*` сохранены.
- Reactivation через `/start` бота: `ensure_user` UPDATE WHERE tg_id → оживляет (`is_deleted=FALSE`, `resurrected_at=NOW()`, `resurrected_via='tg'`).
- Reactivation через `/api/auth/register`: ветка `existing.is_deleted=TRUE` → UPDATE + новый пароль/код + `resurrected_via='email'`.
- `hard_delete_user` (admin tool): полное удаление, CASCADE по всем FK + identity_history.

### Smart password change (REG-013)
- `password_hash IS NULL` (после soft-delete / TG-only) → не требует current_password. Иначе требует.
- UI динамически скрывает поле «Текущий пароль» по `data-has-password`.

### Защита от регистрации ботов (REG-014)
- `dp.update.outer_middleware` дропает апдейты с `from_user.is_bot=True`. Defense-in-depth: `ensure_user` raise'ит на собственный bot_id (из BOT_TOKEN).
- `callback_start_create` передаёт `callback.from_user` явно (а не `callback.message.from_user`, который = бот). REG-020.

### Единое меню бота (REG-018)
- `_get_menu_state(tg_id)` — один SQL, один источник истины для `menu_kb`, `inline_menu_kb`, `update_user_commands`.
- `/menu` — отдельная команда (REG-037). `/start` теперь «Запустить / Перезапустить», `/menu` — главное меню (баланс/устройства/тарифы).
- В reply-keyboard добавлена кнопка «🏠 Главное меню».

### Бот-UX: инлайн-меню, edit-in-place, пагинация, TG ID
- **Главное меню инлайновое.** `act_main_menu` рисует кнопки через
  `inline_menu_kb("main")` (а не reply-клавиатуру): видно в web/desktop
  Telegram (reply-клава там не показывается) и правится «как страница».
  Reply-клавиатуру не убираем — её выставляют welcome / `_answer_msg`-фолбэки
  / «меню 👇», на мобильных она остаётся снизу.
- **Edit-in-place.** `_EditProxy` (в `bot.py`) оборачивает `callback.message`:
  первый `.answer()` инлайн-хендлера правит текущее сообщение вместо нового.
  Подключён в `cb_inline_cmd` (для всех cmd-действий, кроме `_NO_EDIT_ACTIONS =
  {cabinet, bonus_subscribe, invite_friend}` — там несколько сообщений/
  квитанция) и в `cb_nav_home`. Сами `act_*` не меняются. Graceful fallback:
  reply-разметка/медиа/`message is not modified` → без правки, дублей нет.
- **Пагинация устройств, истории операций и кнопок меню.** Общий хелпер
  `_pagination_row(prefix,…)` (◀ | N/total | ▶, индикатор шлёт `noop`). Кнопки
  главного меню (из `[[…|cmd:…]]` в тексте `main_menu`) пагинируются
  `_paginate_menu_kb(kb, page)` по `_MENU_PAGE_SIZE=5`: >5 кнопок → 5 + строка
  навигации (callback `menu:page:<n>`, `cb_menu_page`, edit-in-place).
  Устройства: `_render_devices_list(user_id, page=0)` по `_DEV_PAGE_SIZE=5`,
  `cb_dev_list` парсит `dev:list:<page>`. История баланса:
  `_render_history(user_id, page=0)` по `_HIST_PAGE_SIZE=10` (SQL
  `LIMIT/OFFSET` + `COUNT(*)`), `cb_balance_history` парсит `bal:history:<page>`
  и правит сообщение на месте (edit_text), кнопки «« Баланс» (`cmd:balance`) и
  «🏠 Главное меню». Раньше история была одним сообщением на 15 строк без
  листания.
- **TG ID в меню — замазан спойлером.** Строка `🆔 ID:
  <tg-spoiler>{id}</tg-spoiler>` под заголовком (Telegram-спойлер — виден по
  тапу). Вставляется в коде `_ensure_id_line` (в `act_main_menu`); ID НЕ в
  шаблоне `bot_messages` (миграция `_migrate_main_menu_tg_id` удалена, дефолт
  `main_menu` без `{tg_id}`). Деплой: `systemctl restart sihabot`.
- **Edit-in-place и для admin-inline-кнопок.** Кнопки `[[…|cmd:action]]` из
  админки правят сообщение на месте. `topup` (`cb_balance_topup`) и
  `add_device`/`add_device_quick` теперь тоже edit-in-place (через `_EditProxy`)
  и получили кнопку «🏠/Отмена» (`nav:home`), чтобы не застрять на экране без
  навигации. `_NO_EDIT_ACTIONS` сокращён до `{cabinet, bonus_subscribe}`
  (invite_friend правит на месте). Квитанции (ссылка оплаты, QR, FSM-ввод
  суммы/имени) — отдельными сообщениями.
- **ID устройства в истории операций.** Тайтлы транзакций device-операций
  содержат `device_short` (бот-история показывает title): «Добавлено
  устройство S12», «Удалено устройство S12», «Обновлён ключ S12», «Смена
  тарифа S12: PlanA → PlanB», «Устройство удалено (админ) S12». Правки в
  `device_service` (add/del/upkey/plan) и `users_store.delete_device` (admin);
  `get_device_with_plan` теперь отдаёт `device_short`/`short_id`.

### Возврат средств
- **Политика возврата (сен-2026, под модерацию Lava):** возврат ТОЛЬКО если
  услуга не оказана по нашей тех.вине; заявка рассматривается 24ч, возврат при
  одобрении 72ч — на реквизиты, с которых была оплата; удерживается комиссия
  платёжной системы «до N%» где **N = `REFUND_COMMISSION_PERCENT`**
  (business_settings, hot-reload, тот же процент считает реальный возврат в
  `api/admin/payments.py`). В текстах — плейсхолдер `{refund_commission}`
  (terms-страница подставляет в `_render_message_page`; refund-модалка ЛК — через
  параметр `refund_commission_percent`). Тексты: `bot_content` `terms_of_service`
  §7, refund-модалка ЛК, `site_content_store` `platega.terms.*` (без числа).
  Раньше было хардкодом «20–30%» и «на баланс». **Провайдер:** соглашение/тексты переведены на Lava; сама
  платёжная ИНТЕГРАЦИЯ пока Platega (лейбл «Оплата через Platega» на топ-апе не
  трогали — сменить на Lava вместе с переключением интеграции).
- **Самостоятельный возврат по умолчанию ВЫКЛ** (`REFUND_ENABLED=false`,
  business_settings). Возвраты — через техподдержку. Бекенд:
  `POST /api/payment/refund_request` при выключенном флаге отдаёт ошибку
  (проверка на сервере, не только скрытие кнопки); кабинет прячет кнопку
  «Запросить возврат» (`btn-refund-open`, флаг `refund_enabled_js`). Включается
  в админке (business_settings.json → `REFUND_ENABLED: true`).
- **Возврат из админки — ПО ТРАНЗАКЦИИ (инициирует поддержка, сен-2026).** Клиентская
  кнопка возврата выключена; возврат оформляет админ. Platega возвращает транзакции
  **целиком** (частичного возврата нет) и присылает ID транзакции, поэтому возврат
  привязан к КОНКРЕТНОМУ платежу, а не к произвольной сумме. Карточка юзера →
  «баланс» → секция «Возврат средств»: выпадающий список confirmed-платежей
  (`GET /admin/api/user/{uid}/refundable_payments`), админ выбирает нужный +
  комментарий. `POST /admin/api/user/refund` (`{user_id, payment_id, comment}`):
  списывает сумму платежа с `balance_main` (**может уйти в минус**, как чарджбэк),
  помечает платёж `refunded`, пишет `transactions` `refund_approved` (видно в ЛК →
  «История»), снимает реф-заработок партнёра ЭТОГО платежа
  (`void_partner_earnings_for_payment`), audit `user.refund`, шлёт
  `notifications.notify_refund`. Зеркалит авто-чарджбэк. Отдельно от
  user-инициированного `refund_request`/`refund_decision`.
- **Возврат реф-начисления — отдельная строка, приход не мутируется (сен-2026).**
  Возврат платежа реферала пишет ОТДЕЛЬНУЮ строку `partner_earnings.state='refund'`
  (`amount_rub<0`) — строку прихода (начисление) НЕ переворачивает в минус (математика
  прозрачна: `+приход` и `−возврат` отдельными строками). Далее
  (`_process_partner_refund_rows`, идемпотентно через `clawback_debited`):
  - `pending`-начисление → помечается `state='refunded'` (сумма остаётся +, видна как
    приход, но БОЛЬШЕ не конвертируется — конвертер берёт только `state='pending'`);
  - `converted` (уже в USDT, вернуть нельзя) → сумма ложится долгом
    (`users.partner_debt_rub`), «заморозка» уходит в МИНУС
    (`partner_summary.frozen_rub = pending_rub − debt_rub`), гасится из будущих
    начислений.
  Без формулировок «долг сервису» — просто приход/возврат/заморозка-в-минус.
- **Гашение долга видно в конвертации (сен-2026).** Долг гасится из будущих начислений
  (`accrue_partner_earning` → `apply_partner_debt`, тест=бой): партнёру капает net,
  сколько ушло в долг — в `partner_earnings.debt_offset_rub`. Вкладка «Конвертация»
  показывает «пришло gross₽ → сконвертировано net₽/USDT» (`group_conversions.
  total_gross_rub`/`total_rub`, per-txn `gross_rub`; тест=бой) — партнёр видит
  расхождение и считает сам. `converted` USDT выводятся свободно. Долг виден админу
  (`get_user_transparency.partner.debt_rub`). Работает для авто-чарджбэка и ручного
  возврата (оба через `void_partner_earnings_for_payment`). Схема:
  `users.partner_debt_rub`, `partner_earnings.clawback_debited`, `.debt_offset_rub`
  (`scripts/migrate.py`, аддитивно); states `refund`/`refunded` (старые `debt`/`voided`
  рендерятся как «возврат»/«возвращён» для совместимости).
- **ЛК партнёра: «Начисления» показывают РЕАЛЬНО заработанное, «Конвертация» —
  сконвертированное (сен-2026).** Транзакция начисления = сколько принёс реферал,
  вне зависимости от того, был ли сейф в минусе: `history_item.earned_rub = amount_rub
  (net) + debt_offset_rub` (было видно net-после-долга: реферал пополнил → заработал
  +150₽, но при долге −100₽ строка показывала +50 — теперь +150; тест=бой
  `test_history_item_earned_rub_gross_with_debt`). Вкладка «Конвертация» (строка) —
  наоборот, `total_rub` (net, реально ушедшее в USDT), не gross; детали конвертации
  по-прежнему раскрывают «пришло gross → сконвертировано net». Без долга earned==net,
  расхождения нет.
- **Сводка партнёра — 2 новых плитки (сен-2026).** `partner_summary` доп. отдаёт:
  - `earned_rub_total` — всего получено с рефералов, RUB, **ЧИСТЫМИ (с учётом
    возвратов)**. Считается `received_from_state_sums` из `GROUP BY state` (чистая,
    тест=бой): `refund`/`debt` (строки возврата) → `−`, ЛЕГАСИ-серое `voided`
    («начисление возвращено рефералом» БЕЗ парной −строки — старое «серело вместо
    отнимания») **НЕ считаем**, остальные (`pending`/`converted`/`refunded`/…) → `+gross`
    (`amount_rub + debt_offset`). НОВОЕ серое `refunded` НЕ исключаем: у него ВСЕГДА есть
    парный `refund` (−) → нетто 0 (исключение двоило бы вычитание при будущем возврате
    pending-начисления). `max(0,·)`
    — физически в минус не уходит (все вернули → 0), в отличие от «заморозки» (та МОЖЕТ
    в минус: сконвертированное в USDT назад не отнимаем). Боевой кейс: 270 приход − 100
    возврат, серое +200 не в счёт → 170 (а не 370).
  - `withdrawn_usdt` — всего ВЫВЕДЕНО USDT = только фактически ВЫПЛАЧЕННОЕ
    (`state='paid'`, с комиссией; internal-переводы входят). Заявка `requested` («в
    обработке») НЕ считается выводом — держит hold в `available_usdt`, в «выведено»
    попадает лишь после выплаты.
  Фронт (ЛК) — плитки `p-earned-rub`/`p-withdrawn`; USDT-суммы в сводке/превью выводятся
  2 знаками БЕЗ округления (срез, `_trunc2`), кнопка «Макс» = всё доступное, ввод
  >доступного — красная рамка + блок кнопки заявки. После создания заявки — БЕЗ
  alert-модалки: форма чистится, модалка обновляется и открывается вкладка «Выводы»
  (заявка видна как «в обработке»).
- **Комиссия вывода в ЛК двоилась (сен-2026, боевой баг).** `partner_withdrawals.amount_usdt`
  хранит **НЕТТО** (на руки — так пишет `create_withdrawal`, так читает `_SQL_AVAILABLE`:
  списание = `amount_usdt + commission_usdt`). `withdrawal_item` ошибочно трактовал его как
  gross и вычитал комиссию ЕЩЁ раз → в «Выводах» показывалось 0.9316 вместо 1.4316 (админка
  читала как netto и была права). Фикс: `net_usdt = amount_usdt`, `gross_usdt = net +
  commission` (тест=бой `test_withdrawal_item_no_double_commission_regression`). Плюс
  `business_settings.get_float` терпит русскую запятую («0,5»→0.5), чтобы значение из
  админки не падало в дефолт.
- **Поиск юзеров в админке — по ПРЕФИКСУ, расширенные поля (сен-2026).** `_build_filtered`
  (`stores/users_store.py`) ищет по началу строки (`search_prefix`, экранирует LIKE-
  спецсимволы, тест=бой) по: `user_id`, `tg_id`, `username`, `user_short` (short id),
  `email`, `login`, телефон И **id устройства** (`EXISTS` по `devices`: короткий
  `device_short` (CHAR(4), напр. «87A0», как в карточке) И полный UUID `devices.id`).
  Раньше был `%contains%` только по user_id/username/phone/email/login.
- **Удаление устройства — без временнóго гейта.** Прежний 24ч-запрет
  (`DEVICE_DELETE_MIN_AGE_HOURS` / `DeviceDeleteTooSoon`) снят: pro-rata-списание
  при добавлении само по себе анти-абуз (создание стоит денег за остаток дня, при
  удалении они сгорают), а жёсткая блокировка противоречила бы предупреждению.
  Кабинет (`deleteCurrentDevice`) и бот (`cb_dev_del_confirm`) перед удалением
  показывают предупреждение: устройство оплачено до конца суток, удаление сейчас
  не вернёт средства за сегодня, ненужное устройство лучше снять с автопродления
  (доживёт оплаченный день и отключится в следующее списание).

### Display name (REG-040)
`COALESCE(email, login, username, '#user_short')` — приоритет email. Раньше старое TG-имя «залипало» после смены.

### Реферальная система v2 (REG-043..048)
- **Режим через `PROMO_MODE`** (см. Roadmap → закрытые эпики). Проверка `config.PROMO_MODE` в `bot.welcome_bonus_amount()`, `device_service.add_device`, `users_store.apply_topup_referral_rewards`.
- **Контракт `invited_by`** (REG-046 → обновлён окт-2026): раньше ставился РОВНО ОДИН раз при INSERT новой строки (бот `_register_new_tg_user` только при `is_new`; email — только INSERT-ветка, НИ reactivation, НИ pending-verify; Google — вообще НЕ писал). Это теряло атрибуцию для: Google-регистраций, юзеров открывших бота ДО перехода по ссылке, реактивации, и партнёров сверх cap. **Теперь write-when-NULL через единый `users_store.attribute_referral`:** бот (`_register_new_tg_user` + existing-user ветка `cmd_start` → сообщение `ref_attributed_existing`), email (`api_auth_register` reactivation + pending-verify ветки), Google (`api_auth_google` + `GoogleAuth.ref` + JS `REF_TOKEN`). cap КРОМЕ партнёров (`referral_cap_applies`), self-guard, без перезатирания. Промо-код-путь (`promo_store`, тоже `IS NULL`) сохранён как отдельный способ задать реферера. Тесты — `test_invite_referral.py`.
- **display_name для UI/пушей** (REG-047/048): `users_store.get_referral_display_name(conn, user_id)` — `full_name` (имя, НЕ @username) / `joh***@gmail.com` / `my_***` / `""`. НИКОГДА user_id/@username/телефон; email/login маскируются. `format_referral_phrase(name, action)` — «Реферал {name} {action}» или «Ваш реферал {action}».
- **Общий helper пополнений** (REG-045): `users_store.apply_topup_referral_rewards(conn, ref_uid, amount, payment_ref)` — единая точка CPA/RevShare/activation для Platega webhook И admin-topup. Caller обязан держать `lock_two_users` + tx + INSERT в payments.
- **Реф-ссылка** (REG-046): `{CABINET_BASE_URL}/?ref={user_short}` (сайт как universal funnel). Landing с `?ref=` ставит deeplink в кнопку «Войти через Telegram» — `t.me/{BOT}?start=ref_<short>`.

### Антифрод регистрации по email (REG-049)
- **Канонизация**: `email_normalize.get_canonical_email(email)` читает `email_rules.json` (default + `domain_aliases` + `domain_rules`), возвращает `johndoe@gmail.com` для `John.Doe+spam@gmail.com` / `john@googlemail.com`. `users.canonical_email` UNIQUE — дубль не проходит.
- **Blacklist доменов**: `domain_blacklist.is_blocked_domain(conn, domain)` → сначала таблица `blacklisted_domains`, потом pip-пакет `disposable-email-domains`. Регистрация на заблокированный домен → «Пожалуйста, используйте основную почту. Временные ящики запрещены».
- **Правила канонизации** редактируются через админку → Файлы → `email_rules.json`. `restart=True` — правила кэшируются в RAM, применяются после рестарта sihaweb/sihabot/sihaadmin.
- **Аналитика**: `/admin/api/email_domains_stats?limit=N` + UI-блок «Топ доменов среди юзеров» на вкладке «Антифрод».

## Файлы которые трогаются регулярно

| Файл | Что в нём |
|---|---|
| `config.py` | Все переменные из `.env`. `_env`/`_env_int`/`_env_float`/`_env_bool`/`_secret`. **Никогда** не хардкодим — всё через env. REG-043: `PROMO_MODE`, `BONUS_SUBSCRIBE_PROMO`, `CPA_FIRST_*`, `REFERRAL_REVSHARE_PERCENT` (+ legacy fallback). |
| `.env.example` | Шаблон с комментариями. Обновляется в ТОМ ЖЕ коммите, что и `config.py`. |
| `migrate.py` | SCHEMA для fresh installs + ALTER для prod. Идемпотентно (`IF NOT EXISTS`, `DO $$ ... IF EXISTS ...`). `python migrate.py` идём при старте sihaadmin. |
| `users_store.py` | Helpers по users / identity_history / merge. Sequence через `allocate_user_id` = `nextval(...)`. `derive_user_short` = Knuth scramble. `remember_identity` / `identity_received_bonus` / `mark_identity_bonused`. REG-043: `grant_referral_cpa_bonus`, `mark_referral_activated`, `bump_referral_revshare`, `apply_topup_referral_rewards`. REG-047/048: `get_referral_display_name`, `format_referral_phrase`, `_mask_email`, `_mask_login`. |
| `bot.py` | aiogram 3 handlers. `_drop_bot_updates` middleware. `ensure_user_ex(conn, tg_id, username) → (uid, is_new)` (REG-046) + wrapper `ensure_user`. `act_bonus_subscribe` / `callback_check_sub_bonus` с try/except (REG-026) и 2-уровневым antifraud (REG-042). `welcome_bonus_amount()` (REG-043 PROMO). `cmd_menu`. |
| `bot_content.py` | Тексты (`DEFAULT_MESSAGES`) и кнопки (`DEFAULT_BUTTONS`) — fallback если БД пустая. Кнопки наполняют `bot_buttons` через миграции. |
| `web.py` | FastAPI приложение. `/api/auth/*` (register/verify/login/change_password/link_email_request/link_email_confirm/unlink_tg/logout/logout_all). `/cabinet`, `/sub/{device_id}`. `landing()` парсит `?ref=` + бросает в `bot_link` deeplink и в форму register. REG-049: `api_auth_register` проверяет domain_blacklist + canonical_email дубль. |
| `admin_panel.py` | Админ-панель. `_DISPLAY_NAME_SQL` (REG-040 приоритет email). API `/admin/api/*`. REG-045: `/api/user/topup` (admin-пополнение с рефералкой). REG-049: `/api/blacklisted_domains` CRUD + `/api/email_domains_stats` + вкладка «Антифрод». |
| `notifications.py` | Единый `notify_user(category="transactional"|"promo")`. TG (`_send_telegram_with_retry` — ретрай транзиентных ошибок) → email fallback. `notify_personal` — колокольчик+TG/email одним вызовом (balance, `notify_devices_paused`). `_mark_tg_failure` для health check. REG-043/047: `notify_ref_registered/activated/cpa/revshare` с kwarg `display_name`. |
| `notify_balance.py` | Cron-скрипт. asyncio.gather + Semaphore(10) — параллельная отправка. Запускается из `sihanotify-balance.service`. |
| `xray_api.py`, `xray_retry.py` | 3x-ui клиент + retry-mesh через `xray_pending_ops`. |
| `device_service.py` | Add/delete/update_key/change_plan/rename для устройств. REG-043: `add_device` внутри tx решает CPA first_device (PROMO=True) или activation-mark (PROMO=False). |
| `payments.py` | Platega клиент + `apply_payment_status()`. REG-045: делегирует рефералку в `users_store.apply_topup_referral_rewards`. |
| `email_normalize.py` | **REG-049**: `get_canonical_email(email)`, `extract_domain(email)`. lazy-cache правил из `email_rules.json`. `reload_rules()` — для тестов. |
| `domain_blacklist.py` | **REG-049**: `is_blocked_domain(conn, domain)`, `list_blacklisted_domains`, `add/remove_blacklisted_domain`. Двойной blacklist (наша таблица + pip-пакет). |
| `email_rules.json` | **REG-049**: правила канонизации (default + `domain_aliases` + per-domain). Редактируется через админку → Файлы. Требует restart. |
| `config_files.py` | Whitelist редактируемых через админку файлов. `.env`, `routing.json`, `email_rules.json`. |
| `auth.py`, `mail.py`, `captcha.py` | Email-регистрация, отправка писем, math+Turnstile капча. |
| `scripts/compact_user_ids.py` | **Уже выполнен!** Двухпроходная переиндексация user_id на 1..N через отрицательные temp + Knuth user_short + xray re-register через `xray_pending_ops`. |
| `scripts/hard_delete_user.py` | CLI: `python scripts/hard_delete_user.py <user_id>`. CASCADE стирает всё. |
| `scripts/backfill_canonical_email.py` | **REG-049**: заполняет `users.canonical_email` для существующих юзеров + детекция дублей. Запускается один раз, после — админ вручную `ALTER TABLE ... ADD CONSTRAINT UNIQUE`. |
| `scripts/seed_blacklisted_domains.sql` | **REG-049**: seed популярных temp-mail доменов для `blacklisted_domains`. Идемпотентно через `ON CONFLICT DO NOTHING`. |
| `scripts/test_referral_v2_setup.sql` | **REG-043**: подготовка состояния для тестов TEST-7b.2..12 (обнуление флагов, ref-linking, notification_log cleanup). |

## Правила разработки (СТРОГО)

1. **Никакого хардкода** значений в коде. Все суммы/проценты/таймауты/переключатели — в `.env` через `config.py` (быстрые настройки) или в БД через админку (часто меняемые/per-user данные). При добавлении новой переменной в `config.py` — в том же коммите обновить `.env.example`.

2. **Никаких лишних файлов**: документация (README, MD-doc) не плодим, только если юзер явно просит. Текущие документы: `HANDOFF.md` (этот файл), `TESTING.md` (план тестов + REG-001..REG-042 регрессии).

3. **Никаких emoji в коде**. Только в текстах для юзера (если он сам использует / просит).

4. **Никаких комментариев-простыней**. Один короткий комментарий «зачем», только если непонятно из имени. Никаких docstring-обозримых. `# REG-NNN: краткое объяснение` — норма для антифрод-нюансов.

5. **Миграции БД** — только идемпотентные ALTER'ы. `IF NOT EXISTS`, `DO $$ IF EXISTS ... $$`. Никаких DROP без явного разрешения. Сначала прочитать `migrate.py` перед добавлением колонки — есть ли уже похожая.

6. **Git workflow**:
   - Каждая задача = отдельная ветка `claude/<short-name>`.
   - Юзер мержит сам в main через squash + `-X theirs`.
   - Commit-сообщения в формате `тип(scope): REG-NNN краткое описание` (тип = fix/feat/docs/chore/refactor).
   - **Никогда не пушить в main напрямую**.
   - `git push -u origin <branch>` после каждого commit'а.

7. **После каждого `git push`** — давать юзеру готовый блок команд: `git pull --ff-only origin <branch>` + `sudo systemctl restart sihaweb sihabot sihaadmin` (+ ручные SQL миграции если нужны).

8. **Antifraud-defense in depth**: новый функционал затрагивающий бонусы/identity — обязательно через 2 уровня (БД-флаг + identity_history), идемпотентность через `remember_identity` (она UPSERT-like).

9. **ACID для multi-table операций** (merge, hard_delete): `async with conn.transaction()`. Перенос данных drop → keep ДО DELETE drop. Освобождение UNIQUE-полей у drop ДО UPDATE keep (REG-021).

10. **Production-safety**: при работе с prod БД (Мухаммад на VDSina) — всегда предупреждать что сделать `pg_dump backup` ДО миграционных скриптов.

11. **`invited_by` — write-once-at-INSERT (REG-046)**: любая новая точка регистрации (Google OAuth, SSO, импорт юзеров, магическая ссылка) СТАВИТ `invited_by` ТОЛЬКО при INSERT новой строки в users. Reactivation, pending-verify, merge — НЕ ставят. Использовать `ensure_user_ex → (uid, is_new)` или аналог с `RETURNING (xmax = 0)`.

12. **`canonical_email` — обязателен при любом INSERT в users с email (REG-049)**: считать через `email_normalize.get_canonical_email(email)` и класть в колонку. Пре-проверять дубль через `SELECT WHERE canonical_email = ...`, ловить UNIQUE violation в `try/except` (constraint уже в проде). Иначе антифрод обходится через альтернативный flow.

13. **`domain_blacklist.is_blocked_domain` в каждом канале регистрации (REG-049)**: перед тем как тратить slot rate-limit'а или отправлять email-код. Возвращаем «Пожалуйста, используйте основную почту. Временные ящики запрещены» (унифицированный текст).

14. **`get_referral_display_name` — единственный способ показать реферала третьему лицу (REG-047/048)**: НИКОГДА не подставлять `user_id`/сырой email/сырой login в текст видимый инвайтеру или в `transactions.description`. Собирать текст через `format_referral_phrase(display_name, action)`.

15. **Общий `apply_topup_referral_rewards` при любом confirmed-пополнении (REG-045)**: не дублировать логику CPA/RevShare в новых endpoint'ах. Caller обязан: (a) быть внутри `conn.transaction()`, (b) держать `lock_two_users(uid, inviter_id)` если есть inviter, (c) сделать INSERT в payments (или эквивалент cumulative) ДО вызова helper'а, (d) отправить `notify_ref_*` уведомления ПОСЛЕ commit'а с `display_name` из `ref_result`.

## Известные особенности окружения

- VDSina-Moscow **блокирует исходящие 25/465/587** — SMTP не работает. Используется Resend через HTTPS:443.
- Webhook Platega: `https://sihavpn.site/api/platega/webhook` (старый alias `/api/payment/webhook/platega` тоже работает).
- PgBouncer transaction mode → `statement_cache_size=0` в asyncpg.
- DB-юзер приложения: `siha_user` (config.DB_USER). Миграции запускаются под `postgres` (SUPERUSER), GRANT'ы для siha_user — через `DO $$ IF EXISTS pg_roles ...$$` блоки.
- 3x-ui панели на отдельных VPS, email клиента = `{user_short}_{device_short}` (7+1+4 hex). После REG-030/031/032 — биекция от user_id.

## Roadmap

### ✅ Эпики A–G (закрыты)
- A: Публичные документы.
- B: Раздельный баланс.
- C: Тарифы per-device.
- D: Бот меню/FSM/inline-кнопки.
- E: Платежи Platega + рефералка 3% (только инвайт через ?ref=...).
- F: Email-регистрация + Cloudflare Turnstile + cookie-сессии.
- G: Учёт трафика (snapshots, traffic_collector cron).

### Платёжный провайдер Platega
- Референс интеграции: **`docs/integrations/platega-api.md`** (auth,
  эндпоинты, статусы, callback-семантика, рекуррентные СБП-подписки).
- **Реконсайлер pending (реализовано, event-triggered).** arq-джоба
  `reconcile_pending_payments` — запускается ПО СОБЫТИЮ при создании платежа
  (web/bot → `core.arq_client.enqueue_payment_reconcile()`), НЕ cron.
  Singleton через Redis-лок; в цикле опрашивает `GET /transaction/{id}` по
  pending в окне и применяет статусы тем же `apply_payment_status`, что и
  webhook; живёт пока есть pending / до дедлайна, потом умирает. Закрывает
  best-effort потерю callback'а Platega. Флаги `PAYMENT_RECONCILE_*`
  (`core/config.py`), чистая логика в `stores/payment_reconcile.py`
  (тест `test_payment_reconcile.py`). Ручной добор — кнопка
  «Синхронизировать pending» (`sync_all_pending`). См.
  `docs/integrations/platega-api.md`.
- **«Платёжный сервис временно недоступен» = СЕТЕВАЯ ошибка до Platega (ноя-2026).** Юзер видит
  эту фразу ТОЛЬКО когда `create_payment` словил `httpx.HTTPError` (не соединились / DNS / TLS /
  таймаут 20 с); ответ Platega с ошибкой даёт другие тексты («HTTP N» / «отклонила запрос (auth)»).
  Раньше в лог шёл `str(e)` — у таймаутов httpx он ПУСТОЙ. Теперь чистая
  `payments.classify_network_error` (тест=бой, `tests/test_payment_network_errors.py`) → вид +
  сторона (`ours`: dns/tls/proxy/no_route — настройки мастера; `theirs_or_route`: connect_timeout/
  timeout/refused/dropped — Platega или сеть до неё) + подсказка; `create_payment` пишет это в
  «Журнал ошибок» админки (`source=platega`, best-effort, оплату не роняет) и в лог с типом и
  временем ожидания. `get_transaction` (зовёт реконсайлер) — только лог, без журнала (не спамим).
  Проверка «не мы ли»: curl к `PLATEGA_BASE_URL/v2/transaction/process` без ключей с мастера —
  быстрый 401/400 = сеть и Platega живы; сверить тем же curl с другой РФ-сети (origin/домашний).
- **Алерт владельцу «клиенты не могут пополнить» (ноя-2026, `stores/payment_alerts.py`).** Боевой кейс:
  Platega (за DDoS-Guard) перестала принимать соединения, клиенты видели «временно недоступен», а
  владелец узнал случайно. Теперь ЛЮБОЙ сбой `create_payment` (сеть / 401 / 5xx / 4xx / битый ответ /
  нет ключей) → `PaymentError` с `kind/side/hint/detail` (`classify_network_error` +
  `classify_http_failure`, тест=бой) → журнал ошибок + ФОНОВЫЙ алерт в админ-форум (`notify_admin_alert`,
  топик `ALERTS_TOPIC_PAYMENTS` → `ALERTS_TOPIC_CRIT` → General): первая неудача — сразу, повторы — не
  чаще `PAYMENT_FAIL_ALERT_THROTTLE_MIN` (hot, 15) со счётчиком попыток; первая успешная оплата → «✅
  пополнение снова работает» (длительность + сорвавшиеся попытки). Состояние в Redis (`payalert:platega:*`,
  общее web+bot, TTL 3 сут), без Redis — троттл в памяти. Гейт `PAYMENT_FAIL_ALERT_ENABLED` (hot, True).
  Тесты — `tests/test_payment_alerts.py`.
- **Неактивированная подписка: напоминания 1/3/7 дней + авто-удаление на 9-й (ноя-2026).**
  Боевое наблюдение: 11 подписок (8 — «Приветственный бонус») созданы 25–46 дней назад и
  ни разу не запрашивали конфиг (`activated_at IS NULL`, телеметрия пуста) — человек не
  дошёл до установки приложения. Денег не берём (биллинг пропускает pending), но и клиент
  не получил услугу, а запись висит включённой на всех нодах. Новый
  `workers/notify_pending_activation.py` (таймер `sihanotify-pending`, 11:25): нудж в бот с
  кнопками «Активировать» (`dev:qr:` → штатный выбор приложения) и «Написать в поддержку»,
  без TG — письмо со ссылкой в ЛК; на 9-й день `device_service.delete_device`. Чистые
  `activation.parse_nudge_days`/`pending_age_days`/`pending_action`/`pending_ref_key` +
  `notifications.pending_activation_keyboard` (тест=бой `tests/test_pending_activation.py`).
  Гейты: `NOTIFY_PENDING_ACTIVATION_ENABLED` (hot, деф. False = dry-run),
  `PENDING_ACTIVATION_DELETE_ENABLED` (**business_settings**, деф. False — по решению
  владельца тумблер в админке, а не в .env; предохранитель вместо рестарта —
  `PENDING_ACTIVATION_DELETE_MAX_PER_RUN` деф. 20 удалений за суточный прогон),
  `PENDING_ACTIVATION_NUDGE_DAYS` («1,3,7»), `PENDING_ACTIVATION_DELETE_DAYS` (9). Тексты — bot_messages
  `pending_activate_tg`/`pending_activate_subj` (правятся в админке).
- **Часовые напоминания бота v2 + «в подписке есть свободные места» (дек-2026).** Таймер
  `sihanotify-pending` переведён на **каждый час в :25**, воркер делает ДВА прохода:
  1. *Неактивированная подписка.* Для `BOT_V2_USERS` — ЧАСОВАЯ дорожка 2/12/24 ч
     (`PENDING_ACTIVATION_NUDGE_HOURS`, hot): человек ставит приложение в тот же вечер, а
     не «через день». Под сообщением добавлена кнопка «📖 Инструкция по подключению»
     (`cmd:instruction` → мастер бота v2). Все остальные — ДНЕВНАЯ 1/3/7 как была, но
     только в час `PENDING_ACTIVATION_DAILY_HOUR` (hot, 11) → прежние 11:25 байт-в-байт;
     удаление на 9-й день тоже в этот час, поэтому потолок
     `PENDING_ACTIVATION_DELETE_MAX_PER_RUN` остаётся СУТОЧНЫМ. Дорожки дедупятся
     отдельно: ref_key часовой несёт суффикс `h` (`activation.pending_ref_key(stage,
     short, "h")`). Окна — чистая `activation.hour_stage` (самое позднее достигнутое +
     grace 24 ч: после последнего окна дорожка закрывается, иначе почасовой прогон
     дёргал бы дедуп по всем старым pending). Текст — `pending_activate_hours_tg`/
     `_subj`, возраст словами — `activation.age_phrase` («2 часа»/«сутки»/«2 дня»).
  2. *Свободные места в подписке на НЕСКОЛЬКИХ* (`_free_slots_pass`, ТОЛЬКО бот v2).
     Подписка на N человек оплачена целиком, а подключён один → через 24/36/72 ч после
     активации (`FREE_SLOTS_NUDGE_HOURS`, hot) напоминаем, что места можно отдать близким
     (вторую подписку покупать не нужно). Решение «слать ли» — чистая
     `hwid_connections.notify_free_slots(cap, used)` (`cap>1` и `1<=used<cap`; `used==0` —
     это сценарий «не активирована», дубль не шлём), cap — `cap_for(None, user_count)`,
     занятые слоты — ОДНИМ запросом на пачку (`hwid_connections.used_slots_map`),
     дедуп — `hwid_connections.slots_ref_key` («slots-24h-ABC», не пересекается с
     «pending-…»), текст — `free_slots_tg`/`free_slots_subj` (bot_messages), кнопки —
     `notifications.free_slots_keyboard` («Открыть подписку» + «Инструкция»). SQL —
     с окном по `activated_at` (последнее окно + grace), чтобы почасовой прогон не
     перебирал таблицу на 100к. Гейт `NOTIFY_FREE_SLOTS_ENABLED` (hot, деф. False =
     dry-run). Отдельного юнита/таймера НЕ заводили — прогон уже почасовой.
  ⚠️ Деплой: обновить `sihanotify-pending.timer` (`OnCalendar=*-*-* *:25:00`) +
  `systemctl daemon-reload`. Тесты — `tests/test_pending_activation.py`.
- **Reconcile сверяет enable/disable, не только присутствие (ноя-2026).** Корень «100+
  активных клиентов на ноде при меньшем числе подписок» и обратного «подписка активна, а VPN
  не работает»: не долетевший `disable`/`enable` никто не чинил. `_fetch_panel_state`
  (один запрос) + чистые `panel_state_from_inbounds`/`desired_enabled` → enqueue в
  существующий `xray_retry`; stats `to_enable`/`to_disable`; гейт `RECONCILE_ENABLE_SYNC`
  (деф. True). Неизвестное состояние панели и отсутствующие колонки → не трогаем.
- **Ночной рестарт x-ui на нодах (ноя-2026).** Крон `nightly_node_restart` 03:40 →
  `node_orchestrator.restart_nodes_nightly`: глагол `restart-xui` ГРУППАМИ (размер под
  окно `NODE_NIGHTLY_RESTART_WINDOW_MIN`=60 мин, пауза между группами
  `NODE_NIGHTLY_RESTART_GAP_SEC`=60), только x-ui (не reboot), `took_s` по каждой ноде.
  На время прогона (−`LEAD_SEC`=60 / +`TAIL_SEC`=300) включается окно обслуживания
  `sub_cache.set_maintenance`: /sub отдаёт last-good и не ходит к перезапускающимся
  панелям; новый клиент (cache-miss) собирается как обычно. Гейт
  `NODE_NIGHTLY_RESTART_ENABLED` (деф. False). Тест — `test_nightly_node_restart.py`.
- **Очередь повторов: протухший enable/disable отбрасываем (ноя-2026).** Операция могла
  пролежать днями (dead-letter + «Revive») — старый `disable` выключил бы оплаченную
  подписку. `xray_retry.toggle_is_stale` + сверка с БД перед выполнением.
- **`email already in use` при неясном `clients/get` (ноя-2026).** `dup_email_recheck` →
  перечитываем сущность и идём обычным attach/detach вместо отказа (нода больше не
  выпадает из подписки). Destructive `clients/del` остался только для «get точно сказал
  нет».
- **Reconcile показывает СПИСОК клиентов чужого формата (ноя-2026).** Счётчик
  «пропущено 32» ни о чём не говорил: теперь `unknown_samples` (сервер + email + тип:
  хвост миграции `(old)` / служебный мост / lifeline / тестовый / ручной) идут в лог и в
  сводку кнопки Reconcile. Чистая `xray_reconcile.unknown_kind`.
- **Диагностика таймаутов получения ссылок (ноя-2026).** «Проверить серверы» показывает
  время ответа панели и ПУТЬ (`xray_api.panel_path_label`, тест=бой): «через 443» или
  «прямой порт N» с подсказкой. Корень боевых таймаутов — прямой панель-порт из РФ режет
  ТСПУ (как IP платёжки); лечение — panel-over-443 («proxy панели 443 (все)» +
  `PANEL_PROXY_ENABLED`), механизм уже был. Тест — `test_panel_path_label.py`.
- **Алерт о тихой деградации панели 3x-ui (ноя-2026, `stores/node_alerts.py`).** Панель
  отвечает `Obtain (record not found)` на существующих клиентов → /sub молча отдаёт подписку
  без этой ноды. `xray_api._note_link_failure` (единая точка вместо трёх `log.warning`)
  фоном считает РАЗНЫЕ клиенты за `PANEL_DEGRADED_WINDOW_MIN` и при `PANEL_DEGRADED_MIN_CLIENTS`
  шлёт алерт в админ-форум (`ALERTS_TOPIC_NODES`→`ALERTS_TOPIC_CRIT`) с троттлом
  `PANEL_DEGRADED_THROTTLE_MIN` на сервер; текст: нода, origin/exit, ошибка, число подписок,
  «systemctl restart x-ui». Гейт `PANEL_DEGRADED_ALERT_ENABLED` (деф. True). Тест —
  `test_node_alerts.py`.
- **Platega через прокси-ноду + пул прокси (ноя-2026).** ТСПУ режет IP Platega: с мастера TCP
  не встаёт ни до `app.platega.io` (DDoS-Guard 186.2.165.114), ни до `app.eu.platega.io`, а из
  США отвечают. Сделано: `PLATEGA_BASE_URL` → `_HOT_KEYS` (новый домен `api.payplatform.cc`
  без деплоя, Админка → Файлы); `create_payment` при сетевом сбое прямого пути СРАЗУ повторяет
  через прокси-ноду и помнит это `PAYMENT_PROXY_STICKY_MIN` минут (метка `payproxy:platega`),
  успех по прямому пути метку снимает; повтор только при «соединение не состоялось»
  (`should_retry_via_proxy`; ReadTimeout НЕ повторяем — был бы второй платёж). Прокси-ноду даёт
  **пул** `stores/proxy_pool.py`: кандидаты — активные не-origin ноды (`get_active_servers`),
  креды/порт из `PROXY_URL`, sticky в Redis, `mark_bad` на `PROXY_POOL_BAD_TTL_SEC`, живая
  проверка только при переключении. Потребители — `http_client.resolve_proxy/get_via_proxy_client`
  и оба бота (`bot/tg_session.py` + сторож `getMe`, подменяет сессию без рестарта).
  Гейты: `PROXY_POOL_ENABLED` (деф. False), `PAYMENT_PROXY_FALLBACK_ENABLED` (деф. True),
  `BOT_PROXY_WATCH_SEC` (120). Тесты — `test_proxy_pool.py`, `test_payment_proxy_fallback.py`.
- **metadata.userId (антифрод) — отправляем.** `create_payment` кладёт
  `metadata: {userId: <наш user_id>, userName}`. Не MerchantId. Подписки и
  H2H — **не используем** (только пополнение баланса по требованию).
- **Чарджбэки (реализовано, бан РУЧНОЙ через очередь).** CHARGEBACKED webhook
  на уже confirmed платёж → `stores/chargeback.apply_chargeback`: списывает
  сумму с `balance_main` (в минус), помечает платёж, создаёт **заявку** в
  `chargeback_reviews` (pending) и **шлёт алерт в Telegram-форум**
  (`ALERTS_CHAT_ID` + топик `ALERTS_TOPIC_CHARGEBACK`) с подсказкой
  `fraud_suspected` (итог `(main+bonus) < -CHARGEBACK_FRAUD_THRESHOLD_RUB`,
  20₽). **Клиенту тоже шлём** уведомление о возврате (`notifications.notify_refund`,
  парное «Платёж получен»): возврат=списание=сумма платежа + новый баланс ЛК; ref_key
  `chargeback-<tx>` (повтор webhook'а не задвоит). Раньше клиент видел только пополнение,
  а возврат (банк / ручной refund в ЛК Platega — оба приходят как CHARGEBACKED) проходил
  молча → «пополнил, деньги пропали без объяснения» (сен-2026, `tests/test_notify_refund.py`).
  **Бан не автоматический** — админка → вкладка «Платежи» →
  «Чарджбэки — заявки на бан»: кнопки **«Подтвердить бан»**
  (`chargeback.decide_review confirm` → `ban_user`: `is_chargeback_banned` +
  все `devices.hwid` → `hwid_blacklist`) / **«Отмена»** (`dismiss`), юзера
  искать не нужно. `/sub` блокирует заход с blacklisted-hwid или забаненного
  юзера (`_hwid_block_response`, `CHARGEBACK_ENFORCE_ENABLED`); при хите с
  hwid из ЧС — алерт в топик `ALERTS_TOPIC_ANTIFRAUD` (дедуп 1/сутки). Снять
  бан — карточка юзера → «снять бан» (`chargeback_unban`). БД:
  `users.is_chargeback_banned/chargeback_banned_at`, таблицы `hwid_blacklist`,
  `chargeback_reviews`. **Требует `sudo systemctl start sihamigrate`.**
  **Алерты идут в тот же форум, что Grafana/Alertmanager** (переиспользуем
  `ALERTS_CHAT_ID` + BOT_TOKEN); задать `ALERTS_TOPIC_CHARGEBACK/ANTIFRAUD`
  (thread_id новых топиков). Эндпоинты `chargeback_ban`/`unban`,
  `chargeback_reviews`/`chargeback_review/decide`. Тест `test_chargeback.py`.
- **UX:** bot-сообщение о платеже показывает срок жизни ссылки Platega
  (`expiresIn`, ~15 мин).

### ✅ P.2 — Уведомления о балансе (закрыто)
- `notify_balance.py` cron 11:00 МСК, пороги 7/3/1/0.
- **Только юзерам с устройствами** (`HAVING COUNT(d.id) > 0` в `_SQL` + чистый
  гард `_eligible_for_balance_notify(n_devices)`). Был баг: у юзера БЕЗ
  устройств `LEFT JOIN devices` давал NULL-ряд, `COALESCE(price,
  PRICE_PER_DEVICE=3.33)` → фантомный `daily_cost` → `days=0` → ложная
  «Подписка остановлена» новому юзеру без единого устройства. Теперь такие
  юзеры идут в bonus-reminder (день 1/4/11) / nudge (14-дн), а не в стоп-пуш.
  Тест `tests/test_notify_nudges.py::test_eligible_for_balance_notify`.
- **Device-less nudge-роутинг** (`stores/notifications.py`): `nudge_has_balance`
  несёт inline-кнопку «➕ Добавить устройство» (`dev:add`), `nudge_no_balance` —
  «нужно от MIN(price)₽» + inline «Пополнить» (`_topup_inline_kb`) + реф-питч
  (пополни ИЛИ позови друга). `notify_nudges` передаёт `min_price`.
- **Кнопки у «Нужен баланс минимум …»** при добавлении устройства в боте:
  `device_service.InsufficientBalanceError(required, balance)` (подкласс
  `DeviceError`) → `bot.cb_add_plan` показывает сообщение с inline
  «💳 Пополнить баланс» (`bal:topup`) + «🏠 Главное меню» (`_HOME_BTN`).
- **Bonus-reminder** (день 1/4/11 юзерам без бонуса) шлёт по-настоящему только
  при `NOTIFY_BONUS_REMINDER_ENABLED=true` (дефолт False = dry-run) — иначе
  device-less юзер без бонуса после фикса выше не получит приглашение за бонусом.
- **Убраны вставки `sihavpn.site` из ТЕЛА TG-уведомлений** (balance 7/3/1/0,
  devices_paused, nudge_*, auto_*, payment_received, ref_cpa/revshare): в
  уведомлениях есть inline-кнопки + меню-кнопки «Сайт»/«Личный кабинет», ссылка
  в тексте была бесполезна. **Email-тела URL сохраняют** (там кнопок нет).
  Хардкод-тексты правлены в `stores/notifications.py`; админ-редактируемые
  `nudge_*_tg` — в `bot_content.py` + one-shot миграция `_seed_bot_content`
  (сброс на новый дефолт только если в БД ещё старый текст со ссылкой; правки
  админа не трогаются).
- TG → email fallback (`ENABLE_PROMO_EMAILS` rubilnik).
- `notification_log` дедупликация.
- Цвета баланса в ЛК (5 порогов).
- Чек о пополнении.
- **Inline-кнопки «пополнить» в TG-уведомлениях о балансе.** `notify_balance_low`
  прикладывает 2 inline-кнопки (`_topup_inline_kb`): «💳 Пополнить на N₽»
  (N = `config.NOTIFY_QUICK_TOPUP_AMOUNT`, дефолт 100) и «✏️ Другая сумма».
  Обе дёргают тот же bot-callback `bal:topupset:{N|custom}`, что и пресеты в
  меню баланса (`bot.cb_balance_topup_set`) — отдельного обработчика нет,
  «на 100₽» сразу создаёт Platega-платёж. Клавиатура протянута через
  `notify_user(tg_reply_markup=...)` → `_send_telegram(reply_markup=...)`
  (сырой dict в формате Bot API, без aiogram-объектов).

**⚠️ Ложный `is_inactive` от флейка прокси (диагностика).** TG-уведомления
шлёт `notify_user` с гейтом `if tg_id and not is_inactive` — при
`users.is_inactive=TRUE` TG **молча пропускается** (fallback на email, а без
email → `notification_log.error='no available channel'`). До фикса `013a40c`
транзиентный `ConnectTimeout`/`ReadTimeout` прокси считался обычным failure
и после 3 таких `bump_broadcast_failure` ставил `is_inactive=TRUE` живому
юзеру. Фикс (`_is_network_error` в `notifications.py`) сетевые ошибки больше
не бампает, но **уже помеченных юзеров сбрасывает только вручную**:
- юзер напишет `/start` боту (bot.py сам ставит `is_inactive=FALSE`), либо
- массово: `UPDATE users SET is_inactive=FALSE, broadcast_failures=0 WHERE
  is_inactive=TRUE AND user_id IN (SELECT DISTINCT user_id FROM
  notification_log WHERE error ILIKE '%no available channel%' OR error ILIKE
  '%Timeout%' OR error ILIKE '%ProxyError%');`
- диагностика по юзеру: `SELECT is_inactive, broadcast_failures FROM users
  WHERE user_id=N;` + `SELECT kind,channel,ok,error,sent_at FROM
  notification_log WHERE user_id=N ORDER BY sent_at DESC LIMIT 10;`

**✅ Единый персональный нотиф + ретрай TG (сент 2026).** Прод-баг: `balance_stopped`
у TG-only юзера (без email) **терялся**, когда egress-прокси моргал `ConnectTimeout` —
`notify_user` делал ОДИН POST, ошибка → fallback на email → email пуст →
`notification_log.error='no available channel'`, а колокольчик (отдельный DB-канал)
всё равно рисовался → симптом «в ЛК есть, в TG нет». Фикс:
- **`_send_telegram_with_retry`** (флаги `NOTIFY_TG_RETRY_ATTEMPTS=3` /
  `NOTIFY_TG_RETRY_BACKOFF_MS=800`) — ретрай ТОЛЬКО транзиентных (`_is_network_error`)
  ошибок перед fallback; фатальные (blocked/chat-not-found) и HTTP-отказы не долбим.
  Вшит в `notify_user` → покрывает ВСЕ уведомления (balance/nudge/ref/deletion/payment).
- **`notify_personal(kind, ref_key, title, body, tg_text, email_*)`** — единый вход:
  колокольчик (`notifications_store.create_personal`, best-effort, не зависит от TG) +
  TG/email (`notify_user`, с ретраем) одним вызовом. `notify_balance_low` переведён на
  него (свернул отдельный `notify_balance_low_inapp` в `workers/notify_balance.py`).
- **Пауза устройств теперь уведомляется.** Partial billing (`stores/billing.py`)
  раньше молчал — только транзакция «Устройство приостановлено» в Истории. Теперь на
  впервые приостановленные устройства (`newly_paused`) шлётся `notify_devices_paused`
  (kind=`devices_paused`, колокольчик+TG+email, дедуп по дате биллинга) — на переход
  в паузу, не ежедневно. `run_billing` группирует `newly_paused` по юзерам и шлёт вне
  billing-транзакции (fail-soft поштучно).
- Тесты: `tests/test_notify_retry.py` (ретрай транзиент/фатал/exhaust, `notify_personal`
  fallback+колокольчик, пуш при падении колокольчика, плюрали, роутинг balance).

### ✅ Меню-кнопка бота «🌐 Сайт» → личный ЛК (сент 2026)
Левая меню-кнопка у поля ввода — Telegram Web App, открывает личный ЛК юзера, а
не общий лендинг:
- `bot`: меню-кнопка → `MenuButtonWebApp(url={CABINET_BASE_URL}/tgapp)`
  (`_mini_app_url`) — прямой URL зарегистрированного Main App, тот же Mini App,
  что кнопка «Open». **История (сент 2026):** сначала переведена с персонального
  `/auth/from_bot/{entry_token}` на deep-link `t.me/<bot>?startapp` — оказалось,
  t.me-link из `MenuButtonWebApp` **не запускается** (мёртвый тап на Telegram
  Web/десктопе); поэтому итог — прямой `/tgapp` (Telegram дописывает initData,
  `/tgapp` авторизует → ЛК, inline, без диалога «Open this link?»: `/tgapp` теперь
  = зарегистрированный Main App). entry-token для кнопки не нужен (URL статичный),
  `_entry_token_get_or_create` удалён. Ставится **персонально на чат**
  (`_set_site_menu_button` на /start + `act_cabinet`) ПОВЕРХ глобального дефолта.
  **Глобальный дефолт (`_setup_bot_menu`) — `MenuButtonCommands`, не web-app:** на
  Telegram Desktop кнопка быстрых команд «⌘» показывается только при глоб.дефолте
  = Commands. Итог (как у конкурентов): слева «Сайт» (per-chat), справа ⌘ (глоб.
  Commands), снаружи «Open» (Main App) — вместе. Кратко был регресс (c2c1958
  сделал web-app глоб.дефолтом → ⌘ пропал у новых чатов), откатан. Команды — и
  через набор «/» (`set_my_commands`).
- **Десктоп-фикс.** Telegram Desktop открывает web-app в cross-site iframe:
  1. `core/security_headers.py` — CSP `frame-ancestors 'self'
     <TG_WEBAPP_FRAME_ANCESTORS>` вместо `'none'` + не шлём `X-Frame-Options:
     DENY` (иначе `ERR_BLOCKED_BY_RESPONSE`). Chromium-webview уважает
     frame-ancestors; защита от чужого фрейминга сохранена.
  2. `api/web.py` — session-cookie и CSRF-cookie `SameSite=None` на https
     (`_session_samesite()`): `Lax`/`Strict` не летят в cross-site iframe →
     юзер лендил на логин / POST-действия падали с CSRF. CSRF держит
     подписанный double-submit токен, не SameSite. На http (dev) — `lax`.
- Телефон работает и без этого (нативный webview = top-level). Если ПК всё
  ещё лендит — Chromium режет third-party cookies; добавить `Partitioned`
  (CHIPS) к Set-Cookie.

### ✅ Main Mini App «Open» → авторизованный ЛК (initData, сент 2026)
Кнопка «Open» **снаружи** (список чатов + профиль бота, как у Mosca) — это
Telegram **Main Mini App**: включается в BotFather (Bot Settings → Configure
Mini App → Enable + URL `{CABINET_BASE_URL}/tgapp`), URL статический (один для
всех). Чтобы «Open» открывал личный ЛК (а не лендинг), добавлена
Telegram-WebApp-авторизация по подписанному `initData`:
- `core/auth.validate_tg_webapp_init_data(init_data, bot_token, max_age_sec)` —
  чистая fail-soft функция: сверяет HMAC-подпись по **web-app**-схеме
  (`secret = HMAC("WebAppData", bot_token)`, затем `hash = HMAC(secret,
  data_check_string)` — НЕ `SHA256(token)` как у Login Widget) + свежесть
  `auth_date`. Возвращает dict (`_user` = разобранный JSON юзера) или None.
- `api/web.py`: `GET /tgapp` — HTML-лоадер (инлайн-JS без внешнего SDK: читает
  `tgWebAppData` из `location.hash`, POSTит на `/api/auth/tgwebapp`, редиректит
  на `/cabinet` при 200 иначе на `/`). `POST /api/auth/tgwebapp` (модель
  `TgWebAppAuth`) — валидирует initData, резолвит `tg_id → user_id`
  (`WHERE tg_id=$1 AND is_deleted=FALSE`), ставит сессию через
  `_set_session_cookie` (тот же `SameSite=None`+Secure, что «Сайт»). Не
  зарегистрирован → 404, лоадер уводит на лендинг. Эндпоинт в
  `_CSRF_EXEMPT_PREFIXES` (pre-auth).
- **SECURITY (утечка чужого ЛК, фикс сент 2026).** Mini App авторитетен по
  initData, поэтому **чистим сессионную куку** и на `GET /tgapp` (до обмена), и
  на ЛЮБОЙ неудаче `/api/auth/tgwebapp` (401/404) — через `_clear_session_cookie`
  с теми же `SameSite=None`+Secure (иначе в third-party iframe браузер отвергает
  Set-Cookie удаления). Без этого на Telegram Web (общие куки браузера) удалённый/
  неизвестный юзер, открыв «Open», уходил на `/`, а `landing()` по УЦЕЛЕВШЕЙ чужой
  куке редиректил в `/cabinet` → показывался ЧУЖОЙ ЛК. Регресс —
  `tests/test_tgwebapp_session_clear.py`.
- Работает в iframe ПК благодаря уже сделанным frame-ancestors + `SameSite=None`
  (см. блок «Сайт» выше). И «Open», и левая «Сайт» ведут на один и тот же
  `/tgapp` (initData-авторизация); отличие только в размещении кнопки (снаружи
  vs у поля ввода).
- Флаг `core/config.TG_WEBAPP_INITDATA_TTL_SEC=86400` (окно свежести auth_date).
  Тесты: `tests/test_tg_webapp.py` (валид/подделка/чужой-бот/протухший/нет-hash/
  пустой-токен/user-опционален) + `tests/test_tgwebapp_session_clear.py` (очистка
  куки на загрузке и на провале initData).
- **Оплата из ЛК внутри Telegram Web (ПК) — открываем во внешнем браузере.**
  На десктопном Telegram Web Mini App = iframe; страница `pay.platega.io` отдаёт
  `X-Frame-Options`/`frame-ancestors` и НЕ грузится в iframe
  (`ERR_BLOCKED_BY_RESPONSE`) — их заголовки мы менять не можем. Поэтому
  `createTopup` зовёт `openPaymentUrl(url)` (`api/web.py`): если `window.self
  !== window.top` (мы в iframe = внутри Telegram Web, т.к. фреймят только
  `TG_WEBAPP_FRAME_ANCESTORS`), шлём родителю `postMessage`
  `{eventType:'web_app_open_link', eventData:{url}}` (origin из `document.referrer`,
  фолбэк `web.telegram.org`) — Telegram открывает оплату во ВНЕШНЕМ браузере, как
  `Telegram.WebApp.openLink`. Вне iframe (нативное приложение / обычный браузер)
  — прежняя навигация `window.location`. Подстраховка `showManualPayFallback` —
  видимая кнопка «Открыть страницу оплаты» (`window.open`, жест юзера) на случай,
  если авто-открытие не сработало. Без SDK/CSP/сервера. На телефоне и в браузере
  оплата работала и раньше (webview не iframe), поведение не менялось.

### ✅ Онбординг проще: /start сразу создаёт ЛК (сент 2026)
Клиенты жаловались на лишние клики. Убран экран выбора «🆕 Создать / 🔗 Привязать»
(`_start_choice_kb` + callbacks `start_create`/`start_attach_info` удалены):
`cmd_start` теперь всегда идёт в `_register_new_tg_user` → ЛК создаётся сразу.
Привязка существующего email-кабинета — без изменений: deep-link
`start=link_<token>` из ЛК (`_try_link_email_account`), скрытая `/attach <token>`
(`cmd_attach`, нет в `_base_commands`, копируется из ЛК-модалки), слияние 2 ЛК
через `users_store.attach_tg_via_token` (balance-правила). Плюс после welcome
шлётся одно не-inline сообщение-подсказка `🌐 Сайт — кабинет · ⌘ меню` с `menu_kb`
— закрепляет нижнюю панель и активирует ⌘ (Telegram прячет reply-клавиатуру
после inline-сообщений).

### ✅ Анти-абуз и архитектурная гигиена (REG-001..REG-042, закрыто)
- REG-009..REG-018: ускорение cron, единое меню, ACID merge, привязка email из ЛК.
- REG-019..REG-024: 7-дневное окно для смены email/TG + identity_history.
- REG-025..REG-031: unified user_id (sequence) + компактификация (compact_user_ids.py).
- REG-032: Knuth multiplicative для user_short (защита от enumeration).
- REG-033..REG-034: устойчивость compact-скрипта (column check, auto-create sequence).
- REG-035: attach без email-collision.
- REG-036..REG-038: антифрод bonus (потом сужено до 2-уровневой по каналу в REG-042).
- REG-039: пустой drop без «Аккаунты объединены».
- REG-040..REG-042: display_name приоритет email, логи привязок, разделение TG/email бонусов.

### ✅ Реферальная система v2 + эшелонированный антифрод (REG-043..REG-049, закрыто)

**REG-043** — Реферальная система v2:
- Два режима через `PROMO_MODE`. `True` = агрессивный маркетинг (welcome 100₽, CPA `CPA_FIRST_DEVICE_BONUS_RUB` за первое устройство, RevShare выключен). `False` = стандарт (welcome 25₽, activation-notify + CPA `CPA_FIRST_TOPUP_BONUS_RUB` за первое пополнение ≥ threshold, RevShare `REFERRAL_REVSHARE_PERCENT` 3% с каждого пополнения).
- Уведомления инвайтеру через `notifications.notify_ref_registered/activated/cpa/revshare` (category=`promo`, TG → email fallback). Дедуп через `notification_log`.
- Антифрод per-event на стороне реферала: 4 новые колонки `users.referral_first_device_bonus_given`, `referral_first_topup_bonus_given` (rename из legacy `referral_bonus_given`), `referral_activated_notified`, `referral_revshare_total`. Все под `db.lock_user(referral_id)`.
- `?ref=<user_short>` в email-flow + auto-open модалки регистрации на landing.
- QA-фикс: «Аккаунт восстановлен» в `transactions` при reactivation через бот/веб.

**REG-044** — Sequence хардкод `10^13` в `migrate.py` возвращал `users_user_id_seq` на 10^13 после `compact_user_ids.py`. Убран хардкод, `START WITH 1 MINVALUE 1` + `ALTER SEQUENCE MINVALUE 1` + `setval(GREATEST(MAX, 0), 1)`.

**REG-045** — Общий helper `users_store.apply_topup_referral_rewards(conn, referral_user_id, amount, payment_ref)` — единая точка для CPA first_topup + activation + RevShare. Используется в `payments.apply_payment_status` (Platega webhook) и в `admin_panel /api/user/topup` (ручное admin-пополнение). Новый endpoint + UI-блок «🟢 Пополнить (с рефералкой)» в balance modal — рядом с existing «Сохранить корректировку (SET)» без рефералки.

**Admin-корректировка баланса (окт-2026).** `users_store._set_balance_column` (SET-корректировка
через `/admin/api/user/balance`, кнопка «Сохранить корректировку») теперь: (1) пишет запись в
историю ТОЛЬКО по РЕАЛЬНО изменённому балансу — раньше фронт слал оба баланса и по нетронутому
приходила +0.00₽ запись; (2) принимает свои `title`/`comment` админа (поля в balance-modal; пусто
→ дефолт «Изменение … баланса (админ)» + «было X₽ → стало Y₽»). Решение — чистая
`users_store.balance_change_record(old,new,label,default_note,title,comment,record_kind)` → None при
delta==0 (тест=бой, `tests/test_balance_change_record.py`). Применение (напр. возврат ошибочного
списания): балансы задаёшь как обычно + свой заголовок/комментарий. **Вкладка истории — тумблер
`record_kind`** (поле «Запись в истории ЛК» в модалке): `action` (деф.) → «Действия» (как обычная
админ-правка); `transaction` → по знаку `income`/`expense` → «Транзакции» (плюс — ещё и
«Пополнения»). ⚠️ Меняется ТОЛЬКО категория истории: баланс ставится напрямую, рефералка/CPA НЕ
триггерятся (CPA-кумулятив читает `payments`, не `transactions`; `/api/user/topup` для реального
пополнения с CPA — отдельно). Возврат удобно помечать `transaction` → виден во вкладке «Транзакции».

**REG-046** — `invited_by` ставится СТРОГО при INSERT новой строки в users. `ensure_user_ex(conn, tg_id, username) → (user_id, is_new)` через PG-трюк `RETURNING (xmax = 0) AS truly_inserted`. Existing юзер по `?start=ref_XYZ` рефералом не становится. Email-flow: убран UPDATE invited_by в ветках reactivation и pending-verify. `REFERRAL_URL_TEMPLATE` теперь ведёт на сайт (`{CABINET_BASE_URL}/?ref={user_short}`); landing с `?ref=` пробрасывает deeplink в кнопку «Войти через Telegram».

**REG-047** — В `transactions.description` и в пушах инвайтеру больше не показывается внутренний `user_id`. `users_store.get_referral_display_name(conn, user_id)` резолвит `full_name` (имя, не @username) / email / login / `""`. `users_store.format_referral_phrase(display, action)` — «Реферал {name} {action}» либо «Ваш реферал {action}».

**REG-048** — Маскировка PII: email → `joh***@gmail.com`, login → `my_***`. Один helper `get_referral_display_name` — единый источник истины. `_mask_email`, `_mask_login` — модульные private.

**Приватность рефералки (утечка @username устранена)** — `get_referral_display_name` БОЛЬШЕ НЕ отдаёт `@username`: это прямая ссылка в личный чат реферала (деанонимизация + спам). Теперь приоритет `users.full_name` → email(маск.) → login(маск.) → `""`. Новая колонка `users.full_name VARCHAR(255)` (отображаемое имя TG first+last / Google name), заполняется в `ensure_user_ex`(бот `/start`, хелпер `_tg_full_name`) и `create_or_get_google_user`. Существующие юзеры без `full_name` → в пушах «Ваш реферал …» (безопасный дефолт, без имени) до следующего `/start`. Партнёрская история (`partner_store.partner_history`) тоже перешла на `full_name` (маскируется `mask_identity`, source больше не `username`). `mask_name`/`mask_email` показывают первую+последнюю букву (`M••••d`).

**REG-049** — Эшелонированный антифрод регистрации по email (3 уровня):
1. **Умная канонизация** через `email_rules.json` (default + `domain_aliases` + per-domain rules) → `email_normalize.get_canonical_email`. Колонка `users.canonical_email` **UNIQUE** (constraint добавлен вручную после `scripts/backfill_canonical_email.py`).
2. **Двойной blacklist доменов**: таблица `blacklisted_domains(domain PK, added_at, reason)` управляется через админку + pip-пакет `disposable-email-domains` (community ~3000 temp-mail провайдеров), lazy-load.
3. **Аналитика** — `GET /admin/api/email_domains_stats?limit=N` + UI-блок на вкладке «Антифрод» с кнопкой «В чёрный».
- `web.py api_auth_register`: проверка домена → проверка `canonical_email` дубля → try/except на UNIQUE violation.

**QA-подтверждение** (Мухаммад прошёл полный test-cycle):
- REG-040: имя в админке пересчитывается корректно (email > username).
- REG-041: привязки/отвязки TG/email чётко в «Истории» юзера.
- REG-042: апгрейд бонуса (5₽ email + 25₽ за чистый TG) работает.
- REG-043..048: рефералка v2 работает в обоих режимах, дедупликация, антифрод, PII-маскировка.
- REG-049: канонизация gmail-dots/plus и aliases yandex/googlemail блокирует дубликаты; disposable-email-domains блокирует mailinator/tempmail; аналитика доменов рендерится в админке.

### 🔜 Отложенные:

#### Динамические бонусы (заплан. эпик H)
- Таблица `bonuses(id, code, title, description, amount, action_type, is_active, sort_order)`.
- `user_bonuses(user_id, bonus_id, given_at)` — кто что получил (заменит scattered флаги `bonus_given`/`email_bonus_given` единым подходом).
- Админка → вкладка «Бонусы» — CRUD.
- В боте «🎁 Бонусы» — список ещё не полученных активных.
- Старые `BONUS_SUBSCRIBE` / `BONUS_EMAIL_REGISTRATION` → seed-записи.

#### Бонус по возрасту TG-аккаунта
- Возраст из `tg_id` (меньшее число = старее аккаунт). После того как Мухаммад даст пороги.

#### Трафик в VPN-приложении
- В `/sub/{device_id}` header `subscription-userinfo` (Happ/V2Box показывают).

## Roadmap Part 1 (админка C.0–C.5) + Part 2 (П.1–П.14) — закрыто

Полная детализация по каждому эпику — в `ROADMAP.md`. Здесь — операционная выжимка того, что появилось в проде поверх REG-001..049.

**Part 1 — админ-панель** (`admin_panel.py`, единый `DASHBOARD_HTML`):
- **C.0** — левый фиксированный sidebar (5 секций: Дашборд / Клиенты / Инфраструктура / Система / Логи), классы `.navbtn` / `.active` (border-l-green), mobile hamburger+backdrop, independent sticky scroll. Audit JSON pretty-print.
- **C.1** — создание ЭК (`users.login`), `tariff_access(user_id, plan_id, kind allow/deny)`, email-вместо-имени (REG-040).
- **C.2** — трафик в «Пользователях», MV `user_traffic_total`, `devices_history` + триггер AFTER DELETE.
- **C.3** — вкладка «События» (topup/refund/registration/device_add/device_del) + CSV-экспорт.
- **C.4** — Dashboard: KPI-карточки + Chart.js-графики (30 дней) + топ-5 юзеров.
- **C.5** — миграции (login, tariff_access, devices_history, MV, FK CASCADE).

**Part 2 — 8 пунктов:**
- **П.1** UX логина (Enter-навигация, auto-submit кода). **П.2** авто-уведомления баланса (cron `notify_balance`, пороги 7/3/1/0). **П.3** placeholder имени устройства.
- **П.4** i18n: `site_content` + `site_content_store.t()` + админ-вкладка «Контент сайта» (backfill хардкода постепенный). `_detect_lang`: `?lang=` → cookie `siha_lang` → Accept-Language → ru.
- **П.6** in-app уведомления в ЛК (ad/info/personal) + Web Push + публичные ads-баннеры. Store `notifications_store.py`; колокольчик+badge в ЛК, вкладка «Уведомления» в админке (секция «Система»). Кросс-функция с П.2 (personal-уведомление после TG/email пуша, `notify_balance_low_inapp`). Баннер вынесен в non-format константу `_ADS_BANNER_JS`, `_DOC_PAGE_BASE` требует `{ads_script}` → все публичные страницы идут через `_doc_page(title, body)`.
  - **Doc-страницы (`/terms`, `/privacy`) и разметка кнопок бота.** `bot_messages` для `terms_of_service`/`privacy_policy` хранят `[[Текст|cmd:NAME]]`/`[[…|url:…]]` для inline-кнопок бота. На сайте кнопок нет → `_doc_html` вырезает маркер (`_strip_bot_buttons`, `tests/test_doc_html_buttons.py`). Раньше маркер протекал сырым текстом внизу страниц (баг сен-2026).
  - **Почта поддержки в webview.** `mailto:` в Telegram-webview (Android) ловит `ERR_UNKNOWN_URL_SCHEME`, а надёжно открыть compose с нашим адресом из webview нельзя. Решение: адрес НЕ ссылка (`<span>`, `user-select:all`), по тапу `copySupportEmail()` копирует его в буфер + тост «Почта скопирована ✓» (никакой навигации/схем). `_SUPPORT_EMAIL_JS` подключён в `_doc_page` (все публичные) и в кабинете.
- **П.9** цвета refund-запросов (red/green/yellow risk) + expandable история транзакций.
- **П.10 v3** traffic collector: `xray_api.get_all_clients_bulk` через `/panel/api/clients/list`, single-HTTP→resolve-JOIN→bulk-COPY pipeline, cron `collect_traffic` каждые 2 часа. psutil-метрики хоста на Dashboard.
- **П.11** hard Bearer-auth 3x-ui (`Authorization: Bearer <crypto.decrypt(api_token)>`, НЕТ `/login`, НЕТ cookies) + авто-suspend (`bulkDisable`/`bulkEnable` при stop/resume подписки, клиент остаётся в панели с прежним UUID).
- **П.12 v2** anti-share: kick (не бан) с IP-alibi + grace period (`ANTI_SHARE_REQUIRED_CONFIRMATIONS=2`), нативный `limitIp=DEFAULT_DEVICE_IP_LIMIT`, cron `enforce_anti_share` каждые 3 мин. `_PENDING` state в памяти воркера (30-мин TTL).
- **П.13** промокоды: ACID `promo_store.activate` (`pg_advisory_xact_lock(user_id)` + cooldown 6h + atomic UPDATE...RETURNING), bot `/promo`, ЛК-инпут, админ-вкладка, cron `cleanup_promocodes` 03:20.
- **П.14** Smart Routing (пулы) + приватные тарифы: `server_store.resolve_servers_for_plan` (direct `plan_servers` + per-pool least-loaded по трафику 24h), `users_store.get_plans_for_user` (3 слоя: allow-list → `is_private=FALSE OR EXISTS(user_allowed_plans)` → минус deny-list). Проброс `servers_filter` в `device_service.add_device` → `xray_api.add_client_to_all_servers`.
  - **Беклог 8.1 (сделано):** backward-compat fallback «пустые биндинги → все active-серверы» **удалён**. Пустой резолв → `DeviceError("Тариф не имеет привязанных серверов — обратитесь к администратору.")` ДО вызова xray. Критично: `add_client_to_all_servers` использует `if servers_filter:` — пустой set/None ушёл бы в ветку «без фильтра = все серверы», поэтому guard в `add_device` обязателен.

**Ключевые новые файлы:** `site_content_store.py` (П.4), `promo_store.py` (П.13), `notifications_store.py` (П.6), `server_store.py` (П.14 pools + `resolve_servers_for_plan`), `traffic_collector.py` (П.10), `xray_anti_share.py` (П.12), `device_service.py` (add/delete/update — использует `resolve_servers_for_plan`).

## Инфраструктура (Ubuntu Server + systemd encrypted credentials)

**Продакшн — Ubuntu Server** (не Debian/macOS): команды `systemctl`/`apt`, юниты в `/etc/systemd/system/`. venv в `/opt/vpn_billing/backend/venv` (owner `siha`).

**Секреты — systemd encrypted credentials, НЕ plain `.env`:**
- Шифрованные секреты лежат в `/etc/credstore.encrypted/{BOT_TOKEN,DB_PASS,ADMIN_SECRET,ADMIN_PASSWORD_HASH,...}` (`systemd-creds encrypt`, ключ хоста).
- Каждый юнит имеет drop-in `/etc/systemd/system/<svc>.service.d/credentials.conf` с `LoadCredentialEncrypted=NAME:/etc/credstore.encrypted/NAME` → systemd расшифровывает в tmpfs `/run/credentials/<svc>/` (read-only, доступно только этому процессу).
- `config.py` читает секрет по приоритету: (a) `/run/credentials/.../NAME` через `$CREDENTIALS_DIRECTORY`, (b) env `$NAME`, (c) `.env` (dev). Ни одного → падает с «не задана».

**Правила (CRITICAL):**
- НИКОГДА `chmod 644 .env && export SECRET=...` для запуска скрипта — утечка секретов (ps / /proc / dumps).
- Миграция — systemd one-shot: `sudo systemctl start sihamigrate.service` (`Type=oneshot`, синхронно прогонит `migrate.py` и завершится — сервис «не остаётся работать», это норма). Нужен новый секрет/ENV миграции → дополнить drop-in в `/etc/systemd/system/sihamigrate.service.d/`, НЕ обходить юнит снаружи.
- НИКОГДА `sudo -u postgres` для миграции — таблицы создадутся с owner=postgres, последующий ALTER упадёт (REG-009).
- Постоянные миграции — идемпотентные стейтменты в `migrate.py` + `sudo systemctl start sihamigrate`.
- Новый секрет: `echo -n "val" | sudo systemd-creds encrypt --name=NEW - /etc/credstore.encrypted/NEW`, добавить `LoadCredentialEncrypted=` во ВСЕ drop-ins сервисов которые его читают, рестартнуть их.
- Python-зависимости: `/opt/vpn_billing/backend/venv/bin/pip install -r requirements.txt` + рестарт сервисов. НЕ `pip install` без пути к venv (PEP 668 externally-managed на Ubuntu 24.04+), НЕ `--break-system-packages`, НЕ системный `pip`. Сейчас всё работает от root — dedicated user `siha` в ОС ещё не заведён (см. CLAUDE.md → «Сервисы проекта»); после появления `siha` префикс `sudo -u siha` вернётся.

## Cron schedule (`arq_worker.WorkerSettings`)

| Задача | Расписание |
|---|---|
| `refresh_user_topup_stats` | `minute=5` |
| `drain_sub_ip_queue` | `second={0,30}`, run_at_startup |
| `retry_xray_ops` | `second={0,30}`, run_at_startup |
| `reconcile_xray_state` | `hour={0,6,12,18}`, `minute=17` |
| `enforce_anti_share` | `minute={2,5,…,59}`, `second={15}` |
| `collect_traffic` | `hour={0,2,4,…,22}`, `minute={0}`, `second={45}`, run_at_startup (каждые 2 ч) |
| `cleanup_promocodes` | `hour={3}`, `minute={20}` |
| `nightly_rebalance` | `hour={4}`, `minute={15}` — **но по умолчанию no-op** (`SMART_ROUTING_NIGHTLY_ENABLED=false`) |

### Smart Routing: ребаланс ручной, нагрузка за 24ч (сент 2026)
Ночной авто-ребаланс **выключен** по умолчанию (`SMART_ROUTING_NIGHTLY_ENABLED=
false`): раньше он каждую ночь пере-резолвил и мягко перекидывал всю базу — при
добавлении сервера это неделями мигрировало юзеров на него. Теперь:
- **Устройства переезжают только on-demand** — `add_device` и `update_device_key`
  («обновить ключ») садятся на наименее загруженный сервер пула
  (`resolve_servers_for_plan`) и пишут `assigned_server_ids`.
- **`/sub` («Обновить подписку» в приложении) НЕ ребалансит — отдаёт закреплённые
  `assigned_server_ids`** (фикс, окт 2026). Был баг: обе ветки `/sub` (JSON и
  plain) звали `resolve_servers_for_plan` на КАЖДЫЙ рефреш → добавление нового
  (пустого, load=0) сервера перекидывало на него всех, кто нажал «Обновить
  подписку», хотя `assigned_server_ids` не менялся (в БД 1,3 — по факту 2,4).
  Теперь `get_subscription` берёт серверы из `_sub_servers_filter(device)` →
  `_sub_filter_decision` (чистая, `tests/test_sub_filter_decision.py`): есть тариф
  + `assigned` → отдаём его; тариф без закрепления (легаси) → backfill один раз
  (`resolve` + `UPDATE assigned_server_ids`); без тарифа → все серверы. Ремонт
  рассинхрона после деплоя — reconcile из админки (`POST /admin/api/xray/retry/
  reconcile`, источник правды `assigned_server_ids`: ADD на закреплённые /
  REMOVE с чужих).
- **`/sub` подхватывает УДАЛЕНИЕ сервера из тарифа — по членству, не is_active**
  (уточнение, окт 2026). Проблема Plan #9: `assigned` отдавался буквально → нода,
  убранная из тарифа, но всё ещё активная (обслуживает другие тарифы), «висела».
  Теперь `binding = assigned ∩ plan_member_servers(plan)` (членство = plan_servers
  ∪ пулы, **БЕЗ** `is_active`); убранный из тарифа сервер отсекается + фиксируется
  в `assigned` (`changed=True` → force-refresh ссылок → кэш обновляется за ≤60с,
  а не за 1ч; GC снимает клиента). **Критерий — членство, не доступность:** это
  сохраняет graceful degradation — временно ВЫКЛЮЧЕННЫЙ/недоступный ЧЛЕН тарифа
  НЕ отсекается из `assigned` (он в `member` → в `binding`), лишь фильтруется на
  рендере (`get_active_servers`); когда сервер поднимается — снова в выдаче на
  след. `/sub`. Отсекать по `is_active` нельзя — выключенный член потерялся бы из
  `assigned` навсегда (на /sub не ребалансим). fail-soft: сбой резолва членства
  или тариф без биндингов → отдаём `assigned` как есть. Все `assigned` убрали из
  тарифа (но у тарифа есть другие) → re-backfill. Изменения инбаунда (host,
  порт-хоппинг, интервал) подхватываются отдельным механизмом —
  `inbound_overrides_store.invalidate_subscription_caches` (`links_updated_at=NULL`
  + флаш кэша) из admin-правки; этот код его не трогает.
- **Пропагатор конфигурации тарифа/пула в `assigned` — авто-ресинк** (окт 2026).
  По дизайну 8.3.3 `/sub` отдаёт `assigned` и НЕ пере-резолвит; `assigned`
  обновляет ребаланс. Ночной ребаланс выключен, а сохранение биндингов тарифа
  ничего не делало → изменения состава тарифа не доходили (убрал ноду — «висит»,
  добавил — не появляется, reconcile не видит ADD). **Фикс:** arq-job
  `workers/arq_worker.resync_plan_assignments(plan_id)` enqueue'ится при
  сохранении тарифа (`/api/plans/save`, только если биндинги реально изменились),
  пула (`/api/pool` upsert, `DELETE /api/pool/{id}`), сервера (`/api/server/save`
  при смене пулов, `/api/server/delete`) — хелперы `server_store.plans_using_pool`
  / `plans_using_server` находят затронутые тарифы. Резолв — **липкий**
  (`server_store.sticky_resolution`, чистая, `tests/test_sticky_resolution.py`):
  прямые `plan_servers` отдаются всем; выбранный сервер ПУЛА сохраняется, пока он
  член пула (existing НЕ двигаем по нагрузке — иначе вернулся бы баг переброса);
  least_loaded из пула — только если член пропал / устройство осиротело.
  `plan_routing_data` тянет direct+pools ОДИН раз на план, `sticky_resolution`
  крутится per-device; ресинк зовёт `rebalance_device(resolved_ids=sticky)`
  (add на новые + pull-based defer-remove убранных + пишет assigned/key_string +
  инвалидирует sub_cache). Идёт НЕЗАВИСИМО от `SMART_ROUTING_NIGHTLY_ENABLED`
  (это пропагация конфигурации, не load-ребаланс). Ручной прогон по всем тарифам —
  `POST /admin/api/resync/run` + кнопка «Пере-синк назначений». Toggle сервера
  (is_active) НЕ ресинкаем — это доступность (self-healing из membership-prune).
- **Ручной ребаланс** из админки (вкладка Серверы → «🔄 Ребаланс сейчас») →
  `POST /admin/api/rebalance/run` → enqueue `nightly_rebalance(manual=True)`
  (мягко, через гистерезис; до `NIGHTLY_REBALANCE_BATCH`=500 за клик).
- **Метрика нагрузки унифицирована на 24ч** (`SMART_ROUTING_LOAD_WINDOW_HOURS=24`,
  tunable): `resolve_servers_for_plan`, `apply_hysteresis_filter` и сортировка
  `/sub` (`server_load_map`, бывший 30-дневный `monthly_load_map`). Раньше `/sub`
  сортировал по 30д → новый сервер месяц был «самым свободным» и на него лило
  всех; 24ч разгружает его за сутки.
- **Порядок выдачи `/sub` («наименее нагруженный закреплённый — первым») —
  раз в сутки** (окт 2026). `_resolve_servers` берёт карту нагрузки из
  `server_load_map_cached` (Redis-кэш `sub_cache.get/set_cached_load_map`, TTL
  `SUB_LOAD_ORDER_TTL_SEC`=86400): раньше `server_load_map` считался на КАЖДЫЙ
  /sub-miss (GROUP BY по `device_traffic_snapshots`) — на 100к юзерах дорого;
  теперь один GROUP BY в сутки глобально, порядок стабилен сутки. НАЗНАЧЕНИЕ
  серверов (`resolve_servers_for_plan`/ребаланс) кэш НЕ трогает — там свежая
  нагрузка (назначение редкое и точность важна).
- Тесты: `tests/test_server_store_async.py` (окно из конфига + дефолты),
  `tests/test_admin_servers_pools.py::test_server_load_map`.
- **Таймауты обновления подписки — пер-серверный потолок + кэш `get_active_servers`
  (окт-2026).** Корень «клиент часто ловит таймаут при обновлении подписки»: на
  КАЖДЫЙ cache-miss `/sub` JSON-ветка пере-синкает панели (`get_client_links_grouped`
  → по ноде ~3–4 ПОСЛЕДОВАТЕЛЬНЫХ HTTP: `_fetch_inbounds` → `_v32_get` → `_v32_update_flow`
  → `_v32_get_links`, каждый с `HTTP_TIMEOUT=3s`). Ноды идут параллельно (`asyncio.gather`),
  но gather ждёт ВСЕ — одна зависшая панель (перегруз/пакетлосс) тянула весь ответ за
  клиентский тайм-аут приложения. Два фикса:
  (1) **Пер-серверный бюджет** `SUB_SERVER_FETCH_BUDGET_SEC` (hot, деф. 8с): чистая
  `xray_api._gather_server_links_capped` оборачивает каждую пер-серверную coroutine в
  `asyncio.wait_for` → нода за бюджетом ДРОПается из этой выдачи (её слот → None, трактуется
  как «нет ссылок»), fail-soft как недоступный член тарифа (вернётся на следующем рефреше,
  self-heal — та же модель, что «2 сервера, один упал → отдаём один»). Худший случай ответа
  ≈ бюджет, а не сумма по нодам. 0/отриц. = выключить потолок. Применён в ОБОИХ билдерах
  (`get_client_links_grouped` JSON + `get_client_links_from_all_servers` plain). Тест —
  `tests/test_sub_fetch_budget.py`.
  (2) **Кэш `server_store.get_active_servers`** (процесс-локальный, TTL 10с): зовётся 3–5×
  на cache-miss (grouped + каждый пул + plain + сортировка), без кэша каждый раз полный
  `SELECT * FROM servers` + Fernet-decrypt всех строк. TTL-инвалидация + явный
  `reset_active_servers_cache()` из админки (server save/toggle/delete). Доп. staleness
  ничтожна (ответ /sub и так кэшируется ~300с). Фолбэк на `.env` НЕ кэшируется.
  Паллиатив — владелец поднимал TTL в business_settings, НО ключ был `SUB_CACHE_TTL_SEC`
  (ЗАГЛАВНЫМИ), а код читал строчными `sub_cache_ttl_sec` → значение молча игнорилось, прод
  крутился на дефолте (60с). Регистр исправлен ноя-2026 (читаем `SUB_CACHE_TTL_SEC`), деф. 3600.
  **Рекомендованный следующий шаг (НЕ сделано, обсудить):** JSON-ветка пере-синкает панели
  на каждый miss, тогда как PLAIN гейтит по `need_refresh`/`links_updated_at` (раз в
  `SUB_REFRESH_SECONDS`=1ч). Симметрия для JSON = кэшировать СЫРЫЕ пер-серверные `groups`
  (НЕ финальное тело — оно зависит от флагов/routing/kind и должно освежаться по 300с TTL)
  на горизонт `SUB_REFRESH_SECONDS`, гейтить панель-синк тем же `need_refresh`+`sub_changed`,
  и расширить инвалидацию (`invalidate_device`/`invalidate_all_response_cache`/
  `invalidate_subscription_caches`) на новый ключ. Снимет панель-штормы почти полностью,
  но требует аккуратной инвалидации и НЕ кладёт расшифрованные токены в Redis → отдельной
  осознанной задачей (риск stale-config на горячем пути).

## Текущий беклог

- ✅ **8.3** — Smart Routing Phase 2: GC старых серверов + ночной rebalance + traceability + ручной триггер. **Сделано.**
  - **Хранение**: `devices.assigned_server_ids INTEGER[]` + `devices.last_rebalanced_at TIMESTAMP`. Источник правды «где клиент сейчас живёт». NULL = устройство создано до 8.3 → при первом rebalance backfill'ится опросом панелей (`_current_hosting_server_ids`).
  - **Задача 1 (GC)**: `device_service.rebalance_device()` считает diff `resolve_servers_for_plan(plan_id)` vs `assigned_server_ids`, добавляет клиента на `added` через `add_client_to_all_servers(servers_filter=added)`, удаляет с `removed` через `remove_client_by_email(servers_filter=removed)`. Обновляет `key_string`, `assigned_server_ids`, `last_rebalanced_at`. Инвалидирует sub_cache. `add_device`/`update_device_key` теперь тоже записывают `assigned_server_ids` — не только `rebalance_device`.
  - **Задача 2 (ночной cron)**: `arq_worker.nightly_rebalance` @ 04:15. Дёшёвый short-circuit: если `resolve == assigned` — только touch `last_rebalanced_at`, панели не трогаем. Ограничен `NIGHTLY_REBALANCE_BATCH` (default 500) устройств за прогон; `ORDER BY last_rebalanced_at NULLS FIRST` → сначала те кого не трогали. Пустой резолв тарифа → skip с WARN, `last_rebalanced_at` тоже обновляется чтобы не долбить каждую ночь; админ поймёт по метрике `nightly_rebalance` result=partial + счётчику `skipped`.
  - **Задача 3 (traceability)**: `resolve_servers_for_plan` теперь пишет INFO: `[SmartRouting] Пул 'NL': Server A (load: 12.3GB), Server B (load: 450.1MB) -> Выбран Server B`. Метрика load = `SUM(delta_up_bytes + delta_down_bytes)` за 24h (было `COUNT(*) снимков` — proxy без реального веса). Плюс лог направления: `plan_id=X direct plan_servers=[...]` + `plan_id=X резолв → [...]`.
  - **Задача 4 (ручной триггер)**: `POST /admin/api/devices/{device_id}/rebalance` — actor=`admin`. Возвращает `{before, after, added, removed, skipped, strategy, reason}`. UI: в карточке пользователя рядом с каждым устройством кнопка «rebalance» (фиолетовый chip) → модалка. alert показывает diff. `audit_log.log_action("device.rebalance", target=device=..., details=...)`.
  - **8.3.1 — Manual Override для стресс-тестов ядра**: endpoint принимает опциональные `force_add_servers: list[int]` и `force_remove_servers: list[int]` в JSON body. Если хотя бы один задан — `resolve_servers_for_plan` **игнорируется**, `rebalance_device` считает `new_set = (assigned | force_add) - force_remove`. Работает даже при `plan_id=NULL`, заблокированном тарифе, пустом резолве и пустом итоговом `new_set` (клиент удаляется отовсюду — тест: рвётся ли текущая UDP/TCP сессия). UI-модалка `rebalance-modal` с двумя текстовыми полями «1, 2, 3» → парсер `parseServerIdList` в JS. При заполнении хотя бы одного — доп. confirm с warning'ом. `strategy='manual'` в ответе и audit_log (плюс `force_add`/`force_remove` — что именно передал админ). Регрессия: rebalance_device не проверяет что server_id из force_* существует в БД — валидация только типов; несуществующие id молча отфильтруются в `get_active_servers`, но `assigned_server_ids` перезапишется полным `new_set` включая фантомы. Осознанное решение: инструмент для тестов, не для прода.
  - **8.3.3 — Pull-based GC (Zero-Downtime rebalance)**:
    - **Проблема:** стресс-тест 8.3.1 показал что синхронное `remove_client_by_email` со старых серверов при rebalance **мгновенно рвёт активную VPN-сессию клиента** — пакеты, которые ещё летят по UDP, не находят listener. Даже если новые серверы уже добавлены, промежуток между «убираем со старого» и «клиент подтянул новую подписку и переключился» = обрыв.
    - **Дизайн — двухсостоянийный конечный автомат:**
      ```
      devices.assigned_server_ids  — целевое состояние (что решил балансировщик)
      devices.synced_server_ids    — фактическое (что клиент подтянул в /sub)
      ```
      Rebalance правит только `assigned`; `/sub/{device_id}` — только `synced`. Удаление со старого сервера — «pull-based»: происходит когда клиент **физически** приходит за новой подпиской.
    - **rebalance_device diff (новая логика):**
      - `to_add = new_set - (assigned ∪ synced)` — только серверы где клиента ещё нет ни по факту, ни по бумаге.
      - `to_instant_remove = assigned - new_set - synced` — были только в бумаге (в assigned), клиент туда физически не пошёл (не в synced), в новом резолве нет → снимаем моментально, никакой сессии там не было. Покрывает ping-pong: назначили S2, клиент не подтянул, вернули на S1 → S2 снимаем сразу.
      - `to_defer_remove = synced - new_set` — клиент реально там, но балансировщик передумал. **НЕ ТРОГАЕМ**. Удалит `/sub` при следующем pull'е клиента.
      - `synced_server_ids` в rebalance_device **не меняется** (единственное исключение — `manual override` из 8.3.1: там instant remove ВСЕГО для стресс-теста).
    - **`/sub/{device_id}` (web.get_subscription):** после отдачи ссылок (ветка cache miss) считает `to_gc = synced - assigned`. Если непусто:
      1. `UPDATE devices SET synced_server_ids = assigned_server_ids WHERE id=...` (сразу, синхронно — важно чтобы parallel-запрос не запустил GC второй раз).
      2. `asyncio.create_task(_pull_gc_remove(...))` — fire-and-forget, response уходит клиенту без блокировки.
      3. Task держится в модульном set `_PULL_GC_TASKS` до завершения — иначе event loop может собрать его GC'ом до отработки `remove_client_by_email`.
      4. Упавшие серверы → `xray_pending_ops` (обычная retry-mesh).
    - **Инвариант:** «клиент никогда не теряет соединение при rebalance». В худшем случае — VPN-приложение не обновляется год, клиент год живёт на старом сервере. Это лучше чем 100% обрыв на _n_ секунд.
    - **add_device / update_device_key:** оба пишут `synced := assigned = target_ids`. Логика: клиент физически получает новую подписку в момент операции (INSERT devices → /sub от бота → клиент подключается; UUID rotate → /sub → клиент переподключается с новыми UUID но теми же серверами). Разрыв допустим — юзер сам запросил операцию.
    - **Migration:** `ALTER TABLE devices ADD COLUMN synced_server_ids INTEGER[]` + backfill `synced := assigned WHERE synced IS NULL AND assigned IS NOT NULL`. Для legacy-устройств (оба NULL) — при первом rebalance backfill через опрос панелей (`_current_hosting_server_ids`), synced инициализируется равным assigned.
    - **Manual override (8.3.1) сохраняет instant-remove:** админ явно попросил стресс-тест разрывов; pull-based обошёл бы его смысл. Признак — `strategy='manual'` → все `old_effective - new_set` идут в instant remove, `synced_server_ids` перезаписывается на `new_set`.
    - **RebalanceResult** теперь содержит `deferred_remove: list[int]` — что снимет /sub при следующем pull'е клиента. UI-alert админки можно расширить чтобы показывать это отдельно (не в этом коммите).
    - **Регрессия:** любой новый path, меняющий фактическое размещение клиента, должен решить сам — instant или pull-based:
      * Изменения где клиент физически СРАЗУ получит новую подписку (add_device, update_device_key, delete_device) — можно instant, synced обновляется вместе с assigned.
      * Всё остальное (rebalance, ночной cron, future auto-balance triggers) — обязано использовать pull-based diff.

  - **8.3.2 — Fix кнопки Rebalance + гистерезис + анти-ping-pong**:
    - **Fix кнопки** (задача 1): в 8.3 биндинг был `<button onclick='rebalanceDevice(${u.user_id}, ${JSON.stringify(d.id)}, ${JSON.stringify(shortDisplay)}, ${JSON.stringify(...)})' ...>` — сложная эскейп-конструкция с 4 аргументами через `JSON.stringify` в inline atribute'е. У части браузеров (в проде юзер зарепортил «кнопка мёртвая») атрибут вываливался в silent syntax error, и функция не вызывалась. Переписал на `<button data-rebalance-device="${esc(d.id)}" ...>` + делегированный обработчик `document.addEventListener('click', ...)` + глобальный кэш `window._detailDevicesCache[device_id] = {shortDisplay, assigned}`. `rebalanceDevice(deviceId)` теперь принимает один аргумент, всё остальное берёт из кэша. Регрессия: любое место, добавляющее кнопку с data-rebalance-device, должно писать в кэш через openUserDetail (или писать свой обработчик).
    - **Гистерезис + анти-ping-pong** (задача 2): в 8.3 ночной cron наивно применял `resolve_servers_for_plan` — если разница между двумя серверами пула была 5GB и юзер сам весил ≥5GB, ночь-1 переносила его на менее нагруженный, потом его трафик перевешивал разницу, ночь-2 возвращала обратно — флаппинг с рвущимися сессиями. Новая функция `server_store.apply_hysteresis_filter(conn, plan_id, proposed_new_ids, currently_assigned, device_id)` возвращает финальный набор с учётом ДВУХ порогов: (1) **гистерезис** — Δ Load между текущим и кандидатом пула должен быть ≥ `SMART_ROUTING_MIN_DIFF_BYTES` (default 10GB); (2) **ping-pong защита** — трафик самого device'а за `SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS` (default 7d) должен быть < ΔLoad / 2 (иначе он собой перевесит разницу и на следующую ночь захочется вернуть). Применяется ТОЛЬКО в actor='nightly'. Ручной admin-rebalance и manual override — без порогов (админ имеет право форсировать любое перемещение). Direct plan_servers (не пул) под фильтр не подпадают. INFO-лог на каждый заблокированный перенос с причиной. Метка `stats.hysteresis_blocked` в отчёте cron'а. Флаг `SMART_ROUTING_HYSTERESIS_ENABLED=False` в env — глобальное отключение (для сравнения поведения / отладки).
    - **Конфиги** (задача 3): `config.SMART_ROUTING_HYSTERESIS_ENABLED` (bool, default True), `SMART_ROUTING_MIN_DIFF_BYTES` (int bytes, default 10 * 1024³), `SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS` (int days, default 7). Все через `_env_bool`/`_env_int` — можно override'ить через systemd Environment= или .env. **Никаких магических чисел в коде.**
    - **Расширение `rebalance_device`**: новый параметр `resolved_ids: list[int] | None = None`. Если задан — resolve повторно не вызывается (иначе гистерезис бы откатывался обратно вторым вызовом). Используется в `arq_worker.nightly_rebalance` после `apply_hysteresis_filter`.
    - **Регрессия**: гистерезис — per-pool per-device, поэтому кэш resolve'ов остаётся на уровне plan_id, но hysteresis-фильтр вызывается для каждого device'а отдельно (у каждого свой assigned и свой трафик). Если в проде появится «hysteresis_blocked=N много раз подряд для одного pool'а» — стоит проверить SMART_ROUTING_MIN_DIFF_BYTES, возможно порог слишком высокий.
  - **Инварианты**: rebalance НЕ рвёт текущее VPN-соединение — только add/remove в панелях + пересборка key_string. Клиент увидит новый список ссылок при следующем pull подписки (SUB_REFRESH_SECONDS=1ч). Идемпотентен: повторный вызов на сразу-после-успеха → no-op. Fail-soft: упавшие серверы уходят в `xray_pending_ops`, догоняются retry-mesh'ом.
  - **Метрика**: `sihavpn_devices_rebalanced_total{actor=nightly|admin|api}`.
  - **Регрессия**: любое место которое меняет фактический набор серверов устройства (add/rebalance/rotate) обязано синхронно обновить `devices.assigned_server_ids`. Если этого не сделать, ночной cron будет пытаться довести до консистентности через xray-опрос → дорого и всегда мимо кэша.

- ✅ **8.1** — Smart Routing: убран backward-compat в `resolve_servers_for_plan` (пустые биндинги → `DeviceError`, а не тихая выдача всех серверов). **Сделано.**
- ✅ **8.2** — Port Hopping для Hysteria (per-inbound). **Сделано.**
  - Хранение: 2 колонки в `inbound_host_overrides` — `port_hop_range VARCHAR(32)` ('START-END') + `hop_interval INTEGER`. `inbound_overrides_store.set_port_hop` / `_port_hop_params`; `get_map()` кладёт `entry["port_hop"] = {mport, hop_interval}` (отдельно от `url_params`).
  - UI: во вкладке «Inbounds» у **hysteria-инбаундов** появляется строка «Port hopping» (диапазон портов + hop сек + Сохранить). Для vless/trojan не показывается.
  - Backend: `POST /admin/api/inbounds/port_hop` с валидацией (`_parse_port_hop`: формат START-END, порты 1-65535, start<end, interval>0; пустой диапазон → выключить).
  - Проброс в URI (**обновлено REG-056**): `xray_api` инжектит **URL-encoded JSON под ключом `fm`** — не плоские `mport`/`hop-interval`. См. REG-056 ниже про формат и причину смены.
  - **REG-050 (важное открытие)**: `/sub` использует ТРИ слоя кеша: (1) Redis `sub:resp:{device_id}` TTL 60s, (2) `devices.key_string` в Postgres — перегенерируется только когда `links_updated_at` старше `SUB_REFRESH_SECONDS=3600` (1 час), (3) панельный кеш inbound'ов внутри xray_api. **Ни один из них НЕ инвалидировался** при правке `inbound_host_overrides` (host, url_params, port_hop). Симптомы: port hopping не появляется в подписке, изменение host'а не подхватывается до часа. Фикс: `inbound_overrides_store.invalidate_subscription_caches(conn)` (UPDATE devices SET links_updated_at=NULL + SCAN/UNLINK `sub:resp:*` в Redis) — вызывается из всех трёх endpoint'ов `/admin/api/inbounds/{override,url_params,port_hop}`. Регрессия: любой новый setter в `inbound_overrides_store` — тоже вызывать этот helper, иначе изменения будут применяться с лагом до 1ч.
  - **REG-053 + REG-054 (панель за nginx возвращает битый host)**: типичный случай — панель 3x-ui спрятали за nginx, после чего для инбаундов **без** `externalProxy` в панели URL приходит с каким-то внутренним/прокси-IP (не с реальным IP сервера). VLESS+WS/gRPC обычно имеют externalProxy → работают; Hysteria2 часто без externalProxy → в подписке битый host. Фикс: `_apply_override_to_url` дополнен третьим уровнем fallback — `server.client_host`, а если он пуст, то `server.host` из нашей БД. Итоговый приоритет резолва host: (1) DB-override → (2) `externalProxy[0]` → (3) `server.client_host` or `server.host` → (4) URL от панели как есть. Матчит легаси `_resolve_host_port` и UI-подсказку «Домен для клиентов (оставь пустым, чтобы использовать IP)». `client_host` уже был в модели servers и использовался в legacy `_build_links`; REG-053 добавил его в v3.2 путь; REG-054 добавил fallback на host — раньше при пустом `client_host` v3.2 путь останавливался и пропускал URL с raw IP от панели. Диагностика: `GET /admin/api/inbounds/preview?email=<user_short>_<device_short>` показывает `raw_url` (что вернула панель) vs `patched_url` (что пойдёт в подписку).
  - **REG-052 (Hysteria2 игнорирует externalProxy из панели)**: 3x-ui для VLESS/VMESS/Trojan честно подставляет `streamSettings.externalProxy[0].dest` в generated URL, но для **Hysteria2** — нет, URL всегда с server.host. Наш v3.2-путь `_apply_override_to_url` доверял URL панели, а legacy `_build_links` через `_resolve_host_port` уже читал externalProxy — так что legacy работал, а v3.2 нет. Фикс: `_apply_override_to_url` теперь резолвит host по приоритету (a) наш DB-override → (b) `inbound.streamSettings.externalProxy[0].dest` (fallback, всегда, а не только на legacy) → (c) URL от панели как есть. Идемпотентно: если URL уже совпадает с externalProxy, ничего не переписывается. Регрессия: любой новый код, генерирующий подписочный URL, должен использовать этот же трёхуровневый приоритет, иначе Hysteria2 сломается на серверах с per-inbound externalProxy.
  - **REG-051 (VLESS+TCP и VLESS+gRPC на одном порту)**: `_index_inbounds` возвращал `dict[(port, scheme), inbound]` с `setdefault` — если два inbound'а делили `(port, scheme)` (типичный случай: `VLESS+TCP+Reality` и `VLESS+gRPC` оба на 443, или через `externalProxy`), **второй молча пропадал**. Override для gRPC не применялся никогда → в подписке оставался домен из панели вместо IP. Фикс: `_index_inbounds` теперь возвращает `dict[(port, scheme), list[inbound]]`; `_pick_inbound_by_url(candidates, parsed_url)` дизамбигуирует по URL'ному `type=` (grpc/tcp/ws/kcp/http) против `inbound.network`. Отсутствие `type=` → 'tcp' по спеке V2Ray. Wired: `_apply_override_to_url` (v3.2 путь) + `/admin/api/inbounds/preview`. Регрессия: любой новый код, читающий `_index_inbounds`, должен ожидать **список** кандидатов и использовать `_pick_inbound_by_url` для выбора.
  - **Hysteria2 port hopping в URI (важно про совместимость клиентов)**: параметр в URI переименован `hop_interval` → `hop-interval` (dash-case). `mport` остался. Причины: sing-box (NekoBox / Hiddify / v2rayN на sing-box) читает **dash-case** и мапит в JSON-поле `hop_interval`; underscore-версия у части клиентов игнорируется. **Клиенты на голом Xray-ядре port hopping через URI не поддерживают в принципе** — это client-side feature-gap, backend не лечит. Альтернатива если критично: настраивать port hopping прямо в 3x-ui панели (там свой server-side listener) вместо нашего URI-override. **UPDATE (REG-056)**: `mport`/`hop-interval` больше НЕ используются — заменены на `fm=<JSON>` (см. REG-056). Оставлено историческое пояснение для контекста, если придётся откатывать.
  - **REG-055 (Smart Routing не соблюдался при рефреше подписки)**: 8.1 закрыл `device_service.add_device` — новое устройство идёт только на серверы из `resolve_servers_for_plan`. Но `web.get_subscription` при `need_refresh` (по истечению `SUB_REFRESH_SECONDS`=1ч) звал `xray_api.get_client_links_from_all_servers(device_id, email)` **без `servers_filter`**, а внутри — `_v32_sync_attachments` на КАЖДОМ активном сервере, что подписывало клиента к inbound'ам чужих серверов. Аналогично `device_service.update_device_key` → `update_client_uuid_on_all_servers` без фильтра пересоздавал клиента везде. Итог: сервер, отвязанный от тарифа, всё равно выдавал ссылки в подписке через час. Фикс: (1) `get_client_links_from_all_servers` теперь принимает `servers_filter: set[int] | None`; (2) `web.get_subscription` резолвит `plan_id → resolve_servers_for_plan` и пробрасывает; пустой резолв — пропуск рефреша с WARN (не создание клиента на всех); (3) `update_device_key` резолвит по `devices.plan_id` и бросает `DeviceError` при пустом резолве (симметрично `add_device`). Регрессия: любая функция в `xray_api.*_all_servers` должна принимать `servers_filter` и все вызовы вне cron/backend-джобов должны его передавать. Cron-джобы (traffic_collector) — исключение: они читают ВСЕ серверы намеренно.
  - **REG-056 (Hysteria2 port hopping: fm=JSON вместо плоских query-params)**: в проде выяснилось что `mport`+`hop-interval` в URI не срабатывают на Hiddify Next и новых сборках sing-box — их парсер ждёт JSON под ключом `fm` с полями `quicParams.udpHop.ports/interval`. Плюс тот же `fm`-объект содержит `udp[].salamander` для obfs, что дублирует существующие `obfs=`/`obfs-password=` в query (клиенты, читающие плоские поля, продолжают работать; новые — читают `fm.udp`). Формат из ТЗ пользователя (`hysteria2://…?fm=<URL_ENCODED_JSON>&fp=chrome&obfs=…&security=tls&sni=…`) реализован в `xray_api._build_fm_json`: собирает `{"udp":[{"type":"salamander","settings":{"password":"…"}}],"quicParams":{"udpHop":{"ports":"…","interval":"…"}}}`, JSON compact-separators, URL-encoded, ключ `fm=`. Инжект — только в hysteria2-URI, в обоих путях: v3.2 `_apply_override_to_url` (после мержа `url_params` override'а — чтобы override'нутый obfs тоже попал в `udp[]`) и legacy `build_hysteria2_link` (через новый параметр `port_hop_data`). `inbound_overrides_store._port_hop_params` теперь возвращает СЫРЫЕ данные `{"ports": range, "interval": str}` — сборку формата делает xray_api (единый источник правды). Регрессия: если появится другой клиент, требующий ещё какой-то формат — расширять `_build_fm_json`, не плодить параллельные ветви. Валидировано против точного примера пользователя (байт-в-байт совпадение).
  - **REG-057 (диагностика host resolve)**: `_apply_override_to_url` теперь логирует источник host'а — `db-override` / `externalProxy` / `server.client_host` / `server.host` / `url-as-is`. При жалобе «в подписке снова не тот host» первым делом смотреть `journalctl -u sihaweb -f | grep "Override применён"` — там видно `source=` и можно понять на каком уровне цепочки промах.
  - **REG-058 (dispatch pick_inbound: network читается не оттуда)**: REG-051 добил дизамбигуацию `(port, scheme)` через `_pick_inbound_by_url`, но взял network с ВЕРХНЕГО уровня inbound (`inb.get("network")`). 3x-ui хранит network **внутри `streamSettings`** — верхнего поля нет вообще. В итоге `inb.get("network") or "tcp"` всегда возвращал `"tcp"` для всех кандидатов, matcher никогда не совпадал с URL'ным `type=grpc/ws/...` и падал в fallback `candidates[0]` (обычно VLESS+TCP+Reality — он идёт первым в inbounds/list). Симптом от юзера: `source=db-override` в логах писался **только для VLESS+Reality**, а для VLESS+gRPC (WS/Hysteria на общем порту) override игнорировался всегда — pick пикал не тот inbound, для которого пустой override → падали на priority 3 (client_host) → в URL шёл `lv.appaz.xyz` вместо кастомного IP из выпадающего списка. Фикс: `_pick_inbound_by_url` теперь читает network через `_parse_json_field(inb.get("streamSettings")).get("network")` (как остальной код в `_resolve_host_port`, `_normalize_url`, `_has_vless_tcp_reality`). Регрессия: любой новый код, читающий network inbound'а, должен идти через streamSettings — не через верхний уровень.
  - **REG-059 (reconcile DB↔xray молча сканировал 0 серверов после monorepo)**: `panel/xray_reconcile.py._fetch_panel_emails` делал **голый** `from cleanup_orphans import panel_clients`. До переезда в monorepo это работало (приложение стартовало из корня, где `scripts/` был доступен), но теперь `WorkingDirectory=/opt/vpn_billing/backend/siha-billing` и на `sys.path` только `siha-billing/`, а `scripts/` — sub-package (есть `scripts/__init__.py`). Итог: `ModuleNotFoundError: No module named 'cleanup_orphans'` на КАЖДОМ сервере, исключение глоталось `except Exception` в reconcile-цикле (`continue` до `servers_scanned += 1`) → reconcile «успешно» завершался за ~0.01с с `servers_scanned=0, orphans=0, missing=0`. Сломаны были оба пути: ручная кнопка «Сканирую…» (`/admin/api/xray_retry/reconcile`) и cron `reconcile_xray_state` (раз в 6ч). Фикс: package-qualified `from scripts.cleanup_orphans import panel_clients` (как `api/admin/_common.py` уже делает `from scripts import system_control`). Плюс добавлен счётчик `stats["fetch_errors"]` (инкремент в except) и строка в UI-уведомлении «⚠️ Не удалось опросить панелей: N» — чтобы тихий провал (fetch_errors == число серверов при servers_scanned=0) больше не выглядел как успех. Регрессия: любой рантайм-импорт из `scripts/*` в коде сервисов (не в самих скриптах, где есть `sys.path.insert(parent)`) — только `from scripts.X import …`, голый `from X import …` кинет ModuleNotFoundError.
  - **REG-060 (reconcile добавлял всех клиентов на все серверы, игнорируя пулы/тарифы)**: латентный баг, всплывший сразу после починки REG-059 (пока reconcile не сканировал серверы, он не проявлялся). `reconcile()` считал `missing = db_email_set - panel_our`, т.е. «каждое устройство должно быть на КАЖДОМ сервере», и enqueue'ил ADD на все панели. На проде: 4 сервера, тариф Standard привязан к 2 → reconcile нагенерил ADD=102 и клиенты физически расползлись по всем 4 серверам (retry-worker их применил; `_execute_op` "add" делает только xray-side add, `assigned_server_ids`/`synced_server_ids` НЕ трогает — поэтому источник правды остался корректным). Фикс: reconcile берёт `devices.assigned_server_ids` (пишется add_device/rebalance по `resolve_servers_for_plan` = прямые plan_servers + по одному наименее нагруженному серверу из каждого пула) как «где клиент должен быть». Per-server S: `expected_here = {email | S ∈ assigned}`; `missing = expected_here − panel`; orphan (REMOVE) = на панели, но (нет в БД) ИЛИ (assigned непустой И S ∉ assigned). Устройства с NULL/пустым `assigned_server_ids` — пропускаются целиком (stats["no_assignment"], не add и не remove; иначе снесли бы клиента с неизвестным назначением — backfill'ит rebalance-cron). Побочно: исправленный reconcile сам вычищает наделанные REG-060 хвосты (видит клиента на не-assigned сервере → REMOVE). Регрессия: любой код, решающий «где клиент должен жить», обязан читать `assigned_server_ids`, а не «все active-серверы»; батч RECONCILE_BATCH_MAX=200 за прогон — на массовой чистке может потребоваться несколько прогонов.
  - **REG-060-b (toggle-on backfill сажал ВСЕ устройства, окт 2026)**: тот же класс, что REG-060, но в другом пути — `POST /api/server/toggle` при включении сервера enqueue'ил `add` для ВСЕХ устройств без фильтра по серверу → чужие (не из тарифа) садились на ноду → orphan'ы → reconcile их снимал (churn; на 100k — 100k лишних add). Фикс: `... AND $1 = ANY(d.assigned_server_ids)` (провижиним только НАЗНАЧЕННЫЕ на сервер — членов тарифа, оставшихся в assigned пока нода лежала: self-healing). Устройства с NULL assigned исключаются (как в reconcile). То же правило: «где клиент должен жить» = `assigned_server_ids`.

## Подписка v2 — HWID, телеметрия, гео-файлы, JSON-подписка, домены/пулы (в проде)

Поверх REG-001..060 в `main` влит блок работ над подпиской и инфра-моделью
(старт эпика «Глобальный рефакторинг тарифов/пулов/нод», см. «Code Freeze»
выше). Всё задеплоено, миграции идемпотентны в `migrate.py`. REG-номеров этот
блок не использует — описываем по фичам.

### Экран выбора приложения + защита ссылки подписки (бот + сайт)
- **Что:** при добавлении устройства (и по кнопке «QR/подписка») вместо
  мгновенного QR открытой sub-ссылки показываем **выбор приложения**
  (INCY/HAPP/v2RayTun), затем per-app экран: QR + «зашифрованная под
  приложение» ссылка + кнопки «⬇️ Скачать» (store-URL) и «➕ Добавить»
  (авто-импорт через deep-link). Цель — не дать «выдернуть» домен подписки из
  пересланной ссылки/QR и спрятать конфиг в приложении. Сделано и в боте, и в
  веб-кабинете (общий бэкенд).
- **Реестр (`core/apps.json` + `app_registry.py`):** набор приложений, бейджи
  («рекомендуемый»/«топ») и store-URL — **пофайлово по ОС** (iOS/Android →
  3 приложения, Windows → HAPP+v2raytun). Редактируется через админку → Файлы
  (не в git; без файла — встроенные дефолты). Store-URL по умолчанию пустые →
  кнопка «Скачать» скрыта, заполняет админ.
- **Шифрование (`core/app_links.build_app_link`, никогда не бросает):**
  INCY `crypt1` — локальный AES-256-GCM (ключ K1 публичный, из npm
  `@incy/link-encoder`; наш энкодер **wire-совместим** с пакетом, есть
  golden-vector тест); HAPP `crypt5` — внешний `crypto.happ.su/api-v2.php`
  (+Redis-кэш; **прод должен иметь egress на этот хост**); v2raytun `crypt` —
  локальный RSA-4096 (публичный ключ в доке, **формат обёртки не подтверждён →
  флаг по умолчанию True для теста на устройстве; если клиент не примет —
  выключить в business_settings → import**). Любая недоступность крипто →
  тихий фолбэк на обычную import-ссылку (у HAPP — сырой QR).
  - **Читаемость QR с экрана (2026-09).** HAPP crypt5-ссылка длинная (~694 симв.)
    → QR очень плотный; с ГАЛЕРЕИ (фото) HAPP читал, а живой камерой с экрана —
    нет. Содержимое QR не меняли (crypt5 корректен). Улучшили рендер `_qr_data_uri`:
    `ERROR_CORRECT_L` (минимум служебных модулей → version 15 vs 17, крупнее модули),
    **МАКСИМАЛЬНАЯ коррекция ошибок** (скан с экрана телефон→телефон часто читает
    модули неверно; correction исправляет): самая сильная ECC, при которой данные
    влезают, начиная с `max_level` (по приложению): INCY → `H`, v2raytun → `Q`,
    HAPP crypt5 → `M` (на ступень выше L, компромисс плотность/устойчивость). Если
    данные не влезут даже в стартовый уровень → падаем ниже. **Разрешение ~2560px (2K):**
    `box_size = 2560 / (модули+рамка)`, чёрно-белый PNG → data-uri 10–17 КБ. На
    `/connect` `<img>` до 440px, браузер качественно уменьшает высокий исходник
    (без `image-rendering:pixelated` — smooth-downscale чище). Кнопки «Скачать» —
    `flex items-center justify-center`. NB: скан QR с ЭКРАНА ТОГО ЖЕ телефона
    физически нельзя — для одного устройства путь «➕ Добавить в <app>».
- **Публичная страница `GET /connect/{device_id}?app=<app_id>`** (сент-2026) —
  «окно подключения» на сайте, открывается ИЗ БОТА одной кнопкой (минимум
  сообщений в чате). Доступ по секретному device UUID (как /sub, без логина).
  Без `?app=` — карточки выбора приложения по ОС; с `?app=` — QR (server-side
  data-uri, `_qr_data_uri`) + ссылка (copy) + «Скачать» (App Store/Google Play/
  Windows из `apps.json` store-URL, `_CONNECT_STORES`) + «Добавить» (бридж
  `/app/...`). **В боте фото-QR больше НЕ шлём** — QR только на странице `/connect`.
  **Экран приложения в боте (2026-09).** Весь выбор (ОС → тариф → приложение) —
  в БОТЕ. На экране приложения (`bot._render_app_screen`) три действия:
  «➕ Добавить в <app>» (бридж `/app/{app}/{device_id}` → deep-link, импорт подписки,
  только при наличии deep-link), «📷 QR-код» (URL на страницу `/connect/{id}?app=` с
  QR-кодом), «⬇️ Скачать» (магазин ВЫБРАННОЙ ОС, `app_registry.store_url(app,os)`,
  скрыта если store-URL пуст). Навигация: «« Выбрать другое приложение»
  (`appback:` → `_app_picker_kb`), «Меню». Восстановлено после короткого варианта
  «одна кнопка на сайт» (не подошёл). `cb_dev_qr`/триал/ротация ключа — тот же
  in-bot picker. **Навигация мастера** (создание): ОС → тариф → [юзеры] → создать
  → выбор приложения. Назад: экран тарифа → «« Назад (выбор ОС)» (`dev_addback:os`),
  экран юзеров → «« Назад (выбор тарифа)» (`dev_addback:plan`). ОС/тариф после
  создания устройства сменить нельзя (это новое устройство) — только приложение
  перевыбрать (`appback:`).
- **HTTP-бридж `GET /app/{app}/{device_id}`** (302 на deep-link) — потому что
  Telegram inline-кнопки не пускают кастомные схемы; та же точка на сайте.
  **`GET /api/applink?device_id=&app_id=`** — JSON для фронта кабинета
  (`qr_payload`/`add_url`/`deeplink`/`encrypted`/`store_url` + **`qr_data_uri`**).
  `qr_data_uri` — серверный PNG высокого разрешения (~2K, `_qr_data_uri`) с планкой
  коррекции по приложению (HAPP→M, v2raytun→Q, остальные→H, как на `/connect`); кабинет
  рисует его `<img>`-ом (`selectApp`), а не мелким клиентским qrcodejs 240px — камеры
  телефонов «экран→экран» мелкий QR читали плохо. Применяется во ВСЕХ путях кабинета
  (добавление/ротация ключа/просмотр — все через `openAppPicker`→`selectApp`). Плюс
  заголовок `hide-url: 1` в `/sub` для UA=incy (прячет URL от Share/Copy/QR/backup).
- **Управление HAPP через /sub-заголовки (`HAPP_SUB_HEADERS`(+`_ENABLED`), hot, деф. выкл).**
  HAPP читает «delivery methods»-параметры из HTTP-заголовков ответа `/sub` (`mux-*`,
  `sniffing-enable`, фрагментация, MTU, `xray-tun-*`, `tun-type`, `custom-tunnel-config`
  и т.п.). Отдаём их ТОЛЬКО UA=happ, из JSON-карты `HAPP_SUB_HEADERS` (business_settings) —
  заголовками, не в теле (JSON-подписка тело занимает). Чистая `xray_json.happ_sub_headers`
  (парс + санитизация: ASCII, анти-CRLF-инъекция; вложенный объект/массив-значение →
  валидный JSON, не python-repr), хук — `web._build_sub_response` рядом с INCY
  `hide-url`/`no-limit-enabled`. ⚠️ Provider-ID: параметры раздела «Управление настройками
  приложения» happ-доки (вкл. мобильный `xray-tun-mtu`) HAPP игнорит без привязанного
  Provider ID; MTU БЕЗ Provider ID задаётся только десктопным `custom-tunnel-config`
  (значение-объект `{mtu:…}`). Карта глобальна (все HAPP-подписки); `xray-tun-enable` меняет
  режим тоннеля всем HAPP — включать осознанно. Деф. выкл → заголовки не шлём. Тест —
  `test_happ_sub_headers`. Детали различия Provider-ID — CLAUDE.md.
- **Промокод (партнёрский/подарочный) в кабинете → выбор ОС/приложения.** `/api/promo/
  activate` при бонус-коде НЕ создаёт устройство молча: всегда отдаёт `choose_partner` с
  `devices` (`_promo_eligible_payload` — активные НЕ на паузе бонусные; пусто при 0, список
  при ≥1; см. «Защита от дурака»). Фронт (`activatePromo`): `devices.length===0` → сразу
  OS-picker (новое); `>=1` → `uiConfirm` «Продлить существующую / Создать новую». Создать
  новую → OS-picker. Продлить → **1**: `uiConfirm` «Точно продлить {label}?» → продление;
  **2+**: перебор через `uiConfirm` («Да, продлить эту» / «Другую» → следующая / на последней
  «Отмена» / X → отмена) — каждый шаг = ПОДТВЕРЖДЕНИЕ выбранной. Продление →
  `partner_confirm(action='extend', device_id)`; новое → `promo-os-modal`→`grantPromoNew(os)`
  → `partner_confirm(action='new', os=…)` → `openAppPicker` (OS→приложение→QR), как trial/add.
  `partner_confirm` ВАЛИДИРУЕТ extend-цель (своя + is_bonus + не на паузе + не истекла).
  `PartnerPromoConfirm.os` прокинут в `promo_store.activate_partner_code/activate_gift_code(os=…)`.
- **Кэш ссылок (общий бот+сайт):** результат `build_app_link` кэшируется в Redis
  по **(device_id, app_id)** (`stores/sub_cache.get/set_cached_applink`, обёртка
  `core/app_links.build_app_link_cached`) — не шифруем/не дёргаем crypto-API на
  каждый показ экрана приложения. `device_id` ротируется при «Обновить ключ» →
  ключ кэша меняется → ссылка **перегенерируется автоматически**; delete/rotate
  дополнительно чистят кэш через `sub_cache.invalidate_device`. HAPP
  transient-фолбэк (`method='plain'`) не кэшируем (ретраим API). Внутренний
  HAPP-кэш по sub_url убран (заменён этим слоем).
- **UX (минимум сообщений в боте):** весь флоу добавления устройства —
  edit-in-place (одно эволюционирующее сообщение): «Добавить устройство» →
  экран с 2 кнопками «➕ Добавить»/«✏️ Задать имя» → имя (введённое юзером
  сообщение удаляется, промпт правится на выбор ОС) → ОС → тариф → выбор
  приложения → экран приложения. Экран приложения — **текст** (🔒 + `<code>`
  ссылка + «Добавить»/«Скачать»), QR-фото — отдельным сообщением только по кнопке
  «📷 Показать QR» (`cb_app_qr`). Новые сообщения — только пополнение баланса,
  инвайт, уведомления. На сайте на экране приложения — «📋 Скопировать ссылку» +
  «Готово» (активируется после «Добавить»/«Скопировать», закрывает модалку).
- **Конфиг (hot-reload):** `APP_PICKER_ENABLED` (мастер-выключатель, False =
  старый одиночный QR), `APP_LINK_INCY_CRYPT1_ENABLED`,
  `APP_LINK_HAPP_CRYPT5_ENABLED`, `APP_LINK_V2RAYTUN_CRYPT_ENABLED` (default
  True; формат обёртки не подтверждён — если клиент не примет, выключить в
  business_settings → import), `APP_LINK_PROVIDER_NAME`. Статические: `SUB_INCY_HIDE_URL`,
  `INCY_CRYPT1_KEY_B64`, `HAPP_CRYPTO_API_URL`/`_TIMEOUT_SEC`/`_CACHE_TTL_SEC`,
  `V2RAYTUN_CRYPT_PUBKEY`. Тексты бота — `device_pick_app`,
  `device_app_caption` (`bot_messages`). Миграций БД нет.
- **Отложено (переспросить):** ротация домена `/sub` — шифрование ссылки не
  спасает от блокировки самого домена (приложение всё равно стучит на
  `CABINET_BASE_URL`). Отдельный крупный слой, в этой задаче не делали.

### HWID-привязка подписки к устройству
- **Что:** подписка замыкается на первое устройство (TOFU) по стабильному
  `x-hwid`, который шлют клиенты (v2raytun и др.). Чужой hwid получает не
  ошибку, а stub-конфиг «обновите ключ». Замок ТОЛЬКО по hwid (смена
  приложения на том же устройстве не блокирует); app/os/model лишь пишем.
- **Схема (`devices`):** `hwid VARCHAR(64)` (NULL = ещё не привязано),
  `app_name/device_os/device_model/app_version/os_version`, `hwid_bound_at`,
  `hwid_last_seen` (освежается в `_hwid_gate` троттлом 30 мин),
  `hwid_mismatch_count`, `hwid_last_mismatch_at`.
- **Конфиг:** `SUB_HWID_ENABLED` (мастер-переключатель, default True),
  `SUB_HWID_ENFORCE` (default True — чужой hwid не получает ссылку; False =
  только считаем/логируем несовпадения). Несовпадения считаются в ОБОИХ
  режимах (для «Исследования логов»).
- **Сброс:** ротация ключа устройства обнуляет hwid — привязка переносится на
  новое устройство при следующем `/sub`. Тексты блокировки —
  админ-редактируемые (`bot_messages`), для INCY — отдельный banner-text.

#### Минимум слотов от тарифа — «2 устройства» без смены тира (дек-2026)
- **Зачем:** владелец решил, что подписка за 200 ₽ обслуживает ДВА устройства, а
  ПРОМО и приветственный бонус — тоже на двоих. Менять `devices.user_count` (тир)
  нельзя: от него зависят цена месячной сетки и квота трафика.
- **Как:** cap слотов = **max(купленные места `devices.user_count`, минимум тарифа)**.
  Минимум берётся из `plans.device_slots` (SMALLINT, NULL = не задан; правится в
  карточке тарифа, кламп 1..12), а для ВСЕХ подневных тарифов сразу — из hot-ключа
  `DAILY_DEVICE_SLOTS` (деф. 1); пер-тариф важнее ключа, у месячных ключ НЕ действует
  (там места — платный тир). Решение — чистая `hwid_connections.cap_for`, единая боевая
  точка — `cap_for_device(row)`; `plans.device_slots` отдают `list_user_devices`,
  `_hwid_gate`, экраны подключений ЛК и бота.
- **Легаси-слот:** при подъёме cap с 1 до N владелец одиночного слота (`devices.hwid`)
  переносится в `device_hwids` первым слотом прямо в `_hwid_gate` (иначе исчезал бы из
  «Подключено N из M» и мог проиграть слот чужому устройству, пришедшему раньше).
- **Что НЕ меняется:** цена (дневная — `price_per_day` на устройство), квота
  (`tier_quota_gb` по `user_count`), нуджи «есть свободные места» (их SQL-фильтр —
  `user_count > 1`, подневных не задевает), `limitIp` (и так 0/`DEFAULT_DEVICE_IP_LIMIT`).
- **Деплой:** `sihamigrate` (колонка `device_slots`) → поставить минимум в карточках
  тарифов ИЛИ `"DAILY_DEVICE_SLOTS": 2` в business_settings. Проверка до и после —
  `sihabackfill@diag_tiers` (read-only: печатает device_slots каждого тарифа и
  эффективный cap новой подписки). Клиенты увидят новый cap не позже TTL кэша /sub.

#### Снижение цены тира → возврат разницы (разовая операция)
- **Что:** когда сетку цен тарифа снизили (кейс дек-2026: 2 места стоили 350 ₽, стали
  200 ₽), тем, кто уже оплатил текущий период по старой цене, возвращаем переплату.
- **Чем:** `scripts/refund_tier_diff.py` через `sihabackfill@refund_tier_diff`,
  **dry-run по умолчанию** (печатает подписку, её тир, фактические списания и сумму
  к возврату; применяет только с `REFUND_APPLY=true`).
- **Правило:** чистая `bypass.tier_refund_amount` (тест=бой). `REFUND_MODE=actual`
  (деф., безопасный) — «фактически списано за период минус новая цена тира»: вернём
  ровно переплату, даже если человек платил по ещё более старой сетке или часть
  закрыл бонусом. `grid` — разница по таблице (нужен `REFUND_OLD_TIERS`).
- **Переиспользование, а не новые сущности:** начисление — `users_store.add_balance`
  (основной баланс + запись в историю + `maybe_resume_subscription`), уведомление —
  `notifications.notify_user` с `category="transactional"` (деньги → ЛК + Telegram +
  почта), журнал однократности — `notification_log` (`kind='tier_refund'`,
  `ref_key='<device_id>:<ГГГГ-ММ>'`, UNIQUE). Claim и начисление идут в ОДНОЙ
  транзакции, поэтому сбой начисления не оставляет отметку «уже вернули».
- **Предохранители:** `REFUND_MAX` (деф. 5000 ₽) — при большей итоговой сумме скрипт
  отказывается (защита от опечатки в сетке); `REFUND_MIN` (деф. 1 ₽) — копеечные
  возвраты не делаем; подписки, чей тир ОТСУТСТВУЕТ в новой сетке, скрипт не трогает,
  а перечисляет отдельно (их надо разобрать руками).
- ⚠️ Для перехода на сетку с ДРУГИМ базовым тиром (кейс ПРЕМИУМ дек-2026) этот скрипт
  НЕ подходит — он не меняет сетку и не поднимает тир; см. «Разовый переход тарифа на
  новую сетку (`plan_regrid_once`)» ниже.
- **Порядок на проде:** `sihabackfill@diag_tiers` (посмотреть факты) → правка сетки в
  карточке тарифа → `sihabackfill@refund_tier_diff` (dry-run) → он же с
  `REFUND_APPLY=true`. ⚠️ Убрать тир из сетки, который используют действующие
  подписки, админка не даст (`bypass.tiers_missing_for_devices`): сначала перевести
  такие подписки на другой тир — `scripts/retier_plan_devices.py`
  (`sihabackfill@retier_plan_devices`, dry-run по умолчанию). Он переводит тир
  ШТАТНОЙ `device_service.change_user_count` (доплата по текущей сетке, квота на
  origin переставляется in-place без обнуления счётчика, запись в историю, флаш
  кэша) и ОТКАЗЫВАЕТСЯ, если технический перевод списал бы с клиента деньги
  (`RETIER_MAX_SURCHARGE`, деф. 0 ₽) — значит сперва выровняй цену нового тира.

#### Разовый переход тарифа на новую сетку (`plan_regrid_once`, дек-2026)
- **Кейс владельца:** у ПРЕМИУМ было 6 тиров (1 место 200 ₽ … 6 мест 600 ₽), стало
  **5 тиров, и тир теперь = число УСТРОЙСТВ**: 2 устр. 200 ₽/25 ГБ, 3 — 290/35,
  4 — 370/45, 5 — 440/55, 6 — 500/65. Кто был на старом тире N (N≥2), остаётся с тем
  же числом устройств, но дешевле → возврат разницы (150/160/130/110/100 ₽); кто был
  на тире 1, получает ВТОРОЕ устройство бесплатно (цена базы та же 200 ₽).
- **Модель:** `devices.user_count` = число устройств (инвариант не меняется — его уже
  так трактуют cap слотов, квота и нуджи), поэтому новая сетка просто начинается с
  ключа 2, а подписки с тира 1 поднимаются до БАЗОВОГО тира. Новой колонки/оффсета
  нет: `hwid_connections.cap_for` и так возвращает `user_count`.
- **⚠️ «Тир 1» больше НЕ синоним базы.** Хардкод `user_count = 1` в путях покупки дал
  бы `bypass_price → None` («Тариф недоступен»), поэтому база берётся из чистых
  `bypass.min_tier(grid)` / `bypass.tier_for_new(uc, grid)` (запрошенный тир есть в
  сетке → он; ниже базы/не задан → база; выше максимума или в пропуске → как есть,
  чтобы вызывающий отдал честную ошибку, а не продал дешевле). Переведены:
  `device_service.add_device` + `add_quote` (превью = списание) + `change_device_plan`
  (подневный → месячный), `activation.activation_amount`, конверсия бонуса
  (`workers/bonus_lifecycle._receiver_tier` — она же теперь ПИШЕТ `user_count`
  приёмника, иначе следующее продление не нашло бы цену своего тира).
- **Скрипт:** `scripts/plan_regrid_once.py` (`sihabackfill@plan_regrid_once`,
  **dry-run по умолчанию**). ОДНОЙ транзакцией: пишет `plans.price_tiers` и
  `quota_tiers` → поднимает подписки ниже базы до базы (БЕЗ списания) → возвращает
  переплату АКТИВНЫМ подпискам. Атомарность нужна, потому что убрать тир раньше, чем
  с него уедут подписки, нельзя (`tiers_missing_for_devices`), а поднять тир раньше
  смены сетки — значит на время окна продать его по старой, дорогой цене.
- **Возврат:** чистая `bypass.tier_refund_amount`, режим **`capped`** (деф.) =
  `min(списано за окно, СТАРАЯ цена тира) − НОВАЯ цена`. Окно `REGRID_DAYS` (деф. 45
  дн.) ШИРЕ календарного месяца: месячный период часто оплачен в прошлом месяце, и по
  «списано в этом месяце» возврат вышел бы 0. Кап по старой цене страхует от двух
  периодов в окне и от совпадений по описанию; кто не платил (подарок/бонус) получает
  0. `grid` — «по таблице» всем активным, `none` — только сетка и слоты.
  Однократность — тот же claim, что у `refund_tier_diff.py` (`kind='tier_refund'`,
  `ref_key='<device_id>:<ГГГГ-ММ>'`, месяц по МСК), claim и начисление в одной
  транзакции.
- **Квота на origin:** `REGRID_PUSH_QUOTA=up` (деф.) пушит ТОЛЬКО ПОВЫШЕНИЕ
  (`update_client_limits_on_all_servers`, in-place, счётчик used сохраняется) и только
  активным обход-подпискам. **Понижение квоты в середине оплаченного периода НЕ
  пушим** — клиент, израсходовавший больше новой квоты, мгновенно остался бы без VPN;
  меньшая квота встанет сама при следующем месячном продлении (отчёт перечисляет, у
  кого она снизится).
- **Предохранители:** `REGRID_MAX` (деф. 5000 ₽) — сумма возврата больше → отказ;
  `REGRID_MIN` (деф. 1 ₽); тиры, которых нет в новой сетке и которые ВЫШЕ базы,
  скрипт не трогает, а перечисляет отдельно (разобрать руками). Уведомление о
  возврате — `notify_user(category="transactional")`; уведомление «стало больше мест»
  по умолчанию ВЫКЛючено (`REGRID_NOTIFY_BUMP`).
- **Терминология:** тир клиенту теперь называется устройствами — чистая
  `bypass.devices_label(n)` («2 устройства», склонение через `utils.pluralize_ru`) в
  боте, ЛК (JS-зеркало `_devLabel`), истории транзакций и записи о продлении.
- **Порядок на проде:** `sihabackfill@diag_tiers` (факты) → `sihabackfill@plan_regrid_once`
  dry-run → он же с `REGRID_APPLY=true`. `scripts/retier_plan_devices.py` для этого
  кейса НЕ нужен (он бы списал доплату по старой сетке и сам откажется).

#### Понятные названия и ползунок устройств (дек-2026)
- **Зачем:** владелец: «люди не понимают, как получить ссылку, чтобы добавить
  подписку на другие устройства». Термины заменены действиями.
- **Бот** (`bot/bot.py`, `_device_actions_kb`): «📲 QR подписки» → **«🔗 Получить
  ссылку и QR-код»**; «👥 Изменить кол-во устройств» → **«👥 Докупить
  устройства»**. Те же названия в подсказках («нет подключений — добавьте
  приложение через…», подтверждение «Обновить ключ»).
- **ЛК** (`api/web.py`): кнопка карточки — «Получить ссылку и QR-код» + подпись
  «Чтобы подключить подписку ещё на одном устройстве» (счётчик «Подключено N из
  M» отдельной строкой, `manage-conn-count`); заголовок экрана — «Подключение
  устройств»; внутренняя кнопка — «Подключить ещё одно устройство» / «Получить
  ссылку и QR-код».
- **Ползунок вместо списка:** блок «Пользователи» → **«Устройства»**;
  `<select id="manage-users-select">` заменён на `<input type="range"
  id="manage-users-range">`. Ползунок ходит по ИНДЕКСАМ массива `_manageTiers`
  (тиры сетки по возрастанию — сетка бывает непоследовательной), стартует на
  текущем тире, под ним — шкала значений. `onManageUsersChange` показывает
  «N устройств · X₽/мес · Y ГБ», доплату и МЕНЯЕТ подпись кнопки; при значении,
  равном текущему, кнопка `disabled` (+`opacity-40`). `changeDeviceUsers` читает
  тир из ползунка. Эндпоинт `/api/device/change_users` не менялся.
- **Стражи:** `tests/test_cabinet_js.py::test_manage_users_is_a_slider_not_a_select`
  и `::test_subscription_link_entry_points_say_what_they_do` (+ прежний `node
  --check` по inline-JS).
- ⚠️ Сделано для ВСЕХ юзеров, вне гейта `_bot_v2` — по прямой просьбе владельца
  (проблему не понимают как раз те, кого гейт не пускает).

#### Управление подключениями из ЛК и бота («Подписка и приложение», окт-2026)
- **Что:** кнопка «Подписка и приложение» в карточке устройства открывает экран с
  ДВУМЯ вкладками — **Устройства** и **Блокировки**. «Устройства» — подключённые
  приложения/устройства этой подписки + слоты «Подключено N из M · свободно K».
  Карточка: **модель** (заголовок) + «приложение версия · ОС версия-ОС»
  (подзаголовок) + «Добавлено» (дата) + «Активность» (относительное время). **HWID
  юзеру НЕ показываем** (он остаётся ключом действий в JS, но это не строгая
  граница — заблокированное устройство и так знает свой hwid; замок enforce'ится на
  сервере). У каждого меню «⋮»: **Удалить** (освободить слот + кулдаун
  `SUB_HWID_DELETE_COOLDOWN_H`ч) и **Заблокировать** (permanent). «Добавить ещё»
  видна только при `free>0` → штатный экран выбора приложения.
- **Вкладка «Блокировки»** — активные блоки устройства (permanent + не истёкший
  кулдаун), каждый с метаданными-снапшотом + кнопкой **Разблокировать** (permanent)
  / **Разрешить сейчас** (кулдаун). Блок действует ТОЛЬКО на этот ключ: новое
  устройство/ключ им не затронут (список может быть длинным). Счётчик — на вкладке.
- **Дублирование в боте (view-only):** в карточке устройства — строка «Подключено N
  из M»; кнопка «📱 Подключённые устройства» (`dev:conns:<id>`) → список (модель/
  приложение/версия/ОС + «Активность»). Управление (удалить/заблокировать) — только
  в ЛК. Относительное время — чистая `hwid_connections.humanize_since` (тест=бой),
  ЛК повторяет её на JS.
- **Слоты:** подневная = 1 слот (`devices.hwid`); месячная (обход/СВОБОДА) =
  `user_count` слотов (`device_hwids`). `cap/used/free` — чистая
  `hwid_connections.cap_for`/`connection_summary`.
- **Метаданные подключения — из СПЕЦ-заголовков (не мусор из UA), `_hwid_fingerprint`:**
  `x-hwid`→hwid, `x-client`(INCY)/первый токен UA→app_name, `x-app-version`→версия
  (фолбэк — regex `X.Y` из UA), `x-device-model`→модель, `x-device-os`→ОС,
  `x-ver-os`→версия ОС. `device_hwids` и `devices` несут
  `app_name/device_os/device_model/app_version/os_version/last_seen`(|`hwid_last_seen`);
  `_hwid_gate` пишет при регистрации нового hwid и освежает троттлом 30 мин
  (best-effort). При блокировке — СНАПШОТ этих полей в `device_hwid_blocks` (чтобы
  вкладка «Блокировки» показывала «app/модель/OS», а не голый hwid).
- **Блок ПЕР-УСТРОЙСТВО — `device_hwid_blocks`** (`device_id, hwid,
  blocked_until TIMESTAMPTZ, permanent BOOL, reason VARCHAR(16), created_at` +
  снапшот `app_name/device_os/device_model/app_version/os_version`, PK
  `(device_id,hwid)`, индекс по `device_id`). Энфорс — `hwid_connections.
  is_hwid_blocked` в `_hwid_gate` ДО TOFU/N-HWID: активный блок (permanent или
  `blocked_until` в будущем) → `deny`, слот не занимается. Это НЕ глобальный
  `hwid_blacklist` (тот про чарджбэки) — блок действует только на это устройство.
- **Эндпоинты:** `GET /api/device/connections` (списки устройств+блокировок+слоты),
  `POST /api/device/connection/{delete,block,unblock}`. Чистая логика + тесты —
  `stores/hwid_connections.py` (`tests/test_hwid_connections.py`); гейт-блок —
  `tests/test_hwid.py`.
- **Миграция:** `sudo systemctl start sihamigrate.service` (таблица + колонки
  `os_version`/снапшот, идемпотентно). Меняет access-control гейт `/sub`.

### Телеметрия клиентов («Исследование логов»)
- **Что:** сырые метаданные КАЖДОГО `GET /sub/{id}` (User-Agent → приложение/
  ОС, IP, полный URL, весь блок заголовков как JSONB). Пишется
  fire-and-forget из `web.get_subscription`, клиенту в ответ ничего не
  попадает. Read-only лента + сводки + CSV-экспорт в админке.
- **Таблица `subscription_telemetry`** (`id, sub_id, user_agent, ip, url,
  raw_headers JSONB, created_at`) — независимая (без FK на devices, «режим
  логгера»: sub_id хранится как есть даже после удаления устройства). Рост
  ограничен опортунистическим trim до `SUB_TELEMETRY_MAX_ROWS`.
- **Конфиг:** `SUB_TELEMETRY_ENABLED` (default True), `SUB_TELEMETRY_MAX_ROWS`
  (default 50 000). Стор — `stores/telemetry_store.py`.

### Гео-файлы (geoip/geosite) для клиентского роутинга
- **Что:** sihaweb отдаёт `.dat` по `GET /geo/{name}`; подписка ссылается на
  них. Файлы обновляются `scripts/update_geo_files.sh` по таймеру
  `sihageo-update.timer` (+`.service`), тянутся с `GEO_MIRROR_BASE` (при
  geo-блокировке — через `GEO_FETCH_PROXY`).
- **Конфиг:** `GEO_FILES_DIR` (default `<repo>/geo`), `GEO_MIRROR_BASE`,
  `GEO_FETCH_PROXY`. Прод-`routing.json` выведен из-под git (правится через
  админку, `stores/config_files.py` с бэкапом/валидацией); в репе только
  `core/routing.json.example`.
- **Plain-подписка: routing-заголовок отдаётся ОБОИМ форкам (INCY + HAPP).**
  `core/routing.json` (INCY/HAPP-профиль) кладётся в HTTP-заголовок `routing`
  (`happ://routing/onadd/{base64}`; схему клиент игнорирует). Гейт по UA —
  `xray_json.client_supports_routing_header` (`incy`|`happ`; vanilla
  v2raytun/generic заголовок не понимает — не шлём). **Регресс сен-2026:**
  профиль строился и слался ТОЛЬКО при UA=happ → на INCY встроенная
  маршрутизация (DirectSites/ProxySites/`geoip:ru`) не работала вовсе; плюс
  общий per-device кэш отравлялся (первый не-happ запрос кэшировал routing=None
  → и HAPP терял его). Теперь профиль строится всегда и кэшируется, решение
  «слать ли заголовок» — на отдаче по UA. JSON-подписка не затронута (там
  routing вшит в конфиг). Тест — `tests/test_xray_json.py::test_client_supports_routing_header`.
  «Приложения обхода» (per-app split, INCY-Android) — отдельный механизм:
  заголовки `per-app-proxy-{enable,mode,list}` из `sub_settings`
  (`per_app_enable`/`per_app_mode`/`per_app_list`), правятся в Админка →
  вкладка **«Подписка»**.

### JSON-подписка (Xray full-config)
- **Что:** тариф с `plans.sub_format='json'` вместо base64-ссылок отдаёт
  **массив полных Xray-конфигов** (`application/json`) — по одному
  «контейнеру» на назначенный сервер (клиент видит «Нидерланды», «Рига»,
  внутри — все подключения сервера ws/reality/hysteria, между которыми
  observatory+балансировщик выбирают лучшее). `plain` (default) не меняется.
- **Внутри контейнера:** `inbounds` **по типу клиента** (`xray_json.inbounds_for`):
  ФОРКИ INCY/HAPP → `mixed-in` на `127.0.0.1:10808` (им нужны наши sniffing/fakedns;
  на мобиле TUN — порт на ОС не биндится); VANILLA v2raytun/generic → `inbounds: []`,
  т.к. такой клиент (особенно **ДЕСКТОП** Win/mac/Linux) сам слушает 10808 → наш
  второй bind того же порта ронял xray `bind: Only one usage of each socket address`
  (на Android тот же v2raytun через TUN работал — «на телефоне ок, на ПК нет»).
  **Гео-матчеры вырезаются для DESKTOP-vanilla ПО ПЛАТФОРМЕ** (`SUB_GENERIC_STRIP_GEO`,
  hot, деф. True). **Причина — sing-box, а НЕ «нет geoip.dat».** Xray гео поддерживает
  (geoip.dat/geosite.dat встроены в пакет xray). Но ДЕСКТОП v2raytun (Win/mac/Linux)
  поднимает TUN/DNS через **sing-box ≥1.12, где базы geoip/geosite удалены** → гео-токен
  роняет ядро («geosite database removed in sing-box 1.12»), даже при «ядро=Xray» (xray
  там только прокси). МОБИЛЬНЫЙ v2raytun (Android) sing-box НЕ несёт (Xray+AWG) → гео
  работает идеально, резать НЕ надо. Отсюда стрип ПО ПЛАТФОРМЕ: сигнал — UA
  (`v2raytun/windows|android|ios`; `x-device-os` v2raytun не шлёт). Чистые
  `ua_keeps_geo`/`should_strip_geo(client_kind, user_agent, flag)`: форки → никогда;
  generic+android/ios (оба подтверждены боем) → НЕ режем; generic+desktop
  (win/mac/linux)/unknown + флаг → режем (macOS не проверен → режем=безопасно; маркер
  `ios` НЕ матчит `macos`). `user_agent`
  прокинут во все 4 билдера → `_routing_for_client` (`strip_geo_from_routing`:
  `geosite:`/`geoip:`/`ext:`, литералы оставляет; деф. `user_agent=""` = прежнее
  поведение). Кэш `/sub` различает generic-desktop/-mobile (`web._sub_cache_kind` →
  `generic` / `generic+geo`), иначе Windows получил бы гео-тело Android и упал.
  `tests/test_xray_json.py`. ⚠️ НЕ снимай флаг глобально в `false` — вернёшь краш
  Windows. **РФ-direct для DESKTOP взамен `geoip:ru`** (`SUB_DESKTOP_RU_DIRECT`, hot,
  деф. True): `core/ru_direct.json` (`{DirectSites,DirectIp}`, админ-editable, gitignored,
  в репе `.example`) дописывается в DirectSites/DirectIp ТОЛЬКО когда гео вырезано
  (desktop); мобильным/форкам НЕ едет (у них geoip:ru — не дублируем ~300 доменов+~250 CIDR).
  `xray_json.load_ru_direct`(кэш mtime)+`merge_ru_direct`(дедуп, тест=бой), вызов в
  `_routing_for_client` после strip. Матчеры domain:/full:/regexp:/keyword: (не гео-базы →
  sing-box ок), IP v4/v6. Далее —
  `burstObservatory` (HTTP-пинг из флага `SUB_JSON_PING_URL`, hot-reload, дефолт
  `http://www.gstatic.com/generate_204` — gstatic отказоустойчивее прежнего
  `cp.cloudflare.com`, реже даёт н/д при нажатии «проверить пинг»; http намеренно,
  показывает меньший пинг; `xray_json._ping_url()` инжектит в
  `pingConfig.destination/connectivity` и `observatory.probeUrl`; interval —
  `SUB_JSON_OBSERVATORY_INTERVAL`), `routing.balancers`
  **`leastLoad`** (корзины `["500ms","1000ms","4000ms"]`, дефолт) + `fallbackTag`,
  правило `tcp,udp → balancer`, `dns 8.8.8.8`, `policy`, `direct`/`block`.
  Стратегия — флаг `SUB_JSON_BALANCER_STRATEGY` (hot-reload, `_balancer_setup()`,
  для всех клиентов): `leastLoad`|`leastPing`|`random`|`roundRobin`, неизвестное →
  leastLoad. **Стратегия и observatory ходят парой:** leastLoad↔`burstObservatory`,
  leastPing↔КЛАССИЧЕСКИЙ `observatory` (`probeUrl`/`probeInterval`/`enableConcurrency`)
  — хелпер эмитит нужный сам (раньше leastPing без observatory не поднимался:
  тайм-аут/«неизвестный тип контента» при импорте — пофикшено). leastPing под ТСПУ
  надёжнее (не держит лоссящую ноду в «быстрой» корзине); после включения —
  проверить импорт на каждом клиенте (INCY/HAPP/v2raytun).
- **QUIC-глушилка проксируемых доменов (`SUB_JSON_BLOCK_QUIC`, дефолт True, hot).**
  `_happ_to_xray_rules` перед ProxySites→balancer добавляет правило
  `network=udp, port=443, domain=ProxySites → block` (и то же для ProxyIp). Так
  QUIC (HTTP/3) к проксируемым доменам глушится → приложение падает на TCP через
  туннель (ws/grpc → нужная локация). Фикс «Gemini/Google: недоступно в вашей
  стране» на форк-клиентах: INCY пускал QUIC мимо туннеля (Google видел реальный
  IP), HAPP глушит QUIC сам — поэтому на HAPP работало, на INCY нет. ws/grpc —
  TCP-only, поэтому направляем на block (падение HTTP/3→HTTP/2 штатное); транспорт
  hysteria не затрагивается (правило для трафика приложений, не для аутбаунда).
  Скоуп — только ProxySites/ProxyIp, direct-домены не трогаем. Flag-off = паритет.
- **`sniffing.routeOnly=false` в JSON-контейнере (ЯВНО, `_INBOUNDS`).** sniffer
  подменяет адрес соединения на распознанный домен, outbound ре-резолвит его
  через DNS туннеля (чистые IP, доменные правила ноды типа AI→WARP срабатывают).
  У xray дефолт false (HAPP/v2raytun так и работают), НО глобальный тумблер INCY
  «Маршрутизация по домену (routeOnly)» по умолчанию ВКЛ и перебивал наш конфиг →
  адрес оставался клиентским, резолв шёл мимо туннеля (РФ-DNS) → сервер был мёртв
  на ЛЮБОМ транспорте (симптом: на INCY поднимался только один сервер). Явный
  `routeOnly:false` в подписке перебивает тумблер INCY, юзеру ничего дёргать не
  надо. Для grpc также: alpn h2 + fingerprint randomized→randomizednoalpn
  (`randomized` рандомизирует ALPN, стирая h2; incy-docs/share-links.md).
  hysteria = `protocol:"hysteria"` (v2) + `finalmask.salamander`, НЕ
  `hysteria2` (такого транспорта в ядре нет).
- **xHTTP-outbound в JSON: packet-up keepalive (починка HAPP idle-обрывов).**
  Раньше xhttp-outbound в JSON шёл голым `{path,host}` → xray default `mode=auto`
  без xmux-keepalive → на простое соединение стыло, HAPP переподключался раз в
  N дней/несколько раз в день (INCY выживал сам — быстрый reroute на клиенте).
  Теперь `_stream_settings` для `network==xhttp` пиннит `mode:packet-up` +
  `extra.xmux`(`hKeepAlivePeriod:30`,`maxConnections:"4"`,…) + `sc*` — 1:1 из
  рабочего per-connection конфига ноды (скелет-константа
  `_XHTTP_PACKET_UP_KEEPALIVE`). Наш nginx умеет только packet-up, поэтому
  `auto`-дуплекс всё равно обречён — пинним явно. Флаг `SUB_JSON_XHTTP_KEEPALIVE`
  (hot-reload, дефолт True); OFF = прежнее голое `{path,host}` (мгновенный откат).
  Тесты — `tests/test_xray_json.py::test_xhttp_keepalive_*`. **План эскалации по
  стабильности HAPP** (если keepalive не хватит): observatory interval 5m→1m →
  `SUB_JSON_BALANCER_STRATEGY=leastPing` → убрать xhttp из активного `selector`
  балансера (оставить как fallback). Пока — только keepalive, остальное по решению.
- **Смягчение таймингов полузакрытых соединений (`policy.level 0`).** ⚠️ policy теперь на
  level `"0"` (не `"8"` — на 8 она НИКОГДА не применялась, у нас нет userLevel).
  Хелпер `_policy()` (`panel/xray_json.py`) вместо жёсткой константы. Флаг
  `SUB_JSON_POLICY_RELAX` (hot-reload, дефолт **False** → `_POLICY`-константа
  `uplinkOnly=downlinkOnly=0` (= xray-дефолты 2/5; было 1/1, видео не рвётся)). ON → подставляет
  `SUB_JSON_POLICY_UPLINK_ONLY`/`_DOWNLINK_ONLY` (дефолты 2/5 = дефолты xray;
  `0/0` = не рубить по полузакрытию, держать до `connIdle`) — чтобы idle/
  полузакрытые соединения (видео) не рвались раньше времени. `bufferSize`(16)/`connIdle`(300)/
  `handshake`(10)/`system` — в константе `_POLICY`, через business_settings НЕ настраиваются
  (правятся правкой константы). Влияет на ВСЕХ клиентов JSON-подписки —
  включать наблюдая за INCY. Тесты — `test_xray_json.py::test_policy_*`.
- **Интервал observatory: общий + отдельный для HAPP.** `_observatory_interval(client_kind)`
  (`panel/xray_json.py`) выбирает интервал пинга по типу клиента: HAPP —
  `SUB_JSON_OBSERVATORY_INTERVAL_HAPP` (дефолт `1m`), остальные —
  `SUB_JSON_OBSERVATORY_INTERVAL` (дефолт `5m`, как раньше). HAPP медленнее INCY
  детектит мёртвый outbound и перекидывает трафик → частый пинг = быстрый
  failover (idle-обрывы HAPP). Оба флага hot-reload; пусто у HAPP → фолбэк на
  общий, пусто у общего → жёсткий `5m`. АВТО-резерв БС (`cdn_reserve`) по-прежнему
  форсит `SUB_CDN_OBSERVATORY_INTERVAL` поверх. Тесты —
  `test_xray_json.py::test_observatory_interval_*` / `test_build_profile_happ_gets_happ_interval`.
  Это шаг «5m→1m» из лестницы стабильности HAPP, но точечно для HAPP (INCY/v2raytun — 5m).
- **Таймаут ping-зонда observatory — конфигурируемый (сен-2026, был хардкод `5s`).**
  `_observatory_timeout(ov)` (`panel/xray_json.py`) резолвит `burstObservatory.
  pingConfig.timeout`: пер-пул `server_pools.observatory_timeout` → глобальный
  `SUB_JSON_OBSERVATORY_TIMEOUT` (business_settings, hot-reload, дефолт `5s`) →
  жёсткий `5s`. Инжектится в `_balancer_setup` поверх статики `_OBS_PING`. Под
  ТСПУ/высокий пинг поднять до `10s`, чтобы медленный но живой узел не выпадал из
  балансера. **Только burstObservatory** (leastLoad/random/roundRobin); у
  классического observatory (`leastPing`) поля timeout нет. Единый для всех
  клиентов (в отличие от интервала — у HAPP свой). Пер-пул колонка — как у
  interval (admin: карточка пула → «observatory timeout (пинг)»). Тесты —
  `test_xray_json.py::test_observatory_timeout_*` / `test_build_profile_timeout_*`,
  `test_pool_overrides.py` (observatory_timeout в resolve/normalize).
- **Правила маршрутизации из `core/routing.json` (HAPP-формат) теперь
  уважаются и JSON-подпиской.** `xray_json.load_routing_config()` читает файл
  один раз на подписку (в `build_subscription`) и передаёт в
  `build_profile`, где `_happ_to_xray_rules` транслирует корзины в
  `routing.rules` (порядок Block → **Proxy → Direct** → финальный catch-all
  `tcp,udp → balancer`; Proxy ПЕРЕД Direct — чтобы конкретный ProxySites-домен
  перебивал широкий DirectSites: в Xray `domain:ru` матчит и `seasonvar.ru`,
  поэтому при обратном порядке частный proxy-сайт утекал в директ),
  `_happ_to_xray_dns` — в `dns.servers` (Domestic
  для `DirectSites` со `skipFallback: true`, Remote дефолтом; `DnsHosts`
  → `dns.hosts` против петли DoH-домен ↔ DoH-запрос). **Отказоустойчивость
  DNS (2026-09-24):** `RemoteDNSFallbacks` / `DomesticDNSFallbacks` — списки
  резервных резолверов (DoH-URL или `{type,domain,ip}`), добавляются ПОСЛЕ
  основного соответствующего (xray пробует по порядку). Хосты резервных
  DoH-серверов ТОЖЕ нужны в `DnsHosts`. Пусто/нет полей → прежнее поведение
  (1 remote + 1 domestic). Хелпер `_fallback_addrs`, пример в
  `core/routing.json.example` (Google→Quad9→Cloudflare). NB: Vercel — CDN
  для обхода по SNI/anycast (exit-сторона, `cdn-reserve`), НЕ DNS-резолвер.
  `DomainStrategy` → `routing.domainStrategy`. Fail-soft: файла нет / битый
  JSON / не dict → JSON-подписка собирается со встроенным routing/dns (как
  раньше — dns=`8.8.8.8`, единственное правило `tcp,udp → balancer`).
  **Тюнинг DNS под ТСПУ (2026-09-28) — новые опциональные ключи `routing.json`,
  все пробрасываются в `_happ_to_xray_dns` ТОЛЬКО если заданы (нет ключа →
  поле не эмитится → байт-в-байт прежний вывод):**
  - `DomesticDNSExpectIPs` (список, напр. `["geoip:ru"]`) → каждому Domestic-серверу
    (RU/DirectSites) добавляет `expectIPs`: ответ РФ-резолвера принимается,
    только если IP из ожидаемого набора — отсекает DNS-подмену/отравление ТСПУ.
  - `QueryStrategy` (`UseIP`|`UseIPv4`|`UseIPv6`) → `dns.queryStrategy`; нет ключа
    → дефолт `UseIP`.
  - `DnsServeStale` (bool) → `dns.serveStale`: отдавать протухший кэш, когда
    резолвер недоступен (реже «инета нет» при моргании DNS под ТСПУ).
  - `DnsEnableParallelQuery` (bool) → `dns.enableParallelQuery`: параллельный
    опрос резолверов (быстрее первый ответ).
  - `DnsDisableFallback` (bool) → `dns.disableFallback`.
  - `DnsDisableFallbackIfMatch` (bool) → `dns.disableFallbackIfMatch`: если
    сработало domains-правило (Domestic для DirectSites) — не течь на Remote.
  Bool-флаги принимают `"true"/"1"/true` (`_is_true`). Рекомендованный набор для
  РФ уже в `core/routing.json.example` (`DomesticDNSExpectIPs:["geoip:ru"]`,
  `QueryStrategy:"UseIP"`, `DnsServeStale:"true"`, `DnsDisableFallbackIfMatch:"true"`).
  **ProxySites — на Remote РАНЬШЕ Domestic (окт-2026, боевой баг):** `_happ_to_xray_dns`
  ставит сервер `{address: Remote, domains: ProxySites}` ПЕРВЫМ, до Domestic. Без этого
  `.ru`-домен из ProxySites (заблокированный РКН `seasonvar.ru`/`rutracker.org`/
  `nnmclub.to`/`rezka.ag`) матчил широкий `domain:ru` у Domestic, запрос уходил на
  РФ-резолвер (напр. 77.88.8.8) и **цензурировался — NXDOMAIN, сайт не резолвился
  вообще** (боевой симптом: «nslookup seasonvar.ru 77.88.8.8 → нет записей»). Теперь
  прокси-домены резолвит заграничный Remote → реальный IP → сайт открывается через
  прокси. БЕЗ `skipFallback` (при сбое Remote-ProxySites падает на bare-Remote в конце,
  не на цензурирующий Domestic). Гейт `remotes and proxy_sites and domestics and
  direct_sites` (пересечение возможно только когда Domestic скоуплен доменами; иначе
  bare-Remote и так ловит всё → вывод прежний, backcompat). Discriminator в тестах —
  `skipFallback` (Domestic имеет, ProxySites-Remote нет). Тест —
  `test_dns_proxysites_on_remote_before_domestic`. ⚠️ Чинит РЕЗОЛВ; в Xray-tun РФ-хостед
  прокси-сайт всё равно уходит в direct по `geoip:ru` (роутинг по IP в TUN без домена) —
  это сторона клиента (HAPP-tun роутит по домену и работает; FakeDNS — глобальный рычаг).
- **`FakeDNS: "true"` в `routing.json`** включает полную цепочку fakedns на
  JSON-подписке: `fakedns` pool (`198.18.0.0/15`, TEST-NET) на top-level,
  `"fakedns"` первым в `dns.servers`, `"fakedns"` первым в
  `inbounds[].sniffing.destOverride`, outbound `{tag:"dns-out",
  protocol:"dns"}` + правило перехвата `port:53 → dns-out` первым
  (иначе приложения, шлющие DNS напрямую на 53 порт, ушли бы через balancer
  мимо fakedns). Идемпотентно — повторный `"fakedns"` в `dns.servers` не
  дублируется. Дефолт `FakeDNS: "false"` → никаких fakedns-артефактов, как
  раньше.
- **Decoy VLESS-TCP-REALITY:** первым outbound'ом ради бейджа протокола.
  Добавляется ТОЛЬКО форк-клиентам (INCY/HAPP) — они меряют пинг через
  observatory (decoy исключён из subjectSelector). Vanilla xray (v2raytun)
  через `MeasureOutboundDelay` выкидывает роутинг/балансер/observatory и
  меряет пинг профиля ТОЛЬКО по `outbounds[0]` → decoy уронил бы контейнер в
  n/a, поэтому generic отдаётся без него. Флаги: `SUB_JSON_DECOY_REALITY`
  (**hot-reload, дефолт False** — фейковое подключение убрано как лишний outbound;
  включить обратно можно в админке), `SUB_JSON_DECOY_URI` (реальный reality-endpoint под бейдж —
  из `.env`, дефолт захардкожен в `config.py`; пусто → синтетический на
  127.0.0.1).
- **Порядок серверов «самый свободный первым»:** `server_store.server_load_map()`
  (сумма трафика за `SMART_ROUTING_LOAD_WINDOW_HOURS`=24ч из `device_traffic_snapshots`;
  бывший 30-дневный `monthly_load_map` переименован, окно унифицировано на 24ч, кэш —
  `server_load_map_cached`); `xray_api._resolve_servers` сортирует ВОЗРАСТАЮЩЕ. Влияет и на JSON, и на plain.
- **Файлы:** `panel/xray_json.py` (URI→outbound + сборка контейнеров, все
  константы скелета — `_INBOUNDS/_OBS_PING/_BAL_STRATEGY/_DNS/_POLICY`),
  `xray_api.get_client_links_grouped` (ссылки, сгруппированные по серверу),
  `web.get_subscription` (ветка `sub_format=='json'`, кэш `sub_cache` с
  `fmt/kind`, fail-soft → plain). Таблицы `routing_rules` (kind
  direct/proxy/block), `sub_settings` (key/value `/sub`-заголовков, hot-reload).
- **Открытый вопрос (на форумах xray):** на vanilla-клиентах (v2raytun) пинг
  контейнера = только `outbounds[0]` → упавшее первое подключение показывает
  весь сервер n/a. Конфигом балансера/observatory не лечится (они вырезаются
  при замере). Возможное решение — always-up «якорь» первым outbound'ом
  (механизм `SUB_JSON_DECOY_URI` готов).

### Ночные задачи больше не падают молча + гео через прокси с фолбэком (дек-2026)

**Что вскрылось.** `sihageo-update` падал КАЖДУЮ ночь с начала декабря, а
гео-базы на мастере лежали от **27 октября** — полтора месяца. Причина: в
`/etc/systemd/system/sihageo-update.service.d/proxy.conf` (этого drop-in'а нет в
репозитории — его завели руками когда-то) был прописан `GEO_FETCH_PROXY` на
прокси-ноду, которой давно не существует. Drop-in перебивал `PROXY_URL` из
`.env`, каждая попытка висела 120 с, прогон тянулся ~25 минут и падал. Узнали
случайно — потому что **никакого уведомления о падении не было**.

**Два исправления.**

1. **Гео: прокси основной, прямой путь запасной** (`scripts/update_geo_files.sh`).
   Зеркало/github из РФ периодически блокируют, поэтому прокси остаётся первым;
   но если он не ответил, тот же адрес берётся НАПРЯМУЮ. Плюс
   `--connect-timeout 8` (мёртвая нода отваливается за секунды, а не за 2 мин),
   `TimeoutStartSec=900` в юните (у `oneshot` таймаут старта по умолчанию
   бесконечный) и значение `GEO_FETCH_PROXY=direct` — отключить прокси ТОЛЬКО
   для гео, не трогая `PROXY_URL`.

2. **`sihaalert@.service` — ОДИН алерт-юнит на ВСЕ задачи.** `OnFailure=`
   у упавшего юнита запускает `scripts/unit_failed.py`, который шлёт в
   админ-форум (`ALERTS_TOPIC_CRIT`) имя задачи, `Result=` от systemd и хвост
   журнала. Гейт `UNIT_FAIL_ALERT_ENABLED` (hot, деф. True). Чистая
   `unit_failed.format_unit_failure` (тест=бой) экранирует и имя юнита, и строки
   журнала — туда попадает вывод чужих программ. Подключается **drop-in'ом**
   `onfailure.conf`, сами юниты задач не правятся; второго алерт-юнита под
   конкретную задачу заводить не надо.

2b. **«✅ Задача снова работает» — тот же юнит по `OnSuccess=`** (дек-2026,
   вопрос владельца «разве мне не должно придти сообщение, что исправлено?»).
   Без него было видно только падение, и непонятно, починилось ли. Сторону
   события берём у systemd (`Result=`), а не из двух разных юнитов. Состояние
   сбоя — файл `/var/lib/siha/unit-alerts/<юнит>` (`{since, fails}`;
   `UNIT_ALERT_STATE_DIR` переопределяет): на диске, а не в Redis, чтобы
   пережить перезагрузку. Успешный прогон задачи, которая не падала, выходит
   ДО импорта config/notifications — иначе каждый ночной прогон стоил бы ~2 с
   CPU на поднятие Redis и Telegram-клиента ради «ничего не произошло».
   Чистые `format_unit_recovered` / `next_state` (начало сбоя не сдвигается при
   повторных падениях, в тексте — длительность общим `payment_alerts.fmt_duration`).
   ⚠️ `OnSuccess=` только для `Type=oneshot` по таймеру; у долгоживущего сервиса
   он сработал бы на каждой штатной остановке.
   ⚠️ Доставка проверяется на НЕсуществующем юните (`systemctl start
   sihaalert@test.service` → «🧪 Проверка доставки»): на реальном имени
   здоровой задачи теперь тишина — это не поломка, а смысл фичи.
   ⚠️ Ручную проверку распознаём по `LoadState=not-found` (чистая `is_probe`),
   а НЕ по `Result`: у несуществующего юнита systemd отдаёт `Result=success`
   (дефолт свойства), поэтому первая версия на `systemctl start
   sihaalert@test.service` МОЛЧАЛА, и выглядело это как «алерты не работают».

3. **Гео идёт через ноду ПУЛА, а не через статический `PROXY_URL`.** Прокси-пул
   (`stores/proxy_pool`) выбирает живую ноду и держит её в Redis
   `proxypool:current`; приложение ходило через неё, а bash-скрипт гео — через
   статический `PROXY_URL` из `.env`, т.е. был ВТОРЫМ источником правды. Теперь
   скрипт читает ту же sticky-запись и подставляет её хост в шаблон (креды/порт
   из шаблона, как `proxy_url_for_host`). Нет redis-cli/ключа → шаблон, дальше
   фолбэк proxy→direct.

4. **Пароль прокси больше не виден в `ps`.** Он утёк именно так: `curl --proxy
   "http://user:pass@..."` — командная строка видна в `systemctl status` и
   любому процессу. Теперь прокси отдаётся curl конфигом через stdin (`-K -`),
   direct-попытка идёт с `--noproxy '*'`. `ALL_PROXY` для этого не годится:
   системный `https_proxy` её перебивает (проверено вживую).

**Выкат на проде:** скопировать `sihaalert@.service` в `/etc/systemd/system/`,
разложить `onfailure.conf` (обе строки — `OnFailure=` и `OnSuccess=`) по ночным
юнитам, `daemon-reload`. Проверка — `systemctl start sihaalert@test.service`
(юнита нет → придёт тестовый алерт).

### Роутинг: свои домены и пределы правил (дек-2026, разбор боевого случая)

- **Симптом:** `www.sihavpn.site` на телефоне (HAPP) шёл через заграничную ноду,
  хотя IP российский и `geoip:ru` стоит в `DirectIp`; на ПК (HAPP через XrayTun) тот
  же сайт шёл напрямую.
- **Причина:** `domain:sihavpn.site` лежал в `ProxySites` боевого `routing.json`.
  Там, где клиент ВИДИТ ДОМЕН (мобильный HAPP в TUN — sniffing/fakedns), доменное
  правило срабатывает РАНЬШЕ любого IP-правила, поэтому прокси-правило перебивало
  `geoip:ru`; на ПК домен роутингу не виден → решал IP → direct. Лечение: убрать свой
  домен из `ProxySites` (владелец сделал сам). ⚠️ Это НЕ «`geoip:ru` не работает»:
  на проде `DomainStrategy: IPOnDemand`, гео исправно. Широкий `domain:ru` из
  `DirectSites` наш домен не ловит (он на `.site`) — прямой путь держится на
  `geoip:ru` + литералах `DirectIp` (там же IP мастера `138.16.179.223`).
  `core/routing.json.example` приведён к этому же виду (домен перенесён в
  `DirectSites`, `DomainStrategy` = `IPOnDemand`), чтобы грабля не копировалась на
  свежий инстанс. Правило — в `CLAUDE.md` (блок «Порядок `routing.rules`»).
- **Разные direct-списки у основного и резервного подключения ОДНОГО контейнера —
  НЕВОЗМОЖНЫ.** Запрос владельца: «у основного direct = сайт1,2,3, у резервного —
  только сайт3; переключились на резерв → работают свои правила». Проверено по
  Xray-docs `config/routing.md` и докам HAPP/INCY/v2raytun: `routing.rules` — ОДИН
  массив на конфиг, правило ВЫБИРАЕТ outbound/balancer, обратного условия («какой
  outbound выбрал балансировщик») в `RuleObject` нет; у балансировщика только
  `selector`/`strategy`/`fallbackTag` (куда уйти, когда весь селектор мёртв) — это
  одно правило, а не второй набор direct. Выразима лишь ИНВЕРСИЯ («жив основной →
  туннель, умер → direct»), т.к. «живость» freedom-outbound'а observatory не мерит.
  Клиентских расширений нет: INCY отдаёт наш full-config ядру почти без изменений,
  HAPP у JSON-подписки блокирует ручные routing-профили, v2raytun вклеивает наши
  `outbounds`/`routing` в свой шаблон; `routing.script` (Lua) — файл на устройстве,
  ни один клиент его не доставляет. **Рабочая альтернатива (уже есть):** свой набор
  правил = отдельный КОНТЕЙНЕР — обход (`BYPASS_ROUTING_REF` → `routing_bypass.json`)
  и пер-пул `server_pools.routing_ref`. Т.е. «не включён БС → общие правила, включил
  БС → свои» работает; автофейловера НАБОРА ПРАВИЛ нет (observatory внутри контейнера
  меняет только outbound). Кода не добавлялось — только настройка.

### Per-app split tunneling (INCY-Android)
- **Что:** INCY-Android умеет включать/выключать VPN для отдельных
  приложений (per-app split) по заголовкам подписки — специальный
  протокол клиента поверх Xray, `docs/apps/incy/app-management.md:264`.
  HAPP аналог тоже есть, но требует Provider ID (лимит 20 устройств на
  бесплатном тарифе happ-proxy.com) — поэтому HAPP-путь пока не заводим.
  v2raytun/iOS не поддерживают вовсе.
- **Как:** три ключа в `sub_settings` (hot-reload через Redis pub/sub, как
  остальные `/sub`-заголовки):
  `per_app_enable` (0/1) → header `per-app-proxy-enable`;
  `per_app_mode` (bypass|proxy) → `per-app-proxy-mode`;
  `per_app_list` (CSV) → `per-app-proxy-list`. Заголовки уходят ТОЛЬКО
  UA=incy, и только если `per_app_enable="1"` И список непустой (иначе
  пользовательские настройки не трогаются). `per_app_list` в админке —
  `<textarea>` (`DEFAULTS[...]["kind"] = "textarea"`, отрендеривается по
  `kind` в `admin_dashboard.js::loadSubSettings`).
- **Нормализация ввода:** `sub_settings._normalize_value` перед записью
  в БД: enable → «0/1/пусто», mode → «bypass/proxy» (fallback на bypass),
  list → CSV из package names по regex `^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$`;
  дубли/невалидные токены/строки-разделители/кириллица/spaces выкидываются
  молча. Гарантирует, что в header value не попадут `\r\n`/non-ASCII —
  иначе весь `/sub` уронится. Unit-тесты в `tests/test_sub_settings.py`.
- **Что применяется на клиенте:** при следующем pull'е подписки INCY-Android
  ЗАМЕНЯЕТ пользовательский список нашим (если enable="1"). Пусто/enable="0"
  не отсылаем — не трогаем пользователя.

### Уведомления: спам-фикс `balance_stopped` + nudge-механика
- **Спам-фикс** (`workers/notify_balance.py::_ref_key_for`): раньше при
  `days_left == 0` использовалась `ref_key = today` — каждый день, пока
  баланс < daily_cost, юзер получал «Подписка остановлена» → фактический
  спам. Теперь для `days == 0` `ref_key = f"stopped-{subscription_stopped_at.date()}"`
  → один пуш на весь период стопа, до следующего пополнения+возобновления
  (после `payments.apply_payment_status` `stopped_at` обнулится и
  переустановится при новом стопе → новый ref_key → новое сообщение).
  Legacy юзеры без `stopped_at` (NULL) → fallback на today: cadence
  нормализуется при следующем списании.
- **Nudge** (`workers/notify_nudges.py`, systemd `sihanotify-nudges.timer`
  в 11:15, раз в 14 дней). Три follow-up сценария:
  * `has_balance`: устройств 0, `balance ≥ MIN(price_per_day)` активных
    публичных тарифов → «попробуй, у тебя уже есть баланс»;
  * `no_balance`: устройств 0, `balance < min` → «позови друга (реф-бонус
    из `config.REFERRAL_FIRST_TOPUP_BONUS_RUB` + `REFERRAL_REVSHARE_PERCENT`,
    оба через business_settings.json hot-reload) или пополни»;
  * `stopped`: устройства есть, `subscription_stopped=TRUE` и
    `stopped_at ≤ NOW() - 2 days` (иначе конфликт с one-shot `balance_stopped`).
- **Cadence** — `ref_key = f"nudge-YYYY-fXX"`, где XX = порядковый номер
  14-дневного слота от начала года (`(day_of_year - 1) // 14`). Дедупликация
  в `notification_log(user_id, kind, ref_key)` подавляет повторы внутри слота
  → воркер можно запускать каждый день, а фактически юзер получит один пуш
  раз в 14 дней. Автостоп по устройству/пополнению — через уменьшение выборки
  (`GROUP BY … HAVING`); отдельного opt-out флага нет.
- **Тексты** — через `bot_content` (ключи `nudge_has_balance_tg`/`_subj`,
  `nudge_no_balance_tg`/`_subj`, `nudge_stopped_tg`/`_subj`), правятся из
  админки. Fallback — константы `_NUDGE_*` в `stores/notifications.py`.
- **Каналы**: `notify_user(category="promo")` — TG → email fallback (промо-
  email подавляется `ENABLE_PROMO_EMAILS=false`) + колокольчик в ЛК через
  `notifications_store.notify_nudge_inapp` (`expires_at = NOW() + 14 days`,
  чтобы старый nudge истёк к следующему слоту).
- **Тесты**: `tests/test_notify_nudges.py` — юниты `_ref_key_for`
  (спам-фикс), `_fortnight_ref_key` (cadence), рендер шаблонов трёх
  сценариев + динамический реф-бонус.

### Инфра-модель: display_name, пулы↔серверы, домены на сервер
- **`servers.display_name`** (VARCHAR(255) default '') — отображаемое имя для
  JSON-контейнера (fallback: name → #id); datalist-автокомплит в админке.
- **Пулы ↔ серверы двунаправленно:** `server_store.get/set_server_pools`,
  `list_servers` отдаёт `pool_ids/pool_names`, `list_pools` — `server_ids/
  server_names`. Членство редактируется и в карточке сервера, и в редакторе
  пула (фильтр + режимы «все / не выбранные» + панель выбранных).
- **Домены на сервер:** `domain_pool.server_id` (NULL = глобальный, иначе
  привязан к серверу; `domain_store.list_global` / `list_server_domains`).
  `inbound_host_overrides` — per-inbound host из пула (+ url_params, port
  hopping). В UI выбор доменов/IP скоупится на inbound'ы этого сервера;
  inbounds показаны в карточке сервера со сворачиванием по серверам.

### Лендинг (главная) — редактируемый через админку

Публичная главная (`GET /`, `api/web.py`) — полноэкранный лендинг, собирается
из **`landing.json`** (`stores/landing_store.py`, вне git; fallback
`landing.json.example`; в `config_files.EDITABLE` — правится и как raw JSON, и
удобными формами). Секции: hero (+бегущая строка), статистика, три шага,
локации (по умолчанию `visible:false`), российские сервисы, преимущества,
приложения, тарифы, FAQ, футер. Каждая секция — `visible` + карточки (порядок =
порядок в массиве). **Тарифы** рендерятся из БД (`get_plans`, публичные,
`bypass.plan_price_label`), **приложения** — из `apps.json`
(`_landing_app_cards`); в landing.json только их заголовки. `landing_store.load()`
= deep-merge пользовательских значений поверх дефолтов (никогда не падает).
Рендер: `_landing_sections_html` + шаблон `_LANDING_SHELL` (собственная
sticky-навигация, не `_doc_page`). Форма входа/регистрации (email + Telegram)
сохранена. Анимации лёгкие, уважают `prefers-reduced-motion`. Тесты —
`tests/test_landing_render.py`.

**Админ-CMS:** вкладка «Лендинг» (`frontend/admin_dashboard.html` +
`admin_dashboard.js` → `loadLanding/saveLanding`). API (`api/admin/content.py`):
`GET/POST /admin/api/landing` (весь конфиг), `POST /admin/api/landing/upload`
(картинка карточки через base64, без python-multipart; ≤512 КБ; сохраняется в
`frontend/files/landing/`, отдаётся `GET /media/landing/{name}` из `web.py`).
Правки видны на сайте сразу (landing.json читается на каждый запрос).

**Бренд:** единый анимированный SVG-логотип `_logo_svg()` + `/favicon.svg`
(`_FAVICON_SVG`), шапка сайта/ЛК/doc-страниц. Аватар бота меняется вручную в
@BotFather (из кода недоступно).

**Вход через Google (GSI):** флаг `GOOGLE_CLIENT_ID` (config, `_env`, публичный —
в `.env`; пусто → кнопка скрыта, эндпоинт «не настроено»). Кнопка Google Identity
Services в модалке входа лендинга (`google_html`/`google_script`, callback
`onGoogleCred`). Бэкенд `POST /api/auth/google` (CSRF-exempt, pre-auth): проверяет
id_token по публичным сертификатам Google (PyJWT + `PyJWKClient`, без google-auth),
aud=GOOGLE_CLIENT_ID, iss=accounts.google.com, email_verified; затем
`users_store.create_or_get_google_user` (по google_id → по email/canonical →
создать; бонус не начисляем) и ставит сессию. CSP расширен на
`accounts.google.com` (script/connect/frame-src). Требует egress на
`www.googleapis.com` (JWKS). Google Cloud OAuth Client (Web) настраивает
владелец: origin `https://sihavpn.site`.

## Оплата только на сайте (комплаенс Telegram ToS §6.2, `PAY_SITE_ONLY_ENABLED`)

Telegram ToS §6.2: цифровые товары/услуги **внутри бота/Mini App** нельзя
проводить через сторонние платёжки (только Telegram Stars). Флаг
`PAY_SITE_ONLY_ENABLED` (hot, business_settings) включает вынос продажи **из
Telegram на сайт**.

**⚠️ ДЕФ. FALSE (ноя-2026): биллинг оставлен КАК РАНЬШЕ.** Павел Дуров официально
заявил, что правило Stars-only **НЕ касается VPN-ботов в авторитарных странах**
(«VPN bots in authoritarian countries are exempt… can take any payment»). Для
sihavpn (РФ) комплаенс-давления НЕТ, поэтому оплата остаётся доступна в боте и
Mini App как прежде. **Весь механизм ниже (бот/Mini App/сайт, гейт `has_paid`,
детект Mini App, вход по ссылке) РАБОЧИЙ и ОСТАВЛЕН под флагами на будущее** — если
освобождение отменят или для других рынков: включить = `PAY_SITE_ONLY_ENABLED=true`
в Админка → Файлы (мгновенно, без деплоя). Ниже описано поведение ПРИ `=true`.

**Гейт ПЕР-ЮЗЕР по `has_paid`:** эффективное «только на сайте» =
`payments.site_only_for_user(flag, has_paid)` = `flag AND NOT has_paid`. Платившим
(`payments.user_has_paid` = `EXISTS payments confirmed`, индекс `idx_payments_user`
→ дёшево) оплату в боте/Mini App НЕ прячем — первое пополнение новичок делает на
сайте, после него бот+Mini App открываются. Чистая `site_only_for_user` (тест=бой);
боевые места зовут её через хелперы `bot._site_only_topup(uid)` /
`notifications._site_only_topup(uid)` (fail-soft → на сайт). Ручные/бонусные
начисления «платил» НЕ считаются (только реальные Platega-платежи). ⚠️ Комплаенс:
выигрыш скромный (ревьюер может 1 раз оплатить на сайте и стать has_paid), но
свежие неплатившие ревью-аккаунты видят только сайт.

**Бот (серверно, надёжно):** все точки пополнения НЕПЛАТИВШЕГО уводят на ЛК НА
САЙТЕ, платёж внутри бота не создаётся (платившему — обычный внутри-бот флоу):
- `balance_kb` — кнопка переименована «🖥 Пополнить на сайте»;
- `cb_balance_topup` (`bal:topup`, в т.ч. из `cmd:topup`) → `topup_site_only`
  (bot_messages, редактируется в админке) + `_site_topup_kb(url)` с magic-ссылкой;
- `_create_topup_and_send` — **единый choke-point**: при флаге НЕ зовёт
  `payments.create_payment`, показывает ссылку на сайт (defense-in-depth —
  покрывает пресеты/кастом-сумму/FSM/квик-кнопки);
- `_insufficient_balance_kb(required, balance, site_url=…)` — при флаге одна
  URL-кнопка на сайт вместо `bal:topupset`-пресетов (экран нехватки баланса при
  добавлении подписки);
- уведомления о низком балансе (`notifications._topup_inline_kb`) — одна кнопка
  «Пополнить на сайте» (`callback bal:topup`), без `bal:topupset`.
- Ссылка = `bot._entry_token_url(uid, reuse=True, anchor="#topup")` —
  переиспользует активный `entry:user:{uid}` (не ротирует токен «Личного
  кабинета»), иначе минтит как `act_cabinet`; хост — `_lk_base_url` (edge/CABINET).

**Mini App (ЛК внутри Telegram, клиентский детект):** `/tgapp`-лоадер при наличии
`tgWebAppData` ставит `sessionStorage['siha_ctx_tg']='1'` (пер-webview, переживает
`replace→/cabinet`, НЕ течёт в обычную вкладку браузера — в отличие от
cookie/localStorage). Кабинет получает `pay_site_only_js`/`bot_url`; JS
`PAY_HIDE = PAY_SITE_ONLY && IS_MINIAPP` → кнопка «Пополнить» переименована «На
сайте», `openTopupModal()` короткозамыкает на `#paysite-modal` («пополнение на
сайте» + кнопка «Открыть бота» = `BOT_URL`). Платёжная модалка/`createTopup` в
Mini App не открываются.

**Сайт (обычный браузер / in-app browser):** `siha_ctx_tg` не стоит → `PAY_HIDE=false`
→ пополнение работает как раньше (`/api/payment/create` не трогали). In-app browser
Telegram показывает САЙТ (не Mini App) — это легальный «вынос», оплата там остаётся.

Тесты: `test_notify_topup_kb` (site-only ветка `_topup_inline_kb`),
`test_bot_menu_ux` (`_insufficient_balance_kb` обе ветки). Легаси-тесты нуджей
пинят флаг False (`_fake_config`). ⚠️ Нюанс комплаенса: вынос СНИЖАЕТ, но не
обнуляет риск (строгое чтение вяжет бота как воронку); Stars параллельно —
отдельная задача, не сделана.

## Вход по ссылке из подписки (`SUB_LOGIN_LINK_ENABLED`) + привязка Google из ЛК

Цель: кнопки карточки подписки (Сайт/Поддержка/Бот у INCY/HAPP/v2raytun) ведут не
на боты, а на САЙТ, где юзер попадает в СВОЙ ЛК. Флаг `SUB_LOGIN_LINK_ENABLED`
(hot, деф. False).

- **Кнопки → лендинг** (`api/web._build_sub_response`): при флаге `support-url`/
  `profile-web-page-url`/`announce-url` = `CABINET_BASE_URL` (лендинг `/`). Новые
  ссылки подхватываются на следующем /sub-рефреше. OFF → прежние кнопки на боты.
- **Лендинг `/` уже = страница входа** (переиспользуем, НИЧЕГО нового не строим):
  cookie жив → 302 `/cabinet` (СВОЙ ЛК, бесшовно); иначе форма входа — «Войти через
  Telegram» (открывает бота → `act_cabinet` шлёт magic-ссылку, вариант «через бота»,
  без кода-спама), Google (GSI), email+пароль. Чат поддержки — виджет на странице.
  ⚠️ **Ссылка НЕ авторизует** (no auto-login): никакого токена в кнопке → утечка
  конфига не даёт доступ к ЛК (доступ только по входу). Поэтому ротируемый
  `/s/{token}` и пер-аккаунт-тайлоринг НЕ делаем — лендинг уже закрывает задачу,
  а токен к публичному входу добавил бы enumeration-поверхность без пользы.
- **Привязка Google из ЛК** (`POST /api/auth/link_google`, авторизованный, CSRF
  штатный): безопасный путь привязать Google к ТЕКУЩЕМУ аккаунту (владелец доказан
  сессией, НЕ ссылкой) — для TG-only/non-gmail как резервный вход. google_id не
  должен принадлежать другому аккаунту (иначе отказ). Модалка в ЛК (`google_link_block`
  в `_render_cabinet`): GSI-кнопка, показывается раз в сессию, если google ещё не
  привязан (`has_google`) и GSI настроен (`google_client_id`). ⚠️ НЕ авто-привязка
  при анонимном входе (это был бы вектор захвата TG-аккаунта). Авто-привязка по
  email (`create_or_get_google_user`) для gmail-аккаунтов и так работает при логине.

## Platega: статус Disputed + идемпотентность начисления (ноя-2026)

Platega с 3 ноября шлёт новый статус **Disputed** (по платежу открыт спор; сумма
замораживается на их стороне). Разрешение: обратно **Confirmed** (в нашу пользу)
либо **Chargebacked** (деньги вернули клиенту). Требование Platega: повторный
Confirmed по уже обработанному заказу **не должен** начислять второй раз.

- `payments.STATUS_DISPUTED="disputed"` + маппинг `DISPUTED`→него. **Дефолт
  неизвестного статуса оставлен `pending`** (иначе реконсайлер `WHERE
  status='pending'` перестал бы опрашивать платёж — регресс).
- Новая колонка `payments.disputed_at TIMESTAMP` (migrate). Disputed фиксируется
  **ОТДЕЛЬНОЙ колонкой**, `status` НЕ меняется — иначе (а) спор по `pending`
  заблокировал бы первое начисление, (б) спор по `confirmed` при возврате в
  Confirmed задвоил бы. `disputed_at IS NOT NULL` + `status` вместе = «в
  споре/заморожено».
- Обработка — в `payments.apply_payment_status` (её зовут И webhook, И
  реконсайлер → один путь): `DISPUTED` → ставит `disputed_at`+meta, баланс/статус
  не трогает, return; `CONFIRMED` → снимает `disputed_at` (разрешение в нашу
  пользу, баланс не трогаем — уже начислен); на chargeback webhook тоже снимает
  `disputed_at`.
- **Идемпотентность** — чистая `payments.credits_balance(current, our)` =
  `current=='pending' and our=='confirmed'` (тест=бой: именно она гейтит
  `add_balance`). Повторный Confirmed по не-pending → noop, второго начисления
  нет. Тесты — `tests/test_payment_disputed.py`.
- ⚠️ Деплой: нужна миграция (`sudo systemctl start sihamigrate`) из-за
  `disputed_at`.

**Заморозка аккаунта на время спора (`users.is_frozen`/`frozen_at`).** Disputed
бывает только у Confirmed-платежа (клиент пополнил → позже открыл спор через
банк/поддержку Platega). На время спора замораживаем аккаунт:
- **Решение** — чистая `payments.dispute_effect(our_status, was_disputed,
  other_open_disputes)` → `freeze`/`unfreeze`/`none` (тест=бой). Операции —
  `stores/dispute.py` (`freeze_account`/`unfreeze_account`/`count_open_disputes`/
  `user_device_ids`). Вебхук: DISPUTED → freeze; CONFIRMED по бывшему-в-споре
  платежу без других открытых споров → unfreeze; Chargebacked → заморозка
  остаётся (решает админ).
- **Эффект заморозки** (user-level гейт, биллинг-состояние подписок НЕ трогаем →
  на разморозке всё как было): `/sub` отдаёт lifeline с announce
  «🧊 доступ заморожен» (`_SUB_FROZEN_ANNOUNCE`, рядом с chargeback-ban-гейтом,
  флаш кэша при заморозке/разморозке → VPN отваливается/возвращается сразу);
  **биллинг пропускает** (`AND NOT is_frozen` в `_BULK_BILLING_SQL` и месячном
  `bypass_billing`) — не списываем за время спора; `maybe_resume_subscription`
  не воскрешает (ранний guard); в ЛК/на сайте заблокированы денежные действия
  (`_is_user_frozen` в `/api/payment/create`, `/api/device/add`), в боте — тоже
  (`_user_is_frozen` в точках add_device).
- **Уведомления:** юзеру — `notify_dispute_frozen` (TG+email «доступ заморожен») и
  `notify_dispute_unfrozen` («восстановлен»); админу — alert в
  `ALERTS_TOPIC_CHARGEBACK` на Disputed и (как раньше) на Chargebacked
  («блокировать или нет» = заявка на бан).
- **Админка:** чип «Заморожен (спор)» + кнопка «разморозить»
  (`POST /admin/api/user/dispute_unfreeze` → `dispute.unfreeze_account` + флаш
  кэша). Ручной «заморозить» не нужен (ставится авто-вебхуком).
- ⚠️ Нюанс: заморозка user-level, VPN off для ВСЕХ подписок юзера, даже если
  спор по старому платежу. Это осознанный анти-абьюз (кто открыл спор, не
  пользуется, пока он идёт); обратимо (Confirmed/админ). Тесты — `dispute_effect`
  в `tests/test_payment_disputed.py`.

## Стартовый промпт для нового чата

> Привет! Я работаю над проектом **SihaVPN** (биллинг и ЛК VPN на 3x-ui).
>
> **Первым делом — прочитай файл `HANDOFF.md` в корне репозитория** (`/home/user/vpn-billing/HANDOFF.md` локально / в репо в main). Он описывает: стек, актуальную БД-архитектуру (компактный user_id, sequence, identity_history, canonical_email UNIQUE), критичную бизнес-логику (реферальная система v2 с двумя режимами, эшелонированный антифрод email, ACID merge, 7-дневное окно reactivation), правила разработки и текущий roadmap.
>
> Part 1 (C.0–C.5) и Part 2 (П.1–П.14) закрыты, беклог 8.1 и 8.2 сделаны. Новый эпик пока не определён — жди инструкций. Если по спецификации что-то непонятно — спрашивай через `AskUserQuestion`, никаких «на глаз».

## Текущее состояние (на момент handoff)

- **Все REG-001..REG-049 в main, задеплоены на прод, smoke-тесты Мухаммад прогнал успешно.**
- **БД:**
  - `scripts/compact_user_ids.py` уже выполнен — user_id 1..N, sequence `users_user_id_seq` MINVALUE 1.
  - `users.canonical_email UNIQUE` — constraint добавлен вручную после `scripts/backfill_canonical_email.py` (дубликатов не найдено).
  - `blacklisted_domains` — таблица создана, seed популярных temp-mail доменов залит (`scripts/seed_blacklisted_domains.sql`).
  - `identity_history`: backfill сделан при миграции + runtime-механизмы (`remember_identity` inheritance + UPSERT).
  - 4 колонки рефералки v2 в users (`referral_first_device_bonus_given`, `referral_first_topup_bonus_given`, `referral_activated_notified`, `referral_revshare_total`).
- **Прод-окружение**:
  - `disposable-email-domains==0.0.110` установлен в venv.
  - `email_rules.json` в корне рядом с `.env` (редактируется через админку → Файлы).
  - `PROMO_MODE=false` по умолчанию — стандартная рефералка (welcome 25₽, activation-notify, CPA first_topup, RevShare 3%). Переключение на маркетинговый режим — через .env + рестарт sihaweb/sihabot/sihaadmin.
- **Ключевые тестовые прогоны Мухаммадом**:
  - REG-040/041/042: display_name, логи привязок, разделение TG/email бонусов.
  - REG-043..048: рефералка v2 в обоих режимах, антифрод повторного CPA, `?ref=` в email-flow, PII-маскировка.
  - REG-049: канонизация gmail-dots/plus/aliases блокирует дубликаты, disposable-lib блокирует mailinator/tempmail, аналитика доменов в админке.

**Следующий шаг:** эпик «Глобальный рефакторинг логики тарифов, пулов серверов
и нод» **стартовал** — в проде уже блок «Подписка v2» (HWID, телеметрия,
гео-файлы, JSON-подписка, display_name/пулы↔серверы/домены-на-сервер; см.
одноимённый раздел выше). Ручные infra-задачи (siha user, S3/PROXY в credstore,
host-key бэкап) остаются официально отложены.

**Поверх REG-001..060 в проде также:** Part 1 (C.0–C.5 админка) + Part 2
(П.1–П.14: i18n, in-app уведомления, промокоды, Smart Routing + приватные
тарифы, Bearer-auth + anti-share, bulk traffic), беклог 8.1/8.2/8.3 (Smart
Routing v2), плюс блок «Подписка v2» (HWID / телеметрия / гео / JSON-подписка /
инфра-модель). Детали — в `ROADMAP.md` и разделах выше.

## Обход/БС через CDN (Phase 5, ветка `claude/yandex-cdn-xhttp-bypass-2z34ro`)

Эпик «тариф с обходом блокировок через CDN» (XHTTP+padding, `OPTIONS→POST`).
**Схема (проверена вживую, Yandex CDN):** клиент → CDN(`cdn.siha.one`) →
origin-мост в РФ (nginx `OPTIONS→POST` + xHTTP-инбаунд `from-cdn`, path
`/api-test`, packet-up+padding) → VLESS+WS+TLS на **существующий WS-канал**
exit-ноды (bridge-UUID) → интернет. Origin поднимается `appaz-vpn/deploy.sh
ROLE=bridge`; инбаунд `from-cdn` живёт в 3x-ui → биллинг добавляет клиентов через
API как на обычных нодах.

**N-HWID для месячных (обход):** подписка на N человек → до N уникальных hwid на
устройство-подписку (cap=`devices.user_count`), таблица `device_hwids`
(device_id,hwid,first_seen,app/os/model, PK(device_id,hwid)). Enforce в `/sub` —
`web._hwid_gate`: подневные тарифы = прежний одиночный TOFU по `devices.hwid`;
месячные = N-слотов через `device_hwids` (device_id,hwid,first_seen; FK→devices
ON DELETE CASCADE; создаётся в Phase-5 блоке migrate.py) — атомарный INSERT под
cap (`WHERE count<cap`), метаданные app/os/model НЕ пишем (их нет в таблице —
иначе INSERT падал и gate уходил в fail-soft «разрешить», лимит не работал →
на 2-местной пускало 3-е). Раньше жёстко 1 hwid → 2-е устройство на 2-местной
подписке не пускало. Тесты — `tests/test_hwid.py` (gate daily/monthly). **Показ квоты при
покупке:** кнопки выбора тира (бот `_tier_button_label`, ЛК `_tierOptionLabel`)
теперь «N чел. · X₽/мес · Y ГБ» (Y = `tier_quota_gb`; 0 → «без лимита»).
**Шкала квоты бонус-устройства (2026-09).** У пробного (is_bonus) обход-устройства тоже
есть квота на origin, но шкала не рисовалась: `bypass_quota_usage`/`_map` фильтровали
строго по `is_bypass`, а фронт ЛК в ветке `is_bonus` не читал `QUOTA_MAP` (короткое
замыкание перед `is_bypass`-веткой). Теперь backend включает `is_bonus`-устройства
(`is_bypass OR is_bonus`), а ЛК (список + модалка) и бот (`_device_view_text`) показывают
«X из Y ГБ» и для бонусных.

**Модель БД (аддитивно, `migrate.py`):** `plans`(`billing_period`,`is_bypass`,
`built_in_reserve`,`cdn_standalone`,`data_quota_gb`,`price_tiers`,`quota_tiers`),
`servers`(`is_origin`), таблица `device_hwids`,
`devices`(`expires_at`,`data_quota_gb_bonus`,`user_count`), таблицы `cdn_fronts`,
`device_hwids`. Флаг-мастер `SUB_CDN_ENABLED` (дефолт **off** → полный паритет с
прода). Тунаблы скорость/квота/имена — `business_settings` через
`stores/bypass_settings.py` (без хардкода). ⚠️ Сетка ЦЕН месячного тарифа — с окт-2026
ТОЛЬКО из `plans.price_tiers` (`bypass.effective_tier_prices`, без фолбэка на
business_settings `BYPASS_TIER_PRICES`).

**Чистая логика (готова, покрыта тестами):** `stores/bypass.py` (сетка цен,
скорость `5+2.5·(N−1)`, N-HWID TOFU, `pick_front` стики, `exit_path`,
`build_cdn_ctx`/`sub_cdn_ctx`, месячный `next_monthly_expiry`/
`monthly_renewal_decision`, `effective_quota_gb`); `panel/xray_json.py`
(`build_cdn_outbound`, `build_profile(cdn_reserve=)` АВТО-резерв через
`fallbackTag`, `build_standalone_cdn_profile` СВОБОДА, `build_subscription(cdn_ctx=)`
— обходные записи всегда внизу). Подневный `_BULK_BILLING_SQL` исключает
`billing_period='month'`.

**Проводка `/sub` (сделано):** `api/web.get_subscription` (JSON-ветка) строит
`cdn_ctx` через `bypass.sub_cdn_ctx` (uuid клиента = `device_id`; фронт —
`cdn_fronts_store.list_fronts`+`pick_front`) и передаёт в `build_subscription`;
чистый БС-тариф (пустой `j_filter`) отдаёт одну СВОБОДА-запись. Всё за
`SUB_CDN_ENABLED` (off = байт-в-байт как раньше).

**Провижн + is_origin (слайс 1, сделано):** клиент на `from-cdn` провижнится
БЕЗ нового API-кода — `client_uuid == device_id` (device_service), поэтому если
origin-сервер (is_origin) добавлен в `plan_servers` bypass-тарифа, обычный
`add_client_to_all_servers` кладёт клиента на его единственный инбаунд `from-cdn`
с uuid=device_id (совпадает с `sub_cdn_ctx`). `server_store.origin_server_ids` +
`bypass.strip_origin` убирают origin из «нормальных» контейнеров `/sub` (мост
виден только как СВОБОДА). Пусто, если мостов нет → no-op (parity).

**Месячный воркер (слайс 2, сделано):** `workers/bypass_billing.py`
(`sihabypass.timer`, 05:00) — устройства `billing_period='month'`: renew/expire/keep
по `bypass.plan_monthly_actions` (чистая, тест=бой) + `expires_at` + hard-stop
(`is_paused`+bulkDisable) + re-enable продлённых. Флаг `BYPASS_BILLING_ENABLED`
(dry-run по умолчанию, отдельно от `SUB_CDN_ENABLED`). systemd
`scripts/systemd/sihabypass.{service,timer}`.

**Сброс трафика + перенос пакета (Вариант A, сделано):** при renew (=начало
нового оплаченного месяца, якорь `expires_at` = день активации, длину месяца
клампит `next_monthly_expiry`) `_reset_and_carry` СНАЧАЛА читает used на origin
(`get_client_traffics`), считает перенос `bypass.carry_bonus_gb(used_gb, base_gb,
bonus)` = `max(0, bonus − max(0, used − квота))` (квота бесплатная/обновляется;
докупка тратится только сверх квоты и переносится ПОКА НЕ израсходуется; неисп.
квота НЕ переносится — used 19/квота 20/пакет 3 → перенос 3; used 21 → 2), пишет
`data_quota_gb_bonus=new_bonus`, ПОТОМ remove+add на origin (обнуляет счётчик) с
`totalGB=квота+перенос`. Панельный автосброс держим «Никогда». Бекенд-статистика
(30/60д, lifetime) не страдает — `traffic_collector` reset-safe (падение счётчика
= дельта берётся как текущее значение, не отрицательное). Мелочь: трафик за
<1ч между последним снапшотом и сбросом теряется из статистики (приемлемо).
Тесты — `tests/test_bypass.py::carry_*`.

**Квота + докупка (слайс 3, сделано):** `add_client_to_all_servers(..., limits=)`
проброшен через create-путь (`_client_payload*`/`_v32_add`/`_v32_sync_attachments`)
с None-дефолтами (паритет). `device_service.add_device` для `is_bypass`+
`SUB_CDN_ENABLED` передаёт `bypass.bypass_limits(data_quota_gb)` = `{totalGB=(квота+
докупка) байт (hard-stop), limitIp=0 (xHWID, не IP)}`. **Квота применяется ТОЛЬКО
на origin-мосту (`is_origin`)** — `add_client_to_all_servers` фильтрует лимиты
через `xray_api._limits_for_server(limits, is_origin)` (тест
`tests/test_limits_for_server.py`): на обычных нодах набора (exit'ы АВТО-резерва,
прямые ноды тарифа) totalGB НЕ ставим, иначе прямой трафик съедал бы обход-квоту
и клиент вставал на hard-stop (жалоба: «на серверах без флага origin ограничения
по трафику быть не должно»). **Per-тир override квоты (`plans.quota_tiers`):**
базовая квота устройства = `bypass.tier_quota_gb(user_count, quota_tiers,
data_quota_gb)` — если для числа пользователей задан override (>0), берётся он,
иначе общая `data_quota_gb` (напр. общая 20 ГБ, а для 2 чел. — 25). Провижн-квота
считается через общий `device_service._bypass_add_limits(plan, user_count)` во
ВСЕХ путях (add_device / debug / смена тарифа / докупка). **Ротация ключа
(«обновить ключ», `update_device_key`) — тоже передаёт квоту** через
`device_service._rotate_bypass_limits(...)` → `update_client_uuid_on_all_servers(limits=…)`
(тест `tests/test_rotate_limits.py`). Раньше ротация (v3.2 = delete+recreate) пересоздавала
клиента БЕЗ limits → totalGB=0 (безлимит), квота устройства терялась (боевой баг «после
обновить ключ лимит бесконечный»); включает и докупленный бонус, чтобы не потерять его.
⚠️ Известный узкий зазор: **retry-mesh** (`xray_pending_ops`, op `update_uuid`/`add`) при
повторе после сбоя origin-сервера пока пересоздаёт БЕЗ limits (в строке op нет квоты) — редкий
кейс (нужен транзиентный сбой именно origin в момент ротации); чинится следующим
add/reprovision. Отдельная задача — прокинуть limits и в retry (recompute по email либо
колонка в op). **IN-PLACE ротация (флаг `SUB_ROTATE_INPLACE`, hot-reload, дефолт off) —
решает и сброс трафика:** вместо delete+recreate меняем креды у СУЩЕСТВУЮЩЕГО клиента через
`clients/update/{email}` (`xray_api._v32_rotate_credentials`): `id`→новый UUID + перегенерим
`password` (Trojan) и `auth` (Hysteria2) → старый ключ мёртв по ВСЕМ протоколам; при этом
totalGB/limitIp/enable/subId и **email-keyed счётчик трафика СОХРАНЯЮТСЯ** (email при ротации
не меняется), т.е. потраченный трафик не обнуляется — сброс только месячным `bypass_billing`
(так и было раньше). Гарантия отзыва: после update перечитываем инбаунды и проверяем
`_rotate_propagated` (новый UUID есть в `settings.clients`, старый снят); **если панель обновила
«сущность», но не переписала инбаунды, или update упал — авто-фолбэк на delete+recreate**
(тогда работает limits-путь выше). На in-place-пути limits не нужны — totalGB сохраняется.
**Payload ЛЮБОГО `clients/update` (ротация, flow sync, enable/disable-фолбэк) — только через
`xray_api._client_update_payload`** (канонический набор полей UI 3.2.5), НЕ `dict(client_obj)`:
`clients/get` отдаёт `allowedIPs` строкой, а update ждёт `[]string` → панель отвечает HTTP 200
`success=false` «cannot unmarshal string into … .allowedIPs» (сен-2026: добавил ноду в тариф →
resync занёс её в `assigned`, на каждом ручном `/sub` attach к инбаундам проходил, но flow sync у
УЖЕ существующего клиента падал → ссылка с этой ноды не отдавалась; самоизлечивалось лишь когда
очередной `/sub` заставал клиента отсутствующим и пересоздавал начисто — `_v32_add` ставит flow при
СОЗДАНИИ, минуя баг. `/sub` очередь повторов НЕ использует. Тот же баг раньше чинили только в ротации).
**Осталась НОДА-специфичная разновидность (окт-2026):** мы `allowedIPs` уже нигде не шлём, но панель
одной ноды всё равно падала с тем же «cannot unmarshal … .allowedIPs» на `clients/update` — потому что
битые данные в ЕЁ `x-ui.db` (клиент с `allowedIPs` СТРОКОЙ в `settings.clients[]` → панель не может
распарсить свой же список). Наш backend это не лечит — чинить на ноде (SQL `""`→`[]` в `x-ui.db` /
пересоздать инбаунд). Смягчение со стороны бэкенда: **flow sync теперь НЕ фатален** —
`_v32_sync_attachments` при сбое `_v32_update_flow` возвращает `(True, "flow-sync-failed: …")`, вызывающий
(`_client_links_for_server`/`add_client_to_all_servers`) ВСЁ РАВНО отдаёт ссылки (attach прошёл, клиент
рабочий), а сбой логирует WARNING'ом. Раньше сбой flow ронял всю ноду в `/sub` (возврат `[]`).
**«email already in use» при ОТСУТСТВУЮЩЕМ клиенте (ноя-2026, HostVDS-Finland, панель 3.11.0):**
`clients/get` клиента не видит («record not found»), а `clients/add` падает «email already in use» —
на панели остались orphan-строки по email (`client_traffics`/`settings`) без сущности. Раньше
`_v32_sync_attachments` возвращал ошибку → устройство НАВСЕГДА без этой ноды в подписке (журнал
«Не удалось синхронизировать привязки клиента (v3.2)»). Теперь самолечение как у моста
(`add_bridge_client`): `clients/del` остатков по email + ОДИН повтор add. Гейт — чистая
`xray_api._orphan_heal_allowed(get_err, add_err)`: только когда get ТОЧНО сказал «нет»
(`_get_says_absent`), при сетевой/5xx/401-ошибке get НЕ сносим (живой клиент потерял бы счётчик
трафика — квоту обхода). Тест — `tests/test_sync_orphan_heal.py`.
Тесты — `tests/test_rotate_inplace.py`, `tests/test_client_update_payload.py`. Rollout: включить `SUB_ROTATE_INPLACE` в
business_settings, проверить на 1 ноде (старый UUID отвергается, новый работает, трафик не
обнулился), затем сделать дефолтным; recreate остаётся аварийным fallback. Смена тира
(`change_user_count`) при разной квоте старого/нового тира — переставляет totalGB на
origin, и докупка (`device_service.add_gb(conn, user_id, device_id, gb)`: инкремент
`data_quota_gb_bonus` + новый totalGB) — ОБА теперь **IN-PLACE** через
`xray_api.update_client_limits_on_all_servers` → `set_client_limits` (`clients/update`
с новым totalGB), а НЕ delete+recreate. Раньше remove+add ради totalGB обнулял
email-keyed счётчик used (боевой баг окт-2026: докупка ГБ / смена числа пользователей
сбрасывала трафик — как когда-то «обновить ключ»; тот же приём, что in-place ротация).
totalGB = tier_quota_gb(тир) + докупка; used СОХРАНЯЕТСЯ (сброс — только месячным
`sihabypass`). Намеренный reset квоты (конверсия бонус→приёмник
`reprovision_origin_quota`, месячный `reset_and_carry_origin_quota`) remove+add ОСТАВЛЕН.
Тесты — `tests/test_client_update_payload.py::test_set_client_limits_*`. **Суммирование квоты welcome+promo
(сделано):** когда промо/подарок ПРОДЛЕВАЕТ существующее welcome-устройство
(bot `promo:pext:`, extend-ветка `promo_store.activate_partner_code`/
`activate_gift_code`), квота донора складывается с текущей —
`device_service.add_bonus_quota_from_plan(conn, uid, device_id, grant_plan_id)`
прибавляет квоту тарифа-донора к `data_quota_gb_bonus` (0.5 приветственный + 2
промо → 2.5). Best-effort: донор/устройство без обхода или без квоты → 0, промо
не роняется. Квота дробная (см. раздел БД: `data_quota_gb`/`data_quota_gb_bonus`
= DOUBLE PRECISION). **UI докупки (сделано):**
`device_service.buy_gb(conn, user, device_id, gb=None)` (списывает
`gb × overage_price_per_gb` с баланса → `add_gb`; цена — business_settings
`BYPASS_OVERAGE_PRICE_GB`=4₽/ГБ; чистая `bypass.gb_purchase_price`). Кнопки-
пресеты сумм — из `BYPASS_GB_PACKS` (`bypass_settings.gb_packs()`, дефолт
`"1,5,10"`) + «Другое количество» (произвольный ввод). Бот: `dev:buygb:`
(экран пресетов) → `dev:gbpick:{id}:{gb}` / `dev:gbcustom:` (FSM `BuyGb`);
ЛК: кнопки-пресеты в manage-модалке + `POST /api/device/buy_gb` (`gb` опц.).
Только `is_bypass`, нехватка баланса → InsufficientBalanceError. `get_plan`/`get_plans`/`get_plans_for_user`
теперь отдают `quota_tiers` (parsed). Чистая логика — тесты `tests/test_bypass.py`
(`normalize_quota_tiers`/`tier_quota_gb`). `get_plan` также отдаёт
`is_bypass/billing_period/built_in_reserve/cdn_standalone/data_quota_gb`.

**Прогресс-бар квоты в ЛК (сделано):** в manage-модалке месячного (обход)
устройства над блоком «Пользователи» — бар «использовано X из M ГБ»
(зелёный / жёлтый ≥80% / красный ≥100%). Данные: `POST /api/device/quota`
(`DeviceManage`) → `device_service.bypass_quota_usage(conn, user_id, device_id)`
= `{used_gb, total_gb, percent}` (None → бар скрыт, не обход-тариф). `used` —
сумма up+down с origin-нод (`is_origin`), закэшированная в Redis 5 мин
(`_origin_used_map_cached`, ключ `bqu:origin_used`) — один вызов панели на всех
обход-юзеров, не на каждый показ ЛК (правило ×100k). `total` =
`effective_quota_gb(tier_quota_gb(user_count, quota_tiers, data_quota_gb),
data_quota_gb_bonus)`. Fail-soft: ошибка резолва/панели → бар скрыт. Чистый
percent/round вынесен в `bypass.quota_progress(used_bytes, total_gb)` (тест
`tests/test_bypass.py::test_quota_progress`); `device_service._quota_from_row`
собирает прогресс из строки БД + карты used. **Строка на карточках списка:** и
в ЛК, и в боте на карточке обход-устройства — «X из M ГБ» (цвет по %). ЛК берёт
всё разом: `POST /api/devices/quota` → `bypass_quota_usage_map(conn, user_id)`
(один запрос БД + один кэш-вызов origin на все устройства юзера), JS
`loadQuotaMap()` заполняет `QUOTA_MAP` и перерисовывает список. Бот — в
`cb_dev_view` (`_device_view_text(d, quota)`), строка «Трафик за месяц: X из M ГБ».

Строка/бар квоты скрываются, когда лимит не задан (`total_gb == 0` → «без
лимита», не «X из 0»). **Страница `/pricing`:** колонка «Цена» (не «в день») —
подпись через `bypass.plan_price_label(billing_period, price_per_day,
effective_tier_prices)`: подневный → «X.XX ₽/день», месячный → «от N ₽/мес»
(тест `test_plan_price_label`). Описание тарифа вынесено в модалку по кнопке
«Подробнее» (высота строки таблицы фиксирована), `_PRICING_DESC_MODAL`.
**Deep-link описания (2026-09).** `desc_map`/модалка теперь по `plan_id` (не
позиционному индексу); `/pricing?plan=<id>` авто-открывает описание нужного тарифа
(скролл к строке + `showPlanDesc`). Бот при длинном описании (TG-alert режет ~200
симв.) даёт кнопку ℹ️/тариф как URL на `/pricing?plan=<id>` вместо обрезанной
всплывашки (`_plan_info_button`, порог `_PLAN_DESC_ALERT_LIMIT=180`); короткое —
прежняя всплывашка.

**Нехватка баланса (UX):** `payments.topup_needed(required, balance)` =
`ceil(required−balance)`, но ≥ `MIN_TOPUP_AMOUNT` (тест
`test_topup_needed.py`). Бот: при `InsufficientBalanceError` —
`_insufficient_balance_kb` (кнопки «Пополнить N₽» = `bal:topupset:{N}` /
«Другая сумма» = `bal:topupset:custom` / «Главное меню»). Сайт: `/api/device/add`
отдаёт `status:"insufficient_balance"` + `needed` → JS `openTopupModal(needed)`
открывает модалку пополнения с подставленной (редактируемой) суммой.

**Простаивающее устройство** (`notify_device_unused`): короткий текст + имя +
цена ₽/день + inline-кнопка удаления (`dev:del:{id}`), см. «Сервисы».

⚠️ Фикс: кнопка «Докупить трафик» в ЛК не открывала окно — `openBuyGb` звал
`closeModalById('manage-modal')`, а модалка называется `manage-device-modal`;
`getElementById` возвращал null → исключение до `openModal('buygb-modal')`.

**Админка-бэкенд (слайс 4, сделано):** `/api/plans/save` принимает
`billing_period/is_bypass/built_in_reserve/cdn_standalone/data_quota_gb/
price_tiers/quota_tiers` (UPDATE+INSERT; `quota_tiers` — через
`bypass.normalize_quota_tiers`, форма: строка сетки цен теперь `N → ₽/мес → ГБ`,
`.pt-gb` собирается `collectQuotaTiers`), `get_plan`/`get_plans` их отдают;
`/api/server/save`
(`server_store.add/update_server`) принимает `is_origin`; CRUD `cdn_fronts` —
`GET /admin/api/cdn-fronts`, `POST /admin/api/cdn-fronts/{save,toggle,delete}`
(upsert по домену). **HTML-формы админки ещё не содержат этих полей** — для
живого теста тариф/фронт/is_origin выставляются через эти API или SQL; дорисовать
поля в шаблоны — тонкий follow-up.

**Бейдж «месяц/обход» (слайс 5, сделано):** `list_user_devices` и LK-запрос
устройств отдают `is_bypass`/`billing_period`; бот (`_render_devices_list`) и ЛК
(карточка устройства, inline-JS) показывают бейдж «🏳️ Месяц» для БС-устройств.
Отдельной вкладки нет (решение UX).

**Формы админки (сделано):** редактор тарифа (`admin_dashboard.html`/`.js`)
получил блок «🏳️ Обход блокировок»: `billing_period`/`is_bypass`/`cdn_standalone`/
`built_in_reserve`/`data_quota_gb` (prefill из get_plans, отправка в /api/plans/save).
Новая вкладка **«CDN-фронты»** (`view-cdnfronts` + `loadCdnFronts`/`saveCdnFront`/
toggle/delete) — CRUD над `/admin/api/cdn-fronts`, селект origin-моста фильтрует
по `is_origin`. Осталось по мелочи: тумблер `is_origin` в форме сервера (сейчас
через SQL/API) — тонкий follow-up.

**Осталось (v2):** тумблер `is_origin` в форме сервера; мульти-exit (per-exit
`/exit-<id>`, авто-провижн через 3x-ui API — этап M4). «Fast-режим» origin мимо
nginx (source-IP DNAT→Vision) — **скрипты готовы** (`appaz-vpn/deploy/
enable-exit-relay.sh` + `migrate-unix-sockets.sh`, рунбук
`appaz-vpn/docs/09-unix-sockets-and-fastpath.md`), применяются руками на
существующих нодах, **ждёт пилота** (правки под новые ноды в `deploy.sh` +
пересчёт SHA256 — после пилота). Живой тест всей связки — деплой ветки на
тест-инстанс/прод (миграции аддитивны, `SUB_CDN_ENABLED` off = паритет), затем
флаг on на БС-тарифе.

Перед стартом нового чата HANDOFF.md уже в `main` — новый Claude читает его прямо из корня.

---

## Исправления по аудиту (Фаза 4) — ветка `claude/tender-keller-bw1pz0`

Применены находки из `AUDIT_AND_RECOMMENDATIONS.md` (уровни HIGH + дешёвые
MEDIUM). **Схема БД не менялась**: `scripts/migrate.py` не тронут, ни одной
новой таблицы/колонки, ни одного `DROP`/`RENAME`/`ALTER TYPE` — код из `main`
работает с той же базой без изменений. Верификация: `ruff` + `compileall` +
**903 теста** (881 базовых, все проходили до правок, + 22 новых регресс-теста).

| № | Что исправлено | Файлы |
|---|----------------|-------|
| S1 | Спуфинг `X-Forwarded-For`: брался ЛЕВЫЙ (клиентский) hop → обход IP-rate-limit логина/регистрации, отравление audit-лога. Теперь `X-Real-IP` / правый hop, число доверенных прокси — `REAL_IP_TRUSTED_HOPS`. Для легитимного клиента (XFF не присылает) результат ПРЕЖНИЙ → admin-куки и IP-антифрод не сбиваются | `core/utils.py` |
| L1 | Неатомарная запись конфигов (`open(path,"w")` усекал файл до нуля): параллельный читатель успевал прочесть пустой `routing.json` на cache-miss `/sub` → подписка с дефолтным роутингом залипала в Redis-кэше на TTL. Теперь tmp→fsync→`os.replace`+fsync каталога под межпроцессным `flock` | `core/utils.py`, `stores/config_files.py` |
| L2 | Битый/исчезнувший `business_settings.json` ставил `_settings = {}` → все бонусы/цены/лимиты молча уезжали в дефолты на ВСЕХ процессах. Теперь конфиг применяется только целиком, при сбое сохраняется последнее рабочее состояние | `core/business_settings.py` |
| L3 | Busy-loop реконнекта pub/sub: `sleep` стоял только в `except`, а «чистое» завершение `listen()` (штатный рестарт Redis, `CLIENT KILL`, `maxclients`) уходило мимо задержки → 100% ядра + шквал соединений. Backoff с jitter теперь на ЛЮБОМ пути выхода | `core/redis_store.py` (+3 подписчика) |
| L4 | pub/sub без `socket_timeout` → «тихо мёртвый» подписчик (нет исключения → нет реконнекта) → расхождение настроек между сервисами. Исправлено НЕ наивным добавлением таймаута к `listen()` (это дало бы реконнект на каждом простое канала, т.к. `listen()` читает без явного таймаута), а переходом на `get_message(timeout=…)` + плановое пересоздание подписки + mtime-страховка | `core/redis_store.py`, `core/business_settings.py` |
| L5 | `sub:ipq` пух безгранично (LPUSH без лимита, дренаж ≈166 зап/с): деградация воркера → OOM Redis → каскад на rate-limit (fail-open!), sub_cache, arq. Теперь LPUSH+LTRIM до `SUB_IPQ_MAX_LEN` + предупреждение, когда дренаж не догоняет | `stores/sub_cache.py` |
| L6 | `/metrics`: синхронный mmap ВСЕХ `.db` в event loop + рост файлов по PID + отсутствие auth (утечка бизнес-метрик, amplification-DoS). Теперь `to_thread` + кэш, `mark_process_dead()` на shutdown, `python -m core.metrics --wipe` для `ExecStartPre`, опциональный `METRICS_ALLOW_IPS` | `core/metrics.py`, `api/web.py`, `api/admin_app.py` |
| L7 | Рассылка: `create_task` без удержания ссылки (GC мог убить задачу на 42-минутном прогоне, оставив `running=True` навсегда) + TOCTOU на флаге (два клика → двойная отправка, 40 msg/s > лимита Telegram) + `pool.acquire()` до проверки сетевой ошибки (50k коннектов при падении прокси) | `workers/broadcast.py`, `api/admin/servers.py` |
| P1 | bcrypt (cost=12, ~250 мс CPU) вызывался синхронно в async-хендлерах → блокировал однопоточный воркер целиком. Вынесен в `asyncio.to_thread` (C-bcrypt освобождает GIL). Sync-версии сохранены — их зовут на import | `core/auth.py`, `core/security_utils.py`, 7 call-sites |
| S11 | Гонка N-HWID: `count(*) → INSERT WHERE c < cap` в автокоммите под READ COMMITTED пропускал два конкурентных `/sub` с разными hwid → cap превышался, лишний слот оставался НАВСЕГДА. Теперь claim под `FOR UPDATE` на строку `devices`, решение — существующей чистой `bypass.hwid_decision` (раньше правило дублировалось в SQL мимо тестов). Быстрый путь «hwid уже known» лока не берёт | `api/web.py` |
| P2 | `/sub` на cache-miss брал ВТОРОЙ коннект из пула ради одной колонки `subscription_stopped` — теперь она в первом запросе (`users` уже приджойнен) | `api/web.py` |
| S5 | `esc()` в админ-дашборде не экранировал `'` и `` ` `` → выход из атрибута в одинарных кавычках (хранимый XSS в браузере админа) | `frontend/static/admin_dashboard.js` |

**Отложено осознанно** (в аудите описаны, требуют отдельного решения): S4
(срок admin-cookie — меняет формат токена, нужен dual-read), P3/L9 (бюджет
времени на провижн — риск прервать провижн на полпути), S2/S3 (пиннинг TLS
панелей / SSH host-key), L8 (журнал ошибок → journald), R1 (распил `web.py`).

**Изоляция окружения:** `core/config.py` в этой ветке подхватывает
необязательный оверлей `.env.audit` (override поверх `.env`) — см.
`siha-billing/.env.audit.example`. В `main` этого кода нет, поэтому файл там
просто игнорируется. Опциональная песочница БД —
`scripts/audit/create_audit_db.sql`; nginx-фрагменты —
`scripts/audit/nginx_audit.conf.example`.
