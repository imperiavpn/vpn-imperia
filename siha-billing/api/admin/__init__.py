"""api.admin — sub-роутеры админ-панели.

Экспортирует единый `router` (собранный из групп), который
`api/admin_app.py` подключает как `admin_router`.

Каждый sub-модуль уже объявляет `router = APIRouter(prefix="/admin",
tags=["admin"])`, поэтому здесь тонкий wrapper БЕЗ своего prefix —
иначе дважды прицепится "/admin" → "/admin/admin/api/users".

ВАЖНО про имена: sub-модули `auth`/`payments` (наши) конфликтуют с
именами `core.auth`/`stores.payments` из `_common.__all__`. Поэтому
sub-модули импортируем ПОД АЛИАСАМИ (`_r_auth`, `_r_payments` и т.п.),
а `from ._common import *` здесь мы НЕ делаем — обратная совместимость
для `api.admin_panel` реализована в самом `api/admin_panel.py`.
"""
from fastapi import APIRouter

from api.admin import auth as _r_auth
from api.admin import content as _r_content
from api.admin import dashboard as _r_dashboard
from api.admin import debug_keys as _r_debug_keys
from api.admin import edge_domains as _r_edge_domains
from api.admin import node_presets as _r_presets
from api.admin import node_tokens as _r_node_tokens
from api.admin import payments as _r_payments
from api.admin import servers as _r_servers
from api.admin import users as _r_users
from api.admin import tariffs as _r_tariffs
from api.admin import subscription_settings as _r_policy
from api.admin import raffles as _r_raffles
from api.admin import conn_templates as _r_conn_templates
from api.admin import server_flags as _r_server_flags

from api.admin import project_settings as _project
from api.admin import bot_phrases as _phrases

router = APIRouter()
router.include_router(_project.router)
router.include_router(_phrases.router)
for _sub in (_r_auth, _r_users, _r_tariffs, _r_policy, _r_raffles, _r_servers, _r_payments, _r_dashboard,
             _r_content, _r_debug_keys, _r_edge_domains, _r_node_tokens, _r_presets,
             _r_conn_templates, _r_server_flags):
    router.include_router(_sub.router)
