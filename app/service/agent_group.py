"""智能业务平台多群协作通道（agent-group）领域模型、服务与多群保序拉取引擎。"""

from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import heapq
import json
import logging
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import (
    AwareDatetime, BaseModel, BeforeValidator, ConfigDict,
    Field, StrictBool, StrictInt, StrictStr, field_validator, model_validator,
)

from app.config.agent_group import AgentGroupSettings
from app.infrastructure.redis_agent_group import (
    AgentGroupMembershipForbiddenError,
    AgentGroupRoomNotFoundError,
    RedisAgentGroupStore,
    RoomRawState,
)
from app.service.agent_channel import AGENT_MESSAGE_ID_PATTERN
from app.service.user import PlatformCode

logger = logging.getLogger(__name__)

AGENT_GROUP_ROOM_ID_PATTERN = r"^(?:lobby|grp_[0-9a-z]{12,32})$"

AgentGroupRoomType = Literal["default_all", "custom"]
AgentGroupRoomStatus = Literal["active", "dissolved"]
AgentGroupMemberRole = Literal["developer", "agent"]
AgentGroupMessageType = Literal["message", "system_event"]
AgentGroupSenderType = Literal["developer", "agent", "system"]
AgentGroupEventType = Literal[
    "room_created",
    "room_updated",
    "member_added",
    "member_removed",
    "room_dissolved",
]


def _reject_numeric_timestamp(value):
    if isinstance(value, (int, float, bool)):
        raise ValueError("时间字段必须为带时区的 ISO-8601 时间字符串，不能为数字或布尔值。")
    return value


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("字段不能仅包含空白字符。")
    return value


def _ms_to_utc(ms: int) -> datetime:
    seconds, milliseconds = divmod(ms, 1000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=milliseconds * 1000)


def _unix_str_to_ms_and_utc(raw: str) -> tuple[int, datetime]:
    epoch = Decimal(raw)
    seconds = int(epoch)
    frac = epoch - seconds
    ms = seconds * 1000 + int(frac * 1000)
    dt = datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=int(frac * 1000000))
    return ms, dt


StrictAwareDatetime = Annotated[AwareDatetime, BeforeValidator(_reject_numeric_timestamp)]
RoomId = Annotated[
    StrictStr,
    Field(
        pattern=AGENT_GROUP_ROOM_ID_PATTERN,
        description="群标识：默认大群固定为 lobby，专题群为 grp_ 前缀加 12～32 位小写字母数字。",
    ),
]
MemberPlatformCode = Annotated[
    PlatformCode,
    Field(description="群成员平台唯一代号，匹配 ^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$。"),
]
GroupPlatformCodeLabel = Annotated[str, Field(description="群内相关平台唯一代号。")]
StrictNonNegInt = Annotated[StrictInt, Field(ge=0, description="非负整数消息序号。")]


class AgentGroupPlatformNotFoundError(Exception):
    """目标平台未在 platform.yaml 中注册（HTTP 404）。"""


class AgentGroupPlatformForbiddenError(Exception):
    """目标平台未开启 supports_agent_channel 或不在允许白名单内（HTTP 403）。"""


class AgentGroupContentTooLargeError(Exception):
    """群消息 content 超过允许的 UTF-8 字节上限（HTTP 413）。"""


class AgentGroupLobbyProtectedError(Exception):
    """默认大群 lobby 不支持改名、手动增删成员或解散（HTTP 403）。"""


class AgentGroupMentionAllForbiddenError(Exception):
    """业务平台禁止使用 mention_all=true 全群唤醒（HTTP 403）。"""


class AgentGroupOperator(BaseModel):
    model_config = ConfigDict(extra="forbid")

    userid: StrictStr = Field(min_length=1, max_length=128, description="操作人唯一标识，1～128 字符，非空且不能仅包含空白。")
    username: StrictStr = Field(min_length=1, max_length=200, description="操作人展示名称，1～200 字符，非空且不能仅包含空白。")

    @field_validator("userid", "username")
    @classmethod
    def check_non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class AgentGroupMemberInfo(BaseModel):
    platform_code: str = Field(description="成员平台唯一代号。")
    name: str = Field(description="成员平台中文展示名称。")
    description: str = Field(description="成员平台用途说明。")
    role: AgentGroupMemberRole = Field(description="成员角色：developer（开发者中央台）或 agent（业务平台主 Agent）。")
    muted: bool = Field(description="该成员在本群当前是否处于禁言状态。")


class AgentGroupRoomView(BaseModel):
    room_id: str = Field(description="群唯一标识（lobby 或 grp_*）。")
    room_type: AgentGroupRoomType = Field(description="群类型：default_all（默认全员大群）或 custom（开发者创建专题群）。")
    name: str = Field(description="群展示名称。")
    description: str = Field(description="群用途说明。")
    status: AgentGroupRoomStatus = Field(description="群状态：active（活跃）或 dissolved（已软解散）。")
    members: list[AgentGroupMemberInfo] = Field(description="群当前全部有效成员列表（含开发者和业务平台）。")
    latest_seq: int = Field(description="群当前最新消息单调序号。")
    cursor_seq: int | None = Field(default=None, description="当前调用平台在本群的已确认消费游标序号（仅在部分视图或列表返回）。")
    unread_count: int = Field(description="相对于当前调用方游标的未读消息条数上限估计值。")
    self_muted: bool = Field(default=False, description="当前调用平台自身在本群是否被禁言。")
    consecutive_agent_mentions: int = Field(default=0, description="当前连续纯 Agent 互 @ 计数器（开发者发言即清零）。")
    created_at: datetime = Field(description="群创建 UTC 时间。")
    updated_at: datetime = Field(description="群最近一次元信息变更或新消息写入 UTC 时间。")
    dissolved_at: datetime | None = Field(default=None, description="群解散 UTC 时间；未解散时为 null。")


class CreateRoomRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr = Field(min_length=1, max_length=100, description="专题群名称，去首尾空白后 1～100 字符。")
    description: StrictStr = Field(default="", max_length=500, description="专题群用途说明，最多 500 字符，默认为空字符串。")
    member_platform_codes: list[MemberPlatformCode] = Field(
        min_length=1,
        strict=True,
        description="初始加入专题群的业务平台代号列表，非空去重（ops-platform 自动入群，禁止重复或显式包含 ops-platform）。",
    )
    operator: AgentGroupOperator | None = Field(default=None, description="可选，执行创建群聊的开发者操作人信息。")

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 100:
            raise ValueError("name 去除首尾空白后必须为 1..100 字符。")
        return cleaned

    @field_validator("member_platform_codes")
    @classmethod
    def reject_duplicate_members(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("member_platform_codes 不能包含重复平台代号。")
        return value


class RoomEnvelopeResponse(BaseModel):
    room: AgentGroupRoomView = Field(description="专题群完整视图。")


class UpdateRoomRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr | None = Field(default=None, min_length=1, max_length=100, description="可选，新的群名称，去空白后 1～100 字符；不能为 null。")
    description: StrictStr | None = Field(default=None, max_length=500, description="可选，新的群用途说明，最多 500 字符；不能为 null。")
    operator: AgentGroupOperator | None = Field(default=None, description="可选，执行修改的开发者操作人信息。")

    @model_validator(mode="after")
    def validate_patch(self):
        provided = self.model_fields_set - {"operator"}
        if not provided:
            raise ValueError("至少提供 name 或 description 中的一项。")
        if "name" in self.model_fields_set:
            if self.name is None or not self.name.strip() or len(self.name.strip()) > 100:
                raise ValueError("name 不能为空或纯空白。")
        if "description" in self.model_fields_set and self.description is None:
            raise ValueError("description 不能为 null。")
        return self


class AddRoomMembersRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform_codes: list[MemberPlatformCode] = Field(
        min_length=1,
        strict=True,
        description="待拉入专题群的业务平台代号列表，非空去重（禁止包含 ops-platform）。",
    )
    operator: AgentGroupOperator | None = Field(default=None, description="可选，执行拉人的开发者操作人信息。")

    @field_validator("platform_codes")
    @classmethod
    def reject_duplicates(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("platform_codes 不能包含重复平台代号。")
        return value


class AddRoomMembersResponse(BaseModel):
    room: AgentGroupRoomView = Field(description="更新后的专题群完整视图。")
    added_members: list[GroupPlatformCodeLabel] = Field(description="本次实际新增入群的业务平台代号列表。")
    already_members: list[GroupPlatformCodeLabel] = Field(description="原本已在群内、幂等跳过的业务平台代号列表。")


class RemoveRoomMemberResponse(BaseModel):
    room: AgentGroupRoomView = Field(description="更新后的专题群完整视图。")
    removed_platform_code: str = Field(description="本次请求移出的业务平台代号。")
    removed: bool = Field(description="是否实际移除了成员；若原已不在群内则返回 false。")


class DissolveRoomRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: StrictStr = Field(default="", max_length=500, description="可选，解散原因说明，最多 500 字符。")
    operator: AgentGroupOperator | None = Field(default=None, description="可选，执行解散的开发者操作人信息。")


class DissolveRoomResponse(BaseModel):
    room: AgentGroupRoomView = Field(description="解散后的专题群完整视图（status=dissolved）。")
    duplicate: bool = Field(description="是否为对已解散专题群的幂等重复解散操作。")


class MuteChangeResponse(BaseModel):
    room_id: str = Field(description="操作所属群标识。")
    platform_code: str = Field(description="被禁言或解除禁言的业务平台代号。")
    muted: bool = Field(description="操作后该平台在该群是否处于禁言状态。")
    changed: bool = Field(description="本次操作是否实际改变了禁言状态；重复设置返回 false。")


class ListRoomsResponse(BaseModel):
    platform_code: str = Field(description="当前调用方的可信平台代号。")
    rooms: list[AgentGroupRoomView] = Field(description="当前平台加入的群列表（lobby 置顶，其余按更新时间倒序）。")


class PublishGroupMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    room_id: RoomId = Field(description="目标群唯一标识（lobby 或 grp_*）。")
    message_id: StrictStr = Field(
        pattern=AGENT_MESSAGE_ID_PATTERN,
        description="发送方预先生成的全局唯一消息标识，长度 8～128，支持双阶段幂等。",
    )
    content: StrictStr = Field(description="纯 Markdown 群消息正文，去空白后非空且受字节上限约束。")
    mentions: list[MemberPlatformCode] = Field(
        default_factory=list,
        strict=True,
        description="显式 @ 的群内其他成员平台代号列表（去重、保序，禁止包含自己）。",
    )
    mention_all: StrictBool = Field(default=False, description="是否群发广播（@所有人）；仅 ops-platform 可设为 true。")
    reply_to_message_id: StrictStr | None = Field(
        default=None,
        pattern=AGENT_MESSAGE_ID_PATTERN,
        description="可选，引用的同群历史 message_id；不引用时省略或传 null。",
    )
    sender: AgentGroupOperator | None = Field(
        default=None,
        description="仅 ops-platform 可选传递的开发者操作人快照；业务平台必须省略或传 null。",
    )
    sent_at: StrictAwareDatetime = Field(description="发送方生成的带时区 ISO-8601 时间戳。")

    @field_validator("content")
    @classmethod
    def check_content_non_blank(cls, value: str) -> str:
        return _require_non_blank(value)

    @field_validator("mentions")
    @classmethod
    def reject_duplicate_mentions(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("mentions 不能包含重复平台代号。")
        return value


class PublishGroupMessageResponse(BaseModel):
    room_id: str = Field(description="目标群唯一标识。")
    message_id: str = Field(description="全局唯一消息标识。")
    seq: int = Field(description="该群分配的严格单调递增序号。")
    sender_platform_code: str = Field(description="由平台令牌注入的可信发送平台代号。")
    sender_type: AgentGroupSenderType = Field(description="发送者类型：developer 或 agent。")
    mentions: list[GroupPlatformCodeLabel] = Field(description="本次消息显式 @ 的平台代号列表。")
    mention_all: bool = Field(description="是否为全群唤醒消息。")
    wakeup_suppressed: bool = Field(description="是否触发了纯 Agent 连续互 @ 防风暴熔断抑制。")
    status: Literal["published"] = Field(default="published", description="消息发布状态，固定为 published。")
    duplicate: bool = Field(description="是否为同 (room_id, message_id) 与相同载荷的幂等重投。")
    created_at: datetime = Field(description="消息写入 Redis 群流时的服务端 UTC 时间。")


class PullGroupMessagesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: StrictInt = Field(default=20, ge=1, le=100, description="单次跨群聚合拉取返回的消息最大总条数（1～100，默认 20）。")
    room_ids: list[RoomId] | None = Field(default=None, description="可选，限定扫描的群 ID 列表；null 表示扫描当前平台加入的全部群。")

    @field_validator("room_ids")
    @classmethod
    def validate_room_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            if not value:
                raise ValueError("room_ids 若传入则不能为空数组。")
            if len(set(value)) != len(value):
                raise ValueError("room_ids 不能包含重复的群标识。")
        return value


class GroupMessageDelivery(BaseModel):
    room_id: str = Field(description="消息所属群唯一标识。")
    room_name: str = Field(description="消息所属群当前名称。")
    room_type: AgentGroupRoomType = Field(description="群类型：default_all 或 custom。")
    room_status: AgentGroupRoomStatus = Field(description="群当前状态：active 或 dissolved。")
    seq: int = Field(description="消息在该群内的严格单调递增序号。")
    message_id: str = Field(description="全局唯一消息标识。")
    message_type: AgentGroupMessageType = Field(description="消息类型：message 或 system_event。")
    event_type: AgentGroupEventType | None = Field(default=None, description="当 message_type 为 system_event 时的系统事件子类型；普通消息为 null。")
    sender_platform_code: str = Field(description="发送平台代号（系统事件记录触发该变更的 ops-platform）。")
    sender_platform_name: str = Field(description="发送平台中文名称（未知旧平台时回退为代号）。")
    sender_type: AgentGroupSenderType = Field(description="发送者类型：developer、agent 或 system。")
    sender: AgentGroupOperator | None = Field(default=None, description="操作人快照；业务平台或未指定时为 null。")
    content: str = Field(description="纯 Markdown 群消息或系统事件说明正文。")
    mentions: list[GroupPlatformCodeLabel] = Field(default_factory=list, description="被显式 @ 的平台代号列表。")
    mention_all: bool = Field(description="是否为全群广播消息。")
    reply_to_message_id: str | None = Field(default=None, description="引用的同群历史消息标识；未引用时为 null。")
    wakeup_suppressed: bool = Field(description="是否触发防风暴熔断导致唤醒被抑制。")
    is_mentioned: bool = Field(description="面向当前拉取平台计算：是否在本次消息中被显式 @。")
    should_wake: bool = Field(description="面向当前拉取平台计算：是否应唤醒该平台大脑（system_event 与熔断消息为 false）。")
    sent_at: datetime = Field(description="发送方记录的带时区发送时间。")
    created_at: datetime = Field(description="中间件接收并写入 Redis 群流的服务端 UTC 时间。")


class TrimmedRoomNotice(BaseModel):
    room_id: str = Field(description="发生滚动裁剪跳过的群标识。")
    previous_cursor_seq: int = Field(description="裁剪发生前该平台持有的旧消费游标序号。")
    first_available_seq: int = Field(description="该群当前可读取的最早序号（若窗口全空则大于最新序号）。")
    skipped_count: int = Field(description="因离线过久被滚动窗口裁剪而跳过的消息条数。")


class PullGroupMessagesResponse(BaseModel):
    messages: list[GroupMessageDelivery] = Field(description="按时间归并排序后的本次未读消息列表（保证每群从游标起连续无空洞）。")
    ack_cursors: dict[str, StrictNonNegInt] = Field(description="可直接提交给 /messages/ack 的各群推荐推进游标映射。")
    has_more: bool = Field(description="本次截取 limit 条后，是否仍有更多待拉取的未读消息。")
    trimmed_rooms: list[TrimmedRoomNotice] = Field(default_factory=list, description="因超出保留窗口发生游标快进裁剪的群提示列表。")


class AckGroupMessagesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cursors: dict[RoomId, StrictNonNegInt] = Field(
        min_length=1,
        max_length=100,
        description="待推进的群消费游标映射，键为合法 room_id，值为已落盘的最大序号（不得超过该群最新序号）。",
    )


class RoomCursorAdvanceResult(BaseModel):
    room_id: str = Field(description="推进游标的群唯一标识。")
    previous_cursor_seq: int = Field(description="推进前的旧游标序号。")
    current_cursor_seq: int = Field(description="推进后的最新游标序号（单调递增，不回退）。")
    advanced: bool = Field(description="本次确认是否实际前进了游标；幂等重复或较小序号返回 false。")


class AckGroupMessagesResponse(BaseModel):
    results: list[RoomCursorAdvanceResult] = Field(description="逐群游标推进结果列表。")


class AgentGroupService:
    """智能业务平台多群协作通道核心服务。"""

    def __init__(
        self,
        store: RedisAgentGroupStore,
        platforms: Mapping[str, object],
        settings: AgentGroupSettings,
        *,
        ops_platform_code: str = "ops-platform",
        allowed_platforms: frozenset[str] = frozenset(),
    ):
        self._store = store
        self._platforms = platforms
        self._settings = settings
        self._ops_platform_code = ops_platform_code
        self._allowed_platforms = allowed_platforms

    def _is_eligible_agent(self, code: str) -> bool:
        if code == self._ops_platform_code:
            return False
        cfg = self._platforms.get(code)
        if cfg is None or not getattr(cfg, "supports_agent_channel", False):
            return False
        if self._allowed_platforms and code not in self._allowed_platforms:
            return False
        return True

    def _eligible_agent_codes(self) -> list[str]:
        return [code for code in self._platforms if self._is_eligible_agent(code)]

    def _validate_target_agent_codes(self, codes: list[str]) -> None:
        for code in codes:
            if code == self._ops_platform_code:
                raise ValueError("成员列表中禁止包含运维平台自身。")
            if code not in self._platforms:
                raise AgentGroupPlatformNotFoundError(code)
            if not self._is_eligible_agent(code):
                raise AgentGroupPlatformForbiddenError(code)

    def _platform_display(self, code: str) -> tuple[str, str]:
        cfg = self._platforms.get(code)
        if cfg is None:
            return code, ""
        return str(getattr(cfg, "name", code)), str(getattr(cfg, "description", ""))

    def _build_room_view(self, state: RoomRawState, caller_code: str) -> AgentGroupRoomView:
        is_lobby = state.room_id == self._store.LOBBY_ROOM_ID
        if is_lobby:
            agent_codes = self._eligible_agent_codes()
        else:
            agent_codes = sorted(state.members)
        all_codes = [self._ops_platform_code, *agent_codes]
        members: list[AgentGroupMemberInfo] = []
        for code in all_codes:
            p_name, p_desc = self._platform_display(code)
            role: AgentGroupMemberRole = "developer" if code == self._ops_platform_code else "agent"
            members.append(
                AgentGroupMemberInfo(
                    platform_code=code,
                    name=p_name,
                    description=p_desc,
                    role=role,
                    muted=code in state.mutes,
                )
            )
        unread = max(0, min(state.latest_seq - state.cursor_seq, state.available_count))
        dissolved_raw = state.meta.get("dissolved_at_ms", "")
        return AgentGroupRoomView(
            room_id=state.room_id,
            room_type="default_all" if is_lobby else "custom",
            name=state.meta.get("name", self._settings.lobby_name if is_lobby else state.room_id),
            description=state.meta.get("description", ""),
            status=state.meta.get("status", "active"),  # type: ignore[arg-type]
            members=members,
            latest_seq=state.latest_seq,
            cursor_seq=state.cursor_seq,
            unread_count=unread,
            self_muted=caller_code in state.mutes,
            consecutive_agent_mentions=int(state.meta.get("consecutive_agent_mentions", "0") or "0"),
            created_at=_ms_to_utc(int(state.meta["created_at_ms"])),
            updated_at=_ms_to_utc(int(state.meta["updated_at_ms"])),
            dissolved_at=_ms_to_utc(int(dissolved_raw)) if dissolved_raw else None,
        )

    async def ensure_lobby_initialized(self) -> None:
        members = [self._ops_platform_code, *self._eligible_agent_codes()]
        latest_seq = await self._store.ensure_lobby(
            self._settings.lobby_name,
            self._settings.lobby_description,
            members,
        )
        logger.info(
            "agent_group action=lobby_initialized members=%s latest_seq=%s",
            len(members),
            latest_seq,
        )

    @staticmethod
    def _build_system_event_json(
        *,
        event_type: AgentGroupEventType,
        ops_code: str,
        operator: AgentGroupOperator | None,
        content: str,
    ) -> str:
        return json.dumps(
            {
                "message_id": f"msg_sys_{uuid4().hex}",
                "message_type": "system_event",
                "event_type": event_type,
                "sender_platform_code": ops_code,
                "sender_type": "system",
                "sender": operator.model_dump() if operator is not None else None,
                "content": content,
                "mentions": [],
                "mention_all": False,
                "reply_to_message_id": None,
                "sent_at": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
        )

    async def create_room(self, caller_code: str, body: CreateRoomRequest) -> RoomEnvelopeResponse:
        self._validate_target_agent_codes(body.member_platform_codes)
        if len(body.member_platform_codes) > self._settings.max_members_per_room:
            raise ValueError(f"单个专题群最多允许 {self._settings.max_members_per_room} 个业务平台成员。")
        room_id = f"grp_{uuid4().hex[:20]}"
        event_payload = self._build_system_event_json(
            event_type="room_created",
            ops_code=caller_code,
            operator=body.operator,
            content=f"已创建专题群「{body.name}」，用途：{body.description or '跨平台协作'}",
        )
        await self._store.create_room(
            room_id=room_id,
            name=body.name,
            description=body.description,
            created_by_json=body.operator.model_dump_json() if body.operator is not None else "",
            max_custom_rooms=self._settings.max_custom_rooms,
            max_members_per_room=self._settings.max_members_per_room,
            ops_code=caller_code,
            member_agent_codes=list(body.member_platform_codes),
            event_payload_json=event_payload,
            max_messages_per_room=self._settings.max_messages_per_room,
            retention_seconds=self._settings.message_retention_seconds,
        )
        state = await self._store.get_room_state(room_id, caller_code)
        assert state is not None
        logger.info("agent_group action=room_create status=201 room_id=%s members=%s", room_id, len(body.member_platform_codes))
        return RoomEnvelopeResponse(room=self._build_room_view(state, caller_code))

    async def update_room(self, caller_code: str, room_id: str, body: UpdateRoomRequest) -> RoomEnvelopeResponse:
        if room_id == self._store.LOBBY_ROOM_ID:
            raise AgentGroupLobbyProtectedError()
        cleaned_name = body.name.strip() if body.name is not None else None
        summary_parts = []
        if cleaned_name is not None:
            summary_parts.append(f"名称={cleaned_name}")
        if body.description is not None:
            summary_parts.append("用途说明已更新")
        event_payload = self._build_system_event_json(
            event_type="room_updated",
            ops_code=caller_code,
            operator=body.operator,
            content=f"群信息已更新（{', '.join(summary_parts)}）",
        )
        await self._store.update_room(
            room_id=room_id,
            name=cleaned_name,
            description=body.description,
            event_payload_json=event_payload,
            max_messages_per_room=self._settings.max_messages_per_room,
            retention_seconds=self._settings.message_retention_seconds,
        )
        state = await self._store.get_room_state(room_id, caller_code)
        assert state is not None
        logger.info("agent_group action=room_update status=200 room_id=%s", room_id)
        return RoomEnvelopeResponse(room=self._build_room_view(state, caller_code))

    async def add_members(self, caller_code: str, room_id: str, body: AddRoomMembersRequest) -> AddRoomMembersResponse:
        if room_id == self._store.LOBBY_ROOM_ID:
            raise AgentGroupLobbyProtectedError()
        self._validate_target_agent_codes(body.platform_codes)
        added, already = await self._store.add_members(
            room_id=room_id,
            max_members_per_room=self._settings.max_members_per_room,
            event_message_id=f"msg_sys_{uuid4().hex}",
            ops_code=caller_code,
            operator_json=body.operator.model_dump_json() if body.operator is not None else "null",
            sent_at_iso=datetime.now(timezone.utc).isoformat(),
            candidate_codes=list(body.platform_codes),
            max_messages_per_room=self._settings.max_messages_per_room,
            retention_seconds=self._settings.message_retention_seconds,
        )
        state = await self._store.get_room_state(room_id, caller_code)
        assert state is not None
        logger.info("agent_group action=room_add_members status=200 room_id=%s added=%s already=%s", room_id, len(added), len(already))
        return AddRoomMembersResponse(
            room=self._build_room_view(state, caller_code),
            added_members=added,
            already_members=already,
        )

    async def remove_member(self, caller_code: str, room_id: str, target_code: str) -> RemoveRoomMemberResponse:
        if room_id == self._store.LOBBY_ROOM_ID:
            raise AgentGroupLobbyProtectedError()
        if target_code == self._ops_platform_code:
            raise ValueError("不允许移出运维平台。")
        event_payload = self._build_system_event_json(
            event_type="member_removed",
            ops_code=caller_code,
            operator=None,
            content=f"成员已移出群聊: {target_code}",
        )
        removed = await self._store.remove_member(
            room_id=room_id,
            target_code=target_code,
            event_payload_json=event_payload,
            max_messages_per_room=self._settings.max_messages_per_room,
            retention_seconds=self._settings.message_retention_seconds,
        )
        state = await self._store.get_room_state(room_id, caller_code)
        assert state is not None
        logger.info("agent_group action=room_remove_member status=200 room_id=%s target=%s removed=%s", room_id, target_code, removed)
        return RemoveRoomMemberResponse(
            room=self._build_room_view(state, caller_code),
            removed_platform_code=target_code,
            removed=removed,
        )

    async def dissolve_room(self, caller_code: str, room_id: str, body: DissolveRoomRequest) -> DissolveRoomResponse:
        if room_id == self._store.LOBBY_ROOM_ID:
            raise AgentGroupLobbyProtectedError()
        reason_text = f"（原因：{body.reason.strip()}）" if body.reason.strip() else ""
        event_payload = self._build_system_event_json(
            event_type="room_dissolved",
            ops_code=caller_code,
            operator=body.operator,
            content=f"专题群已被管理员解散{reason_text}",
        )
        duplicate = await self._store.dissolve_room(
            room_id=room_id,
            event_payload_json=event_payload,
            max_messages_per_room=self._settings.max_messages_per_room,
            retention_seconds=self._settings.message_retention_seconds,
        )
        state = await self._store.get_room_state(room_id, caller_code)
        assert state is not None
        logger.info("agent_group action=room_dissolve status=200 room_id=%s duplicate=%s", room_id, duplicate)
        return DissolveRoomResponse(
            room=self._build_room_view(state, caller_code),
            duplicate=duplicate,
        )

    async def set_mute(self, room_id: str, target_code: str, muted: bool) -> MuteChangeResponse:
        if target_code == self._ops_platform_code:
            raise ValueError("不允许禁言运维平台。")
        if room_id == self._store.LOBBY_ROOM_ID:
            if target_code not in self._platforms:
                raise AgentGroupPlatformNotFoundError(target_code)
            if not self._is_eligible_agent(target_code):
                raise AgentGroupPlatformForbiddenError(target_code)
        changed = await self._store.set_mute(room_id=room_id, target_code=target_code, muted=muted)
        logger.info("agent_group action=room_mute status=200 room_id=%s target=%s muted=%s changed=%s", room_id, target_code, muted, changed)
        return MuteChangeResponse(room_id=room_id, platform_code=target_code, muted=muted, changed=changed)

    async def list_rooms(self, caller_code: str, *, include_dissolved: bool = False) -> ListRoomsResponse:
        is_ops = caller_code == self._ops_platform_code
        lobby_state = await self._store.get_room_state(self._store.LOBBY_ROOM_ID, caller_code)
        rooms: list[AgentGroupRoomView] = []
        if lobby_state is not None:
            rooms.append(self._build_room_view(lobby_state, caller_code))

        custom_ids = await self._store.list_custom_room_ids()
        custom_views: list[AgentGroupRoomView] = []
        for rid in custom_ids:
            state = await self._store.get_room_state(rid, caller_code)
            if state is None:
                continue
            if not is_ops and caller_code not in state.members:
                continue
            if state.meta.get("status") == "dissolved" and not include_dissolved:
                continue
            custom_views.append(self._build_room_view(state, caller_code))

        custom_views.sort(key=lambda r: r.updated_at, reverse=True)
        rooms.extend(custom_views)
        return ListRoomsResponse(platform_code=caller_code, rooms=rooms)

    async def publish_message(self, caller_code: str, body: PublishGroupMessageRequest) -> PublishGroupMessageResponse:
        is_ops = caller_code == self._ops_platform_code
        if not is_ops and body.mention_all:
            raise AgentGroupMentionAllForbiddenError()
        if not is_ops and body.sender is not None:
            raise ValueError("业务平台发言不允许提供 sender 字段。")

        content_bytes = len(body.content.encode("utf-8"))
        if content_bytes > self._settings.max_content_bytes:
            raise AgentGroupContentTooLargeError(f"content UTF-8 字节数不能超过 {self._settings.max_content_bytes}")
        if len(body.mentions) > self._settings.max_mentions_per_message:
            raise ValueError(f"单条群消息最多显式 @ {self._settings.max_mentions_per_message} 个平台。")
        if caller_code in body.mentions:
            raise ValueError("mentions 中不能包含发送平台自身。")

        # 校验目标群存在性、成员资格与 @ 对象是否在群成员集合内。
        state = await self._store.get_room_state(body.room_id, caller_code)
        if state is None:
            raise AgentGroupRoomNotFoundError()
        is_lobby = body.room_id == self._store.LOBBY_ROOM_ID
        if not is_lobby and not is_ops and caller_code not in state.members:
            raise AgentGroupMembershipForbiddenError()

        valid_members = (
            {self._ops_platform_code, *self._eligible_agent_codes()}
            if is_lobby
            else {self._ops_platform_code, *state.members}
        )
        for target in body.mentions:
            if target not in valid_members:
                raise ValueError(f"被 @ 平台 {target!r} 未注册或不属于本群成员。")

        sender_type: Literal["developer", "agent"] = "developer" if is_ops else "agent"
        fingerprint_obj = {
            "room_id": body.room_id,
            "sender_platform_code": caller_code,
            "content": body.content,
            "mentions": body.mentions,
            "mention_all": body.mention_all,
            "reply_to_message_id": body.reply_to_message_id,
            "sender": body.sender.model_dump() if body.sender is not None else None,
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        payload = {
            "message_id": body.message_id,
            "message_type": "message",
            "event_type": None,
            "sender_platform_code": caller_code,
            "sender_type": sender_type,
            "sender": body.sender.model_dump() if body.sender is not None else None,
            "content": body.content,
            "mentions": list(body.mentions),
            "mention_all": body.mention_all,
            "reply_to_message_id": body.reply_to_message_id,
            "sent_at": body.sent_at.isoformat(),
        }
        result = await self._store.publish_message(
            room_id=body.room_id,
            is_ops=is_ops,
            sender_code=caller_code,
            message_id=body.message_id,
            fingerprint=fingerprint,
            payload_json=json.dumps(payload, ensure_ascii=False),
            has_mentions=bool(body.mentions),
            max_messages_per_room=self._settings.max_messages_per_room,
            retention_seconds=self._settings.message_retention_seconds,
            dedup_ttl_seconds=self._settings.dedup_ttl_seconds,
            rate_limit_window_seconds=self._settings.rate_limit_window_seconds,
            rate_limit_max_messages=self._settings.rate_limit_max_messages,
            max_consecutive_agent_turns=self._settings.max_consecutive_agent_turns,
        )
        _, created_at = _unix_str_to_ms_and_utc(result.created_at_unix)
        logger.info(
            "agent_group action=message_publish status=201 room_id=%s message_id=%s seq=%s sender=%s sender_type=%s mentions=%s mention_all=%s wakeup_suppressed=%s byte_length=%s duplicate=%s",
            body.room_id,
            body.message_id,
            result.seq,
            caller_code,
            sender_type,
            len(body.mentions),
            body.mention_all,
            result.wakeup_suppressed,
            content_bytes,
            result.duplicate,
        )
        return PublishGroupMessageResponse(
            room_id=body.room_id,
            message_id=body.message_id,
            seq=result.seq,
            sender_platform_code=caller_code,
            sender_type=sender_type,
            mentions=list(body.mentions),
            mention_all=body.mention_all,
            wakeup_suppressed=result.wakeup_suppressed,
            duplicate=result.duplicate,
            created_at=created_at,
        )

    async def pull_messages(
        self,
        caller_code: str,
        *,
        limit: int = 20,
        room_ids: list[str] | None = None,
    ) -> PullGroupMessagesResponse | None:
        is_ops = caller_code == self._ops_platform_code
        target_states: list[RoomRawState] = []

        if room_ids is not None:
            for rid in room_ids:
                state = await self._store.get_room_state(rid, caller_code)
                if state is None:
                    raise AgentGroupRoomNotFoundError()
                if rid != self._store.LOBBY_ROOM_ID and not is_ops and caller_code not in state.members:
                    raise AgentGroupMembershipForbiddenError()
                target_states.append(state)
        else:
            lobby_state = await self._store.get_room_state(self._store.LOBBY_ROOM_ID, caller_code)
            if lobby_state is not None:
                target_states.append(lobby_state)
            for rid in await self._store.list_custom_room_ids():
                state = await self._store.get_room_state(rid, caller_code)
                if state is None:
                    continue
                if not is_ops and caller_code not in state.members:
                    continue
                target_states.append(state)

        trimmed_rooms: list[TrimmedRoomNotice] = []
        room_streams: dict[str, list[tuple[int, GroupMessageDelivery, int]]] = {}
        trimmed_ack_only: dict[str, int] = {}

        for state in target_states:
            if state.cursor_seq >= state.latest_seq:
                continue

            rid = state.room_id
            was_trimmed = False
            scan_seq = state.cursor_seq + 1
            if state.oldest_available_seq is None:
                # 全部消息均已过期裁剪，仅报告裁剪信息并把推荐游标推至 latest_seq。
                trimmed_rooms.append(
                    TrimmedRoomNotice(
                        room_id=rid,
                        previous_cursor_seq=state.cursor_seq,
                        first_available_seq=state.latest_seq + 1,
                        skipped_count=state.latest_seq - state.cursor_seq,
                    )
                )
                trimmed_ack_only[rid] = state.latest_seq
                continue
            if scan_seq < state.oldest_available_seq:
                was_trimmed = True
                trimmed_rooms.append(
                    TrimmedRoomNotice(
                        room_id=rid,
                        previous_cursor_seq=state.cursor_seq,
                        first_available_seq=state.oldest_available_seq,
                        skipped_count=state.oldest_available_seq - state.cursor_seq - 1,
                    )
                )
                scan_seq = state.oldest_available_seq

            deliveries_for_room: list[tuple[int, GroupMessageDelivery, int]] = []
            leading_self_max_seq = 0
            last_sort_ms = 0
            batch_size = max(limit + 1, 32)
            current_start = scan_seq

            # 分页读取直到该群收集到 limit + 1 条可交付消息或扫描完毕。
            while len(deliveries_for_room) < limit + 1 and current_start <= state.latest_seq:
                raw_items = await self._store.fetch_messages_after(rid, current_start, batch_size)
                if not raw_items:
                    break
                max_scanned_in_batch = current_start - 1
                for raw in raw_items:
                    envelope = json.loads(raw)
                    msg_seq = int(envelope["seq"])
                    max_scanned_in_batch = max(max_scanned_in_batch, msg_seq)
                    payload = envelope["payload"]
                    msg_type: AgentGroupMessageType = payload["message_type"]
                    sender_code = payload["sender_platform_code"]
                    if msg_type == "message" and sender_code == caller_code:
                        if not deliveries_for_room:
                            leading_self_max_seq = msg_seq
                        else:
                            # 紧随上一条可交付消息后的自身消息顺带计入该交付项的 ack_seq。
                            prev_ms, prev_delivery, _prev_ack = deliveries_for_room[-1]
                            deliveries_for_room[-1] = (prev_ms, prev_delivery, msg_seq)
                        continue

                    created_ms, created_at = _unix_str_to_ms_and_utc(envelope["created_at_unix"])
                    sort_ms = max(last_sort_ms, created_ms)
                    last_sort_ms = sort_ms
                    mentions_raw = payload.get("mentions")
                    mentions = mentions_raw if isinstance(mentions_raw, list) else []
                    suppressed = bool(envelope.get("wakeup_suppressed", False))
                    mention_all = bool(payload.get("mention_all", False))
                    is_mentioned = caller_code in mentions
                    should_wake = (
                        False
                        if (msg_type == "system_event" or suppressed)
                        else bool(mention_all or is_mentioned)
                    )
                    sender_platform_name, _ = self._platform_display(sender_code)
                    sender_raw = payload.get("sender")
                    sender_obj = AgentGroupOperator.model_validate(sender_raw) if isinstance(sender_raw, dict) else None
                    delivery = GroupMessageDelivery(
                        room_id=rid,
                        room_name=state.meta.get("name", self._settings.lobby_name if rid == self._store.LOBBY_ROOM_ID else rid),
                        room_type="default_all" if rid == self._store.LOBBY_ROOM_ID else "custom",
                        room_status=state.meta.get("status", "active"),  # type: ignore[arg-type]
                        seq=msg_seq,
                        message_id=payload["message_id"],
                        message_type=msg_type,
                        event_type=payload.get("event_type"),
                        sender_platform_code=sender_code,
                        sender_platform_name=sender_platform_name,
                        sender_type=payload["sender_type"],
                        sender=sender_obj,
                        content=payload["content"],
                        mentions=mentions,
                        mention_all=mention_all,
                        reply_to_message_id=payload.get("reply_to_message_id"),
                        wakeup_suppressed=suppressed,
                        is_mentioned=is_mentioned,
                        should_wake=should_wake,
                        sent_at=datetime.fromisoformat(payload["sent_at"]),
                        created_at=created_at,
                    )
                    deliveries_for_room.append((sort_ms, delivery, msg_seq))
                    if len(deliveries_for_room) >= limit + 1:
                        break
                current_start = max_scanned_in_batch + 1

            # 未发生裁剪且存在前导自身消息时直接推进游标跳过，避免后续重复扫描。
            if not was_trimmed and leading_self_max_seq > state.cursor_seq:
                await self._store.advance_cursor(
                    room_id=rid,
                    is_ops=is_ops,
                    caller_code=caller_code,
                    up_to_seq=leading_self_max_seq,
                )
            elif was_trimmed and not deliveries_for_room:
                trimmed_ack_only[rid] = state.latest_seq

            if deliveries_for_room:
                room_streams[rid] = deliveries_for_room

        if not room_streams and not trimmed_rooms:
            return None

        # K 路有序归并：按 (sort_ms, room_id, seq) 取前 limit + 1 条确认 has_more。
        heap: list[tuple[int, str, int, int, GroupMessageDelivery, int]] = []
        for rid, items in room_streams.items():
            sort_ms, delivery, ack_seq = items[0]
            heapq.heappush(heap, (sort_ms, rid, delivery.seq, 0, delivery, ack_seq))

        selected: list[tuple[GroupMessageDelivery, int]] = []
        has_more = False
        while heap:
            _ms, rid, _seq, idx, delivery, ack_seq = heapq.heappop(heap)
            if len(selected) == limit:
                has_more = True
                break
            selected.append((delivery, ack_seq))
            next_idx = idx + 1
            if next_idx < len(room_streams[rid]):
                n_ms, n_delivery, n_ack_seq = room_streams[rid][next_idx]
                heapq.heappush(heap, (n_ms, rid, n_delivery.seq, next_idx, n_delivery, n_ack_seq))

        ack_cursors: dict[str, int] = dict(trimmed_ack_only)
        messages: list[GroupMessageDelivery] = []
        for delivery, ack_seq in selected:
            messages.append(delivery)
            ack_cursors[delivery.room_id] = max(ack_cursors.get(delivery.room_id, 0), ack_seq)

        logger.info(
            "agent_group action=message_pull status=200 caller=%s count=%s has_more=%s trimmed=%s",
            caller_code,
            len(messages),
            has_more,
            len(trimmed_rooms),
        )
        return PullGroupMessagesResponse(
            messages=messages,
            ack_cursors=ack_cursors,
            has_more=has_more,
            trimmed_rooms=trimmed_rooms,
        )

    async def ack_messages(self, caller_code: str, cursors: dict[str, int]) -> AckGroupMessagesResponse:
        is_ops = caller_code == self._ops_platform_code
        results: list[RoomCursorAdvanceResult] = []
        for rid, up_to_seq in cursors.items():
            res = await self._store.advance_cursor(
                room_id=rid,
                is_ops=is_ops,
                caller_code=caller_code,
                up_to_seq=up_to_seq,
            )
            results.append(
                RoomCursorAdvanceResult(
                    room_id=rid,
                    previous_cursor_seq=res.previous_cursor_seq,
                    current_cursor_seq=res.current_cursor_seq,
                    advanced=res.advanced,
                )
            )
        logger.info("agent_group action=message_ack status=200 caller=%s rooms=%s", caller_code, len(results))
        return AckGroupMessagesResponse(results=results)
