"""HTTP routes. `router` combines every route module and is mounted by app.main.create_app."""

from fastapi import APIRouter

from app.api import conversations, customer_stages, health, media, privacy, whatsapp

router = APIRouter()
router.include_router(health.router)
router.include_router(whatsapp.router)
router.include_router(conversations.router)
router.include_router(customer_stages.router)
router.include_router(media.router)
router.include_router(privacy.router)
