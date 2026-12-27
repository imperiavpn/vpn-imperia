## Summary

<!-- 1-3 предложения: что и зачем. Ссылка на roadmap/issue если есть. -->

## Изменения

<!-- Пример:
- `stores/config_files.py` — убран `.env` из EDITABLE.
- `core/business_settings.py` — новый модуль загрузки JSON.
- `docs/runbooks/systemd-creds-backup.md` — runbook по бэкапу host-key.
-->

## Тестирование

<!-- Что делал автор. Например:
- [x] `pytest tests/` — 40/40 passed.
- [x] `ruff check .` — clean.
- [x] Локальный запуск sihaweb + smoke: /admin → Файлы → save business_settings.json → в логах видно hot-reload.
- [x] Прогнан на staging'е (см. journalctl).
-->

## Деплой

<!-- Пошаговый чек-лист для админа. Если ничего специального — «git pull + restart».
```bash
cd /opt/vpn_billing/backend
git pull origin <branch>
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2
```
Если нужно `daemon-reload`, миграция БД, добавление секрета в credstore —
явно перечислить. -->

## Риски и rollback

<!-- Что может сломаться. Что делать если сломалось.
Например:
- Риск: PEP 562 __getattr__ в config.py — редкий паттерн, IDE могут
  подсвечивать красным (это нормально).
- Rollback: `git revert <commit>` + restart сервисов. Никаких изменений
  в БД / credstore этот PR не требует.
-->

## Чек-лист автора

- [ ] `pytest tests/` — все зелёные.
- [ ] `ruff check .` — clean.
- [ ] Тронул `.env` / credstore / systemd юниты? — если да, обновил runbook в `docs/runbooks/`.
- [ ] Тронул `core/config.py` / `business_settings.py`? — обновил `.env.example` / `business_settings.json.example`.
- [ ] Добавил / обновил тесты для изменённой логики.
- [ ] Обновил `HANDOFF.md` (архитектурные решения) / `TESTING.md` (регрессии).
- [ ] Проверил `git status` перед `add` — не тащу лишние файлы (venv, `.env`, `business_settings.json`).
