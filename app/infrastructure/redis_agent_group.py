"""智能业务平台多群协作通道（agent-group）Redis 持久化与 Lua 原子操作。"""

from dataclasses import dataclass
import json
from urllib.parse import quote

from redis.asyncio import Redis
from redis.exceptions import RedisError


class AgentGroupStorageUnavailableError(Exception):
    """Redis 不可用或操作结果不确定，不向调用方泄露底层连接详情。"""


class AgentGroupRoomNotFoundError(Exception):
    """指定的群不存在。"""


class AgentGroupRoomDissolvedError(Exception):
    """专题群已解散，不允许继续变更或发言。"""


class AgentGroupRoomLimitReachedError(Exception):
    """活跃专题群总数达到上限。"""


class AgentGroupMemberLimitExceededError(Exception):
    """单个专题群成员总数超出上限。"""


class AgentGroupMembershipForbiddenError(Exception):
    """当前平台不是该群有效成员。"""


class AgentGroupMutedError(Exception):
    """当前平台在该群已被禁言。"""


class AgentGroupRateLimitedError(Exception):
    """业务平台在该群触发滑窗发言频控。"""

    def __init__(self, retry_after_seconds: int):
        super().__init__(str(retry_after_seconds))
        self.retry_after_seconds = max(1, int(retry_after_seconds))


class AgentGroupPayloadConflictError(Exception):
    """同一 message_id 携带了与先前不同的载荷指纹或发信平台。"""


class AgentGroupCursorAheadError(Exception):
    """请求推进的游标超过该群当前最新消息序号。"""


@dataclass(frozen=True)
class RoomRawState:
    room_id: str
    meta: dict[str, str]
    members: frozenset[str]
    mutes: frozenset[str]
    latest_seq: int
    cursor_seq: int
    available_count: int
    oldest_available_seq: int | None


@dataclass(frozen=True)
class PublishGroupResult:
    seq: int
    created_at_unix: str
    wakeup_suppressed: bool
    duplicate: bool


@dataclass(frozen=True)
class AdvanceCursorResult:
    previous_cursor_seq: int
    current_cursor_seq: int
    advanced: bool


# 共用 Lua 辅助段：按最大条数与最长保留时间有界裁剪群消息，并始终以字符串拼接写入 msg_data，
# 不对用户 Markdown 正文调用 cjson.decode/encode。
_LUA_TRIM_AND_WRITE_HELPER = """
local function write_group_msg(seq_key, msg_index_key, msg_data_key, payload_json, suppressed, timestamp, now_ms, max_messages, retention_ms)
    local seq = tonumber(redis.call('INCR', seq_key))
    local seq_str = tostring(seq)
    local stored = '{"seq":' .. seq_str .. ',"created_at_unix":"' .. timestamp .. '","wakeup_suppressed":' .. (suppressed and 'true' or 'false') .. ',"payload":' .. payload_json .. '}'
    redis.call('HSET', msg_data_key, seq_str, stored)
    redis.call('ZADD', msg_index_key, seq, seq_str)

    local total = redis.call('ZCARD', msg_index_key)
    if total > max_messages then
        local to_drop = total - max_messages
        while to_drop > 0 do
            local batch_n = math.min(to_drop, 256)
            local oldest = redis.call('ZRANGE', msg_index_key, 0, batch_n - 1)
            if #oldest == 0 then break end
            redis.call('ZREM', msg_index_key, unpack(oldest))
            redis.call('HDEL', msg_data_key, unpack(oldest))
            to_drop = to_drop - #oldest
        end
    end

    if retention_ms > 0 then
        local cutoff_ms = now_ms - retention_ms
        for _ = 1, 64 do
            local head = redis.call('ZRANGE', msg_index_key, 0, 0)
            if #head == 0 then break end
            local head_seq = head[1]
            local raw = redis.call('HGET', msg_data_key, head_seq)
            if not raw then
                redis.call('ZREM', msg_index_key, head_seq)
            else
                local head_prefix = string.sub(raw, 1, 128)
                local sec, milli = string.match(head_prefix, '"created_at_unix":"(%d+)%.(%d%d%d)')
                if not sec then break end
                local created_ms = tonumber(sec) * 1000 + tonumber(milli)
                if created_ms < cutoff_ms then
                    redis.call('ZREM', msg_index_key, head_seq)
                    redis.call('HDEL', msg_data_key, head_seq)
                else
                    break
                end
            end
        end
    end
    return seq
end
"""

