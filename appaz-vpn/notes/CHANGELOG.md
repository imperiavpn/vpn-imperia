## 2026-11 — net-stabilize шаг 14: nginx не шлёт X-Forwarded-For в xray

Журнал нод заливало `WARNING … received "X-Forwarded-For" … "sockopt.trustedXForwardedFor" is
not configured; ignoring it and using the real remote address` — по строке на КАЖДЫЙ запрос
(xhttp = тысячи в минуту). По Xray-docs заголовок без `trustedXForwardedFor` просто
игнорируется, т.е. пользы от него нет → в локейшнах, проксирующих на локальный xray
(`http://127.0.0.1:`, `http://unix:`, `grpc://`), ставим `X-Forwarded-For ""`.
НЕ трогаем: блоки с `X-Siha-Secret-Key` (обход — там XFF доверен), панель
(`https://127.0.0.1:` — её XFF читает fail2ban), внешние upstream'ы. Идемпотентно,
`nginx -t` + откат, dry-run, DETECT `nginx_xff_xray`. Шаблон новых нод обновлён.
Тест — `deploy/tests/test-net-stabilize.sh` (кейсы 23–24).

# CHANGELOG

История значимых изменений архитектуры.

## 2026-11 — гигиена логов: nginx пишет только 4xx/5xx, logrotate, лимит journald
- **Боевой кейс Riga:** `/var/log/nginx/access.log` вырос до 13 ГБ → диск 100% → PostgreSQL панели
  PANIC «No space left on device» → панель не читает БД → мастеру `HTTP 401`, вход по логину не
  проходит, после ребута nginx отдаёт 502. Не взлом: nginx писал КАЖДЫЙ запрос VPN-каналов (xHTTP
  packet-up — тысячи в минуту), «Стабилизировать сеть» выключала только ufw-логи.
- **`nginx/nginx.conf` (шаблон новых нод):** `map $status $appaz_loggable` + `access_log … combined
  if=$appaz_loggable` — пишем только 4xx/5xx. fail2ban (`nginx-badbots/-tlsjunk/-authabuse`) матчит
  только их → защита не теряется (поэтому НЕ `access_log off`).
- **`deploy/net-stabilize.sh` шаги 6–8 (существующие ноды):** (6) тот же патч строки access_log в
  `/etc/nginx/nginx.conf` (бэкап, свой формат сохраняется, `nginx -t` → reload / откат), (7) logrotate
  `appaz-nginx` (daily, maxsize 100M, rotate 5) только если своей ротации nginx нет, (8) journald
  `SystemMaxUse=300M`. DETECT: `nginx_log_filtered`/`nginx_access_mb`/`nginx_logrotate`/`disk_use_pct`.
  Offline — `tests/test-net-stabilize.sh` (кейсы 6–10: apply, идемпотентность, откат при `nginx -t`,
  свой формат, нет nginx). `deploy.sh` не менялся → SHA256 тот же.
- **Раскатка:** биллинг → «Опубликовать все» → «Обновить агент» → «Стабилизировать сеть».
- **net-stabilize шаги 9–12 (по итогам аудита всех нод):** главный корень — на образах HostVDS
  выключен `logrotate.timer` → не ротировалось ничего (access.log 3–17 ГБ на каждом exit). Теперь:
  (9) logrotate.timer unmask+enable, (10) ротация лога node-agent, (11) rsyslog off — дубль journald
  (только при fail2ban `[sshd] backend=systemd` или без fail2ban; + `ForwardToSyslog=no`),
  (12) apt не хранит .deb + разовый `apt-get clean`. Offline — кейсы 11–15 `test-net-stabilize.sh`.
  disk-audit: access_log из `nginx -T` (а не grep по бэкапам), дата последней ротации, rsyslog/apt.
- **net-stabilize шаг 13 — snapd purge** (VDSina-образы: snapd+LXD «про запас», ~0.4 ГБ): только
  если в snap лишь lxd/core*/snapd, в LXD пусто и apt удаляет лишь snapd; после удаления apt-pin
  `siha-no-snapd`. С кнопки мастера — фоном (`systemd-run`, node-agent `SNAPD_PURGE_BG=1`), чтобы
  таймаут SSH не оборвал dpkg. Offline — кейсы 16–22 `test-net-stabilize.sh`.
- **`deploy/disk-audit.sh`** — read-only аудит «мусора» на ноде (логи стека и их ротация, кэши,
  остатки, БД панели) + offline `tests/test-disk-audit.sh` (гард «только чтение», секции, ровные
  колонки на кириллице).

## 2026-11 — apply-templates: pass-through доп-полей блоба (сброс трафика инбаунда)
- **apply-templates.sh + conn_templates.build_inbound_add_payload** — payload инбаунда теперь
  собирается ОТ блоба шаблона с pass-through доп-полей (перетираем только remark/up/down/enable/
  settings-stream-sniffing-allocate→строки; срезаем id/clientStats/userId/tag). Так inbound-level
  «Сброс трафика» форка (и total/expiryTime), заданный в JSON шаблона, долетает до ноды. Offline —
  `test-apply-templates.sh` (pass-through reset/resetDay + срез панель-полей).

## 2026-11 — enroll: домен клиентам, имя сервера, доп-IP, порт 443; externalProxy remark
- **init-server.sh** — имя сервера теперь ставит системный `hostname` (sanitized) + экспортит
  `SIHA_SERVER_NAME`; deploy/bek enroll берут `${SIHA_SERVER_NAME:-$(hostname)}` (раньше имя жило
  только в PS1 → карточка получала дефолт VDS `server-tfk9`).
- **deploy.sh** — enroll шлёт `client_host=$DOMAIN` (домен клиентам), `extra_ips=$(hostname -I)`
  (мастер отфильтрует публичные и заменит ими доп-IP карточки), и `port=443` при `PANEL_ISOLATED=1`
  (панель за nginx → raw webPort снаружи мёртв). SHA256 пересчитан.
- **lib/enroll.sh** — `enroll_exit_payload` +client_host +extra_ips (args 12/13).
- **apply-templates.sh** — `externalProxy[].remark` → ЧИСТОЕ имя подключения (`conn_display_name_sh`:
  `[flag-tag]`→FLAG_CODE без эмодзи/маркера) вместо протухшего remark шаблона.
- **Мастер** — `node_enroll.public_extra_ips`/`domain_store.replace_server_ips`/`conn_templates.
  conn_display_name`/`server_store.enroll_update_connection(client_host=)`; enroll-exit ставит
  client_host (edit+new) и заменяет доп-IP карточки. Offline — test-enroll/test-apply-templates.

## 2026-11 — enroll: CSRF-фикс, включение карточки, real_ip+бек, нода→мастер по EDGE_MASTER_ADDR
- **web.py** — весь префикс `/api/node/` в CSRF-исключениях (enroll падал «CSRF токен отсутствует»;
  machine-to-machine по деплой-токену). ⚠️ **ПОБОЧНО чинит «не спрашивает пароль токена»:** первый
  `POST /api/node/token-auth` (пустой пароль) получал CSRF-403 → `token_auth_try`→`BAD` → начальный
  `case` в bootstrap падал в `*) SKIP` (молча продолжал БЕЗ запроса пароля). Теперь вернётся `401`→
  `NEED`→промпт. enroll-exit edit → `is_active=TRUE` (карточка включается). После enroll — авто-синк
  master real_ip (best-effort).
- **bootstrap-node.sh.template** — token-auth тоже на `_api_host` (EDGE_MASTER_ADDR), как enroll/templates.
- **master_realip** — `node_trusted_ips` берёт `host` И `bek_host` активных нод (кнопка «real_ip нод»
  и авто-синк после enroll добавляют и IP бека).
- **bootstrap-node.sh.template + publish.sh + node_tokens.publish_env** — `@MASTER_API_HOST@`
  (=EDGE_MASTER_ADDR): нода шлёт enroll/templates/notify на стабильный хост, а не на host тарбола.
  Пусто → host из BASE_URL (обратная совместимость). ⚠️ применяется на НОВОМ bootstrap («Опубликовать все»).
- **apply-templates.sh** — лог «✓ создан» показывает реальный remark (`🇳🇱 NL xHTTP | @tpl2`), не raw `$name`.

## 2026-11 — apply-templates: host/SNI ноды, сокеты, reality; enroll-диагностика; nginx Alt-Svc
- **apply-templates.sh** — `substitute_node_host_blob` (jq, маркер-блок `# >>> substitute-node-host`):
  домен ЭТОЙ ноды (`NODE_DOMAIN="$DOMAIN"` из deploy.sh) в host/SNI не-reality полей шаблона
  (ws/xhttp host, hysteria `tlsSettings.serverName`, externalProxy dest/sni, http host, grpc authority).
  REALITY — камуфляж-домен, не трогаем; при наличии reality-шаблона скрипт спрашивает SNI (Enter=из
  шаблона / вручную → `REALITY_SNI`).
- **apply-templates.sh** — `ensure_xray_runtime_dir`: шаблон с `listen /run/xray/*.sock` на свежей
  ноде ронял xray (нет каталога/RuntimeDirectory) → создаём каталог + systemd drop-in (+рестарт x-ui,
  если каталог впервые). Зеркало migrate-unix-sockets шаг 1.
- **lib/enroll.sh** — `enroll_post` без `curl -f`: на ошибке печатает `HTTP <код> <тело>` (видно
  disabled/token_locked/card_not_found вместо «нет ответа»). deploy.sh — подсказка по кодам.
- **nginx/appaz.conf** — `add_header Alt-Svc 'h3=":443"; ma=86400' always;` в server{443} по умолчанию
  (камуфляж HTTP/3 на ВСЕХ нодах, не только multi-IP; mask-hysteria-ip видит и не дублирует).
- **deploy.sh** — передаёт `NODE_DOMAIN`; SHA256 пересчитан. Offline — `tests/test-apply-templates.sh`
  (host/SNI/reality/сокеты), `tests/test-enroll.sh` (диагностика).

## 2026-11 — Флаг-префикс у каждого создаваемого подключения
- **apply-templates.sh** — `build_remark_flag` (маркер-блок `# >>> build-remark-flag`): перед именем
  КАЖДОГО инбаунда ставит `FLAG_EMOJI` (`🇳🇱 xHTTP | @tpl5`); плейсхолдер `[flag-tag]` в имени шаблона
  → `FLAG_CODE` (`[flag-tag] xHTTP` на LV → `🇱🇻 LV xHTTP`). Нет `FLAG_EMOJI` → без префикса.
- **deploy.sh** — выбор флага ОДИН раз ДО `apply-templates.sh`, экспорт `FLAG_EMOJI`/`FLAG_CODE`
  (+ `_flag` для enroll); дубль-выбор в enroll-блоке убран. SHA256 `deploy.sh` пересчитан.
- **Мастер** (`GET /api/node/server-flags`) отдаёт `emoji`+`code` у каждого флага
  (`server_flags.flag_emoji`/`flag_code`, region-indicator→буквы считает мастер).
- Offline — `deploy/tests/test-apply-templates.sh` (флаг-кейсы `[flag-tag]`/без тега/без флага).

## 2026-11 — Имя сервера для клиентов (флаг) + bek_name при поднятии
- **deploy.sh (enroll-exit)** — тянет список флагов мастера (`lib/enroll.sh` `enroll_fetch_flags`),
  показывает номерами; выбранный номер → `flag_choice` в enroll, мастер резолвит в `display_name`.
  Техническое имя карточки = `hostname`. SHA256 `deploy.sh` пересчитан.
- **init-server.sh (run_back)** — enroll-bek шлёт `bek_name=hostname`.
- **apply-templates.sh** — `-k` к локальной панели (self-серт по IP) + видимый HTTP-код в ошибке.
- **deploy.sh** — enroll best-effort (`|| _eresp=""`), больше не роняет установку (exit 22).
- Offline — `deploy/tests/test-enroll.sh` (flag_choice/bek_name/меню флагов).

## 2026-11 — Пароль на токен заведения (гейт поднятия ноды)
- **bootstrap-node.sh.template** — шаг авторизации: если у токена на мастере задан пароль
  (`POST /api/node/token-auth` → 401), спрашивает пароль (или env `NODE_TOKEN_PASSWORD`),
  получает HMAC-тикет, экспортирует `NODE_TOKEN_TICKET`. Нет пароля/старый мастер → продолжает.
- **lib/enroll.sh** — `enroll_post` шлёт `X-Token-Ticket`, когда тикет задан (мастер требует его
  в enroll, если у токена есть пароль). TG-реле (notify) тикет не шлёт.
- Функции в маркер-блоке `# >>> token-auth`; offline-тест `deploy/tests/test-token-auth.sh`.
  deploy.sh не трогался (SHA256 без изменений). После обновления — `publish.sh` + «Опубликовать все».

## 2026-11 — Фронт удалён, бек в карточке exit, саморегистрация ноды на мастере
- **Фронт удалён целиком** (фича не доработана): `setup-front.sh`, `run_front`/«Это ФРОНТ?»
  в init-server, node-agent `allow-front`/`set-front-relay`, attach/detach-front, колонки
  `servers.front_*`, тесты test-*front*. init-server теперь спрашивает только «Это БЕК?».
- **Бек = поля карточки exit** (не отдельный сервер): `servers.bek_host`/`bek_ssh_port`;
  мастер SSH-ит на бек по этим полям (`_bek_pseudo_server`). Легаси `back_server_id` дропнут.
- **Саморегистрация ноды** (`deploy/lib/enroll.sh`): `run_back` → «Прикрепить бек к карточке
  EXIT по id?» → POST `/api/node/enroll-bek`; `deploy.sh` (конец, exit) → «Добавить/обновить
  карточку? новая/изменить id?» → POST `/api/node/enroll-exit` (панель-креды report.sh XUI_*).
  Авторизация — деплой-токен, гейт мастера `NODE_ENROLL_ENABLED` (деф. off). Офлайн-тест
  `tests/test-enroll.sh`. Пересчитан `deploy.sh.sha256`.

