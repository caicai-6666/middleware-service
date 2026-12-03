"""用户反馈批次收集与反馈处理结果队列业务服务。"""

from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from app.infrastructure.redis_feedback import (
    FeedbackBatchFullError, FeedbackChannelClosedError,
    FeedbackDuplicateUserSubmissionError, FeedbackRequestConflictError,
    RedisFeedbackResultStore, RedisFeedbackStore,
)
from app.service.feedback_file import FeedbackFileReference, FeedbackFileStore

FeedbackCategory = Literal["bug", "feature", "data_issue"]
FeedbackResultStatus = Literal["resolved", "rejected", "deferred"]


class FeedbackChannelStateResponse(BaseModel):
    enabled: bool = Field(description="操作后反馈接收通道是否处于开启状态。")
    batch_id: str | None = Field(description="当前未结清的活跃批次标识；关闭状态下无未结清批次时为 null。")
    changed: bool = Field(description="本次开关操作是否实际改变了通道状态；重复设置相同状态时为 false。")
    created_at: datetime | None = Field(description="当前活跃批次的创建时间（UTC）；无活跃批次时为 null。")
    updated_at: datetime | None = Field(description="通道状态最近一次变更时间（UTC）；尚未开启过时为 null。")


class FeedbackChannelStatusResponse(BaseModel):
    enabled: bool = Field(description="当前全局反馈接收通道是否开启。")
    batch_id: str | None = Field(description="当前未结清活跃批次标识；无活跃批次时为 null。")
    created_at: datetime | None = Field(description="当前活跃批次的创建时间（UTC）；无活跃批次时为 null。")
    updated_at: datetime | None = Field(description="通道状态最近一次变更时间（UTC）；尚未开启过时为 null。")
    has_submitted: bool | None = Field(default=None, description="仅当传入 userid 查询参数时返回，表示该用户在当前活跃批次及当前平台下是否已提交过反馈；未传 userid 时为 null。")
    feedback_id: str | None = Field(default=None, description="当传入 userid 且当前批次当前平台已提交时返回对应反馈标识；其余情况为 null。")


class FeedbackItem(BaseModel):
    feedback_id: str = Field(description="中间件生成的全局唯一反馈标识。")
    batch_id: str = Field(description="所属收集批次标识。")
    source_platform_code: str = Field(description="提交该反馈的业务子平台代号，来自有效平台令牌。")
    userid: str = Field(description="提交反馈的用户唯一标识。")
    page_url: str = Field(description="触发反馈时的前端路由或页面路径。")
    page_title: str | None = Field(default=None, description="页面标题；未提供时为 null。")
    category: FeedbackCategory = Field(description="反馈分类：bug（功能异常）、feature（需求建议）、data_issue（数据/内容异常）。")
    description: str = Field(description="问题描述正文。")
    suggestion: str | None = Field(default=None, description="改进建议；未提供时为 null。")
    request_id: str | None = Field(default=None, description="调用端提供的幂等重试标识；未提供时为 null。")
    files: list[FeedbackFileReference] = Field(default_factory=list, description="反馈截图引用列表；无截图时为空数组。")
    created_at: datetime = Field(description="反馈写入 Redis 时的服务端 UTC 时间。")


class PublishFeedbackResponse(BaseModel):
    status: Literal["published"] = Field(default="published", description="反馈已成功进入当前活跃批次暂存。")
    duplicate: bool = Field(description="是否为同一 request_id 且内容一致的幂等重试；为 true 时返回原记录。")
    feedback: FeedbackItem = Field(description="已暂存的完整反馈记录及中间件生成的元数据。")


class PullFeedbackBatchResponse(BaseModel):
    batch_id: str = Field(description="当前未结清活跃批次标识。")
    enabled: bool = Field(description="当前反馈接收通道是否仍处于开启状态。")
    created_at: datetime = Field(description="当前活跃批次的创建时间（UTC）。")
    updated_at: datetime = Field(description="当前通道最近一次变更时间（UTC）。")
    total_count: int = Field(description="本次返回范围下的反馈总条数。")
    platform_counts: dict[str, int] = Field(description="按来源平台代号统计的反馈数量映射。")
    platforms: dict[str, list[FeedbackItem]] = Field(description="按 source_platform_code 分组的反馈列表，组内按提交先后顺序排列。")


class AcknowledgeFeedbackBatchResponse(BaseModel):
    batch_id: str = Field(description="已结清并清理的批次标识。")
    status: Literal["acknowledged"] = Field(default="acknowledged", description="批次缓存、唯一性索引及对应截图已确认清理完成。")
    duplicate: bool = Field(description="是否为回执保留期内对同一批次的重复结批确认。")
    deleted_feedback_count: int = Field(description="本次结批清理的反馈条数。")
    deleted_file_count: int = Field(description="本次结批关联清理的截图文件数量。")


