"""用户反馈批次暂存与处理结果队列的 Redis Lua 原子存储。"""

from dataclasses import dataclass
from urllib.parse import quote

from redis.asyncio import Redis
from redis.exceptions import RedisError


class FeedbackStorageUnavailableError(Exception):
    """反馈存储不可用或操作结果不确定，不向调用方泄露底层 Redis 错误。"""


class FeedbackChannelClosedError(Exception):
    """反馈通道未开启，拒绝接收新的反馈提交。"""


class FeedbackDuplicateUserSubmissionError(Exception):
    """同一批次、同一来源平台、同一用户已提交过反馈。"""

    def __init__(self, feedback_id: str):
        super().__init__(feedback_id)
        self.feedback_id = feedback_id


class FeedbackRequestConflictError(Exception):
    """同一幂等标识已用于不同反馈内容。"""


class FeedbackBatchFullError(Exception):
    """当前活跃批次暂存反馈数已达到容量上限。"""


class FeedbackBatchAckChannelOpenError(Exception):
    """反馈通道仍处于开启状态，禁止执行结批清理。"""


class FeedbackBatchAckConflictError(Exception):
    """请求确认的批次不存在或与当前未结清活跃批次不匹配。"""


class FeedbackResultDuplicateError(Exception):
    """目标平台队列中仍存在同一 feedback_id 的未确认处理结果。"""

    def __init__(self, message_id: str):
        super().__init__(message_id)
        self.message_id = message_id


class FeedbackResultQueueFullError(Exception):
    """目标平台的反馈处理结果队列已达到容量上限。"""


class FeedbackResultAckConflictError(Exception):
    """目标消息不是当前平台待确认的处理结果。"""


@dataclass(frozen=True)
class ChannelStateRecord:
    changed: bool
    enabled: bool
    batch_id: str | None
    created_at_unix: str | None
    updated_at_unix: str | None


@dataclass(frozen=True)
class ChannelStatusRecord:
    enabled: bool
    batch_id: str | None
    created_at_unix: str | None
    updated_at_unix: str | None
    submitted_feedback_id: str | None


@dataclass(frozen=True)
class PulledFeedbackBatchRecord:
    enabled: bool
    batch_id: str
    created_at_unix: str
    updated_at_unix: str
    payloads: list[str]


@dataclass(frozen=True)
class BatchAckRecord:
    duplicate: bool
    deleted_feedback_count: int
    files_json: str


_SWITCH_CHANNEL = """
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local current_enabled = redis.call('HGET', KEYS[1], 'enabled') or '0'
local active_batch_id = redis.call('HGET', KEYS[1], 'active_batch_id') or ''
local created_at_unix = redis.call('HGET', KEYS[1], 'created_at_unix') or ''
local updated_at_unix = redis.call('HGET', KEYS[1], 'updated_at_unix') or ''
if ARGV[1] == '1' then
    if current_enabled == '1' and active_batch_id ~= '' then
        return {0, '1', active_batch_id, created_at_unix, updated_at_unix}
    end
    if active_batch_id == '' then
        active_batch_id = ARGV[2]
        created_at_unix = timestamp
    end
    updated_at_unix = timestamp
    redis.call('HSET', KEYS[1],
               'enabled', '1',
               'active_batch_id', active_batch_id,
               'created_at_unix', created_at_unix,
               'updated_at_unix', updated_at_unix)
    return {1, '1', active_batch_id, created_at_unix, updated_at_unix}
else
    if current_enabled ~= '1' then
        return {0, '0', active_batch_id, created_at_unix, updated_at_unix}
    end
    updated_at_unix = timestamp
    redis.call('HSET', KEYS[1], 'enabled', '0', 'updated_at_unix', updated_at_unix)
    return {1, '0', active_batch_id, created_at_unix, updated_at_unix}
end
"""

_CHANNEL_STATUS = """
local enabled = redis.call('HGET', KEYS[1], 'enabled') or '0'
local active_batch_id = redis.call('HGET', KEYS[1], 'active_batch_id') or ''
local created_at_unix = redis.call('HGET', KEYS[1], 'created_at_unix') or ''
local updated_at_unix = redis.call('HGET', KEYS[1], 'updated_at_unix') or ''
local submitted_id = ''
if active_batch_id ~= '' and ARGV[2] ~= '' then
    submitted_id = redis.call('HGET', ARGV[1] .. active_batch_id .. ':user-index', ARGV[2]) or ''
end
return {enabled, active_batch_id, created_at_unix, updated_at_unix, submitted_id}
"""