## 2026-11 — Шаблоны подключений: нода создаёт инбаунды из шаблонов мастера (3x-ui API)
Мастер (биллинг) держит «шаблоны подключений» (универсальные блобы инбаундов). Нода создаёт
из ВКЛючённых шаблонов инбаунды через API локальной панели 3x-ui — НЕ сырым SQL (требование
владельца).
- **`deploy/apply-templates.sh`** (новый, идемпотентный, offline-тестируемый): тянет
  ВКЛючённые шаблоны с мастера (`GET …/api/node/conn-templates?token=`, деплой-токен из
  `NOTIFY_RELAY_*`), логинится в ЛОКАЛЬНУЮ панель Bearer `XUI_API_TOKEN` (без куки-логина),
  создаёт инбаунды `POST /panel/api/inbounds/add` с маркером `@tpl<id>` в remark (по нему
  мастер на /sub применяет fp-правила). Идемпотентно: пропуск по маркеру/занятому порту;
  settings/streamSettings/sniffing — строками, clients=[]. `DRY_RUN=1` — только план.
  Offline-тест — `deploy/tests/test-apply-templates.sh` (fake curl: создание/идемпотентность/
  dry-run/провал/нет источника).
- **`deploy/deploy.sh`** (конец, после TG-отчёта): промпт «Создать на ноде подключения из
  шаблонов мастера?» для ROLE=exit+панель+master-путь (git-путь без токена — пропуск).
  Пересчитан `deploy.sh.sha256`.
- **node-agent `unhide-inbounds`** (+ `lib/xui-db.sh:db_unhide_inbounds`): сделать ВСЕ инбаунды
  видимыми в панели (баг «id 1 занят, а в панели пусто» — форк скоупит `inbounds/list` по
  user_id токена). Выставляет всем user_id как у большинства (= админ-токен). НЕ удаляет (по
  просьбе владельца). Offline-тест — `deploy/tests/test-xui-db.sh`. В whitelist `core/node_ssh`;
  бэкенд-кнопка «Показать скрытые инбаунды» в карточке ноды.

## 2026-11 — БЕК: интернет-egress exit-ноды через бек-сервер по IPIP (автоматизация)
Интернет-трафик КЛИЕНТОВ exit-ноды выходит через отдельный бек-сервер (чистый IP, SNAT),
VPN-вход и управление остаются на IP exit'а. Оба конца в одной стойке ДЦ → IPIP без
шифрования (выбор владельца). Автоматизировано с мастера по SSH + лишние порты на беке закрыты.
- **`setup-egress.sh ROLE=gw|via`** (идемпотентно, dry-run, remove):
  - `via` (EXIT): IPIP-туннель до бека + **connmark** (ВХОДЯЩИЕ соединения — VPN :443/SSH/
    панель — метятся, их ОТВЕТЫ уходят по main-IP) + **policy-route** (fwmark→main, to <бек>→
    main анти-петля, остальное→туннель). Всё НОВОЕ исходящее (egress, что эмитит xray-freedom)
    уходит в туннель → бек. БЕЗ правки live-xray. rp_filter=2 (loose).
  - `gw` (БЕК): ip_forward + MASQUERADE туннель→WAN + FORWARD; ufw default deny incoming,
    allow SSH + всё от exit (IPIP=proto4) — лишние порты закрыты.
- **node-agent `egress-gw` / `egress-via`** — тонкие обёртки над setup-egress.sh (в whitelist
  node-agent + `core/node_ssh`). Адреса туннеля (/30 из 10.201.0.0/16) назначает бэкенд
  детерминированно по exit-id (`node_orchestrator.egress_tunnel_spec`) → один бек обслуживает
  много exit'ов без коллизий.
- **Бэкенд:** колонка `servers.back_server_id`, `node_orchestrator.push_egress_back` (поднимает
  ОБА конца: apply — сперва бек, потом exit; remove — наоборот; если бек не поднялся — exit НЕ
  трогаем), endpoint `POST /admin/api/server/{id}/egress-back`, кнопки «План / Привязать бек /
  Отвязать» в модалке провижна ноды. Гейт `EGRESS_BACK_ENABLED` (деф. False → только dry-run).
- Офлайн-тесты: `deploy/tests/test-setup-egress.sh` (план/apply/валидация/remove),
  `siha-billing/tests/test_node_orchestrator.py::test_egress_tunnel_spec_*`.
- **Bootstrap бека одной командой (B5):** `init-server.sh` спрашивает «Это БЕК (egress-шлюз)?»
  (если не фронт) → ставит backend-ключ (`install-backend-key.sh`, т.к. deploy.sh пропускаем) и
  ВЫХОДИТ, минуя deploy.sh (xray/панель беку не нужны). `run_back`. Тот же `curl … bootstrap.sh
  | bash` поднимает ноду, фронт ИЛИ бек. Дальше на мастере: добавить бек в Админку (host/ssh_port)
  → на карточке exit «Бек (egress)» → выбрать → «План»/«Привязать».

## 2026-11 — Релей обхода ЧЕРЕЗ ФРОНТ: setup-front.sh source-DNAT + глагол set-front-relay
Чтобы тоннель обхода шёл origin→front→exit (когда перед exit-нодой стоит фронт), фронт
различает тоннель от клиентов по SOURCE-IP, на ПОРТУ 443 (без нестандартного порта наружу):
- **setup-front.sh: `ORIGIN_IPS` + `RELAY_PORT` (деф. 10443).** Для каждого origin-IP
  добавляется source-DNAT `-s <origin> --dport 443 → <exit>:RELAY_PORT` (Vision, в обход
  nginx), ПЕРЕД общим `--dport 443 → <exit>:443` (iptables PREROUTING = first-match: трафик
  origin уходит на релей, весь остальной :443 — на nginx ноды как обычно). MASQUERADE
  `-d <exit>` уже покрывает обратку (dst = exit в обоих правилах). Пусто ORIGIN_IPS → без
  релея (прежнее поведение). setup-front.sh теперь ПЕРСИСТИТ конфиг фронта в
  `/etc/appaz/front.conf` (root:600) — чтобы агент re-применил релей, зная TARGET/хоппинг/порты.
- **node-agent глагол `set-front-relay {origins:[],relay_port?,dry_run?}` (НА ФРОНТЕ).** Читает
  `front.conf`, re-применяет setup-front.sh с НОВЫМ списком origin. Пустой origins → релей снят
  (база форвардинга фронта остаётся; это НЕ REMOVE). Так мастер правит релей обхода одной
  командой по SSH (origin добавился/сменился → мастер пушит новый список). Глагол в whitelist
  (node-agent + `core/node_ssh`). Офлайн-тесты — `test-setup-front.sh` (релей/персист/ordering),
  `test-set-front-relay.sh` (verb→setup-front.sh, фейки ufw/ip).
- ⚠️ **Остаток до сквозного origin→front→exit (не сделано):** на ФРОНТ поставить backend-ключ
  (чтобы мастер ходил к агенту фронта) + бэкенд `push_front_relay` (собрать origin-IP из БД →
  SSH set-front-relay) + repoint origin-аутбаунда `to-exit-<id>` на IP фронта:443 (serverName
  остаётся exit). Exit-сторона (ufw :10443 фронту) — уже есть (`allow-front`).

## 2026-11 — `allow-front` готовит ноду ЗА ФРОНТОМ: + ufw-релей :10443 и SSH-порт
Расширен node-agent глагол **`allow-front`** (теперь `{ip, remove?, relay_port?, ssh_port?}`):
помимо ignoreip fail2ban он делает ufw-шаги для ноды, встающей за фронт.
- **ufw-релей обхода (`:relay_port`, деф. 10443).** EXIT-нода с Vision-релеем (`:10443` реально
  СЛУШАЕТ) → `ufw allow from <front> to :10443`. Зачем: тоннель origin→front→exit:relay идёт в
  обход nginx, но фронт под MASQUERADE шлёт его с ОДНОГО (своего) IP, а `enable-exit-relay`
  открывал :10443 ТОЛЬКО origin-IP → без этого правила тоннель через фронт дропался. Порт не
  слушает (обычная нода/origin) → релей НЕ открываем (идемпотентно, безвредно).
- **ufw SSH-порт (`ssh_port`).** `ufw allow from <front> to :ssh_port` — мастер→front→нода по
  SSH продолжит работать, даже если доступ к SSH на ноде позже сузят до фикс-источника. Сейчас
  SSH ноды открыт всем (`deploy.sh` ufw `limit $SSH_PORT/tcp`, ключ без `from=`) → правило-страховка.
- fail2ban и ufw теперь НЕЗАВИСИМЫ: нет fail2ban → только ufw-шаги, и наоборот. Бэкенд
  `push_front_allow` прокидывает `ssh_port = servers.ssh_port|NODE_SSH_PORT`; статус (fail2ban/
  relay/ssh) собирает чистая `front.front_prep_summary`. Тесты — `deploy/tests/test-allow-front.sh`
  (релей opened/no-relay/fail, SSH opened/removed, fail2ban-absent), `siha-billing/tests/test_front.py`.
- ⚠️ Реализована ТОЛЬКО exit-сторона (нода открывает порты фронту). Остаток до сквозного
  origin→front→exit: фронт форвардит релей-порт на exit + origin-аутбаунд `to-exit-<id>` на IP
  фронта (отдельная задача, после выбора схемы порт vs source-DNAT).

## 2026-11 — Фронт: авто-whitelist в fail2ban ноды + ограничение SSH-проброса мастером
Две автоматизации, чтобы фронт не отстрелил себе ногу:
- **fail2ban whitelist (авто).** Под MASQUERADE нода видит ВЕСЬ трафик фронта (и атаки ботов)
  с ОДНОГО IP — fail2ban забанил бы его и отрезал ВСЕХ клиентов. Новый node-agent глагол
  **`allow-front <b64{ip,remove?}>`** добавляет/убирает IP фронта в `ignoreip` fail2ban ноды
  (правит `jail.local [DEFAULT]`, идемпотентно, сохраняя чужие записи; reload + unban; нет
  fail2ban → skip). Бэкенд `node_orchestrator.push_front_allow` зовётся из «Прикрепить фронт»
  (add) и «Открепить» (remove) — best-effort, не роняет привязку, пишет статус в msg. Глагол
  в whitelist (node-agent + `core/node_ssh`). Офлайн-тест — `deploy/tests/test-allow-front.sh`.
- **SSH-проброс только мастеру (опц.).** `setup-front.sh` env **`MASTER_IP`**: задан → проброс
  2222 открыт ТОЛЬКО этому IP (`ufw allow from <master> to any port 2222`), боты не долетают до
  SSH ноды; пусто → открыт всем (как было, fail2ban-whitelist прикрывает). `init-server.sh`
  (bootstrap фронта) спрашивает IP мастера (Enter = пропустить). Тест — `test-setup-front.sh`
  (кейс 8). `deploy.sh` НЕ трогался.

## 2026-11 — ФРОНТ в том же bootstrap ноды (один путь, без отдельного скрипта)
Чтобы не плодить отдельный скрипт/scp и не путаться: `init-server.sh` (pre-flight внутри
bootstrap по токену) сразу после имени/цвета консоли спрашивает «Это ФРОНТ перед нодой?».
Да → спрашивает IP ноды (TARGET) + hop-диапазон, проходит общий pre-flight (apt/SSH по
желанию) и в конце вместо `deploy.sh` запускает `setup-front.sh` (DRY_RUN=0) и выходит —
фронту полная нода (xray/панель/серт) не нужна, он L4-форвардер. Нет → обычная нода как
прежде. Теперь один `curl … bootstrap.sh | bash` (кнопка «Опубликовать» раздаёт тарбол с
обоими скриптами) поднимает И ноду, И фронт. `run_front`/`is_ipv4_simple` в `init-server.sh`;
`exit` вместо `exec deploy.sh` ведёт себя так же (parent tmux → hold-session.sh). `deploy.sh`
НЕ трогался (SHA256 без изменений). Standalone `setup-front.sh` на уже-поднятом сервере
остался (для привязки фронта к существующей ноде). Тест — прежний `test-setup-front.sh`.

## 2026-11 — Multi-IP finalize С МАСТЕРА: `list-ips`/`set-ingress-ip`/`set-egress-ip`
Раньше multi-IP пост-настройка (вход = `bind-nginx-ip.sh`, выход = `set-egress-ip.sh`) шла
ТОЛЬКО интерактивно НА НОДЕ. Теперь её можно запускать с мастера по SSH («купил IP → назначил
вход/выход из админки»). Скрипты `bind-nginx-ip.sh`/`set-egress-ip.sh` получили НЕИНТЕРАКТИВНЫЙ
режим: env `HTTP_IP`/`EGRESS` задаёт IP явно (пропускает меню, валидирует что IP есть на ноде и
свободен/на нужном интерфейсе), `APPAZ_NONINTERACTIVE=1` запрещает вопросы (вместо ask →
варнинг/отказ), `DRY_RUN=1` — только план. Интерактив как было (fallback). Новые глаголы
node-agent: `list-ips` (read-only — ips/taken/free/nginx_ip/egress, авто-детект «что доступно
под вход/выход»), `set-ingress-ip <b64{ip,dry_run}>` (→ bind-nginx-ip.sh), `set-egress-ip
<b64{ip,dry_run}>` (→ set-egress-ip.sh). nginx -t / ipify + авто-откат живут В СКРИПТАХ (мастер
их не дублирует). Заодно `is_ipv4` node-agent ужесточён (октеты ≤255, как в setup-front.sh).
Бэкенд: `node_orchestrator.list_node_ips`/`set_node_ingress_ip`/`set_node_egress_ip` + чистая
`valid_ipv4` (тест=бой) + эндпоинты `/api/server/{id}/{list-ips,set-ingress-ip,set-egress-ip}`
+ секция «Multi-IP: вход/выход» в карточке ноды (кнопка «Показать IP ноды» → селекты + применить).
Глаголы в whitelist (node-agent + `core/node_ssh`). Офлайн-тест — `deploy/tests/test-node-ips.sh`
(фейковые ip/nginx + фейк-sibling-скрипты). `deploy.sh` НЕ трогался (SHA256 без изменений).
Раскатка нового node-agent — `publish.sh` + `update-agent-all.sh`. Нужен `NODE_SSH_ENABLED`.

