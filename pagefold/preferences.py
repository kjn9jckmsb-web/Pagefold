"""叠页用户偏好、原子存储与任务限额快照。读写设置不会启动插件或改变进程环境。"""

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from .model import LIMIT_RULES, Limits, UserError, environment_limits, local_path, validate_limits
from .registry import DEFAULT_REGISTRY, DESKTOP_TOOLS, RegistryError

CONFIG_VERSION = 1
MAX_CONFIG_BYTES = 64 * 1024
# 可持久化的工具集覆盖所有已交付的桌面能力。当前进程能否激活由窗口目录决定。
# 设置层不导入工作进程，以免与任务登记及启动配置产生循环依赖。
_SHORTCUT_REGISTRY = DEFAULT_REGISTRY.for_desktop(DESKTOP_TOOLS)
_FIELDS = frozenset(
    {"version", "default_directory", "theme", "shortcuts", "expansion", "ai_provider", "limits"}
)


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise UserError("设置项应为以名称为键的对象。")
    return value


def _checked_path(value: Path) -> Path:
    if not isinstance(value, Path):
        raise UserError("请使用本机绝对路径。")
    path = local_path(str(value))
    if os.name == "nt" and any(
        part.endswith((" ", ".")) or Path(part).is_reserved() or re.search(r'[<>"|?*]', part)
        for part in path.parts[1:]
    ):
        raise UserError("路径包含无效名称。")
    return path


def _shortcut(value: object) -> str:
    """使用与 Qt PortableText 兼容的单键组合，保留文本编辑和键盘导航。"""
    if (
        not isinstance(value, str)
        or len(value) > 32
        or not value.isascii()
        or not value.isprintable()
    ):
        raise UserError("快捷键格式无效。")
    *modifiers, key = [part.strip().upper() for part in value.split("+")]
    order = {"CTRL": "Ctrl", "ALT": "Alt", "SHIFT": "Shift"}
    selected = set(modifiers)
    if (
        len(selected) != len(modifiers)
        or not selected <= order.keys()
        or not (
            re.fullmatch(r"F(?:[1-9]|1[0-2])", key)
            or (selected.intersection({"CTRL", "ALT"}) and re.fullmatch("[A-Z0-9]", key))
        )
    ):
        raise UserError("请使用 Ctrl 或 Alt 加字母、数字，或使用 F1 至 F12。")
    shortcut = "+".join([name for token, name in order.items() if token in selected] + [key])
    if shortcut in {
        "Ctrl+A",
        "Ctrl+C",
        "Ctrl+V",
        "Ctrl+X",
        "Ctrl+Z",
        "Ctrl+Y",
        "Ctrl+Shift+Z",
        "Alt+F4",
        "Shift+F10",
    }:
        raise UserError("该快捷键已由系统或编辑操作使用。")
    return shortcut


def _shortcuts(raw: object) -> Mapping[str, str]:
    bindings: dict[str, str] = {}
    for tool_id, value in _mapping(raw).items():
        try:
            _SHORTCUT_REGISTRY.resolve(tool_id)
        except (KeyError, RegistryError) as exc:
            raise UserError("快捷键只能绑定已启用的工具。") from exc
        key = _shortcut(value)
        if key in bindings.values():
            raise UserError("多个工具使用了同一快捷键。")
        bindings[tool_id] = key
    return MappingProxyType(bindings)


def _expansion(raw: object) -> Mapping[str, bool]:
    groups = {group.id for group in DEFAULT_REGISTRY.groups()}
    state: dict[str, bool] = {}
    for group_id, expanded in _mapping(raw).items():
        if group_id not in groups or type(expanded) is not bool:
            raise UserError("侧栏分组或展开状态无效。")
        state[group_id] = expanded
    return MappingProxyType(state)


@dataclass(frozen=True, slots=True)
class Preferences:
    """只保存显式偏好。选择 AI 提供方不表示授权处理文档。"""

    default_directory: Path | None = None
    theme: str = "light"
    shortcuts: Mapping[str, str] = field(default_factory=dict)
    expansion: Mapping[str, bool] = field(default_factory=dict)
    ai_provider: str = "off"
    limits: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.default_directory is not None:
            object.__setattr__(self, "default_directory", _checked_path(self.default_directory))
        if self.theme not in ("light", "dark"):
            raise UserError("主题选项无效。")
        if self.ai_provider not in ("off", "ollama", "byok"):
            raise UserError("AI 提供方选项无效。")
        object.__setattr__(self, "shortcuts", _shortcuts(self.shortcuts))
        object.__setattr__(self, "expansion", _expansion(self.expansion))
        limits = validate_limits(self.limits)
        object.__setattr__(self, "limits", MappingProxyType(limits))

    @classmethod
    def parse(cls, raw: object) -> "Preferences":
        if not isinstance(raw, dict):
            raise UserError("设置文件必须包含一个 JSON 对象。")
        version = raw.get("version")
        if type(version) is not int or version != CONFIG_VERSION:
            raise UserError("设置文件版本缺失或不受支持。")
        if not raw.keys() <= _FIELDS:
            raise UserError("设置文件包含不支持的字段。")
        directory = raw.get("default_directory")
        return cls(
            default_directory=None if directory is None else local_path(directory),
            theme=raw.get("theme", "light"),
            shortcuts=raw.get("shortcuts", {}),
            expansion=raw.get("expansion", {}),
            ai_provider=raw.get("ai_provider", "off"),
            limits=raw.get("limits", {}),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "version": CONFIG_VERSION,
            "default_directory": str(self.default_directory) if self.default_directory else None,
            "theme": self.theme,
            "shortcuts": dict(self.shortcuts),
            "expansion": dict(self.expansion),
            "ai_provider": self.ai_provider,
            "limits": dict(self.limits),
        }

    def output_parent(self, manual: Path | None, first_source: Path | None) -> Path | None:
        """只选择目标。可写性由实际创建输出目录的工作进程核验，失败时不改投其他路径。"""
        if manual is not None:
            return _checked_path(manual)
        if self.default_directory is not None:
            return self.default_directory
        return _checked_path(first_source.parent) if first_source is not None else None


