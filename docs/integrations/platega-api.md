# Platega API — референс интеграции

Платёжный провайдер SihaVPN (пополнения баланса, СБП/карта/крипта). Этот
файл — curated-выжимка официальной документации Platega (OpenAPI/Apidog),
сфокусированная на том, что реально использует наш бэкенд. Полные
per-endpoint спеки — в ЛК Platega и Apidog-проекте провайдера.

- **Base URL:** `https://app.platega.io/`
- **Формат:** JSON поверх HTTPS.
- **Конфиг у нас:** `PLATEGA_BASE_URL`, `PLATEGA_MERCHANT_ID`,
  `PLATEGA_API_KEY` (последние два — в credstore). `PLATEGA_RETURN_URL` /
  `PLATEGA_FAILED_URL` — в business_settings (hot-reload).

## Авторизация

Все запросы к API — с двумя заголовками:

| Header | Value |
| --- | --- |
| `X-MerchantId` | наш MerchantId (UUID) |
| `X-Secret` | наш API-ключ |

Выдаются менеджером / в ЛК → «Настройки». В коде — `payments._headers()`.

## Статусы транзакции (`PaymentStatus`)

```
PENDING · CANCELED · CONFIRMED · CHARGEBACKED
```

Маппинг в наш зеркальный стейт — `payments.map_provider_status()` /
`_PROVIDER_STATUS_MAP`. Наш `payments.status`:
`pending | confirmed | canceled | chargebacked | refund_pending | refunded`.

## Способы оплаты (`paymentMethod`, int)

| Код | Метод |
| --- | --- |
| 2 | СБП (QR-код) |
| 3 | ЕРИП |
| 11 | Карточный эквайринг |
| 12 | Международная оплата |
| 13 | Криптовалюта |
| 14 | SberPay |
| 6 | Рекуррентная СБП-подписка (см. ниже) |

## Эндпоинты, которые мы используем

### 1. Создать платёж без метода — `POST /v2/transaction/process`

Юзер сам выбирает способ оплаты на форме Platega. **Не передавать `id`** —
генерируется провайдером. У нас: `payments.create_payment()`.

Тело (наше):
```json
{
  "paymentDetails": { "amount": 100.00, "currency": "RUB" },
  "description": "Пополнение SihaVPN UserId:<uid>",
  "return":  "<PLATEGA_RETURN_URL>",
  "failedUrl": "<PLATEGA_FAILED_URL>",
  "payload": "user:<uid>"
}
```

Ответ: `{ transactionId, status: PENDING, url, expiresIn, rate }`.
- `url` — ссылка на форму оплаты (кнопка «💳 Оплатить» в боте).
- **`expiresIn` — время жизни платежа, формат `HH:MM:SS` (обычно `00:15:00`).**
  ⚠️ Мы это поле сейчас **не сохраняем и не используем** — см. «Известный
  разрыв» ниже.

> **`metadata.userId`** (антифрод) — **отправляем.** `create_payment` кладёт
> `metadata: { userId: <наш user_id>, userName: <username|fallback> }`.
> `userId` — идентификатор плательщика в НАШЕЙ системе (наш `user_id`), **не
> MerchantId** (MerchantId — это `X-MerchantId`, у нас в credstore как
> `PLATEGA_MERCHANT_ID`). Platega требует metadata для антифрода части
> магазинов; для нас безвредно и когда не требуется.

### 2. Создать платёж с методом — `POST /transaction/process`

То же, но с `paymentMethod` (напр. `2` = СБП QR).

**Фактический ответ (замерено боем, ноя-2026, способ 2):**
`cryptoAmount, expiresIn, merchantId, paymentDetails, paymentMethod, redirect,
return, status, transactionId, url, usdtRate` — **поля `qr` НЕТ**, хотя дока его
упоминает. `url` и `redirect` совпадают и ведут на платёжную страницу Platega.

**Используем с ноя-2026**, когда клиент выбрал способ у нас (бот/ЛК): реестр
методов — `core/payment_methods.json` (Админка → Платежи → «Способы оплаты»), см. CLAUDE.md → «Способ оплаты
выбирает КЛИЕНТ». Без метода по-прежнему идём в `/v2/transaction/process`.
⚠️ Поля ответа этого эндпоинта в доке Platega у нас не выписаны: код берёт ссылку
толерантно (`url` → `redirect` → `paymentUrl`) и id (`transactionId` → `id`); если
ссылки нет — в «Журнал ошибок» пишутся КЛЮЧИ ответа, по ним уточняем формат.
**СБП-QR у себя показать НЕЛЬЗЯ** (проверено боем ноя-2026,
`sihabackfill@diag_payment_qr`): ни Platega со способом 2, ни LAVA
(`invoice/create`) не отдают QR/СБП-ссылку в ответе — только URL своей страницы.
Поэтому «на ПК QR, на телефоне список банков» — поведение СТРАНИЦЫ ПРОВАЙДЕРА, и
повлиять на него мы не можем (QR на телефоне и бесполезен: сканировать его тем же
экраном нечем, потому платёжки и дают deeplink в банк). Единственный теоретический
путь — **H2H-приём** (реквизиты/QR приходят нам, страницу рисуем сами): это
отдельное подключение у провайдера и своя ответственность за флоу — не делаем без
явного решения.