class FeedbackResultMessage(BaseModel):
    message_id: str = Field(description="中间件生成的结果消息唯一标识，确认时原样提交。")
    target_platform_code: str = Field(description="接收本处理结果的目标业务子平台代号。")
    feedback_id: str = Field(description="对应的原用户反馈唯一标识。")
    userid: str = Field(description="原提交反馈的用户唯一标识。")
    status: FeedbackResultStatus = Field(description="反馈处理结果状态：resolved（已修复）、rejected（驳回）、deferred（本轮暂缓）。")
    description: str = Field(description="处理结果反馈说明；status 为 rejected 时为非空驳回原因，其他状态可为空字符串。")
    created_at: datetime = Field(description="处理结果写入 Redis 队列时的服务端 UTC 时间。")


class PublishFeedbackResultResponse(BaseModel):
    message_id: str = Field(description="本次投递生成的处理结果消息唯一标识。")
    status: Literal["published"] = Field(default="published", description="处理结果已写入目标子平台 FIFO 队列。")
    message: FeedbackResultMessage = Field(description="已入队的完整处理结果消息。")


class PullFeedbackResultResponse(BaseModel):
    message: FeedbackResultMessage = Field(description="本次认领到的待处理反馈结果；未确认前重复 pull 返回同一条并续租。")
    lease_expires_at: datetime = Field(description="当前认领租约的 UTC 截止时间；到期前重复 pull 会延长租约。")


class AcknowledgeFeedbackResultResponse(BaseModel):
    message_id: str = Field(description="已确认移除的处理结果消息唯一标识。")
    status: Literal["acknowledged"] = Field(default="acknowledged", description="目标子平台已确认接收该处理结果并从队列移除。")
    duplicate: bool = Field(description="是否为回执保留期内对同一 message_id 的重复确认。")


def _parse_unix_timestamp(raw: str) -> datetime:
    epoch = Decimal(raw)
    seconds = int(epoch)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=int((epoch - seconds) * 1000000))


