"""主 Agent 双向异步消息总线（agent-channel）的 Redis + Lua 原子存储。"""

from dataclasses import dataclass
import json
from urllib.parse import quote

from redis.asyncio import Redis
from redis.exceptions import RedisError


class AgentChannelStorageUnavailableError(Exception):
    """Redis 不可用或操作结果不确定，不向外暴露底层连接错误。"""


class AgentChannelQueueFullError(Exception):
    """单队列积压数量达到上限，保护 Redis 内存。"""


class AgentChannelPayloadConflictError(Exception):
    """同一 message_id 携带了与先前不同的载荷哈希，拒绝覆盖。"""


class AgentChannelAckNotFoundError(Exception):
    """message_id 未处于认领中且不在已确认去重窗口内。"""


class AgentChannelFileNotFoundError(Exception):
    """PDF 临时文件元信息不存在或已过期。"""

    def __init__(self, file_id: str = ""):
        super().__init__(file_id)
        self.file_id = file_id


class AgentChannelFileForbiddenError(Exception):
    """调用方无权绑定或下载该 PDF 临时文件。"""

    def __init__(self, file_id: str = ""):
        super().__init__(file_id)
        self.file_id = file_id


class AgentChannelFileConflictError(Exception):
    """该 PDF 临时文件已绑定至其他消息，禁止劫持复用。"""

    def __init__(self, file_id: str = ""):
        super().__init__(file_id)
        self.file_id = file_id


@dataclass(frozen=True)
class PublishedChannelRecord:
    seq: int
    created_at_unix: str
    duplicate: bool
    attachment_count: int


@dataclass(frozen=True)
class PulledChannelRecord:
    payload_json: str
    meta_json: str
    deadline_ms: int


@dataclass(frozen=True)
class AckedChannelRecord:
    duplicate: bool
    deleted_file_ids: list[str]


# 发布消息（含双阶段幂等校验、队列水位保护与多附件原子绑定）：
# 队列正文仅以原始 UTF-8 JSON 字符串写入 payload Hash，Lua 不对正文做 cjson 编解码。
_PUBLISH_SCRIPT = """
local dedup_raw = redis.call('GET', KEYS[6])
if dedup_raw then
    local existing = cjson.decode(dedup_raw)
    if existing.fingerprint ~= ARGV[2] then
        return {-1, 0, '', 0}
    end
    return {2, tonumber(existing.seq), existing.created_at_unix, tonumber(existing.attachment_count)}
end
if redis.call('LLEN', KEYS[2]) + redis.call('ZCARD', KEYS[3]) >= tonumber(ARGV[4]) then
    return {-2, 0, '', 0}
end
local file_count = #KEYS - 6
local decoded_files = {}
for i = 1, file_count do
    local fraw = redis.call('GET', KEYS[6 + i])
    local fid = ARGV[9 + i]
    if not fraw then
        return {-3, 0, fid, 0}
    end
    local fmeta = cjson.decode(fraw)
    if fmeta.uploader_platform_code ~= ARGV[7] then
        return {-4, 0, fid, 0}
    end
    local bound_mid = fmeta.bound_message_id
    if bound_mid and bound_mid ~= cjson.null and bound_mid ~= '' then
        if fmeta.bound_channel ~= ARGV[6] or bound_mid ~= ARGV[1] then
            return {-5, 0, fid, 0}
        end
    end
    decoded_files[i] = fmeta
end
local file_ids = {}
local attachments = {}
for i = 1, file_count do
    local fmeta = decoded_files[i]
    fmeta.bound_channel = ARGV[6]
    fmeta.bound_message_id = ARGV[1]
    fmeta.consumer_platform_code = ARGV[8]
    redis.call('SET', KEYS[6 + i], cjson.encode(fmeta), 'EX', tonumber(ARGV[9]))
    file_ids[i] = fmeta.file_id
    attachments[i] = {
        file_id = fmeta.file_id,
        filename = fmeta.filename,
        mime_type = fmeta.mime_type,
        size_bytes = fmeta.size_bytes,
        sha256 = fmeta.sha256
    }
end
local clock = redis.call('TIME')
local timestamp = clock[1] .. '.' .. string.rep('0', 6 - string.len(clock[2])) .. clock[2]
local seq = tonumber(redis.call('INCR', KEYS[1]))
local meta_obj = {
    seq = seq,
    created_at_unix = timestamp,
    file_ids = file_ids,
    attachments = attachments
}
redis.call('HSET', KEYS[4], ARGV[1], ARGV[3])
redis.call('HSET', KEYS[5], ARGV[1], cjson.encode(meta_obj))
redis.call('RPUSH', KEYS[2], ARGV[1])
redis.call('SET', KEYS[6], cjson.encode({
    fingerprint = ARGV[2],
    seq = seq,
    created_at_unix = timestamp,
    attachment_count = file_count
}), 'EX', tonumber(ARGV[5]))
return {1, seq, timestamp, file_count}
"""

