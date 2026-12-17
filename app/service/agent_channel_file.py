"""主 Agent 双向消息总线（agent-channel）纯 PDF 临时文件中转、流式校验与孤儿清理。"""

from dataclasses import dataclass, field
import errno
import hashlib
import os
from pathlib import Path
import re
import stat
import time
from typing import BinaryIO
from uuid import uuid4

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.config.platform import PROJECT_ROOT

PDF_MAGIC_HEADER = b"%PDF-"
STORED_PDF_ID_PATTERN = re.compile(r"^file_[0-9a-f]{32}$")
STORED_PDF_FILENAME_PATTERN = re.compile(r"^(file_[0-9a-f]{32})\.pdf$")


class AgentChannelInvalidMediaTypeError(Exception):
    """文件非合规 PDF（扩展名、Content-Type 或 %PDF- 文件头魔数不匹配）。"""


class AgentChannelEmptyFileError(Exception):
    """上传 PDF 为 0 字节空文件。"""


class AgentChannelFileTooLargeError(Exception):
    """上传 PDF 超过单文件字节上限。"""


class AgentChannelFileDiskError(Exception):
    """临时 PDF 落盘、打开或删除失败。"""


@dataclass(frozen=True)
class SavedAgentChannelPdf:
    file_id: str
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class OpenedPdfResource:
    file: BinaryIO = field(repr=False)
    disk_size: int


def sanitize_pdf_filename(raw_name: str | None) -> str:
    """清洗并校验原始文件名：去路径与控制字符后非空且必须以 .pdf 结尾。"""
    if not isinstance(raw_name, str):
        raise AgentChannelInvalidMediaTypeError("必须提供有效的 .pdf 文件名")
    basename = raw_name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in basename if ord(ch) >= 32 and ord(ch) != 127 and ch != '"').strip()
    if not cleaned or len(cleaned) > 255 or not cleaned.lower().endswith(".pdf"):
        raise AgentChannelInvalidMediaTypeError("仅允许扩展名为 .pdf 的 PDF 文件")
    return cleaned


class AgentChannelFileStore:
    """管理临时 PDF 磁盘落盘、只读打开与孤儿清理。"""

    def __init__(self, directory: Path | None = None, *, max_file_bytes: int = 20971520):
        self.directory = directory if directory is not None else PROJECT_ROOT / "data/agent-channel-files"
        self.max_file_bytes = max_file_bytes

    def _pdf_path(self, file_id: str) -> Path:
        if STORED_PDF_ID_PATTERN.fullmatch(file_id) is None:
            raise ValueError("非法存储 file_id")
        return self.directory / f"{file_id}.pdf"

    async def save_pdf(self, upload: UploadFile) -> SavedAgentChannelPdf:
        filename = sanitize_pdf_filename(upload.filename)
        media_type = (upload.content_type or "").split(";", 1)[0].strip().lower()
        if media_type != "application/pdf":
            raise AgentChannelInvalidMediaTypeError("Content-Type 必须为 application/pdf")

        file_id = f"file_{uuid4().hex}"
        target_path = self._pdf_path(file_id)

        def write_and_verify() -> SavedAgentChannelPdf:
            self.directory.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            size = 0
            header = bytearray()
            header_checked = False
            created = False
            try:
                upload.file.seek(0)
                with target_path.open("xb") as out:
                    created = True
                    while chunk := upload.file.read(1024 * 1024):
                        size += len(chunk)
                        if size > self.max_file_bytes:
                            raise AgentChannelFileTooLargeError()
                        if not header_checked:
                            need = 5 - len(header)
                            header.extend(chunk[:need])
                            if len(header) >= 5:
                                if bytes(header[:5]) != PDF_MAGIC_HEADER:
                                    raise AgentChannelInvalidMediaTypeError("文件内容不是合法 PDF（缺少 %PDF- 文件头）")
                                header_checked = True
                        digest.update(chunk)
                        out.write(chunk)
                    if size == 0:
                        raise AgentChannelEmptyFileError()
                    if not header_checked:
                        raise AgentChannelInvalidMediaTypeError("文件内容不是合法 PDF（不足 %PDF- 文件头）")
                    out.flush()
                    os.fsync(out.fileno())
                return SavedAgentChannelPdf(
                    file_id=file_id,
                    filename=filename,
                    mime_type="application/pdf",
                    size_bytes=size,
                    sha256=digest.hexdigest(),
                )
            except BaseException:
                if created:
                    target_path.unlink(missing_ok=True)
                raise

        try:
            return await run_in_threadpool(write_and_verify)
        except OSError:
            raise AgentChannelFileDiskError() from None

    async def open_pdf(self, file_id: str) -> OpenedPdfResource | None:
        if STORED_PDF_ID_PATTERN.fullmatch(file_id) is None:
            return None
        target_path = self._pdf_path(file_id)

        def open_handle() -> OpenedPdfResource | None:
            descriptor = None
            try:
                descriptor = os.open(target_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode):
                    return None
                handle = os.fdopen(descriptor, "rb")
                descriptor = None
                return OpenedPdfResource(file=handle, disk_size=info.st_size)
            except (FileNotFoundError, NotADirectoryError):
                return None
            except OSError as error:
                if error.errno == errno.ELOOP:
                    return None
                raise AgentChannelFileDiskError() from None
            finally:
                if descriptor is not None:
                    os.close(descriptor)

        return await run_in_threadpool(open_handle)

    async def delete_pdfs(self, file_ids: list[str]) -> int:
        valid_paths = [self._pdf_path(fid) for fid in file_ids if STORED_PDF_ID_PATTERN.fullmatch(fid) is not None]
        if not valid_paths:
            return 0

        def remove_files() -> int:
            removed = 0
            for path in valid_paths:
                if path.exists():
                    path.unlink(missing_ok=True)
                    removed += 1
            return removed

        try:
            return await run_in_threadpool(remove_files)
        except OSError:
            raise AgentChannelFileDiskError() from None

    async def list_candidate_pdf_ids(self, *, min_age_seconds: float = 10.0) -> list[str]:
        def scan() -> list[str]:
            if not self.directory.is_dir():
                return []
            cutoff = time.time() - min_age_seconds
            candidates: list[str] = []
            for entry in self.directory.iterdir():
                match = STORED_PDF_FILENAME_PATTERN.fullmatch(entry.name)
                if match is None:
                    continue
                try:
                    info = entry.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
                    candidates.append(match.group(1))
            return candidates

        return await run_in_threadpool(scan)
