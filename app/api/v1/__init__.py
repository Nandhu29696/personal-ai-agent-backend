from fastapi import APIRouter

from app.api.v1 import (
    admin,
    admin_settings,
    admin_usage,
    agents,
    announcements,
    approvals,
    assistant,
    auth,
    chat,
    connectors,
    documents,
    email,
    health,
    integrations,
    me,
    news,
    notifications,
    tasks,
    travel,
    weather,
    whatsapp_webhook,
)

router = APIRouter(prefix="/api/v1")
router.include_router(auth.router)
router.include_router(me.router)
router.include_router(announcements.router)
router.include_router(documents.router)
router.include_router(agents.router)
router.include_router(tasks.router)
router.include_router(approvals.router)
router.include_router(notifications.router)
router.include_router(whatsapp_webhook.router)
router.include_router(integrations.router)
router.include_router(connectors.router)
router.include_router(weather.router)
router.include_router(email.router)
router.include_router(news.router)
router.include_router(travel.router)
router.include_router(health.router)
router.include_router(assistant.router)
router.include_router(chat.router)
router.include_router(admin.router)
router.include_router(admin_usage.router)
router.include_router(admin_settings.router)
