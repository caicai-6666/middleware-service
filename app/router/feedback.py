"""用户反馈通道开关、批次收集与反馈处理结果 HTTP 路由。"""

from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.infrastructure.redis_feedback import (
    FeedbackBatchAckChannelOpenError, FeedbackBatchAckConflictError,
    FeedbackBatchFullError, FeedbackChannelClosedError,
    FeedbackDuplicateUserSubmissionError, FeedbackRequestConflictError,
    FeedbackResultAckConflictError, FeedbackResultDuplicateError,
    FeedbackResultQueueFullError,
)
from app.router.dependencies import (
    AuthenticatedPlatform, require_feedback_business_platform,
    require_ops_platform, require_platform,
)
from app.service.feedback import (
    AcknowledgeFeedbackBatchResponse, AcknowledgeFeedbackResultResponse,
    FeedbackCategory, FeedbackChannelStateResponse, FeedbackChannelStatusResponse,
    FeedbackResultStatus, PublishFeedbackResponse, PublishFeedbackResultResponse,
    PullFeedbackBatchResponse, PullFeedbackResultResponse,
)
from app.service.feedback_file import (
    FEEDBACK_IMAGE_EXTENSION_PATTERN, FeedbackFileStorageError, FeedbackFileTooLargeError,
)
from app.service.user import PlatformCode

feedback_router = APIRouter(
    prefix="/feedbacks",
    tags=["用户反馈"],
    responses={401: {"description": "平台令牌缺失、无效或已过期"}},
)

feedback_result_router = APIRouter(
    prefix="/feedback-results",
    tags=["反馈处理结果"],
    responses={401: {"description": "平台令牌缺失、无效或已过期"}},
)

AnyPlatform = Annotated[AuthenticatedPlatform, Depends(require_platform)]
OpsPlatform = Annotated[AuthenticatedPlatform, Depends(require_ops_platform)]
BusinessPlatform = Annotated[AuthenticatedPlatform, Depends(require_feedback_business_platform)]


class ChannelSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = Field(description="目标通道开关状态：true 开启接收（无活跃批次时创建新批次，存在未结清批次时续接原批次），false 关闭接收。")


class PublishFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    userid: str = Field(min_length=1, max_length=128, description="提交反馈的用户唯一标识，1～128 字符，不能仅包含空白。")
    page_url: str = Field(min_length=1, max_length=512, description="触发反馈时的前端路由或页面路径，1～512 字符，不能仅包含空白。")
    page_title: str | None = Field(default=None, min_length=1, max_length=128, description="触发反馈时的页面标题；1～128 字符且不能仅包含空白，可省略或传 null。")
    category: FeedbackCategory = Field(description="反馈分类枚举：bug（功能异常）、feature（需求建议）、data_issue（数据/内容异常）。")
    description: str = Field(min_length=1, max_length=2000, description="问题描述正文，1～2000 字符，不能仅包含空白。")
    suggestion: str | None = Field(default=None, min_length=1, max_length=2000, description="可选改进建议，1～2000 字符，可省略或传 null。")
    request_id: str | None = Field(default=None, min_length=1, max_length=128, description="可选请求幂等重试标识；同批次同平台下用于识别重试请求，1～128 字符且不能仅包含空白。")

    @field_validator("userid", "page_url", "page_title", "description", "request_id")
    @classmethod
    def reject_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("不能仅包含空白字符")
        return value


class PullFeedbackBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform_code: PlatformCode | None = Field(
        default=None,
        description="可选来源平台过滤器，必须为已配置平台代号；省略或为 null 时返回当前批次全部平台反馈。",
    )


class AcknowledgeFeedbackBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(min_length=1, max_length=128, description="要结清并清理的活跃批次标识，必须与当前未结清 batch_id 一致。")

    @field_validator("batch_id")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("batch_id 不能仅包含空白字符")
        return value


class PublishFeedbackResultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_platform_code: PlatformCode = Field(description="接收处理结果的目标业务子平台代号，必须已配置且不能为运维平台自身。")
    feedback_id: str = Field(min_length=1, max_length=128, description="对应的原用户反馈唯一标识，1～128 字符，不能仅包含空白。")
    userid: str = Field(min_length=1, max_length=128, description="原提交反馈的用户唯一标识，1～128 字符，不能仅包含空白。")
    status: FeedbackResultStatus = Field(description="处理结果状态枚举：resolved（已修复）、rejected（驳回）、deferred（本轮暂缓）。")
    description: str = Field(max_length=2000, description="处理结果说明，最多 2000 字符；当 status 为 rejected 时必须为非空且非纯空白字符串，其他状态允许空字符串。")

    @field_validator("feedback_id", "userid")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("不能仅包含空白字符")
        return value

    @model_validator(mode="after")
    def require_rejected_reason(self):
        if self.status == "rejected" and not self.description.strip():
            raise ValueError("status 为 rejected 时必须填写非空白的 description 说明驳回原因")
        return self


class AcknowledgeFeedbackResultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str = Field(min_length=1, max_length=128, description="当前已拉取并完成本地处理的反馈结果消息唯一标识。")

    @field_validator("message_id")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message_id 不能仅包含空白字符")
        return value


@asynccontextmanager
async def read_publish_feedback_body(request: Request):
    form = None
    try:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        uploads: list[UploadFile] = []
        extensions: list[str] = []
        if media_type == "application/json":
            try:
                data = await request.json()
            except (ValueError, UnicodeDecodeError):
                raise HTTPException(422, "请求体必须为有效 JSON") from None
        elif media_type == "multipart/form-data":
            try:
                form = await request.form(max_files=request.app.state.feedbacks.files.max_files)
            except StarletteHTTPException as error:
                raise HTTPException(422, error.detail) from None
            data = {}
            for key, value in form.multi_items():
                if key == "files":
                    if not isinstance(value, UploadFile):
                        raise HTTPException(422, "files 必须为文件字段")
                    uploads.append(value)
                elif key == "file_extensions":
                    if not isinstance(value, str):
                        raise HTTPException(422, "file_extensions 必须为字符串字段")
                    extensions.append(value)
                else:
                    if key in data or not isinstance(value, str):
                        raise HTTPException(422, "普通表单字段不能重复或为文件")
                    data[key] = value
        else:
            raise HTTPException(415, "只支持 application/json 或 multipart/form-data")
        try:
            body = PublishFeedbackRequest.model_validate(data)
        except ValidationError as error:
            errors = [{**item, "loc": ("body", *item["loc"])} for item in error.errors()]
            raise RequestValidationError(errors) from None
        yield body, uploads, extensions
    finally:
        if form is not None:
            await form.close()


_feedback_json_schema = PublishFeedbackRequest.model_json_schema()
_feedback_multipart_schema = {
    **_feedback_json_schema,
    "properties": {
        **_feedback_json_schema["properties"],
        "files": {
            "type": "array",
            "description": "可选的反馈截图列表，最多 5 张，按顺序与 file_extensions 一一对应。",
            "items": {"type": "string", "format": "binary"},
        },
        "file_extensions": {
            "type": "array",
            "description": "各反馈截图的小写无点后缀列表（png、jpg、jpeg、webp），顺序与 files 一一对应。",
            "items": {"type": "string", "pattern": FEEDBACK_IMAGE_EXTENSION_PATTERN},
        },
    },
}


@feedback_router.post(
    "/channel-switch",
    response_model=FeedbackChannelStateResponse,
    summary="切换反馈接收通道开关",
    responses={
        403: {"description": "仅运维平台可以切换反馈通道开关"},
        422: {"description": "请求参数不合法"},
        503: {"description": "反馈存储服务暂不可用"},
    },
)
async def switch_feedback_channel(
    body: ChannelSwitchRequest, request: Request, response: Response,
    platform: OpsPlatform,
) -> FeedbackChannelStateResponse:
    result = await request.app.state.feedbacks.switch_channel(body.enabled)
    response.headers["Cache-Control"] = "no-store"
    return result


