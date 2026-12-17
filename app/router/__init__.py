"""统一注册路由；新增接口按业务模块放入本包。"""

from fastapi import APIRouter

from app.router.health import router as health_router

from app.router.platform import router as platform_router

from app.router.ingestion import router as ingestion_router
from app.router.ingestion_review import router as ingestion_review_router

from app.router.deletion import router as deletion_router
from app.router.deletion_review import router as deletion_review_router

from app.router.resource import router as resource_router
from app.router.user import router as user_router
from app.router.file_permission import router as file_permission_router
from app.router.platform_a2a import router as platform_a2a_router
from app.router.feedback import feedback_router, feedback_result_router
from app.router.idea_submission import idea_submission_router, idea_submission_result_router
from app.router.agent_channel import router as agent_channel_router
from app.router.agent_group import router as agent_group_router

router = APIRouter()
router.include_router(health_router)
router.include_router(platform_router)
router.include_router(ingestion_router)
router.include_router(ingestion_review_router)
router.include_router(deletion_router)
router.include_router(deletion_review_router)
router.include_router(resource_router)
router.include_router(user_router)

router.include_router(file_permission_router)
router.include_router(platform_a2a_router)
router.include_router(feedback_router)
router.include_router(feedback_result_router)
router.include_router(idea_submission_router)
router.include_router(idea_submission_result_router)
router.include_router(agent_channel_router)
router.include_router(agent_group_router)
