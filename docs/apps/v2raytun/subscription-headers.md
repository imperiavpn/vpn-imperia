# Заголовки подписки v2RayTun

v2RayTun читает HTTP-заголовки ответа подписки (а также body-заголовки) и по
ним настраивает профиль. Поддерживаются как обычные (raw), так и
base64-кодированные значения body-заголовков.

> Часть этих заголовков наш `/sub` уже формирует (`profile-title`,
> `subscription-userinfo`, `profile-update-interval`, `announce`, `routing`) —
> см. HANDOFF → «Подписка v2» и `siha-billing/api/web.py` (`get_subscription`).

## profile-title

Название подписки, отображаемое в приложении. Два формата:

- обычная строка;
- строка в base64 (обязателен префикс `base64:`).

```
profile-title: "MyVPN"
profile-title: "base64:8J+agCBNeVZQTg=="
```

## subscription-userinfo

Информация о подписке: сколько трафика использовано, максимум трафика и когда
подписка заканчивается. Поддерживаемые значения:

- `upload`
- `download`
- `total`
- `expire`

Передавать все параметры не обязательно.

```
subscription-userinfo: "upload=0; download=100000; total=2000000; expire=1749954800"
subscription-userinfo: "expire=1749954800"
```

## profile-update-interval

Интервал автообновления подписки. **Значение задаётся в часах.** Например,
`profile-update-interval: 1` означает обновление раз в час.

```
profile-update-interval: "1"
profile-update-interval: "12"
```

## routing

v2RayTun может автоматически применять общий (shared) роутинг для этой подписки.

```
routing: "eyJkb21haW5TdHJhdGVneSI6IkFzSXMiLCJpZCI6IjFFQUE4OEJCLUI1RjUtNEY2OS04MkQwLTlGRjQ0OTkwODc5NCIsImJhbGFuY2VycyI6W10sImRvbWFpbk1hdGNoZXIiOiJoeWJyaWQiLCJydWxlcyI6W3siZG9tYWluIjpbInJlZ2V4cDouKlxcXFwucnUkIiwiZ2Vvc2l0ZTpjYXRlZ29yeS1ydSJdLCJpZCI6IjlDQTYyQzY5LTNEN0EtNEZFNS05RTE5LTIxODlFMkU0ODUzRSIsIm91dGJvdW5kVGFnIjoiZGlyZWN0IiwidHlwZSI6ImZpZWxkIiwiX19uYW1lX18iOiJEaXJlY3QgUnVzc2lhIiwiaXAiOlsiZ2VvaXA6cnUiXX1dLCJuYW1lIjoiRXhhbXBsZSJ9"
```

**Как получить base64-роутинг:** в приложении экспортируйте настроенный
роутинг — результат будет вида `eyJkb21haW5...`. Именно это значение
передаётся в заголовке `routing`.

Важно:

1. Роутинг из подписки имеет приоритет над роутингом, настроенным в приложении,
   и над Direct Service.
2. Значение роутинга должно быть **ровно** таким, как получено из приложения.
3. При использовании роутинга из подписки в логах приложения появляется
   соответствующее сообщение.

## announce

Объявление для конкретного пользователя или сразу всех пользователей — текст
произвольный. Форматы: обычная строка или base64 (префикс `base64:`).

Поддерживается **цветной текст**: перед словом укажите `#RRGGBB`. Ссылку,
которая откроется по клику на текст объявления, задаёт
[announce-url](#announce-url).

```
announce: "🚀 Our servers got a #27e8d5performance boost to #e8cb27lighting speed!"
announce: "base64:8J+agCBPdXIgc2VydmVycyBnb3QgYSAjMjdlOGQ1cGVyZm9ybWFuY2UgYm9vc3QgdG8gI2U4Y2IyN2xpZ2h0aW5nIHNwZWVkIQ=="
```

## announce-url

Ссылка, которая откроется при клике на текст объявления.

```
announce-url: "https://t.me/v2raytun"
```

## update-always

Принудительно обновлять подписку при каждом входе пользователя в приложение.

- при включении v2RayTun игнорирует
  [profile-update-interval](#profile-update-interval);
- подписка обновляется при каждом входе, но только если VPN у пользователя
  выключен.

```
update-always: "true"
```

## network-filter

Необязательный заголовок: показывать ли конфигурации в зависимости от типа сети
пользователя. При `true` приложение фильтрует конфигурации по их именам:

- содержащие `LTE` или `Only mobile` — показываются только в мобильной сети;
- содержащие `WiFi` или `Only Wifi` — только в Wi-Fi;
- остальные конфигурации показываются всегда.

Если заголовок отсутствует или установлен в `false` — фильтрация не применяется.
