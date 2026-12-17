"""主 Agent 双向异步消息总线（agent-channel）八大 HTTP 接口路由。"""

from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import StreamingResponse

from app.infrastructure.redis_agent_channel import (
    AgentChannelAckNotFoundError,
    AgentChannelFileConflictError,
    AgentChannelFileForbiddenError,
    AgentChannelFileNotFoundError,
    AgentChannelPayloadConflictError,
    AgentChannelQueueFullError,
)
from app.router.dependencies import (
    AuthenticatedPlatform,
    require_agent_channel_app_platform,
    require_agent_channel_file_uploader,
    require_ops_platform,
    require_platform,
)
from app.service.agent_channel import (
    AGENT_FILE_ID_PATTERN,
    AckAgentChannelRequest,
    AckAgentChannelResponse,
    AgentChannelContentTooLargeError,
    AgentChannelTargetForbiddenError,
    AgentChannelTargetNotFoundError,
    PublishToAppRequest,
    PublishToAppResponse,
    PublishToOpsRequest,
    PublishToOpsResponse,
    PullToAppResponse,
    PullToOpsResponse,
    UploadAgentChannelFileResponse,
)
from app.service.agent_channel_file import (
    AgentChannelEmptyFileError,
    AgentChannelFileDiskError,
    AgentChannelFileTooLargeError,
    AgentChannelInvalidMediaTypeError,
    OpenedPdfResource,
)

router = APIRouter(
    prefix="/agent-channel",
    tags=["主 Agent 消息总线"],
    responses={401: {"description": "平台令牌缺失、无效或已过期"}},
)

AnyPlatform = Annotated[AuthenticatedPlatform, Depends(require_platform)]
OpsPlatform = Annotated[AuthenticatedPlatform, Depends(require_ops_platform)]
AppPlatform = Annotated[AuthenticatedPlatform, Depends(require_agent_channel_app_platform)]
FileUploaderPlatform = Annotated[AuthenticatedPlatform, Depends(require_agent_channel_file_uploader)]
ChannelFileId = Annotated[
    str,
    Path(
        pattern=AGENT_FILE_ID_PATTERN,
        description="待下载的临时 PDF 文件唯一标识（由 files/upload 接口生成）。",
    ),
]


class AgentChannelPdfResponse(StreamingResponse):
    """流式返回已授权的临时 PDF 文件，并在响应结束后安全释放文件句柄。"""

    def __init__(self, opened: OpenedPdfResource, *, file_id: str, filename: str, sha256: str):
        self._file = opened.file

        async def chunks():
            while chunk := await run_in_threadpool(self._file.read, 1024 * 1024):
                yield chunk

        encoded_name = quote(filename, safe="")
        super().__init__(
            chunks(),
            media_type="application/pdf",
            headers={
                "Content-Length": str(opened.disk_size),
                "Content-Disposition": f"attachment; filename=\"{file_id}.pdf\"; filename*=UTF-8''{encoded_name}",
                "X-File-Sha256": sha256,
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self._file.close)


@asynccontextmanager
async def _read_single_pdf_upload(request: Request):
    form = None
    try:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "multipart/form-data":
            raise HTTPException(415, "files/upload 只支持 multipart/form-data 请求", headers={"Cache-Control": "no-store"})
        try:
            form = await request.form(max_files=1)
        except StarletteHTTPException as error:
            raise HTTPException(422, error.detail, headers={"Cache-Control": "no-store"}) from None
        items = list(form.multi_items())
        if len(items) != 1 or items[0][0] != "file" or not isinstance(items[0][1], UploadFile):
            raise HTTPException(422, "必须且只能包含单个名为 file 的上传文件字段", headers={"Cache-Control": "no-store"})
        yield items[0][1]
    finally:
        if form is not None:
            await form.close()


_upload_multipart_schema = {
    "type": "object",
    "required": ["file"],
    "properties": {
        "file": {
            "type": "string",
            "format": "binary",
            "description": "待中转的单个 PDF 文件（必须以 .pdf 结尾、Content-Type 为 application/pdf 且以 %PDF- 开头）。",
        }
    },
}


def _map_publish_error(error: Exception) -> HTTPException:
    if isinstance(error, AgentChannelContentTooLargeError):
        return HTTPException(413, str(error), headers={"Cache-Control": "no-store"})
    if isinstance(error, ValueError):
        return HTTPException(422, str(error), headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentChannelTargetNotFoundError):
        return HTTPException(404, "目标平台不存在或未注册", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentChannelTargetForbiddenError):
        return HTTPException(403, "目标平台未获准接入主 Agent 消息总线", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentChannelPayloadConflictError):
        return HTTPException(409, "同一 message_id 已存在不同载荷的消息", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentChannelQueueFullError):
        return HTTPException(503, "主 Agent 消息队列积压已达上限，请稍后重试", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentChannelFileNotFoundError):
        return HTTPException(404, f"引用的临时 PDF 文件不存在或已过期: {error.file_id}", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentChannelFileForbiddenError):
        return HTTPException(403, f"无权绑定其他平台上传的 PDF 文件: {error.file_id}", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentChannelFileConflictError):
        return HTTPException(409, f"临时 PDF 文件已绑定到其他消息: {error.file_id}", headers={"Cache-Control": "no-store"})
    raise error


@router.post(
    "/to-ops/publish",
    status_code=201,
    response_model=PublishToOpsResponse,
    summary="业务应用主 Agent 向运维平台发布消息",
    description="非运维的已注册业务应用调用；根据平台令牌注入可信 source_platform_code，支持双阶段幂等去重及预上传 PDF 附件原子绑定。",
    responses={
        403: {"description": "运维平台、未授权应用或无权绑定他人上传的 PDF"},
        404: {"description": "引用的 attachment_file_ids 中存在不存在或已过期的 file_id"},
        409: {"description": "同一 message_id 载荷不一致，或 file_id 已被其他消息占用"},
        413: {"description": "content UTF-8 字节数超过上限"},
        422: {"description": "字段格式不合法、proposal 缺少 Frontmatter、无附件空正文或附件数超限"},
        503: {"description": "队列积压已达上限或存储不可用"},
    },
)
async def publish_to_ops(
    body: PublishToOpsRequest,
    request: Request,
    response: Response,
    platform: AppPlatform,
) -> PublishToOpsResponse:
    try:
        result = await request.app.state.agent_channel.publish_to_ops(platform.code, body)
    except Exception as error:
        raise _map_publish_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/to-ops/pull",
    response_model=PullToOpsResponse,
    summary="运维平台认领一条上行消息",
    description="仅运维平台调用；优先回收已过期租约，再从上行全局队列头部 FIFO 认领一条消息并分配租约；队列为空返回 204。",
    responses={
        204: {"description": "当前上行队列没有待处理或过期可回收的消息"},
        403: {"description": "仅运维平台可以认领上行消息"},
        503: {"description": "主 Agent 消息队列存储暂不可用"},
    },
)
async def pull_to_ops(
    request: Request,
    response: Response,
    platform: OpsPlatform,
):
    delivery = await request.app.state.agent_channel.pull_to_ops()
    if delivery is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return delivery


