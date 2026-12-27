# SihaVPN — monorepo

Биллинг и личный кабинет VPN-сервиса SihaVPN. Bot в Telegram, веб-ЛК на
сайте, единая PostgreSQL/Redis инфраструктура.

## Структура репозитория

```
.
├── siha-billing/     — Python-бэкенд (FastAPI ЛК, aiogram-бот, admin-панель,
│                       arq-воркеры, миграции). Полный README внутри.
├── appaz-vpn/        — тулинг развёртывания VPN-нод (bash + nginx + 3proxy
│                       + 3x-ui). Не Python; свои README и CLAUDE.md внутри.
├── docs/             — общая документация проекта: runbook'и, разборы
│                       архитектурных решений, гайды по деплою.
├── ansible/          — деплой-роли (nginx, PostgreSQL, Redis, systemd
│                       юниты, observability). Общий инструмент для всей
│                       инфраструктуры, включая будущие микросервисы.
├── .github/          — CI (ruff + pytest). Каждый под-компонент получает
│                       свой workflow-job с `working-directory`.
├── CLAUDE.md         — контекст для AI-агента (правила проекта, конвенции).
├── HANDOFF.md        — полный контекст-снэпшот проекта.
└── README.md         — этот файл.
```

`siha-billing/` (биллинг) и `appaz-vpn/` (развёртывание VPN-нод) — две
половины одного продукта: биллинг продаёт доступ к тем самым нодам, что
поднимает `appaz-vpn`. Будущие компоненты (пока не написаны) будут
ложиться рядом: например `siha-analytics/` (Go), `siha-notifier/` (Go).

## С чего начать

- **Разработка Python-бэкенда:** смотри [`siha-billing/README.md`](./siha-billing/README.md).
- **Развёртывание VPN-нод:** смотри [`appaz-vpn/README.md`](./appaz-vpn/README.md).
  Установщик клонирует **эту** монорепу и через sparse-checkout берёт
  только `appaz-vpn/` (без Python-бэкенда); отдельного репо `appaz-vpn`
  больше нет. Конвенции — [`appaz-vpn/CLAUDE.md`](./appaz-vpn/CLAUDE.md).
- **Деплой:** смотри `docs/runbooks/` — актуальные операционные
  инструкции.
- **AI-агенту, впервые заходящему в репу:** прочитай `CLAUDE.md`
  (правила проекта) и `HANDOFF.md` (полный контекст-снэпшот).

## Актуальный статус

- **`main`** — прод-версия, задеплоена на VDSina-Moscow.
- Разработка идёт по фиче-веткам `claude/<short-name>`; пользователь мержит
  их в `main` сам.
- Идёт эпик «Глобальный рефакторинг тарифов/пулов/нод». В проде поверх
  Smart Routing v2 — блок **«Подписка v2»**: два формата подписки
  (`plain` | `json`, Xray full-config с observatory/балансировщиком),
  HWID-привязка устройства, телеметрия `/sub`, отдача гео-файлов,
  display_name / пулы↔серверы / домены-на-сервер. Детали — `HANDOFF.md`.

Продовый домен: <https://sihavpn.site>. Бот: `@SihaVPN_bot`.