# 认领一条消息：先检查并续期最早过期的在途租约，再从 ready 队列头部 LPOP。
_PULL_SCRIPT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local deadline = now + tonumber(ARGV[1]) * 1000
while true do
    local expired = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', now, 'LIMIT', 0, 1)
    if #expired == 0 then
        break
    end
    local mid = expired[1]
    local payload = redis.call('HGET', KEYS[3], mid)
    local meta_val = redis.call('HGET', KEYS[4], mid)
    if payload and meta_val then
        redis.call('ZADD', KEYS[2], deadline, mid)
        return {1, payload, meta_val, deadline}
    end
    redis.call('ZREM', KEYS[2], mid)
end
while true do
    local mid = redis.call('LPOP', KEYS[1])
    if not mid then
        return {0, '', '', 0}
    end
    local payload = redis.call('HGET', KEYS[3], mid)
    local meta_val = redis.call('HGET', KEYS[4], mid)
    if payload and meta_val then
        redis.call('ZADD', KEYS[2], deadline, mid)
        return {1, payload, meta_val, deadline}
    end
end
"""

# 确认移除消息：清理在途状态与消息正文、删除已绑定文件的 Redis 元信息，并支持去重窗口内幂等 ack。
_ACK_SCRIPT = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
    local meta_raw = redis.call('HGET', KEYS[3], ARGV[1])
    redis.call('ZREM', KEYS[1], ARGV[1])
    redis.call('HDEL', KEYS[2], ARGV[1])
    redis.call('HDEL', KEYS[3], ARGV[1])
    redis.call('SET', KEYS[4], '1', 'EX', tonumber(ARGV[2]))
    local deleted = {}
    if meta_raw then
        local meta = cjson.decode(meta_raw)
        if type(meta.file_ids) == 'table' then
            for _, fid in ipairs(meta.file_ids) do
                local fkey = ARGV[4] .. fid
                local fraw = redis.call('GET', fkey)
                if fraw then
                    local fmeta = cjson.decode(fraw)
                    if fmeta.bound_channel == ARGV[3] and fmeta.bound_message_id == ARGV[1] then
                        redis.call('DEL', fkey)
                        table.insert(deleted, fid)
                    end
                end
            end
        end
    end
    return {1, #deleted > 0 and cjson.encode(deleted) or '[]'}
elseif redis.call('EXISTS', KEYS[4]) == 1 then
    return {2, '[]'}
else
    return {0, '[]'}
end
"""


