"""VPN Imperia administration routes."""
from fastapi import APIRouter

from api.admin import access, auth, billing, dashboard

router = APIRouter()
for module in (access, auth, billing, dashboard):
    router.include_router(module.router)
