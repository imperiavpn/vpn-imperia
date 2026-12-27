# Runbook: новый путь подписки + хост CDN-подписки (Часть 2)

Цель: отдавать URL подписки на **домене CDN** (`https://<cdn>/<SUB_PATH>/<id>`) вместо
`https://sihavpn.site/sub/<id>`. CDN фронтит origin-ноду, origin проксирует запрос на
мастер. Если CDN-домен заблокируют — переназначаешь его A-запись в Cloudflare на IP
мастера, и **та же ссылка продолжает работать напрямую** (на мастере есть серт на этот
домен). **Старый `/sub` работает ВСЕГДА** (на нём выдано много подписок) — его маршрут не
трогается, новый путь добавляется отдельно.

```
клиент → https://<cdn-домен>/<SUB_PATH>/<id>
        → Cloudflare (edge TLS, кэш off для /SUB_PATH/)
        → origin-нода :443 (nginx location /<SUB_PATH>/ → proxy на мастер)   ← set-sub-proxy
        → мастер :443 (nginx location /<SUB_PATH>/ → 127.0.0.1:8000 sihaweb) ← шаг 2
        → sihaweb отдаёт подписку (маршрут /<SUB_PATH>/ = тот же get_subscription, что /sub)
ФОЛБЭК: A-запись <cdn-домен> в Cloudflare → IP мастера
        → клиент → мастер :443 напрямую (нужен серт на <cdn-домен> на мастере)  ← шаг 5 (issue_sub_cert)
```

> ⚠️ **Ничего не включается само.** Бэкенд по умолчанию `SUB_HOST_CDN_ENABLED=false` → новые
> ссылки строятся как раньше (`/sub` на мастере). Автоматика (кнопки в админке) по умолчанию
> в **Dry-run** и живёт только при `NODE_SSH_ENABLED=true`. Порядок ниже — сперва всё
> проверяем в dry-run, включаем флаг последним.

---

## Автоматика (что делают кнопки) — чтобы проверить оркестратор ДО включения

| Кнопка в админке | Что делает | Dry-run |
|---|---|---|
| Карточка origin → **«Назначить путь подписки на origin»** | node-agent `set-sub-proxy`: пишет сниппет `/etc/nginx/snippets/siha-sub-proxy.conf` + include в server-блок appaz, `nginx -t` + **откат** при провале, reload | да (деф.) — только показывает, что изменит |
| Карточка origin → **«Снять путь подписки (откат)»** | то же, `remove`: убирает include + сниппет, `nginx -t`, reload | да |
| CDN-фронты → **«Выпустить серт»** (поле домена) | `scripts/issue_sub_cert.sh`: certbot на домен + изолированный nginx server-блок на мастере, `nginx -t` + **откат** | да (деф.) — проверяет готовность (certbot/CF-токен), без выпуска |

Офлайн-тесты оркестратора (без нод/certbot, фейки в PATH) — гоняются локально:
```
bash appaz-vpn/deploy/tests/test-set-sub-proxy.sh      # origin-проксирование: dry/live/идемпотентность/откат/remove
bash siha-billing/scripts/tests/test-issue-sub-cert.sh # серт: dry/live/откат/битый домен/нет метода
```
Плюс чистая логика в CI: `pytest tests/test_node_orchestrator.py -k sub_proxy`, `pytest tests/test_sub_cert.py`.

---

## Предусловие: раскатать свежий node-agent на ноды

Глагол `set-sub-proxy` живёт в `appaz-vpn/deploy/node-agent.sh`. Чтобы ноды его знали:
```
# на мастере, из монорепы:
bash appaz-vpn/deploy/master/publish.sh            # перепаковать тарбол appaz-vpn
bash appaz-vpn/deploy/master/update-agent-all.sh   # раскатать node-agent на все ноды из /etc/appaz/nodes.list
```
Проверка на одной ноде: `ssh <origin> 'grep -c set-sub-proxy /opt/vpn-billing/appaz-vpn/deploy/node-agent.sh'` → ≥1.

---

