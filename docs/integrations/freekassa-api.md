# FreeKassa — интеграция (SCI + API)

Сохранено из официальной доки FreeKassa (OpenAPI-дамп, ноя-2026). Актуальность
проверять на https://docs.freekassa.net — их док-сайт режет наши IP, поэтому
держим снимок в репе.

ЛК: https://merchant.freekassa.net · Настройки: https://merchant.freekassa.net/settings

## Два контура: SCI (форма) и API

| | SCI (форма) | API |
| --- | --- | --- |
| Куда клиент | GET-редирект на `https://pay.fk.money/` | POST со стороны сервера → в ответе `location` (URL оплаты) |
| Подпись НАШЕГО запроса | `md5("m:oa:SECRET1:currency:o")` | HMAC-SHA256 от конкатенированных значений, ключ = API-ключ |
| Подпись ВХОДЯЩЕГО вебхука | `md5("MERCHANT_ID:AMOUNT:SECRET2:MERCHANT_ORDER_ID")` | та же, см. «Оповещение о платеже» ниже |
| Тело вебхука | `form-data` | `form-data` (один и тот же колбэк для обоих контуров) |
| Ответ на вебхук | текст `YES` (нужно включение техподдержкой) | то же |

У нас берём **API** — единообразно с LAVA/Platega. SCI-ветку держим на всякий
случай (её подпись тривиальна, если потребуется форма — добавим).

## IP отправителей вебхуков (фиксированные)

```
168.119.157.136
168.119.60.227
51.250.54.238
141.133.135.95
```

Их можно проверять на входе — у нас в коде таких списков пока нет, но для FK
можно сделать опциональной проверкой (`FREEKASSA_WEBHOOK_IPS`).

---

## 1. SCI (форма оплаты)

Форма отправляется GET-ом на `https://pay.fk.money/`.

### Параметры формы

| Параметр | Обяз. | Описание |
| --- | --- | --- |
| `m` | ✅ | ID магазина |
| `oa` | ✅ | Сумма платежа |
| `currency` | ✅ | `RUB / USD / EUR / UAH / KZT` |
| `o` | ✅ | Номер заказа / логин пользователя |
| `s` | ✅ | MD5-подпись (см. ниже) |
| `i` | — | Предлагаемая валюта (ID), клиент может сменить |
| `phone` | — | Телефон плательщика |
| `em` | — | Email плательщика |
| `lang` | — | `en` / `ru` |
| `us_<key>` | — | Свои параметры (вернутся в вебхук). Ключ — `us_<a-z0-9>`, значение — `[a-zA-Z0-9_-]` |

### Подпись формы

```
MD5( m : oa : SECRET1 : currency : o )
```

**PHP-пример из доки:**
```php
$sign = md5($merchant_id.':'.$order_amount.':'.$secret_word.':'.$currency.':'.$order_id);
```

### Демо-ссылка

```
https://pay.fk.money/?m=312&oa=1000&i=&currency=RUB&em=&phone=&o=123&pay=PAY&s=e723c585cb601241c5bb5727efa16b08
```

---

## 2. Оповещение о платеже (вебхук)

Приходит **POST form-data** (или GET — выбирается в настройках магазина, у нас
POST) на `URL оповещения` из настроек проекта.

### Параметры вебхука

| Параметр | Описание |
| --- | --- |
| `MERCHANT_ID` | ID магазина |
| `AMOUNT` | Сумма платежа |
| `intid` | Номер операции FreeKassa (их tx id) |
| `MERCHANT_ORDER_ID` | Наш `order_id` (что мы передали как `o`) |
| `P_EMAIL` | Email плательщика |
| `P_PHONE` | Телефон плательщика |
| `CUR_ID` | ID платёжной системы (см. «Валюты») |
| `SIGN` | Подпись |
| `us_<key>` | Наши параметры, которые мы передали в форму/API |
| `payer_account` | Номер карты/счёта плательщика |
| `commission` | Сумма комиссии в валюте платежа |

### Подпись вебхука

```
MD5( MERCHANT_ID : AMOUNT : SECRET2 : MERCHANT_ORDER_ID )
```

### Пример тела

