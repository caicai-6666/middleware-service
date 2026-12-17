"""FastAPI 应用装配与本地启动入口。"""

import asyncio
from contextlib import asynccontextmanager, suppress
from types import MappingProxyType

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from app.config.agent_channel import load_agent_channel_settings
from app.config.agent_group import load_agent_group_settings
from app.config.consumer import load_consumer_cache_settings
from app.config.feedback import load_feedback_settings
from app.config.idea_submission import load_idea_submission_settings
from app.config.platform_a2a import load_platform_a2a_settings
from app.config.platform import load_platforms_from_env
from app.config.stream import load_stream_settings
from app.service.ingestion_consumer import IngestionConsumerService
from app.service.ingestion import IngestionService
from app.service.ingestion_deduplication import IngestionDeduplicator
from app.service.stream_deduplication import StreamPublishDeduplicator
from app.service.deletion import DeletionService
from app.service.deletion_review import DeletionReviewService
from app.service.file_permission import FilePermissionService
from app.service.resource import ResourceService
from app.service.deletion_consumer import DeletionConsumerService
from app.service.review import ReviewService
from app.service.review_consumer import ReviewConsumerService
from app.service.platform_stream import PlatformStreamManager
from app.service.stream import verify_streams
from app.config.session import load_session_settings
from app.config.user import load_user_cache_settings
from app.config.redis import load_redis_settings
from app.infrastructure.redis import create_redis_client
from app.infrastructure.redis_user import RedisUserStore, UserStorageUnavailableError
from app.infrastructure.redis_platform_admin import RedisPlatformAdminStore
from app.infrastructure.redis_agent_channel import (
    AgentChannelStorageUnavailableError, RedisAgentChannelStore,
)
from app.infrastructure.redis_agent_group import (
    AgentGroupStorageUnavailableError, RedisAgentGroupStore,
)
from app.infrastructure.redis_feedback import (
    FeedbackStorageUnavailableError, RedisFeedbackResultStore, RedisFeedbackStore,
)
from app.infrastructure.redis_idea_submission import (
    IdeaSubmissionStorageUnavailableError, RedisIdeaFifoQueueStore,
)
from app.infrastructure.redis_platform_a2a import RedisPlatformA2AStore, PlatformA2AStorageUnavailableError
from app.service.agent_channel import AgentChannelService
from app.service.agent_channel_file import AgentChannelFileStore
from app.service.agent_group import AgentGroupService
from app.service.platform_a2a import PlatformA2AService
from app.service.feedback import FeedbackResultService, FeedbackService
from app.service.feedback_file import FeedbackFileStore
from app.service.idea_submission import IdeaSubmissionResultService, IdeaSubmissionService
from app.service.platform_admin import PlatformAdminService
from app.service.user import UserService
from app.service.platform_session import PlatformSessionService
from app.router import router

# 应用入口统一管理业务接口的路径前缀。
API_PREFIX = "/middleware-service/api"