@router.post(
    "/to-ops/ack",
    response_model=AckAgentChannelResponse,
    summary="运维平台确认消费上行消息",
    description="仅运维平台调用；确认本地持久化落库（含 PDF 下载）后移除上行在途消息，并清理绑定临时 PDF；去重窗口内重复确认返回 duplicate=true。",
    responses={
        403: {"description": "仅运维平台可以确认上行消息"},
        404: {"description": "message_id 未处于认领中且不在已确认窗口内"},
        422: {"description": "message_id 格式不合法或携带额外字段"},
        503: {"description": "主 Agent 消息队列存储暂不可用"},
    },
)
async def ack_to_ops(
    body: AckAgentChannelRequest,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> AckAgentChannelResponse:
    try:
        result = await request.app.state.agent_channel.ack_to_ops(body.message_id)
    except AgentChannelAckNotFoundError:
        raise HTTPException(404, "message_id 不存在或未处于已认领状态", headers={"Cache-Control": "no-store"}) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/to-app/publish",
    status_code=201,
    response_model=PublishToAppResponse,
    summary="运维平台向指定业务应用主 Agent 发布消息",
    description="仅运维平台调用；向 target_platform_code 专属下行队列投递消息或引用 Guidance，支持双阶段幂等去重及 PDF 附件原子绑定。",
    responses={
        403: {"description": "非运维平台调用、目标平台未获准接入或无权绑定 PDF"},
        404: {"description": "target_platform_code 未注册或引用的 file_id 不存在/已过期"},
        409: {"description": "同一 message_id 载荷不一致，或 file_id 已被其他消息占用"},
        413: {"description": "content UTF-8 字节数超过上限"},
        422: {"description": "target_platform_code 指向运维平台自身、字段不合法、无附件空正文或附件数超限"},
        503: {"description": "队列积压已达上限或存储不可用"},
    },
)
async def publish_to_app(
    body: PublishToAppRequest,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> PublishToAppResponse:
    try:
        result = await request.app.state.agent_channel.publish_to_app(platform.code, body)
    except Exception as error:
        raise _map_publish_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/to-app/pull",
    response_model=PullToAppResponse,
    summary="业务应用认领一条专属下行消息",
    description="非运维的已注册业务应用调用；根据 Bearer 令牌自动定位自身专属队列 to-app:{platform_code} 并 FIFO 认领一条消息；队列为空返回 204。",
    responses={
        204: {"description": "当前应用专属下行队列没有待处理消息"},
        403: {"description": "运维平台或未授权平台不能调用业务应用下行接口"},
        503: {"description": "主 Agent 消息队列存储暂不可用"},
    },
)
async def pull_to_app(
    request: Request,
    response: Response,
    platform: AppPlatform,
):
    delivery = await request.app.state.agent_channel.pull_to_app(platform.code)
    if delivery is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return delivery