```
MERCHANT_ID=123&AMOUNT=100&intid=123456&MERCHANT_ORDER_ID=test_order
&P_EMAIL=test_user@test_site.ru&P_PHONE=71231231212&CUR_ID=4
&payer_account=123456xxxxxx1234&us_field1=123&us_field2=321
&SIGN=68GH247bb77e0ab49f6e429b86bc3e2f
```

### Ответ

Эндпоинт должен отдать **текст `YES`**. Для активации ретраев при неверном
ответе нужно обратиться в их техподдержку с просьбой включить эту функцию.

### Проверка IP (из их примера)

```php
if (!in_array(getIP(), [
  '168.119.157.136','168.119.60.227','51.250.54.238','141.133.135.95'
])) die("hacking attempt!");
```

---

## 3. API — общая информация

- Base URL: `https://api.fk.life/v1/`
- Формат: JSON
- Нужен **API-ключ** (отдельный от SECRET1/SECRET2) — в настройках магазина.

### Подпись запросов

1. Берём все параметры запроса, сортируем ключи по алфавиту.
2. Берём только значения (без ключей), склеиваем через `|`.
3. `HMAC-SHA256(строка, API_KEY)` → в поле `signature`.

**PHP-пример (их док):**
```php
$data = ['shopId' => 777, 'nonce' => time()];
ksort($data);
$sign = hash_hmac('sha256', implode('|', $data), $api_key);
$data['signature'] = $sign;
curl_setopt($ch, CURLOPT_URL, 'https://api.fk.life/v1/balance');
curl_setopt($ch, CURLOPT_POSTFIELDS, json_encode($data));
```

### Общие параметры всех запросов

| Параметр | Описание |
| --- | --- |
| `shopId` | ID магазина (integer) |
| `nonce` | Уникальный ID запроса, должен быть **больше** предыдущего. Обычно `time()` или `int(time()*1000)` |
| `signature` | Подпись (см. выше) |

### Статусы заказов

| Код | Статус |
| --- | --- |
| 0 | Новый |
| 1 | Оплачен |
| 6 | Возврат |
| 8 | Ошибка |
| 9 | Отмена |

### Ошибки

Ответ `400`:
```json
{ "type": "error", "message": "Error description" }
```

Ответ `401`: ошибка авторизации (неверная подпись / API-ключ).

---

## 4. POST /orders/create — создать заказ

Основной эндпоинт для нас: даёт ссылку на оплату.

### Параметры

| Поле | Обяз. | Описание |
| --- | --- | --- |
| `shopId` | ✅ | ID магазина |
| `nonce` | ✅ | Уникальный ID запроса |
| `signature` | ✅ | Подпись |
| `paymentId` | — | **Наш номер заказа** (аналог `MERCHANT_ORDER_ID` в вебхуке). Если не передать — FK придумает свой |
| `i` | ✅ | **ID платёжной системы** (см. «Валюты» — 4=VISA, 12=МИР, 42=СБП, 44=СБП API, 36=Card RUB API, 14/15=USDT и т.д.) |
| `email` | ✅ | Email покупателя |
| `ip` | ✅ | **IP покупателя** (важно: это IP того, кто платит, не наш!) |
| `amount` | ✅ | Сумма |
| `currency` | ✅ | `RUB` / `USD` / ... |
| `tel` | — | Телефон (нужен для некоторых способов) |
| `success_url` | — | Переопределить URL успеха (включается техподдержкой) |
| `failure_url` | — | Переопределить URL ошибки (включается техподдержкой) |
| `notification_url` | — | Переопределить URL уведомлений (включается техподдержкой) |
| `recurrent` | — | `Y` — создать рекуррентный платёж |
| `recurrent_period` | — | `day` / `week` / `month` / `year` |
| `recurrent_description` | — | 10..200 символов |
| `recurrent_order_id` | — | ID предыдущего рекуррентного платежа — для повторной оплаты |
| `fp` | — | Fingerprint браузера (Fingprint) |
| `fp_request_id` | — | ID визита из Fingprint |

### Ответ 200

```json
{
  "type": "success",
  "orderId": 123,
  "orderHash": "bd4161db429848651499aabcb1d89330",
  "location": "https://pay.freekassa.net/form/123/bd4161db429848651499aabcb1d89330"
}
```

