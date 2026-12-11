"""创意园提审与运维处理结果双向 FIFO 队列配置。"""

import os
from dataclasses import dataclass

from dotenv import dotenv_values

from app.config.feedback import PLATFORM_CODE_PATTERN
from app.config.platform import PROJECT_ROOT


@dataclass(frozen=True)
class IdeaSubmissionSettings:
    source_platform_code: str = "idea-garden"
    queue_max_size: int = 1000
    lease_seconds: int = 300
    receipt_ttl_seconds: int = 86400

    def __post_init__(self):
        if (
            not isinstance(self.source_platform_code, str)
            or not PLATFORM_CODE_PATTERN.fullmatch(self.source_platform_code)
        ):
            raise ValueError("IDEA_SUBMISSION_SOURCE_PLATFORM_CODE 必须为合法的平台代号。")
        for key, value in [
            ("IDEA_SUBMISSION_QUEUE_MAX_SIZE", self.queue_max_size),
            ("IDEA_SUBMISSION_LEASE_SECONDS", self.lease_seconds),
            ("IDEA_SUBMISSION_RECEIPT_TTL_SECONDS", self.receipt_ttl_seconds),
        ]:
            if type(value) is not int or value <= 0:
                raise ValueError(f"{key} 必须为正整数。")
        if self.receipt_ttl_seconds < self.lease_seconds:
            raise ValueError("IDEA_SUBMISSION_RECEIPT_TTL_SECONDS 不能小于 IDEA_SUBMISSION_LEASE_SECONDS。")


def load_idea_submission_settings() -> IdeaSubmissionSettings:
    values = {**dotenv_values(PROJECT_ROOT / ".env", interpolate=False), **os.environ}

    source_platform_code = values.get("IDEA_SUBMISSION_SOURCE_PLATFORM_CODE", "idea-garden")
    if not isinstance(source_platform_code, str) or not source_platform_code.strip():
        raise ValueError("IDEA_SUBMISSION_SOURCE_PLATFORM_CODE 必须配置为非空字符串。")
    source_platform_code = source_platform_code.strip()

    def positive(key: str, default: int) -> int:
        try:
            value = int(values.get(key, str(default)))
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须为正整数。") from None
        if value <= 0:
            raise ValueError(f"{key} 必须为正整数。")
        return value

    return IdeaSubmissionSettings(
        source_platform_code=source_platform_code,
        queue_max_size=positive("IDEA_SUBMISSION_QUEUE_MAX_SIZE", 1000),
        lease_seconds=positive("IDEA_SUBMISSION_LEASE_SECONDS", 300),
        receipt_ttl_seconds=positive("IDEA_SUBMISSION_RECEIPT_TTL_SECONDS", 86400),
    )