_ENSURE_LOBBY_SCRIPT = """
local clock = redis.call('TIME')
local now_ms = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local existing = redis.call('HGET', KEYS[1], 'room_type')
if not existing then
    redis.call('HSET', KEYS[1],
        'room_type', 'default_all',
        'name', ARGV[1],
        'description', ARGV[2],
        'status', 'active',
        'created_at_ms', tostring(now_ms),
        'updated_at_ms', tostring(now_ms),
        'dissolved_at_ms', '',
        'consecutive_agent_mentions', '0',
        'created_by_json', ''
    )
else
    redis.call('HSET', KEYS[1], 'name', ARGV[1], 'description', ARGV[2])
end
local latest_seq = tonumber(redis.call('GET', KEYS[2]) or '0')
for i = 3, #ARGV do
    redis.call('HSETNX', KEYS[3], ARGV[i], tostring(latest_seq))
end
return latest_seq
"""

_CREATE_ROOM_SCRIPT = (
    """
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local now_ms = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local room_ids = redis.call('SMEMBERS', KEYS[1])
local active_count = 0
local prefix = ARGV[9]
local suffix = ARGV[10]
for _, rid in ipairs(room_ids) do
    local st = redis.call('HGET', prefix .. rid .. suffix, 'status')
    if st == 'active' then
        active_count = active_count + 1
    end
end
if active_count >= tonumber(ARGV[5]) then
    return {-1, 0}
end
local member_count = #ARGV - 12
if member_count <= 0 or member_count > tonumber(ARGV[6]) then
    return {-2, 0}
end
redis.call('HSET', KEYS[2],
    'room_type', 'custom',
    'name', ARGV[2],
    'description', ARGV[3],
    'status', 'active',
    'created_at_ms', tostring(now_ms),
    'updated_at_ms', tostring(now_ms),
    'dissolved_at_ms', '',
    'consecutive_agent_mentions', '0',
    'created_by_json', ARGV[4]
)
redis.call('SADD', KEYS[1], ARGV[1])
redis.call('HSET', KEYS[5], ARGV[7], '0')
for i = 13, #ARGV do
    redis.call('SADD', KEYS[3], ARGV[i])
    redis.call('HSET', KEYS[5], ARGV[i], '0')
end
"""
    + _LUA_TRIM_AND_WRITE_HELPER
    + """
local seq = write_group_msg(KEYS[4], KEYS[6], KEYS[7], ARGV[8], false, timestamp, now_ms, tonumber(ARGV[11]), tonumber(ARGV[12]))
return {1, seq}
"""
)

_UPDATE_ROOM_SCRIPT = (
    """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
    return {-1, 0}
end
if status ~= 'active' then
    return {-2, 0}
end
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local now_ms = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
if ARGV[1] == '1' then
    redis.call('HSET', KEYS[1], 'name', ARGV[2])
end
if ARGV[3] == '1' then
    redis.call('HSET', KEYS[1], 'description', ARGV[4])
end
redis.call('HSET', KEYS[1], 'updated_at_ms', tostring(now_ms))
"""
    + _LUA_TRIM_AND_WRITE_HELPER
    + """
local seq = write_group_msg(KEYS[2], KEYS[3], KEYS[4], ARGV[5], false, timestamp, now_ms, tonumber(ARGV[6]), tonumber(ARGV[7]))
return {1, seq}
"""
)

