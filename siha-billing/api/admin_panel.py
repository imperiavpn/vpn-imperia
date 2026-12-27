"""api/admin_panel.py — обратно-совместимый re-export модульного admin-пакета.

Ранее — 3428-строчный моно-файл со всей админкой. Распилен на
api/admin/{auth,users,servers,payments,dashboard,content}.py + _common.py
в стадии P3 рефакторинга feature/tech-hygiene.

Все существующие внешние импорты продолжают работать:
  from api.admin_panel import router        → композитный router из api.admin
  from api.admin_panel import _is_authed    → символ из api.admin._common
  from api.admin_panel import DASHBOARD_HTML → HTML-константа из _common
"""
from api.admin import router  # noqa: F401
from api.admin._common import *  # noqa: F401,F403
