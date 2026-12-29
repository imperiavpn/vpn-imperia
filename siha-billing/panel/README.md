# panel — интеграция с 3x-ui / Xray-панелями

## Подписки с отдельными ключами HWID

Актуальный контракт — [3x-ui 3.x, OpenAPI 3.0.3](../../docs/3x-ui-openapi.json). [Руководство по интеграции](../../docs/3x-ui-api.md) описывает авторизацию, пакетные операции, сбор статистики и синхронизацию эталонного JSON. Адаптер `slot_adapter.py` вызывается службой подписок. Публичный `/sub` для слотов не обращается в панель.

## Остальные функции панели и совместимость

Всё, что связано с HTTP API 3x-ui и легаси-панелей: логин, вкладки
inbound, добавление/удаление клиентов, чтение traffic-статистики,
reconcile-состояния.

| Файл                    | Ответственность                                                              |
|-------------------------|-------------------------------------------------------------------------------|
| `xray_api.py`           | Основной клиент: логин по 2 схемам (v3.2+ / legacy), CRUD клиентов, sub-links. `get_client_links_grouped` (ссылки по серверу для JSON; `conn_types=` — привязать клиента ТОЛЬКО к инбаундам этих типов, соло-провижн пула; `keep_inbound_ids=` — только к этим id, обход-exit'ы), `get_origin_exit_links` (обход: за ОДИН fetch карта exit→inbound + решение used-exit'ов + провижн только к ним), `_conn_type_of_inbound`/`_filter_eligible_by_conn` (классификатор+фильтр для пулов), `_client_links_for_server(prefetched_inbounds=)` (переиспользует уже прочитанные инбаунды), `_resolve_servers` (сортировка «свободный первым» по `server_load_map` — трафик за 24ч, `SMART_ROUTING_LOAD_WINDOW_HOURS`), `_is_lifeline_inbound` (маркер `NODE_LIFELINE_INBOUND_MARKER` → выделенный lifeline-инбаунд исключается из обычных device-подписок в `_eligible_inbounds`, рядом с `_is_bridge_relay_inbound`). `add_bridge_client` (общий фикс-UUID на bridge-релей make_exit И на lifeline-инбаунд make_lifeline через API КЛИЕНТ-СУЩНОСТЕЙ панели `/panel/api/clients/*`. Клиент здесь — самостоятельная сущность по email, привязанная к N инбаундам; источник правды — `_v32_get` (`clients/get`), НЕ `settings`/`clientStats` (панель их синтезирует → врут: Amsterdam репортил «есть», а сущности не было → клиент не виден). Логика: привязана РОВНО к целевому инбаунду → «exists»; привязана не туда (размазана ручным Save/прошлыми версиями) → снести целиком `_v32_delete` (`clients/del`, со ВСЕХ инбаундов) и создать начисто `_bridge_clients_add` (`clients/add`, форс flow + limitIp=0); нет — просто создать; страховка — если add упал «email already in use» (`_looks_like_dup_email`), `clients/del`+повтор. **UN-SMEAR НЕ через легаси `/panel/api/inbounds/{id}/delClient/{uuid}` — на этой панели он 404** (боевой баг nl#4: un-smear молча не срабатывал, add падал «email already in use»), а через `clients/del`) |
| `xray_json.py`          | JSON-подписка (тариф `sub_format='json'`): URI→Xray-outbound + сборка контейнеров (observatory + `leastLoad`-балансировщик + decoy VLESS-TCP-REALITY). Скелет — константы `_INBOUNDS/_OBS_PING/_BAL_STRATEGY/_DNS/_POLICY`. `load_routing_config` + `_happ_to_xray_rules/_dns` транслируют `core/routing.json` (HAPP-формат) в Xray `routing.rules/dns.servers`; `FakeDNS:"true"` включает fakedns (pool `198.18/15`, dns-out, sniffing). Fail-soft: нет routing.json → встроенный дефолт. Пулы v2: `build_connection_profile` (одно подключение, без observatory; `telegram_only` для lifeline; `inbound_protocol` mixed/socks/http), `happ_sub_headers` (JSON-карта → /sub-заголовки управления HAPP: MTU/xray-tun/tun-type, за `HAPP_SUB_HEADERS`; dict ИЛИ JSON-строка на входе, вложенный объект-значение типа `custom-tunnel-config` → валидный JSON, не python-repr), `build_split_profile`+`split_routing_rules` (ПАРНЫЙ пул за `SUB_POOL_SPLIT_ENABLED`: два outbound'а в одном контейнере, tcp→один/udp→другой, БЕЗ observatory; fail-soft на одну сторону) + `build_subscription(pool_profiles=)` раскладывает контейнеры по ЗОНАМ (без ручного sort_order): зона 1 — обычные серверы (normals), зона 2 — пулы подключений (pool_profiles), зона 3 — АВТО-дубли обхода, зона 4 — origin-СВОБОДА; внутри зоны — наименее нагруженный первым (маркер `| pool` пропускается из обычных) |
| `xray_retry.py`         | Ретраи с экспоненциальным бэкоффом и логгинг неудач в arq-очередь              |
| `xray_reconcile.py`     | Периодический reconcile: сверка состояния БД ↔ панели (по `assigned_server_ids`), alert на дрейф (REG-059/060). НЕ считает orphan'ом доп-контейнер connection/lifeline-пула (его сервер by design не в assigned) — `_should_remove_from_server` |
| `xray_anti_share.py`    | Обнаружение шаринга подписки: анализ concurrent IP-адресов, ограничения         |

## Импорты

`panel.*` → `core.*` + узкие точки в `stores.server_store`
(`get_active_servers`) и `stores.inbound_overrides_store` (`get_map`).
Наружу — только через свои функции, которые вызываются из
`stores.device_service`, `workers.arq_worker`, `workers.traffic_collector`.