## 2026-11 — `setup-front.sh`: сменный входной IP перед нодой (анти-блок, Фаза A)
Блокнули входной IP ноды → раньше терялась вся нода (панель, клиенты, серт). Новый
скрипт `deploy/setup-front.sh` поднимает **ФРОНТ** — дешёвый сменный сервер (желательно в том
же ДЦ) с чистым L4-пробросом на реальную ноду: `TCP 443/80`, `UDP 443`, `UDP <HOP_RANGE>`
(хоппинг Hysteria, тот же порт) и `TCP <SSH_FWD_PORT>→нода:1922` (мастер→нода по SSH через фронт),
+ `MASQUERADE` на ноду (нода видит один входной IP). TLS НЕ терминируется — серт/SNI/REALITY-ключи
остаются нодины (от IP не зависят), поэтому фронт — чистый расходник: заблокировали — меняешь фронт,
нода цела. Правила пишутся в `*nat`-блок `/etc/ufw/before.rules` с маркером `siha-front` (как
`fix-hysteria-hopping.sh`) — идемпотентно (повтор не дублирует), `REMOVE=1` снимает. `DRY_RUN=1`
по умолчанию (только план); бэкап before.rules + откат при провале `ufw reload`. Скрипт
САМОДОСТАТОЧЕН (ноя-2026): сам ставит зависимости (ufw/python3/iproute2), САМ детектит порт
своего sshd (sshd -T → ss → порт ТЕКУЩЕЙ SSH-сессии из `SSH_CONNECTION` → фолбэк 22 — анти-локаут,
`FRONT_SSH_PORT` теперь опционален) и САМ включает ufw (`ufw --force enable`, default deny), если
тот не активен (`FRONT_UFW_ENABLE=0` отключает). Так один запуск «делает всё», без ручного apt/
ufw. Собственный sshd фронта в allow — управление не теряется; остальное default deny.
Офлайн-тест — `deploy/tests/test-setup-front.sh` (фейковые ufw/sysctl/ip, временный before.rules:
apply→6 правил в *nat / идемпотентность / REMOVE не трогает чужой *nat / dry-run / валидация TARGET).
`deploy.sh` НЕ трогался (SHA256 без изменений). Фаза B (кнопка «Прикрепить фронт» в карточке ноды +
мастер-SSH direct-then-front) — отдельно.

## 2026-11 — set-panel-proxy: порт панели из nginx, а не из БД 3x-ui (фикс postgres-нод)
`set-panel-proxy` читал локальный порт панели ТОЛЬКО из БД 3x-ui (`webPort`) через `xui_db_init`.
На **postgres-нодах** (у которых рядом лежит легаси `/etc/x-ui/x-ui.db`) детект типа БД
промахивался → `xui_db_init` падал → `БД 3x-ui недоступна (порт панели)` на ВСЕХ нодах, фича не
раскатывалась. Фикс: порт берётся из nginx `$NGX_SITE` — `proxy_pass https://127.0.0.1:<port>`,
который прописала `isolate_panel_behind_nginx` (панель = HTTPS; xray-каналы http/unix-сокеты →
совпадение однозначно). Приоритет: `APPAZ_PANEL_PORT` (override) → nginx → БД (мягкий фолбэк) →
2083. psql/sqlite3 больше не обязательны. Тест — `deploy/tests/test-set-panel-proxy.sh` (кейс 8:
порт из nginx, http-декой игнорён). `deploy.sh` не трогался (SHA256 без изменений). Раскатка —
`publish.sh` + `update-agent-all.sh` (или кнопка «Обновить агент»).

## 2026-11 — node-agent: глагол `set-panel-proxy` (panel-over-443)
Мастер (биллинг, в РФ) ходит к панели 3x-ui ноды на ОТДЕЛЬНЫЙ порт (`server.port`, не 443)
по публичному интернету — на дальних нодах (US/FI) этот порт фильтруется/теряет пакеты →
периодический `ConnectTimeout` при сборке подписки (журнал биллинга `fmt: json`). 443 у ноды
работает надёжно (по нему идёт VPN). SSH-туннель не годится: ключ бэкенда с `no-port-forwarding`
(харденинг). Решение — **panel-over-443**: глагол `set-panel-proxy <b64json {proxy_path,
allow_ip?,dry_run,remove}>` добавляет в server-блок appaz (443) `location /<proxy_path>/`,
проксирующий на ЛОКАЛЬНУЮ панель `127.0.0.1:<webPort>` (авто-детект порта из БД 3x-ui, как
`isolate_panel_behind_nginx`). Мастер ходит к панели через `https://host:443/<proxy_path>/
<base_path>/...`. `proxy_path` — длинный секрет (16-128 симв.), опц. `allow_ip` → `allow; deny
all;` (пускаем только мастер). Сниппет + идемпотентный include (как `set-sub-proxy`), `nginx -t`
+ ОТКАТ; dry_run/remove. Глагол в whitelist (node-agent + `core/node_ssh`). Бэкенд: per-server
`servers.panel_proxy_path` + `PANEL_PROXY_ENABLED` (деф. off) → `xray_api._base_url` honors.
Офлайн-тест — `deploy/tests/test-set-panel-proxy.sh` (ENV `APPAZ_PANEL_PROXY_SNIP`,
`APPAZ_NGINX_SITE`, `APPAZ_PANEL_PORT`). Раскатать на ноды — `publish.sh` + `update-agent-all.sh`.
`deploy.sh` НЕ трогался (SHA256 без изменений).

## 2026-11 — SSH: `harden-ssh` переводит существующие ноды на постоянный sshd (анти-ECONNREFUSED)
Боевой кейс: замена ноды + relink на мелком origin (#5) падал на финальном `restart-xui`
с `ConnectionRefusedError [Errno 111]`. Корень: Ubuntu 24.04 по умолчанию на **socket-
активации** (`ssh.socket`) — под нагрузкой рестарта xray socket на миг не слушает → новый
connect получает RST = ECONNREFUSED, что рвёт SSH-оркестрацию бэкенда. Постоянный sshd
(`ssh.service`) держит слушатель всегда (SYN в backlog → медленный accept, не отказ).
`init-server.sh` новые ноды и так переводит на постоянный (`disable ssh.socket; restart ssh`),
но глагол `harden-ssh` (кнопка «SSH: закрыть пароль» для УЖЕ поднятых нод) этого не делал.
Фикс: общий `ssh_prefer_persistent_sshd` в `lib/ssh-harden.sh` (идемпотентно: не на socket-
активации → no-op; текущая SSH-сессия переживает restart sshd), зовётся в `harden-ssh` после
reload; `audit-ssh` теперь репортит `ssh_socket_active` (видно из админки без SSH на ноду),
`harden-ssh` — `persistent_sshd: switched/skip`. Бэкенд — подушка: окно ретраев SSH 4→6
(`NODE_SSH_RETRIES`, ~30с) пережидает кратковременные блипы. Тесты — `deploy/tests/
test-ssh-harden.sh` (+4: socket_active true/false, prefer_persistent switch/no-op). Раскатка
на существующие ноды — `publish.sh` + `update-agent-all.sh`, затем Админка → «SSH: закрыть
пароль». Правка не трогает `deploy.sh` (sha256 без изменений).

## 2026-11 — SSH: `sshd -t/-T` не падают на свежей ноде (`/run/sshd`)
Боевой кейс («очень часто вылетает»): на pre-flight-шаге `init-server.sh` проверка
`sshd -t` падала `Missing privilege separation directory: /run/sshd` → «конфиг
невалиден — НЕ перезапускаю ssh» (хотя конфиг валиден). Причина: `/run` — tmpfs,
privilege-separation каталог `/run/sshd` создаёт юнит ssh при СТАРТЕ, а на свежей
ноде (sshd в этой загрузке ещё не стартовал) его нет → `sshd -t`/`sshd -T` ложно
падают. Фикс: новый хелпер `ssh_ensure_runtime_dir` в `lib/ssh-harden.sh`
(`mkdir -p /run/sshd`, идемпотентно, путь переопределяем `SSH_HARDEN_RUNTIME_DIR`
для теста) зовётся перед каждым `sshd -t`/`sshd -T`: внутри `ssh_effective_pwauth`
(покрывает node-agent `audit-ssh`/`harden-ssh`), явно в `init-server.sh` перед
`sshd -t`, и в обоих verbs node-agent. Офлайн-тест — `deploy/tests/test-ssh-harden.sh`
(+2 проверки: создание каталога + идемпотентность). Правка не трогает `deploy.sh`
(sha256 без изменений).

## 2026-11 — nginx: форма заявок (`api.appaz.xyz`) больше не валит деплой ноды
Боевой инцидент: деплой новой ноды (`socket.appaz.xyz`) падал на `nginx -t`
(`deploy.sh` line 490) с `host not found in upstream "api.appaz.xyz"`. Причина:
в `nginx/appaz.conf` location `/api/apply/access` (декор-прокси формы заявок на
Cloudflare Worker) имел **литеральный** `proxy_pass https://api.appaz.xyz/access;`
— nginx резолвит такой хост НА СТАРТЕ, и при отсутствующей/моргнувшей DNS-записи
(или не заданном `CONTACT_HOST`) `nginx -t` падает и `set -e`-деплой обрывается
ЦЕЛИКОМ, включая VPN-каналы. Фикс: резолв В РАНТАЙМЕ — `resolver 1.1.1.1 8.8.8.8`
+ `set $apply_upstream "api.appaz.xyz";` + `proxy_pass https://$apply_upstream/access;`.
Теперь недоступный worker → 502 ТОЛЬКО на этом эндпоинте, нода поднимается.
Совместимо с `CONTACT_HOST`-подменой в `deploy.sh` (sed меняет только значение,
не имя переменной). Только `appaz.conf` — `deploy.sh.sha256` не меняется.

## 2026-10 — `origin-del-exit`: чистка недействительных связей origin↔exit (Task A)
`link_origin` идемпотентен — пропускает уже-размеченные exit'ы (маркер `| #<id>`), поэтому
сам НЕ чинит три кейса, когда связь на origin стала неверной: (1) exit удалён из БД,
(2) exit выключен, (3) **сменился домен/IP exit'а** (тот же server_id, но перезаписали данные
ноды → адрес `to-exit-<id>` на origin устарел; «Связать» его пропускает → клиент ходит на
старый IP). Новый глагол **`origin-del-exit <b64{exit_id}> [--no-restart]`** (обратка
`origin-add-exit`): удаляет from-cdn инбаунд (`DELETE … remark LIKE '%| #<id>'`, суффикс-матч
`#5`≠`#50`) + outbound `to-exit-<id>` и его routing-правило из xray-шаблона (jq-анти-коллизия
`to-exit-5`≠`to-exit-50`); nginx-локейшн `/exit-<id>` НЕ трогаем (детерминирован, переиспользуется
при пере-связке). `dump-config` теперь отдаёт **`to_exit_addrs`** `{exit_id: address}` для детекта
смены домена. Бэкенд: `node_orchestrator.classify_stale_exits` (чистая, gone/disabled/repoint/keep)
+ `clean_origin_exits(dry_run,relink)` → `POST /api/origin/{id}/clean-exits` → кнопка «Убрать
недействительные связи» (модалка провижна origin). `relink` (деф.) пере-связывает активные (для
смены домена обязателен); `dry_run` (деф.) — только план. Офлайн-тест — `deploy/tests/test-origin-del-exit.sh`.
Глагол в whitelist (node-agent + `core/node_ssh.WHITELIST_VERBS`).

## 2026-10 — `deploy.sh`: standalone xray больше НЕ ставится по умолчанию (opt-in, Task B)
На bridge-ноде `BRIDGE_STANDALONE` поднимал отдельный standalone-xray РЯДОМ с xray внутри
3x-ui — это давало конфликт ДВУХ xray (борьба за порты/сокеты). Теперь `deploy.sh` ставит
standalone ТОЛЬКО когда 3x-ui НЕ ставится (`INSTALL_XUI=0`) И пользователь явно согласился
(`ask_yn`, дефолт N). При установке 3x-ui standalone не ставится совсем (его роль выполняет
xray 3x-ui). sha256 (`deploy.sh.sha256`) пересчитан. Help-текст обновлён.

