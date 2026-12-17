"""主 Agent 双向异步消息总线（agent-channel）业务模型、消息流转与清理服务。"""

import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
import re
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime, BaseModel, BeforeValidator, ConfigDict,
    Field, StrictStr, field_validator, model_validator,
)
from starlette.datastructures import UploadFile

from app.config.agent_channel import AgentChannelSettings
from app.infrastructure.redis_agent_channel import (
    AgentChannelStorageUnavailableError,
    RedisAgentChannelStore,
)
from app.service.agent_channel_file import (
    AgentChannelFileDiskError,
    AgentChannelFileStore,
    OpenedPdfResource,
)
from app.service.user import PlatformCode

logger = logging.getLogger(__name__)

AGENT_MESSAGE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$"
AGENT_FILE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"

AgentMessageType = Literal["message", "proposal"]


def _reject_numeric_timestamp(value):
    # 拒绝整数、浮点时间戳或布尔值被隐式转为 UTC datetime。
    if isinstance(value, (int, float, bool)):
        raise ValueError("时间字段必须为带时区的 ISO-8601 时间字符串，不能为数字或布尔值。")
    return value


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("字段不能仅包含空白字符。")
    return value


def _has_markdown_frontmatter(content: str) -> bool:
    """只校验 proposal 是否具备 --- 边界的非空 Frontmatter，不解析或改写上层业务语义。"""
    lines = content.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    has_body = False
    for line in lines[1:]:
        if line.strip() == "---":
            return has_body
        if line.strip():
            has_body = True
    return False


def _parse_unix_timestamp(raw: str) -> datetime:
    epoch = Decimal(raw)
    seconds = int(epoch)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=int((epoch - seconds) * 1000000))


def _deadline_ms_to_utc(deadline_ms: int) -> datetime:
    seconds, milliseconds = divmod(deadline_ms, 1000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=milliseconds * 1000)


StrictAwareDatetime = Annotated[AwareDatetime, BeforeValidator(_reject_numeric_timestamp)]
AgentFileId = Annotated[
    StrictStr,
    Field(
        pattern=AGENT_FILE_ID_PATTERN,
        description="预上传临时 PDF 文件的唯一标识（由 files/upload 接口返回）。",
    ),
]


class AgentChannelContentTooLargeError(Exception):
    """消息 content 正文超过允许的 UTF-8 字节上限（HTTP 413）。"""


class AgentChannelTargetNotFoundError(Exception):
    """下行目标平台未在平台白名单中注册（HTTP 404）。"""


class AgentChannelTargetForbiddenError(Exception):
    """下行目标平台未在当前总线允许接入的白名单内（HTTP 403）。"""


class AgentChannelAttachment(BaseModel):
    file_id: str = Field(description="临时 PDF 文件唯一标识。")
    filename: str = Field(description="经安全清洗后的原始 PDF 文件名。")
    mime_type: Literal["application/pdf"] = Field(description="附件媒体类型，固定为 application/pdf。")
    size_bytes: int = Field(description="附件字节大小。")
    sha256: str = Field(description="附件完整内容的小写 64 位 SHA-256 摘要。")