@asynccontextmanager
async def lifespan(application: FastAPI):
    # 在开始接受请求前完成全部校验，避免以不完整身份配置运行。
    application.state.platforms = MappingProxyType(load_platforms_from_env())
    stream_settings = load_stream_settings()
    user_settings = load_user_cache_settings()
    redis_settings = load_redis_settings()
    feedback_settings = load_feedback_settings()
    idea_submission_settings = load_idea_submission_settings()
    if idea_submission_settings.source_platform_code == feedback_settings.ops_platform_code:
        raise ValueError("IDEA_SUBMISSION_SOURCE_PLATFORM_CODE 不能与 FEEDBACK_OPS_PLATFORM_CODE 相同。")
    agent_channel_settings = load_agent_channel_settings()
    if feedback_settings.ops_platform_code in agent_channel_settings.allowed_platforms:
        raise ValueError("AGENT_CHANNEL_ALLOWED_PLATFORMS 不能包含运维平台代号。")
    agent_group_settings = load_agent_group_settings()
    platform_a2a_settings = load_platform_a2a_settings()
    redis_client = create_redis_client(redis_settings)
    application.state.redis = redis_client
    try:
        try:
            await redis_client.ping()
        except RedisError:
            raise RuntimeError("Redis 无法连接或认证失败，应用启动终止。") from None
        await verify_streams(stream_settings)
        application.state.platform_sessions = PlatformSessionService(
            application.state.platforms, load_session_settings(),
            stream_manager=PlatformStreamManager(stream_settings)
        )
        application.state.ingestion = IngestionService(
            application.state.platform_sessions, stream_settings.request_stream,
            deduplicator=IngestionDeduplicator(stream_settings),
        )
        application.state.deletion = DeletionService(
            application.state.platform_sessions, stream_settings.deletion_request_stream,
            stream_settings.registry_platform_code,
            deduplicator=StreamPublishDeduplicator(
                stream_settings, stream_settings.deletion_request_stream,
                key_fields=("platform_code", "source_id"),
                consumer_code=stream_settings.registry_platform_code,
            ),
        )
        application.state.review = ReviewService(
            application.state.platform_sessions, stream_settings.result_stream,
            application.state.platforms, stream_settings.registry_platform_code,
            deduplicator=StreamPublishDeduplicator(
                stream_settings, stream_settings.result_stream,
                key_fields=("target_platform_code", "request_id"),
            ),
        )
        application.state.deletion_review = DeletionReviewService(
            application.state.platform_sessions, stream_settings.deletion_result_stream,
            application.state.platforms, stream_settings.registry_platform_code,
            deduplicator=StreamPublishDeduplicator(
                stream_settings, stream_settings.deletion_result_stream,
                key_fields=("target_platform_code", "request_id"),
            ),
        )
        application.state.file_permission = FilePermissionService(
            application.state.platform_sessions, stream_settings.file_permission_stream,
            application.state.platforms, stream_settings.registry_platform_code,
            deduplicator=StreamPublishDeduplicator(
                stream_settings, stream_settings.file_permission_stream,
                key_fields=("target_platform_code", "source_id"),
            ),
        )
        application.state.file_permission_consumer = ReviewConsumerService(
            application.state.platform_sessions, stream_settings.file_permission_stream,
            stream_settings.registry_platform_code,
            cache_settings=load_consumer_cache_settings("FILE_PERMISSION"),
        )
        application.state.ingestion_consumer = IngestionConsumerService(
            application.state.platform_sessions, stream_settings.request_stream,
            cache_settings=load_consumer_cache_settings(),
        )
        application.state.deletion_consumer = DeletionConsumerService(
            application.state.platform_sessions, stream_settings.deletion_request_stream,
            stream_settings.registry_platform_code,
            cache_settings=load_consumer_cache_settings("DELETION"),
        )
        application.state.review_consumer = ReviewConsumerService(
            application.state.platform_sessions, stream_settings.result_stream,
            stream_settings.registry_platform_code,
            cache_settings=load_consumer_cache_settings("REVIEW"),
        )
        # 两个结果流共用过滤/确认算法，但使用独立缓存与各自的 broker 消费进度。
        application.state.deletion_review_consumer = ReviewConsumerService(
            application.state.platform_sessions, stream_settings.deletion_result_stream,
            stream_settings.registry_platform_code,
            cache_settings=load_consumer_cache_settings("DELETION_REVIEW"),
        )
        application.state.resources = ResourceService(
            stream_settings.registry_platform_code,
            ops_platform_code=feedback_settings.ops_platform_code,
        )
        application.state.users = UserService(
            application.state.platforms, user_settings,
            RedisUserStore(redis_client, redis_settings.key_prefix),
        )
        application.state.registry_platform_code = stream_settings.registry_platform_code
        application.state.ops_platform_code = feedback_settings.ops_platform_code
        application.state.idea_submission_source_platform_code = idea_submission_settings.source_platform_code
        application.state.agent_channel_allowed_platforms = agent_channel_settings.allowed_platforms
        application.state.feedbacks = FeedbackService(
            RedisFeedbackStore(
                redis_client,
                redis_settings.key_prefix,
                max_items_per_batch=feedback_settings.max_items_per_batch,
                batch_ack_receipt_ttl_seconds=feedback_settings.batch_ack_receipt_ttl_seconds,
            ),
            application.state.platforms,
            FeedbackFileStore(
                max_files=feedback_settings.max_files_per_feedback,
                max_file_bytes=feedback_settings.max_file_bytes,
            ),
        )
        application.state.feedback_results = FeedbackResultService(
            RedisFeedbackResultStore(
                redis_client,
                redis_settings.key_prefix,
                max_per_platform=feedback_settings.result_max_per_platform,
                lease_seconds=feedback_settings.result_lease_seconds,
                receipt_ttl_seconds=feedback_settings.result_receipt_ttl_seconds,
            ),
            application.state.platforms,
            ops_platform_code=feedback_settings.ops_platform_code,
        )
        application.state.idea_submissions = IdeaSubmissionService(
            RedisIdeaFifoQueueStore(
                redis_client,
                redis_settings.key_prefix,
                "idea-submission",
                max_size=idea_submission_settings.queue_max_size,
                lease_seconds=idea_submission_settings.lease_seconds,
                receipt_ttl_seconds=idea_submission_settings.receipt_ttl_seconds,
            ),
            application.state.platforms,
            ops_platform_code=feedback_settings.ops_platform_code,
        )
        application.state.idea_submission_results = IdeaSubmissionResultService(
            RedisIdeaFifoQueueStore(
                redis_client,
                redis_settings.key_prefix,
                "idea-submission-result",
                max_size=idea_submission_settings.queue_max_size,
                lease_seconds=idea_submission_settings.lease_seconds,
                receipt_ttl_seconds=idea_submission_settings.receipt_ttl_seconds,
            ),
            application.state.platforms,
            source_platform_code=idea_submission_settings.source_platform_code,
        )
        application.state.agent_channel = AgentChannelService(
            RedisAgentChannelStore(
                redis_client,
                redis_settings.key_prefix,
                lease_seconds=agent_channel_settings.lease_seconds,
                dedup_ttl_seconds=agent_channel_settings.dedup_ttl_seconds,
                max_queue_depth=agent_channel_settings.max_queue_depth,
                file_ttl_seconds=agent_channel_settings.file_ttl_seconds,
            ),
            AgentChannelFileStore(
                agent_channel_settings.file_dir,
                max_file_bytes=agent_channel_settings.max_file_bytes,
            ),
            application.state.platforms,
            agent_channel_settings,
            ops_platform_code=feedback_settings.ops_platform_code,
        )
        application.state.agent_group = AgentGroupService(
            RedisAgentGroupStore(redis_client, redis_settings.key_prefix),
            application.state.platforms,
            agent_group_settings,
            ops_platform_code=feedback_settings.ops_platform_code,
            allowed_platforms=agent_channel_settings.allowed_platforms,
        )
        await application.state.agent_group.ensure_lobby_initialized()
        application.state.platform_a2a = PlatformA2AService(
            RedisPlatformA2AStore(redis_client, redis_settings.key_prefix, platform_a2a_settings),
            application.state.platforms,
        )
        application.state.platform_admins = PlatformAdminService(
            application.state.platforms,
            RedisPlatformAdminStore(redis_client, redis_settings.key_prefix),
        )
        cleanup_task = asyncio.create_task(application.state.platform_sessions.run_cleanup())
        janitor_task = asyncio.create_task(application.state.agent_channel.run_janitor())
        try:
            yield
        finally:
            # 先停止后台任务，再释放缓存，避免关闭后遗留任务或凭据。
            for task in (janitor_task, cleanup_task):
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await application.state.platform_sessions.clear()
    finally:
        # 只关闭本进程连接池，不清空 Redis，保留资料和仍在有效期内的登录。
        await redis_client.aclose()


