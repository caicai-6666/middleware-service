"""创意园与运维平台双向 Redis FIFO 提审及处理结果业务服务。"""

from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict,
    Field, StrictStr, field_validator, model_validator,
)

from app.infrastructure.redis_idea_submission import (
    RedisIdeaFifoQueueStore,
    encode_result_dedup_key,
    encode_submission_dedup_key,
)

MAX_VERSION_MARKDOWN_BYTES = 200 * 1024
MAX_TOTAL_MARKDOWN_BYTES = 2 * 1024 * 1024

IdeaSubmissionResultStatus = Literal["returned", "rejected", "adopted_landing", "landed"]


def _reject_numeric_timestamp(value):
    # 拒绝整数、浮点时间戳或布尔值被隐式转换为 UTC datetime。
    if isinstance(value, (int, float, bool)):
        raise ValueError("时间字段必须为带时区的 ISO-8601 时间字符串，不能为数字或布尔值。")
    return value


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("字段不能仅包含空白字符。")
    return value


def _parse_unix_timestamp(raw: str) -> datetime:
    epoch = Decimal(raw)
    seconds = int(epoch)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=int((epoch - seconds) * 1000000))


def _deadline_ms_to_utc(deadline_ms: int) -> datetime:
    seconds, milliseconds = divmod(deadline_ms, 1000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=milliseconds * 1000)


StrictAwareDatetime = Annotated[AwareDatetime, BeforeValidator(_reject_numeric_timestamp)]
IdeaSubmissionDepartment = Annotated[
    StrictStr,
    Field(min_length=1, description="用户所属部门名称，非空且不能仅包含空白。"),
    AfterValidator(_require_non_blank),
]


