"""智能业务平台多群协作通道（agent-group）11 个 HTTP 路由。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response

from app.infrastructure.redis_agent_group import (
    AgentGroupCursorAheadError,
    AgentGroupMemberLimitExceededError,
    AgentGroupMembershipForbiddenError,
    AgentGroupMutedError,
    AgentGroupPayloadConflictError,
    AgentGroupRateLimitedError,
    AgentGroupRoomDissolvedError,
    AgentGroupRoomLimitReachedError,
    AgentGroupRoomNotFoundError,
)
from app.router.dependencies import (
    AuthenticatedPlatform,
    require_agent_group_participant,
    require_ops_platform,
)
from app.service.agent_group import (
    AGENT_GROUP_ROOM_ID_PATTERN,
    AckGroupMessagesRequest,
    AckGroupMessagesResponse,
    AddRoomMembersRequest,
    AddRoomMembersResponse,
    AgentGroupContentTooLargeError,
    AgentGroupLobbyProtectedError,
    AgentGroupMentionAllForbiddenError,
    AgentGroupPlatformForbiddenError,
    AgentGroupPlatformNotFoundError,
    CreateRoomRequest,
    DissolveRoomRequest,
    DissolveRoomResponse,
    ListRoomsResponse,
    MuteChangeResponse,
    PublishGroupMessageRequest,
    PublishGroupMessageResponse,
    PullGroupMessagesRequest,
    PullGroupMessagesResponse,
    RemoveRoomMemberResponse,
    RoomEnvelopeResponse,
    UpdateRoomRequest,
)
from app.service.user import PlatformCode

router = APIRouter(
    prefix="/agent-group",
    tags=["智能平台多群协作"],
    responses={401: {"description": "平台令牌缺失、无效或已过期"}},
)

OpsPlatform = Annotated[AuthenticatedPlatform, Depends(require_ops_platform)]
GroupParticipant = Annotated[AuthenticatedPlatform, Depends(require_agent_group_participant)]
RoomIdPath = Annotated[
    str,
    Path(
        pattern=AGENT_GROUP_ROOM_ID_PATTERN,
        description="目标群唯一标识：默认大群固定为 lobby，专题群为 grp_ 前缀加 12～32 位小写字母数字。",
    ),
]
TargetPlatformPath = Annotated[
    PlatformCode,
    Path(description="待操作的业务平台唯一代号。"),
]


def _map_group_error(error: Exception) -> HTTPException:
    if isinstance(error, AgentGroupContentTooLargeError):
        return HTTPException(413, str(error), headers={"Cache-Control": "no-store"})
    if isinstance(error, ValueError):
        return HTTPException(422, str(error), headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupPlatformNotFoundError):
        return HTTPException(404, f"平台不存在或未注册: {error}", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupPlatformForbiddenError):
        return HTTPException(403, f"目标平台未开启 supports_agent_channel 或不在白名单内: {error}", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupLobbyProtectedError):
        return HTTPException(403, "默认全员大群 lobby 不允许修改元信息、增删成员或解散", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupMentionAllForbiddenError):
        return HTTPException(403, "仅运维平台允许发送 mention_all=true 全群广播", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupRoomNotFoundError):
        return HTTPException(404, "指定的群不存在或成员未找到", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupMembershipForbiddenError):
        return HTTPException(403, "当前平台不属于该群有效成员", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupMutedError):
        return HTTPException(403, "当前平台在该群已被禁言，暂停发言权限", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupRoomDissolvedError):
        return HTTPException(409, "该专题群已解散，不允许继续变更或发送消息", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupPayloadConflictError):
        return HTTPException(409, "同一 (room_id, message_id) 已存在不同载荷或发信方的消息", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupMemberLimitExceededError):
        return HTTPException(422, "专题群业务平台成员数量超过上限", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupCursorAheadError):
        return HTTPException(422, "提交确认的游标序号不能超过群内最新消息序号", headers={"Cache-Control": "no-store"})
    if isinstance(error, AgentGroupRateLimitedError):
        return HTTPException(
            429,
            "当前业务平台在该群发言频率超过滑窗上限，请稍后再试",
            headers={"Cache-Control": "no-store", "Retry-After": str(error.retry_after_seconds)},
        )
    if isinstance(error, AgentGroupRoomLimitReachedError):
        return HTTPException(503, "活跃专题群数量已达到上限", headers={"Cache-Control": "no-store"})
    raise error


@router.post(
    "/rooms",
    status_code=201,
    response_model=RoomEnvelopeResponse,
    summary="创建专题群",
    description="仅运维平台调用；创建自定义专题群（自动包含 ops-platform 并写入 room_created 系统事件）。",
    responses={
        403: {"description": "非运维平台调用或目标成员未开启 supports_agent_channel"},
        404: {"description": "包含未注册的成员平台代号"},
        422: {"description": "字段非法、成员列表为空、含 ops-platform 或成员数超限"},
        503: {"description": "活跃专题群数达到上限或存储不可用"},
    },
)
async def create_agent_group_room(
    body: CreateRoomRequest,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> RoomEnvelopeResponse:
    try:
        result = await request.app.state.agent_group.create_room(platform.code, body)
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.patch(
    "/rooms/{room_id}",
    response_model=RoomEnvelopeResponse,
    summary="更新专题群元信息",
    description="仅运维平台调用；修改自定义专题群的名称或用途说明，并追加 room_updated 系统事件；禁止修改 lobby。",
    responses={
        403: {"description": "非运维平台调用或试图修改 lobby"},
        404: {"description": "指定群不存在"},
        409: {"description": "指定专题群已解散"},
        422: {"description": "参数非法或未提供任何修改字段"},
        503: {"description": "存储暂不可用"},
    },
)
async def update_agent_group_room(
    room_id: RoomIdPath,
    body: UpdateRoomRequest,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> RoomEnvelopeResponse:
    try:
        result = await request.app.state.agent_group.update_room(platform.code, room_id, body)
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/rooms/{room_id}/members",
    response_model=AddRoomMembersResponse,
    summary="向专题群拉入新成员",
    description="仅运维平台调用；向自定义专题群幂等追加新成员并将新成员游标初始化为当前最新序号（不回灌历史消息），随后写入 member_added 系统事件。",
    responses={
        403: {"description": "非运维平台、目标平台未开启 supports_agent_channel 或试图操作 lobby"},
        404: {"description": "群或目标成员平台不存在"},
        409: {"description": "指定专题群已解散"},
        422: {"description": "含 ops-platform、重复成员或超过群成员上限"},
        503: {"description": "存储暂不可用"},
    },
)
async def add_agent_group_members(
    room_id: RoomIdPath,
    body: AddRoomMembersRequest,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> AddRoomMembersResponse:
    try:
        result = await request.app.state.agent_group.add_members(platform.code, room_id, body)
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.delete(
    "/rooms/{room_id}/members/{platform_code}",
    response_model=RemoveRoomMemberResponse,
    summary="从专题群移出成员",
    description="仅运维平台调用；从自定义专题群幂等移出业务平台成员（删除成员资格、游标与禁言），实际移出时写入 member_removed 系统事件。",
    responses={
        403: {"description": "非运维平台或试图操作 lobby"},
        404: {"description": "指定群不存在"},
        409: {"description": "指定专题群已解散"},
        422: {"description": "试图移出 ops-platform 或路径参数不合法"},
        503: {"description": "存储暂不可用"},
    },
)
async def remove_agent_group_member(
    room_id: RoomIdPath,
    platform_code: TargetPlatformPath,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> RemoveRoomMemberResponse:
    try:
        result = await request.app.state.agent_group.remove_member(platform.code, room_id, platform_code)
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/rooms/{room_id}/dissolve",
    response_model=DissolveRoomResponse,
    summary="解散专题群",
    description="仅运维平台调用；软解散自定义专题群并追加最后一条 room_dissolved 系统事件，重复解散幂等返回 duplicate=true。",
    responses={
        403: {"description": "非运维平台或试图解散 lobby"},
        404: {"description": "指定群不存在"},
        422: {"description": "请求参数不合法"},
        503: {"description": "存储暂不可用"},
    },
)
async def dissolve_agent_group_room(
    room_id: RoomIdPath,
    request: Request,
    response: Response,
    platform: OpsPlatform,
    body: DissolveRoomRequest | None = None,
) -> DissolveRoomResponse:
    try:
        result = await request.app.state.agent_group.dissolve_room(
            platform.code, room_id, body or DissolveRoomRequest()
        )
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/rooms/{room_id}/mutes/{platform_code}",
    response_model=MuteChangeResponse,
    summary="禁言群内业务平台",
    description="仅运维平台调用；对默认大群或活跃专题群中的业务平台开启禁言（紧急刹车），禁止其继续发送群消息但仍可拉取与确认。",
    responses={
        403: {"description": "非运维平台或 lobby 目标平台未开启 supports_agent_channel"},
        404: {"description": "群不存在或目标平台不属于该群成员"},
        409: {"description": "指定专题群已解散"},
        422: {"description": "试图禁言 ops-platform 或路径参数不合法"},
        503: {"description": "存储暂不可用"},
    },
)
async def mute_agent_group_member(
    room_id: RoomIdPath,
    platform_code: TargetPlatformPath,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> MuteChangeResponse:
    try:
        result = await request.app.state.agent_group.set_mute(room_id, platform_code, True)
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.delete(
    "/rooms/{room_id}/mutes/{platform_code}",
    response_model=MuteChangeResponse,
    summary="解除群内业务平台禁言",
    description="仅运维平台调用；幂等解除指定群内某业务平台的禁言限制。",
    responses={
        403: {"description": "非运维平台或 lobby 目标平台未开启 supports_agent_channel"},
        404: {"description": "群不存在或目标平台不属于该群成员"},
        409: {"description": "指定专题群已解散"},
        422: {"description": "路径参数不合法或指定了 ops-platform"},
        503: {"description": "存储暂不可用"},
    },
)
async def unmute_agent_group_member(
    room_id: RoomIdPath,
    platform_code: TargetPlatformPath,
    request: Request,
    response: Response,
    platform: OpsPlatform,
) -> MuteChangeResponse:
    try:
        result = await request.app.state.agent_group.set_mute(room_id, platform_code, False)
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get(
    "/rooms",
    response_model=ListRoomsResponse,
    summary="查询当前平台加入的群清单",
    description="运维平台及合格业务平台调用；返回当前平台有权限访问的全部群（默认大群置顶，专题群按更新时间倒序）及各自未读计数。",
    responses={
        403: {"description": "未开启 supports_agent_channel 或不在允许白名单内"},
        503: {"description": "存储暂不可用"},
    },
)
async def list_agent_group_rooms(
    request: Request,
    response: Response,
    platform: GroupParticipant,
    include_dissolved: Annotated[
        bool,
        Query(description="是否包含已软解散的专题群，默认 false。"),
    ] = False,
) -> ListRoomsResponse:
    result = await request.app.state.agent_group.list_rooms(
        platform.code, include_dissolved=include_dissolved
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/messages/publish",
    status_code=201,
    response_model=PublishGroupMessageResponse,
    summary="发布群消息",
    description="运维平台与群内业务平台调用；发布纯 Markdown 群消息，支持显式 @ 点名、双阶段幂等、禁言拦截、业务平台滑窗频控与连续纯 Agent 互 @ 熔断保护。",
    responses={
        403: {"description": "未开启接入、非群成员、已被禁言，或业务平台使用了 mention_all=true"},
        404: {"description": "目标群不存在"},
        409: {"description": "目标专题群已解散，或同一 (room_id, message_id) 载荷/发信方冲突"},
        413: {"description": "消息正文 UTF-8 字节数超过上限"},
        422: {"description": "字段校验失败、@ 了自身或非群成员、或业务平台提供了 sender"},
        429: {"description": "触发业务平台滑窗发言频控上限（附带 Retry-After）"},
        503: {"description": "存储暂不可用"},
    },
)
async def publish_agent_group_message(
    body: PublishGroupMessageRequest,
    request: Request,
    response: Response,
    platform: GroupParticipant,
) -> PublishGroupMessageResponse:
    try:
        result = await request.app.state.agent_group.publish_message(platform.code, body)
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/messages/pull",
    response_model=PullGroupMessagesResponse,
    summary="跨群聚合拉取未读消息",
    description="运维平台与合格业务平台调用；从各自消费游标起自动过滤自发消息并跨群有序归并拉取未读消息，附带 is_mentioned、should_wake、推荐 ack_cursors 与裁剪感知；无未读返回 204。",
    responses={
        204: {"description": "当前所属全部群（或指定子集）均无待处理新消息或裁剪通知"},
        403: {"description": "未开启接入，或指定 room_ids 包含非当前平台所属群"},
        404: {"description": "指定 room_ids 包含不存在的群"},
        422: {"description": "limit 或 room_ids 参数不合法"},
        503: {"description": "存储暂不可用"},
    },
)
async def pull_agent_group_messages(
    request: Request,
    response: Response,
    platform: GroupParticipant,
    body: PullGroupMessagesRequest | None = None,
):
    req = body or PullGroupMessagesRequest()
    try:
        result = await request.app.state.agent_group.pull_messages(
            platform.code, limit=req.limit, room_ids=req.room_ids
        )
    except Exception as error:
        raise _map_group_error(error) from None
    if result is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/messages/ack",
    response_model=AckGroupMessagesResponse,
    summary="批量确认并推进群消费游标",
    description="运维平台与合格业务平台调用；客户端在本地事务落盘后提交各群消费到的最新序号，服务端单调幂等推进游标，绝不回退。",
    responses={
        403: {"description": "未开启接入，或包含非当前平台所属群"},
        404: {"description": "包含不存在的群"},
        422: {"description": "cursors 格式不合法或游标序号超过群最新消息序号"},
        503: {"description": "存储暂不可用"},
    },
)
async def ack_agent_group_messages(
    body: AckGroupMessagesRequest,
    request: Request,
    response: Response,
    platform: GroupParticipant,
) -> AckGroupMessagesResponse:
    try:
        result = await request.app.state.agent_group.ack_messages(platform.code, body.cursors)
    except Exception as error:
        raise _map_group_error(error) from None
    response.headers["Cache-Control"] = "no-store"
    return result
