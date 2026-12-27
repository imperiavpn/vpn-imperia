# Lava Business API — что используем и как

Источник: документация Lava Business API v2.1.0 (https://developer.lava.ru/),
сохранена владельцем ноя-2026. Здесь — выжимка под наш биллинг; **наш код**
живёт в `siha-billing/stores/payments.py` (провайдер `lava` в реестре
`core/payment_methods.json`, см. CLAUDE.md → «Способ оплаты выбирает КЛИЕНТ»).

Base URL: `https://api.lava.ru`, все методы приёма платежей — `POST` с телом
в JSON. Заголовки `Accept: application/json` и `Content-Type: application/json`
обязательны, тело передаётся **raw JSON** (не form-data).

## Подпись запросов (`Signature`)

1. Сериализуй параметры в JSON-строку — **именно ту, что уйдёт в запрос**
   (порядок полей, пробелы и экранирование должны совпадать байт в байт).
   У нас это `payments.lava_body_text` = дефолтный `json.dumps` (пробелы после
   `,` и `:`, юникод в `\uXXXX`) — как в примерах доки (их PHP `json_encode` и
   Python `json.dumps` экранируют юникод так же). ⚠️ Не «оптимизируй»
   `separators`/`ensure_ascii`: у нас в `comment` кириллица, и если Lava сверяет
   подпись с пересобранным JSON, ASCII-экранирование — единственный безопасный
   вариант.
2. `HMAC-SHA256(body, secret_key)` → hex.
3. Передай hex в заголовке `Signature`.

```python
body = json.dumps(params)                       # подписываем ЭТУ строку
signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
requests.post(url, data=body, headers={"Signature": signature, ...})
```

⚠️ Частые ошибки из доки: подписали не ту строку (пересобрали JSON после
подписи), использовали ДОПОЛНИТЕЛЬНЫЙ ключ вместо секретного, отправили
form-data вместо raw JSON.

**Два ключа проекта (оба генерируются в ЛК Lava):**

| Ключ | Назначение |
| --- | --- |
| Секретный | подпись НАШИХ запросов к API |
| Дополнительный | проверка подписи ВХОДЯЩИХ вебхуков (сравнить `Signature` вебхука с HMAC-SHA256 его тела на этом ключе) |

Плюс `shopId` (UUID проекта) — передаётся в большинстве запросов.
⚠️ Оба ключа — секреты: в credstore (как `PLATEGA_API_KEY`), НЕ в `.env` и не в
business_settings.

## Формат ответа

Успех — всегда обёртка:

```json
{ "data": { ... }, "status": 200, "status_check": true }
```

Ошибка — `{"error": "...", "data": null, "status": null, "status_check": null}`.

| HTTP | Значение |
| --- | --- |
| 200 | успех |
| 401 | неверная подпись/ключ |
| 403 | доступ запрещён (например, выводы отключены) |
| 404 | объект не найден |
| 422 | ошибка валидации |

## 1. Создать счёт — `POST /business/invoice/create`

Обязательные: `sum` (1…2 000 000), `orderId` (**уникальный в рамках проекта**),
`shopId`. Опциональные: `hookUrl` (вебхук о смене статуса), `successUrl`,
`failUrl`, `expire` (минуты; по умолчанию 5 часов, максимум 5 дней),
`comment`, `customFields` (строка — удобно класть наш `user_id`),
**`includeService` / `excludeService`** — набор методов оплаты на странице счёта.

**`PayServiceEnum`** (значения для include/exclude):
`card`, `sbp`, `lava_pay_in`, `sber_pay`, `mir_pay`, `mir_card`.

→ **Выбор метода у нас** делается через `includeService: ["sbp"]` /
`["card"]` — Lava показывает только его. Это аналог `paymentMethod` у Platega.

Ответ (`data`): `id` (UUID счёта), `amount`, `expired`, `status`, `shop_id`,
**`url`** (ссылка на оплату), `comment`, `merchantName`, `include_service`,
`exclude_service`.

## 2. Статус счёта — `POST /business/invoice/status`

Тело: `shopId` + **`invoiceId`** (id Lava) ИЛИ **`orderId`** (наш id).
Ответ (`data`): `status`, `error_message`, `id`, `shop_id`, `amount`, `expire`,
`order_id`, `fail_url`, `success_url`, `hook_url`, `custom_fields`,
`include_service`, `exclude_service`.

**`InvoiceStatusEnum`:**

| Статус | Описание | Финальный |
| --- | --- | --- |
| `created` | счёт создан, ждёт оплаты | нет |
| `success` | оплачен | да |
| `fail` | оплата не прошла | да |
| `expired` | срок истёк | да |
| `refund` | по оплаченному счёту сделан возврат | да |

Маппинг в наш `payments.status`: `success`→`confirmed`,
`fail`/`expired`→`canceled`, `refund`→`chargebacked` (возврат плательщику —
как у Platega CHARGEBACKED), `created`→`pending`.

## 3. Доступные методы оплаты — `POST /business/invoice/get-available-tariffs`

Тело: `shopId`. Ответ — список тарифов: `service_id`, `service_name`,
`percent`/`shop_percent`/`user_percent`, `min_amount`, `max_amount`,
`fix_commission`, `currency`. Полезно, чтобы свериться, какие методы реально
включены у проекта (и какие значения класть в `includeService`).

## Типовой сценарий приёма платежа (из доки)

1. `POST /business/invoice/create` → `data.url` → ведём клиента на оплату.
2. Ждём вебхук на `hookUrl` **или** опрашиваем `POST /business/invoice/status`.
3. Проверяем подпись вебхука **дополнительным** ключом.
4. Платёж считается завершённым ТОЛЬКО при `status = success` (редирект на
   `successUrl` подтверждением не является).

## Как подключено у нас (ноя-2026)

| Что | Где |
| --- | --- |
| ключи | `LAVA_SHOP_ID` (UUID проекта — НЕ секрет, в `.env`); **credstore**: `LAVA_SECRET_KEY` (секретный — подпись НАШИХ запросов), `LAVA_WEBHOOK_SECRET` (дополнительный — проверка ВХОДЯЩИХ вебхуков). Юниты: `sihaweb` (ЛК + вебхук), `sihabot` (оплата из бота), `sihaadmin` (кнопки «Проверить»/«Синхронизировать pending»), `sihaworker@` (авто-реконсайл pending), `sihabackfill@` (диагностика `diag_payment_qr`) |
| база API | `LAVA_BASE_URL` — **hot** (business_settings, деф. `https://api.lava.ru`) |
| способы (метод × провайдер) | `core/payment_methods.json` → строка с `provider: "lava"`, `code` = `PayServiceEnum` (`sbp`, `card`, …). Правится в Админка → Платежи → «Способы оплаты» |
| создание счёта | `stores/payments.create_payment` → ветка lava: `lava_invoice_payload` + `lava_sign` → `POST /business/invoice/create` |
| вебхук | `POST /api/payment/webhook/lava` (`api/web.py`) → `verify_lava_signature` → `parse_lava_webhook` → `map_lava_status` → ОБЩАЯ обработка `_process_payment_callback` (та же, что у Platega) |
| опрос статуса | `payments.get_transaction(tx, provider="lava", order_id=…)` → `POST /business/invoice/status`. Зовут: кнопка «Проверить» и «Синхронизировать pending» в админке + авто-реконсайл pending (arq). Статус трактует `map_any_status(provider, …)` |
| срок жизни счёта | `LAVA_INVOICE_EXPIRE_MIN` (hot, деф. 15 мин) → поле `expire` счёта |
| адрес вебхука | `PAYMENT_WEBHOOK_BASE_URL` (hot, пусто → `CABINET_BASE_URL`) + `/api/payment/webhook/lava` → `payments.webhook_base_url`/`lava_hook_url` |
| поиск платежа | по `payments.provider_payment_id` (invoice id) **ИЛИ** `meta->>'order_id'` (наш `orderId`) — LAVA может прислать только его |

**Что вписать в ЛК LAVA → Проект → Webhook** (подставь домен, который ведёт ПРЯМО
на мастер — см. «Адрес вебхука ≠ домен ЛК» ниже):

| Поле | Значение | Зачем |
| --- | --- | --- |
| URL Webhook | `https://<домен ЛК>/api/payment/webhook/lava` | серверный колбэк о смене статуса — **по нему начисляются деньги** |
| URL успешной оплаты | `https://<домен ЛК>/payment/success` | куда вернуть КЛИЕНТА в браузере (подтверждением оплаты НЕ является) |
| URL неудачной оплаты | `https://<домен ЛК>/payment/failed` | то же при отказе |

Эти же три URL мы шлём в КАЖДОМ счёте (`hookUrl`/`successUrl`/`failUrl`), поэтому поля
в ЛК — запасной путь (и страховка, если у счёта их не окажется).

## ⚠️ Адрес вебхука ≠ домен ЛК (`PAYMENT_WEBHOOK_BASE_URL`)

Домен ЛК (`CABINET_BASE_URL`) может резолвиться НЕ на мастер: у реестра
edge-доменов и у подписных доменов A-записи ведут на ноды (в т.ч. зарубежные),
которые проксируют `/api/` на мастер. Для вебхука это лишнее звено: провайдер
может не достучаться до зарубежного адреса, а в access-логе мастера останется
пусто (как будто вебхук не слали вовсе).

Поэтому адрес вебхука задаётся ОТДЕЛЬНО — hot-ключ
**`PAYMENT_WEBHOOK_BASE_URL`** (Админка → Файлы → `business_settings.json`),
напр. `"PAYMENT_WEBHOOK_BASE_URL": "https://www.sihavpn.site"`. Пусто → прежнее
поведение (домен ЛК). Чистая `payments.webhook_base_url` (тест=бой), `hookUrl`
счёта строит `payments.lava_hook_url` — **не собирай адрес вебхука по месту**.

⚠️ `hookUrl` едет в КАЖДОМ счёте, поэтому смена ключа действует на НОВЫЕ счета
(уже созданные остаются со старым адресом) — и тот же адрес нужно вписать в поле
«URL Webhook» в ЛК LAVA (запасной путь).

**Проверка, что путь доступен снаружи** (ожидаем `401` — наша проверка подписи
отвергает тело без валидной подписи, но запрос ДОШЁЛ до приложения и появился в
«Журнале ошибок» как `warning`):

```bash
curl -i -X POST https://www.sihavpn.site/api/payment/webhook/lava \
  -H 'Content-Type: application/json' -d '{"t":1}'
```

`404`/`502`/таймаут → до приложения не доходит (дело в DNS/прокси), а не в разборе
колбэка. Для сравнения прогони тот же curl по домену ЛК — разница в ответе и есть
ответ на вопрос «куда провайдеру можно стучаться».

## Где смотреть входящие вебхуки

Каждый колбэк (принятый и отклонённый) пишется в **Админка → Журнал ошибок**
(`source=lava`): принятый — синяя `info`-запись «вебхук — принят: статус …»,
отклонённый — жёлтая `warning` с причиной. Под «Подробнее» — имена заголовков
(по ним видно, каким заголовком пришла подпись), тело до 500 символов и ip.

**Нет записи вообще** = LAVA до приложения не достучалась. Проверь access-лог
nginx на мастере: `grep 'webhook/lava' /var/log/nginx/access.log | tail` —
если и там пусто, значит вебхук не отправлялся (не заполнен URL Webhook в их
ЛК) либо не доходит до сервера.

## Что реально отдаёт `invoice/create` (замерено ноя-2026)

Ключи ответа: `amount`, `comment`, `exclude_service`, `expired`, `id`,
`include_service`, `merchantName`, `orderId`, `shop_id`, `status`,
`transactionId`, `url`.

- **`hook_url` в ответе НЕТ** — по ответу создания нельзя проверить, принял ли
  провайдер наш `hookUrl`. Единственный достоверный способ — поле «URL Webhook»
  в их ЛК плюс запись в «Журнале ошибок» при реальном колбэке.
- `expired` подтверждает, что `LAVA_INVOICE_EXPIRE_MIN` понимается как МИНУТЫ
  (счёт 08:15 → `expired 08:30:54` при значении 15). Без этого поля LAVA ставит
  свой дефолт 5 часов (счёт 20:36 → `01:36`), что выпадает из окна реконсайла.
- `status: 1` — их внутренний числовой статус созданного счёта; трактуем только
  текстовый статус из `invoice/status` (`map_any_status`).
- QR-поля в ответе нет (см. CLAUDE.md про СБП-QR).

## Статус счёта вместо вебхука (боевой случай ноя-2026)

Два счёта, которые клиент не оплатил, у LAVA стали `expired`, а у нас остались
`pending`: вебхука о неудаче не пришло, а кнопка «Проверить» в админке ходила в
**Platega** (`GET /transaction/{id}`) и получала 404 → «Транзакция не найдена».

Поэтому опрос статуса теперь ветвится по `payments.provider`, и **не полагайся на
вебхук как на единственный источник финального статуса** — для LAVA их доставка
(как минимум для неуспеха) не подтверждена. Авто-реконсайл pending закрывает такие
счета сам, если счёт истекает внутри окна `PAYMENT_RECONCILE_WINDOW_MIN` — за это
отвечает `LAVA_INVOICE_EXPIRE_MIN`.

## ⚠️ Чего в доступной доке НЕТ

- **Формат ТЕЛА вебхука** (какие поля приходят). Имя заголовка подтверждено
  докой — `Signature` (раздел авторизации: «сравните заголовок Signature
  вебхука с HMAC-SHA256 от его тела, вычисленным на дополнительном ключе»), но
  состав полей нигде не описан. Поэтому тело разбирается толерантно (snake_case,
  camelCase, обёртка `{"data":{…}}`), а подпись, помимо `Signature`, ищется и в
  `X-Signature`/`X-Api-Signature`/`X-Hook-Signature`/`Authorization: Bearer` и
  проверяется ОБОИМИ ключами — лишняя проверка дёшева, ошибка с приёмом денег
  дорога. Колбэк, не прошедший проверку или не разобранный, **ничего не
  начисляет** и попадает в «Журнал ошибок» админки (`source=lava`) с именами
  заголовков и телом — по первому реальному вебхуку виден точный формат, после
  чего разбор можно сузить.
- Крипто-приёма у LAVA нет (`PayServiceEnum` — только card/sbp/lava_pay_in/
  sber_pay/mir_pay/mir_card; крипта у них только в ВЫВОДАХ `*_payoff`), поэтому
  крипта остаётся на Platega (`code 13`).

## Прочее (не используем)

- **Выводы** (`/business/payoff/*`): создание, статус, тарифы, проверка кошелька;
  методы `card_payoff`, `lava_payoff`, `erc20_payoff`, `trc20_payoff`,
  `steam_payoff`, `bitcoin_payoff`, `eth_payoff`, `dash_payoff`, `ltc_payoff`,
  `ton_payoff`, `trx_payoff`. У нас выплаты партнёрам идут своим путём.
- **Рекуррентные подписки** (`/business/recurrent/*`): consumer/product/subscribe/
  unsubscribe/status/offset-next-pay-time. **Не используем** — то же продуктовое
  решение, что и по Platega: только пополнение баланса по требованию, без
  автосписаний.
- **Баланс профиля** `GET /business/profile/balance`, **курсы**
  `GET /business/course/list/{payoff|payment}`.
- PHP-SDK `lava-payment/lava` (нам не нужен, ходим напрямую).

## Ссылки в коде

| Что | Где |
| --- | --- |
| реестр методов (метод × провайдер) | `siha-billing/stores/payments.py` → `parse_methods` |
| создание платежа | `siha-billing/stores/payments.py` → `create_payment` |
| вебхук | `siha-billing/api/web.py` → `api_payment_webhook_lava` (+ общая `_process_payment_callback`) |
| чистое ядро + тесты | `stores/payments.py` (`lava_sign`/`lava_invoice_payload`/`parse_lava_webhook`/`verify_lava_signature`/`map_lava_status`), `tests/test_lava.py` |
