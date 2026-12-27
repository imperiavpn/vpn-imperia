# VPN Imperia — состояние сессии

## Ключевые решения

- 2026-12-27. Владелец утвердил этап 7.6. Для 7.7 обязательна проверка роли на уровне API. «Только чтение» исключает изменение, удаление и запуск действий. «Полный доступ» управляет правами по Telegram ID. Реальные боты и внешние рассылки по-прежнему выключены.

- 2026-12-27. Уточнение владельца 7.6 заменяет расчёт билетов по месяцам. В каждом тарифе и в пробном доступе задаётся целое число базовых билетов от 0, независимо от дней. Дополнительно отдельный тумблер акции (по умолчанию выключен) выдаёт билет за каждые X ₽ реальных денег после скидки и реферального баланса. Остаток копится между оплатами и апгрейдами участника в пределах акции. В XLSX и CSV только участники с телефоном, нумерация заново от 1 до N.

- 2026-12-27. Владелец утвердил комбинированную JSON-подписку. Первым профилем «Автовыбор» со всеми выходами доступных нод, observatory и balancer со стратегией leastPing. Затем по одному ручному профилю на ноду или страну. Запрещены plain и vless://. Перед живыми испытаниями реальных 3x-ui владельцу нужен вход в админку на test.klac.website для самостоятельного добавления тестовой ноды.

- 2026-12-27. Владелец выбрал при понижении тира оставлять недавно использованные устройства, остальные отключать. На этапе 7.4 учитывается последний успешный GET подписки. При равном времени приоритет меньшего номера.

- 2026-12-27. Уточнения владельца 7.3. Обе выплаты только пригласившему. Самоначислений нет, запрет также закреплён в 004. До первого отдельного платежа строго свыше порога ждём, бонус не сгорает. За первый подходящий платёж +50 ₽, затем 10% со всех следующих денежных оплат. Учитывать все операции, включая платный пробный доступ. База — фактически уплаченные деньги после скидки и списания реферального баланса.

- 2026-12-27. Владелец полностью утвердил этап 6 (6.1–6.7) и прототип Imperial Premium. [Спецификация](VPN_IMPERIA_PRODUCT.md) имеет приоритет над ранними предложениями. Для кликабельного макета 6.7 согласован Imperial Premium — графит, тёплое золото, строгая типографика.
- Доступ всем, канал добровольный, Telegram и email объединяются. Пробный доступ на одно устройство, включение, дни и цена от 0 ₽ в админке. Промокоды. Одна основная активная подписка. Прямая оплата, без общего кошелька и ежедневных списаний. duration_days, название, итоговая цена, фиксированный лимит или тиры. Старт после оплаты, продление от окончания, апгрейд пропорционально остатку, понижение при продлении, автопродление по выбору.
- Одна общая открытая ссылка без API HAPP. Обновление ссылки в ЛК и боте. На GET /sub лимит по HWID, без него и при нехватке слотов для нового устройства — разные JSON-заглушки. Адаптировать замену и сброс HWID. На каждой ноде 3x-ui клиент на устройство, email `{shortId}_{subId}_{deviceNum}`, limitIp = 4. Независимая ротация по HWID при первом /sub после TTL, интервал и TTL 24 часа с настройкой в админке, profile-update-interval, принудительно через 72 часа даже без запроса.
- deploy.sh при будущей установке включает subEnable=true, subJsonEnable=true, subJsonAlwaysArray=true и корректный subJsonPath. С каждой ноды получать полный JSON клиента, извлекать proxy-outbounds, на /sub выдавать единый JSON без plain/vless. Недоступные ноды пропускать и повторять попытку на каждом запросе.
- Гибридный бот, «Кабинет» открывает Mini App. В reply только «🏠 Главное меню», остальное inline. Два нажатия до оплаты покупки или продления. Сразу копируемая ссылка и диплинки Happ, INCY, v2rayTun без выбора ОС. Настраиваемые напоминания с «Продлить» за 3 дня, день, 3 часа и при истечении. Сохранить основу поддержки, включая историю, вложения и операторов.
- Реферальный баланс в рублях. За первое пополнение реферала строго > 100 ₽ начислить 50 ₽, затем 10% последующих, параметры в админке. При розыгрыше списание по умолчанию запрещено, разрешается флагом акции.
- Обязательный модуль запуска — розыгрыш. Число билетов задаётся по тарифу, дополнительно за каждые X ₽, включая апгрейд. После покупки во время акции «Добавить номер телефона», вручную без SMS, изменение через профиль, бота и поддержку. Массовое «Напомнить добавить номер» участникам с билетами без телефона. XLSX и CSV, одинаковая сортировка, строка на билет, нумерация 1…N. Выдача прав по Telegram ID через Mini App, «Полный доступ» и «Только чтение».

- Новый коммерческий проект для блогера. Старый прод и все его интеграции полностью исключены. Разрешённое тестовое окружение указано в `AGENTS.md`.
- Код можно менять без требований к сохранению прежней реализации. Цель — переработка бэкенда, сайта и Telegram-бота с новым дизайном и удобными пользовательскими сценариями.
- Контекст хранится в этом файле. Перед сжатием сохраняется один последний снимок рабочих записей и Git. Переписка, содержимое файлов, секреты и сетевые проверки в снимок не входят.

## Текущие задачи

- 2026-12-27. Утверждённый 7.4 отправлен в main (`92d1080`), хеш сверен с GitHub. Утверждённый 7.5 отправлен в main (`b1508fe`), SHA совпал с GitHub, дерево после отправки чистое. 7.6 утверждён и отправлен в main (`6bff5ce`), SHA совпал с GitHub, дерево чистое после пуша. Этап 7.7 утверждён и отправлен в main (`cd39d88`), SHA совпал с GitHub, рабочее дерево после пуша чистое. Этап 7.8 утверждён и отправлен в main (`89d219f`), SHA совпал с GitHub, дерево после пуша чистое. Этап 7.9 утверждён владельцем и подготовлен к отправке в main. Далее 8.1 — дизайн-система Imperial Premium и адаптивные публичные страницы с приоритетом мобильного вида.
- 2026-12-27. [Миграция 009](siha-billing/scripts/009_retire_billing.sql) установлена и повторно проверена на Windows local и test и Beget test. SQL 001–009 не менять, следующий номер 010. SHA-256 версии 009 — 8ab30155d94a2d87eacc7f2ac8b84a1b499c3e52e0c55c2bb1fa3f840d9b6992. У imperia_app отозваны права на старые таблицы, обычный кошелёк заблокирован ограничением нулевого остатка. История сохранена. На Windows test одна неактивная запись plans, активных нет.
- Итог 7.9. Из siha-billing удалены 274 файла, включая 120 тестовых модулей снятых функций. Не восстанавливать старую логику пополнений, списаний, шифрования, внешних интеграций и выдачи конфигов из кеша. Добавлены [регрессионные проверки](siha-billing/tests/test_retired_billing.py) и расширен [сквозной тест](siha-billing/tests/check_customer_api.py). Windows 630 прошли и 3 POSIX пропущены, Linux 633 прошли, без предупреждений pytest. Ruff 0.9.7 и UP038, сборка 126 файлов, имитаторы и Chromium (7 сценариев, 68 перехваченных запросов и 0 внешних). Отдельно tests/check_storage.py прошёл на Windows с --postgres-only и на Beget с Redis. Оба кластера Windows остановлены.
- После обновления старые клиентские cookie недействительны. Сеанс v1 хранится в Redis до суток. Вход в API реализован, на прежнем лендинге заглушка. Файлы настроек прежних цен и пополнений не использовать. Этап 8 включает адаптивную публичную часть, вход и связывание способов авторизации, кабинет и Mini App, покупки, устройства и ссылку, рефералов, промокоды, билеты, телефон и поддержку. В админке — управление тарифами, нодами, доступами, розыгрышами, напоминаниями и экспортом. Перед живыми нодами нужен защищённый доступ владельца на test.klac.website. Реальные ноды, провайдеры и Telegram по-прежнему не подключены.
- [Миграция 008](siha-billing/scripts/008_api.sql) применена с проверкой повторного запуска в Windows local и test и Beget test. SHA-256 версии 008 — d58c0b2e0d2a9f114587ac2cd9825b3fa924474dcef30b45ba29c9be30f70b97.
- [Справочник API v1](VPN_IMPERIA_API.md), [HTTP](siha-billing/api/customer.py), [общие операции](siha-billing/stores/cabinet.py), [адаптеры для обоих ботов](siha-billing/bot/imperia_api.py). Сайт и Mini App обращаются к /api/v1. Профиль, каталог, пробный, предварительный расчёт без бронирования, заказ и история, ссылка и устройства, приглашение по UUID, реферальный баланс, промокод, розыгрыш и телефон. Доверенный record_payment не доступен через клиентский API. Для /admin/api/v1 отдельный процесс и прежние проверки пары метода и пути. В просмотр добавлена сводка, персональные данные и обращения только с полным доступом.
- [Поддержка](siha-billing/stores/cabinet_support.py) использует общий журнал, темы, историю, счётчик непрочитанных, ответы, закрытие сессий и вложения до 2 МиБ в PostgreSQL. Отправка в форум и polling выключены. Рабочие решения на проверку — сессия v1 до суток, регистрация по проверенному Telegram ID при первом входе, сайт пока только для существующего подтверждённого email, автопродление хранит выбор. Впереди подтверждение нового email и безопасное связывание способов входа, запуск реального бота, провайдер и списания. Форма /draw переведена на v1. Для Secure cookie нужен HTTPS. Тесты через ASGI.
- Итог 7.8. Windows 2852 прошли и 3 POSIX пропущены, Linux 2855 прошли. По семь предупреждений pytest, отдельно настройка pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, 212 файлов сборки, имитаторы и Chromium (семь сценариев, 69 перехваченных запросов и 0 внешних). Тесты включают повтор заказа через бота, изоляцию двух аккаунтов, запреты Read-only, поддержку, вход и отзыв сессии. Обновлены README, аудит и спецификация, добавлен VPN_IMPERIA_API.md.