### 3. Статус платежа — `GET /transaction/{id}`

Возвращает `TransactionStatusResponse` (`status`, `paymentDetails`,
`paymentMethod`, `expiresIn`, `qr`, комиссии …). У нас:
`payments.get_transaction()`. Используется ручной админ-синк
`sync_all_pending` для добора статусов при пропущенном callback.

### 4. Callback об изменении статуса (наш webhook)

Наш endpoint: **`POST /api/payment/webhook/platega`** (алиас
`/api/platega/webhook`), обработчик `api.web.api_payment_webhook` →
`payments.apply_payment_status`. URL прописывается в ЛК Platega
(Настройки → Callback URLs).

Platega шлёт `X-MerchantId` + `X-Secret` (проверяем constant-time,
`payments.verify_callback_headers`) и тело:
```json
{ "id": "<uuid>", "amount": 100, "currency": "RUB",
  "status": "CONFIRMED", "paymentMethod": 2, "payload": "user:<uid>" }
```
Статус в callback обычного платежа: **CONFIRMED** (оплачено, начисляем
баланс за вычетом комиссии), **CANCELED** (не прошло/отменено),
**CHARGEBACKED** (возврат). Идемпотентность: повторный CONFIRMED не
начисляет дважды (`apply_payment_status` берёт row-lock и no-op'ит уже
не-pending записи).

**⚠️ Политика доставки callback (критично):**
> Если наш endpoint **не ответил 200 в течение 60 секунд**, запрос
> отменяется; далее **до 3 повторных попыток с интервалом 5 минут**. После
> этого callback **больше не повторяется** — доставка best-effort, не
> гарантирована.

Требования к callback URL (Platega их проверяет):
- только **HTTPS** с валидным SSL (не self-signed);
- только публичный IP / домен;
- **запрещены** приватные диапазоны (10/8, 172.16/12, 192.168/16, 127/8),
  localhost, loopback.

## Известный разрыв: застревание pending-платежей

**Симптом:** СБП QR-платёж создан, юзер не оплатил, прошло >30 мин — а у нас
он всё ещё «В ожидании» и «Callback не отправлялся».

**Почему:** из документации выше следуют два факта:
1. Платёж живёт `expiresIn` (обычно 15 мин), после чего Platega его
   отменяет на своей стороне.
2. Callback о CANCELED доставляется **best-effort**: 60с таймаут + 3
   ретрая × 5 мин, потом навсегда бросается.

**Фикс (реализовано) — event-triggered реконсайлер.** arq-джоба
`reconcile_pending_payments` (`workers/arq_worker.py`) запускается **по
событию**: при создании платежа web/bot дёргают
`core.arq_client.enqueue_payment_reconcile()`. Джоба берёт Redis-лок
(singleton — второй запуск сразу выходит), и в цикле каждые
`PAYMENT_RECONCILE_INTERVAL_SEC` опрашивает `GET /transaction/{id}` по всем
pending в окне `PAYMENT_RECONCILE_WINDOW_MIN`, применяя финальные статусы
тем же `apply_payment_status`, что и webhook. Живёт пока есть pending
(или до `PAYMENT_RECONCILE_MAX_MINUTES`), потом умирает — **не** висит
постоянно (не cron). Чистая логика (`stores/payment_reconcile.py`,
`should_stop` + SQL) покрыта тестами. Флаги — в `core/config.py`
(`PAYMENT_RECONCILE_*`), `PAYMENT_RECONCILE_ENABLED=false` → откат на
webhook + ручной синк.

Это закрывает потерю webhook'а для **свежих** платежей автоматически.
Старые straggler'ы (вне окна) — по-прежнему через ручную кнопку.

**Как диагностировать конкретный платёж вручную:** админка → Платежи →
«Синхронизировать pending» (дёргает `GET /transaction/{id}` по всем
pending). Если после этого платёж стал «Отменён» — Platega его закрыла,
просто callback не дошёл. Если остался «В ожидании» — Platega ещё держит
его открытым.

