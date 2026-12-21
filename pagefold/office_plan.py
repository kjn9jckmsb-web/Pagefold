"""后台办公任务的不可变选项。协议解析不依赖 Qt、图像解码器或 Office。"""

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from types import MappingProxyType

from .model import MAX_FILES, UserError

OCR = "convert.ocr"
SCAN = "convert.scan"
PRINT = "convert.print"
OFFICE = "convert.office"
DIFF = "documents.diff"
PIPELINE = "documents.pipeline"
PRO_TOOLS = (OCR, SCAN, PRINT, OFFICE, DIFF, PIPELINE)
FORMATS = ("pdf", "docx", "xlsx", "pptx", "md")
STEPS = MappingProxyType(
    {
        SCAN: "去阴影与自动纠偏",
        PRINT: "A4 每面 2 页",
        OCR: "中英 OCR 可搜索副本",
        "convert.compress": "无损压缩",
    }
)
LANGS = ("chi_sim+eng", "chi_sim", "eng")
MODES = ("single", "duplex", "booklet")


def policy(tool: str) -> tuple[frozenset[str], int, int]:
    if tool == OFFICE:
        return frozenset("." + s for s in FORMATS), 1, 1
    if tool == DIFF:
        return frozenset({".pdf"}), 2, 2
    return frozenset({".pdf"}), 1, MAX_FILES if tool == PIPELINE else 1


@dataclass(frozen=True, slots=True)
class Plan:
    language: str = LANGS[0]
    searchable: bool = True
    shadows: bool = True
    straighten: bool = True
    split: int = 0
    nup: int = 2
    mode: str = "single"
    margin: int = 10
    target: str = "pdf"
    steps: Sequence[str] = ()

    def __post_init__(self) -> None:
        if (
            self.language not in LANGS
            or self.target not in FORMATS
            or self.mode not in MODES
            or any(type(v) is not bool for v in (self.searchable, self.shadows, self.straighten))
            or type(self.split) is not int
            or (self.split != 0 and not 20 <= self.split <= 80)
            or type(self.margin) is not int
            or not 5 <= self.margin <= 30
            or type(self.nup) is not int
            or self.nup not in (2, 4, 6)
            or (self.mode == "booklet" and self.nup != 2)
            or not isinstance(self.steps, (tuple, list))
            or len(self.steps) > len(STEPS)
            or any(not isinstance(s, str) or s not in STEPS for s in self.steps)
            or len(set(self.steps)) != len(self.steps)
        ):
            raise UserError("办公任务选项无效，请检查参数或流水线顺序。")
        object.__setattr__(self, "steps", tuple(self.steps))

    def validate(self, tool: str, paths: Sequence[Path], write: bool) -> None:
        allowed = {
            OCR: {"language", "searchable"},
            SCAN: {"shadows", "straighten", "split"},
            PRINT: {"nup", "mode", "margin"},
            OFFICE: {"target"},
            DIFF: set(),
            PIPELINE: {"steps"},
        }
        if tool not in allowed or any(
            k not in allowed[tool] and getattr(self, k) != v for k, v in asdict(Plan()).items()
        ):
            raise UserError("选项与工具不匹配。")
        if tool == SCAN and not (self.shadows or self.straighten or self.split):
            raise UserError("请至少启用一项增强操作。")
        if tool == OFFICE and write and paths[0].suffix.lower() == "." + self.target:
            raise UserError("请选择与原文件不同的输出格式。")
        if tool == PIPELINE:
            if not self.steps:
                raise UserError("请添加至少一个步骤。")
            if (
                OCR in self.steps
                and SCAN in self.steps
                and self.steps.index(SCAN) > self.steps.index(OCR)
            ):
                raise UserError("增强会重建页面，请先增强再识别文字。")

    def outputs(self, tool: str, count: int) -> int:
        if tool == PIPELINE:
            return count
        return 2 if tool == OCR and self.searchable else 1

    def body(self) -> dict[str, object]:
        return {**asdict(self), "steps": list(self.steps)}


def parse_plan(value: object) -> Plan:
    if (
        not isinstance(value, dict)
        or value.keys() != Plan().body().keys()
        or not isinstance(value["steps"], list)
    ):
        raise UserError("办公任务参数不完整。")
    return Plan(**value)
