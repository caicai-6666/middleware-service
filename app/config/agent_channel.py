"""主 Agent 双向异步消息总线（agent-channel）配置。"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from app.config.feedback import PLATFORM_CODE_PATTERN
from app.config.platform import PROJECT_ROOT


@dataclass(frozen=True)
class AgentChannelSettings:
    lease_seconds: int = 60
    dedup_ttl_seconds: int = 604800
    max_content_bytes: int = 262144
    max_queue_depth: int = 10000
    allowed_platforms: frozenset[str] = frozenset()
    file_dir: Path = PROJECT_ROOT / "data/agent-channel-files"
    max_file_bytes: int = 20971520
    max_attachments_per_message: int = 5
    unbound_file_ttl_seconds: int = 3600
    file_ttl_seconds: int = 604800
    janitor_interval_seconds: int = 300

    def __post_init__(self):
        for key, value in [
            ("AGENT_CHANNEL_LEASE_SECONDS", self.lease_seconds),
            ("AGENT_CHANNEL_DEDUP_TTL_SECONDS", self.dedup_ttl_seconds),
            ("AGENT_CHANNEL_MAX_CONTENT_BYTES", self.max_content_bytes),
            ("AGENT_CHANNEL_MAX_QUEUE_DEPTH", self.max_queue_depth),
            ("AGENT_CHANNEL_MAX_FILE_BYTES", self.max_file_bytes),
            ("AGENT_CHANNEL_MAX_ATTACHMENTS_PER_MESSAGE", self.max_attachments_per_message),
            ("AGENT_CHANNEL_UNBOUND_FILE_TTL_SECONDS", self.unbound_file_ttl_seconds),
            ("AGENT_CHANNEL_FILE_TTL_SECONDS", self.file_ttl_seconds),
            ("AGENT_CHANNEL_JANITOR_INTERVAL_SECONDS", self.janitor_interval_seconds),
        ]:
            if type(value) is not int or value <= 0:
                raise ValueError(f"{key} 必须为正整数。")
        if self.dedup_ttl_seconds < self.lease_seconds:
            raise ValueError("AGENT_CHANNEL_DEDUP_TTL_SECONDS 不能小于 AGENT_CHANNEL_LEASE_SECONDS。")
        if self.file_ttl_seconds < self.lease_seconds:
            raise ValueError("AGENT_CHANNEL_FILE_TTL_SECONDS 不能小于 AGENT_CHANNEL_LEASE_SECONDS。")
        for code in self.allowed_platforms:
            if not isinstance(code, str) or not PLATFORM_CODE_PATTERN.fullmatch(code):
                raise ValueError(f"AGENT_CHANNEL_ALLOWED_PLATFORMS 包含非法平台代号: {code!r}")


def load_agent_channel_settings() -> AgentChannelSettings:
    values = {**dotenv_values(PROJECT_ROOT / ".env", interpolate=False), **os.environ}

    def positive(key: str, default: int) -> int:
        try:
            value = int(values.get(key, str(default)))
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须为正整数。") from None
        if value <= 0:
            raise ValueError(f"{key} 必须为正整数。")
        return value

    raw_allowed = values.get("AGENT_CHANNEL_ALLOWED_PLATFORMS", "")
    if raw_allowed is None:
        raw_allowed = ""
    if not isinstance(raw_allowed, str):
        raise ValueError("AGENT_CHANNEL_ALLOWED_PLATFORMS 必须为逗号分隔字符串。")
    allowed_platforms = frozenset(item.strip() for item in raw_allowed.split(",") if item.strip())

    raw_dir = values.get("AGENT_CHANNEL_FILE_DIR", "data/agent-channel-files")
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        raise ValueError("AGENT_CHANNEL_FILE_DIR 必须配置为非空路径。")
    file_dir = Path(raw_dir.strip())
    if not file_dir.is_absolute():
        file_dir = PROJECT_ROOT / file_dir

    return AgentChannelSettings(
        lease_seconds=positive("AGENT_CHANNEL_LEASE_SECONDS", 60),
        dedup_ttl_seconds=positive("AGENT_CHANNEL_DEDUP_TTL_SECONDS", 604800),
        max_content_bytes=positive("AGENT_CHANNEL_MAX_CONTENT_BYTES", 262144),
        max_queue_depth=positive("AGENT_CHANNEL_MAX_QUEUE_DEPTH", 10000),
        allowed_platforms=allowed_platforms,
        file_dir=file_dir,
        max_file_bytes=positive("AGENT_CHANNEL_MAX_FILE_BYTES", 20971520),
        max_attachments_per_message=positive("AGENT_CHANNEL_MAX_ATTACHMENTS_PER_MESSAGE", 5),
        unbound_file_ttl_seconds=positive("AGENT_CHANNEL_UNBOUND_FILE_TTL_SECONDS", 3600),
        file_ttl_seconds=positive("AGENT_CHANNEL_FILE_TTL_SECONDS", 604800),
        janitor_interval_seconds=positive("AGENT_CHANNEL_JANITOR_INTERVAL_SECONDS", 300),
    )