_ADD_MEMBERS_SCRIPT = (
    """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
    return {-1, '[]', '[]'}
end
if status ~= 'active' then
    return {-2, '[]', '[]'}
end
local current_count = redis.call('SCARD', KEYS[2])
local added = {}
local already = {}
for i = 8, #ARGV do
    local code = ARGV[i]
    if redis.call('SISMEMBER', KEYS[2], code) == 1 then
        table.insert(already, code)
    else
        table.insert(added, code)
    end
end
if current_count + #added > tonumber(ARGV[1]) then
    return {-3, '[]', '[]'}
end
if #added == 0 then
    return {1, '[]', cjson.encode(already)}
end
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local now_ms = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local latest_seq = tonumber(redis.call('GET', KEYS[3]) or '0')
for _, code in ipairs(added) do
    redis.call('SADD', KEYS[2], code)
    redis.call('HSET', KEYS[4], code, tostring(latest_seq))
end
redis.call('HSET', KEYS[1], 'updated_at_ms', tostring(now_ms))
local added_json = cjson.encode(added)
local event_payload = '{"message_id":"' .. ARGV[2] .. '","message_type":"system_event","event_type":"member_added","sender_platform_code":"' .. ARGV[3] .. '","sender_type":"system","sender":' .. ARGV[4] .. ',"content":"新成员已加入群聊: ' .. table.concat(added, ', ') .. '","mentions":[],"mention_all":false,"reply_to_message_id":null,"sent_at":"' .. ARGV[5] .. '"}'
"""
    + _LUA_TRIM_AND_WRITE_HELPER
    + """
write_group_msg(KEYS[3], KEYS[5], KEYS[6], event_payload, false, timestamp, now_ms, tonumber(ARGV[6]), tonumber(ARGV[7]))
return {1, added_json, #already > 0 and cjson.encode(already) or '[]'}
"""
)

_REMOVE_MEMBER_SCRIPT = (
    """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
    return {-1, 0}
end
if status ~= 'active' then
    return {-2, 0}
end
if redis.call('SISMEMBER', KEYS[2], ARGV[1]) == 0 then
    return {1, 0}
end
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local now_ms = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
redis.call('SREM', KEYS[2], ARGV[1])
redis.call('HDEL', KEYS[4], ARGV[1])
redis.call('SREM', KEYS[3], ARGV[1])
redis.call('HSET', KEYS[1], 'updated_at_ms', tostring(now_ms))
"""
    + _LUA_TRIM_AND_WRITE_HELPER
    + """
write_group_msg(KEYS[5], KEYS[6], KEYS[7], ARGV[2], false, timestamp, now_ms, tonumber(ARGV[3]), tonumber(ARGV[4]))
return {1, 1}
"""
)

_DISSOLVE_ROOM_SCRIPT = (
    """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
    return {-1, 0}
end
if status == 'dissolved' then
    return {2, 0}
end
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local now_ms = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
redis.call('HSET', KEYS[1], 'status', 'dissolved', 'dissolved_at_ms', tostring(now_ms), 'updated_at_ms', tostring(now_ms))
"""
    + _LUA_TRIM_AND_WRITE_HELPER
    + """
local seq = write_group_msg(KEYS[2], KEYS[3], KEYS[4], ARGV[1], false, timestamp, now_ms, tonumber(ARGV[2]), tonumber(ARGV[3]))
return {1, seq}
"""
)

_SET_MUTE_SCRIPT = """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
    return {-1, 0}
end
if status ~= 'active' then
    return {-2, 0}
end
if ARGV[1] ~= '1' and redis.call('SISMEMBER', KEYS[2], ARGV[2]) == 0 then
    return {-3, 0}
end
local changed = 0
if ARGV[3] == '1' then
    changed = redis.call('SADD', KEYS[3], ARGV[2])
else
    changed = redis.call('SREM', KEYS[3], ARGV[2])
end
return {1, changed}
"""