- `orderId` — ID заказа **у FreeKassa** (аналог `intid` в вебхуке).
- `location` — URL, куда редиректить клиента для оплаты.

---

## 5. POST /orders — список заказов

| Поле | Обяз. | Описание |
| --- | --- | --- |
| `shopId`, `nonce`, `signature` | ✅ | |
| `orderId` | — | Фильтр по id заказа FK |
| `paymentId` | — | Фильтр по нашему номеру заказа |
| `orderStatus` | — | Фильтр по статусу (см. таблицу) |
| `dateFrom` / `dateTo` | — | Диапазон дат |
| `page` | — | Пагинация |

### Ответ 200

```json
{
  "type": "success",
  "pages": 12,
  "orders": [
    {
      "merchant_order_id": "Order #123",
      "fk_order_id": 652367,
      "amount": 100.12,
      "currency": "RUB",
      "email": "user@site.ru",
      "account": "5555555555554444",
      "date": "2021-03-29 12:28:24",
      "status": 1
    }
  ]
}
```

**Это наш `get_transaction` для FK** — подпись/статус конкретного платежа ищем
через `orderId` или `paymentId`.

---

## 6. POST /orders/refund — возврат

| Поле | Обяз. |
| --- | --- |
| `shopId`, `nonce`, `signature` | ✅ |
| `orderId` | ✅ (или `paymentId`) |
| `amount` | — (частичный возврат; без него — полный) |

Ответ 200:
```json
{ "type": "success", "id": 123 }
```

---

## 7. POST /balance — баланс

```json
{ "shopId": 777, "nonce": 1, "signature": "..." }
```

Ответ:
```json
{
  "type": "success",
  "balance": [
    { "currency": "RUB", "value": 743.43 },
    { "currency": "USD", "value": 12.00 }
  ]
}
```

---

## 8. POST /currencies — доступные платёжные системы

Ответ:
```json
{
  "type": "success",
  "currencies": [
    { "id": 4, "name": "VISA", "currency": "RUB", "is_enabled": 1, "is_favorite": 0 },
    { "id": 42, "name": "СБП",  "currency": "RUB", "is_enabled": 1, "is_favorite": 1 }
  ]
}
```

## 9. POST /currencies/{id}/status — доступна ли конкретная система

Ответ `type: success` / ошибка 400.

---

## 10. Выплаты (на будущее, для нас не актуально)

- `POST /withdrawals/create` — создать выплату
- `POST /withdrawals` — список
- `POST /withdrawals/currencies` — доступные системы для вывода

---

## 11. Рекуррентные платежи

В `/orders/create` передать:
```
recurrent: "Y"
recurrent_period: "month"   // day | week | month | year
recurrent_description: "Подписка на VPN"
```

Ответ содержит:
```
recurrent_order->id         — номер для повторной оплаты
recurrent_order->pay_date_at — дата следующей попытки
```

Для повторного списания в последующих вызовах `/orders/create` передаётся
`recurrent_order_id` с номером из первого ответа. На `notification_url`
прилетит стандартный вебхук.

Для нас это может быть альтернативой текущей модели автопродления подневных
тарифов — в далёком будущем, когда захочется, чтобы банк списывал автоматически
без захода пользователя. Пока — не нужно.

---

## 12. Коды платёжных систем (CUR_ID / i)

| ID | Название |
| --- | --- |
| 1 | FK WALLET RUB |
| 2 | FK WALLET USD |
| 3 | FK WALLET EUR |
| 4 | **VISA RUB** |
| 6 | Yoomoney |
| 7 | VISA UAH |
| 8 | **MasterCard RUB** |
| 9 | MasterCard UAH |
| 10 | Qiwi |
| 11 | VISA EUR |
| 12 | **МИР** |
| 13 | Онлайн банк |
| 14 | **USDT (ERC20)** |
| 15 | **USDT (TRC20)** |
| 16 | Bitcoin Cash |
| 17 | BNB |
| 18 | DASH |
| 19 | Dogecoin |
| 20 | ZCash |
| 21 | Monero |
| 22 | Waves |
| 23 | Ripple |
| 24 | **Bitcoin** |
| 25 | Litecoin |
| 26 | **Ethereum** |
| 27 | SteamPay |
| 28 | Мегафон |
| 32 | VISA USD |
| 33 | Perfect Money USD |
| 34 | Shiba Inu |
| 35 | QIWI API |
| 36 | **Card RUB API** (эквайринг на нашем сайте) |
| 37 | Google Pay |
| 38 | Apple Pay |
| 39 | Tron |
| 40 | Webmoney WMZ |
| 41 | VISA / MasterCard KZT |
| 42 | **СБП** |
| 44 | **СБП (API)** |