## 2026-10 — SSH: реально отключить вход по паролю (sshd FIRST-WINS + проверка `sshd -T`)
Боевой баг: `init-server.sh::harden_ssh` писал `/etc/ssh/sshd_config.d/99-custom.conf` с
`PasswordAuthentication no`, но на Ubuntu-облаках рядом лежит `50-cloud-init.conf` с
`PasswordAuthentication yes`. sshd читает `sshd_config.d/*.conf` по АЛФАВИТУ (50 → потом 99)
и для каждого ключа берёт **ПЕРВОЕ** значение (`man sshd_config`: "the first obtained value
will be used"). Итог: `50` (yes) **побеждал** `99` (no) → агент «отключил пароль», а по факту
вход по паролю оставался ОТКРЫТ (подтверждено на HostVDS-Finland: `sshd -T` показывал
`passwordauthentication no` только после ручного удаления `50-cloud-init.conf`).

Фикс (принцип «проверяй эффект, а не верь файлу»):
- Новая общая либа **`deploy/lib/ssh-harden.sh`**: `ssh_neutralize_pwauth` комментит
  конкурирующий `PasswordAuthentication yes` во ВСЕХ файлах кроме нашего `99-custom.conf`
  (бэкап + маркер, идемпотентно), `ssh_cloudinit_pwauth_off` ставит cloud-init
  `ssh_pwauth: false` (чтобы не вернул `yes` после ребута), `ssh_effective_pwauth` читает
  ЭФФЕКТИВНОЕ значение из `sshd -T`. Пути переопределяемы env (офлайн-тест).
- `init-server.sh::harden_ssh`: после записи 99 и проверки ключа (анти-локаут) нейтрализует
  конкурентов + cloud-init off; финальный статус берёт из `sshd -T`, а не из файла — если
  пароль НЕ отключился, кричит (а не ложный «успех»).
- `node-agent.sh`: глаголы **`audit-ssh`** (read-only: `sshd -T` + конкуренты) и
  **`harden-ssh`** (починить уже поднятые ноды идемпотентно; анти-локаут: нет ключа → не
  отключаем; `sshd -t` + reload + сверка `sshd -T`). В whitelist node-agent и
  `core/node_ssh.WHITELIST_VERBS` → раскатка на существующие ноды через `update-agent-all.sh`.
- Офлайн-тест `deploy/tests/test-ssh-harden.sh` (фейковое дерево /etc/ssh, 12 проверок).

## 2026-10 — `set-edge-site`: мульти-IP нода — edge-блок слушает КОНКРЕТНЫЙ HTTP-IP
Боевой баг: на мульти-IP ноде (P2G-Netherlands-1, 2.27.201.137) edge-домен `sihavpn.site`
отдавал клиенту НЕ свой серт (`curl … --resolve …:2.27.201.137 → SSL: no alternative
certificate subject name`), хотя серт `/etc/ssl/edge/<domain>/cert.crt` и конфиг были верные.
Причина — `bind-nginx-ip.sh` на мульти-IP ноде заменяет `listen 0.0.0.0:443` базового nginx
на `listen <HTTP-IP>:443` (нужно, иначе xray не поднимет REALITY/Hysteria на своих `<IP>:443`).
Тогда ОБЩИЙ `listen 443 ssl;` edge-блока попадает в другой слушающий сокет, и для коннекта на
`<HTTP-IP>:443` nginx берёт server-блоки именно того сокета → SNI edge-домена обслуживает
маскировочный `default_server` (чужой серт). Одно-IP ноды не задеты (там маскировка на wildcard).

Фикс в `set-edge-site`: перед записью конфа `edge_detect_listen_ips` читает `nginx -T` и
собирает все `listen <IPv4>:443`; если такие есть (мульти-IP), чистая `edge_rewrite_listen`
переписывает `listen 443 ssl;` → `listen <IP>:443 ssl;` на КАЖДЫЙ такой IP (IPv6 `[::]`
не трогаем). Тогда `server_name <домен>` выигрывает у `default_server` на этом сокете. Нет
спец-IP (wildcard) → конф не меняется (поведение прежнее). Применяется ДО сравнения с диском →
идемпотентно. Бэкенд (`build_edge_server_block`) не меняется — решение чисто нод-локальное
(нода знает свою привязку nginx). Офлайн-тест `deploy/tests/test-set-edge-site.sh` (+кейсы 7/8,
ENV `APPAZ_EDGE_LISTEN_IPS` для инъекции). Раскатать — `publish.sh` + `update-agent-all.sh`.
deploy.sh НЕ менялся (SHA256 прежний).

## 2026-10 — Bug #4: голый one-liner авто-подтягивает backend-ключ (нода сразу под SSH мастера)
Нода, поднятая ГОЛЫМ one-liner'ом (`curl … bootstrap.sh | bash`, без `node-cmd.sh`), не
получала `BACKEND_NODE_PUBKEY` → `install-backend-key.sh` не вызывался → мастер не мог по SSH
(`PermissionDenied for root`). Теперь: `publish.sh` публикует ПУБЛИЧНЫЙ `backend_node_key.pub`
в каталог раздачи (из `/root/backend_node_key.pub` или `BACKEND_NODE_PUBKEY_FILE`), а
`bootstrap-node.sh.template`, если `BACKEND_NODE_PUBKEY` пуст, тянет его с мастера
(`$BASE_URL/backend_node_key.pub`) и экспортирует → `deploy.sh` ставит ключ. Ключ публичный →
по HTTPS безопасно (forced-command+no-pty бесполезны без приватного ключа из credstore).
`node-cmd.sh`-путь не затронут (там pubkey уже в команде). Мастер без ключа → `publish.sh`
варнит, нода поднимается без backend-SSH. `deploy.sh` НЕ менялся (его SHA256 прежний).

Плюс `publish.sh` понимает `PUBLISH_PUBKEY=1|0` (деф. 1): 0 — НЕ класть pubkey в раздачу
(+ убрать если был) = осознанно «ручная» нода без backend-SSH. Это пер-токен тумблер из
админки биллинга (2.2, вкладка «Токены нод»): кнопка «Опубликовать» зовёт этот publish.sh.

## 2026-10 — node-agent `set-edge-site` — отдельный nginx server-блок edge-домена + серт
Глагол `set-edge-site <b64json {domain,conf,cert,key,dry_run,remove}>` (эпик разделения
доменов/IP): раскатывает edge-домен на ноду ОТДЕЛЬНЫМ server-блоком
`/etc/nginx/conf.d/edge-<domain>.conf` (`server_name <domain>` → матчится по SNI ПЕРЕД
маскировочным `default_server`, маскировка НЕ трогается) + ПЕР-ДОМЕННЫЙ серт
`/etc/ssl/edge/<domain>/{cert.crt,private.key}` (НЕ трогает собственный серт ноды в
`/etc/ssl/private`). nginx -t + ОТКАТ, dry_run/remove, идемпотентно. Бэкенд: `core/node_ssh`
whitelist + `node_orchestrator.push_edge_site` + кнопки в карточке домена (dry-run деф.).
Серт раздаётся с мастера (выпуск на мастере + раздача). Офлайн-тест
`deploy/tests/test-set-edge-site.sh` (6 кейсов). ENV для теста: `APPAZ_EDGE_CONF_DIR`,
`APPAZ_EDGE_CERT_DIR`. Раскатать на ноды — `publish.sh` + `update-agent-all.sh`. deploy.sh
НЕ менялся (SHA256 прежний).

## 2026-10 — origin: node-agent `set-sub-proxy` — location `/<SUB_PATH>/` → мастер (подписка через CDN)
Глагол node-agent `set-sub-proxy <b64json {sub_path,master,dry_run,remove}>`: пишет сниппет
`/etc/nginx/snippets/siha-sub-proxy.conf` + идемпотентный include в server-блок appaz (как
`make-lifeline`), `nginx -t` + ОТКАТ при провале; `dry_run` — только показать, `remove` —
снять (откат). Бэкенд: `core/node_ssh` whitelist + `node_orchestrator.push_sub_proxy` + кнопка
в карточке origin. Офлайн-тест `deploy/tests/test-set-sub-proxy.sh`. Шаблон location —
`nginx/appaz-sub-proxy.conf.example`. Смысл: CDN фронтит origin→master; блокируют CDN →
A-запись домена на мастер напрямую. Рунбук — `docs/runbooks/sub-cdn-host.md`.

## 2026-10 — bridge: standalone-xray НЕ создаётся при установке 3x-ui
Требовало пересчёта `deploy/deploy.sh.sha256`. По требованию владельца:
если на `ROLE=bridge`-ноде ставится 3x-ui (`INSTALL_XUI=1`), `deploy.sh`
**больше НЕ поднимает standalone-xray** (`/usr/local/etc/xray/config.json`,
сервис `xray`) — чтобы не плодить второй xray-процесс рядом с панельным.
- Флаг `BRIDGE_STANDALONE` = `0` при 3x-ui, иначе `1`.
- Параметры exit-ноды (`EXIT_HOST/UUID/TRANSPORT/SNI/PORT/REALITY_*/FP/WS_PATH`,
  `BRIDGE_CLIENT_UUID`) спрашиваются и ШАГ 4b (standalone xray) выполняется
  **только при `BRIDGE_STANDALONE=1`**. `BRIDGE_PATH`/`BRIDGE_PORT` спрашиваются
  всегда (их знает nginx-локейшн `/<path>` → `127.0.0.1:<port>`).
- С 3x-ui итог-summary печатает панельную инструкцию: завести from-cdn инбаунд
  в панели на `127.0.0.1:${BRIDGE_PORT}` (xhttp packet-up, path `${BRIDGE_PATH}`,
  xPadding dc/X-Cache/tokenish/queryInHeader) + outbound на exit, **или** через
  backend «link origin». `--help` и строка «Роль ноды» в резюме обновлены.
- Без 3x-ui (`INSTALL_XUI=0`) поведение прежнее: полный standalone-туннель.

## 2026-10 — реле TG через мастер (bridge в РФ без доступа к api.telegram.org)
Чтобы bridge-нода (CDN-origin в РФ, нет прямого доступа к `api.telegram.org`)
могла слать логин/пароль и статус в TG владельца — она шлёт на **мастер**, а
мастер форвардит в Telegram своим прокси. Работает многократно, пока жив
deploy-токен; удалил токен на мастере — реле отключается. `deploy.sh` **не
менялся** (sha256 прежний) — реле несут `notify.sh` + bootstrap-шаблон.
1. **`lib/notify.sh`:** `_tg_send` сначала пробует реле (`_tg_send_relay` →
   `POST $NOTIFY_RELAY_URL` с `token`/`bot_token`/`chat_id`/`text`; успех = HTTP
   2xx от мастера), при неудаче (403 revoke / мастер недоступен) — фолбэк на
   прямой путь или `NOTIFY_PROXY` (как раньше). `tg_save_config` пишет
   `NOTIFY_RELAY_URL`/`NOTIFY_RELAY_TOKEN` в `/etc/appaz/notify.env`.
2. **`master/bootstrap-node.sh.template`:** из зашитого `@BASE_URL@`
   (`https://host/appaz-deploy/<TOKEN>`) выводит `NOTIFY_RELAY_URL`
   (`https://host/api/node-notify`) и `NOTIFY_RELAY_TOKEN` (`<TOKEN>`), **экспортит**
   до tmux → наследуют `init-server.sh`/`deploy.sh`/`notify.sh`. Git-путь
   (`deploy/bootstrap.sh`, без мастера) реле не получает — там нет `BASE_URL`.
3. **Мастер-сторона (билинг, siha-billing):** `POST /api/node-notify` (гейт
   `APPAZ_NOTIFY_RELAY_ENABLED`, деф. OFF; авторизация = существование директории
   раздачи токена; рейт-лимит/час; форвард через `PROXY_URL`). **Revoke:**
   `rm -rf <PUBLISH_DIR>` (та же директория, что раздаёт bootstrap) — убивает и
   bootstrap, и реле. После правок — `publish.sh` заново на мастере.

## 2026-10 — deploy.sh/bootstrap: видимые секреты, выбор транспорта bridge, hold tmux, прокси для TG
Правки установщика (требовали пересчёта `deploy/deploy.sh.sha256`):
1. **`ask_secret` — ВИДИМЫЙ ввод** (было `read -s`): при вставке CF-токена/пароля/бот-токена
   видно, что именно вставилось. Компромисс: значение остаётся в истории экрана.
2. **`ROLE=bridge` — выбор транспорта тоннеля мост→exit по цифрам** (`EXIT_TRANSPORT`):
   `1) VLESS TCP REALITY` (деф., exit без nginx; нужен `EXIT_REALITY_PBK`/`SID`/`EXIT_FP`),
   `2) VLESS TCP TLS` (сырой TLS), `3) VLESS WS TLS` (через nginx exit'а, legacy). Раньше
   был только WS. Порт exit'а — `EXIT_PORT` (reality/tcptls деф. 8443, ws деф. 443).
   Outbound-стрим и flow (Reality → `xtls-rprx-vision`) строятся по выбору; `xray -test`
   валидирует. Summary/лог/`--help` обновлены.
3. **tmux не закрывается по завершении/ошибке** — новый `deploy/hold-session.sh` держит
   сессию до команды `close` (оба bootstrap'а: git-путь и `master/bootstrap-node.sh.template`
   запускают `init-server.sh; hold-session.sh`). Вывод (логин/пароль/ошибки) не теряется.
4. **Telegram-уведомления через прокси** — `NOTIFY_PROXY` в `lib/notify.sh` (`curl --proxy`)
   + вопрос в wizard'е + запись в `/etc/appaz/notify.env`. Нужен, если у ноды нет прямого
   доступа к api.telegram.org (слать через прокси, напр. на мастере). Пусто → напрямую.

## 2026-09 — node-agent `sync-from-cdn`: синк from-cdn инбаундов по CDN-шаблону (Фаза 2)
Новый глагол `sync-from-cdn <base64({node_stream,dry_run})>` в `node-agent.sh` (+ whitelist
`core/node_ssh.WHITELIST_VERBS`). Перезаписывает `stream_settings` **ВСЕХ** from-cdn инбаундов
ноды (фильтр как у `dump-config`: `vless` + `xhttp` + маркер `| #<id>`) нода-частью
(`node_stream`) CDN-шаблона (`siha-billing/core/cdn_templates.json`), СОХРАНЯЯ уникальный
`xhttpSettings.path` каждого инбаунда (единственное уникальное ВНУТРИ stream_settings;
port/listen/remark/tag — отдельные колонки, синк их не трогает). Один проход + jq-подстановка
path + `UPDATE inbounds SET stream_settings` + **ОДИН** `restart x-ui` на всё изменение
(не N морганий). `dry_run=true` — только считает `{scanned,updated,skipped}`, ничего не пишет
и не рестартит. Пустой path → пропуск (не клобберим); уже совпадающий инбаунд (сравнение
`jq -Sc`) → не меняем (идемпотентно); Vision-релей/WS/api-инбаунды не задеты (нет xhttp+маркера).
**Зачем:** ТСПУ меняет механизм packet-up часто, а нода-инбаунд и клиент-outbound обязаны
совпадать — раньше правили инбаунды по одному руками. Теперь механизм = ОДНА запись шаблона
(`client_stream`↔`node_stream`), кнопка «Синхронизировать инбаунды ноды» в карточке origin
приводит все инбаунды к ней. Бэкенд-цепочка: `POST /admin/api/origin/{id}/sync-inbounds` →
`node_orchestrator.sync_origin_inbounds` → SSH. Инвариант подстановки path — чистая
`node_orchestrator.node_stream_for_path` (тест=бой). Правка в `node-agent.sh` (НЕ `deploy.sh`
→ sha256 не трогаем); раскатка — `publish.sh` + `update-agent-all.sh`. Offline-тест —
`deploy/tests/test-sync-from-cdn.sh` (фейковые sqlite3/systemctl, реальной БД/SSH не нужно).

## 2026-09 — `/exit-N` nginx-локейшн: антикэш + маркер X-Siha-Secret-Key
`node-agent.sh` (глагол `origin-add-exit`) генерит per-exit локейшн с
**«железобетонным» антикэшем** (`Cache-Control: no-store,no-cache,…` + `Pragma` +
`Expires: 0`, `always`) — часть CDN иначе не отключает кэш dynamic-ответов, а
кэшированный ответ ломает packet-up-тоннель. Плюс `proxy_set_header
X-Siha-Secret-Key "1"` — маркер для инбаунда from-cdn с
`trustedXForwardedFor:["X-Siha-Secret-Key"]` (xray доверяет `X-Forwarded-For`
только при этом заголовке → реальный IP клиента в логах; снаружи не подделать —
xray на unix-сокете, доступен лишь через nginx). Правка в `node-agent.sh` (НЕ
`deploy.sh` → sha256 не трогаем); раскатка — `publish.sh` + `update-agent-all.sh`.
**Касается только НОВЫХ exit'ов** (существующие локейшны идемпотентно
пропускаются grep-гардом — правь вручную или пере-провижн). `trustedXForwardedFor`
на самом инбаунде пока ставится вручную (авто-инжект — отдельная задача).

## 2026-09 — make-lifeline: провижн через API КЛИЕНТ-СУЩНОСТЕЙ (`clients/*`), не легаси delClient
**Корень боевого «email already in use: lifeline» на nl#4 — найден по логам (не догадка).**
Диагностика `[lldiag]` показала: un-smear звал легаси `/panel/api/inbounds/{id}/delClient/{uuid}`
и получал **HTTP 404** на каждом инбаунде (2..6) → снимал 0 → `clients/add` на lifeline-инбаунд
падал дублем. Причина: **эта панель — кастомный форк с API КЛИЕНТ-СУЩНОСТЕЙ**
(`/panel/api/clients/add|get|del|attach|detach`); клиент = самостоятельная сущность по email,
привязанная к N инбаундам. Легаси per-inbound `delClient` тут не существует (404), а `clients/add`
(другое семейство) — работает. Я смешал семейства.

**Фикс (`panel/xray_api.add_bridge_client`, полностью переписан на клиент-сущности):**
источник правды — `_v32_get` (`clients/get`), НЕ `clientStats`/`settings` (панель их синтезирует
→ врут). Сущность ровно на целевом инбаунде → «exists»; привязана НЕ туда (размазана ручным
Save / прошлыми версиями) → снести целиком `_v32_delete` (`clients/del`, со ВСЕХ инбаундов) +
создать начисто `_bridge_clients_add`; нет → создать; страховка на гонку (`_looks_like_dup_email`)
→ `clients/del`+повтор. Заодно чинит **«клиента не видно на панели» (Amsterdam)**: старая
идемпотентность по `clientStats` врала «exists», хотя сущности не было → `clients/add` не звался.
`_purge_email_from_others`(delClient) + `_has_uuid_in_inbound` — **удалены**.
**Догон (Amsterdam, inverse-кейс):** сущности нет (`clients/get`='record not found'), но в БД
остался orphan `client_traffics`+`settings` по email → `clients/add` падал «record not found».
Фикс: перед add ВСЕГДА зовём `clients/del` по email (best-effort — чистит сущность И/ИЛИ
остаточные строки), а belt-retry расширен на «record not found» (`_looks_like_missing_record`),
не только на дубль. nl#4 (смазанная сущность на [2,3,4,5,6]) — уже зелёный по логам. Тесты —
`siha-billing/tests/test_bridge_client.py` (entity: absent/exactly-on-target/smeared/target+extra/
dup-retry/non-dup-no-retry/forced-flow + `_looks_like_dup_email`). Деплой — только бэкенд
(`git pull` + рестарт siha-сервисов); node-agent не менялся.

## 2026-09 — make-lifeline UN-SMEAR: снятие с чужих инбаундов через 3x-ui API (не сырой SQL)
**(СУПЕРСЕДЕД записью выше: `delClient` тут 404 — un-smear переехал на `clients/del`.)**
Продолжение фикса ниже. Симптом (нода nl): `make-lifeline` падал «email already in use»,
хотя node-agent рапортовал «с-чужих-снято=5». Корень: наш lifeline «размазывался» на обычные
инбаунды (ручной Save в панели — чекбоксы инбаундов проставлены по умолчанию), а прежний
сырой SQL-UPDATE больших `settings` на **postgres** НЕ обновлял in-memory-вью 3x-ui →
`addClient` (проверяет дубль email по ВСЕМ инбаундам) снова видел дубль. **Фикс: un-smear
делает БЭКЕНД через 3x-ui API `delClient`** (`_purge_email_from_others` в
`panel/xray_api.add_bridge_client`, ПЕРЕД проверкой реестра; матч только по нашему email/uuid
→ device/Hysteria не трогает, bridge-vision/чистый lifeline → no-op). API-путь авторитетен:
панель сама переписывает `settings`+`client_traffics` и перечитывает конфиг. Сырой
`db_purge_lifeline_from_others` (node-agent) **УБРАН** — вместе с его bash-тестами и полем
`purged_others`/«с-чужих-снято» в отчёте verb'а. `db_drop_orphan_clients` (settings-only орфан
НА lifeline-инбаунде; settings маленький → SQL надёжен) — ОСТАЁТСЯ. Тесты —
`siha-billing/tests/test_xray_purge.py` (un-smear на моках API) + `deploy/tests/test-xui-db.sh`
(template-seed + orphan-drop). Деплой: бэкенд `git pull` +
`systemctl restart sihaweb sihabot sihaadmin sihaworker@{1,2}`; node-agent — `publish.sh` +
кнопка «Обновить агент».

