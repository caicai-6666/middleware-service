"""创意提审与运维处理结果双向 Redis FIFO 队列的 Lua 原子存储。"""

from urllib.parse import quote

from redis.asyncio import Redis
from redis.exceptions import RedisError


class IdeaSubmissionStorageUnavailableError(Exception):
    """创意提审队列存储不可用或操作结果不确定，不向调用方泄露底层 Redis 错误。"""


class IdeaSubmissionDuplicateError(Exception):
    """相同业务去重键已有未确认消息或仍处于回执去重保留期内。"""

    def __init__(self, message_id: str, *, already_acknowledged: bool = False):
        super().__init__(message_id)
        self.message_id = message_id
        self.already_acknowledged = already_acknowledged


class IdeaSubmissionQueueFullError(Exception):
    """当前 FIFO 队列已达到容量上限。"""


class IdeaSubmissionAckConflictError(Exception):
    """目标消息不是当前队列正在认领处理的条目。"""


# 发布入队脚本：绝不对 payload 调用 cjson.decode/encode，既免去 2 MiB Markdown 解析开销，
# 也避免 Lua cjson 将空数组 [] 错误编码为对象 {}。
_FIFO_PUBLISH = """
local existing_mid = redis.call('HGET', KEYS[4], ARGV[1])
if existing_mid then
    return {-1, existing_mid}
end
local acked_mid = redis.call('GET', KEYS[5])
if acked_mid then
    return {-3, acked_mid}
end
if redis.call('HLEN', KEYS[2]) >= tonumber(ARGV[4]) then
    return {-2, ''}
end
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local seq = tostring(redis.call('INCR', KEYS[3]))
local member = string.rep('0', 20 - string.len(seq)) .. seq .. ':' .. ARGV[2]
local meta_val = timestamp .. '\\n' .. ARGV[1]
redis.call('HSET', KEYS[2], ARGV[2], ARGV[3])
redis.call('HSET', KEYS[6], ARGV[2], meta_val)
redis.call('ZADD', KEYS[1], 0, member)
redis.call('HSET', KEYS[4], ARGV[1], ARGV[2])
return {1, timestamp}
"""

_FIFO_PULL = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local running = redis.call('HGETALL', KEYS[3])
if #running > 0 then
    local state = {}
    for i = 1, #running, 2 do state[running[i]] = running[i + 1] end
    local payload = redis.call('HGET', KEYS[2], state.message_id)
    local meta_val = redis.call('HGET', KEYS[4], state.message_id)
    if not payload or not meta_val then
        redis.call('DEL', KEYS[3])
    elseif tonumber(state.expires_at) > now then
        local deadline = now + tonumber(ARGV[1]) * 1000
        redis.call('HSET', KEYS[3], 'expires_at', deadline)
        return {1, payload, meta_val, deadline}
    else
        redis.call('ZADD', KEYS[1], state.score or '0', state.member)
        redis.call('DEL', KEYS[3])
    end
end
while true do
    local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    if #first == 0 then
        return {0, '', '', 0}
    end
    local message_id = string.sub(first[1], 22)
    local payload = redis.call('HGET', KEYS[2], message_id)
    local meta_val = redis.call('HGET', KEYS[4], message_id)
    if payload and meta_val then
        local deadline = now + tonumber(ARGV[1]) * 1000
        redis.call('HSET', KEYS[3], 'message_id', message_id, 'member', first[1], 'score', first[2], 'expires_at', deadline)
        redis.call('ZREM', KEYS[1], first[1])
        return {1, payload, meta_val, deadline}
    end
    redis.call('ZREM', KEYS[1], first[1])
end
"""

_FIFO_ACK = """
if redis.call('EXISTS', KEYS[4]) == 1 then
    return {2}
end
local current_mid = redis.call('HGET', KEYS[2], 'message_id')
if current_mid ~= ARGV[1] then
    return {0}
end
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 0 then
    return {0}
