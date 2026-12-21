"""任务协议、配置与页码语法。此模块不依赖 Qt 或 PDF 库。"""

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

type Report = Callable[[int, str], None]
MAX_REQUEST = 262_144
MAX_FILES = 64
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


class UserError(Exception):
    """可以直接显示给用户的错误。"""


class Tool(StrEnum):
    MERGE = "合并 PDF"
    SPLIT = "拆分 PDF"
    TEXT = "提取文字"
    STAMP = "添加水印"
    UNSTAMP = "去水印"
    RENDER = "PDF 转图片"
    COMPOSE = "图片转 PDF"

    @property
    def multiple(self) -> bool:
        return self in (Tool.MERGE, Tool.COMPOSE)

    @property
    def extensions(self) -> set[str]:
        return IMAGE_EXTENSIONS if self == Tool.COMPOSE else {".pdf"}


@dataclass(frozen=True, slots=True)
class LimitRule:
    variable: str
    default: int
    minimum: int
    maximum: int

    def validate(self, value: object) -> int:
        if type(value) is not int or not self.minimum <= value <= self.maximum:
            raise UserError(f"{self.variable} 必须为 {self.minimum} 至 {self.maximum} 的整数。")
        return value

    def parse_env(self, raw: object) -> int:
        # 保留旧环境变量的 ASCII 数字语法，拒绝空白、符号和超长整数。
        value = int(raw) if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,5}", raw) else None
        return self.validate(value)


# JSON 配置和旧进程环境使用相同的 MiB、百万像素、页和秒单位。
LIMIT_RULES: Mapping[str, LimitRule] = MappingProxyType(
    {
        "max_mb": LimitRule("PAGEFOLD_MAX_MB", 128, 1, 512),
        "max_pages": LimitRule("PAGEFOLD_MAX_PAGES", 1000, 1, 5000),
        "max_mp": LimitRule("PAGEFOLD_MAX_MP", 32, 1, 64),
        "timeout": LimitRule("PAGEFOLD_TIMEOUT", 180, 5, 3600),
        "output_mb": LimitRule("PAGEFOLD_OUTPUT_MB", 1024, 1, 4096),
    }
)


def environment_limits(environment: Mapping[str, str]) -> dict[str, int]:
    """仅返回显式设置的项，避免环境默认值覆盖用户偏好。"""
    return {
        key: rule.parse_env(environment[rule.variable])
        for key, rule in LIMIT_RULES.items()
        if rule.variable in environment
    }


def validate_limits(values: Mapping[str, object]) -> dict[str, int]:
    if not isinstance(values, Mapping) or not values.keys() <= LIMIT_RULES.keys():
        raise UserError("存在未知的资源限额。")
    return {key: LIMIT_RULES[key].validate(value) for key, value in values.items()}


@dataclass(frozen=True, slots=True)
class Limits:
    max_bytes: int = LIMIT_RULES["max_mb"].default * 1024**2
    pages: int = LIMIT_RULES["max_pages"].default
    pixels: int = LIMIT_RULES["max_mp"].default * 1_000_000
    timeout: int = LIMIT_RULES["timeout"].default
    output_bytes: int = LIMIT_RULES["output_mb"].default * 1024**2

    @classmethod
    def from_env(cls) -> "Limits":
        return cls.from_values(environment_limits(os.environ))

    @classmethod
    def from_values(cls, values: Mapping[str, int]) -> "Limits":
        """从独立的配置副本构建执行限额，保留旧版环境变量入口。"""
        resolved = {key: rule.default for key, rule in LIMIT_RULES.items()}
        resolved.update(validate_limits(values))
        return cls(
            resolved["max_mb"] * 1024**2,
            resolved["max_pages"],
            resolved["max_mp"] * 1_000_000,
            resolved["timeout"],
            resolved["output_mb"] * 1024**2,
        )


def page_groups(value: str, total: int, every: int = 0) -> list[range]:
    """页号基于 1。先验证端点，防止对极大整数分配内存。"""
    if total < 1 or not 0 <= every <= 5000 or len(value) > 4096:
        raise UserError("页数、分组大小或页码长度无效。")
    value = value.strip().replace("，", ",")
    if every:
        if value:
            raise UserError("请选择一种拆分方式。")
        return [range(i, min(total, i + every)) for i in range(0, total, every)]
    if not value:
        return [range(total)]
    groups: list[range] = []
    used: set[int] = set()
    for segment in value.split(","):
        match = re.fullmatch(r"([1-9][0-9]{0,4})(?:\s*-\s*([1-9][0-9]{0,4}))?", segment.strip())
        if not match:
            raise UserError("页码格式有误，请使用 1-3,5,8-10 这样的格式。")
        start, end = int(match[1]), int(match[2] or match[1])
        if start > end or end > total:
            raise UserError(f"请按从小到大的顺序填写每个区间，页码范围为 1 至 {total}。")
        group = range(start - 1, end)
        if not used.isdisjoint(group):
            raise UserError("页码重复，请检查区间是否重叠。")
        groups.append(group)
        used.update(group)
    return groups