def _parse_optional_timestamp(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return _parse_unix_timestamp(raw)


def _decode_feedback_item(encoded: str) -> FeedbackItem:
    saved = json.loads(encoded)
    saved["created_at"] = _parse_unix_timestamp(saved.pop("created_at_unix"))
    # Lua cjson 会把空 table 编码为对象，统一归一化为空数组。
    if not isinstance(saved.get("files"), list):
        saved["files"] = []
    return FeedbackItem(**saved)


def _decode_result_message(encoded: str) -> FeedbackResultMessage:
    saved = json.loads(encoded)
    saved["created_at"] = _parse_unix_timestamp(saved.pop("created_at_unix"))
    return FeedbackResultMessage(**saved)


class FeedbackService:
    """上行反馈通道开关、按平台批次收集与结批清理服务。"""

    def __init__(self, store: RedisFeedbackStore, platforms: Mapping[str, object],
                 files: FeedbackFileStore | None = None):
        self._store = store
        self._platforms = platforms
        self.files = files if files is not None else FeedbackFileStore()

    async def switch_channel(self, enabled: bool) -> FeedbackChannelStateResponse:
        state = await self._store.switch_channel(enabled, uuid4().hex)
        return FeedbackChannelStateResponse(
            enabled=state.enabled,
            batch_id=state.batch_id,
            changed=state.changed,
            created_at=_parse_optional_timestamp(state.created_at_unix),
            updated_at=_parse_optional_timestamp(state.updated_at_unix),
        )

    async def channel_status(self, platform_code: str, userid: str | None = None) -> FeedbackChannelStatusResponse:
        scope_key = json.dumps([platform_code, userid], separators=(",", ":")) if userid is not None else ""
        status = await self._store.channel_status(scope_key)
        has_submitted: bool | None = None
        submitted_id: str | None = None
        if userid is not None:
            has_submitted = bool(status.submitted_feedback_id)
            submitted_id = status.submitted_feedback_id
        return FeedbackChannelStatusResponse(
            enabled=status.enabled,
            batch_id=status.batch_id,
            created_at=_parse_optional_timestamp(status.created_at_unix),
            updated_at=_parse_optional_timestamp(status.updated_at_unix),
            has_submitted=has_submitted,
            feedback_id=submitted_id,
        )

    async def publish(self, source_platform_code: str, *, userid: str, page_url: str,
                      page_title: str | None, category: FeedbackCategory, description: str,
                      suggestion: str | None = None, request_id: str | None = None,
                      uploads: list[UploadFile] | None = None,
                      file_extensions: list[str] | None = None) -> PublishFeedbackResponse:
        # 必须在任何附件落盘之前拦截关闭状态，避免无效请求产生磁盘写入。
        if not await self._store.is_channel_open():
            raise FeedbackChannelClosedError()
        saved_files = await self.files.save(uploads or [], file_extensions or [])
        references = [item.reference for item in saved_files]
        identity = {
            "userid": userid,
            "page_url": page_url,
            "page_title": page_title,
            "category": category,
            "description": description,
            "suggestion": suggestion,
            "files": [[item.reference.file_extension, item.sha256] for item in saved_files],
        }
        fingerprint = hashlib.sha256(
            json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        user_scope_key = json.dumps([source_platform_code, userid], separators=(",", ":"))
        request_scope_key = json.dumps([source_platform_code, request_id], separators=(",", ":")) if request_id else ""
        payload = {
            "feedback_id": uuid4().hex,
            "source_platform_code": source_platform_code,
            "userid": userid,
            "page_url": page_url,
            "page_title": page_title,
            "category": category,
            "description": description,
            "suggestion": suggestion,
            "request_id": request_id,
        }
        if references:
            payload["files"] = [item.model_dump() for item in references]
        try:
            created, encoded = await self._store.publish_feedback(
                user_scope_key=user_scope_key,
                request_scope_key=request_scope_key,
                fingerprint=fingerprint,
                feedback_id=payload["feedback_id"],
                payload_json=json.dumps(payload, ensure_ascii=False),
            )
        except (
            FeedbackChannelClosedError,
            FeedbackDuplicateUserSubmissionError,
            FeedbackRequestConflictError,
            FeedbackBatchFullError,
        ):
            await self.files.delete(references)
            raise
        if not created:
            # 幂等命中已存在记录时，回收本次多余上传的截图副本。
            await self.files.delete(references)
        return PublishFeedbackResponse(duplicate=not created, feedback=_decode_feedback_item(encoded))

    async def pull_batch(self, platform_code: str | None = None) -> PullFeedbackBatchResponse | None:
        if platform_code is not None and platform_code not in self._platforms:
            raise ValueError("platform_code 必须为配置中的平台代号")
        batch = await self._store.pull_batch()
        if batch is None:
            return None
        grouped: dict[str, list[FeedbackItem]] = {}
        for raw in batch.payloads:
            item = _decode_feedback_item(raw)
            if platform_code is not None and item.source_platform_code != platform_code:
                continue
            grouped.setdefault(item.source_platform_code, []).append(item)
        if platform_code is not None and platform_code not in grouped:
            grouped[platform_code] = []
        platform_counts = {code: len(items) for code, items in grouped.items()}
        return PullFeedbackBatchResponse(
            batch_id=batch.batch_id,
            enabled=batch.enabled,
            created_at=_parse_unix_timestamp(batch.created_at_unix),
            updated_at=_parse_unix_timestamp(batch.updated_at_unix),
            total_count=sum(platform_counts.values()),
            platform_counts=platform_counts,
            platforms=grouped,
        )

    async def ack_batch(self, batch_id: str) -> AcknowledgeFeedbackBatchResponse:
        record = await self._store.ack_batch(batch_id)
        file_refs = [FeedbackFileReference(**item) for item in json.loads(record.files_json)]
        # 先原子清理 Redis 批次索引再删磁盘附件；若删除中断可重试相同 ack 补删。
        await self.files.delete(file_refs)
        return AcknowledgeFeedbackBatchResponse(
            batch_id=batch_id,
            duplicate=record.duplicate,
            deleted_feedback_count=record.deleted_feedback_count,
            deleted_file_count=len(file_refs),
        )


class FeedbackResultService:
    """下行反馈处理结果标准 FIFO 队列服务。"""

    def __init__(self, store: RedisFeedbackResultStore, platforms: Mapping[str, object],
                 ops_platform_code: str = "ops-platform"):
        self._store = store
        self._platforms = platforms
        self._ops_platform_code = ops_platform_code

    async def publish(self, target_platform_code: str, *, feedback_id: str, userid: str,
                      status: FeedbackResultStatus, description: str) -> PublishFeedbackResultResponse:
        if target_platform_code not in self._platforms or target_platform_code == self._ops_platform_code:
            raise ValueError("target_platform_code 必须为配置中的业务子平台代号，且不能为运维平台自身")
        if status == "rejected" and not description.strip():
            raise ValueError("status 为 rejected 时必须填写非空白的 description 说明驳回原因")
        message_id = uuid4().hex
        payload = {
            "message_id": message_id,
            "target_platform_code": target_platform_code,
            "feedback_id": feedback_id,
            "userid": userid,
            "status": status,
            "description": description,
        }
        encoded = await self._store.publish_result(
            target_platform_code, feedback_id, message_id, json.dumps(payload, ensure_ascii=False),
        )
        return PublishFeedbackResultResponse(message_id=message_id, message=_decode_result_message(encoded))

    async def pull(self, platform_code: str) -> PullFeedbackResultResponse | None:
        delivery = await self._store.pull_result(platform_code)
        if delivery is None:
            return None
        encoded, deadline = delivery
        seconds, milliseconds = divmod(deadline, 1000)
        expires_at = datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=milliseconds * 1000)
        return PullFeedbackResultResponse(message=_decode_result_message(encoded), lease_expires_at=expires_at)

    async def acknowledge(self, platform_code: str, message_id: str) -> AcknowledgeFeedbackResultResponse:
        duplicate = await self._store.ack_result(platform_code, message_id)
        return AcknowledgeFeedbackResultResponse(message_id=message_id, duplicate=duplicate)