## 2026-09 — make-lifeline: seed xray-шаблона + клиент через API (финал после граблей)
После раскатки lifeline на 5 нод — два реальных фикса `make-lifeline`:
1. **«не нашёл xray-шаблон (Xray Configs)» на exit-нодах.** `xrayTemplateConfig` в
   `settings` есть только на origin (кастомит `deploy.sh ROLE=bridge`); на ванильных
   exit-нодах строки нет (3x-ui держит дефолт компилированным). Новый
   `db_ensure_template_key` (`deploy/lib/xui-db.sh`) засидивает её из живого
   `/usr/local/x-ui/bin/config.json` (сохраняя outbounds/routing/policy/dns/api, вырезая
   клиентские инбаунды), затем добавляет lifeline outbounds/routing. Тест —
   `deploy/tests/test-xui-db.sh`.
2. **Клиент lifeline — через 3x-ui API, а не сырым SQL.** node-agent создаёт
   lifeline-инбаунд с `clients=[]`; общий `LIFELINE_UUID` вешает БЭКЕНД через
   `panel/xray_api.add_bridge_client` (ровно как bridge-клиента make_exit) — API пишет
   клиента И в `settings.clients`, И в реестр `client_traffics`. Идемпотентность ПО
   РЕЕСТРУ (`_has_email_in_registry` → «exists»). **make-lifeline само-чинится** уборками
   (матчат только НАШ uuid/email → device/Hysteria не трогают, на чистой ноде no-op):
   `db_purge_lifeline_from_others` снимал наш lifeline с ЧУЖИХ инбаундов (settings +
   `client_traffics`) — иначе `addClient` падает «email already in use» (3x-ui проверяет
   дубль email по ВСЕМ инбаундам; lifeline «размазывался» ручным Save); `db_drop_orphan_clients`
   — с lifeline-инбаунда снимает клиента в settings без реестра (`delClient` его не снимает).
   **(ОБНОВЛЕНО, см. запись выше от 2026-09 «UN-SMEAR»: `db_purge_lifeline_from_others` УБРАН —
   un-smear теперь делает бэкенд через 3x-ui API; `db_drop_orphan_clients` остался.)** Тесты —
   registry-хелперы в `siha-billing/tests/test_eligible_inbounds.py`, orphan в
   `deploy/tests/test-xui-db.sh`, un-smear в `siha-billing/tests/test_xray_purge.py`.

   **⚠️ Грабли (задокументировано, чтобы не повторить):**
   - Клиента пробовали писать сырым SQL из node-agent (`db_upsert_inbound_client` →
     `settings.clients`). Панель ведёт клиента в `client_traffics`; SQL реестр не
     создавал → клиент виден в инбаунде, но НЕ во вкладке «Клиенты» и не удаляется.
     Досоздание реестра вторым SQL (`db_ensure_client_traffics`) падало на части нод
     (схема/constraint client_traffics). Всё это **откатано** в пользу API — как
     оркестратор и работал изначально.
   - Пробовали чистить «битых» клиентов с пустым `id` (панель ругается «inbound N:
     empty client ID» при ручном Save). ОКАЗАЛОСЬ: у **Hysteria2-клиентов `id`/
     `password` ПУСТЫ ШТАТНО** — это ЖИВЫЕ юзеры (на боевом inbound-3 ~30 клиентов).
     Удаление «по пустому id» снесло бы их — **откатано**. Ошибка «empty client ID» —
     квирк UI 3x-ui на Hysteria-инбаунде при ручном Save, НЕ коррупция; удалением
     клиентов не «чинится».
   - Node-agent-хелперы `db_upsert_inbound_client`/`db_ensure_client_traffics` удалены
     (клиента добавляет бэкенд-API). Из уборщиков в node-agent остался только
     `db_drop_orphan_clients` (снять settings-only орфана с lifeline-инбаунда);
     `db_purge_lifeline_from_others` позже тоже убран — un-smear чужих инбаундов переехал в
     бэкенд через 3x-ui API (см. запись выше «UN-SMEAR»).

## 2026-09 — Кнопка «Обновить агент» в админке (глагол node-agent `update-agent`)
Обновление node-agent на всех нодах ИЗ АДМИНКИ одной кнопкой (вкладка Серверы),
единый источник нод — таблица `servers` (SSH-порт в карточке, не отдельный
`nodes.list`). node-agent-глагол `update-agent <base_url>` запускает КОПИЮ
`update-agent.sh` из /tmp (чтобы обновление не подменило скрипт под собой); бэкенд
дёргает его на всех нодах параллельно по forced-command (`node_orchestrator.
update_all_agents`, `POST /admin/api/nodes/update-agents`). `NODE_DEPLOY_BASE_URL`
(business_settings) — URL раздачи мастера. Перед нажатием на мастере переупакуй
тарбол (`publish.sh`). `update-agent-all.sh` (ниже) остаётся как CLI-альтернатива и
для первичного бутстрапа глагола на ноды.

## 2026-09 — Массовое обновление node-agent одной командой (`update-agent-all.sh`)
`deploy/master/update-agent-all.sh` — обновляет node-agent (deploy/) на ВСЕХ нодах
ОДНОЙ командой с мастера, вместо ручного `update-agent.sh` на каждой. Читает список
нод из `/etc/appaz/nodes.list` (`<host|ip|ssh-alias> [ssh_port]` по строке) и по
личному root-SSH мастера гоняет штатный `update-agent.sh` на каждой (тот качает
свежий тарбол и подменяет deploy/). Ошибка на одной ноде не рвёт остальные, в конце
сводка; `ONLY=host1,host2` — точечный прогон. `BASE_URL` берётся из
`/etc/appaz/node-deploy-secrets.env`. Порядок: `publish.sh` (переупаковать тарбол)
→ `update-agent-all.sh` (разослать). Пример списка — `deploy/master/nodes.list.example`
(реальный `/etc/appaz/nodes.list` в git НЕ коммитим).

## 2026-09 — lifeline (пулы v2): TG-only канал для paused/expired
Новый глагол node-agent `make-lifeline` (по образцу `origin-add-exit`, но под
lifeline): ВЫДЕЛЕННЫЙ VLESS+WS инбаунд на unix-сокете (`/run/xray/lifeline.sock`,
`security=none`, TLS терминирует nginx) + серверный **whitelist-routing**
(Telegram + платёжки + домен сайта → `direct`, ВСЁ остальное → `block`, scoped по
`inboundTag` — НЕ задевает другие инбаунды ноды) + nginx WS-локейшн `path → сокет`
(snippet `siha-lifeline-locations.conf` + `include` перед `location / {`, как
ROLE=bridge). Идемпотентно (повторный прогон обновляет whitelist без дублей);
`nginx -t` + откат при провале. Общий `LIFELINE_UUID` вешает бэкенд через 3x-ui API
(`clients/add`). Реальная защита от абуза остановленной подписки — именно этот
серверный `block` (клиентский TG-only routing — лишь UX). Бэкенд:
`node_orchestrator.make_lifeline`, кнопка «Сделать lifeline» в карточке сервера, за
флагом `SUB_LIFELINE_ENABLED`. **После правки node-agent — републиш агента на ноды**
(`deploy/update-agent.sh` / `publish.sh` на мастере).