@dataclass(frozen=True, slots=True)
class Source:
    path: str
    size: int
    pages: int
    digest: str
    thumbnail: str

    @classmethod
    def parse(cls, raw: object) -> "Source":
        if not isinstance(raw, dict) or raw.keys() != {
            "path",
            "pages",
            "size",
            "digest",
            "thumbnail",
        }:
            raise ValueError("文件清单结构错误")
        size, count = raw["size"], raw["pages"]
        digest, thumbnail = raw["digest"], raw["thumbnail"]
        if (
            type(size) is not int
            or size < 1
            or type(count) is not int
            or count < 1
            or not isinstance(raw["path"], str)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or not isinstance(thumbnail, str)
            or not thumbnail.startswith("iVBOR")
            or not thumbnail.isascii()
            or len(thumbnail) > 3_000_000
        ):
            raise ValueError("文件信息错误")
        return cls(raw["path"], size, count, digest, thumbnail)


_ALLOWED = {
    Tool.MERGE: set[str](),
    Tool.SPLIT: {"pages", "every"},
    Tool.TEXT: {"pages"},
    Tool.STAMP: {"pages", "text", "angle", "opacity"},
    Tool.UNSTAMP: {"pages", "text"},
    Tool.RENDER: {"pages", "format", "dpi"},
    Tool.COMPOSE: {"paper"},
}


def _integer(value: object, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise UserError(f"参数应为 {minimum} 至 {maximum} 的整数。")
    return value


@dataclass(frozen=True, slots=True)
class Options:
    pages: str = ""
    every: int = 0
    text: str = ""
    angle: int = 30
    opacity: int = 25
    format: str = "PNG"
    dpi: int = 150
    paper: str = "A4"

    @classmethod
    def parse(cls, tool: Tool, data: object) -> "Options":
        if not isinstance(data, dict) or not data.keys() <= _ALLOWED[tool]:
            raise UserError("存在不适用于当前工具的参数。")
        pages, text = data.get("pages", ""), data.get("text", "")
        if not isinstance(pages, str) or len(pages) > 4096 or not isinstance(text, str):
            raise UserError("页码或水印格式不正确。")
        if tool == Tool.STAMP and (not text.strip() or len(text) > 60 or not text.isprintable()):
            raise UserError("请输入 1 至 60 个可显示的水印字符。")
        if (
            tool == Tool.UNSTAMP
            and "text" in data
            and (not text.strip() or len(text) > 120 or not text.isprintable())
        ):
            raise UserError("请填写要移除的完整水印文字（1 至 120 字），或选择自动识别。")
        every = _integer(data.get("every", 0), 0, 5000)
        if tool == Tool.SPLIT and bool(every) == bool(pages.strip()):
            raise UserError("请选择固定页数或填写拆分页码。")
        fmt, paper = data.get("format", "PNG"), data.get("paper", "A4")
        if fmt not in ("PNG", "JPEG") or paper not in ("A4", "natural"):
            raise UserError("图片格式或纸张选项无效。")
        return cls(
            pages.strip(),
            every,
            text.strip(),
            _integer(data.get("angle", 30), -90, 90),
            _integer(data.get("opacity", 25), 5, 100),
            fmt,
            _integer(data.get("dpi", 150), 72, 300),
            paper,
        )


def local_path(raw: object) -> Path:
    if not isinstance(raw, str) or len(raw) > 2048 or not raw.isprintable():
        raise UserError("文件路径无效或过长。")
    path = Path(raw)
    if (
        not path.is_absolute()
        or ".." in path.parts
        or path.drive.startswith("\\\\")
        or (os.name == "nt" and (":" in raw[2:] or path.is_reserved()))
    ):
        raise UserError("请使用本机磁盘上的绝对路径。")
    return path


@dataclass(frozen=True, slots=True)
class Job:
    tool: Tool
    paths: list[Path]
    digests: list[str]
    destination: Path | None
    options: Options

    @classmethod
    def parse(cls, data: object) -> "Job":
        if not isinstance(data, dict) or data.keys() != {
            "tool",
            "paths",
            "digests",
            "destination",
            "options",
        }:
            raise UserError("任务字段不完整。")
        try:
            tool = Tool(data["tool"])
        except ValueError as exc:
            raise UserError("无效的 PDF 工具。") from exc
        raw = data["paths"]
        maximum = MAX_FILES if tool.multiple else 1
        if not isinstance(raw, list) or not 1 <= len(raw) <= maximum:
            raise UserError(f"当前工具一次接受 1 至 {maximum} 个文件。")
        paths = [local_path(item) for item in raw]
        if len(set(paths)) != len(paths):
            raise UserError("请勿重复添加同一文件。")
        if any(path.suffix.lower() not in tool.extensions for path in paths):
            raise UserError("文件类型与当前工具不匹配。")
        hashes = data["digests"]
        if not isinstance(hashes, list):
            raise UserError("文件摘要无效。")
        if data["destination"] is None:
            if hashes or data["options"] != {}:
                raise UserError("预检请求包含多余参数。")
            return cls(tool, paths, [], None, Options())
        if len(hashes) != len(paths) or not all(
            isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h) for h in hashes
        ):
            raise UserError("请重新添加文件后再执行。")
        if tool == Tool.MERGE and len(paths) < 2:
            raise UserError("合并至少需要两份 PDF。")
        return cls(
            tool,
            paths,
            hashes,
            local_path(data["destination"]),
            Options.parse(tool, data["options"]),
        )


def source_dict(source: Source) -> dict[str, object]:
    return asdict(source)
