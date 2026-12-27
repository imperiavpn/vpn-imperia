# Лимит устройств (HWID) — v2RayTun

v2RayTun начиная с версии **2.3.5** поддерживает передачу заголовков запроса
для ограничения числа устройств на одну подписку. Формат этих заголовков
впервые введён в [Remnawave](https://remna.st/).

Заголовки запроса:

- `X-HWID`
- `X-Device-OS`
- `X-Ver-OS`
- `X-Device-Model`
- `X-App-Version`

> У нас есть собственная HWID-привязка подписки к устройству (TOFU по
> `devices.hwid`, флаги `SUB_HWID_ENABLED` / `SUB_HWID_ENFORCE`) — см. HANDOFF
> → «Подписка v2» → HWID. Заголовки выше — то, что присылает клиент; наш
> `/sub` читает `X-HWID` при включённом HWID-замке.

## Поддерживаемые панели

- [Remnawave](https://remna.st)