@feedback_router.get(
    "/channel-status",
    response_model=FeedbackChannelStatusResponse,
    summary="探测反馈接收通道状态",
    responses={
        422: {"description": "userid 查询参数不合法"},
        503: {"description": "反馈存储服务暂不可用"},
    },
)
async def get_feedback_channel_status(
    request: Request, response: Response, platform: AnyPlatform,
    userid: Annotated[
        str | None,
        Query(min_length=1, max_length=128, pattern=r"\S",
              description="可选，查询的用户唯一标识（1～128 字符、非纯空白）；传入时额外返回该用户在当前活跃批次及当前平台下的提交状态。"),
    ] = None,
) -> FeedbackChannelStatusResponse:
    result = await request.app.state.feedbacks.channel_status(platform.code, userid)
    response.headers["Cache-Control"] = "no-store"
    return result


@feedback_router.post(
    "/publish",
    status_code=201,
    response_model=PublishFeedbackResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": _feedback_json_schema},
                "multipart/form-data": {"schema": _feedback_multipart_schema},
            },
        }
    },
    summary="提交用户反馈",
    responses={
        403: {"description": "运维平台不能调用业务子平台反馈提交接口"},
        409: {"description": "反馈通道未开启、当前用户在本批次本平台已提交过反馈，或 request_id 冲突"},
        413: {"description": "单张反馈截图超过大小上限"},
        415: {"description": "请求媒体类型不支持"},
        422: {"description": "请求字段、截图数量或后缀不合法"},
        429: {"description": "当前批次暂存反馈数已达到容量上限"},
        503: {"description": "反馈存储不可用或截图保存失败"},
    },
)
async def publish_feedback(
    request: Request, response: Response, platform: BusinessPlatform,
) -> PublishFeedbackResponse:
    try:
        async with read_publish_feedback_body(request) as (body, uploads, extensions):
            result = await request.app.state.feedbacks.publish(
                platform.code,
                **body.model_dump(),
                uploads=uploads,
                file_extensions=extensions,
            )
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except FeedbackFileTooLargeError:
        raise HTTPException(413, "单张反馈截图超过大小上限") from None
    except FeedbackFileStorageError:
        raise HTTPException(503, "反馈截图保存或冗余文件清理失败，请使用相同 request_id 重试") from None
    except FeedbackChannelClosedError:
        raise HTTPException(409, "当前反馈通道未开启，暂不接收反馈") from None
    except FeedbackDuplicateUserSubmissionError as error:
        raise HTTPException(
            409,
            {
                "message": "同一用户在当前批次及当前平台下已提交过反馈",
                "feedback_id": error.feedback_id,
            },
        ) from None
    except FeedbackRequestConflictError:
        raise HTTPException(409, "同一平台、同一批次的 request_id 已用于不同反馈内容") from None
    except FeedbackBatchFullError:
        raise HTTPException(429, "当前活跃反馈批次已达到容量上限") from None
    response.headers["Cache-Control"] = "no-store"
    return result


@feedback_router.post(
    "/pull",
    response_model=PullFeedbackBatchResponse,
    summary="整批拉取当前活跃反馈",
    responses={
        204: {"description": "当前不存在尚未结清的活跃反馈批次"},
        403: {"description": "仅运维平台可以拉取批次反馈"},
        422: {"description": "过滤平台代码不合法或未配置"},
        503: {"description": "反馈存储服务暂不可用"},
    },
)
async def pull_feedback_batch(
    request: Request, response: Response, platform: OpsPlatform,
    body: PullFeedbackBatchRequest | None = None,
):
    try:
        batch = await request.app.state.feedbacks.pull_batch(body.platform_code if body is not None else None)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if batch is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return batch