## 2026-09 — M4: SSH-оркестрация нод (эпик, в работе)
Авто-провижн нод (мульти-exit): бэкенд управляет нодами по SSH там, где 3x-ui
API не может (NAT/сокеты/создание инбаундов). Слои: node-agent (нода) →
`core/node_ssh` → `stores/node_orchestrator` → кнопки в админке. Топология: exit
держит Vision `:10443` с DNAT от всех origin-IP (общий UUID); origin «веерит» на
N exit'ов (N инбаундов с remark `<имя> | #<exit_id>` — join-ключ для `/sub`;
распределение уже в `bypass.parse_conn_marker`/`bypass_render_plan`).
- **Батч-рестарт x-ui в link_origin (одно моргание вместо N).** Раньше
  `origin-add-exit` рестартил x-ui на origin НА КАЖДЫЙ exit → N рестартов = N морганий
  у клиентов моста. Теперь: `origin-add-exit --no-restart` откладывает рестарт (возвращает
  `restart_pending`), `link_origin_plan` добавляет ОДИН финальный глагол `restart-xui` на
  origin. N exit'ов → 1 рестарт. (`node-agent.sh` + `core/node_ssh.WHITELIST_VERBS` +
  `stores/node_orchestrator.link_origin_plan`.)
- **`deploy.sh` сам ставит backend-ключ (авто-энроллмент ноды).** Если передан env
  `BACKEND_NODE_PUBKEY` (это ИМЕННО нод-ограниченный forced-command ключ бэкенда, НЕ личный
  ключ входа на мастер) — `deploy.sh` в конце зовёт `install-backend-key.sh`, и бэкенд сразу
  ходит на ноду по SSH. `master/node-cmd.sh` инжектит pubkey в команду ноды (сидит из
  `/root/backend_node_key.pub` или `node-deploy-secrets.env`). Backend-хелпер
  `siha-billing/scripts/setup_node_ssh_key.sh` заводит/обновляет ключ в credstore
  (`NODE_SSH_KEY`) и раскладывает pubkey (для переезда — «минимум телодвижений»).
  ⚠ Правка `deploy.sh` → пересчитан `deploy/deploy.sh.sha256`.
- **Фикс (боевой #2/#3): `create-inbound` — инбаунд виден панели (`lib/xui-db.sh`).**
  Симптом: `create-inbound` «создан/уже есть», но `add_bridge_client` «:10443 не найден
  на панели». Диагностика на ноде: инбаунд был в правильной БД (postgres), но с
  `user_id=1`, тогда как админ панели — `user_id=2`; форк 3x-ui скоупит `inbounds/list`
  по юзеру → строка скрыта. Фикс: `db_insert_inbound` берёт `user_id` у существующих
  инбаундов (не хардкод 1) и **само-ремонтит** уже созданный инбаунд с чужим владельцем
  (`UPDATE user_id`, rc=3 → `create-inbound` рестартит x-ui). Плюс страховка: `xui_dbtype`
  при пустом `XUI_DB_TYPE` детектит бэкенд по факту (не слепой sqlite). `create-inbound`
  эмитит `db=<backend>`. Тест `deploy/tests/test-xui-db.sh`.
- **M1 (сделано):** `deploy/node-agent.sh` — **forced-command** обёртка: ключ
  бэкенда на ноде привязан к ней (least privilege, `no-pty`/`no-*-forwarding`),
  whitelist глаголов (`ping`/`status`/`fw-status`/`migrate-sockets`/
  `relay-add|del-origin`/`create-inbound`/`origin-add-exit`), JSON-ответ,
  audit-лог, `flock`; внутри зовёт готовые `migrate-unix-sockets.sh`/
  `enable-exit-relay.sh`. `deploy/install-backend-key.sh` — идемпотентная
  установка forced-command ключа на ноду (от root, дедуп по материалу ключа).
  Проверено локально (`bash -n` + шим: exit-коды, валидация IP/флагов, дедуп).
- **M2 (сделано):** `siha-billing/core/node_ssh.py` — asyncssh-клиент к обёртке
  (ключ из credstore `NODE_SSH_KEY`, порт `NODE_SSH_PORT`=1922, пер-нодовый lock,
  фича-флаг `NODE_SSH_ENABLED`=off по умолчанию); чистые `build_command`/
  `parse_result` (whitelist глаголов, защита от инъекции).
- **M3 (сделано):** глагол `create-inbound` в `node-agent.sh` — идемпотентный
  (по порту) INSERT инбаунда в БД 3x-ui через новый общий хелпер
  `deploy/lib/xui-db.sh` (детект sqlite|postgres + `db_exec`/`db_cols`; колонки
  пересекаются с реальной схемой — устойчиво к версии форка), `restart x-ui` +
  сверка, SQL-эскейп `'`→`''`. Спека Vision-инбаунда (VLESS+TCP+TLS+xtls-rprx-
  vision, `:10443`, общий UUID, cert `/etc/ssl/private/{cert.crt,private.key}`)
  строится в `siha-billing/stores/node_orchestrator._vision_inbound_spec` (тест=
  бой). Оркестратор `make_exit(server_id)` = `migrate-sockets` → `relay-add-origin`
  на каждый **автодетект-IP** origin-нод (через `status`) → `create-inbound`.
  Флаги `NODE_BRIDGE_UUID` (credstore), `NODE_VISION_PORT`=10443. Проверено:
  `bash -n` + sqlite-шим (INSERT/идемпотентность/эскейп), `ruff`/`pytest`.
- **M4 (сделано):** глагол `origin-add-exit` в `node-agent.sh` — на origin для
  КОНКРЕТНОГО exit, всё идемпотентно + ОДИН restart x-ui / reload nginx:
  (1) from-cdn инбаунд в БД 3x-ui с remark **«<имя> | #<exit_id>»** (join-ключ /sub,
  `bypass.parse_conn_marker`); (2) Vision-outbound `to-exit-<id>` + routing-правило
  `from-cdn-<id>→to-exit-<id>` в xray-шаблоне (Настройки → Xray Configs; авто-детект
  ключа settings — `xrayTemplateConfig` или строка с outbounds+routing); (3) nginx-
  локейшн `path→127.0.0.1:port` (клон проверенного bridge-локейшна из
  `siha-bridge-locations.conf`, `nginx -t` + откат). Общие DB-хелперы вынесены в
  `deploy/lib/xui-db.sh` (`db_insert_inbound`, `db_get/set_setting`,
  `db_find_template_key`); `create-inbound` переведён на них. Бэкенд-оркестратор
  `stores/node_orchestrator.link_origin(origin_id)` строит план (relay-add-origin
  на каждом exit + origin-add-exit на origin) — чистые спека-билдеры покрыты
  тестами (remark ↔ `parse_conn_marker`). Флаг `NODE_ORIGIN_INBOUND_BASE_PORT`=8010.
  Проверено: `bash -n` + sqlite-шим (инбаунд+шаблон+nginx, идемпотентность),
  `ruff`/`pytest`. **Боевую раскатку на 3 нодах делает человек (M6).**