Жирным — то, что вероятно пригодится SihaVPN.

---

## 13. Как это ляжет в наш код (план)

Чтобы потом, когда начну делать:

1. **Секреты в credstore** (не в .env):
   - `FREEKASSA_API_KEY` — для подписи наших запросов API.
   - `FREEKASSA_SECRET_1` — для подписи формы (если захотим SCI-ветку, не обязательно).
   - `FREEKASSA_SECRET_2` — для проверки подписи входящих вебхуков.
2. **Не секрет, `.env` или business_settings**:
   - `FREEKASSA_SHOP_ID` — UUID магазина (как `LAVA_SHOP_ID`).
   - `FREEKASSA_BASE_URL` — hot, деф. `https://api.fk.life`.
3. **Юниты, в которые нужны ключи** (как у LAVA — пять): `sihaweb`, `sihabot`,
   `sihaadmin`, `sihaworker@`, `sihabackfill@`.
4. **Чистые функции в `stores/payments.py`** (по схеме LAVA):
   - `fk_sign(params: dict, api_key: str) -> str` (HMAC-SHA256, ksort + `|`-join);
   - `fk_notify_sign(merchant_id, amount, secret2, order_id) -> str` (MD5);
   - `verify_freekassa_webhook(body: dict, secret2: str) -> bool`;
   - `parse_freekassa_webhook(form: dict) -> (provider_tx, our_order_id, status)`;
   - `map_freekassa_status(status: int) -> STATUS_*` (0→pending, 1→confirmed, 6→chargebacked, 8/9→canceled).
5. **Эндпоинт вебхука**: `POST /api/payment/webhook/freekassa` в `api/web.py`,
   добавить префикс в `_CSRF_EXEMPT_PREFIXES` (он уже покрыт префиксом
   `/api/payment/webhook/`). Использует общий `web._process_payment_callback`,
   как Platega/LAVA. Отдаёт **текст `YES`**, не JSON.
6. **Опрос статуса**: `payments.get_transaction(tx, provider="freekassa", order_id=…)`
   → `POST /orders` с фильтром по `orderId`/`paymentId`.
7. **Реестр способов** `core/payment_methods.json`: добавить записи с
   `provider: "freekassa"`. Code = ID платёжной системы как **строка** (парсим
   как int для API, как `CUR_ID` в вебхуках). Добавить `freekassa` в
   `payments.PROVIDERS` и в `payments.PROVIDER_CODES` подсказки (`4`,`8`,`12`,
   `42`,`44`,`36`,`14`,`15`).
8. **create_payment ветка `freekassa`**: `POST /orders/create` с `paymentId =
   "siha-<user>-<order_id>"`, `i = <code>`, `ip = client_ip`, `email = user_email`
   (у нас может не быть → подставить `user:<id>@siha.local`); ответ `location`
   нормализовать в `url` (как у LAVA/Platega).
9. **Вебхук** → `_process_payment_callback` → штатный путь. Поиск платежа —
   по `provider_payment_id` ИЛИ `meta->>'order_id'` (orderId FK vs наш paymentId).
10. **Опциональная проверка IP** вебхука (`FREEKASSA_WEBHOOK_IP_CHECK`, hot).
11. **Адрес вебхука** — через существующий `payments.webhook_base_url()`, путь
    `/api/payment/webhook/freekassa`. Без деплоя переключается через
    `PAYMENT_WEBHOOK_BASE_URL`.

Всё остальное (алерты, self-heal, журнал, авто-реконсайл) — подхватывается
существующей механикой `payments.*`.