@feedback_router.post(
    "/ack",
    response_model=AcknowledgeFeedbackBatchResponse,
    summary="结批确认并清理反馈批次",
    responses={
        403: {"description": "仅运维平台可以执行结批清理"},
        409: {"description": "反馈通道仍处于开启状态，或 batch_id 与当前未结清批次不匹配"},
        422: {"description": "请求参数不合法"},
        503: {"description": "反馈存储不可用或截图文件清理失败"},
    },
)
async def acknowledge_feedback_batch(
    body: AcknowledgeFeedbackBatchRequest, request: Request, response: Response,
    platform: OpsPlatform,
) -> AcknowledgeFeedbackBatchResponse:
    try:
        result = await request.app.state.feedbacks.ack_batch(body.batch_id)
    except FeedbackBatchAckChannelOpenError:
        raise HTTPException(409, "反馈通道仍处于开启状态，请先关闭通道后再执行结批清理") from None
    except FeedbackBatchAckConflictError:
        raise HTTPException(409, "指定 batch_id 不存在或与当前未结清活跃批次不匹配") from None
    except FeedbackFileStorageError:
        raise HTTPException(503, "批次缓存已清除但部分截图清理失败，请重试相同 ack 完成清理") from None
    response.headers["Cache-Control"] = "no-store"
    return result


@feedback_result_router.post(
    "/publish",
    status_code=201,
    response_model=PublishFeedbackResultResponse,
    summary="发布反馈处理结果",
    responses={
        403: {"description": "仅运维平台可以发布反馈处理结果"},
        409: {"description": "目标平台队列中仍存在该 feedback_id 的未确认处理结果"},
        422: {"description": "目标平台无效或驳回状态缺少说明"},
        429: {"description": "目标平台处理结果队列已达到容量上限"},
        503: {"description": "反馈处理结果存储暂不可用"},
    },
)
async def publish_feedback_result(
    body: PublishFeedbackResultRequest, request: Request, response: Response,
    platform: OpsPlatform,
) -> PublishFeedbackResultResponse:
    try:
        result = await request.app.state.feedback_results.publish(**body.model_dump())
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except FeedbackResultDuplicateError as error:
        raise HTTPException(
            409,
            {
                "message": "目标平台队列中仍存在该 feedback_id 尚未确认的处理结果",
                "message_id": error.message_id,
            },
        ) from None
    except FeedbackResultQueueFullError:
        raise HTTPException(429, "目标平台的反馈处理结果队列已达到容量上限") from None
    response.headers["Cache-Control"] = "no-store"
    return result


@feedback_result_router.post(
    "/pull",
    response_model=PullFeedbackResultResponse,
    summary="认领一条反馈处理结果",
    responses={
        204: {"description": "当前平台没有待确认的反馈处理结果"},
        403: {"description": "运维平台不能调用业务子平台结果消费接口"},
        503: {"description": "反馈处理结果存储暂不可用"},
    },
)
async def pull_feedback_result(
    request: Request, response: Response, platform: BusinessPlatform,
):
    delivery = await request.app.state.feedback_results.pull(platform.code)
    if delivery is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return delivery


@feedback_result_router.post(
    "/ack",
    response_model=AcknowledgeFeedbackResultResponse,
    summary="确认反馈处理结果",
    responses={
        403: {"description": "运维平台不能调用业务子平台结果消费接口"},
        409: {"description": "该 message_id 不是当前平台待确认的处理结果"},
        422: {"description": "请求参数不合法"},
        503: {"description": "反馈处理结果存储暂不可用"},
    },
)
async def acknowledge_feedback_result(
    body: AcknowledgeFeedbackResultRequest, request: Request, response: Response,
    platform: BusinessPlatform,
) -> AcknowledgeFeedbackResultResponse:
    try:
        result = await request.app.state.feedback_results.acknowledge(platform.code, body.message_id)
    except FeedbackResultAckConflictError:
        raise HTTPException(409, "该 message_id 不是当前平台待确认的反馈处理结果") from None
    response.headers["Cache-Control"] = "no-store"
    return result