- **M4-rework (сделано):** боевой прогон вскрыл, что генераторы давали НЕ формат
  форка 3x-ui юзера. Перешли на **клонирование живого конфига**: новый read-only
  глагол `dump-config` в `node-agent.sh` (отдаёт эталоны — from-cdn инбаунд с
  маркером, Vision-инбаунд, to-exit outbound из шаблона; клиенты стрипаются;
  `db_row_json` в `lib/xui-db.sh`), а оркестратор клонирует их по-exit
  (`clone_from_cdn_inbound`/`clone_vision_inbound`/`clone_to_exit_outbound`),
  переопределяя только идентити (remark/домен/port/socket/path/tag) — форк-поля
  (плоский outbound, firefox, `testseed`/`finalmask`, xhttp-padding) переносятся
  дословно. Нет эталона → фолбэк-генераторы (тоже в формате форка). **from-cdn
  инбаунд теперь на unix-сокете** (`/run/xray/from-cdn-<id>.sock,0666`) → nginx-
  локейшн `origin-add-exit` проксирует на сокет `proxy_pass http://unix:…:;` (не
  `127.0.0.1:port`). Порт from-cdn = `base_port + exit_id` (детерминированно,
  идемпотентно при смене состава exits); уже размеченные exit'ы (маркер `| #<id>`)
  `link_origin` пропускает (не дублирует ручной провижн). `link_origin` гонит
  `migrate-sockets` на origin первым шагом (гарантирует `/run/xray` +
  RuntimeDirectory drop-in). Проверено: `bash -n`, jq-проверка dump-config
  (стрип клиентов + извлечение to_exit), `ruff`/`pytest` (клон-контракты на
  эталон-фикстуре из реального #4).
- **Раскатка/боевой прогон (сделано):** `deploy/update-agent.sh` — лёгкое
  обновление агента на УЖЕ поднятых нодах: re-fetch тарбола с мастера + распаковка
  ТОЛЬКО `deploy/` (node-agent.sh + lib), sha256-проверка, без полного ре-деплоя;
  node-agent.sh не демон → рестарт не нужен. Рунбук `docs/11-node-ssh-orchestration-
  deploy.md` — боевой прогон с путями прода (раздача `/opt/vpn_billing/appaz-deploy`
  → publish; ноды — `update-agent.sh` или one-liner, git на ноде не нужен; биллинг
  `/opt/vpn_billing/backend` → git pull + restart sihaadmin → Dry-run/live в админке).
- **Фикс dump-config (боевой прогон):** на postgres-origin `from_cdn` возвращался
  `null`, хотя from-cdn инбаунд есть — `db_row_json` сортировал по `ORDER BY enable`
  и выбирал фиксированный список колонок, а у форка юзера части колонок нет →
  подзапрос падал целиком. Теперь dump-config берёт только существующие колонки
  (`db_select_cols` в `lib/xui-db.sh`, тот же приём что в `db_insert_inbound`) и
  сортирует по `port` (гарантированно есть). `bash -n` + юнит-тест `db_select_cols`.
  Ещё: у юзера колонка `settings` — **jsonb** (`stream_settings` — text), поэтому
  (1) стрип клиентов на ноде УБРАН (хрупкий jq по jsonb-объекту ломался на сборке jq
  ноды; билинг и так владеет device-UUID, клон ставит `clients=[]` — стрип не нужен),
  (2) vision-запрос матчит `CAST(settings AS TEXT) LIKE` (портируемо; голый LIKE по
  jsonb на postgres падает). Бэкенд `_as_obj` нормализует settings-строку/объект сам.
- **Гард готовности exit + REALITY-фикс (боевой прогон):** `flow=xtls-rprx-vision`
  используется И в REALITY, поэтому vision-запрос `dump-config` брал REALITY-инбаунд
  как «Vision» → make-exit клонировал не то. Фикс: `AND CAST(stream_settings AS TEXT)
  NOT LIKE '%reality%'` — матчится только Vision-TLS релей. Плюс: `link_origin` теперь
  дампит каждый exit и связывает ТОЛЬКО ноды с Vision-инбаундом
  (`partition_ready_exits` → `skipped_no_vision`; без Vision нода не готова —
  сначала make-exit). `dump-config` отдаёт `remarks` (link_origin пропускает уже
  размеченные exit'ы). Тесты `partition_ready_exits`, `bash -n`, ruff/pytest.
- **Фикс `unparseable` в live make-exit/link-origin (боевой прогон):** живой
  `migrate-sockets`/`relay-add-origin` падал с `unparseable` (dry-run не
  затрагивал — шаги на ноду не уходят). Причина: `migrate-unix-sockets.sh` и
  `enable-exit-relay.sh` печатают ЦВЕТНОЙ вывод (`\033[..m`); их tail попадал в
  поле `"tail"` JSON-ответа, а `json_esc` экранировал только `\` и `"` — сырой
  байт ESC (0x1b), как и любой C0-контрол, внутри JSON-строки невалиден →
  `core/node_ssh.parse_result` (json.loads) отвечал `unparseable`. Фикс:
  `json_esc` в `node-agent.sh` теперь снимает ANSI-CSI (`sed`) и заменяет
  управляющие байты `0x00-0x1f,0x7f` на пробел (`tr`, по байтам → UTF-8/кириллица
  цела) ПЕРЕД экранированием — единая точка для всех строковых полей эмита.
  Проверено: `bash -n` + функц. тест (цветной+control-char вход → валидный JSON,
  `json.loads` парсит).
- **Боевой make-exit — 3 фикса (backend, sep-2026):** (1) **⚠️ мостовой Vision-релей
  `from-origin-vision` (:10443) больше НЕ отдаётся клиентам в `/sub`** —
  `panel/xray_api._is_bridge_vision_inbound` (vless+tcp+tls) исключён из
  `_eligible_inbounds` (раньше клиент аттачился к мостовому inbound'у и получал
  мусорную ссылку); (2) bridge-клиента вешаем через 3x-ui API `clients/add`
  (`add_bridge_client`, flow=vision, limitIp=0), инбаунд создаём с `clients=[]` — так
  клиент попадает в реестр панели, а не только в `settings`; (3) `make_exit_plan`
  больше НЕ гонит `migrate-sockets` на exit-ноде (Vision-DNAT сокеты не нужны — убран
  лишний disruptive рестарт xray). Всё в `siha-billing/` (node-agent НЕ менялся).
- **Боевой make-exit round 2 (sep-2026):** (0) исключение мостового релея из
  клиентских подписок теперь **по ИМЕНИ** (маркер в remark, `NODE_BRIDGE_INBOUND_MARKERS`
  дефолт `from-origin-vision,origin-exit`), а НЕ по vless+tcp+tls — чтобы будущий
  клиентский vless+tcp+tls без маркера не спрятать (просьба юзера;
  `panel/xray_api._is_bridge_relay_inbound`); (1) фикс ~10-мин «висения» make_exit —
  `_find_vision_template` теперь параллельно чанками + `timeout=15` + ранний выход;
  (2) гард от параллельных прогонов на одну ноду (`_inflight_provision` — корень бага
  «порт 10443 уже есть» после ручного удаления при наложении прогонов); (3) **node:
  `enable-exit-relay.sh` схлопывает ДУБЛИ живых DNAT-правил** валидного origin
  (копились за прогоны, `ufw reload` не схлопывал) — нужен республиш тарбола.
- **M5 (сделано):** кнопки в админке. Бэкенд —
  `POST /admin/api/server/{id}/provision/{verb}` (`api/admin/servers.py`), verb ∈
  `make-exit`|`link-origin`|`migrate-sockets`|`status`; body `{dry_run}` (для
  make-exit/link-origin), audit-лог, живые операции только при `NODE_SSH_ENABLED`.
  Фронт — кнопка «три точки» на карточке сервера + модалка `provision-modal`
  (контекст по `is_origin`: exit → «Сделать exit»/«Перевести на сокеты», origin →
  «Связать с exit’ами»; + «Статус»), чекбокс Dry-run, вывод результата/лога.
  Проверено: `ruff` чисто, `node --check` фронта, импорт роута. **Реальный клик по
  боевой ноде — за флагом, делает человек (M6).**

## 2026-09 — фаервол-харденинг флота (ufw)
Прошлись по всем нодам: `default deny incoming` + наружу только нужное
(80/443 + собственные каналы VPN + SSH 1922), лишнее срезали. Полная модель,
порядок и грабли — `docs/10-firewall-hardening.md`. Ключевое:
- KEEP по ролям (bridge = только 80/443; exit = +443/udp/Reality/хоппинг;
  Vision-exit = +10443 from origin; 3proxy 8888 — только whitelist-IP).
- Закрыты наружу: панель `2083` (билинг ходит по 443-пути), подписка `2096`,
  gRPC-бэкенд `2053`, iperf3 `5201`, Hysteria-4G `1443` где нет инбаунда.
- Панель, торчавшую наружу (Amsterdam), спрятали за nginx ДО закрытия 2083.
- **Грабля:** `apt install ufw` сносит `iptables-persistent` → NAT-REDIRECT
  хоппинга надо держать в `ufw before.rules`, иначе reboot их теряет (Riga).

## 2026-09 — unix-сокеты (nginx↔xray) + fast-путь origin→exit (Vision/DNAT)

### Добавлено
- **`deploy/migrate-unix-sockets.sh`** — переводит локальные хопы `nginx→xray`
  (`127.0.0.1:{10000,10005,2053,10006}` + origin `from-cdn`) на unix-сокеты
  `/run/xray/*.sock`. Ставит `RuntimeDirectory=xray` (переживает reboot, `/run`
  = tmpfs) ДО смены `listen`; правит `listen` в БД 3x-ui — **SQLite ИЛИ
  PostgreSQL** (тип из `install-result.env`/`XUI_DB_TYPE`, доступ `sqlite3` или
  `sudo -u postgres psql -d xui`, как в `deploy.sh`) — и/или standalone
  `config.json`; **ОДИН** рестарт xray-core; **сверяет сокеты и авто-откатывает**
  `listen` на снятое «до» значение (SQL-запросом — работает и для postgres, где
  файла БД для `cp` нет), если не поднялись; затем перецеливает nginx
  (`unix:…sock`), `nginx -t` + откат из `.bak`. Идемпотентно, `--dry-run`,
  `--revert`, `--only=PORT` (пилот одного канала), `--sync-nginx` (довести nginx
  до текущего listen в БД без рестарта xray — спасение, если прогон оборвался
  посреди из-за обрыва SSH на рестарте; запускать через `nohup`). Панель 3x-ui
  за nginx (TCP-only Go-сервер) не трогает.
- **`deploy/enable-exit-relay.sh`** — на exit-ноде включает fast-путь: DNAT
  `-s <ORIGIN_IP> -d <EXIT_IP> --dport 443 → <EXIT_IP>:10443` в
  `/etc/ufw/before.rules` (каркас как `fix-hysteria-hopping.sh`: `.bak`, `ufw
  reload` + зачистка живых старых правил) + `ufw allow from <ORIGIN_IP> to any
  port 10443`. Origin-IP из root-only `/etc/appaz/fastpath-origins.conf`.
  Идемпотентно, `--dry-run`, `--disable`. **Универсально для 1-IP и N-IP** нод
  (DNAT ≡ отдельный IP по скорости, но без IP-бюджета).
- **`docs/09-unix-sockets-and-fastpath.md`** — рунбук: пилот сокетов + cutover
  Vision (Шаг A Vision-инбаунд в 3x-ui с готовым JSON, Шаг B DNAT/ufw, Шаг C
  origin-аутбаунд `to-exit-nl` WS→TCP+TLS+Vision) + откаты.

### Зачем
Тоннель origin→exit шёл по **WS** (nginx проксирует) — аплоад упирался в
HTTP/2-окно nginx. Vision требует сырого TLS и не может жить за nginx → DNAT по
source-IP отдаёт трафик origin напрямую в xray :10443 в обход nginx → полноценный
Vision. WS-путь (то, что генерит `deploy.sh ROLE=bridge`) остаётся как legacy/
фолбэк. `deploy.sh` в этой партии НЕ менялся (скрипты применяются руками на
существующих нодах; правки под новые ноды + пересчёт SHA256 — отдельным коммитом
после пилота). Мульти-exit / авто-провижн через 3x-ui API — **следующий этап (M4)**.

### Замечено на боевом cutover (2026-09-08)
Первый прод-cutover пары **VDSina-origin ↔ P2G-Netherlands** дал коварный сбой:
**TCP-тест аутбаунда PASS, а HTTP/«Реальная задержка» = `EOF`** (обход не шёл).
Причина — **панель 3x-ui не сохранила `flow` у клиента Vision-инбаунда**: origin слал
`xtls-rprx-vision`, exit ждал обычный VLESS без flow → после TLS стороны расходились →
`EOF`. DNAT/маршрут были исправны (счётчик правила `--dport 443 → :10443` рос). Фикс —
пере-сохранить Flow клиенту инбаунда. В рунбук `docs/09-…` добавлены: проверка `flow`
через БД (§Шаг A) и §«Troubleshooting: живой TCP, но данные не идут» (диагностика по
слоям: сначала счётчики DNAT — доходит ли до :10443, потом сверка `flow`/ALPN живых
конфигов).

### migrate-unix-sockets.sh: детект origin `from-cdn` в БД 3x-ui (2026-09-08)
Раньше DB-ветка перебирала только 4 exit-порта (`10000/10005/2053/10006`), а
`from-cdn` искала лишь в легаси-standalone-конфиге → на 3x-ui-origin (мост в БД,
порт напр. 8003) скрипт не находил кандидата. Добавлен хелпер `db_bridge_ports`
(инбаунд по `remark LIKE '%from-cdn%'`, порт не из карты SOCK → сокет `bridge`),
подключён в детект кандидатов и в `--sync-nginx`; `sockname` поднят выше. Мёртвый
standalone-мост (tag `from-yandex-cdn`, `xray.service` inactive) не затрагивается.
Проверено на sqlite-шиме (детект 8003→bridge + регрессия exit-порта + `--only` +
`--revert`).

## 2026-09 — deploy.sh: роль `bridge` (CDN-мост) + проверенный рецепт обхода

### Добавлено
- **`deploy/deploy.sh` — env `ROLE=exit|bridge`** (по умолчанию `exit` =
  прежнее поведение, ничего не меняется). `ROLE=bridge` поднимает **CDN-мост
  (origin)** по проверенному на `origin.siha.one` рецепту:
  - nginx: `map OPTIONS→POST` (`$bridge_method`) + буферы под padding
    (`large_client_header_buffers 8 128k`) + сервисный `/cdn-check` + xHTTP-
    локейшн `${BRIDGE_PATH}` → `127.0.0.1:${BRIDGE_PORT}` (snippet
    `siha-bridge-locations.conf`, `include` в server-блок `appaz`);
  - ufw: только **80/443** (+SSH, +панель если ставится) — без Hysteria/
    Reality/gRPC/хоппинга; 3proxy принудительно off; port-hopping не спрашивается;
  - **standalone xray** (`/usr/local/etc/xray/config.json`): inbound xHTTP
    `packet-up`+padding (`xPaddingObfsMode/Key=dc/Header=X-Cache/Method=tokenish/
    Placement=queryInHeader`) → outbound **VLESS+WS+TLS на СУЩЕСТВУЮЩИЙ WS-канал
    exit'а** (`EXIT_HOST`/`EXIT_WS_PATH`/`EXIT_UUID`) — выходной IP не прыгает;
  - заглушка по умолчанию `SITE=siha`.
  - Новые env: `EXIT_HOST`, `EXIT_UUID`, `EXIT_WS_PATH`, `EXIT_SNI`,
    `BRIDGE_PATH`, `BRIDGE_PORT`, `BRIDGE_CLIENT_UUID` (см. `--help`).
  - На exit-ноде инфра НЕ меняется — нужен лишь **bridge-UUID** в её WS-инбаунде.
  - SHA256 (`deploy/deploy.sh.sha256`) пересчитан.

## 2026-09 — вторая заглушка (Siha) + выбор сайта в deploy.sh + контакт-воркер

### Добавлено
- **`website/siha/index.html`** — отдельная заглушка под бренд **Siha**
  (здоровье/привычки, invite-only, двуязычная EN/RU, тёмная тема, honeypot).
  Нужна чтобы на siha.one-нодах не светился appaz cloud-gaming.
- **`website/siha/worker/`** — Cloudflare Email Worker для контакт-формы:
  `send_email`-биндинг (без внешних API) → письмо на верифицированный ящик;
  `wrangler.toml` + `README.md` (Email Routing support@siha.one, деплой, подключение).
- **`deploy/deploy.sh`** — env `SITE=<subdir>` выбирает лендинг
  `website/<SITE>/index.html` (напр. `SITE=siha`); дефолт (appaz) без изменений.
  SHA256 (`deploy/deploy.sh.sha256`) пересчитан.

## 2026-08 — bind-nginx-ip.sh: фикс жадного sed (ломал маскировку)

### Исправлено
- **`deploy/bind-nginx-ip.sh`** — `sed` перепривязки IP матчил **любую**
  строку `listen …443 ssl`, включая маскировочную `listen <HY-IP>:443 ssl;`
  (её ставит `mask-hysteria-ip.sh`). На multi-IP ноде с уже применённой
  маскировкой перепривязка переписывала и её на HTTP-IP → **два одинаковых
  `listen <HTTP-IP>:443`** → `nginx -t` падал («duplicate listen»), скрипт
  откатывался, nginx оставался на несуществующем старом IP → нода лежала.
  Теперь паттерн якорится на `default_server` — целит только в главную
  строку сайта; маскировочная (без `default_server`) и IPv6 (`[::]:443`)
  не трогаются. Проверено на кейсах multi-IP/свежая/идемпотентность.
  (Инцидент: ДЦ сменил HTTP-IP на P2G-Netherlands-1 — `144.31.14.159` →
  `2.27.201.137`; чинили руками, теперь скрипт делает это сам.)

## 2026-08 — README: runbook «При смене IP ноды»

### Добавлено
- **`README.md`** — подраздел «При смене IP ноды» в блоке multi-IP. Смена
  A-записи в DNS недостаточна: конкретные IP зашиты в nginx (`listen`),
  ufw (`DNAT`-хоппинг), маскировке Hysteria, egress-`src` и listen-IP
  инбаундов 3x-ui. Таблица «какой IP сменился → что чинить», порядок правки
  (`bind` до `mask`), проверка (`ss`, `ipify`). Повод: на P2G-Netherlands-1
  ДЦ переназначил HTTP-IP (`144.31.14.159` → `2.27.201.137`), nginx с
  `listen <старый-IP>:443` не стартовал и клал всю ноду.

## 2026-08 — вывод: xHTTP через nginx = только packet-up (upload медленный)

### Диагностика (P2G-Netherlands-1)
- Проверка на живой ноде показала: **`stream-up` на xHTTP-инбаунде за
  nginx не поднимается**. При `mode: stream-up` в `access.log` — множество
  коротких парных `GET/POST /api/sync/state/<uuid> HTTP/2 200` к разным
  session-UUID (это packet-up-паттерн), а не один длинный POST. nginx всё
  отдаёт `200`, `error.log` пуст, `client_body_timeout 36000s` из прошлой
  правки применён — фронт готов. Значит откатывается **клиентское ядро**
  (HAPP/Xray): у пользователя симптом «нет пинга» при включённом stream-up.
- Причина архитектурная: nginx ходит на upstream по HTTP/1.1, а
  stream-one/stream-up требует полного дуплекса H2 end-to-end (то же
  ограничение, что у gRPC — окно HTTP/2 × RTT). **Таймаутами не чинится.**
- Решение по модели «нода-расходник»: xHTTP держим на `auto` (=packet-up,
  отличный download, слабый upload — «download-канал» в корзинах HAPP);
  upload-тяжёлые сессии едут по WS (КАНАЛ 1/2) и REALITY/Hysteria (HAPP
  сам выберет по пингу). stream-up на ноде за nginx больше не гоняем.
  Зафиксировано в `CLAUDE.md`.
- Правка из прошлой записи (`client_body_timeout 36000s` +
  `proxy_socket_keepalive on`) остаётся — она корректна и нужна для WS/
  длинных upstream-потоков, просто одна её недостаточно, чтобы поднять
  честный stream-up через nginx.

## 2026-08 — nginx: xHTTP stream-up (upload не рубится)

### Изменено
- **`nginx/appaz.conf`** КАНАЛ 4 (xHTTP): добавлены `client_body_timeout
  36000s` + `proxy_socket_keepalive on`. Причина: в режиме `stream-up`
  upload идёт ОДНИМ длинным POST, а дефолтный `client_body_timeout 60s`
  рубил его при паузе (408) → `stream-up` «не работал», клиент откатывался
  на `auto`/`packet-up` (медленный upload ~4-5 Мбит, как gRPC). Теперь
  длинный upload-поток живёт → `stream-up` поднимается, исходящая растёт.

## 2026-08 — finalize-node.sh: пост-настройка ноды одной командой

### Добавлено
- **`deploy/finalize-node.sh`** — оркестратор: запускает по порядку
  `net-tune` → `bind-nginx-ip` → `fix-hysteria-hopping` →
  `mask-hysteria-ip` → `set-egress-ip`. Гоняется ОДИН раз после создания
  инбаундов в 3x-ui (с назначенными IP) — вместо пяти ручных запусков.
  Скрипты берёт рядом (on-disk клон) или с мастера (`BASE=<url-раздачи>`).
  Каждый шаг сам делает бэкап/проверку/откат.
  → Новая multi-IP нода: `deploy.sh` → создать инбаунды в панели →
  `finalize-node.sh`. Не «целый день», а минуты.

## 2026-08 — фикс порт-хоппинга Hysteria на multi-IP

### Добавлено
- **`deploy/fix-hysteria-hopping.sh`** — на multi-IP нодах штатное правило
  хоппинга `-j REDIRECT --to-ports 443` (из `deploy.sh`, в
  `/etc/ufw/before.rules`) промахивается: REDIRECT переписывает dst на
  **первичный** адрес интерфейса, а не на Hysteria-IP. Если Hysteria
  слушает не-primary IP (напр. `.196`), хоппинг-пакеты уходят на
  `primary:443/udp` (нет слушателя) → Hysteria молчит. Скрипт берёт
  Hysteria-IP из xray-конфига и заменяет REDIRECT на per-IP
  `DNAT --to-destination <HY_IP>:<port>` в `before.rules`, `ufw reload`.
  Бэкап + откат, идемпотентно. Для single-IP нод (listen 0.0.0.0) не
  трогает — там REDIRECT корректен.
  (Подтверждено на P2G-Netherlands-1 через conntrack: reply-tuple вёл на
  `.159` вместо `.196`; после DNAT сервер отвечает из `.196`.)
  ВАЖНО: `ufw reload` НЕ сбрасывает уже висящее в ядре старое REDIRECT —
  скрипт снимает его явно (`iptables -t nat -D`) после reload, иначе оно
  стоит первым в PREROUTING и перехватывает пакеты раньше DNAT.

## 2026-08 — mask-hysteria-ip.sh: маскировка Hysteria-IP

### Добавлено
- **`deploy/mask-hysteria-ip.sh`** — закрывает палево multi-IP: на
  Hysteria-IP `UDP:443` открыт, а `TCP:443` пуст (nginx только на HTTP-IP)
  → на скане «QUIC-only» = намёк на Hysteria. Скрипт добавляет
  `listen <HY-IP>:443 ssl` (та же заглушка) + `Alt-Svc: h3=":443"` →
  на скане Hysteria-IP = обычный HTTPS+HTTP/3 сайт. REALITY-IP маскируется
  сам (проксирует зонды на донор-SNI). Бэкап + nginx -t + reload/restart +
  curl-проверка. Single-IP (nginx на 0.0.0.0:443) — не трогает.

## 2026-08 — set-egress-ip.sh: единый выходной IP

### Добавлено
- **`deploy/set-egress-ip.sh`** — единый выходной IP для всех инбаундов
  (HAPP гоняет сессии через разные каналы одной ноды → сервисам нужен
  стабильный source). Ставит `src <IP1>` у маршрута по умолчанию: все
  исходящие соединения ноды (xray freedom всех каналов) уходят с IP1.
  Входящие REALITY/Hysteria (на своих IP) и SSH НЕ затрагиваются —
  **без SNAT** (тот переписал бы и ответы на входящие). Меню выбора IP,
  проверка реального выхода через ipify, персист (systemd-oneshot
  `appaz-egress.service`), откат при потере связи.

## 2026-08 — net-tune.sh: BBR + авто-MTU (тормоза/буферизация)

### Добавлено
- **`deploy/net-tune.sh`** — чинит буферизацию видео/подтормаживания:
  включает **BBR + fq** (`/etc/sysctl.d/99-appaz-bbr.conf`) и авто-
  определяет **path MTU**, понижая MTU интерфейса, если overlay датацентра
  съедает байты (реальный path MTU < 1500 → пакеты в 1500 с DF дропаются →
  крупные TCP-потоки встают). Персист MTU через systemd-oneshot
  `appaz-mtu.service`. Идемпотентно, с проверкой связности и откатом.
  (Найдено на P2G-Netherlands-1: path MTU ≈1428 + cubic вместо bbr;
  на рабочих нодах MTU 1500 + bbr — там MTU не трогается, только BBR.)

## 2026-08 — nginx server_name = реальный домен ноды

### Изменено
- **`deploy/deploy.sh`**: после копирования `appaz.conf` подставляет
  `server_name ${DOMAIN} _;` (вместо шаблонного `www.appaz.xyz …` из
  репо) — иначе в логах nginx болтается чужой домен. На TLS не влияет
  (один default_server + wildcard). Правит только строку с шаблонными
  *appaz.xyz-именами, `server_name _;` у :80-редиректа не трогает.
  SHA256 `deploy.sh` пересчитан.

## 2026-08 — диагностика нестабильности

### Добавлено
- **`deploy/node-stability.sh`** — read-only диагностика тормозов/буферизации:
  нагрузка/CPU, **conntrack usage** (переполнение на hopping-нодах = дропы),
  TCP-ретрансмиты и ошибки NIC, MTU/фрагментация, ping/loss + mtr до
  интернета, egress-скорость (нода→CDN), сетевые буферы. Гоняется на
  проблемной и рабочей ноде для сравнения — разводит «нода/датацентр» vs
  «путь РФ→нода (ТСПУ/маршрут)». Ничего не меняет.

## 2026-08 — диагностика ноды

### Добавлено
- **`deploy/node-doctor.sh`** — read-only health-check ноды: службы
  xray/nginx, IP и роли, слушающие порты, инбаунды + проверка что слушают,
  сверка путей nginx↔xray по каналам (WS/xHTTP/gRPC — частая причина
  «канал молчит»: serviceName/path не совпал), Hysteria/REALITY, ufw +
  port-hopping REDIRECT, срок сертификата, БД панели (тип, ключи settings,
  outbounds шаблона — попутно для egress). Ничего не меняет.

## 2026-08 — multi-IP: nginx на один IP (Фаза 2, шаг 1)

### Добавлено
- **`deploy/bind-nginx-ip.sh`** — привязывает nginx к ОДНОМУ свободному
  IP (`listen <HTTP-IP>:443`) вместо `0.0.0.0:443`. Причина: при multi-IP
  nginx на всех IP занимал `:443`, из-за чего xray не мог поднять
  REALITY/Hysteria-инбаунд на своём `<IP>:443` → **xray-core падал целиком**
  (exit 255, ложились ВСЕ инбаунды ноды). Скрипт вычисляет свободный IP
  (все IP минус занятые инбаундами), выбирает его (1 → авто; ≥2 → меню,
  Enter=случайный; 0 → просит освободить), проверяет A-запись домена,
  переписывает `listen`, `nginx -t` + reload + `systemctl restart x-ui`,
  бэкап и авто-откат. IPv6 (`[::]:443`) не трогает.
- Дальше по Фазе 2 (отдельными шагами): single-egress (один выходной IP,
  `sendThrough`+SNAT), per-IP ufw, изоляция публичных панели/подписки.

## 2026-08 — nginx: лимиты не мешают VPN + канал 4 (xHTTP)

### Изменено
- **`nginx/nginx.conf`**: `worker_connections` 768 → 8192 + добавлен
  `worker_rlimit_nofile 65535`. Дефолты Debian/Ubuntu (768 соединений,
  1024 fd) рубили число живых VPN-туннелей — каждый клиент держит несколько
  долгоживущих сокетов.
- **`nginx/appaz.conf`**: `limit_conn appaz_conn 100` убран с уровня
  `server` (наследовался во ВСЕ location, включая VPN-каналы — за CGNAT под
  одним IP сотни клиентов) и повешен точечно только на `location /`
  (заглушка). VPN-каналы (WS/xHTTP/gRPC) теперь без лимита соединений.

### Добавлено
- **КАНАЛ 4: VLESS + xHTTP** — `location ^~ /api/sync/state/` →
  `127.0.0.1:10006`, без rate-limit, `proxy_request_buffering off` +
  chunked (потоковый xHTTP).
- **`deploy/patch-nginx-node.sh`** — разовый идемпотентный патч для УЖЕ
  установленных нод: применяет три правки выше к
  `/etc/nginx/{nginx.conf,sites-available/appaz}` **без** перезатирания
  инъектированного блока панели 3x-ui; бэкап + авто-откат при `nginx -t`.
  (Новые ноды получают правки штатно через `deploy.sh`.)

## 2026-08 — переезд в монорепу vpn-billing

### Изменено
- **appaz-vpn стал подкаталогом монорепы `vpn-billing`** (`appaz-vpn/`);
  отдельный репозиторий `appaz-vpn` удаляется. Вся деплой-цепочка
  перенаведена на монорепу.
- **`deploy/bootstrap.sh`** клонирует монорепу через partial + sparse
  checkout — на ноду попадает только `appaz-vpn/` (без бэкенда биллинга).
  `deploy.sh` не менялся (сам вычисляет `REPO_ROOT`), его SHA256 валиден.
- Восстановлен `appaz-vpn/.gitignore` (корневой `.gitignore` монорепы не
  покрывает `*.key/*.pem/*.crt`, `secrets/`).

### Добавлено
- **Раздача со своего мастера** (`deploy/master/`): `publish.sh` пакует
  `appaz-vpn/` (~60 KB) и раздаёт нодам по HTTPS через nginx; нода
  ставится фиксированным one-liner'ом без git/PAT. См.
  `docs/08-master-serve.md`.
- **`deploy/master/node-cmd.sh`** — генератор команды установки ноды с
  кешем токенов на мастере (CF-токен по зонам, общие TG-креды), «исполь­зовать
  сохранённый / ввести новый». Секреты в root-only файле, не в git/раздаче.
- **`deploy/init-server.sh`** — pre-flight начальной настройки сервера перед
  `deploy.sh` (запускается из bootstrap в **tmux**, переживает обрыв SSH):
  имя сервера + цветной промпт, nano+UTF-8, `apt upgrade`, смена порта SSH +
  отключение пароля (preset/вручную, с проверкой наличия ключа и `sshd -t`).
  На "n" сразу отдаёт управление `deploy.sh`.
- **`CLAUDE.md`** компонента (конвенции для AI-агента).

### Исправлено
- **Подсказка SSL в `deploy.sh`**: советовала «4) Skip SSL», но nginx
  проксирует панель по `https://127.0.0.1` → нужен серт. Теперь советует
  «3) Custom SSL» с путями `/etc/ssl/private/{cert.crt,private.key}`
  (по старой подсказке панель ловила 502). Хеш `deploy.sh.sha256` пересчитан.
