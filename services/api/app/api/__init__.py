from fastapi import APIRouter

from app.api import health, whatsapp

router = APIRouter()
router.include_router(health.router)
router.include_router(whatsapp.router)