_PUBLISH_FEEDBACK = """
local enabled = redis.call('HGET', KEYS[1], 'enabled') or '0'
local batch_id = redis.call('HGET', KEYS[1], 'active_batch_id') or ''
if enabled ~= '1' or batch_id == '' then
    return {-1, ''}
end
local items_key = ARGV[1] .. batch_id .. ':items'
local order_key = ARGV[1] .. batch_id .. ':order'
local user_key = ARGV[1] .. batch_id .. ':user-index'
local req_key = ARGV[1] .. batch_id .. ':requests'
if ARGV[3] ~= '' then
    local prev = redis.call('HGET', req_key, ARGV[3])
    if prev then
        local record = cjson.decode(prev)
        if record.fingerprint ~= ARGV[4] then
            return {-2, ''}
        end
        return {0, record.payload}
    end
end
local existing_fid = redis.call('HGET', user_key, ARGV[2])
if existing_fid then
    return {-3, existing_fid}
end
if redis.call('HLEN', items_key) >= tonumber(ARGV[7]) then
    return {-4, ''}
end
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local item = cjson.decode(ARGV[6])
item.batch_id = batch_id
item.created_at_unix = timestamp
local encoded = cjson.encode(item)
redis.call('HSET', items_key, ARGV[5], encoded)
redis.call('RPUSH', order_key, ARGV[5])
redis.call('HSET', user_key, ARGV[2], ARGV[5])
if ARGV[3] ~= '' then
    redis.call('HSET', req_key, ARGV[3], cjson.encode({fingerprint=ARGV[4], payload=encoded}))
end
return {1, encoded}
"""

_PULL_BATCH = """
local active_batch_id = redis.call('HGET', KEYS[1], 'active_batch_id') or ''
if active_batch_id == '' then
    return {0, '0', '', '', '', {}}
end
local enabled = redis.call('HGET', KEYS[1], 'enabled') or '0'
local created_at_unix = redis.call('HGET', KEYS[1], 'created_at_unix') or ''
local updated_at_unix = redis.call('HGET', KEYS[1], 'updated_at_unix') or ''
local items_key = ARGV[1] .. active_batch_id .. ':items'
local order_key = ARGV[1] .. active_batch_id .. ':order'
local ids = redis.call('LRANGE', order_key, 0, -1)
local payloads = {}
for _, fid in ipairs(ids) do
    local raw = redis.call('HGET', items_key, fid)
    if raw then
        table.insert(payloads, raw)
    end
end
return {1, enabled, active_batch_id, created_at_unix, updated_at_unix, payloads}
"""

_ACK_BATCH = """
local previous = redis.call('GET', KEYS[2])
if previous then
    local receipt = cjson.decode(previous)
    local files = receipt.files or {}
    return {2, receipt.deleted_feedback_count or 0, #files > 0 and cjson.encode(files) or '[]'}
end
local active_batch_id = redis.call('HGET', KEYS[1], 'active_batch_id') or ''
if active_batch_id == '' or active_batch_id ~= ARGV[2] then
    return {-1, 0, '[]'}
end
local enabled = redis.call('HGET', KEYS[1], 'enabled') or '0'
if enabled == '1' then
    return {-2, 0, '[]'}
end
local items_key = ARGV[1] .. ARGV[2] .. ':items'
local order_key = ARGV[1] .. ARGV[2] .. ':order'
local user_key = ARGV[1] .. ARGV[2] .. ':user-index'
local req_key = ARGV[1] .. ARGV[2] .. ':requests'
local ids = redis.call('LRANGE', order_key, 0, -1)
local files = {}
local count = 0
for _, fid in ipairs(ids) do
    local raw = redis.call('HGET', items_key, fid)
    if raw then
        count = count + 1
        local item = cjson.decode(raw)
        if item.files then
            for _, f in ipairs(item.files) do
                table.insert(files, f)
            end
        end
    end
end
redis.call('DEL', items_key, order_key, user_key, req_key)
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
redis.call('HSET', KEYS[1],
           'enabled', '0',
           'active_batch_id', '',
           'created_at_unix', '',
           'updated_at_unix', timestamp)
local files_json = #files > 0 and cjson.encode(files) or '[]'
redis.call('SET', KEYS[2], cjson.encode({
    batch_id=ARGV[2],
    deleted_feedback_count=count,
    files=files,
}), 'EX', tonumber(ARGV[3]))
return {1, count, files_json}
"""

