"""Общие фикстуры pytest.

Ключевой момент — обязательные секреты, которые config.py требует при
импорте. Тесты не должны зависеть от .env / credstore на CI-раннере, но
и не могут импортировать config без валидных значений. Устанавливаем
placeholder'ы через env перед импортом.

Модуль-фикстура impl'ится через autouse=True в session-scope — работает
для всех тестов и запускается ДО первого импорта core.config.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Убедимся что импорты пакетов работают когда pytest вызван из корня репо.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _seed_test_env() -> None:
    """Задаёт placeholder'ы для обязательных секретов config.py. Идемпотентно."""
    defaults = {
        "BOT_TOKEN":            "test_" + "0" * 32,
        "DB_PASS":              "test_db_pass",
        "ADMIN_SECRET":         "a" * 32,
        "SESSION_SECRET":       "b" * 32,
        "ADMIN_PASSWORD":       "x" * 16,
        "DB_HOST":              "127.0.0.1",
        "DB_PORT":              "5432",
        "REDIS_HOST":           "127.0.0.1",
        "REDIS_PORT":           "6379",
    }
    for k, v in defaults.items():
        os.environ.setdefault(k, v)


_seed_test_env()
