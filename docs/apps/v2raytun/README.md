# v2RayTun — документация

Инструкции и справка по приложению **v2RayTun** (iOS / Android / Windows).

## Страницы

| Файл | О чём |
|------|-------|
| [premium-plus.md](premium-plus.md)               | Подписка Premium+ для VPN-сервисов: брендирование, антиблокировочная замена доменов, поддержка, оплата, добавление доменов |
| [subscription-headers.md](subscription-headers.md) | Заголовки ответа подписки: `profile-title`, `subscription-userinfo`, `profile-update-interval`, `routing`, `announce` / `announce-url`, `update-always`, `network-filter` |
| [device-limit.md](device-limit.md)               | Лимит устройств по HWID (`X-HWID` и др., формат Remnawave) |
| [deep-links.md](deep-links.md)                    | Deep link `v2raytun://import/...` и Crypto link `v2raytun://crypt/...` (+ RSA-ключ) |
| [privacy-policy.md](privacy-policy.md)            | Политика конфиденциальности приложения v2RayTun (перевод оригинала, справочно) |

## Связь с нашим бэкендом

- Заголовки подписки формирует `siha-billing/api/web.py` (`get_subscription`);
  общий обзор — HANDOFF → «Подписка v2».
- HWID-замок читает `x-hwid` (флаги `SUB_HWID_ENABLED` / `SUB_HWID_ENFORCE`).
- Для «дженерик» xray-клиентов (v2raytun/hiddify) JSON-подписка отдаётся без
  decoy-outbound'а — см. `panel/xray_json.py`.
- **JSON-подписка «дженерик»-клиентам (v2raytun/hiddify) идёт БЕЗ `inbounds`**
  (`xray_json.inbounds_for("generic") == []`). Vanilla xray-клиент поднимает свой
  локальный слушатель сам — см. ниже «Известные проблемы».

## Известные проблемы

### ПК: `bind: Only one usage of each socket address` на 10808 (а на Android работает)

**Симптом (из лога клиента):**

```
run failed: app/proxyman/inbound: failed to listen TCP on 10808 …
listen tcp 127.0.0.1:10808: bind: Only one usage of each socket address
  (protocol/network address/port) is normally permitted.
Core exited with code 1 / SOCKS 10808 is not ready, aborting…
```

**Причина.** v2RayTun — vanilla xray-клиент: он САМ поднимает локальный SOCKS/
HTTP-слушатель на `127.0.0.1:10808` (точка входа системного прокси), независимо
от того, что пришло в подписке. Если наш JSON-контейнер ТОЖЕ объявлял `inbound`
на 10808, на **десктопе** (Windows/macOS/Linux) это второй bind того же порта →
xray-core не стартует. На **Android** тот же клиент работает через TUN (VpnService),
отдельного bind 10808 нет — поэтому «на телефоне всё ок, на ПК ошибка».

**Исправление (в бэкенде).** JSON-подписка теперь отдаёт `inbounds` **по типу
клиента** (`panel/xray_json.inbounds_for`): форкам INCY/HAPP — наш `mixed-in:10808`
(им нужны наши sniffing/fakedns, на мобиле конфликта нет), vanilla v2raytun/
generic — `inbounds: []`. Клиент вклеивает наши `outbounds`/`routing` в свой
рантайм-шаблон и слушает 10808 сам. Отдельных действий от пользователя не нужно —
после обновления ключа/подписки десктоп-v2RayTun стартует. Регрессы —
`tests/test_xray_json.py` (`test_generic_has_no_inbounds_all_builders`,
`test_forks_keep_inbound_all_builders`).

> Источник: экспорт из официальной документации v2RayTun (GitBook), теги
> сконвертированы в GitHub-Flavored Markdown, тексты переведены на русский.
> Скриншоты из оригинала при необходимости кладите в `files/` вручную.