## Шаг 1. Мастер: маршрут `/<SUB_PATH>/` в nginx (зеркало `/sub`)

Выбери `SUB_PATH` — РОВНО 8 букв/цифр (напр. `Ab3xK9m2`). В основном site-config мастера
(напр. `/etc/nginx/sites-enabled/sihavpn`), рядом с location, который проксирует `/sub` на
sihaweb, добавь:
```nginx
location /Ab3xK9m2/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_pass_request_headers on;          # x-hwid, user-agent — НЕизменными
}
```
```bash
sudo nginx -t && sudo systemctl reload nginx
```
> Этот маршрут на мастере добавляется руками (главный site-config мастера не в репе).
> Origin-часть (шаг 3) и серты (шаг 5) — автоматом из админки.

## Шаг 2. business_settings: SUB_PATH + рестарт sihaweb

Админка → Файлы → `business_settings.json`: добавь `"SUB_PATH": "Ab3xK9m2"` (тот же, что в
nginx). Затем:
```bash
sudo systemctl restart sihaweb
sudo journalctl -u sihaweb --since "1 min ago" --no-pager | grep -i "маршрут /Ab3xK9m2"
# должно быть: «Подписка: доп. маршрут /Ab3xK9m2/{device_id} активен»
```
Проверка (пока клиентам новый путь НЕ отдаётся — только маршрут поднят):
`curl -s -o /dev/null -w '%{http_code}\n' https://sihavpn.site/Ab3xK9m2/<любой-id>` — ведёт
себя как `/sub/<id>`.

## Шаг 3. Origin: location `/<SUB_PATH>/` → мастер (кнопкой, dry-run → живьём)

Для КАЖДОЙ origin-ноды (is_origin): карточка сервера → провижн → **«Назначить путь
подписки на origin»**.
1. С галкой **Dry-run** — убедись, что в ответе `changed:true` и путь/мастер верные
   (сниппет/ include ещё не пишутся).
2. Сними Dry-run → живьём (нужен `NODE_SSH_ENABLED=true`). В ответе `ok:true`,
   `nginx reload`. При `nginx -t` провале оркестратор сам откатит сниппет/include.

Проверка на ноде: `ssh <origin> 'nginx -T 2>/dev/null | grep -A1 "location /Ab3xK9m2/"'`.

> Ручной фолбэк (если нужен без SSH) — шаблон `appaz-vpn/nginx/appaz-sub-proxy.conf.example`,
> вставить в `server{443}` appaz.conf + `nginx -t && reload`.

## Шаг 4. Cloudflare для CDN-домена