_RESULT_PUBLISH = """
local existing_mid = redis.call('HGET', KEYS[4], ARGV[1])
if existing_mid then
    return {-1, existing_mid}
end
if redis.call('HLEN', KEYS[2]) >= tonumber(ARGV[4]) then
    return {-2, ''}
end
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
redis.call('INCR', KEYS[3])
local seq = redis.call('GET', KEYS[3])
local member = string.rep('0', 20 - string.len(seq)) .. seq .. ':' .. ARGV[2]
local item = cjson.decode(ARGV[3])
item.created_at_unix = timestamp
local encoded = cjson.encode(item)
redis.call('HSET', KEYS[2], ARGV[2], encoded)
redis.call('ZADD', KEYS[1], 0, member)
redis.call('HSET', KEYS[4], ARGV[1], ARGV[2])
return {1, encoded}
"""

_RESULT_PULL = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local running = redis.call('HGETALL', KEYS[3])
if #running > 0 then
    local state = {}
    for i = 1, #running, 2 do state[running[i]] = running[i + 1] end
    local payload = redis.call('HGET', KEYS[2], state.message_id)
    if not payload then
        redis.call('DEL', KEYS[3])
    elseif tonumber(state.expires_at) > now then
        local deadline = now + tonumber(ARGV[1]) * 1000
        redis.call('HSET', KEYS[3], 'expires_at', deadline)
        return {1, payload, deadline}
    else
        redis.call('ZADD', KEYS[1], state.score or '0', state.member)
        redis.call('DEL', KEYS[3])
    end
end
local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
if #first == 0 then
    return {0, '', 0}
end
local message_id = string.sub(first[1], 22)
local payload = redis.call('HGET', KEYS[2], message_id)
if not payload then
    redis.call('ZREM', KEYS[1], first[1])
    return {0, '', 0}
end
local deadline = now + tonumber(ARGV[1]) * 1000
redis.call('HSET', KEYS[3], 'message_id', message_id, 'member', first[1], 'score', first[2], 'expires_at', deadline)
redis.call('ZREM', KEYS[1], first[1])
return {1, payload, deadline}
"""

_RESULT_ACK = """
if redis.call('EXISTS', KEYS[4]) == 1 then
    return {2}
end
local current_mid = redis.call('HGET', KEYS[2], 'message_id')
if current_mid ~= ARGV[1] then
    return {0}
end
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if not raw then
    return {0}
end
local item = cjson.decode(raw)
redis.call('HDEL', KEYS[1], ARGV[1])
redis.call('DEL', KEYS[2])
if item.feedback_id and redis.call('HGET', KEYS[3], item.feedback_id) == ARGV[1] then
    redis.call('HDEL', KEYS[3], item.feedback_id)