- **`node-bootstrap` guard**: `sed` в `publish.sh` затирал маркер `@BASE_URL@`
  и в самой проверке → нода ложно падала с «BASE_URL не подставлен». Проверка
  теперь смотрит на формат URL.

## 2026-06 — v2: Production-ready

### Добавлено
- **CF Worker для формы Apply**: форма заявок теперь не падает у клиентов в РФ. Прокси через nginx → `api.appaz.xyz` (CF) → CF Email Routing → почта
- **3proxy на 8888/tcp**: HTTP-релей для Telegram-бота с российского сервера. Двойная защита: whitelist по IP + Basic auth
- **Второй WS-канал** (`/ws-vpn-2` → 10005): бэкап для случаев когда первый отвалится
- **Hysteria2 backup** на 1443/udp: альтернатива основному 443/udp для мобильных юзеров
- **fail2ban для nginx**: 3 дополнительных jail (nginx-badbots, nginx-tlsjunk, nginx-authabuse)
- **sysctl-hardening**: SYN-cookies, rp_filter, ICMP-фильтры, увеличенные TCP-буферы
- **ufw rate-limit для SSH**: limit вместо allow для порта 22
- **limit_conn 100/IP** на nginx-сервер, **limit_req** на критичные локации
- **TLS 1.2 + 1.3** (раньше только 1.3)
- **nginx 1.30.2** из официального репо (раньше 1.18 из Ubuntu)
- **docs/**: пять документов (quickstart, architecture, troubleshooting, recovery, secrets)
- **deploy.sh**: интерактивный установщик с 7 опциональными шагами + неинтерактивный режим

### Убрано
- **VLESS Reality как основной канал**: оказался нестабилен против ТСПУ. Оставлен как бэкап на 4443
- **nginx-stream SNI-роутер**: избыточен для одного Reality-инбаунда, создавал петлю
- **notes/reality-setup.md**: устарел, заменён на актуальные docs/

### Изменено
- **Форма Apply**: action был `https://api.appaz.xyz/access`, стал `/api/apply/access` (через наш nginx)
- **Маскировка**: вместо JSON-страницы поднят полноценный лендинг appaz (1323 строки HTML)
- **PostgreSQL для 3x-ui**: раньше SQLite, теперь PostgreSQL

### Известные баги (см. docs/03-troubleshooting.md)
- 3x-ui v3.2.0 ломает Reality SNI markdown-обёрткой
- 3x-ui v3.x показывает устаревшие порты в редакторе клиента (БД корректна)
- 3proxy 0.9.6 deb требует glibc 2.38 — собираем из исходников

## 2026-05 — v1: Initial

- nginx + сайт-заглушка
- VLESS Reality на 443/tcp
- 3x-ui панель
- Базовая защита через ufw + fail2ban (только sshd)
