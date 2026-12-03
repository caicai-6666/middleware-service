"""用户反馈截图落盘、内容指纹与结批 ack 清理。"""

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.config.platform import PROJECT_ROOT

ALLOWED_FEEDBACK_IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "webp"})
FEEDBACK_IMAGE_EXTENSION_PATTERN = r"^(?:png|jpg|jpeg|webp)$"


class FeedbackFileReference(BaseModel):
    file_id: str = Field(description="中间件生成的截图唯一标识，用于 resource/feedbacks 下载接口。")
    file_extension: str = Field(description="显式上传的图片后缀，小写、不带点，仅支持 png、jpg、jpeg、webp。")


@dataclass(frozen=True)
class SavedFeedbackFile:
    reference: FeedbackFileReference
    sha256: str


class FeedbackFileTooLargeError(Exception):
    """单张反馈截图超过允许字节数。"""


class FeedbackFileStorageError(Exception):
    """反馈截图写入或清理失败。"""


class FeedbackFileStore:
    def __init__(self, directory: Path | None = None, max_files: int = 5,
                 max_file_bytes: int = 10485760):
        self.directory = directory if directory is not None else PROJECT_ROOT / "data/feedback/file"
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes

    def validate(self, files: list[UploadFile], extensions: list[str]) -> list[str]:
        if len(files) != len(extensions):
            raise ValueError("files 与 file_extensions 数量必须一致，并按相同顺序对应")
        if len(files) > self.max_files:
            raise ValueError(f"单条反馈最多上传 {self.max_files} 张截图")
        if any(not isinstance(ext, str) or ext not in ALLOWED_FEEDBACK_IMAGE_EXTENSIONS for ext in extensions):
            raise ValueError("file_extensions 仅允许小写无点图片后缀：png、jpg、jpeg、webp")
        return list(extensions)

    async def save(self, files: list[UploadFile], extensions: list[str]) -> list[SavedFeedbackFile]:
        extensions = self.validate(files, extensions)
        if not files:
            return []

        def write_all():
            self.directory.mkdir(parents=True, exist_ok=True)
            created: list[Path] = []
            saved: list[SavedFeedbackFile] = []
            try:
                for upload, extension in zip(files, extensions, strict=True):
                    reference = FeedbackFileReference(file_id=uuid4().hex, file_extension=extension)
                    path = self.directory / f"{reference.file_id}.{extension}"
                    digest = hashlib.sha256()
                    size = 0
                    with path.open("xb") as output:
                        created.append(path)
                        upload.file.seek(0)
                        while chunk := upload.file.read(1024 * 1024):
                            size += len(chunk)
                            if size > self.max_file_bytes:
                                raise FeedbackFileTooLargeError()
                            digest.update(chunk)
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                    saved.append(SavedFeedbackFile(reference, digest.hexdigest()))
                return saved
            except BaseException:
                # 任何单张超限、写入失败或取消都必须回滚清理已创建文件，保证零残留。
                for path in created:
                    path.unlink(missing_ok=True)
                raise

        try:
            return await run_in_threadpool(write_all)
        except OSError:
            raise FeedbackFileStorageError() from None

    async def delete(self, files: list[FeedbackFileReference]) -> None:
        if not files:
            return

        def remove_all():
            for reference in files:
                # 只接受服务端生成的 32 位 hex file_id 与白名单后缀，防止删出截图目录。
                if (
                    re.fullmatch(r"[a-f0-9]{32}", reference.file_id) is None
                    or reference.file_extension not in ALLOWED_FEEDBACK_IMAGE_EXTENSIONS
                ):
                    raise FeedbackFileStorageError()
                (self.directory / f"{reference.file_id}.{reference.file_extension}").unlink(missing_ok=True)

        try:
            await run_in_threadpool(remove_all)
        except OSError:
            raise FeedbackFileStorageError() from None
