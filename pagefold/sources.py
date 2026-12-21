"""限定输入快照的大小，验证每个实际生成的文件。"""

from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image

from .model import Job, Limits, UserError
from .source_streams import ByteProgress, FileSnapshot, plan_sources, transfer
from .source_streams import open_sources as open_sources


@dataclass(frozen=True, slots=True)
class Snapshot:
    path: Path
    data: bytes
    digest: str

    @property
    def size(self) -> int:
        return len(self.data)

    def open(self) -> BytesIO:
        return BytesIO(self.data)


type InputSnapshot = Snapshot | FileSnapshot


def load_sources(
    job: Job, limits: Limits, *, progress: ByteProgress | None = None
) -> Iterator[Snapshot]:
    """保留旧版 bytes 接口，与文件快照共用同一套分块读取及摘要验证。"""
    entries = plan_sources(job, limits)
    total = sum(entry.info.st_size for entry in entries)
    for entry in entries:
        with entry.open() as source, BytesIO() as data:
            digest = transfer(entry, source, data, total, progress)
            snapshot = Snapshot(entry.path, data.getvalue(), digest)
        yield snapshot


@dataclass(slots=True)
class Output:
    folder: Path
    budget: int
    count: int = 0
    preview_target: tuple[Path, int] | None = None

    def verify(self, path: Path, pages: int = 0) -> None:
        size = path.stat().st_size
        if size == 0 or size > self.budget:
            raise UserError("生成的文件为空或输出总大小超过上限。")
        self.budget -= size
        if path.suffix == ".pdf":
            with pdfium.PdfDocument(str(path)) as doc:
                if len(doc) != pages:
                    raise UserError("输出 PDF 页数校验失败。")
        elif path.suffix == ".txt":
            with path.open(encoding="utf-8-sig") as stream:
                for _line in stream:
                    continue
        else:
            with Image.open(path) as image:
                image.verify()
        self.count += 1