def create_app() -> FastAPI:
    application = FastAPI(
        title="中间件接入服务",
        version="0.1.0",
        lifespan=lifespan,
    )
    @application.exception_handler(UserStorageUnavailableError)
    async def user_storage_unavailable(request: Request, error: UserStorageUnavailableError):
        return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"},
                            content={"detail": "用户存储服务暂不可用，操作结果可能不确定，请稍后核对"})

    @application.exception_handler(PlatformA2AStorageUnavailableError)
    async def platform_a2a_storage_unavailable(request: Request, error: PlatformA2AStorageUnavailableError):
        return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"},
                            content={"detail": "平台 A2A 存储暂不可用或操作结果不确定；发布、关闭沿用 broadcast_id，领取沿用 Idempotency-Key，回复沿用 task_id 及相同凭证和内容，单聊反馈确认沿用 message_id 及反馈凭证重试"})

    @application.exception_handler(FeedbackStorageUnavailableError)
    async def feedback_storage_unavailable(request: Request, error: FeedbackStorageUnavailableError):
        return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"},
                            content={"detail": "用户反馈存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"})

    @application.exception_handler(IdeaSubmissionStorageUnavailableError)
    async def idea_submission_storage_unavailable(request: Request, error: IdeaSubmissionStorageUnavailableError):
        return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"},
                            content={"detail": "创意提审队列存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"})

    @application.exception_handler(AgentChannelStorageUnavailableError)
    async def agent_channel_storage_unavailable(request: Request, error: AgentChannelStorageUnavailableError):
        return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"},
                            content={"detail": "主 Agent 消息总线存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"})

    @application.exception_handler(AgentGroupStorageUnavailableError)
    async def agent_group_storage_unavailable(request: Request, error: AgentGroupStorageUnavailableError):
        return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"},
                            content={"detail": "智能平台多群协作存储暂不可用或操作结果不确定，请稍后重试或核对当前状态"})

    application.include_router(router, prefix=API_PREFIX)
    return application


app = create_app()


if __name__ == "__main__":
    from pathlib import Path

    import uvicorn

    # 热重载需要应用导入字符串；仅监听 app 代码，避免临时业务文件触发重启。
    uvicorn.run(
        "app.main:app", host="127.0.0.1", port=22000,
        reload=False, reload_dirs=[str(Path(__file__).resolve().parent)], workers=1,
    )