class RedisAgentChannelStore:
    """管理上行全局队列 to-ops、隔离下行队列 to-app:<platform> 与临时 PDF 元数据。"""

    def __init__(
        self,
        client: Redis,
        key_prefix: str,
        *,
        lease_seconds: int = 60,
        dedup_ttl_seconds: int = 604800,
        max_queue_depth: int = 10000,
        file_ttl_seconds: int = 604800,
    ):
        self._client = client
        self._prefix = key_prefix
        self._lease_seconds = lease_seconds
        self._dedup_ttl_seconds = dedup_ttl_seconds
        self._max_queue_depth = max_queue_depth
        self._file_ttl_seconds = file_ttl_seconds
        self._file_key_prefix = f"{key_prefix}:agent_channel:file:"

    def _channel_keys(self, channel_name: str) -> tuple[str, str, str, str, str]:
        base = f"{self._prefix}:agent_channel:{channel_name}"
        return (
            f"{base}:seq",
            f"{base}:ready",
            f"{base}:inflight",
            f"{base}:payload",
            f"{base}:meta",
        )

    def _dedup_key(self, channel_name: str, message_id: str) -> str:
        return f"{self._prefix}:agent_channel:{channel_name}:dedup:{quote(message_id, safe='')}"

    def _acked_key(self, channel_name: str, message_id: str) -> str:
        return f"{self._prefix}:agent_channel:{channel_name}:acked:{quote(message_id, safe='')}"

    def file_key(self, file_id: str) -> str:
        return f"{self._file_key_prefix}{file_id}"

    async def publish(
        self,
        *,
        channel_name: str,
        message_id: str,
        fingerprint: str,
        payload_json: str,
        caller_platform_code: str,
        consumer_platform_code: str,
        attachment_file_ids: list[str],
    ) -> PublishedChannelRecord:
        seq_k, ready_k, inflight_k, payload_k, meta_k = self._channel_keys(channel_name)
        dedup_k = self._dedup_key(channel_name, message_id)
        file_keys = [self.file_key(fid) for fid in attachment_file_ids]
        keys = [seq_k, ready_k, inflight_k, payload_k, meta_k, dedup_k, *file_keys]
        args = [
            message_id,
            fingerprint,
            payload_json,
            self._max_queue_depth,
            self._dedup_ttl_seconds,
            channel_name,
            caller_platform_code,
            consumer_platform_code,
            self._file_ttl_seconds,
            *attachment_file_ids,
        ]
        try:
            code, seq, created_or_fid, attachment_count = await self._client.eval(
                _PUBLISH_SCRIPT, len(keys), *keys, *args
            )
        except RedisError:
            raise AgentChannelStorageUnavailableError() from None
        status = int(code)
        if status == -1:
            raise AgentChannelPayloadConflictError()
        if status == -2:
            raise AgentChannelQueueFullError()
        if status == -3:
            raise AgentChannelFileNotFoundError(str(created_or_fid))
        if status == -4:
            raise AgentChannelFileForbiddenError(str(created_or_fid))
        if status == -5:
            raise AgentChannelFileConflictError(str(created_or_fid))
        return PublishedChannelRecord(
            seq=int(seq),
            created_at_unix=str(created_or_fid),
            duplicate=status == 2,
            attachment_count=int(attachment_count),
        )

    async def pull(self, channel_name: str) -> PulledChannelRecord | None:
        _seq_k, ready_k, inflight_k, payload_k, meta_k = self._channel_keys(channel_name)
        try:
            found, payload_json, meta_json, deadline_ms = await self._client.eval(
                _PULL_SCRIPT, 4, ready_k, inflight_k, payload_k, meta_k, self._lease_seconds
            )
        except RedisError:
            raise AgentChannelStorageUnavailableError() from None
        if int(found) == 0:
            return None
        return PulledChannelRecord(
            payload_json=str(payload_json),
            meta_json=str(meta_json),
            deadline_ms=int(deadline_ms),
        )

    async def ack(self, channel_name: str, message_id: str) -> AckedChannelRecord:
        _seq_k, _ready_k, inflight_k, payload_k, meta_k = self._channel_keys(channel_name)
        acked_k = self._acked_key(channel_name, message_id)
        try:
            code, deleted_json = await self._client.eval(
                _ACK_SCRIPT,
                4,
                inflight_k,
                payload_k,
                meta_k,
                acked_k,
                message_id,
                self._dedup_ttl_seconds,
                channel_name,
                self._file_key_prefix,
            )
        except RedisError:
            raise AgentChannelStorageUnavailableError() from None
        status = int(code)
        if status == 0:
            raise AgentChannelAckNotFoundError()
        parsed_deleted = json.loads(str(deleted_json)) if deleted_json else []
        return AckedChannelRecord(
            duplicate=status == 2,
            deleted_file_ids=parsed_deleted if isinstance(parsed_deleted, list) else [],
        )

    async def save_file_meta(self, file_id: str, meta: dict, ttl_seconds: int) -> None:
        try:
            await self._client.set(self.file_key(file_id), json.dumps(meta, ensure_ascii=False), ex=ttl_seconds)
        except RedisError:
            raise AgentChannelStorageUnavailableError() from None

    async def get_file_meta(self, file_id: str) -> dict | None:
        try:
            raw = await self._client.get(self.file_key(file_id))
        except RedisError:
            raise AgentChannelStorageUnavailableError() from None
        if raw is None:
            return None
        return json.loads(raw)

    async def existing_file_ids(self, file_ids: list[str]) -> set[str]:
        if not file_ids:
            return set()
        try:
            async with self._client.pipeline(transaction=False) as pipe:
                for fid in file_ids:
                    pipe.exists(self.file_key(fid))
                results = await pipe.execute()
        except RedisError:
            raise AgentChannelStorageUnavailableError() from None
        return {fid for fid, exists in zip(file_ids, results, strict=True) if int(exists) > 0}
