"""固定的本机 PDF 处理器。全批只提交一次，任务登记是唯一可恢复发布点。"""

import hashlib
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path

from .compression import compress
from .model import Limits, Report, UserError
from .office_plan import OCR, PRINT, SCAN, STEPS, Plan
from .printing import impose_pages
from .recognition import ocr
from .scans import scan
from .source_streams import FileSnapshot
from .sources import InputSnapshot


@contextmanager
def _intermediate(path: Path, limits: Limits) -> Iterator[FileSnapshot]:
    size = path.stat().st_size
    if not 0 < size <= limits.max_bytes:
        raise UserError("中间结果超过输入限额，请调整步骤或限额。")
    with ExitStack() as stack:
        stream = stack.enter_context(path.open("rb", buffering=0))
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        yield FileSnapshot(path, size, digest, stream, stack)


def _step(tool: str, source: InputSnapshot, target: Path, limits: Limits, report: Report) -> None:
    if tool == SCAN:
        scan(source, Plan(), limits, target, report)
    elif tool == PRINT:
        impose_pages(source, Plan(), limits, target, report)
    elif tool == OCR:
        ocr(source, Plan(), limits, target, None, report)
    elif tool == "convert.compress":
        compress(source, False, limits, target, report)
    else:
        raise UserError("不支持该流水线步骤。")


def run_batch(
    files: Sequence[InputSnapshot], plan: Plan, limits: Limits, stage: Path, report: Report
) -> str:
    total = len(files) * len(plan.steps)
    if not total:
        raise UserError("流水线为空。")
    remaining = limits.output_bytes
    for n, source in enumerate(files, 1):
        previous: Path | None = None
        final = stage / f"{n:04d}_流水线.pdf"
        for index, step in enumerate(plan.steps):
            completed = (n - 1) * len(plan.steps) + index
            label = f"文件 {n}/{len(files)} · {STEPS[step]}"

            def progress(
                value: int, message: str, base: int = completed, title: str = label
            ) -> None:
                report(20 + 76 * (base * 100 + value) // (total * 100), title + " · " + message)

            progress(0, "准备处理")
            target = final if index + 1 == len(plan.steps) else stage / f"中间步骤{index + 1}.pdf"
            try:
                budget = replace(limits, output_bytes=remaining)
                if previous is None:
                    _step(step, source, target, budget, progress)
                else:
                    with _intermediate(previous, limits) as snapshot:
                        _step(step, snapshot, target, budget, progress)
                    previous.unlink()
            except UserError as exc:
                raise UserError(f"{label} 未完成。{exc}") from exc
            previous = target
        remaining -= final.stat().st_size
        if remaining < 0:
            raise UserError("批处理输出超过总限额。")
    return f"已依序完成 {len(files)} 份文件、{total} 个步骤。结果按输入顺序编号。"