@router.post(
    "/to-app/ack",
    response_model=AckAgentChannelResponse,
    summary="业务应用确认消费专属下行消息",
    description="非运维的已注册业务应用调用；严格核验并确认当前应用自身下行队列中的 message_id，清理绑定临时 PDF；去重窗口内重复确认返回 duplicate=true。",
    responses={
        403: {"description": "运维平台或未授权平台不能调用业务应用下行确认接口"},
        404: {"description": "message_id 不属于当前应用队列中处于已认领且未过期的消息"},
        422: {"description": "message_id 格式不合法或携带额外字段"},
        503: {"description": "主 Agent 消息队列存储暂不可用"},
    },
)
async def ack_to_app(
    body: AckAgentChannelRequest,
    request: Request,
    response: Response,
    platform: AppPlatform,
) -> AckAgentChannelResponse:
    try:
        result = await request.app.state.agent_channel.ack_to_app(platform.code, body.message_id)
    except AgentChannelAckNotFoundError:
        raise HTTPException(404, "message_id 不存在、不属于当前应用或未处于已认领状态", headers={"Cache-Control": "no-store"}) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/files/upload",
    status_code=201,
    response_model=UploadAgentChannelFileResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {"schema": _upload_multipart_schema},
            },
        }
    },
    summary="预上传纯 PDF 临时附件",
    description="运维平台与授权业务应用在发布消息前预上传单个 PDF 文件（严格校验 .pdf 扩展名、application/pdf 与 %PDF- 文件头魔数），返回临时 file_id 与 sha256。",
    responses={
        403: {"description": "当前平台未获准接入主 Agent 消息总线"},
        413: {"description": "PDF 文件超过单文件字节上限"},
        415: {"description": "请求非 multipart/form-data 或上传文件不是合法 PDF"},
        422: {"description": "缺失 file 字段、包含多余字段或上传了 0 字节空文件"},
        503: {"description": "临时 PDF 磁盘落盘或 Redis 元数据保存失败"},
    },
)
async def upload_agent_channel_file(
    request: Request,
    response: Response,
    platform: FileUploaderPlatform,
) -> UploadAgentChannelFileResponse:
    try:
        async with _read_single_pdf_upload(request) as upload:
            result = await request.app.state.agent_channel.upload_pdf(platform.code, upload)
    except AgentChannelInvalidMediaTypeError as error:
        raise HTTPException(415, str(error), headers={"Cache-Control": "no-store"}) from None
    except AgentChannelEmptyFileError:
        raise HTTPException(422, "不能上传 0 字节的空 PDF 文件", headers={"Cache-Control": "no-store"}) from None
    except AgentChannelFileTooLargeError:
        raise HTTPException(413, "上传的 PDF 文件超过允许的最大字节数", headers={"Cache-Control": "no-store"}) from None
    except AgentChannelFileDiskError:
        raise HTTPException(503, "临时 PDF 文件暂存失败，请稍后重试", headers={"Cache-Control": "no-store"}) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get(
    "/files/{file_id}",
    response_class=AgentChannelPdfResponse,
    status_code=200,
    summary="下载已授权的临时 PDF 附件",
    description="流式读取临时 PDF 文件；未绑定消息前仅上传方可读，绑定后仅上传方与已绑定的目标消费方可读。",
    responses={
        200: {
            "description": "原始 PDF 文件二进制流（携带 Content-Disposition 与 X-File-Sha256）",
            "content": {
                "application/pdf": {
                    "schema": {
                        "type": "string",
                        "format": "binary",
                        "description": "原始 PDF 二进制文件流。",
                    }
                }
            },
        },
        403: {"description": "无权下载该临时 PDF 文件"},
        404: {"description": "临时 PDF 文件不存在、已确认清理或已过期"},
        422: {"description": "file_id 路径参数格式不合法"},
        503: {"description": "临时 PDF 读取或元数据服务暂不可用"},
    },
)
async def download_agent_channel_file(
    file_id: ChannelFileId,
    request: Request,
    platform: AnyPlatform,
) -> AgentChannelPdfResponse:
    try:
        opened, meta = await request.app.state.agent_channel.open_pdf(platform.code, file_id)
    except FileNotFoundError:
        raise HTTPException(404, "临时 PDF 文件不存在或已过期", headers={"Cache-Control": "no-store"}) from None
    except PermissionError:
        raise HTTPException(403, "当前平台无权下载该临时 PDF 文件", headers={"Cache-Control": "no-store"}) from None
    except AgentChannelFileDiskError:
        raise HTTPException(503, "临时 PDF 读取暂不可用", headers={"Cache-Control": "no-store"}) from None
    return AgentChannelPdfResponse(
        opened,
        file_id=file_id,
        filename=meta["filename"],
        sha256=meta["sha256"],
    )
