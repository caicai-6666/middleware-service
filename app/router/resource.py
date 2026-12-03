"""审核附件及用户反馈截图读取入口。"""

from typing import Annotated
import anyio
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from app.router.dependencies import AuthenticatedPlatform, require_platform
from app.service.resource import (
    FILE_ID_PATTERN, FILE_EXTENSION_PATTERN, OpenedResource,
    ResourceForbiddenError, ResourceNotFoundError, ResourceReadError,
)

router = APIRouter(prefix="/resource", tags=["附件资源"], responses={
    401: {"description": "身份缺失、无效或过期"},
    403: {"description": "审核附件仅允许注册中心读取，反馈截图仅允许运维平台读取"},
    404: {"description": "文件不存在、已清理或不是可读取的普通文件"},
    503: {"description": "文件读取服务暂不可用"},
})
PlatformIdentity = Annotated[AuthenticatedPlatform, Depends(require_platform)]
FileId = Annotated[str, Path(pattern=FILE_ID_PATTERN, description="审核消息 file 或反馈 files 中的 file_id，不是业务数据 ID。")]
FileExtension = Annotated[str, Query(pattern=FILE_EXTENSION_PATTERN, description="消息文件引用中的 file_extension，不带点，读取时转为小写。")]
FeedbackFileExtension = Annotated[str, Query(pattern=r"^(?:png|jpg|jpeg|webp|PNG|JPG|JPEG|WEBP)$", description="反馈截图引用中的 file_extension，不带点，仅支持 png、jpg、jpeg、webp，读取时转为小写。")]


class ResourceResponse(StreamingResponse):
    def __init__(self, resource: OpenedResource):
        self._file = resource.file
        async def chunks():
            while chunk := await run_in_threadpool(self._file.read, 1024 * 1024):
                yield chunk
        super().__init__(chunks(), media_type="application/octet-stream", headers={
            "Content-Length": str(resource.size),
            "Content-Disposition": f'attachment; filename="{resource.filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 包括客户端中断和读取失败；避免大文件下载遗留打开的句柄。
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self._file.close)


async def read_resource(request: Request, platform: AuthenticatedPlatform, kind: str,
                        file_id: str, file_extension: str) -> ResourceResponse:
    label = "反馈截图" if kind == "feedback" else "审核附件"
    forbidden_detail = "仅运维平台可以读取反馈截图" if kind == "feedback" else "仅注册中心可以读取审核附件"
    try:
        resource = await request.app.state.resources.open(platform.code, kind, file_id, file_extension)
    except ResourceForbiddenError:
        raise HTTPException(403, forbidden_detail) from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except ResourceNotFoundError:
        raise HTTPException(404, f"{label}不存在或已清理") from None
    except ResourceReadError:
        raise HTTPException(503, f"{label}读取暂不可用") from None
    return ResourceResponse(resource)


@router.get("/ingestion-requests/{file_id}", response_class=ResourceResponse, status_code=200, summary="读取入库审核附件",
            responses={200: {"description": "原始文件二进制", "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
async def read_ingestion_file(request: Request, file_id: FileId, file_extension: FileExtension,
                              platform: PlatformIdentity):
    return await read_resource(request, platform, "ingestion", file_id, file_extension)


@router.get("/deletion-requests/{file_id}", response_class=ResourceResponse, status_code=200, summary="读取历史删除审核附件",
            responses={200: {"description": "原始文件二进制", "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
async def read_deletion_file(request: Request, file_id: FileId, file_extension: FileExtension,
                             platform: PlatformIdentity):
    return await read_resource(request, platform, "deletion", file_id, file_extension)


@router.get("/feedbacks/{file_id}", response_class=ResourceResponse, status_code=200,
            summary="读取用户反馈截图",
            responses={200: {"description": "原始图片二进制", "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
async def read_feedback_file(request: Request, file_id: FileId, file_extension: FeedbackFileExtension,
                             platform: PlatformIdentity):
    return await read_resource(request, platform, "feedback", file_id, file_extension)