_PUBLISH_MESSAGE_SCRIPT = (
    """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
    return {-1, 0, '', 0}
end
local is_lobby = (ARGV[1] == '1')
local is_ops = (ARGV[2] == '1')
local sender_code = ARGV[3]
if not is_lobby and not is_ops and redis.call('SISMEMBER', KEYS[2], sender_code) == 0 then
    return {-2, 0, '', 0}
end
if status ~= 'active' then
    return {-3, 0, '', 0}
end

local dedup_raw = redis.call('GET', KEYS[7])
if dedup_raw then
    local existing = cjson.decode(dedup_raw)
    if existing.fingerprint ~= ARGV[4] or existing.sender_platform_code ~= sender_code then
        return {-4, 0, '', 0}
    end
    return {2, tonumber(existing.seq), existing.created_at_unix, tonumber(existing.wakeup_suppressed)}
end

local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local now_ms = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)

local window_ms = tonumber(ARGV[9])
local max_rate = tonumber(ARGV[10])
if not is_ops then
    if redis.call('SISMEMBER', KEYS[3], sender_code) == 1 then
        return {-5, 0, '', 0}
    end
    redis.call('ZREMRANGEBYSCORE', KEYS[8], '-inf', now_ms - window_ms)
    local count = redis.call('ZCARD', KEYS[8])
    if count >= max_rate then
        local oldest = redis.call('ZRANGE', KEYS[8], 0, 0, 'WITHSCORES')
        local retry_after = 1
        if #oldest >= 2 then
            local wait_ms = (tonumber(oldest[2]) + window_ms) - now_ms
            retry_after = math.max(1, math.ceil(wait_ms / 1000))
        end
        return {-6, retry_after, '', 0}
    end
end

local suppressed = 0
local has_mentions = (ARGV[12] == '1')
if is_ops then
    redis.call('HSET', KEYS[1], 'consecutive_agent_mentions', '0')
elseif has_mentions then
    local turns = redis.call('HINCRBY', KEYS[1], 'consecutive_agent_mentions', 1)
    if turns > tonumber(ARGV[11]) then
        suppressed = 1
    end
end
"""
    + _LUA_TRIM_AND_WRITE_HELPER
    + """
local seq = write_group_msg(KEYS[4], KEYS[5], KEYS[6], ARGV[5], (suppressed == 1), timestamp, now_ms, tonumber(ARGV[6]), tonumber(ARGV[7]))
redis.call('HSET', KEYS[1], 'updated_at_ms', tostring(now_ms))
redis.call('SET', KEYS[7], cjson.encode({
    fingerprint = ARGV[4],
    sender_platform_code = sender_code,
    seq = seq,
    created_at_unix = timestamp,
    wakeup_suppressed = suppressed
}), 'EX', tonumber(ARGV[8]))
if not is_ops then
    redis.call('ZADD', KEYS[8], now_ms, tostring(seq))
    redis.call('EXPIRE', KEYS[8], math.ceil(window_ms / 1000) + 1)
end
return {1, seq, timestamp, suppressed}
"""
)

_ADVANCE_CURSOR_SCRIPT = """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
    return {-1, 0, 0, 0}
end
local is_lobby = (ARGV[1] == '1')
local is_ops = (ARGV[2] == '1')
local caller = ARGV[3]
if not is_lobby and not is_ops and redis.call('SISMEMBER', KEYS[2], caller) == 0 then
    return {-2, 0, 0, 0}
end
local latest_seq = tonumber(redis.call('GET', KEYS[3]) or '0')
local up_to = tonumber(ARGV[4])
if up_to > latest_seq then
    return {-3, latest_seq, 0, 0}
end
local old_cursor = tonumber(redis.call('HGET', KEYS[4], caller) or '0')
local new_cursor = old_cursor
local advanced = 0
if up_to > old_cursor then
    redis.call('HSET', KEYS[4], caller, tostring(up_to))
    new_cursor = up_to
    advanced = 1
end
return {1, old_cursor, new_cursor, advanced}
"""


