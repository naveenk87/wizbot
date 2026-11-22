"""HTTP routes. `router` combines every route module and is mounted by app.main.create_app."""

from fastapi import APIRouter

from app.api import health, whatsapp

router = APIRouter()
router.include_router(health.router)
router.include_router(whatsapp.router)