end
redis.call('SET', KEYS[4], ARGV[1], 'EX', tonumber(ARGV[2]))
return {1}
"""


class RedisFeedbackStore:
    """上行用户反馈通道与批次暂存容器。"""

    def __init__(self, client: Redis, key_prefix: str, max_items_per_batch: int = 5000,
                 batch_ack_receipt_ttl_seconds: int = 86400):
        self._client = client
        self._prefix = key_prefix
        self._max_items = max_items_per_batch
        self._ack_receipt_ttl = batch_ack_receipt_ttl_seconds
        self._channel_key = f"{key_prefix}:{{feedback}}:channel"
        self._batch_prefix = f"{key_prefix}:{{feedback}}:batch:"

    def _ack_receipt_key(self, batch_id: str) -> str:
        return f"{self._prefix}:{{feedback}}:batch-ack:{quote(batch_id, safe='')}"

    async def switch_channel(self, enabled: bool, new_batch_id: str) -> ChannelStateRecord:
        try:
            code, enabled_flag, batch_id, created_at, updated_at = await self._client.eval(
                _SWITCH_CHANNEL, 1, self._channel_key, "1" if enabled else "0", new_batch_id,
            )
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        return ChannelStateRecord(
            changed=int(code) == 1,
            enabled=str(enabled_flag) == "1",
            batch_id=batch_id or None,
            created_at_unix=created_at or None,
            updated_at_unix=updated_at or None,
        )

    async def channel_status(self, user_scope_key: str = "") -> ChannelStatusRecord:
        try:
            enabled_flag, batch_id, created_at, updated_at, submitted_id = await self._client.eval(
                _CHANNEL_STATUS, 1, self._channel_key, self._batch_prefix, user_scope_key,
            )
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        return ChannelStatusRecord(
            enabled=str(enabled_flag) == "1",
            batch_id=batch_id or None,
            created_at_unix=created_at or None,
            updated_at_unix=updated_at or None,
            submitted_feedback_id=submitted_id or None,
        )

    async def is_channel_open(self) -> bool:
        try:
            enabled, batch_id = await self._client.hmget(self._channel_key, "enabled", "active_batch_id")
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        return enabled == "1" and bool(batch_id)

    async def publish_feedback(self, *, user_scope_key: str, request_scope_key: str,
                               fingerprint: str, feedback_id: str, payload_json: str) -> tuple[bool, str]:
        try:
            code, encoded = await self._client.eval(
                _PUBLISH_FEEDBACK, 1, self._channel_key,
                self._batch_prefix, user_scope_key, request_scope_key,
                fingerprint, feedback_id, payload_json, self._max_items,
            )
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise FeedbackChannelClosedError()
        if status == -2:
            raise FeedbackRequestConflictError()
        if status == -3:
            raise FeedbackDuplicateUserSubmissionError(str(encoded))
        if status == -4:
            raise FeedbackBatchFullError()
        return status == 1, str(encoded)

    async def pull_batch(self) -> PulledFeedbackBatchRecord | None:
        try:
            has_batch, enabled_flag, batch_id, created_at, updated_at, payloads = await self._client.eval(
                _PULL_BATCH, 1, self._channel_key, self._batch_prefix,
            )
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        if int(has_batch) == 0:
            return None
        return PulledFeedbackBatchRecord(
            enabled=str(enabled_flag) == "1",
            batch_id=str(batch_id),
            created_at_unix=str(created_at),
            updated_at_unix=str(updated_at),
            payloads=[str(item) for item in payloads],
        )

    async def ack_batch(self, batch_id: str) -> BatchAckRecord:
        try:
            code, count, files_json = await self._client.eval(
                _ACK_BATCH, 2, self._channel_key, self._ack_receipt_key(batch_id),
                self._batch_prefix, batch_id, self._ack_receipt_ttl,
            )
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise FeedbackBatchAckConflictError()
        if status == -2:
            raise FeedbackBatchAckChannelOpenError()
        return BatchAckRecord(
            duplicate=status == 2,
            deleted_feedback_count=int(count),
            files_json=str(files_json),
        )


class RedisFeedbackResultStore:
    """下行反馈处理结果标准 FIFO 队列（按目标子平台严格隔离）。"""

    def __init__(self, client: Redis, key_prefix: str, max_per_platform: int = 1000,
                 lease_seconds: int = 300, receipt_ttl_seconds: int = 86400):
        self._client = client
        self._prefix = key_prefix
        self._max_per_platform = max_per_platform
        self._lease_seconds = lease_seconds
        self._receipt_ttl = receipt_ttl_seconds

    def _platform_keys(self, platform_code: str) -> list[str]:
        root = f"{self._prefix}:feedback-result:{{{quote(platform_code, safe='')}}}"
        return [f"{root}:{suffix}" for suffix in ("ready", "payload", "sequence", "inflight", "active-feedbacks")]

    def _ack_receipt_key(self, platform_code: str, message_id: str) -> str:
        root = f"{self._prefix}:feedback-result:{{{quote(platform_code, safe='')}}}"
        return f"{root}:ack-receipt:{quote(message_id, safe='')}"

    async def publish_result(self, target_platform_code: str, feedback_id: str,
                             message_id: str, payload_json: str) -> str:
        ready, payload, sequence, _inflight, active_feedbacks = self._platform_keys(target_platform_code)
        try:
            code, encoded = await self._client.eval(
                _RESULT_PUBLISH, 4, ready, payload, sequence, active_feedbacks,
                feedback_id, message_id, payload_json, self._max_per_platform,
            )
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise FeedbackResultDuplicateError(str(encoded))
        if status == -2:
            raise FeedbackResultQueueFullError()
        return str(encoded)

    async def pull_result(self, target_platform_code: str) -> tuple[str, int] | None:
        ready, payload, _sequence, inflight, _active = self._platform_keys(target_platform_code)
        try:
            found, encoded, deadline = await self._client.eval(
                _RESULT_PULL, 3, ready, payload, inflight, self._lease_seconds,
            )
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        if int(found) == 0:
            return None
        return str(encoded), int(deadline)

    async def ack_result(self, target_platform_code: str, message_id: str) -> bool:
        _ready, payload, _sequence, inflight, active_feedbacks = self._platform_keys(target_platform_code)
        receipt = self._ack_receipt_key(target_platform_code, message_id)
        try:
            (code,) = await self._client.eval(
                _RESULT_ACK, 4, payload, inflight, active_feedbacks, receipt,
                message_id, self._receipt_ttl,
            )
        except RedisError:
            raise FeedbackStorageUnavailableError() from None
        status = int(code)
        if status == 0:
            raise FeedbackResultAckConflictError()
        return status == 2
