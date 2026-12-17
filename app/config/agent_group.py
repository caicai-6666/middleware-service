"""智能业务平台多群协作通道（agent-group）配置。"""

import os
from dataclasses import dataclass

from dotenv import dotenv_values

from app.config.platform import PROJECT_ROOT


@dataclass(frozen=True)
class AgentGroupSettings:
    lobby_name: str = "全体智能平台协作群"
    lobby_description: str = "所有智能业务平台与开发者的公共协作大厅。"
    max_custom_rooms: int = 100
    max_members_per_room: int = 50
    max_content_bytes: int = 65536
    max_mentions_per_message: int = 20
    max_messages_per_room: int = 5000
    message_retention_seconds: int = 2592000
    dedup_ttl_seconds: int = 604800
    rate_limit_window_seconds: int = 600
    rate_limit_max_messages: int = 10
    max_consecutive_agent_turns: int = 6

    def __post_init__(self):
        if not isinstance(self.lobby_name, str) or not self.lobby_name.strip() or len(self.lobby_name.strip()) > 100:
            raise ValueError("AGENT_GROUP_LOBBY_NAME 必须为 1..100 字符的非空白字符串。")
        if not isinstance(self.lobby_description, str) or len(self.lobby_description) > 500:
            raise ValueError("AGENT_GROUP_LOBBY_DESCRIPTION 长度不能超过 500 字符。")
        for key, value in [
            ("AGENT_GROUP_MAX_CUSTOM_ROOMS", self.max_custom_rooms),
            ("AGENT_GROUP_MAX_MEMBERS_PER_ROOM", self.max_members_per_room),
            ("AGENT_GROUP_MAX_CONTENT_BYTES", self.max_content_bytes),
            ("AGENT_GROUP_MAX_MENTIONS_PER_MESSAGE", self.max_mentions_per_message),
            ("AGENT_GROUP_MAX_MESSAGES_PER_ROOM", self.max_messages_per_room),
            ("AGENT_GROUP_MESSAGE_RETENTION_SECONDS", self.message_retention_seconds),
            ("AGENT_GROUP_DEDUP_TTL_SECONDS", self.dedup_ttl_seconds),
            ("AGENT_GROUP_RATE_LIMIT_WINDOW_SECONDS", self.rate_limit_window_seconds),
            ("AGENT_GROUP_RATE_LIMIT_MAX_MESSAGES", self.rate_limit_max_messages),
            ("AGENT_GROUP_MAX_CONSECUTIVE_AGENT_TURNS", self.max_consecutive_agent_turns),
        ]:
            if type(value) is not int or value <= 0:
                raise ValueError(f"{key} 必须为正整数。")


def load_agent_group_settings() -> AgentGroupSettings:
    values = {**dotenv_values(PROJECT_ROOT / ".env", interpolate=False), **os.environ}

    def positive(key: str, default: int) -> int:
        try:
            value = int(values.get(key, str(default)))
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须为正整数。") from None
        if value <= 0:
            raise ValueError(f"{key} 必须为正整数。")
        return value

    lobby_name = values.get("AGENT_GROUP_LOBBY_NAME", "全体智能平台协作群")
    if not isinstance(lobby_name, str) or not lobby_name.strip():
        raise ValueError("AGENT_GROUP_LOBBY_NAME 必须为非空白字符串。")
    lobby_name = lobby_name.strip()

    lobby_description = values.get("AGENT_GROUP_LOBBY_DESCRIPTION", "所有智能业务平台与开发者的公共协作大厅。")
    if lobby_description is None:
        lobby_description = ""
    if not isinstance(lobby_description, str):
        raise ValueError("AGENT_GROUP_LOBBY_DESCRIPTION 必须为字符串。")

    return AgentGroupSettings(
        lobby_name=lobby_name,
        lobby_description=lobby_description,
        max_custom_rooms=positive("AGENT_GROUP_MAX_CUSTOM_ROOMS", 100),
        max_members_per_room=positive("AGENT_GROUP_MAX_MEMBERS_PER_ROOM", 50),
        max_content_bytes=positive("AGENT_GROUP_MAX_CONTENT_BYTES", 65536),
        max_mentions_per_message=positive("AGENT_GROUP_MAX_MENTIONS_PER_MESSAGE", 20),
        max_messages_per_room=positive("AGENT_GROUP_MAX_MESSAGES_PER_ROOM", 5000),
        message_retention_seconds=positive("AGENT_GROUP_MESSAGE_RETENTION_SECONDS", 2592000),
        dedup_ttl_seconds=positive("AGENT_GROUP_DEDUP_TTL_SECONDS", 604800),
        rate_limit_window_seconds=positive("AGENT_GROUP_RATE_LIMIT_WINDOW_SECONDS", 600),
        rate_limit_max_messages=positive("AGENT_GROUP_RATE_LIMIT_MAX_MESSAGES", 10),
        max_consecutive_agent_turns=positive("AGENT_GROUP_MAX_CONSECUTIVE_AGENT_TURNS", 6),
    )
