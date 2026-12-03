"""用户反馈收集通道、批次容量及处理结果队列配置。"""

import os
import re
from dataclasses import dataclass

from dotenv import dotenv_values

from app.config.platform import PROJECT_ROOT

PLATFORM_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")


@dataclass(frozen=True)
class FeedbackSettings:
    ops_platform_code: str = "ops-platform"
    max_files_per_feedback: int = 5
    max_file_bytes: int = 10485760
    max_items_per_batch: int = 5000
    batch_ack_receipt_ttl_seconds: int = 86400
    result_max_per_platform: int = 1000
    result_lease_seconds: int = 300
    result_receipt_ttl_seconds: int = 86400

    def __post_init__(self):
        if (
            not isinstance(self.ops_platform_code, str)
            or not PLATFORM_CODE_PATTERN.fullmatch(self.ops_platform_code)
        ):
            raise ValueError("FEEDBACK_OPS_PLATFORM_CODE 必须为合法的平台代号。")
        for key, value in [
            ("FEEDBACK_MAX_FILES", self.max_files_per_feedback),
            ("FEEDBACK_MAX_FILE_BYTES", self.max_file_bytes),
            ("FEEDBACK_MAX_ITEMS_PER_BATCH", self.max_items_per_batch),
            ("FEEDBACK_BATCH_ACK_RECEIPT_TTL_SECONDS", self.batch_ack_receipt_ttl_seconds),
            ("FEEDBACK_RESULT_MAX_PER_PLATFORM", self.result_max_per_platform),
            ("FEEDBACK_RESULT_LEASE_SECONDS", self.result_lease_seconds),
            ("FEEDBACK_RESULT_RECEIPT_TTL_SECONDS", self.result_receipt_ttl_seconds),
        ]:
            if type(value) is not int or value <= 0:
                raise ValueError(f"{key} 必须为正整数。")
        if self.result_receipt_ttl_seconds < self.result_lease_seconds:
            raise ValueError("FEEDBACK_RESULT_RECEIPT_TTL_SECONDS 不能小于 FEEDBACK_RESULT_LEASE_SECONDS。")


def load_feedback_settings() -> FeedbackSettings:
    values = {**dotenv_values(PROJECT_ROOT / ".env", interpolate=False), **os.environ}

    ops_platform_code = values.get("FEEDBACK_OPS_PLATFORM_CODE", "ops-platform")
    if not isinstance(ops_platform_code, str) or not ops_platform_code.strip():
        raise ValueError("FEEDBACK_OPS_PLATFORM_CODE 必须配置为非空字符串。")
    ops_platform_code = ops_platform_code.strip()

    def positive(key: str, default: int) -> int:
        try:
            value = int(values.get(key, str(default)))
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须为正整数。") from None
        if value <= 0:
            raise ValueError(f"{key} 必须为正整数。")
        return value

    return FeedbackSettings(
        ops_platform_code=ops_platform_code,
        max_files_per_feedback=positive("FEEDBACK_MAX_FILES", 5),
        max_file_bytes=positive("FEEDBACK_MAX_FILE_BYTES", 10485760),
        max_items_per_batch=positive("FEEDBACK_MAX_ITEMS_PER_BATCH", 5000),
        batch_ack_receipt_ttl_seconds=positive("FEEDBACK_BATCH_ACK_RECEIPT_TTL_SECONDS", 86400),
        result_max_per_platform=positive("FEEDBACK_RESULT_MAX_PER_PLATFORM", 1000),
        result_lease_seconds=positive("FEEDBACK_RESULT_LEASE_SECONDS", 300),
        result_receipt_ttl_seconds=positive("FEEDBACK_RESULT_RECEIPT_TTL_SECONDS", 86400),
    )