class IdeaSubmissionUser(BaseModel):
    model_config = ConfigDict(extra="forbid")

    userid: StrictStr = Field(min_length=1, max_length=128, description="用户全局唯一标识，1～128 字符，非空且不能仅包含空白。")
    username: StrictStr = Field(min_length=1, max_length=200, description="用户展示名称，1～200 字符，非空且不能仅包含空白。")
    departments: list[IdeaSubmissionDepartment] = Field(
        default_factory=list, strict=True,
        description="用户所属部门名称列表，可为空数组；每个元素必须为非空白字符串。",
    )

    @field_validator("userid", "username")
    @classmethod
    def check_non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class IdeaSubmissionVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_no: int = Field(ge=1, strict=True, description="版本号，严格正整数（>= 1）。")
    change_summary: StrictStr = Field(default="", max_length=1000, description="版本变更摘要，最多 1000 字符，默认为空字符串。")
    markdown_content: StrictStr = Field(
        min_length=1,
        description="该版本的 Markdown 正文，非空白；单版 UTF-8 字节数不超过 200 KiB。",
    )
    sha256: StrictStr = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="markdown_content 的 64 位小写十六进制 SHA-256 摘要（^[0-9a-f]{64}$）。",
    )
    created_at: StrictAwareDatetime = Field(description="该版本的创建时间（ISO-8601），必须包含时区信息。")

    @field_validator("markdown_content")
    @classmethod
    def validate_markdown(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("markdown_content 不能仅包含空白字符。")
        if len(value.encode("utf-8")) > MAX_VERSION_MARKDOWN_BYTES:
            raise ValueError(f"单版 markdown_content UTF-8 字节大小不能超过 {MAX_VERSION_MARKDOWN_BYTES} 字节（200 KiB）。")
        return value


class PublishIdeaSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    submission_id: StrictStr = Field(min_length=1, max_length=64, description="提审包全局唯一标识，1～64 字符，非空白，同时作为上行队列去重键。")
    idea_id: StrictStr = Field(min_length=1, max_length=64, description="所属创意唯一标识，1～64 字符，非空白。")
    title: StrictStr = Field(min_length=1, max_length=200, description="创意标题，1～200 字符，非空白。")
    summary: StrictStr = Field(default="", max_length=1000, description="创意简介，最多 1000 字符，默认为空字符串。")
    owner: IdeaSubmissionUser = Field(description="创意主理人信息快照。")
    contributors: list[IdeaSubmissionUser] = Field(default_factory=list, strict=True, description="联合共创成员列表，可为空数组。")
    first_published_at: StrictAwareDatetime | None = Field(default=None, description="首次公开时间（ISO-8601，必须带时区）；未公开过可为 null。")
    submitted_at: StrictAwareDatetime = Field(description="本次提审时间（ISO-8601），必须包含时区信息。")
    previous_version_no: int = Field(ge=0, strict=True, description="前次已提交最大版本号；首次提审为 0。")
    from_version_no: int = Field(ge=1, strict=True, description="本次提审起始版本号（>= 1 且严格大于 previous_version_no）。")
    to_version_no: int = Field(ge=1, strict=True, description="本次提审结束版本号（>= from_version_no）。")
    submission_note: StrictStr = Field(default="", max_length=2000, description="提审附言说明，最多 2000 字符，默认为空字符串。")
    versions: list[IdeaSubmissionVersion] = Field(
        min_length=1, strict=True,
        description="本次打包提交的版本列表，非空；版本号必须严格连续覆盖 from_version_no..to_version_no，整包 Markdown 总计不超过 2 MiB。",
    )

    @field_validator("submission_id", "idea_id", "title")
    @classmethod
    def check_non_blank(cls, value: str) -> str:
        return _require_non_blank(value)

    @model_validator(mode="after")
    def validate_versions_and_total_bytes(self):
        if self.previous_version_no >= self.from_version_no:
            raise ValueError("from_version_no 必须严格大于 previous_version_no。")
        if self.to_version_no < self.from_version_no:
            raise ValueError("to_version_no 不能小于 from_version_no。")
        expected_versions = list(range(self.from_version_no, self.to_version_no + 1))
        actual_versions = [item.version_no for item in self.versions]
        if actual_versions != expected_versions:
            raise ValueError("versions 的版本号序列必须严格递增连续覆盖 from_version_no..to_version_no。")
        total_bytes = sum(len(item.markdown_content.encode("utf-8")) for item in self.versions)
        if total_bytes > MAX_TOTAL_MARKDOWN_BYTES:
            raise ValueError(f"整包所有版本 markdown_content UTF-8 总字节数不能超过 {MAX_TOTAL_MARKDOWN_BYTES} 字节（2 MiB）。")
        return self


class IdeaSubmissionMessage(PublishIdeaSubmissionRequest):
    message_id: StrictStr = Field(description="中间件生成的提审消息唯一标识，确认时原样提交。")
    created_at: datetime = Field(description="提审包写入 Redis 队列时的服务端 UTC 时间。")


class PublishIdeaSubmissionResponse(BaseModel):
    message_id: str = Field(description="本次发布生成的提审消息唯一标识。")
    status: Literal["published"] = Field(default="published", description="提审包已成功写入上行 FIFO 队列。")
    submission_id: str = Field(description="本次提审包的全局唯一标识。")
    created_at: datetime = Field(description="提审包写入 Redis 队列时的服务端 UTC 时间。")


class PullIdeaSubmissionResponse(BaseModel):
    message: IdeaSubmissionMessage = Field(description="本次认领到的待处理提审包；未确认前重复 pull 返回同一条并续期租约。")
    lease_expires_at: datetime = Field(description="当前认领租约的 UTC 截止时间；到期前重复 pull 会延长租约，到期自动回队头。")


class PublishIdeaSubmissionResultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    submission_id: StrictStr = Field(min_length=1, max_length=64, description="对应的原提审包唯一标识，1～64 字符，非空白。")
    idea_id: StrictStr = Field(min_length=1, max_length=64, description="对应的创意唯一标识，1～64 字符，非空白。")
    status: IdeaSubmissionResultStatus = Field(description="运维处理状态：returned（退回补充）、rejected（不予采纳）、adopted_landing（已采纳落地中）、landed（已正式落地）。")
    reason: StrictStr = Field(default="", max_length=2000, description="处理意见或说明，最多 2000 字符；status 为 returned 或 rejected 时必须为非空白字符串。")
    reviewer: StrictStr = Field(min_length=1, max_length=200, description="处理人员或运维评审标识，1～200 字符，非空白。")
    external_ref: StrictStr | None = Field(default=None, max_length=128, description="可选的运维工单或需求编号，最多 128 字符；无关联编号时可省略或传 null。")
    decided_at: StrictAwareDatetime = Field(description="处理决定时间戳（ISO-8601），必须包含时区信息。")

    @field_validator("submission_id", "idea_id", "reviewer")
    @classmethod
    def check_non_blank(cls, value: str) -> str:
        return _require_non_blank(value)

    @model_validator(mode="after")
    def require_negative_reason(self):
        if self.status in ("returned", "rejected") and not self.reason.strip():
            raise ValueError("status 为 returned 或 rejected 时必须填写非空白的 reason 说明原因。")
        return self


class IdeaSubmissionResultMessage(BaseModel):
    message_id: str = Field(description="中间件生成的结果消息唯一标识，确认时原样提交。")
    submission_id: str = Field(description="对应的原提审包唯一标识。")
    idea_id: str = Field(description="对应的创意唯一标识。")
    status: IdeaSubmissionResultStatus = Field(description="运维处理状态：returned、rejected、adopted_landing 或 landed。")
    reason: str = Field(description="处理意见或说明；退回或拒绝状态必为非空白。")
    reviewer: str = Field(description="处理人员或运维评审标识。")
    external_ref: str | None = Field(default=None, description="可选的运维工单或需求编号；未提供时为 null。")
    decided_at: datetime = Field(description="处理决定时间戳（带时区）。")
    created_at: datetime = Field(description="处理结果写入 Redis 队列时的服务端 UTC 时间。")


class PublishIdeaSubmissionResultResponse(BaseModel):
    message_id: str = Field(description="本次发布生成的结果消息唯一标识。")
    status: Literal["published"] = Field(default="published", description="处理结果已写入下行 FIFO 队列。")
    message: IdeaSubmissionResultMessage = Field(description="已入队的完整处理结果消息。")


class PullIdeaSubmissionResultResponse(BaseModel):
    message: IdeaSubmissionResultMessage = Field(description="本次认领到的待消费运维处理结果；未确认前重复 pull 返回同一条并续期租约。")
    lease_expires_at: datetime = Field(description="当前认领租约的 UTC 截止时间；到期前重复 pull 会延长租约，到期自动回队头。")


class AcknowledgeIdeaMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: StrictStr = Field(min_length=1, max_length=128, description="已认领并完成本地处理的消息唯一标识，1～128 字符，非空白。")

    @field_validator("message_id")
    @classmethod
    def check_non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class AcknowledgeIdeaMessageResponse(BaseModel):
    message_id: str = Field(description="已确认移除的消息唯一标识。")
    status: Literal["acknowledged"] = Field(default="acknowledged", description="消息已确认消费并从队列移除。")
    duplicate: bool = Field(description="是否为回执保留期内对同一 message_id 的重复确认。")


class IdeaSubmissionService:
    """上行创意提审包 FIFO 队列服务（idea-garden 发布，ops-platform 消费）。"""

    def __init__(
        self,
        store: RedisIdeaFifoQueueStore,
        platforms: Mapping[str, object],
        *,
        ops_platform_code: str = "ops-platform",
    ):
        self._store = store
        self._platforms = platforms
        self._ops_platform_code = ops_platform_code

    async def publish(self, request_body: PublishIdeaSubmissionRequest) -> PublishIdeaSubmissionResponse:
        if self._ops_platform_code not in self._platforms:
            raise ValueError(f"目标消费运维平台 {self._ops_platform_code!r} 未在平台配置中启用。")
        message_id = uuid4().hex
        payload = {**request_body.model_dump(mode="json"), "message_id": message_id}
        timestamp_unix = await self._store.publish(
            encode_submission_dedup_key(request_body.submission_id),
            message_id,
            json.dumps(payload, ensure_ascii=False),
        )
        return PublishIdeaSubmissionResponse(
            message_id=message_id,
            submission_id=request_body.submission_id,
            created_at=_parse_unix_timestamp(timestamp_unix),
        )

    async def pull(self) -> PullIdeaSubmissionResponse | None:
        delivery = await self._store.pull()
        if delivery is None:
            return None
        payload_json, timestamp_unix, deadline_ms = delivery
        data = json.loads(payload_json)
        data["created_at"] = _parse_unix_timestamp(timestamp_unix)
        return PullIdeaSubmissionResponse(
            message=IdeaSubmissionMessage.model_validate(data),
            lease_expires_at=_deadline_ms_to_utc(deadline_ms),
        )

    async def acknowledge(self, message_id: str) -> AcknowledgeIdeaMessageResponse:
        duplicate = await self._store.ack(message_id)
        return AcknowledgeIdeaMessageResponse(message_id=message_id, duplicate=duplicate)


class IdeaSubmissionResultService:
    """下行创意处理结果 FIFO 队列服务（ops-platform 发布，idea-garden 消费）。"""

    def __init__(
        self,
        store: RedisIdeaFifoQueueStore,
        platforms: Mapping[str, object],
        *,
        source_platform_code: str = "idea-garden",
    ):
        self._store = store
        self._platforms = platforms
        self._source_platform_code = source_platform_code

    async def publish(self, request_body: PublishIdeaSubmissionResultRequest) -> PublishIdeaSubmissionResultResponse:
        if self._source_platform_code not in self._platforms:
            raise ValueError(f"目标消费平台 {self._source_platform_code!r} 未在平台配置中启用。")
        message_id = uuid4().hex
        payload = {**request_body.model_dump(mode="json"), "message_id": message_id}
        timestamp_unix = await self._store.publish(
            encode_result_dedup_key(request_body.submission_id, request_body.status),
            message_id,
            json.dumps(payload, ensure_ascii=False),
        )
        message = IdeaSubmissionResultMessage(
            message_id=message_id,
            submission_id=request_body.submission_id,
            idea_id=request_body.idea_id,
            status=request_body.status,
            reason=request_body.reason,
            reviewer=request_body.reviewer,
            external_ref=request_body.external_ref,
            decided_at=request_body.decided_at,
            created_at=_parse_unix_timestamp(timestamp_unix),
        )
        return PublishIdeaSubmissionResultResponse(message_id=message_id, message=message)

    async def pull(self) -> PullIdeaSubmissionResultResponse | None:
        delivery = await self._store.pull()
        if delivery is None:
            return None
        payload_json, timestamp_unix, deadline_ms = delivery
        data = json.loads(payload_json)
        data["created_at"] = _parse_unix_timestamp(timestamp_unix)
        return PullIdeaSubmissionResultResponse(
            message=IdeaSubmissionResultMessage.model_validate(data),
            lease_expires_at=_deadline_ms_to_utc(deadline_ms),
        )

    async def acknowledge(self, message_id: str) -> AcknowledgeIdeaMessageResponse:
        duplicate = await self._store.ack(message_id)
        return AcknowledgeIdeaMessageResponse(message_id=message_id, duplicate=duplicate)
