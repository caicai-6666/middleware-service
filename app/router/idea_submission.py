"""创意园提审包与运维处理结果双向 Redis FIFO 队列 HTTP 路由。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.infrastructure.redis_idea_submission import (
    IdeaSubmissionAckConflictError,
    IdeaSubmissionDuplicateError,
    IdeaSubmissionQueueFullError,
)
from app.router.dependencies import (
    AuthenticatedPlatform,
    require_idea_garden_platform,
    require_ops_platform,
)
from app.service.idea_submission import (
    AcknowledgeIdeaMessageRequest,
    AcknowledgeIdeaMessageResponse,
    PublishIdeaSubmissionRequest,
    PublishIdeaSubmissionResponse,
    PublishIdeaSubmissionResultRequest,
    PublishIdeaSubmissionResultResponse,
    PullIdeaSubmissionResponse,
    PullIdeaSubmissionResultResponse,
)

idea_submission_router = APIRouter(
    prefix="/idea-submissions",
    tags=["创意提审"],
    responses={401: {"description": "平台令牌缺失、无效或已过期"}},
)

idea_submission_result_router = APIRouter(
    prefix="/idea-submission-results",
    tags=["创意提审结果"],
    responses={401: {"description": "平台令牌缺失、无效或已过期"}},
)

IdeaGardenPlatform = Annotated[AuthenticatedPlatform, Depends(require_idea_garden_platform)]
OpsPlatform = Annotated[AuthenticatedPlatform, Depends(require_ops_platform)]


@idea_submission_router.post(
    "/publish",
    status_code=201,
    response_model=PublishIdeaSubmissionResponse,
    summary="发布创意提审包",
    description="仅创意园平台调用；将本次提审的版本打包写入上行 Redis FIFO 队列，按 submission_id 原子去重。",
    responses={
        403: {"description": "仅创意园平台可以发布创意提审包"},
        409: {"description": "该 submission_id 已有尚未确认或处于去重回执期内的提审包"},
        422: {"description": "请求字段、版本号序列或 Markdown 字节大小不合法"},
        429: {"description": "上行提审队列已达到容量上限"},
        503: {"description": "创意提审队列存储暂不可用"},
    },
)
async def publish_idea_submission(
    body: PublishIdeaSubmissionRequest,
    request: Request,
    response: Response,
    platform: IdeaGardenPlatform,
) -> PublishIdeaSubmissionResponse:
    try:
        result = await request.app.state.idea_submissions.publish(body)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except IdeaSubmissionDuplicateError as error:
        message = (
            "该 submission_id 在回执保留期内已完成确认"
            if error.already_acknowledged
            else "该 submission_id 已有尚未确认的提审包"
        )
        raise HTTPException(
            409,
            {"message": message, "message_id": error.message_id},
            headers={"Cache-Control": "no-store"},
        ) from None
    except IdeaSubmissionQueueFullError:
        raise HTTPException(429, "创意提审队列已达到容量上限", headers={"Cache-Control": "no-store"}) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@idea_submission_router.post(
    "/pull",
    response_model=PullIdeaSubmissionResponse,
    summary="认领一条创意提审包",
    description="仅运维平台调用；按严格 FIFO 认领一条待处理的创意提审包并分配租约，未 ack 前重复拉取返回同一条并续租，队列为空返回 204。",
    responses={
        204: {"description": "当前没有待处理的创意提审包"},
        403: {"description": "仅运维平台可以认领创意提审包"},
        503: {"description": "创意提审队列存储暂不可用"},
    },
)
async def pull_idea_submission(
    request: Request,
    response: Response,
    platform: OpsPlatform,
):
    delivery = await request.app.state.idea_submissions.pull()
    if delivery is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return delivery


@idea_submission_router.post(
    "/ack",
    response_model=AcknowledgeIdeaMessageResponse,
    summary="确认创意提审包已消费",
    description="仅运维平台调用；确认已接收并持久化该创意提审包，从队列移除并在回执期内支持幂等重试。",
    responses={
        403: {"description": "仅运维平台可以确认创意提审包"},
        409: {"description": "该 message_id 不是当前正在认领处理的提审包"},
        422: {"description": "请求参数不合法"},
        503: {"description": "创意提审队列存储暂不可用"},
    },
)
async def acknowledge_idea_submission(
    body: AcknowledgeIdeaMessageRequest,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> AcknowledgeIdeaMessageResponse:
    try:
        result = await request.app.state.idea_submissions.acknowledge(body.message_id)
    except IdeaSubmissionAckConflictError:
        raise HTTPException(409, "该 message_id 不是当前待确认的提审包", headers={"Cache-Control": "no-store"}) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@idea_submission_result_router.post(
    "/publish",
    status_code=201,
    response_model=PublishIdeaSubmissionResultResponse,
    summary="发布创意提审处理结果",
    description="仅运维平台调用；向下行 Redis FIFO 队列发布审核或落地状态结果，按 (submission_id, status) 组合键去重。",
    responses={
        403: {"description": "仅运维平台可以发布创意提审处理结果"},
        409: {"description": "相同 (submission_id, status) 已有尚未确认或处于去重回执期内的处理结果"},
        422: {"description": "请求字段非法或退回/拒绝状态缺少非空白原因"},
        429: {"description": "下行处理结果队列已达到容量上限"},
        503: {"description": "创意提审结果队列存储暂不可用"},
    },
)
async def publish_idea_submission_result(
    body: PublishIdeaSubmissionResultRequest,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> PublishIdeaSubmissionResultResponse:
    try:
        result = await request.app.state.idea_submission_results.publish(body)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except IdeaSubmissionDuplicateError as error:
        message = (
            "该 (submission_id, status) 在回执保留期内已完成确认"
            if error.already_acknowledged
            else "该 (submission_id, status) 已有尚未确认的处理结果"
        )
        raise HTTPException(
            409,
            {"message": message, "message_id": error.message_id},
            headers={"Cache-Control": "no-store"},
        ) from None
    except IdeaSubmissionQueueFullError:
        raise HTTPException(429, "创意提审处理结果队列已达到容量上限", headers={"Cache-Control": "no-store"}) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@idea_submission_result_router.post(
    "/pull",
    response_model=PullIdeaSubmissionResultResponse,
    summary="认领一条创意提审处理结果",
    description="仅创意园平台调用；按严格 FIFO 认领一条运维处理结果并分配租约，未 ack 前重复拉取返回同一条并续租，队列为空返回 204。",
    responses={
        204: {"description": "当前没有待消费的创意提审处理结果"},
        403: {"description": "仅创意园平台可以认领处理结果"},
        503: {"description": "创意提审结果队列存储暂不可用"},
    },
)
async def pull_idea_submission_result(
    request: Request,
    response: Response,
    platform: IdeaGardenPlatform,
):
    delivery = await request.app.state.idea_submission_results.pull()
    if delivery is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return delivery


@idea_submission_result_router.post(
    "/ack",
    response_model=AcknowledgeIdeaMessageResponse,
    summary="确认创意提审处理结果已消费",
    description="仅创意园平台调用；确认已接收并落库该处理结果，从队列移除并在回执期内支持幂等重试。",
    responses={
        403: {"description": "仅创意园平台可以确认处理结果"},
        409: {"description": "该 message_id 不是当前正在认领处理的处理结果"},
        422: {"description": "请求参数不合法"},
        503: {"description": "创意提审结果队列存储暂不可用"},
    },
)
async def acknowledge_idea_submission_result(
    body: AcknowledgeIdeaMessageRequest,
    request: Request,
    response: Response,
    platform: IdeaGardenPlatform,
) -> AcknowledgeIdeaMessageResponse:
    try:
        result = await request.app.state.idea_submission_results.acknowledge(body.message_id)
    except IdeaSubmissionAckConflictError:
        raise HTTPException(409, "该 message_id 不是当前待确认的处理结果", headers={"Cache-Control": "no-store"}) from None
    response.headers["Cache-Control"] = "no-store"
    return result