class LimitSource(StrEnum):
    DEFAULT = "默认值"
    USER = "用户设置"
    ENVIRONMENT = "环境变量"
    DEPLOYMENT = "部署上限"


@dataclass(frozen=True, slots=True)
class LimitSnapshot:
    values: Mapping[str, int]
    sources: Mapping[str, LimitSource]
    limits: Limits = field(init=False)

    def __post_init__(self) -> None:
        values, sources = dict(self.values), dict(self.sources)
        if values.keys() != LIMIT_RULES.keys() or sources.keys() != values.keys():
            raise UserError("限额快照不完整。")
        if not all(isinstance(source, LimitSource) for source in sources.values()):
            raise UserError("限额来源无效。")
        object.__setattr__(self, "limits", Limits.from_values(values))
        object.__setattr__(self, "values", MappingProxyType(values))
        object.__setattr__(self, "sources", MappingProxyType(sources))

    def worker_env(self) -> dict[str, str]:
        """供单个工作进程合并的五项覆盖值，避免复制或修改全局环境中的其他配置。"""
        return {rule.variable: str(self.values[key]) for key, rule in LIMIT_RULES.items()}


def resolve_limits(
    preferences: Preferences,
    *,
    environment: Mapping[str, str] | None = None,
    hard_limits: Mapping[str, int] | None = None,
) -> LimitSnapshot:
    env = environment_limits(os.environ if environment is None else environment)
    caps = validate_limits(hard_limits) if hard_limits is not None else {}
    values: dict[str, int] = {}
    sources: dict[str, LimitSource] = {}
    for key, rule in LIMIT_RULES.items():
        value, source = rule.default, LimitSource.DEFAULT
        if key in preferences.limits:
            value, source = preferences.limits[key], LimitSource.USER
        if key in env:
            value, source = env[key], LimitSource.ENVIRONMENT
        # 部署上限只能收紧预算，不能放宽更严格的已有设置。
        if key in caps and value > caps[key]:
            value, source = caps[key], LimitSource.DEPLOYMENT
        values[key], sources[key] = value, source
    return LimitSnapshot(values, sources)


def default_preferences_path() -> Path:
    """当前用户的本机配置目录，永不使用工作目录或文档输出位置作为后备路径。"""
    base = os.environ.get("LOCALAPPDATA")
    if base is not None:
        parent = local_path(base)
    else:
        try:
            home = Path.home()
        except RuntimeError as exc:
            raise UserError("无法确定当前用户的设置目录。") from exc
        parent = home / "AppData" / "Local" if os.name == "nt" else home / ".config"
    return _checked_path(parent / "PageFold" / "preferences.json")


@dataclass(frozen=True, slots=True)
class LoadedPreferences:
    preferences: Preferences
    revision: str | None
    warning: str | None = None


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise UserError("设置文件中存在重复字段。")
        result[key] = value
    return result


def _check_config_directory(directory: Path) -> None:
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISDIR(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise UserError("设置目录不可用，请检查是否存在同名文件或目录链接。")


def _read(path: Path) -> LoadedPreferences:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return LoadedPreferences(Preferences(), None)
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise UserError("设置文件必须是普通文件。")
    with path.open("rb") as stream:
        data = stream.read(MAX_CONFIG_BYTES + 1)
    if len(data) > MAX_CONFIG_BYTES:
        raise UserError("设置文件过大。")
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        raise UserError("设置文件的 UTF-8 编码或 JSON 格式无效。") from exc
    return LoadedPreferences(Preferences.parse(raw), hashlib.sha256(data).hexdigest())


@contextmanager
def _write_lock(path: Path) -> Iterator[None]:
    """只在复查版本和替换期间持锁。并发保存立即报错，进程退出时系统释放锁。"""
    if sys.platform == "win32":
        descriptor = os.open(
            path.with_suffix(".lock"), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_TEMPORARY
        )
    else:
        descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        if sys.platform != "win32":
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def _replace(path: Path, data: bytes) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".preferences-", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class PreferencesStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        if self._path is None:
            self._path = default_preferences_path()
        return _checked_path(self._path)

    def load(self) -> LoadedPreferences:
        try:
            path = self.path
            _check_config_directory(path.parent)
            return _read(path)
        except UserError as exc:
            reason = str(exc)
        except OSError:
            reason = "无法读取本机设置，请检查目录和访问权限。"
        return LoadedPreferences(Preferences(), None, reason + "已使用默认设置，原文件保留。")

    def save(self, preferences: Preferences, *, previous: LoadedPreferences) -> LoadedPreferences:
        if previous.warning is not None:
            raise UserError("原设置读取失败，请先检查或移走原文件并重新加载。")
        data = (
            json.dumps(preferences.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        if len(data) > MAX_CONFIG_BYTES:
            raise UserError("设置文件过大。")
        try:
            path = self.path
            _check_config_directory(path.parent)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _write_lock(path):
                current = _read(path)
                if current.revision != previous.revision:
                    raise UserError("设置已被其他窗口更改，请重新加载后再保存。")
                _replace(path, data)
        except (FileExistsError, BlockingIOError) as exc:
            raise UserError("设置文件正被占用，请稍后重试。") from exc
        except OSError as exc:
            raise UserError("无法保存设置，请检查本机目录、访问权限和磁盘空间。") from exc
        return LoadedPreferences(preferences, hashlib.sha256(data).hexdigest())
