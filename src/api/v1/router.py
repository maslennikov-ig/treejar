from __future__ import annotations

from fastapi import APIRouter, Depends

from src.api.deps import require_api_key
from src.api.v1 import (
    admin,
    admin_bot_rules,
    admin_crm,
    admin_knowledge_base,
    client_self_test,
    conversations,
    crm,
    health,
    hub_agent,
    inventory,
    manager_reviews,
    notifications,
    products,
    public_media,
    quality,
    referrals,
    reports,
    webhook,
)

api_v1_router = APIRouter()

api_v1_router.include_router(health.router, tags=["Health"])
api_v1_router.include_router(webhook.router, prefix="/webhook", tags=["Webhook"])
api_v1_router.include_router(hub_agent.router, prefix="/hub", tags=["Hub"])
api_v1_router.include_router(
    conversations.router,
    prefix="/conversations",
    tags=["Conversations"],
    dependencies=[Depends(require_api_key)],
)
api_v1_router.include_router(products.router, prefix="/products", tags=["Products"])
api_v1_router.include_router(
    public_media.router,
    prefix="/public-media",
    tags=["Public Media"],
)
api_v1_router.include_router(
    client_self_test.router,
    prefix="/client-self-test",
    tags=["Client Self Test"],
)
api_v1_router.include_router(
    crm.router,
    prefix="/crm",
    tags=["CRM"],
    dependencies=[Depends(require_api_key)],
)
api_v1_router.include_router(
    inventory.router,
    prefix="/inventory",
    tags=["Inventory"],
    dependencies=[Depends(require_api_key)],
)
api_v1_router.include_router(
    quality.router,
    prefix="/quality",
    tags=["Quality"],
    dependencies=[Depends(require_api_key)],
)
api_v1_router.include_router(
    notifications.router,
    prefix="/notifications",
    tags=["Notifications"],
    dependencies=[Depends(require_api_key)],
)
api_v1_router.include_router(
    reports.router,
    prefix="/reports",
    tags=["Reports"],
    dependencies=[Depends(require_api_key)],
)
api_v1_router.include_router(
    referrals.router,
    prefix="/referrals",
    tags=["Referrals"],
    dependencies=[Depends(require_api_key)],
)
api_v1_router.include_router(
    manager_reviews.router,
    prefix="/manager-reviews",
    tags=["Manager Reviews"],
    dependencies=[Depends(require_api_key)],
)
api_v1_router.include_router(admin.router, prefix="/admin", tags=["Admin"])
api_v1_router.include_router(
    admin_crm.router,
    prefix="/admin/crm",
    tags=["Admin CRM"],
)
api_v1_router.include_router(
    admin_knowledge_base.router,
    prefix="/admin/knowledge-base",
    tags=["Admin Knowledge Base"],
)
api_v1_router.include_router(
    admin_bot_rules.router,
    prefix="/admin/bot-rules",
    tags=["Admin Bot Rules"],
)