class AgentChannelSender(BaseModel):
    model_config = ConfigDict(extra="forbid")

    userid: StrictStr = Field(min_length=1, max_length=128, description="发送方操作人唯一标识，1～128 字符，非空且不能仅包含空白。")
    username: StrictStr = Field(min_length=1, max_length=200, description="发送方操作人展示名称，1～200 字符，非空且不能仅包含空白。")

    @field_validator("userid", "username")
    @classmethod
    def check_non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class PublishToOpsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: StrictStr = Field(
        pattern=AGENT_MESSAGE_ID_PATTERN,
        description="发送方预先生成的全局唯一消息标识，长度 8～128，匹配 ^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$。",
    )
    message_type: AgentMessageType = Field(description="消息类型枚举：message（常规对话/汇报）或 proposal（正式方案/资源申请）。")
    content: StrictStr = Field(
        description="Markdown 消息正文；proposal 必须去空白非空且以 --- Frontmatter 块开头；message 在无附件时必须去空白非空，有附件时允许空字符串。",
    )
    attachment_file_ids: list[AgentFileId] = Field(
        default_factory=list,
        strict=True,
        description="预上传并绑定的临时 PDF file_id 列表，默认为空数组，不允许重复。",
    )
    reply_to_message_id: StrictStr | None = Field(
        default=None,
        pattern=AGENT_MESSAGE_ID_PATTERN,
        description="可选，被引用的历史消息 message_id（仅校验格式后原样透传）；不引用时省略或传 null。",
    )
    sent_at: StrictAwareDatetime = Field(description="发送方生成的带时区 ISO-8601 时间戳。")

    @field_validator("attachment_file_ids")
    @classmethod
    def reject_duplicate_files(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("attachment_file_ids 不能包含重复的 file_id。")
        return value

    @model_validator(mode="after")
    def validate_content_rules(self):
        if self.message_type == "proposal":
            if not self.content.strip() or not _has_markdown_frontmatter(self.content):
                raise ValueError("proposal 类型消息的 content 必须去空白非空且以有效的 Markdown Frontmatter（---）开头。")
        elif not self.attachment_file_ids and not self.content.strip():
            raise ValueError("无 PDF 附件时，content 不能为空或纯空白。")
        return self


class PublishToOpsResponse(BaseModel):
    message_id: str = Field(description="全局唯一消息标识。")
    source_platform_code: str = Field(description="由平台令牌解析注入的可信来源平台代号。")
    seq: int = Field(description="该消息在上行队列中的单调递增整数序号。")
    status: Literal["published"] = Field(default="published", description="消息入队状态，固定为 published。")
    duplicate: bool = Field(description="是否为同 message_id 与相同载荷的幂等重投。")
    attachment_count: int = Field(description="本次消息随附并成功绑定的 PDF 附件数量。")
    created_at: datetime = Field(description="消息写入上行队列时的服务端 UTC 时间。")


class ToOpsMessage(BaseModel):
    message_id: str = Field(description="全局唯一消息标识。")
    source_platform_code: str = Field(description="消息发送方业务应用代号（由平台令牌解析注入）。")
    seq: int = Field(description="上行队列分配的单调递增整数序号。")
    message_type: AgentMessageType = Field(description="消息类型：message 或 proposal。")
    content: str = Field(description="Markdown 正文（原样透传）。")
    attachments: list[AgentChannelAttachment] = Field(default_factory=list, description="绑定的 PDF 附件元数据列表；无附件时固定为空数组 []。")
    reply_to_message_id: str | None = Field(default=None, description="被引用的历史消息标识；未引用时为 null。")
    sent_at: datetime = Field(description="发送方记录的带时区发送时间。")
    created_at: datetime = Field(description="中间件接收并写入队列时的服务端 UTC 时间。")


class PullToOpsResponse(BaseModel):
    message: ToOpsMessage = Field(description="本次认领到的待处理上行消息。")
    lease_expires_at: datetime = Field(description="当前认领租约的 UTC 截止时间；到期未确认将可被重新认领。")


class PublishToAppRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_platform_code: PlatformCode = Field(description="接收消息的目标业务应用平台代号，必须已注册且不能为运维平台自身。")
    message_id: StrictStr = Field(
        pattern=AGENT_MESSAGE_ID_PATTERN,
        description="发送方预先生成的全局唯一消息标识，长度 8～128，匹配 ^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$。",
    )
    message_type: Literal["message"] = Field(default="message", description="下行消息类型，固定为 message。")
    content: StrictStr = Field(description="Markdown 消息正文；无 PDF 附件时必须去空白非空，有附件时允许空字符串。")
    attachment_file_ids: list[AgentFileId] = Field(
        default_factory=list,
        strict=True,
        description="预上传并绑定的临时 PDF file_id 列表，默认为空数组，不允许重复。",
    )
    reply_to_message_id: StrictStr | None = Field(
        default=None,
        pattern=AGENT_MESSAGE_ID_PATTERN,
        description="可选，被引用的历史消息 message_id（例如引用主 Agent 的 proposal）；不引用时省略或传 null。",
    )
    sender: AgentChannelSender | None = Field(default=None, description="可选，中央指挥台操作人标识快照；未指定时为 null。")
    sent_at: StrictAwareDatetime = Field(description="发送方生成的带时区 ISO-8601 时间戳。")

    @field_validator("attachment_file_ids")
    @classmethod
    def reject_duplicate_files(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("attachment_file_ids 不能包含重复的 file_id。")
        return value

    @model_validator(mode="after")
    def validate_content_rules(self):
        if not self.attachment_file_ids and not self.content.strip():
            raise ValueError("无 PDF 附件时，content 不能为空或纯空白。")
        return self


class PublishToAppResponse(BaseModel):
    message_id: str = Field(description="全局唯一消息标识。")
    target_platform_code: str = Field(description="接收本消息的目标业务应用平台代号。")
    seq: int = Field(description="该消息在该应用专属下行队列中的单调递增整数序号。")
    status: Literal["published"] = Field(default="published", description="消息入队状态，固定为 published。")
    duplicate: bool = Field(description="是否为同 message_id 与相同载荷的幂等重投。")
    attachment_count: int = Field(description="本次消息随附并成功绑定的 PDF 附件数量。")
    created_at: datetime = Field(description="消息写入对应下行队列时的服务端 UTC 时间。")


class ToAppMessage(BaseModel):
    message_id: str = Field(description="全局唯一消息标识。")
    target_platform_code: str = Field(description="目标业务应用平台代号。")
    seq: int = Field(description="专属下行队列分配的单调递增整数序号。")
    message_type: Literal["message"] = Field(description="消息类型，固定为 message。")
    content: str = Field(description="Markdown 正文（原样透传）。")
    attachments: list[AgentChannelAttachment] = Field(default_factory=list, description="绑定的 PDF 附件元数据列表；无附件时固定为空数组 []。")
    reply_to_message_id: str | None = Field(default=None, description="被引用的历史消息标识；未引用时为 null。")
    sender: AgentChannelSender | None = Field(default=None, description="可选，中央指挥台操作人标识快照；未提供时为 null。")
    sent_at: datetime = Field(description="发送方记录的带时区发送时间。")
    created_at: datetime = Field(description="中间件接收并写入队列时的服务端 UTC 时间。")


class PullToAppResponse(BaseModel):
    message: ToAppMessage = Field(description="本次认领到的待处理下行消息。")
    lease_expires_at: datetime = Field(description="当前认领租约的 UTC 截止时间；到期未确认将可被重新认领。")


class AckAgentChannelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: StrictStr = Field(
        pattern=AGENT_MESSAGE_ID_PATTERN,
        description="已认领并完成持久化处理（含附件下载）的消息唯一标识。",
    )


class AckAgentChannelResponse(BaseModel):
    message_id: str = Field(description="已确认移除的消息唯一标识。")
    status: Literal["acknowledged"] = Field(default="acknowledged", description="确认状态，固定为 acknowledged。")
    duplicate: bool = Field(description="是否在去重窗口内对同一 message_id 的幂等重复确认。")


class UploadAgentChannelFileResponse(BaseModel):
    file_id: str = Field(description="中间件生成的临时 PDF 唯一标识，用于后续 publish 绑定或下载。")
    filename: str = Field(description="经安全清洗后的原始 PDF 文件名。")
    mime_type: Literal["application/pdf"] = Field(description="附件媒体类型，固定为 application/pdf。")
    size_bytes: int = Field(description="PDF 文件字节大小。")
    sha256: str = Field(description="PDF 完整内容的小写 64 位 SHA-256 摘要。")
    expires_at: datetime = Field(description="未绑定前临时文件的过期时间（UTC）；绑定消息后自动续期。")


class AgentChannelService:
    """协调上行/下行异步消息队列、纯 PDF 安全中转及孤儿文件定期清理。"""

    UPLINK_CHANNEL = "to-ops"

    def __init__(
        self,
        store: RedisAgentChannelStore,
        file_store: AgentChannelFileStore,
        platforms: Mapping[str, object],
        settings: AgentChannelSettings,
        *,
        ops_platform_code: str = "ops-platform",
    ):
        self._store = store
        self.file_store = file_store
        self._platforms = platforms
        self._settings = settings
        self._ops_platform_code = ops_platform_code

    @staticmethod
    def downlink_channel(platform_code: str) -> str:
        return f"to-app:{platform_code}"

    @staticmethod
    def _fingerprint(identity: dict) -> str:
        return hashlib.sha256(
            json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _normalize_attachments(raw_meta: dict) -> list[dict]:
        # Lua cjson 会把空数组编为对象 {}，统一归一化为 list。
        raw = raw_meta.get("attachments")
        if not isinstance(raw, list):
            return []
        return raw

    async def publish_to_ops(
        self,
        source_platform_code: str,
        body: PublishToOpsRequest,
    ) -> PublishToOpsResponse:
        content_bytes = len(body.content.encode("utf-8"))
        if content_bytes > self._settings.max_content_bytes:
            raise AgentChannelContentTooLargeError(
                f"content UTF-8 字节数不能超过 {self._settings.max_content_bytes}"
            )
        if len(body.attachment_file_ids) > self._settings.max_attachments_per_message:
            raise ValueError(f"单条消息最多绑定 {self._settings.max_attachments_per_message} 个 PDF 附件")

        fingerprint = self._fingerprint({
            "source_platform_code": source_platform_code,
            "message_type": body.message_type,
            "content": body.content,
            "attachment_file_ids": body.attachment_file_ids,
            "reply_to_message_id": body.reply_to_message_id,
        })
        payload = {
            "message_id": body.message_id,
            "source_platform_code": source_platform_code,
            "message_type": body.message_type,
            "content": body.content,
            "reply_to_message_id": body.reply_to_message_id,
            "sent_at": body.sent_at.isoformat(),
        }
        record = await self._store.publish(
            channel_name=self.UPLINK_CHANNEL,
            message_id=body.message_id,
            fingerprint=fingerprint,
            payload_json=json.dumps(payload, ensure_ascii=False),
            caller_platform_code=source_platform_code,
            consumer_platform_code=self._ops_platform_code,
            attachment_file_ids=list(body.attachment_file_ids),
        )
        logger.info(
            "agent_channel action=to_ops_publish status=201 message_id=%s source=%s type=%s seq=%s attachments=%s byte_length=%s duplicate=%s",
            body.message_id,
            source_platform_code,
            body.message_type,
            record.seq,
            record.attachment_count,
            content_bytes,
            record.duplicate,
        )
        return PublishToOpsResponse(
            message_id=body.message_id,
            source_platform_code=source_platform_code,
            seq=record.seq,
            duplicate=record.duplicate,
            attachment_count=record.attachment_count,
            created_at=_parse_unix_timestamp(record.created_at_unix),
        )

    async def pull_to_ops(self) -> PullToOpsResponse | None:
        pulled = await self._store.pull(self.UPLINK_CHANNEL)
        if pulled is None:
            return None
        payload = json.loads(pulled.payload_json)
        meta = json.loads(pulled.meta_json)
        payload["seq"] = int(meta["seq"])
        payload["created_at"] = _parse_unix_timestamp(meta["created_at_unix"])
        payload["attachments"] = self._normalize_attachments(meta)
        message = ToOpsMessage.model_validate(payload)
        logger.info(
            "agent_channel action=to_ops_pull status=200 message_id=%s source=%s type=%s seq=%s attachments=%s",
            message.message_id,
            message.source_platform_code,
            message.message_type,
            message.seq,
            len(message.attachments),
        )
        return PullToOpsResponse(
            message=message,
            lease_expires_at=_deadline_ms_to_utc(pulled.deadline_ms),
        )

    async def ack_to_ops(self, message_id: str) -> AckAgentChannelResponse:
        acked = await self._store.ack(self.UPLINK_CHANNEL, message_id)
        if acked.deleted_file_ids:
            try:
                await self.file_store.delete_pdfs(acked.deleted_file_ids)
            except AgentChannelFileDiskError:
                logger.warning(
                    "agent_channel action=to_ops_ack_file_cleanup_deferred message_id=%s files=%s",
                    message_id,
                    len(acked.deleted_file_ids),
                )
        logger.info(
            "agent_channel action=to_ops_ack status=200 message_id=%s duplicate=%s deleted_files=%s",
            message_id,
            acked.duplicate,
            len(acked.deleted_file_ids),
        )
        return AckAgentChannelResponse(message_id=message_id, duplicate=acked.duplicate)

    async def publish_to_app(
        self,
        caller_platform_code: str,
        body: PublishToAppRequest,
    ) -> PublishToAppResponse:
        if body.target_platform_code == self._ops_platform_code:
            raise ValueError("target_platform_code 不能指向运维平台自身")
        target_cfg = self._platforms.get(body.target_platform_code)
        if target_cfg is None:
            raise AgentChannelTargetNotFoundError()
        if not getattr(target_cfg, "supports_agent_channel", False):
            raise AgentChannelTargetForbiddenError()
        if (
            self._settings.allowed_platforms
            and body.target_platform_code not in self._settings.allowed_platforms
        ):
            raise AgentChannelTargetForbiddenError()

        content_bytes = len(body.content.encode("utf-8"))
        if content_bytes > self._settings.max_content_bytes:
            raise AgentChannelContentTooLargeError(
                f"content UTF-8 字节数不能超过 {self._settings.max_content_bytes}"
            )
        if len(body.attachment_file_ids) > self._settings.max_attachments_per_message:
            raise ValueError(f"单条消息最多绑定 {self._settings.max_attachments_per_message} 个 PDF 附件")

        fingerprint = self._fingerprint({
            "target_platform_code": body.target_platform_code,
            "message_type": body.message_type,
            "content": body.content,
            "attachment_file_ids": body.attachment_file_ids,
            "reply_to_message_id": body.reply_to_message_id,
            "sender": body.sender.model_dump() if body.sender is not None else None,
        })
        payload = {
            "message_id": body.message_id,
            "target_platform_code": body.target_platform_code,
            "message_type": body.message_type,
            "content": body.content,
            "reply_to_message_id": body.reply_to_message_id,
            "sender": body.sender.model_dump() if body.sender is not None else None,
            "sent_at": body.sent_at.isoformat(),
        }
        record = await self._store.publish(
            channel_name=self.downlink_channel(body.target_platform_code),
            message_id=body.message_id,
            fingerprint=fingerprint,
            payload_json=json.dumps(payload, ensure_ascii=False),
            caller_platform_code=caller_platform_code,
            consumer_platform_code=body.target_platform_code,
            attachment_file_ids=list(body.attachment_file_ids),
        )
        logger.info(
            "agent_channel action=to_app_publish status=201 message_id=%s target=%s type=%s seq=%s attachments=%s byte_length=%s duplicate=%s",
            body.message_id,
            body.target_platform_code,
            body.message_type,
            record.seq,
            record.attachment_count,
            content_bytes,
            record.duplicate,
        )
        return PublishToAppResponse(
            message_id=body.message_id,
            target_platform_code=body.target_platform_code,
            seq=record.seq,
            duplicate=record.duplicate,
            attachment_count=record.attachment_count,
            created_at=_parse_unix_timestamp(record.created_at_unix),
        )

    async def pull_to_app(self, platform_code: str) -> PullToAppResponse | None:
        pulled = await self._store.pull(self.downlink_channel(platform_code))
        if pulled is None:
            return None
        payload = json.loads(pulled.payload_json)
        meta = json.loads(pulled.meta_json)
        payload["seq"] = int(meta["seq"])
        payload["created_at"] = _parse_unix_timestamp(meta["created_at_unix"])
        payload["attachments"] = self._normalize_attachments(meta)
        message = ToAppMessage.model_validate(payload)
        logger.info(
            "agent_channel action=to_app_pull status=200 message_id=%s target=%s type=%s seq=%s attachments=%s",
            message.message_id,
            platform_code,
            message.message_type,
            message.seq,
            len(message.attachments),
        )
        return PullToAppResponse(
            message=message,
            lease_expires_at=_deadline_ms_to_utc(pulled.deadline_ms),
        )

    async def ack_to_app(self, platform_code: str, message_id: str) -> AckAgentChannelResponse:
        acked = await self._store.ack(self.downlink_channel(platform_code), message_id)
        if acked.deleted_file_ids:
            try:
                await self.file_store.delete_pdfs(acked.deleted_file_ids)
            except AgentChannelFileDiskError:
                logger.warning(
                    "agent_channel action=to_app_ack_file_cleanup_deferred message_id=%s target=%s files=%s",
                    message_id,
                    platform_code,
                    len(acked.deleted_file_ids),
                )
        logger.info(
            "agent_channel action=to_app_ack status=200 message_id=%s target=%s duplicate=%s deleted_files=%s",
            message_id,
            platform_code,
            acked.duplicate,
            len(acked.deleted_file_ids),
        )
        return AckAgentChannelResponse(message_id=message_id, duplicate=acked.duplicate)

    async def upload_pdf(
        self,
        caller_platform_code: str,
        upload: UploadFile,
    ) -> UploadAgentChannelFileResponse:
        saved = await self.file_store.save_pdf(upload)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=self._settings.unbound_file_ttl_seconds)
        meta = {
            "file_id": saved.file_id,
            "uploader_platform_code": caller_platform_code,
            "consumer_platform_code": None,
            "bound_channel": None,
            "bound_message_id": None,
            "filename": saved.filename,
            "mime_type": saved.mime_type,
            "size_bytes": saved.size_bytes,
            "sha256": saved.sha256,
            "created_at": now.isoformat(),
        }
        try:
            await self._store.save_file_meta(saved.file_id, meta, self._settings.unbound_file_ttl_seconds)
        except BaseException:
            # 元数据写 Redis 失败时立即回滚磁盘临时文件，防止成为无索引垃圾。
            try:
                await self.file_store.delete_pdfs([saved.file_id])
            except AgentChannelFileDiskError:
                pass
            raise
        logger.info(
            "agent_channel action=file_upload status=201 file_id=%s source=%s byte_length=%s",
            saved.file_id,
            caller_platform_code,
            saved.size_bytes,
        )
        return UploadAgentChannelFileResponse(
            file_id=saved.file_id,
            filename=saved.filename,
            mime_type="application/pdf",
            size_bytes=saved.size_bytes,
            sha256=saved.sha256,
            expires_at=expires_at,
        )

    async def open_pdf(
        self,
        caller_platform_code: str,
        file_id: str,
    ) -> tuple[OpenedPdfResource, dict]:
        meta = await self._store.get_file_meta(file_id)
        if meta is None:
            raise FileNotFoundError(file_id)
        uploader = meta.get("uploader_platform_code")
        consumer = meta.get("consumer_platform_code")
        if caller_platform_code != uploader and (not consumer or caller_platform_code != consumer):
            raise PermissionError(file_id)
        opened = await self.file_store.open_pdf(file_id)
        if opened is None:
            raise FileNotFoundError(file_id)
        logger.info(
            "agent_channel action=file_download status=200 file_id=%s caller=%s byte_length=%s",
            file_id,
            caller_platform_code,
            opened.disk_size,
        )
        return opened, meta

    async def cleanup_orphan_files(self, *, min_age_seconds: float = 10.0) -> int:
        candidates = await self.file_store.list_candidate_pdf_ids(min_age_seconds=min_age_seconds)
        if not candidates:
            return 0
        alive = await self._store.existing_file_ids(candidates)
        orphans = [fid for fid in candidates if fid not in alive]
        if not orphans:
            return 0
        deleted = await self.file_store.delete_pdfs(orphans)
        if deleted > 0:
            logger.info("agent_channel action=janitor_cleanup deleted_files=%s", deleted)
        return deleted

    async def run_janitor(self) -> None:
        while True:
            await asyncio.sleep(self._settings.janitor_interval_seconds)
            try:
                await self.cleanup_orphan_files()
            except (AgentChannelStorageUnavailableError, AgentChannelFileDiskError, OSError) as exc:
                logger.warning("agent_channel action=janitor_error error_type=%s", type(exc).__name__)
