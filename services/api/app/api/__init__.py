"""HTTP routes. `router` combines every route module and is mounted by app.main.create_app."""

from fastapi import APIRouter

from app.api import (
    auto_replies,
    availability,
    conversations,
    customer_stages,
    customer_summaries,
    guest_details,
    health,
    media,
    privacy,
    whatsapp,
)

router = APIRouter()
router.include_router(health.router)
router.include_router(whatsapp.router)
router.include_router(conversations.router)
router.include_router(customer_stages.router)
router.include_router(customer_summaries.router)
router.include_router(guest_details.router)
router.include_router(auto_replies.router)
router.include_router(availability.router)
router.include_router(media.router)
router.include_router(privacy.router)
