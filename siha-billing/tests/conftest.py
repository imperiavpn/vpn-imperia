"""Isolated test process. Never load inherited credentials."""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Убедимся что импорты пакетов работают когда pytest вызван из корня репо.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


os.environ["IMPERIA_PROFILE"] = "test"
os.environ["IMPERIA_PROCESS"] = "web"
from core import offline

offline.install(unit_tests=True)