end
local meta_val = redis.call('HGET', KEYS[5], ARGV[1])
redis.call('HDEL', KEYS[1], ARGV[1])
redis.call('HDEL', KEYS[5], ARGV[1])
redis.call('DEL', KEYS[2])
if meta_val then
    local nl = string.find(meta_val, '\\n', 1, true)
    if nl then
        local dedup_key = string.sub(meta_val, nl + 1)
        if dedup_key ~= '' then
            if redis.call('HGET', KEYS[3], dedup_key) == ARGV[1] then
                redis.call('HDEL', KEYS[3], dedup_key)
            end
            redis.call('SET', ARGV[3] .. dedup_key, ARGV[1], 'EX', tonumber(ARGV[2]))
        end
    end
end
redis.call('SET', KEYS[4], ARGV[1], 'EX', tonumber(ARGV[2]))
return {1}
"""


def encode_submission_dedup_key(submission_id: str) -> str:
    return quote(submission_id, safe="")


def encode_result_dedup_key(submission_id: str, status: str) -> str:
    return f"{quote(submission_id, safe='')}:{status}"


class RedisIdeaFifoQueueStore:
    """可复用的单通道 Redis FIFO 队列存储（上行提审与下行结果各自使用独立命名空间）。"""

    def __init__(
        self,
        client: Redis,
        key_prefix: str,
        namespace: str,
        *,
        max_size: int = 1000,
        lease_seconds: int = 300,
        receipt_ttl_seconds: int = 86400,
    ):
        self._client = client
        self._root = f"{key_prefix}:{{{namespace}}}"
        self._max_size = max_size
        self._lease_seconds = lease_seconds
        self._receipt_ttl = receipt_ttl_seconds
        self._ready_key = f"{self._root}:ready"
        self._payload_key = f"{self._root}:payload"
        self._meta_key = f"{self._root}:meta"
        self._sequence_key = f"{self._root}:sequence"
        self._inflight_key = f"{self._root}:inflight"
        self._active_dedup_key = f"{self._root}:active-dedup"
        self._dedup_receipt_prefix = f"{self._root}:dedup-receipt:"

    def _ack_receipt_key(self, message_id: str) -> str:
        return f"{self._root}:ack-receipt:{quote(message_id, safe='')}"

    def _dedup_receipt_key(self, encoded_dedup_key: str) -> str:
        return f"{self._dedup_receipt_prefix}{encoded_dedup_key}"

    async def publish(self, encoded_dedup_key: str, message_id: str, payload_json: str) -> str:
        try:
            code, value = await self._client.eval(
                _FIFO_PUBLISH,
                6,
                self._ready_key,
                self._payload_key,
                self._sequence_key,
                self._active_dedup_key,
                self._dedup_receipt_key(encoded_dedup_key),
                self._meta_key,
                encoded_dedup_key,
                message_id,
                payload_json,
                self._max_size,
            )
        except RedisError:
            raise IdeaSubmissionStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise IdeaSubmissionDuplicateError(str(value), already_acknowledged=False)
        if status == -3:
            raise IdeaSubmissionDuplicateError(str(value), already_acknowledged=True)
        if status == -2:
            raise IdeaSubmissionQueueFullError()
        return str(value)

    async def pull(self) -> tuple[str, str, int] | None:
        try:
            found, payload_json, meta_val, deadline = await self._client.eval(
                _FIFO_PULL,
                4,
                self._ready_key,
                self._payload_key,
                self._inflight_key,
                self._meta_key,
                self._lease_seconds,
            )
        except RedisError:
            raise IdeaSubmissionStorageUnavailableError() from None
        if int(found) == 0:
            return None
        timestamp_unix, _, _dedup = str(meta_val).partition("\n")
        return str(payload_json), timestamp_unix, int(deadline)

    async def ack(self, message_id: str) -> bool:
        try:
            (code,) = await self._client.eval(
                _FIFO_ACK,
                5,
                self._payload_key,
                self._inflight_key,
                self._active_dedup_key,
                self._ack_receipt_key(message_id),
                self._meta_key,
                message_id,
                self._receipt_ttl,
                self._dedup_receipt_prefix,
            )
        except RedisError:
            raise IdeaSubmissionStorageUnavailableError() from None
        status = int(code)
        if status == 0:
            raise IdeaSubmissionAckConflictError()
        return status == 2