- [Миграция 007](siha-billing/scripts/007_admin_access.sql) применена и повторно проверена в Windows local и test и Beget test. Версии 001–007 не менять. [Управление правами](README.md#доступ-в-админку--этап-77). Пароль владельца оставлен для первого назначения и восстановления. Срок входа 8 часов, старые cookie недействительны. Вход в Telegram через /admin/mini с подписью Ed25519 для ID нового бота, без bot token. Срок initData 5 минут, повтор запуска запрещён. Telegram-сессия в защищённой cookie, хеш в PostgreSQL. Нужен числовой ID @test_my_vpnbot в .imperia/<профиль>/admin_bot_id перед живой проверкой. Сейчас ID не настроен, маршрут публично не открыт.
- /admin/access и /admin/api/access для полных прав. Собственную роль менять нельзя. При смене и отзыве прав проверяется предыдущее значение и инициатор, в журнале нет секретов. При каждом запросе сервер сверяет роль из БД и метод с путём. Для просмотра отдельная страница и пять GET API без телефонов, доступа к файлам, экспорта и действий. Понижение применяется со следующего запроса. Для повышения нужен новый вход. При отзыве даже повторное назначение не оживляет старые сессии.
- Итог 7.7. Windows 2815 прошли и 3 POSIX пропущены, Linux 2818 прошли без пропусков. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, сборка 205 файлов, имитаторы, Chromium (семь сценариев, 69 перехваченных запросов, 0 внешних). Проверена матрица маршрутов, прямые запросы при обеих ролях, просроченные и изменённые данные запуска, повтор и отзыв. Подпись тестировалась с временными ключами, реальный Telegram не подключался. Обновлены README, аудит и спецификация.

- [Миграция 006](siha-billing/scripts/006_draws.sql) установлена дважды без повторных изменений на Windows local и test и Beget test. Версии 001–006 не менять. [Правила 7.6](README.md#розыгрыши-и-билеты--этап-76). Количество билетов задаётся в «Тарифах» и «Пробном доступе». Порог и тумблер — в «Рефералы, розыгрыши и промокоды». Базовое число фиксируется при оформлении, начисление в транзакции активации под блокировкой плательщика, одна запись draw_awards на заказ. Апгрейд даёт только дополнительные билеты.
- Утверждённые решения 7.6. По умолчанию базовых билетов 0, порог 350 ₽ с выключенным тумблером. При бесплатном или полностью покрытом заказе начисляется только настроенная база. Берём активную акцию и её правила на момент подтверждения. При выключении доплат остаток сохраняется без накопления, при смене X учитывается со следующей денежной оплатой. При повторном использовании кода история сохраняется. Для отдельного розыгрыша нужен новый код. Правила возвратов и срок окончательной фиксации списка ещё открыты.
- [Профиль](siha-billing/api/draw_profile.py) /draw и /api/draw только с сессией, POST с CSRF. Изменение через администратора по ID пользователя и номеру обращения, событие без самого телефона. Номер обращения пока не связан с реальным чатом. Рассылка запускается на имитаторе. Реальные интеграции и приглашение добавить телефон с экрана покупки остаются на этапы сайта и ботов.
- Выгрузка XLSX (лист «Эфир») и CSV (UTF-8 BOM, разделитель точка с запятой) без заголовков, телефон во второй колонке. Фильтр до нумерации, сортировка по подтверждению и ID начисления, в пределах начисления по позиции. Общий снимок при подготовке обоих файлов. Для новых данных подготовить заново. В Excel при импорте CSV выбрать тип «Текст» для телефона.
- Проверки 7.6. Windows 2788 прошли и 3 POSIX пропущены, Linux 2791 прошёл без пропусков. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, сборка 197 файлов, имитаторы и Chromium (47 запросов на четырёх страницах, 0 внешних). Проверены 72 000 строк в обоих форматах, отсутствие дублей ID, контроль начала, середины и конца. В PostgreSQL проверены заморозка базы заказа, повтор платежа, остатки после скидки, реферальных рублей и апгрейда, разные акции, изменение телефона, отбор 14 из 40 билетов. Документация обновлена.

- [Агрегатор](siha-billing/panel/subscription_json.py) получает по HTTPS полные JSON через /json/{subId}. Проверяет ключ конкретной ноды и уникальность тегов. Лимиты на ноду — 4 секунды, 1 МиБ, до 64 выходов, одновременно до 8 запросов. Зонд клиента для leastPing на стенде — https://test.klac.website/ раз в минуту. На каждом GET все назначенные ноды запрашиваются заново. Без пригодных выходов 503 и []. Перед выдачей повторно проверяются ссылка, активный период, устройство и поколение ключа.
- Веб и воркер на стенде используют LocalNodes, тестовый HTTP-транспорт возвращает полные синтетические документы 3x-ui без внешней сети. Реальные ноды, импорт в клиенты и измерение задержки в Xray ещё не проверены. Перед живым тестом подключить назначение настоящих нод и синхронизацию их клиентов. [deploy.sh](appaz-vpn/deploy/deploy.sh) был отключённой заглушкой. Реализован явный шаг --configure-3x-ui для уже инициализированной БД новой панели перед запуском. subEnable, subJsonEnable, subJsonAlwaysArray включены, subJsonPath=/json/. Другие старые установщики по-прежнему запрещены. Не запускать на Beget для установки панели.
- Итог 7.5. Windows 2754 прошли и 3 POSIX пропущены, Linux 2757 прошли полностью. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, сборка 191 файла, имитаторы и Chromium прошли. На временной SQLite проверены сам скрипт, повторный запуск и откат при конфликте, на временных таблицах PostgreSQL 17/18 проверен общий SQL. Обновлены README, аудит и спецификация. Миграции БД не требовались.
- Обязательное условие перед живой проверкой реальных нод 3x-ui — подготовить владельцу рабочий защищённый доступ в админку на `test.klac.website` и возможность самостоятельно добавить тестовую ноду через интерфейс. Заранее админку не публиковать. Пароли и токены не записывать в Git и файлы контекста.

- 2026-12-27. Этап 7.3 отправлен в main (`0512f55`), хеш проверен. Перед коммитом 109 профильных тестов и Ruff 0.9.7 прошли. В тесте PostgreSQL бонус и процент поступили только пригласившему, оба плательщика получили 0. Самоначислений и тумблера нет. Ранее в main этапы 6 (`4be70d5` и [Imperial Premium](output/pdf/VPN-Imperia-Imperial-Premium.pdf)), 7.1 (`50f42c5`) и 7.2 (`e8e8fcc`).
- [Миграция 005](siha-billing/scripts/005_devices.sql) применена после 001–004 в Windows local, test и Beget test, повторное применение проверено. Эти файлы не редактировать. Каталог без утверждённых цен. Старые тарифы, кошельки и ежедневные списания отключены.
- [Хранилище устройств](siha-billing/stores/subscription_devices.py), core/device_access.py, panel/imperia_local.py. В веб-процессе subscription_link возвращает общую подписанную HTTPS-ссылку, renew=True меняет версию без смены ключей. Новый GET /sub/{token} работает внутри стенда без прежнего кэша, записывает отпечаток X-HWID и выдаёт комбинированный массив профилей из ответов имитатора двух нод. Для отсутствующего HWID и исчерпания мест разные заглушки blackhole. Доступны список, удаление, блокировка, разблокировка и сброс. Временный запрет после удаления и сброса — час. При свободном слоте приостановленный HWID может привязаться снова с новыми ключами.
- В админке «Подписка» настраиваются TTL и profile-update-interval отдельно в часах от 1 до 72, исходно 24. Воркер maintain_devices при запуске и раз в минуту проверяет срок 72 часа, смену периода и повторы. Для работы по расписанию нужен запущенный воркер. При полном отказе нод 503 и пустой JSON. Реального доступа пока нет.
- Итог 7.4. Windows 2715 прошли и 3 POSIX пропущены, Linux 2718 прошли полностью. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, сборка 190 файлов, имитаторы и Chromium прошли. 34 перехваченных запроса на трёх страницах, внешних 0. В PostgreSQL проверены гонка за последний слот и ротацию, смена ссылки, восстановление ноды, окончание доступа, переход с пяти на два устройства. Время в тестах задано явно. Обновлены README, аудит и спецификация.
- [Заказы](siha-billing/stores/subscriptions.py) принимают promo_code и referral_kopecks. Счёт order.invoice_at(at) только на денежную часть cash_kopecks. Внутренний record_payment заменил confirm_order. В транзакции активируется подписка, списывается реферальный баланс, начисляется бонус. Повтор не меняет результат. При отказе отменяем ожидающий заказ, поздние и спорные платежи попадают в review.
- [Логика](siha-billing/core/billing.py) и [хранилище](siha-billing/stores/subscription_billing.py) используют отдельные журналы subscription_payments и referral_entries. Привязка bind_referrer через users.invited_by перед первым заказом. В локальной админке «Пробный доступ», «Рефералы и промокоды» и «Платежи». Настраиваются порог, бонус, процент, активный розыгрыш и его флаг. Проверка запрета при оформлении и перед списанием. Начисление билетов добавлено в 7.6.
- Рабочие решения 7.3 на проверку. Скидка фиксированная или процентная, до полной цены, затем выбранная сумма баланса. Один код на заказ, однократно на аккаунт. Общий лимит и срок, резерв до подтверждения, отмены или истечения заказа. При полном покрытии доступ активируется сразу. Доли округляются до копейки с половиной вверх. Подробности в [README](README.md).
- Проверки 7.3. Windows 2685 прошли, пропущены три POSIX. Linux 2688 прошли без пропусков. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. На обеих системах прошли Ruff 0.9.7 (полностью и отдельно UP038), сборка 186 файлов, имитаторы и Chromium (32 перехваченных запроса на трёх страницах, внешних 0). Проверены интерфейс настроек, выпуск и отключение промокода, просмотр сверки, авторизация и валидация API. Обновлены README, аудит и спецификация.
- Утверждённые правила 7.2. Один ожидающий заказ на аккаунт, 15 минут или до окончания периода при апгрейде. Пробный по умолчанию выключен, 3 дня, 0 ₽. Однократно на одно устройство до первой покупки. Бесплатный начинается при оформлении, платный при подтверждении. Покупка сохраняет остаток пробного периода. Продление после перерыва от подтверждения, понижение только с нового периода. Повышение только текущего периода, расчёт по точному остатку UTC с округлением половины вверх, нулевую доплату отклоняем. Подробнее в [README](README.md).
- До подключения платежей выбрать провайдера, реализовать проверку подлинности уведомлений, согласовать возвраты и коррекцию вознаграждений. Боты и реальные платежи пока запрещены.
- Ранее завершены [статический аудит](VPN_IMPERIA_AUDIT.md) и [реестр 666 файлов](VPN_IMPERIA_INVENTORY.csv) версии `f2f932e`. Команды стенда — в [README](README.md).
- Этап 4. `siha-billing/local.py simulate` работает в памяти в профилях local и test. Имитаторы оплаты, Telegram, почты, панели VPN, DNS, геоданных и ссылок в `core/simulation.py`. Явные зависимости в `stores/checkout.py`, общий запрос счёта сайта и бота. Проверены одно зачисление при повторе, отказ, отмена, сбои и повтор доставки, отключение по сроку и повтор задания панели. Обработчики веб-заказа и повторного платежа дополнительно проверены с имитацией хранилища.
- Этап 5. Из `siha-billing/` запускать `..\.venv\Scripts\python.exe -I -B verify_offline.py`. Перехват DNS, сокетов, HTTP, SSH, SMTP и запуска программ. Убраны 27 скрытых попыток доступа старых тестов к локальным PostgreSQL и Redis. Проверены кнопки, декодированные QR сайта и бота, MIME, CSV, Xray, задачи воркера и ограничения API. Ссылки на CDN удалены из шаблонов, DNS и зонд Xray локальные. Внешние стили и инструменты админки остаются недоступны.
- На Windows Python 3.13, pytest 9.2.0, pytest-asyncio 1.5.0, Ruff 0.17.5 отличаются от CI. На Beget установлены зависимости из requirements.txt и requirements-dev.txt. Для обеих платформ используется Playwright Core 1.58.0.
- Веб открывает просмотр и подписанный GET тестовой подписки. Админка ограничена настройками, управлением доступами, розыгрышами и просмотром событий платежей. Боты, реальные отправки, публичная выдача конфигураций и операции старой инфраструктуры отключены.
- Определение PreCompact проверено на имитации manual и auto. Подтверждение в Settings → Hooks или `/hooks` и фактическое срабатывание в Codex пока не подтверждены.
- На Windows PostgreSQL 17.5 в `D:\BD\PostgreSQL\17\bin`. Оба кластера local и test в .imperia/ на 55432 и 55433 остановлены. Повторный запуск миграций и права проверены. В test выполнен tests/check_storage.py --postgres-only. Не повторять init. Локальный Redis на Windows не установлен.

## Beget

- 2026-12-27. Сборка 7.9 установлена отдельно от 7.8 в закрытом каталоге /opt/vpn-imperia/siha-billing. Предыдущий каталог проверен на отсутствие локальных изменений и сохранён как siha-billing-78-backup. Хеш архива и 009 сверены. PostgreSQL 18.7, миграция дважды, запреты на старый биллинг и ненулевой кошелёк, API, вход, выход и отзыв роли, ротация и оба формата выгрузки прошли. Реальный Redis, все пять БД, TTL, GETDEL, Pub/Sub и /health/ready 200. Тестовые данные убраны. Приложение публично не открывалось, Nginx и службы не изменялись. Тестовые логи JSONDecodeError на двух фальшивых нодах ожидаемы при отклонении plain.

- 2026-12-27. Закрытая сборка 7.8 обновлена, SHA-256 архива и 008 сверены. PostgreSQL 18.7 с миграцией 008 и повторным запуском, отдельные Linux-тесты в изоляции, интеграционные проверки ASGI с PostgreSQL и Redis. Вход по подтверждённому email, соответствие Telegram ID тому же аккаунту, запрет повторного запуска, выход через Redis. Проверка подписи отдельно с временными ключами, в тесте сессии использован имитатор результата проверки. Пройдены пять БД Redis, TTL, GETDEL, Pub/Sub и /health/ready 200. Тестовые записи очищены. Nginx, реальные ноды, боты и платежи не менялись.

- 2026-12-27. Для 7.7 обновлена закрытая тестовая сборка, SHA-256 сверен. Миграция 007 на PostgreSQL 18.7, повторный запуск и очистка подтверждены. В изоляции Linux 2818 тестов прошли. Отдельно tests/check_storage.py проверил обе роли через ASGI на реальной БД, журнал, смену и отзыв, повтор выдачи, выход и невозможность повтора запуска. Транзакция с тестовыми правами и записями отменена. Повторно проверены все пять БД Redis, TTL, GETDEL, Pub/Sub, /health/ready 200. Публичная админка не открыта, реальные права не выдавались, боты и платежи не запускались.

- 2026-12-27. Для 7.6 в закрытом каталоге обновлена тестовая сборка, SHA-256 сверен. PostgreSQL 18.7, миграция 006, проверены повторный запуск и очистка данных. В изоляции Linux 2791 тест. Отдельно пройдены tests/check_storage.py, все пять БД Redis, TTL, GETDEL, Pub/Sub, /health/ready 200, подписанная сессия через ASGI с CSRF и изменение телефона в PostgreSQL. После проверки check-pg и check-redis подтвердили пустые реестры тестовых данных и БД Redis. Службы и публичный Nginx не менялись. Реальные пользователи, боты и платежи не задействованы.

- 2026-12-27. Для 7.5 обновлена закрытая тестовая сборка, SHA-256 совпал. В тестовый архив отдельно от пакета приложения включены только новый appaz-vpn/deploy/deploy.sh и его deploy.sh.sha256 из каталога установки. Они нужны для verify_offline.py и tests/check_storage.py. Linux-прогон в отдельном сетевом пространстве без доступа к секретам. Отдельно проверены реальные PostgreSQL и Redis, пять БД, TTL, GETDEL, Pub/Sub и /health/ready 200. Вызовы /sub прошли через ASGI и имитатор, включая сбой, восстановление, отказ plain и отзыв ссылки при выдаче. Тестовые записи очищены. Публичный сайт и службы не менялись. Реальные ноды не добавлялись, админка ещё не опубликована.

- 2026-12-27. Подготовлен новый Beget, Ubuntu 26.04, домен проверен. Nginx отдаёт только текстовую заглушку, HTTP 301, HTTPS 200 снаружи. Сертификат Let’s Encrypt до 27.03.2027, аккаунт без email. certbot.timer и deploy-hook Nginx, dry-run успешен. Новые службы postgresql@18-imperia и imperia-redis доступны только по loopback на 55433 и 56380, проверена авторизация и пять пустых БД Redis. Для профиля test выделена vpn_imperia_test, роли imperia_owner и imperia_app. В /opt/vpn-imperia пользователь imperia, .venv Python 3.13.18, отдельные секреты на сервере. Службами управляет systemd, не использовать local.py init/start/stop/redis на сервере. Боты и платежи выключены.
- Рабочий каталог /opt/vpn-imperia/siha-billing закрыт от веба. PostgreSQL 18.7 и Redis 8.0.5. На этапе 7.1 на пустой базе проверена установка 001+002 и повторное применение. tests/check_storage.py прошёл с реальными PostgreSQL и Redis. Проверены конкурентная покупка и продление, повторный апгрейд, отклонение неверной суммы, запрет наложения сроков и правки истории заказов, пять БД Redis, TTL, атомарный GETDEL и Pub/Sub, /health/ready 200 через ASGI. Данные теста очищены. Публично /admin, /health/ready и /sub закрыты. Команды для повторной проверки в README. Браузер Linux — совместимая сборка Playwright для Ubuntu 24.04, проверенная на 26.04.
- Окружение — `test.klac.website` → `109.172.47.69`, `@test_my_vpnbot` и `@test_my_supportbot`. Команда SSH приведена в `AGENTS.md`.

## Карта репозитория

- На старте ветка `main`, коммит `f2f932e`, рабочее дерево чистое. Старые названия каталогов сохранены.
- `siha-billing/api/web.py` — FastAPI, предпросмотр и JSON-подписка. `api/customer.py` — маршруты кабинета. `api/admin/` и `frontend/` — админка. В `appaz-vpn/website/` есть отдельные статические страницы.
- Внутри `siha-billing/` адаптеры — `bot/imperia_api.py`, поддержка — `bot/support_bot.py`. В `bot/bot.py` оставлены локальные помощники без polling. Стек включает aiogram, PostgreSQL, Redis и arq.
- `core/` — настройки и общие модули, `stores/` — данные и бизнес-логика, `panel/` — интеграция с 3x-ui/Xray, `workers/` — фоновые задачи, `scripts/migrate.py` — миграции. CI в `.github/workflows/ci.yml` использует Python 3.11, Ruff и pytest для `siha-billing/`.
- `appaz-vpn/` содержит также средства развёртывания VPN-нод. `ansible/`, `docs/`, прежние инструкции и хуки `.claude/` относятся к старой инфраструктуре. Не запускать по ним операции.

<!-- checkpoint -->

## Последний снимок

2026-12-27T20:22:22+00:00 · `checkpoint` · HEAD `89d219f`

### Git на момент чтения

    ## main...origin/main
     M README.md
     M SESSION_STATE.md
     M VPN_IMPERIA_API.md
     M VPN_IMPERIA_AUDIT.md
     M VPN_IMPERIA_PRODUCT.md
     M siha-billing/api/admin/__init__.py
     M siha-billing/api/admin/_common.py
     M siha-billing/api/admin/auth.py
     D siha-billing/api/admin/conn_templates.py
     D siha-billing/api/admin/content.py
     M siha-billing/api/admin/dashboard.py
     D siha-billing/api/admin/debug_keys.py
     D siha-billing/api/admin/edge_domains.py
     D siha-billing/api/admin/node_tokens.py
     D siha-billing/api/admin/payments.py
     D siha-billing/api/admin/server_flags.py
     D siha-billing/api/admin/servers.py
     D siha-billing/api/admin/users.py
     M siha-billing/api/admin_app.py
     D siha-billing/api/admin_panel.py
     M siha-billing/api/customer.py
     M siha-billing/api/web.py
     M siha-billing/bot/bot.py
     D siha-billing/bot/bot_content.py
     M siha-billing/bot/support_bot.py
     M siha-billing/bot/tg_session.py
     M siha-billing/business_settings.json.example
     M siha-billing/check_package.py
     D siha-billing/core/app_links.py
     M siha-billing/core/arq_client.py
     M siha-billing/core/auth.py
     M siha-billing/core/cloudflare.py
     M siha-billing/core/config.py
     D siha-billing/core/crypto.py
     D siha-billing/core/domain_blacklist.py
     M siha-billing/core/http_client.py
     M siha-billing/core/imperia.py
     M siha-billing/core/metrics.py
     D siha-billing/core/node_ssh.py
     D siha-billing/core/rapira.py
     M siha-billing/core/simulation.py
     M siha-billing/core/utils.py
     M siha-billing/frontend/admin_dashboard.html
     M siha-billing/frontend/static/admin_dashboard.css
     M siha-billing/frontend/static/admin_dashboard.js
     M siha-billing/local.py
     D siha-billing/panel/xray_anti_share.py
     D siha-billing/panel/xray_api.py
     D siha-billing/panel/xray_json.py
     D siha-billing/panel/xray_reconcile.py
     D siha-billing/panel/xray_retry.py
     D siha-billing/scripts/audit/sub_norm_sha.py
     D siha-billing/scripts/backfill_bypass_quota.py
     D siha-billing/scripts/backfill_canonical_email.py
     D siha-billing/scripts/backfill_last_online.py
     D siha-billing/scripts/check_migration.py
     D siha-billing/scripts/cleanup_node_ids.py
     D siha-billing/scripts/cleanup_orphans.py
     D siha-billing/scripts/compact_user_ids.py
     D siha-billing/scripts/diag_config.py
     D siha-billing/scripts/diag_payment_qr.py
     D siha-billing/scripts/diag_proxy_pool.py
     D siha-billing/scripts/diag_secrets.py
     D siha-billing/scripts/diag_short_uuid.py
     D siha-billing/scripts/diag_sub_cache.py
     D siha-billing/scripts/diag_sub_url.py
     D siha-billing/scripts/diag_tiers.py
     D siha-billing/scripts/diag_time.py
     D siha-billing/scripts/encrypt_server_passwords.py
     D siha-billing/scripts/hard_delete_user.py
     D siha-billing/scripts/heal_short_uuid_nodes.py
     D siha-billing/scripts/make_test_bypass_keys.py
     M siha-billing/scripts/migrate.py
     D siha-billing/scripts/migrate_to_per_device.py
     D siha-billing/scripts/notify_topup_idle_once.py
     D siha-billing/scripts/plan_regrid_once.py
     D siha-billing/scripts/prune_rollback_tags.py
     D siha-billing/scripts/refund_tier_diff.py
     D siha-billing/scripts/repair_broadcast_inactive.py
     D siha-billing/scripts/report_phantom_resume.py
     D siha-billing/scripts/report_unactivated_devices.py
     D siha-billing/scripts/reset_traffic_snapshots.py
     D siha-billing/scripts/retier_plan_devices.py
     D siha-billing/scripts/rollback_billing.py
     D siha-billing/scripts/systemd/sihaalert@.service
     D siha-billing/scripts/systemd/sihaautodelete.service
     D siha-billing/scripts/systemd/sihaautodelete.timer
     D siha-billing/scripts/systemd/sihabackfill@.service
     D siha-billing/scripts/systemd/sihabilling.service
     D siha-billing/scripts/systemd/sihabilling.timer
     D siha-billing/scripts/systemd/sihabonus.service
     D siha-billing/scripts/systemd/sihabonus.timer
     D siha-billing/scripts/systemd/sihabypass.service
     D siha-billing/scripts/systemd/sihabypass.timer
     D siha-billing/scripts/systemd/sihacleanup.service
     D siha-billing/scripts/systemd/sihacleanup.timer
     D siha-billing/scripts/systemd/sihageo-update.service
     D siha-billing/scripts/systemd/sihageo-update.timer
     D siha-billing/scripts/systemd/sihamigrate.service
     D siha-billing/scripts/systemd/sihanotify-balance.service
     D siha-billing/scripts/systemd/sihanotify-balance.timer
     D siha-billing/scripts/systemd/sihanotify-bonus.service
     D siha-billing/scripts/systemd/sihanotify-bonus.timer
     D siha-billing/scripts/systemd/sihanotify-nudges.service
     D siha-billing/scripts/systemd/sihanotify-nudges.timer
     D siha-billing/scripts/systemd/sihanotify-pending.service
     D siha-billing/scripts/systemd/sihanotify-pending.timer
     D siha-billing/scripts/systemd/sihanotify-topup-idle.service
     D siha-billing/scripts/systemd/sihanotify-topup-idle.timer
     D siha-billing/scripts/systemd/sihapartner-convert.service
     D siha-billing/scripts/systemd/sihapartner-convert.timer
     D siha-billing/scripts/systemd/siharollback-billing.service
     D siha-billing/scripts/systemd/sihatest-notify@.service
     D siha-billing/scripts/test_notify.py
     D siha-billing/scripts/test_referral_v2_setup.sql
     D siha-billing/scripts/test_smtp.py
     D siha-billing/scripts/unit_failed.py
     D siha-billing/scripts/verify_inbound_client_stream.py
     D siha-billing/stores/activation.py
     D siha-billing/stores/admin_unlock.py
     D siha-billing/stores/auto_delete.py
     D siha-billing/stores/billing.py
     D siha-billing/stores/bonus_lifecycle.py
     D siha-billing/stores/bypass.py
     D siha-billing/stores/bypass_settings.py
     D siha-billing/stores/cdn_fronts_store.py
     D siha-billing/stores/cdn_templates.py
     D siha-billing/stores/chargeback.py
     M siha-billing/stores/checkout.py
     M siha-billing/stores/config_files.py
     D siha-billing/stores/conn_templates.py
     D siha-billing/stores/deploy_ops.py
     D siha-billing/stores/deploy_versions.py
     D siha-billing/stores/device_service.py
     D siha-billing/stores/dispute.py
     D siha-billing/stores/domain_store.py
     D siha-billing/stores/edge_domains.py
     D siha-billing/stores/edge_master.py
     D siha-billing/stores/edge_preflight.py
     D siha-billing/stores/edge_proxy.py
     D siha-billing/stores/egress_key.py
     D siha-billing/stores/entry_tokens.py
     D siha-billing/stores/hwid_connections.py
     D siha-billing/stores/inbound_overrides_store.py
     D siha-billing/stores/master_ips.py
     D siha-billing/stores/master_realip.py
     D siha-billing/stores/node_alerts.py
     D siha-billing/stores/node_cleanup.py
     D siha-billing/stores/node_enroll.py
     D siha-billing/stores/node_notify.py
     D siha-billing/stores/node_orchestrator.py
     D siha-billing/stores/node_token_auth.py
     D siha-billing/stores/node_tokens.py
     M siha-billing/stores/notifications.py
     M siha-billing/stores/notifications_store.py
     D siha-billing/stores/partner_store.py
     D siha-billing/stores/payment_alerts.py
     D siha-billing/stores/payment_reconcile.py
     D siha-billing/stores/payments.py
     D siha-billing/stores/pool_overrides.py
     D siha-billing/stores/pool_store.py
     D siha-billing/stores/promo_store.py
     D siha-billing/stores/prorate.py
     D siha-billing/stores/proxy_pool.py
     D siha-billing/stores/server_flags.py
     D siha-billing/stores/server_store.py
     D siha-billing/stores/short_uuid.py
     D siha-billing/stores/site_content_store.py
     D siha-billing/stores/sub_buttons.py
     M siha-billing/stores/sub_cache.py
     D siha-billing/stores/sub_cert.py
     D siha-billing/stores/sub_settings.py
     D siha-billing/stores/sub_swr.py
     M siha-billing/stores/support_store.py
     D siha-billing/stores/telemetry_store.py
     D siha-billing/stores/topup_idle.py
     D siha-billing/stores/trial_store.py
     D siha-billing/stores/users_store.py
     M siha-billing/tests/browser_offline.cjs
     M siha-billing/tests/check_customer_api.py
     M siha-billing/tests/check_storage.py
     M siha-billing/tests/conftest.py
     D siha-billing/tests/smoke_xray.py
     D siha-billing/tests/test_activation.py
     D siha-billing/tests/test_admin_servers_pools.py
     D siha-billing/tests/test_admin_unlock.py
     D siha-billing/tests/test_app_bridge.py
     D siha-billing/tests/test_app_links.py
     M siha-billing/tests/test_audit_remediation.py
     D siha-billing/tests/test_auto_delete.py
     D siha-billing/tests/test_balance_change_record.py
     D siha-billing/tests/test_billing_cache_flush.py
     D siha-billing/tests/test_bonus_lifecycle.py
     D siha-billing/tests/test_bot_content_cache_sentinel.py
     D siha-billing/tests/test_bot_menu_ux.py
     D siha-billing/tests/test_bot_v2.py
     M siha-billing/tests/test_brand.py
     D siha-billing/tests/test_bridge_client.py
     M siha-billing/tests/test_business_settings.py
     D siha-billing/tests/test_bypass.py
     D siha-billing/tests/test_bypass_settings.py
     D siha-billing/tests/test_cabinet_js.py
     D siha-billing/tests/test_cabinet_status.py
     D siha-billing/tests/test_cdn_reserve.py
     D siha-billing/tests/test_cdn_templates.py
     D siha-billing/tests/test_chargeback.py
     D siha-billing/tests/test_cleanup.py
     D siha-billing/tests/test_client_update_payload.py
     M siha-billing/tests/test_config_files.py
     M siha-billing/tests/test_config_files_flush.py
     D siha-billing/tests/test_conn_templates.py
     D siha-billing/tests/test_csrf_origin.py
     D siha-billing/tests/test_delete_confirm.py
     D siha-billing/tests/test_deploy_ops.py
     D siha-billing/tests/test_deploy_versions.py
     D siha-billing/tests/test_device_resume.py
     D siha-billing/tests/test_device_service_async.py
     D siha-billing/tests/test_device_status_dots.py
     D siha-billing/tests/test_device_status_label.py
     D siha-billing/tests/test_edge_domains.py
     D siha-billing/tests/test_edge_master.py
     D siha-billing/tests/test_edge_preflight.py
     D siha-billing/tests/test_edge_proxy.py
     D siha-billing/tests/test_egress_key.py
     D siha-billing/tests/test_eligible_inbounds.py
     D siha-billing/tests/test_entry_tokens.py
     M siha-billing/tests/test_error_context.py
     D siha-billing/tests/test_fp_no_default.py
     D siha-billing/tests/test_geo_files.py
     D siha-billing/tests/test_hwid.py
     D siha-billing/tests/test_hwid_connections.py
     D siha-billing/tests/test_hysteria_two_profiles.py
     M siha-billing/tests/test_imperia_checkout.py
     M siha-billing/tests/test_imperia_devices.py
     M siha-billing/tests/test_imperia_isolation.py
     M siha-billing/tests/test_imperia_local.py
     D siha-billing/tests/test_impersonate_frame.py
     D siha-billing/tests/test_inbound_client_stream.py
     D siha-billing/tests/test_invite_referral.py
     D siha-billing/tests/test_last_online.py
     D siha-billing/tests/test_lava.py
     D siha-billing/tests/test_lifeline_links.py
     D siha-billing/tests/test_limits_for_server.py
     D siha-billing/tests/test_master_ips.py
     D siha-billing/tests/test_master_realip.py
     D siha-billing/tests/test_nightly_node_restart.py
     D siha-billing/tests/test_node_alerts.py
     D siha-billing/tests/test_node_cleanup.py
     D siha-billing/tests/test_node_enroll.py
     D siha-billing/tests/test_node_notify.py
     D siha-billing/tests/test_node_orchestrator.py
     D siha-billing/tests/test_node_ssh.py
     D siha-billing/tests/test_node_token_auth.py
     D siha-billing/tests/test_node_tokens.py
     D siha-billing/tests/test_notify_greeting_daily.py
     D siha-billing/tests/test_notify_nudges.py
     D siha-billing/tests/test_notify_refund.py
     M siha-billing/tests/test_notify_retry.py
     D siha-billing/tests/test_notify_topup_kb.py
     D siha-billing/tests/test_origin_marked_exits.py
     D siha-billing/tests/test_panel_base_url.py
     D siha-billing/tests/test_panel_path_label.py
     D siha-billing/tests/test_panel_timeout.py
     D siha-billing/tests/test_partial_billing.py
     D siha-billing/tests/test_partner.py
     D siha-billing/tests/test_pay_site_only.py
     D siha-billing/tests/test_payment_alerts.py
     D siha-billing/tests/test_payment_disputed.py
     D siha-billing/tests/test_payment_methods.py
     D siha-billing/tests/test_payment_network_errors.py
     D siha-billing/tests/test_payment_proxy_fallback.py
     D siha-billing/tests/test_payment_reconcile.py
     D siha-billing/tests/test_payment_selfheal.py
     D siha-billing/tests/test_pending_activation.py
     D siha-billing/tests/test_phantom_resume.py
     D siha-billing/tests/test_pool_overrides.py
     D siha-billing/tests/test_promo_censor.py
     D siha-billing/tests/test_promo_extend.py
     D siha-billing/tests/test_prorate.py
     D siha-billing/tests/test_proxy_pool.py
     D siha-billing/tests/test_reconcile.py
     D siha-billing/tests/test_refund_flag.py
     D siha-billing/tests/test_resolve_inbound_by_port.py
     D siha-billing/tests/test_resume_xray_defer.py
     D siha-billing/tests/test_rotate_inplace.py
     D siha-billing/tests/test_rotate_limits.py
     D siha-billing/tests/test_server_flags.py
     D siha-billing/tests/test_server_store_async.py
     D siha-billing/tests/test_short_uuid.py
     D siha-billing/tests/test_site_content_listener.py
     D siha-billing/tests/test_sticky_resolution.py
     D siha-billing/tests/test_sub_activated_notify.py
     D siha-billing/tests/test_sub_buttons.py
     D siha-billing/tests/test_sub_cert.py
     D siha-billing/tests/test_sub_failsoft.py
     D siha-billing/tests/test_sub_fetch_budget.py
     D siha-billing/tests/test_sub_filter_decision.py
     D siha-billing/tests/test_sub_norm_sha.py
     D siha-billing/tests/test_sub_settings.py
     D siha-billing/tests/test_sub_swr.py
     D siha-billing/tests/test_sub_warm.py
     M siha-billing/tests/test_subscriptions.py
     M siha-billing/tests/test_support_sessions.py
     M siha-billing/tests/test_support_store.py
     D siha-billing/tests/test_sync_orphan_heal.py
     D siha-billing/tests/test_telemetry_store.py
     D siha-billing/tests/test_template_client_stream.py
     D siha-billing/tests/test_tg_webapp.py
     D siha-billing/tests/test_tgwebapp_session_clear.py
     D siha-billing/tests/test_topup_idle.py
     D siha-billing/tests/test_topup_needed.py
     D siha-billing/tests/test_transient_panel_error.py
     D siha-billing/tests/test_unit_failed.py
     D siha-billing/tests/test_vless_id.py
     D siha-billing/tests/test_xray_api_pool.py
     D siha-billing/tests/test_xray_json.py
     D siha-billing/tests/test_xray_retry_stale.py
     M siha-billing/verify_offline.py
     M siha-billing/workers/arq_worker.py
     D siha-billing/workers/auto_delete.py
     D siha-billing/workers/bonus_lifecycle.py
     D siha-billing/workers/broadcast.py
     D siha-billing/workers/bypass_billing.py
     D siha-billing/workers/cleanup.py
     D siha-billing/workers/notify_balance.py
     D siha-billing/workers/notify_bonus_reminder.py
     D siha-billing/workers/notify_nudges.py
     D siha-billing/workers/notify_pending_activation.py
     D siha-billing/workers/notify_topup_idle.py
     D siha-billing/workers/partner_convert.py
     D siha-billing/workers/traffic_collector.py
    ?? siha-billing/scripts/009_retire_billing.sql
    ?? siha-billing/tests/test_retired_billing.py

<details>
<summary>Решения, задачи и Beget на момент снимка</summary>

### Ключевые решения

- 2026-12-27. Владелец утвердил этап 7.6. Для 7.7 обязательна проверка роли на уровне API. «Только чтение» исключает изменение, удаление и запуск действий. «Полный доступ» управляет правами по Telegram ID. Реальные боты и внешние рассылки по-прежнему выключены.

- 2026-12-27. Уточнение владельца 7.6 заменяет расчёт билетов по месяцам. В каждом тарифе и в пробном доступе задаётся целое число базовых билетов от 0, независимо от дней. Дополнительно отдельный тумблер акции (по умолчанию выключен) выдаёт билет за каждые X ₽ реальных денег после скидки и реферального баланса. Остаток копится между оплатами и апгрейдами участника в пределах акции. В XLSX и CSV только участники с телефоном, нумерация заново от 1 до N.

- 2026-12-27. Владелец утвердил комбинированную JSON-подписку. Первым профилем «Автовыбор» со всеми выходами доступных нод, observatory и balancer со стратегией leastPing. Затем по одному ручному профилю на ноду или страну. Запрещены plain и vless://. Перед живыми испытаниями реальных 3x-ui владельцу нужен вход в админку на test.klac.website для самостоятельного добавления тестовой ноды.

- 2026-12-27. Владелец выбрал при понижении тира оставлять недавно использованные устройства, остальные отключать. На этапе 7.4 учитывается последний успешный GET подписки. При равном времени приоритет меньшего номера.

- 2026-12-27. Уточнения владельца 7.3. Обе выплаты только пригласившему. Самоначислений нет, запрет также закреплён в 004. До первого отдельного платежа строго свыше порога ждём, бонус не сгорает. За первый подходящий платёж +50 ₽, затем 10% со всех следующих денежных оплат. Учитывать все операции, включая платный пробный доступ. База — фактически уплаченные деньги после скидки и списания реферального баланса.

- 2026-12-27. Владелец полностью утвердил этап 6 (6.1–6.7) и прототип Imperial Premium. [Спецификация](VPN_IMPERIA_PRODUCT.md) имеет приоритет над ранними предложениями. Для кликабельного макета 6.7 согласован Imperial Premium — графит, тёплое золото, строгая типографика.
- Доступ всем, канал добровольный, Telegram и email объединяются. Пробный доступ на одно устройство, включение, дни и цена от 0 ₽ в админке. Промокоды. Одна основная активная подписка. Прямая оплата, без общего кошелька и ежедневных списаний. duration_days, название, итоговая цена, фиксированный лимит или тиры. Старт после оплаты, продление от окончания, апгрейд пропорционально остатку, понижение при продлении, автопродление по выбору.
- Одна общая открытая ссылка без API HAPP. Обновление ссылки в ЛК и боте. На GET /sub лимит по HWID, без него и при нехватке слотов для нового устройства — разные JSON-заглушки. Адаптировать замену и сброс HWID. На каждой ноде 3x-ui клиент на устройство, email `{shortId}_{subId}_{deviceNum}`, limitIp = 4. Независимая ротация по HWID при первом /sub после TTL, интервал и TTL 24 часа с настройкой в админке, profile-update-interval, принудительно через 72 часа даже без запроса.
- deploy.sh при будущей установке включает subEnable=true, subJsonEnable=true, subJsonAlwaysArray=true и корректный subJsonPath. С каждой ноды получать полный JSON клиента, извлекать proxy-outbounds, на /sub выдавать единый JSON без plain/vless. Недоступные ноды пропускать и повторять попытку на каждом запросе.
- Гибридный бот, «Кабинет» открывает Mini App. В reply только «🏠 Главное меню», остальное inline. Два нажатия до оплаты покупки или продления. Сразу копируемая ссылка и диплинки Happ, INCY, v2rayTun без выбора ОС. Настраиваемые напоминания с «Продлить» за 3 дня, день, 3 часа и при истечении. Сохранить основу поддержки, включая историю, вложения и операторов.
- Реферальный баланс в рублях. За первое пополнение реферала строго > 100 ₽ начислить 50 ₽, затем 10% последующих, параметры в админке. При розыгрыше списание по умолчанию запрещено, разрешается флагом акции.
- Обязательный модуль запуска — розыгрыш. Число билетов задаётся по тарифу, дополнительно за каждые X ₽, включая апгрейд. После покупки во время акции «Добавить номер телефона», вручную без SMS, изменение через профиль, бота и поддержку. Массовое «Напомнить добавить номер» участникам с билетами без телефона. XLSX и CSV, одинаковая сортировка, строка на билет, нумерация 1…N. Выдача прав по Telegram ID через Mini App, «Полный доступ» и «Только чтение».

- Новый коммерческий проект для блогера. Старый прод и все его интеграции полностью исключены. Разрешённое тестовое окружение указано в `AGENTS.md`.
- Код можно менять без требований к сохранению прежней реализации. Цель — переработка бэкенда, сайта и Telegram-бота с новым дизайном и удобными пользовательскими сценариями.
- Контекст хранится в этом файле. Перед сжатием сохраняется один последний снимок рабочих записей и Git. Переписка, содержимое файлов, секреты и сетевые проверки в снимок не входят.

### Текущие задачи

- 2026-12-27. Утверждённый 7.4 отправлен в main (`92d1080`), хеш сверен с GitHub. Утверждённый 7.5 отправлен в main (`b1508fe`), SHA совпал с GitHub, дерево после отправки чистое. 7.6 утверждён и отправлен в main (`6bff5ce`), SHA совпал с GitHub, дерево чистое после пуша. Этап 7.7 утверждён и отправлен в main (`cd39d88`), SHA совпал с GitHub, рабочее дерево после пуша чистое. Этап 7.8 утверждён и отправлен в main (`89d219f`), SHA совпал с GitHub, дерево после пуша чистое. Этап 7.9 утверждён владельцем и подготовлен к отправке в main. Далее 8.1 — дизайн-система Imperial Premium и адаптивные публичные страницы с приоритетом мобильного вида.
- 2026-12-27. [Миграция 009](siha-billing/scripts/009_retire_billing.sql) установлена и повторно проверена на Windows local и test и Beget test. SQL 001–009 не менять, следующий номер 010. SHA-256 версии 009 — 8ab30155d94a2d87eacc7f2ac8b84a1b499c3e52e0c55c2bb1fa3f840d9b6992. У imperia_app отозваны права на старые таблицы, обычный кошелёк заблокирован ограничением нулевого остатка. История сохранена. На Windows test одна неактивная запись plans, активных нет.
- Итог 7.9. Из siha-billing удалены 274 файла, включая 120 тестовых модулей снятых функций. Не восстанавливать старую логику пополнений, списаний, шифрования, внешних интеграций и выдачи конфигов из кеша. Добавлены [регрессионные проверки](siha-billing/tests/test_retired_billing.py) и расширен [сквозной тест](siha-billing/tests/check_customer_api.py). Windows 630 прошли и 3 POSIX пропущены, Linux 633 прошли, без предупреждений pytest. Ruff 0.9.7 и UP038, сборка 126 файлов, имитаторы и Chromium (7 сценариев, 68 перехваченных запросов и 0 внешних). Отдельно tests/check_storage.py прошёл на Windows с --postgres-only и на Beget с Redis. Оба кластера Windows остановлены.
- После обновления старые клиентские cookie недействительны. Сеанс v1 хранится в Redis до суток. Вход в API реализован, на прежнем лендинге заглушка. Файлы настроек прежних цен и пополнений не использовать. Этап 8 включает адаптивную публичную часть, вход и связывание способов авторизации, кабинет и Mini App, покупки, устройства и ссылку, рефералов, промокоды, билеты, телефон и поддержку. В админке — управление тарифами, нодами, доступами, розыгрышами, напоминаниями и экспортом. Перед живыми нодами нужен защищённый доступ владельца на test.klac.website. Реальные ноды, провайдеры и Telegram по-прежнему не подключены.
- [Миграция 008](siha-billing/scripts/008_api.sql) применена с проверкой повторного запуска в Windows local и test и Beget test. SHA-256 версии 008 — d58c0b2e0d2a9f114587ac2cd9825b3fa924474dcef30b45ba29c9be30f70b97.
- [Справочник API v1](VPN_IMPERIA_API.md), [HTTP](siha-billing/api/customer.py), [общие операции](siha-billing/stores/cabinet.py), [адаптеры для обоих ботов](siha-billing/bot/imperia_api.py). Сайт и Mini App обращаются к /api/v1. Профиль, каталог, пробный, предварительный расчёт без бронирования, заказ и история, ссылка и устройства, приглашение по UUID, реферальный баланс, промокод, розыгрыш и телефон. Доверенный record_payment не доступен через клиентский API. Для /admin/api/v1 отдельный процесс и прежние проверки пары метода и пути. В просмотр добавлена сводка, персональные данные и обращения только с полным доступом.
- [Поддержка](siha-billing/stores/cabinet_support.py) использует общий журнал, темы, историю, счётчик непрочитанных, ответы, закрытие сессий и вложения до 2 МиБ в PostgreSQL. Отправка в форум и polling выключены. Рабочие решения на проверку — сессия v1 до суток, регистрация по проверенному Telegram ID при первом входе, сайт пока только для существующего подтверждённого email, автопродление хранит выбор. Впереди подтверждение нового email и безопасное связывание способов входа, запуск реального бота, провайдер и списания. Форма /draw переведена на v1. Для Secure cookie нужен HTTPS. Тесты через ASGI.
- Итог 7.8. Windows 2852 прошли и 3 POSIX пропущены, Linux 2855 прошли. По семь предупреждений pytest, отдельно настройка pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, 212 файлов сборки, имитаторы и Chromium (семь сценариев, 69 перехваченных запросов и 0 внешних). Тесты включают повтор заказа через бота, изоляцию двух аккаунтов, запреты Read-only, поддержку, вход и отзыв сессии. Обновлены README, аудит и спецификация, добавлен VPN_IMPERIA_API.md.

- [Миграция 007](siha-billing/scripts/007_admin_access.sql) применена и повторно проверена в Windows local и test и Beget test. Версии 001–007 не менять. [Управление правами](README.md#доступ-в-админку--этап-77). Пароль владельца оставлен для первого назначения и восстановления. Срок входа 8 часов, старые cookie недействительны. Вход в Telegram через /admin/mini с подписью Ed25519 для ID нового бота, без bot token. Срок initData 5 минут, повтор запуска запрещён. Telegram-сессия в защищённой cookie, хеш в PostgreSQL. Нужен числовой ID @test_my_vpnbot в .imperia/<профиль>/admin_bot_id перед живой проверкой. Сейчас ID не настроен, маршрут публично не открыт.
- /admin/access и /admin/api/access для полных прав. Собственную роль менять нельзя. При смене и отзыве прав проверяется предыдущее значение и инициатор, в журнале нет секретов. При каждом запросе сервер сверяет роль из БД и метод с путём. Для просмотра отдельная страница и пять GET API без телефонов, доступа к файлам, экспорта и действий. Понижение применяется со следующего запроса. Для повышения нужен новый вход. При отзыве даже повторное назначение не оживляет старые сессии.
- Итог 7.7. Windows 2815 прошли и 3 POSIX пропущены, Linux 2818 прошли без пропусков. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, сборка 205 файлов, имитаторы, Chromium (семь сценариев, 69 перехваченных запросов, 0 внешних). Проверена матрица маршрутов, прямые запросы при обеих ролях, просроченные и изменённые данные запуска, повтор и отзыв. Подпись тестировалась с временными ключами, реальный Telegram не подключался. Обновлены README, аудит и спецификация.

- [Миграция 006](siha-billing/scripts/006_draws.sql) установлена дважды без повторных изменений на Windows local и test и Beget test. Версии 001–006 не менять. [Правила 7.6](README.md#розыгрыши-и-билеты--этап-76). Количество билетов задаётся в «Тарифах» и «Пробном доступе». Порог и тумблер — в «Рефералы, розыгрыши и промокоды». Базовое число фиксируется при оформлении, начисление в транзакции активации под блокировкой плательщика, одна запись draw_awards на заказ. Апгрейд даёт только дополнительные билеты.
- Утверждённые решения 7.6. По умолчанию базовых билетов 0, порог 350 ₽ с выключенным тумблером. При бесплатном или полностью покрытом заказе начисляется только настроенная база. Берём активную акцию и её правила на момент подтверждения. При выключении доплат остаток сохраняется без накопления, при смене X учитывается со следующей денежной оплатой. При повторном использовании кода история сохраняется. Для отдельного розыгрыша нужен новый код. Правила возвратов и срок окончательной фиксации списка ещё открыты.
- [Профиль](siha-billing/api/draw_profile.py) /draw и /api/draw только с сессией, POST с CSRF. Изменение через администратора по ID пользователя и номеру обращения, событие без самого телефона. Номер обращения пока не связан с реальным чатом. Рассылка запускается на имитаторе. Реальные интеграции и приглашение добавить телефон с экрана покупки остаются на этапы сайта и ботов.
- Выгрузка XLSX (лист «Эфир») и CSV (UTF-8 BOM, разделитель точка с запятой) без заголовков, телефон во второй колонке. Фильтр до нумерации, сортировка по подтверждению и ID начисления, в пределах начисления по позиции. Общий снимок при подготовке обоих файлов. Для новых данных подготовить заново. В Excel при импорте CSV выбрать тип «Текст» для телефона.
- Проверки 7.6. Windows 2788 прошли и 3 POSIX пропущены, Linux 2791 прошёл без пропусков. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, сборка 197 файлов, имитаторы и Chromium (47 запросов на четырёх страницах, 0 внешних). Проверены 72 000 строк в обоих форматах, отсутствие дублей ID, контроль начала, середины и конца. В PostgreSQL проверены заморозка базы заказа, повтор платежа, остатки после скидки, реферальных рублей и апгрейда, разные акции, изменение телефона, отбор 14 из 40 билетов. Документация обновлена.

- [Агрегатор](siha-billing/panel/subscription_json.py) получает по HTTPS полные JSON через /json/{subId}. Проверяет ключ конкретной ноды и уникальность тегов. Лимиты на ноду — 4 секунды, 1 МиБ, до 64 выходов, одновременно до 8 запросов. Зонд клиента для leastPing на стенде — https://test.klac.website/ раз в минуту. На каждом GET все назначенные ноды запрашиваются заново. Без пригодных выходов 503 и []. Перед выдачей повторно проверяются ссылка, активный период, устройство и поколение ключа.
- Веб и воркер на стенде используют LocalNodes, тестовый HTTP-транспорт возвращает полные синтетические документы 3x-ui без внешней сети. Реальные ноды, импорт в клиенты и измерение задержки в Xray ещё не проверены. Перед живым тестом подключить назначение настоящих нод и синхронизацию их клиентов. [deploy.sh](appaz-vpn/deploy/deploy.sh) был отключённой заглушкой. Реализован явный шаг --configure-3x-ui для уже инициализированной БД новой панели перед запуском. subEnable, subJsonEnable, subJsonAlwaysArray включены, subJsonPath=/json/. Другие старые установщики по-прежнему запрещены. Не запускать на Beget для установки панели.
- Итог 7.5. Windows 2754 прошли и 3 POSIX пропущены, Linux 2757 прошли полностью. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, сборка 191 файла, имитаторы и Chromium прошли. На временной SQLite проверены сам скрипт, повторный запуск и откат при конфликте, на временных таблицах PostgreSQL 17/18 проверен общий SQL. Обновлены README, аудит и спецификация. Миграции БД не требовались.
- Обязательное условие перед живой проверкой реальных нод 3x-ui — подготовить владельцу рабочий защищённый доступ в админку на `test.klac.website` и возможность самостоятельно добавить тестовую ноду через интерфейс. Заранее админку не публиковать. Пароли и токены не записывать в Git и файлы контекста.

- 2026-12-27. Этап 7.3 отправлен в main (`0512f55`), хеш проверен. Перед коммитом 109 профильных тестов и Ruff 0.9.7 прошли. В тесте PostgreSQL бонус и процент поступили только пригласившему, оба плательщика получили 0. Самоначислений и тумблера нет. Ранее в main этапы 6 (`4be70d5` и [Imperial Premium](output/pdf/VPN-Imperia-Imperial-Premium.pdf)), 7.1 (`50f42c5`) и 7.2 (`e8e8fcc`).
- [Миграция 005](siha-billing/scripts/005_devices.sql) применена после 001–004 в Windows local, test и Beget test, повторное применение проверено. Эти файлы не редактировать. Каталог без утверждённых цен. Старые тарифы, кошельки и ежедневные списания отключены.
- [Хранилище устройств](siha-billing/stores/subscription_devices.py), core/device_access.py, panel/imperia_local.py. В веб-процессе subscription_link возвращает общую подписанную HTTPS-ссылку, renew=True меняет версию без смены ключей. Новый GET /sub/{token} работает внутри стенда без прежнего кэша, записывает отпечаток X-HWID и выдаёт комбинированный массив профилей из ответов имитатора двух нод. Для отсутствующего HWID и исчерпания мест разные заглушки blackhole. Доступны список, удаление, блокировка, разблокировка и сброс. Временный запрет после удаления и сброса — час. При свободном слоте приостановленный HWID может привязаться снова с новыми ключами.
- В админке «Подписка» настраиваются TTL и profile-update-interval отдельно в часах от 1 до 72, исходно 24. Воркер maintain_devices при запуске и раз в минуту проверяет срок 72 часа, смену периода и повторы. Для работы по расписанию нужен запущенный воркер. При полном отказе нод 503 и пустой JSON. Реального доступа пока нет.
- Итог 7.4. Windows 2715 прошли и 3 POSIX пропущены, Linux 2718 прошли полностью. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. Ruff 0.9.7 полностью и отдельно UP038, сборка 190 файлов, имитаторы и Chromium прошли. 34 перехваченных запроса на трёх страницах, внешних 0. В PostgreSQL проверены гонка за последний слот и ротацию, смена ссылки, восстановление ноды, окончание доступа, переход с пяти на два устройства. Время в тестах задано явно. Обновлены README, аудит и спецификация.
- [Заказы](siha-billing/stores/subscriptions.py) принимают promo_code и referral_kopecks. Счёт order.invoice_at(at) только на денежную часть cash_kopecks. Внутренний record_payment заменил confirm_order. В транзакции активируется подписка, списывается реферальный баланс, начисляется бонус. Повтор не меняет результат. При отказе отменяем ожидающий заказ, поздние и спорные платежи попадают в review.
- [Логика](siha-billing/core/billing.py) и [хранилище](siha-billing/stores/subscription_billing.py) используют отдельные журналы subscription_payments и referral_entries. Привязка bind_referrer через users.invited_by перед первым заказом. В локальной админке «Пробный доступ», «Рефералы и промокоды» и «Платежи». Настраиваются порог, бонус, процент, активный розыгрыш и его флаг. Проверка запрета при оформлении и перед списанием. Начисление билетов добавлено в 7.6.
- Рабочие решения 7.3 на проверку. Скидка фиксированная или процентная, до полной цены, затем выбранная сумма баланса. Один код на заказ, однократно на аккаунт. Общий лимит и срок, резерв до подтверждения, отмены или истечения заказа. При полном покрытии доступ активируется сразу. Доли округляются до копейки с половиной вверх. Подробности в [README](README.md).
- Проверки 7.3. Windows 2685 прошли, пропущены три POSIX. Linux 2688 прошли без пропусков. По 7 предупреждений pytest, отдельно предупреждение конфигурации pytest-asyncio. На обеих системах прошли Ruff 0.9.7 (полностью и отдельно UP038), сборка 186 файлов, имитаторы и Chromium (32 перехваченных запроса на трёх страницах, внешних 0). Проверены интерфейс настроек, выпуск и отключение промокода, просмотр сверки, авторизация и валидация API. Обновлены README, аудит и спецификация.
- Утверждённые правила 7.2. Один ожидающий заказ на аккаунт, 15 минут или до окончания периода при апгрейде. Пробный по умолчанию выключен, 3 дня, 0 ₽. Однократно на одно устройство до первой покупки. Бесплатный начинается при оформлении, платный при подтверждении. Покупка сохраняет остаток пробного периода. Продление после перерыва от подтверждения, понижение только с нового периода. Повышение только текущего периода, расчёт по точному остатку UTC с округлением половины вверх, нулевую доплату отклоняем. Подробнее в [README](README.md).
- До подключения платежей выбрать провайдера, реализовать проверку подлинности уведомлений, согласовать возвраты и коррекцию вознаграждений. Боты и реальные платежи пока запрещены.
- Ранее завершены [статический аудит](VPN_IMPERIA_AUDIT.md) и [реестр 666 файлов](VPN_IMPERIA_INVENTORY.csv) версии `f2f932e`. Команды стенда — в [README](README.md).
- Этап 4. `siha-billing/local.py simulate` работает в памяти в профилях local и test. Имитаторы оплаты, Telegram, почты, панели VPN, DNS, геоданных и ссылок в `core/simulation.py`. Явные зависимости в `stores/checkout.py`, общий запрос счёта сайта и бота. Проверены одно зачисление при повторе, отказ, отмена, сбои и повтор доставки, отключение по сроку и повтор задания панели. Обработчики веб-заказа и повторного платежа дополнительно проверены с имитацией хранилища.
- Этап 5. Из `siha-billing/` запускать `..\.venv\Scripts\python.exe -I -B verify_offline.py`. Перехват DNS, сокетов, HTTP, SSH, SMTP и запуска программ. Убраны 27 скрытых попыток доступа старых тестов к локальным PostgreSQL и Redis. Проверены кнопки, декодированные QR сайта и бота, MIME, CSV, Xray, задачи воркера и ограничения API. Ссылки на CDN удалены из шаблонов, DNS и зонд Xray локальные. Внешние стили и инструменты админки остаются недоступны.
- На Windows Python 3.13, pytest 9.2.0, pytest-asyncio 1.5.0, Ruff 0.17.5 отличаются от CI. На Beget установлены зависимости из requirements.txt и requirements-dev.txt. Для обеих платформ используется Playwright Core 1.58.0.
- Веб открывает просмотр и подписанный GET тестовой подписки. Админка ограничена настройками, управлением доступами, розыгрышами и просмотром событий платежей. Боты, реальные отправки, публичная выдача конфигураций и операции старой инфраструктуры отключены.
- Определение PreCompact проверено на имитации manual и auto. Подтверждение в Settings → Hooks или `/hooks` и фактическое срабатывание в Codex пока не подтверждены.
- На Windows PostgreSQL 17.5 в `D:\BD\PostgreSQL\17\bin`. Оба кластера local и test в .imperia/ на 55432 и 55433 остановлены. Повторный запуск миграций и права проверены. В test выполнен tests/check_storage.py --postgres-only. Не повторять init. Локальный Redis на Windows не установлен.

### Beget

- 2026-12-27. Сборка 7.9 установлена отдельно от 7.8 в закрытом каталоге /opt/vpn-imperia/siha-billing. Предыдущий каталог проверен на отсутствие локальных изменений и сохранён как siha-billing-78-backup. Хеш архива и 009 сверены. PostgreSQL 18.7, миграция дважды, запреты на старый биллинг и ненулевой кошелёк, API, вход, выход и отзыв роли, ротация и оба формата выгрузки прошли. Реальный Redis, все пять БД, TTL, GETDEL, Pub/Sub и /health/ready 200. Тестовые данные убраны. Приложение публично не открывалось, Nginx и службы не изменялись. Тестовые логи JSONDecodeError на двух фальшивых нодах ожидаемы при отклонении plain.

- 2026-12-27. Закрытая сборка 7.8 обновлена, SHA-256 архива и 008 сверены. PostgreSQL 18.7 с миграцией 008 и повторным запуском, отдельные Linux-тесты в изоляции, интеграционные проверки ASGI с PostgreSQL и Redis. Вход по подтверждённому email, соответствие Telegram ID тому же аккаунту, запрет повторного запуска, выход через Redis. Проверка подписи отдельно с временными ключами, в тесте сессии использован имитатор результата проверки. Пройдены пять БД Redis, TTL, GETDEL, Pub/Sub и /health/ready 200. Тестовые записи очищены. Nginx, реальные ноды, боты и платежи не менялись.

- 2026-12-27. Для 7.7 обновлена закрытая тестовая сборка, SHA-256 сверен. Миграция 007 на PostgreSQL 18.7, повторный запуск и очистка подтверждены. В изоляции Linux 2818 тестов прошли. Отдельно tests/check_storage.py проверил обе роли через ASGI на реальной БД, журнал, смену и отзыв, повтор выдачи, выход и невозможность повтора запуска. Транзакция с тестовыми правами и записями отменена. Повторно проверены все пять БД Redis, TTL, GETDEL, Pub/Sub, /health/ready 200. Публичная админка не открыта, реальные права не выдавались, боты и платежи не запускались.

- 2026-12-27. Для 7.6 в закрытом каталоге обновлена тестовая сборка, SHA-256 сверен. PostgreSQL 18.7, миграция 006, проверены повторный запуск и очистка данных. В изоляции Linux 2791 тест. Отдельно пройдены tests/check_storage.py, все пять БД Redis, TTL, GETDEL, Pub/Sub, /health/ready 200, подписанная сессия через ASGI с CSRF и изменение телефона в PostgreSQL. После проверки check-pg и check-redis подтвердили пустые реестры тестовых данных и БД Redis. Службы и публичный Nginx не менялись. Реальные пользователи, боты и платежи не задействованы.

- 2026-12-27. Для 7.5 обновлена закрытая тестовая сборка, SHA-256 совпал. В тестовый архив отдельно от пакета приложения включены только новый appaz-vpn/deploy/deploy.sh и его deploy.sh.sha256 из каталога установки. Они нужны для verify_offline.py и tests/check_storage.py. Linux-прогон в отдельном сетевом пространстве без доступа к секретам. Отдельно проверены реальные PostgreSQL и Redis, пять БД, TTL, GETDEL, Pub/Sub и /health/ready 200. Вызовы /sub прошли через ASGI и имитатор, включая сбой, восстановление, отказ plain и отзыв ссылки при выдаче. Тестовые записи очищены. Публичный сайт и службы не менялись. Реальные ноды не добавлялись, админка ещё не опубликована.

- 2026-12-27. Подготовлен новый Beget, Ubuntu 26.04, домен проверен. Nginx отдаёт только текстовую заглушку, HTTP 301, HTTPS 200 снаружи. Сертификат Let’s Encrypt до 27.03.2027, аккаунт без email. certbot.timer и deploy-hook Nginx, dry-run успешен. Новые службы postgresql@18-imperia и imperia-redis доступны только по loopback на 55433 и 56380, проверена авторизация и пять пустых БД Redis. Для профиля test выделена vpn_imperia_test, роли imperia_owner и imperia_app. В /opt/vpn-imperia пользователь imperia, .venv Python 3.13.18, отдельные секреты на сервере. Службами управляет systemd, не использовать local.py init/start/stop/redis на сервере. Боты и платежи выключены.
- Рабочий каталог /opt/vpn-imperia/siha-billing закрыт от веба. PostgreSQL 18.7 и Redis 8.0.5. На этапе 7.1 на пустой базе проверена установка 001+002 и повторное применение. tests/check_storage.py прошёл с реальными PostgreSQL и Redis. Проверены конкурентная покупка и продление, повторный апгрейд, отклонение неверной суммы, запрет наложения сроков и правки истории заказов, пять БД Redis, TTL, атомарный GETDEL и Pub/Sub, /health/ready 200 через ASGI. Данные теста очищены. Публично /admin, /health/ready и /sub закрыты. Команды для повторной проверки в README. Браузер Linux — совместимая сборка Playwright для Ubuntu 24.04, проверенная на 26.04.
- Окружение — `test.klac.website` → `109.172.47.69`, `@test_my_vpnbot` и `@test_my_supportbot`. Команда SSH приведена в `AGENTS.md`.

</details>