## Чарджбэки (CHARGEBACKED) — откат баланса + антифрод

Callback может прийти со статусом **CHARGEBACKED** (банк отозвал платёж) на
**уже confirmed** платёж. Раньше `apply_payment_status` его no-op'ил →
юзеру оставались и деньги, и потраченный сервис.

**Бан — РУЧНОЙ** (решает админ). Поток:
1. Webhook → `stores/chargeback.apply_chargeback`: списывает сумму с
   `balance_main` (может уйти в минус), пишет расход в историю, помечает
   платёж `chargebacked`. **Санкций не применяет** — считает подсказку
   `fraud_suspected` = итог `(main+bonus) < −CHARGEBACK_FRAUD_THRESHOLD_RUB`
   (20₽). Идемпотентно.
   Плюс **авто-заявка** в очередь `chargeback_reviews` (status=pending).
2. **Алерт в Telegram-форум** (тот же, что Grafana/Alertmanager —
   `ALERTS_CHAT_ID` + топик `ALERTS_TOPIC_CHARGEBACK`): «чарджбэк N₽ от uid,
   похоже потрачено/на месте — подтверди в админке».
3. **Очередь в админке** (вкладка «Платежи» → «Чарджбэки — заявки на бан»):
   админ жмёт **«Подтвердить бан»** (`decide_review confirm` → `ban_user`:
   `is_chargeback_banned=TRUE` + все `devices.hwid` → `hwid_blacklist`) или
   **«Отмена»** (`dismiss`, без бана) — **юзера искать не нужно**.
4. **Enforcement `/sub`** (`CHARGEBACK_ENFORCE_ENABLED`): заход с `x-hwid` из
   `hwid_blacklist` **или** `/sub` забаненного юзера → `_hwid_block_response`.
   Блэклист по hwid ловит и НОВЫЙ ЛК того же клиента. При хите с hwid из ЧС —
   ещё **алерт** в топик `ALERTS_TOPIC_ANTIFRAUD` (дедуп 1/сутки, Redis).
5. Снять бан — карточка юзера → **«снять бан»** (`unban_user`, ищем юзера).

Флаги (`core/config.py`): `CHARGEBACK_ENABLED`, `CHARGEBACK_FRAUD_THRESHOLD_RUB`
(подсказка), `CHARGEBACK_ENFORCE_ENABLED`; алерты — `ALERTS_CHAT_ID`
(переиспользуем из .env Alertmanager) + `ALERTS_TOPIC_CHARGEBACK` /
`ALERTS_TOPIC_ANTIFRAUD` (thread_id топиков форума, 0=General). Чистый
`is_fraud` покрыт тестами. Схема: `users.is_chargeback_banned/
chargeback_banned_at`, таблицы `hwid_blacklist`, `chargeback_reviews`.

## Рекуррентные СБП-подписки / H2H — НЕ используем (решение)

Платега умеет автосписания по СБП (`paymentMethod: 6`) и H2H-приём (оплата
без перехода на форму провайдера). **Продуктовое решение: не используем.**
У нас только **пополнение баланса по требованию** — юзер сам решает когда и
сколько пополнить, никаких автосписаний. Списание за VPN идёт с
внутреннего баланса (`billing.py`), а не через provider-подписку.

Если решение изменится — API описано в официальной доке Platega
(subscription/*, h2h/*); подключение H2H и подписок требует активации у
менеджера Platega.

## Прочие возможности API (не используем)

- **Возвраты:** `GET /transaction/{id}/cancel-supported`,
  `POST /transaction/{id}/cancel` (отмена/возврат плательщику, списывает с
  USDT-баланса мерчанта). У нас возвраты идут своей логикой
  (`REFUND_ENABLED`, `refund_pending`) — сверить, не дублируем ли.
- **Балансы мерчанта:** `GET /balance/all`.
- **Экспорт транзакций:** `POST /transaction/export/{csv|excel|json}`.
- **Payout API (выводы на карту):** `POST /api/v1/payouts/card-rub` —
  отдельная HMAC-SHA256 подпись (`PG-HMAC`), подключается по запросу.
- **Сохранённые карты:** `GET /api/v1/cards`.

## Ссылки в коде

| Что | Где |
| --- | --- |
| create/get/apply/verify | `siha-billing/stores/payments.py` |
| webhook endpoint | `siha-billing/api/web.py` → `api_payment_webhook` |
| ручной синк pending | `siha-billing/api/admin/payments.py` → `sync_all_pending` |
| таблица `payments` | `siha-billing/scripts/migrate.py` |