Для каждого `role_sub` CDN-домена:
- A/AAAA → IP **origin-ноды**, **Proxied** (как обычный CDN-фронт обхода).
- Cache Rule: **Bypass cache** на `/<SUB_PATH>/*` (подписка персональная и РАЗНАЯ по типу
  клиента). Серверный ответ уже несёт `Cache-Control: no-store` — это защита по умолчанию;
  bypass-rule на CDN — дополнительный слой (важно для CDN, что не honor'ят Cache-Control).
- SSL/TLS: **Full (strict)**.

> ⚠️ **Не каждый CDN пропускает произвольный путь.** Проверено: **Yandex CDN** пропускает
> (`https://cdn.siha.one/<SUB_PATH>/<uuid>` → 200, байт-в-байт с мастером), **TimeWeb CDN**
> — НЕ пропускает (403 на UUID-путь). Перед `role_sub` проверь кандидат-домен:
> `curl -s -o /dev/null -w "%{http_code} %{content_type}\n" https://<домен>/<SUB_PATH>/<реальный-device-id>`
> — ждём `200 application/json` (или `text/plain` для plain-тарифа), совпадающий с мастером.

## Шаг 5. Мультисертификаты на мастере (для фолбэка «CF→мастер»)

Чтобы можно было переназначить A-запись CDN-домена на мастер и ссылка продолжила работать,
у мастера должен быть серт на этот домен. Метод — **DNS-01 Cloudflare** (не требует, чтобы
домен резолвился на мастер → можно пред-выпустить заранее):
```bash
# один раз на мастере:
sudo apt install -y certbot python3-certbot-dns-cloudflare
printf 'dns_cloudflare_api_token=<CF_TOKEN_с_правом_Edit_DNS>\n' | sudo tee /etc/letsencrypt/cloudflare.ini
sudo chmod 600 /etc/letsencrypt/cloudflare.ini
```
Затем в админке: **CDN-фронты → «Сертификат мастера на домен подписки»** → впиши домен →
**Dry-run** (проверит: certbot есть, метод `dns-cloudflare`, покажет server-блок) → сними
Dry-run → **«Выпустить серт»**. Скрипт выпустит серт и поставит изолированный server-блок
`/etc/nginx/sites-enabled/siha-sub-<домен>.conf` (`nginx -t` + reload, откат при провале).
`certbot renew` (таймер) продлит все серты автоматически.

## Шаг 6. Включение новых ссылок

Когда шаги 1–5 проверены на целевых клиентах (INCY/HAPP/v2raytun импортируют
`https://<cdn>/Ab3xK9m2/<id>`):
1. CDN-фронты → галка **«Для ссылки подписки»** (`role_sub`) у нужных доменов.
2. business_settings → `"SUB_HOST_CDN_ENABLED": true` → `sudo systemctl restart sihaweb`.

С этого момента НОВЫЕ ключи и «Обновить ключ» выдают новый путь на домене CDN. Старые
`/sub`-ссылки работают как работали.

---

## Фолбэк при блокировке CDN

1. В Cloudflare A-запись заблокированного `<cdn-домен>` → **IP мастера**.
2. Серт на мастере уже есть (шаг 5) → TLS поднимется.
3. Клиенты с выданной ссылкой продолжают получать подписку (теперь напрямую с мастера).

## Откат (быстрый → полный)

- **Быстрый:** business_settings → `SUB_HOST_CDN_ENABLED: false` → `restart sihaweb`. Новые
  ссылки снова `/sub`. Уже выданные CDN-ссылки продолжают работать.
- **Origin:** кнопка **«Снять путь подписки (откат)»** на каждой origin (или `remove`
  вручную: убрать include + сниппет + reload).
- **Полный:** сними `role_sub` с фронтов, убери `SUB_PATH` из business_settings, `restart
  sihaweb` (маршрут `/SUB_PATH/` больше не регистрируется), убери location из nginx
  мастера, при желании — server-блоки доменов (`siha-sub-*.conf`).

## Риски / что проверить

- **Заголовки через 2 прокси-хопа.** На тест-устройстве проверь, что HWID-замок/телеметрия
  работают так же, как через `/sub` (sihaweb лог `/sub HWID-слот …`). `proxy_pass_request_headers
  on` стоит на обоих хопах; Cloudflare `x-*` пробрасывает.
- **Реальный IP клиента** теперь в цепочке `X-Forwarded-For` CF→origin→master. Для IP-лимита
  при необходимости добавь origin-IP в доверенные/`SUB_EXEMPT_IPS`. HWID — основная
  идентичность, этот риск вторичен.
- **Смена `SUB_PATH`** = рестарт sihaweb + правка nginx на мастере + повтор «Назначить путь
  подписки» на всех origin. Выбери путь один раз.

## Связанное (код)
- `core/config.py` (`SUB_PATH`/`SUB_HOST_CDN_ENABLED`), `stores/bypass.py`
  (`build_sub_url`/`valid_sub_path`/`pick_sub_front`), `stores/device_service.py` (`_sub_url`),
  `api/web.py` (lifespan — регистрация маршрута).
- Origin-проксирование: `appaz-vpn/deploy/node-agent.sh` (`set-sub-proxy`),
  `stores/node_orchestrator.py` (`push_sub_proxy`/`sub_proxy_spec`),
  `api/admin/servers.py` (`/api/origin/{id}/set-sub-proxy`).
- Серты: `stores/sub_cert.py` (`nginx_server_block`/`valid_domain`),
  `scripts/issue_sub_cert.sh`, `api/admin/servers.py` (`/api/sub-cert/issue`).