class RedisAgentGroupStore:
    """管理多群元数据、成员集合、禁言集合、滚动消息窗口与每平台消费游标。"""

    LOBBY_ROOM_ID = "lobby"

    def __init__(self, client: Redis, key_prefix: str):
        self._client = client
        self._prefix = key_prefix
        self._rooms_index_key = f"{key_prefix}:agent_group:rooms:index"
        self._room_prefix = f"{key_prefix}:agent_group:room:"

    def _room_key(self, room_id: str, suffix: str) -> str:
        return f"{self._room_prefix}{room_id}:{suffix}"

    def _dedup_key(self, room_id: str, message_id: str) -> str:
        return self._room_key(room_id, f"dedup:{quote(message_id, safe='')}")

    def _ratelimit_key(self, room_id: str, platform_code: str) -> str:
        return f"{self._prefix}:agent_group:ratelimit:{room_id}:{platform_code}"

    async def ensure_lobby(self, name: str, description: str, member_codes: list[str]) -> int:
        try:
            latest = await self._client.eval(
                _ENSURE_LOBBY_SCRIPT,
                3,
                self._room_key(self.LOBBY_ROOM_ID, "meta"),
                self._room_key(self.LOBBY_ROOM_ID, "seq"),
                self._room_key(self.LOBBY_ROOM_ID, "cursors"),
                name,
                description,
                *member_codes,
            )
            return int(latest)
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None

    async def create_room(
        self,
        *,
        room_id: str,
        name: str,
        description: str,
        created_by_json: str,
        max_custom_rooms: int,
        max_members_per_room: int,
        ops_code: str,
        member_agent_codes: list[str],
        event_payload_json: str,
        max_messages_per_room: int,
        retention_seconds: int,
    ) -> int:
        try:
            code, seq = await self._client.eval(
                _CREATE_ROOM_SCRIPT,
                7,
                self._rooms_index_key,
                self._room_key(room_id, "meta"),
                self._room_key(room_id, "members"),
                self._room_key(room_id, "seq"),
                self._room_key(room_id, "cursors"),
                self._room_key(room_id, "msg_index"),
                self._room_key(room_id, "msg_data"),
                room_id,
                name,
                description,
                created_by_json,
                max_custom_rooms,
                max_members_per_room,
                ops_code,
                event_payload_json,
                self._room_prefix,
                ":meta",
                max_messages_per_room,
                retention_seconds * 1000,
                *member_agent_codes,
            )
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentGroupRoomLimitReachedError()
        if status == -2:
            raise AgentGroupMemberLimitExceededError()
        return int(seq)

    async def update_room(
        self,
        *,
        room_id: str,
        name: str | None,
        description: str | None,
        event_payload_json: str,
        max_messages_per_room: int,
        retention_seconds: int,
    ) -> int:
        try:
            code, seq = await self._client.eval(
                _UPDATE_ROOM_SCRIPT,
                4,
                self._room_key(room_id, "meta"),
                self._room_key(room_id, "seq"),
                self._room_key(room_id, "msg_index"),
                self._room_key(room_id, "msg_data"),
                "1" if name is not None else "0",
                name or "",
                "1" if description is not None else "0",
                description if description is not None else "",
                event_payload_json,
                max_messages_per_room,
                retention_seconds * 1000,
            )
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentGroupRoomNotFoundError()
        if status == -2:
            raise AgentGroupRoomDissolvedError()
        return int(seq)

    async def add_members(
        self,
        *,
        room_id: str,
        max_members_per_room: int,
        event_message_id: str,
        ops_code: str,
        operator_json: str,
        sent_at_iso: str,
        candidate_codes: list[str],
        max_messages_per_room: int,
        retention_seconds: int,
    ) -> tuple[list[str], list[str]]:
        try:
            code, added_json, already_json = await self._client.eval(
                _ADD_MEMBERS_SCRIPT,
                6,
                self._room_key(room_id, "meta"),
                self._room_key(room_id, "members"),
                self._room_key(room_id, "seq"),
                self._room_key(room_id, "cursors"),
                self._room_key(room_id, "msg_index"),
                self._room_key(room_id, "msg_data"),
                max_members_per_room,
                event_message_id,
                ops_code,
                operator_json,
                sent_at_iso,
                max_messages_per_room,
                retention_seconds * 1000,
                *candidate_codes,
            )
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentGroupRoomNotFoundError()
        if status == -2:
            raise AgentGroupRoomDissolvedError()
        if status == -3:
            raise AgentGroupMemberLimitExceededError()
        added = json.loads(str(added_json))
        already = json.loads(str(already_json))
        return (added if isinstance(added, list) else []), (already if isinstance(already, list) else [])

    async def remove_member(
        self,
        *,
        room_id: str,
        target_code: str,
        event_payload_json: str,
        max_messages_per_room: int,
        retention_seconds: int,
    ) -> bool:
        try:
            code, removed_flag = await self._client.eval(
                _REMOVE_MEMBER_SCRIPT,
                7,
                self._room_key(room_id, "meta"),
                self._room_key(room_id, "members"),
                self._room_key(room_id, "mutes"),
                self._room_key(room_id, "cursors"),
                self._room_key(room_id, "seq"),
                self._room_key(room_id, "msg_index"),
                self._room_key(room_id, "msg_data"),
                target_code,
                event_payload_json,
                max_messages_per_room,
                retention_seconds * 1000,
            )
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentGroupRoomNotFoundError()
        if status == -2:
            raise AgentGroupRoomDissolvedError()
        return int(removed_flag) == 1

    async def dissolve_room(
        self,
        *,
        room_id: str,
        event_payload_json: str,
        max_messages_per_room: int,
        retention_seconds: int,
    ) -> bool:
        try:
            code, _seq = await self._client.eval(
                _DISSOLVE_ROOM_SCRIPT,
                4,
                self._room_key(room_id, "meta"),
                self._room_key(room_id, "seq"),
                self._room_key(room_id, "msg_index"),
                self._room_key(room_id, "msg_data"),
                event_payload_json,
                max_messages_per_room,
                retention_seconds * 1000,
            )
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentGroupRoomNotFoundError()
        return status == 2

    async def set_mute(self, *, room_id: str, target_code: str, muted: bool) -> bool:
        try:
            code, changed = await self._client.eval(
                _SET_MUTE_SCRIPT,
                3,
                self._room_key(room_id, "meta"),
                self._room_key(room_id, "members"),
                self._room_key(room_id, "mutes"),
                "1" if room_id == self.LOBBY_ROOM_ID else "0",
                target_code,
                "1" if muted else "0",
            )
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentGroupRoomNotFoundError()
        if status == -2:
            raise AgentGroupRoomDissolvedError()
        if status == -3:
            raise AgentGroupRoomNotFoundError()
        return int(changed) == 1

    async def publish_message(
        self,
        *,
        room_id: str,
        is_ops: bool,
        sender_code: str,
        message_id: str,
        fingerprint: str,
        payload_json: str,
        has_mentions: bool,
        max_messages_per_room: int,
        retention_seconds: int,
        dedup_ttl_seconds: int,
        rate_limit_window_seconds: int,
        rate_limit_max_messages: int,
        max_consecutive_agent_turns: int,
    ) -> PublishGroupResult:
        try:
            code, seq_or_retry, created_at_unix, suppressed = await self._client.eval(
                _PUBLISH_MESSAGE_SCRIPT,
                8,
                self._room_key(room_id, "meta"),
                self._room_key(room_id, "members"),
                self._room_key(room_id, "mutes"),
                self._room_key(room_id, "seq"),
                self._room_key(room_id, "msg_index"),
                self._room_key(room_id, "msg_data"),
                self._dedup_key(room_id, message_id),
                self._ratelimit_key(room_id, sender_code),
                "1" if room_id == self.LOBBY_ROOM_ID else "0",
                "1" if is_ops else "0",
                sender_code,
                fingerprint,
                payload_json,
                max_messages_per_room,
                retention_seconds * 1000,
                dedup_ttl_seconds,
                rate_limit_window_seconds * 1000,
                rate_limit_max_messages,
                max_consecutive_agent_turns,
                "1" if has_mentions else "0",
            )
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentGroupRoomNotFoundError()
        if status == -2:
            raise AgentGroupMembershipForbiddenError()
        if status == -3:
            raise AgentGroupRoomDissolvedError()
        if status == -4:
            raise AgentGroupPayloadConflictError()
        if status == -5:
            raise AgentGroupMutedError()
        if status == -6:
            raise AgentGroupRateLimitedError(int(seq_or_retry))
        return PublishGroupResult(
            seq=int(seq_or_retry),
            created_at_unix=str(created_at_unix),
            wakeup_suppressed=int(suppressed) == 1,
            duplicate=status == 2,
        )

    async def advance_cursor(
        self,
        *,
        room_id: str,
        is_ops: bool,
        caller_code: str,
        up_to_seq: int,
    ) -> AdvanceCursorResult:
        try:
            code, old_seq, new_seq, advanced = await self._client.eval(
                _ADVANCE_CURSOR_SCRIPT,
                4,
                self._room_key(room_id, "meta"),
                self._room_key(room_id, "members"),
                self._room_key(room_id, "seq"),
                self._room_key(room_id, "cursors"),
                "1" if room_id == self.LOBBY_ROOM_ID else "0",
                "1" if is_ops else "0",
                caller_code,
                up_to_seq,
            )
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentGroupRoomNotFoundError()
        if status == -2:
            raise AgentGroupMembershipForbiddenError()
        if status == -3:
            raise AgentGroupCursorAheadError()
        return AdvanceCursorResult(
            previous_cursor_seq=int(old_seq),
            current_cursor_seq=int(new_seq),
            advanced=int(advanced) == 1,
        )

    async def list_custom_room_ids(self) -> list[str]:
        try:
            return sorted(await self._client.smembers(self._rooms_index_key))
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None

    async def get_room_state(self, room_id: str, caller_code: str) -> RoomRawState | None:
        try:
            async with self._client.pipeline(transaction=False) as pipe:
                pipe.hgetall(self._room_key(room_id, "meta"))
                pipe.smembers(self._room_key(room_id, "members"))
                pipe.smembers(self._room_key(room_id, "mutes"))
                pipe.get(self._room_key(room_id, "seq"))
                pipe.hget(self._room_key(room_id, "cursors"), caller_code)
                pipe.zcard(self._room_key(room_id, "msg_index"))
                pipe.zrange(self._room_key(room_id, "msg_index"), 0, 0)
                meta, members, mutes, seq_raw, cursor_raw, avail_count, oldest = await pipe.execute()
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        if not meta:
            return None
        return RoomRawState(
            room_id=room_id,
            meta=dict(meta),
            members=frozenset(members or ()),
            mutes=frozenset(mutes or ()),
            latest_seq=int(seq_raw) if seq_raw is not None else 0,
            cursor_seq=int(cursor_raw) if cursor_raw is not None else 0,
            available_count=int(avail_count or 0),
            oldest_available_seq=int(oldest[0]) if oldest else None,
        )

    async def fetch_messages_after(self, room_id: str, start_seq: int, limit: int) -> list[str]:
        try:
            seqs = await self._client.zrangebyscore(
                self._room_key(room_id, "msg_index"), start_seq, "+inf", start=0, num=limit
            )
            if not seqs:
                return []
            raw_list = await self._client.hmget(self._room_key(room_id, "msg_data"), *seqs)
        except RedisError:
            raise AgentGroupStorageUnavailableError() from None
        return [item for item in raw_list if item is not None]
