"""桌面窗口管理交互状态，所有文档读取与写入均通过任务队列提交。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from PySide6.QtCore import QByteArray, QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QDesktopServices,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QKeySequence,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .model import MAX_FILES, Limits, Source, Tool, UserError
from .office_plan import PRO_TOOLS
from .offline import IDENTITY, OFFLINE
from .offline_workspace import OfflineWorkspace
from .page_editor import PagePlan
from .page_workspace import PageWorkspace
from .password_workspace import PasswordWorkspace
from .preferences import PreferencesStore
from .preferences_page import PreferencesPage
from .privacy import BADGE_SCOPE, PrivacyState, PrivacyView, Stage, TextRequest
from .registry import DEFAULT_REGISTRY, ToolRegistry
from .requests_v2 import DEFAULT_ROUTER, PAGE_TOOL, PASSWORD_TOOL, VERSION, Capabilities
from .sidebar import Sidebar
from .task_queue import PasswordAction, Phase, TaskEvent, TaskKind, TaskQueue, startup_snapshot
from .visual import ACCENT, MUTED, DropArea, Preview, button, icon, label, svg
from .workspace import ParameterDraft, WorkspaceFactory, WorkspaceRequest, WorkspaceState


def _box() -> QFrame:
    frame = QFrame()
    frame.setObjectName("box")
    return frame


def _row(parent: QWidget | None = None, spacing: int = 10) -> QHBoxLayout:
    layout = QHBoxLayout(parent) if parent is not None else QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    return layout


def _combo(items: list[str]) -> QComboBox:
    box = QComboBox()
    box.setMinimumWidth(110)
    box.addItems(items)
    return box


def _spin(low: int, high: int, value: int, suffix: str) -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(low, high)
    spin.setValue(value)
    spin.setSuffix(suffix)
    spin.setMinimumWidth(92)
    return spin


class Settings(QFrame):
    changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("box")
        self.row = _row(self)
        self.row.setContentsMargins(18, 14, 18, 14)
        self.ranges = QLineEdit()
        self.ranges.setMaxLength(4096)
        self.ranges.setMinimumWidth(115)
        self.mode = _combo(["每隔固定页数", "自定义页码"])
        self.interval = _spin(1, 5000, 1, " 页")
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.watermark = QLineEdit("内部资料")
        self.watermark.setMaxLength(60)
        self.watermark.setMinimumWidth(88)
        self.removal = _combo(["自动识别", "指定文字"])
        self.target = QLineEdit()
        self.target.setMaxLength(120)
        self.target.setPlaceholderText("输入完整水印文字")
        self.target.setAccessibleName("要移除的水印文字")
        self.removal.currentIndexChanged.connect(self._removal_changed)
        self.angle = _spin(-90, 90, 30, "°")
        self.opacity = _spin(5, 100, 25, "%")
        self.format = _combo(["PNG", "JPG"])
        self.dpi = _spin(72, 300, 150, " DPI")
        self.paper = _combo(["A4 · 自动横竖版", "适应图片尺寸 · 144 DPI"])
        self.hint = label("最后不足指定页数的部分单独保存", "muted")
        self.controls = [
            self.ranges,
            self.mode,
            self.interval,
            self.watermark,
            self.removal,
            self.target,
            self.angle,
            self.opacity,
            self.format,
            self.dpi,
            self.paper,
            self.hint,
        ]
        for child in self.controls:
            child.setParent(self)
            if isinstance(child, QLineEdit):
                child.textChanged.connect(self.changed)
            elif isinstance(child, QSpinBox):
                child.valueChanged.connect(self.changed)
            elif isinstance(child, QComboBox):
                child.currentIndexChanged.connect(self.changed)

    def restore(self, tool: Tool, draft: ParameterDraft) -> None:
        # 恢复草稿时仍需更新控件可见性，但不能把中间值当成用户编辑。
        with QSignalBlocker(self):
            self.mode.setCurrentIndex(int(draft.custom_split))
            self.interval.setValue(draft.interval)
            self.watermark.setText(draft.watermark)
            self.angle.setValue(draft.angle)
            self.opacity.setValue(draft.opacity)
            self.removal.setCurrentIndex(int(draft.manual_removal))
            self.target.setText(draft.target)
            self.format.setCurrentIndex(int(draft.image_format == "JPEG"))
            self.dpi.setValue(draft.dpi)
            self.paper.setCurrentIndex(int(draft.paper == "natural"))
            self.ranges.setText(draft.pages)
            self.select(tool)

    def _removal_changed(self, index: int) -> None:
        self.target.setVisible(index == 1)

    def _mode_changed(self, index: int) -> None:
        self.interval.setVisible(index == 0)
        self.hint.setVisible(index == 0)
        self.ranges.setVisible(index == 1)
        self.ranges.setPlaceholderText("例如 1-3,4-6,9，每段单独导出")

    def _add(self, title: str, widget: QWidget, stretch: int = 0) -> None:
        if title:
            caption = label(title, "field")
            self.row.addWidget(caption)
            widget.setAccessibleName(title)
        self.row.addWidget(widget, stretch)
        widget.show()

    def select(self, tool: Tool) -> None:
        while self.row.count():
            item = self.row.takeAt(0)
            if item is None:
                break
            old = item.widget()
            if old is not None:
                old.hide()
                if old not in self.controls:
                    old.deleteLater()
        for child in self.controls:
            child.hide()
        self.ranges.setPlaceholderText("留空选全部页")
        self.ranges.setToolTip("输入页码范围，例如 1-3,5")
        self.setVisible(tool != Tool.MERGE)
        if tool == Tool.SPLIT:
            self._add("拆分方式", self.mode)
            self._add("", self.interval)
            self._add("", self.hint, 1)
            self._add("", self.ranges, 1)
            self.ranges.setAccessibleName("拆分页码")
            self._mode_changed(self.mode.currentIndex())
        elif tool == Tool.COMPOSE:
            self._add("纸张尺寸", self.paper)
            self.row.addStretch()
        elif tool != Tool.MERGE:
            if tool == Tool.STAMP:
                self._add("水印", self.watermark, 2)
                self._add("角度", self.angle)
                self._add("不透明度", self.opacity)
            elif tool == Tool.UNSTAMP:
                self._add("移除方式", self.removal)
                self._add("", self.target, 3)
                self._removal_changed(self.removal.currentIndex())
            elif tool == Tool.RENDER:
                self._add("格式", self.format)
                self._add("分辨率", self.dpi)
            self._add("页码", self.ranges, 2)

    def draft(self) -> ParameterDraft:
        return ParameterDraft(
            pages=self.ranges.text(),
            custom_split=self.mode.currentIndex() == 1,
            interval=self.interval.value(),
            watermark=self.watermark.text(),
            angle=self.angle.value(),
            opacity=self.opacity.value(),
            manual_removal=self.removal.currentIndex() == 1,
            target=self.target.text(),
            image_format="PNG" if self.format.currentIndex() == 0 else "JPEG",
            dpi=self.dpi.value(),
            paper="A4" if self.paper.currentIndex() == 0 else "natural",
        )


class FileRow(QWidget):
    def __init__(
        self,
        source: Source,
        index: int,
        total: int,
        change: Callable[[int, int], None],
    ) -> None:
        super().__init__()
        layout = _row(self, 14)
        layout.setContentsMargins(12, 6, 10, 6)
        layout.addWidget(label(str(index + 1).zfill(2), "muted"))
        preview = label("")
        image = QPixmap()
        if image.loadFromData(
            QByteArray.fromBase64(QByteArray(source.thumbnail.encode("ascii"))), "PNG"
        ):
            preview.setPixmap(
                image.scaled(
                    42,
                    54,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        preview.setFixedSize(45, 56)
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview.setStyleSheet("background: #fff; border: 1px solid #e6e9ee;")
        layout.addWidget(preview)
        meta = QVBoxLayout()
        meta.setSpacing(3)
        meta.setContentsMargins(0, 3, 0, 3)
        name = label(Path(source.path).name)
        name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        name.setToolTip(source.path)
        meta.addWidget(name)
        size = (
            f"{source.size / 1024:.1f} KB"
            if source.size < 1024**2
            else f"{source.size / 1024**2:.1f} MB"
        )
        meta.addWidget(label(f"{source.pages} 页   ·   {size}", "muted"))
        layout.addLayout(meta, 1)
        for step, symbol, caption in [
            (-1, "up", "上移"),
            (1, "down", "下移"),
            (0, "remove", "移除"),
        ]:
            action = button("", "flat", symbol)
            action.setAccessibleName(caption)
            action.setToolTip(caption)
            action.setEnabled(0 <= index + step < total)
            action.clicked.connect(partial(change, index, step))
            layout.addWidget(action)


class PrivacyBadge(QFrame):
    _cloud = "M6 18a5 5 0 1 1 0-10 7 7 0 0 1 13 2 4 4 0 0 1-1 8Z"
    _link = "M9 15l6-6 M7 12l-2 2a4 4 0 0 0 6 6l2-2 M17 12l2-2a4 4 0 0 0-6-6l-2 2"
    _upload = "M12 16V3 M7 8l5-5 5 5 M4 15v5h16v-5"

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("safe")
        self.setFixedHeight(30)
        self.setToolTip(BADGE_SCOPE)
        self.setAccessibleDescription(BADGE_SCOPE)
        row = _row(self, 6)
        row.setContentsMargins(12, 0, 12, 0)
        self.symbol = label("")
        self.caption = label("")
        row.addWidget(self.symbol)
        row.addWidget(self.caption)

    def render_view(self, view: PrivacyView) -> None:
        self.caption.setText(view.badge)
        self.setAccessibleName(view.badge)
        if view.stage in (Stage.OFFLINE, Stage.LOCAL):
            self.setStyleSheet("")
            self.symbol.setPixmap(icon("safe", "#23815c").pixmap(16, 16))
            return
        if view.stage in (Stage.UNVERIFIED, Stage.NOT_SENT):
            background, color = "#eceff3", "#505c6b"
            self.symbol.setPixmap(icon("help", color).pixmap(16, 16))
        else:
            if view.stage in (Stage.TESTING, Stage.SENDING, Stage.WAITING):
                background, color = "#e7f1ff", "#205fa6"
                path = self._link if view.stage is Stage.TESTING else self._upload
            else:
                background, color, path = "#fff0d5", "#90520e", self._cloud
            self.symbol.setPixmap(
                svg(
                    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
                    f'<path d="{path}" fill="none" stroke="{color}" stroke-width="1.8" '
                    'stroke-linecap="round" stroke-linejoin="round"/></svg>',
                    16,
                    16,
                )
            )
        self.setStyleSheet(
            f"QFrame#safe {{background:{background};}} QFrame#safe QLabel {{color:{color};}}"
        )


def _review_text(parent: QWidget, request: TextRequest) -> bool:
    dialog = QDialog(parent)
    dialog.setWindowTitle("确认本次文本发送")
    dialog.resize(600, 440)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(22, 20, 22, 18)
    layout.setSpacing(14)
    heading = label("请核对服务、模型及每一段文本", "field")
    layout.addWidget(heading)
    preview = QPlainTextEdit()
    preview.setReadOnly(True)
    preview.setAccessibleName("本次发送范围与完整文本")
    # 文档中的链接、标签和指令均作为数据展示。
    preview.setPlainText(
        request.summary
        + "\n\n"
        + "\n\n".join(
            f"第 {index} 段 · 第 {chunk.page} 页\n{chunk.text}"
            for index, chunk in enumerate(request.chunks, 1)
        )
    )
    layout.addWidget(preview, 1)
    layout.addWidget(label("仅授权以上分片。已发送的内容无法撤回，原文件保持不变。", "muted"))
    actions = _row()
    actions.addStretch()
    cancel = button("取消")
    confirm = button("确认发送", "primary")
    cancel.setDefault(True)
    confirm.setAutoDefault(False)
    cancel.clicked.connect(dialog.reject)
    confirm.clicked.connect(dialog.accept)
    actions.addWidget(cancel)
    actions.addWidget(confirm)
    layout.addLayout(actions)
    cancel.setFocus()
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        preview.clear()
        dialog.deleteLater()


class PrivacyBar(QFrame):
    """隐私状态独立于文档进度与设置通知，切页或取消本地任务都不会将其清空。"""

    def __init__(self, state: PrivacyState) -> None:
        super().__init__()
        self.state = state
        self._pressed_view: PrivacyView | None = None
        self.setObjectName("box")
        row = _row(self, 8)
        row.setContentsMargins(14, 6, 12, 6)
        self.message = QPlainTextEdit()
        self.message.setReadOnly(True)
        self.message.setTabChangesFocus(True)
        self.message.setAccessibleName("AI 处理与发送状态")
        self.message.setFrameShape(QFrame.Shape.NoFrame)
        self.message.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.message.document().setDocumentMargin(0)
        self.message.setStyleSheet(
            "QPlainTextEdit {color: #4e5969; font-size: 13px; font-weight: 600; background: transparent;}"
        )
        row.addWidget(self.message, 1)
        self.review = button("预览并确认")
        self.review.pressed.connect(self._capture_view)
        self.review.clicked.connect(self._review)
        row.addWidget(self.review)
        self.action = button("", "flat")
        self.action.pressed.connect(self._capture_view)
        self.action.clicked.connect(self._act)
        row.addWidget(self.action)

    def render_view(self, view: PrivacyView) -> None:
        # 域名和不连续页码可能很长，全文可滚动查看，不能挤掉文档预览和取消按钮。
        self.message.setPlainText(view.message)
        metrics = self.message.fontMetrics()
        lines = 1 if metrics.horizontalAdvance(view.message) <= 410 else 2
        self.message.setFixedHeight(metrics.lineSpacing() * lines + 3)
        self.review.setVisible(view.stage is Stage.PENDING)
        action = ""
        if view.stage in (Stage.SENT, Stage.NOT_SENT):
            action = "关闭提示"
        elif view.stage in (Stage.UNVERIFIED, Stage.REMOTE, Stage.LOCAL):
            action = "关闭 AI"
        elif view.stage in (Stage.PENDING, Stage.APPROVED):
            action = "取消"
        elif view.stage in (Stage.SENDING, Stage.WAITING, Stage.BETWEEN):
            action = "正在取消" if view.stopping else "取消后续处理"
        self.action.setText(action)
        self.action.setEnabled(not view.stopping)
        self.action.setVisible(bool(action))
        self.setVisible(view.stage is not Stage.OFFLINE)

    def _capture_view(self) -> None:
        # 按下和松开之间可能收到另一项任务的回执，旧点击不能取消新任务。
        self._pressed_view = self.state.view

    def _review(self) -> None:
        current = self.state.view
        if (
            current != self._pressed_view
            or current.stage is not Stage.PENDING
            or current.task_id is None
        ):
            return
        request = self.state.preview(current.task_id)
        approved = _review_text(self, request)
        # 模态对话框也处理事件，返回时必须核对原任务，不能把确认转交给新任务。
        if current != self.state.view:
            return
        if approved:
            self.state.confirm(request)
        else:
            self.state.cancel(request.task_id)

    def _act(self) -> None:
        view = self.state.view
        if view != self._pressed_view:
            return
        if view.stage in (Stage.UNVERIFIED, Stage.REMOTE, Stage.LOCAL):
            self.state.disable_ai()
        elif view.task_id is not None:
            if view.stage in (Stage.SENT, Stage.NOT_SENT):
                self.state.dismiss(view.task_id)
            elif view.stage in (
                Stage.PENDING,
                Stage.APPROVED,
                Stage.SENDING,
                Stage.WAITING,
                Stage.BETWEEN,
            ):
                self.state.cancel(view.task_id)


_PHASE_NAMES = {
    Phase.QUEUED: "等待中",
    Phase.INSPECTING: "预检中",
    Phase.PROCESSING: "处理中",
    Phase.VERIFYING: "验证中",
    Phase.COMMITTING: "保存中",
    Phase.CANCELLING: "正在取消",
    Phase.COMPLETED: "已完成",
    Phase.FAILED: "失败",
    Phase.CANCELLED: "已取消",
    Phase.TIMED_OUT: "超时",
    Phase.UNCONFIRMED: "结果待核对",
}


@dataclass(frozen=True, slots=True)
class _PageExport:
    """历史只需要来源和目标。完整计划由排队任务持有，文档重开后使用新的代次。"""

    source: Path
    destination: Path
    generation: int
    revision: int


_PASSWORD_TITLES = {
    PasswordAction.INSPECT: "检查保护状态",
    PasswordAction.ENCRYPT: "PDF 加密",
    PasswordAction.DECRYPT: "PDF 解密",
}


class TaskHistory(QDialog):
    """只保留本次会话的任务摘要和结果目录，不复制回执中的预览图片。"""

    cancel_requested = Signal(str)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("任务记录")
        self.resize(650, 430)
        self.setMinimumSize(510, 300)
        self.setStyleSheet("""
            QDialog {background: #f7f8fa;}
            QTreeWidget {background: white; border: 1px solid #e4e7ed; border-radius: 10px;
                padding: 5px; outline: none;}
            QTreeWidget:focus {border-color: #ef806b;}
            QHeaderView::section {background: white; border: none; color: #687485;
                padding: 7px; font-size: 13px; font-weight: 600;}
            QTreeWidget::item {padding: 4px; border-top: 1px solid #eff1f4;}
            QTreeWidget::item:selected {background: #fff0eb; color: #a83324;}
            QPlainTextEdit {color: #586577; font-size: 13px; background: transparent;}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(label("本次会话的任务", "dropTitle"))
        self.listing = QTreeWidget()
        self.listing.setRootIsDecorated(False)
        self.listing.setHeaderLabels(["工具", "操作", "状态", "文件"])
        for column, width in enumerate((128, 64, 123)):
            self.listing.setColumnWidth(column, width)
        self.listing.setUniformRowHeights(True)
        self.listing.setAccessibleName("按提交顺序排列的任务")
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.listing.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.listing.currentItemChanged.connect(self._selection)
        layout.addWidget(self.listing, 1)
        self.detail = QPlainTextEdit()
        self.detail.setAccessibleName("任务详情及结果目录")
        self.detail.setReadOnly(True)
        self.detail.setTabChangesFocus(True)
        self.detail.setFrameShape(QFrame.Shape.NoFrame)
        self.detail.setFixedHeight(58)
        layout.addWidget(self.detail)
        controls = _row()
        self.cancel = button("取消所选任务")
        self.cancel.pressed.connect(self._capture)
        self.cancel.clicked.connect(self._cancel)
        controls.addWidget(self.cancel)
        controls.addStretch()
        self.open_folder = button("打开结果文件夹", "", "browse")
        self.open_folder.clicked.connect(self._open)
        controls.addWidget(self.open_folder)
        close = button("关闭", "primary")
        close.clicked.connect(self.close)
        close.setDefault(True)
        controls.addWidget(close)
        layout.addLayout(controls)
        self._items: dict[str, QTreeWidgetItem] = {}
        self._paths: dict[str, Path] = {}
        self._pressed: str | None = None

    def record(
        self,
        event: TaskEvent,
        title: str,
        request: WorkspaceRequest | _PageExport | None,
        note: str = "",
    ) -> None:
        key = event.task_id
        item = self._items.get(key)
        if item is None:
            kind = "预检" if event.kind is TaskKind.INSPECT else "执行"
            if event.tool_id in PRO_TOOLS:
                name, symbol = "本机文档", "text"
            elif event.tool_id in OFFLINE:
                name, symbol = (
                    ("证件图片", "compose") if event.tool_id == IDENTITY else ("PDF 文档", "safe")
                )
            elif event.tool_id == PASSWORD_TOOL:
                name, symbol = "PDF 文档", "safe"
            elif isinstance(request, WorkspaceRequest):
                name = Path(request.paths[0]).name
                if len(request.paths) > 1:
                    name += f" 等 {len(request.paths)} 个文件"
                symbol = request.tool.name.lower()
            else:
                name = request.source.name if request else "读取页面信息"
                symbol = "compose"
            item = QTreeWidgetItem([title, kind, "", name])
            item.setSizeHint(0, QSize(0, 38))
            item.setIcon(0, icon(symbol))
            item.setData(0, Qt.ItemDataRole.UserRole, key)
            self._items[key] = item
            self.listing.addTopLevelItem(item)
        stage = _PHASE_NAMES[event.phase]
        if event.percent is not None and not event.terminal:
            stage += f" {event.percent}%"
        item.setText(2, stage)
        item.setData(
            0,
            Qt.ItemDataRole.UserRole + 1,
            not event.terminal and event.phase is not Phase.CANCELLING,
        )
        message = note or event.message
        if event.result and event.result.directory:
            self._paths[key] = event.result.directory
            message += f"\n{event.result.directory}"
        elif request and request.destination:
            message += f"\n保存位置为 {request.destination}"
        item.setData(0, Qt.ItemDataRole.UserRole + 2, message)
        if self.listing.currentItem() is None:
            self.listing.setCurrentItem(item)
        if self.listing.currentItem() is item:
            self._selection()

    def _selected(self) -> str | None:
        item = self.listing.currentItem()
        return str(item.data(0, Qt.ItemDataRole.UserRole)) if item is not None else None

    def _selection(self) -> None:
        item = self.listing.currentItem()
        self.cancel.setEnabled(bool(item and item.data(0, Qt.ItemDataRole.UserRole + 1)))
        self.open_folder.setEnabled(self._selected() in self._paths)
        self.detail.setPlainText(str(item.data(0, Qt.ItemDataRole.UserRole + 2)) if item else "")

    def _capture(self) -> None:
        self._pressed = self._selected()

    def _cancel(self) -> None:
        if self._pressed is not None and self._pressed == self._selected():
            self.cancel_requested.emit(self._pressed)
        self._pressed = None

    def _open(self) -> None:
        key = self._selected()
        if key is not None and key in self._paths:
            directory = self._paths[key]
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
                self.detail.setPlainText(f"无法打开文件夹，请手动访问 {directory}")

    def show_tasks(self, current: str | None) -> None:
        if not self._items:
            return
        selected = (
            self._items[current]
            if current is not None and current in self._items
            else next(reversed(self._items.values()))
        )
        self.listing.setCurrentItem(selected)
        self.show()
        self.listing.scrollToItem(selected)
        self.activateWindow()


class Window(QWidget):
    def __init__(
        self,
        limits: Limits,
        *,
        registry: ToolRegistry = DEFAULT_REGISTRY,
        store: PreferencesStore | None = None,
        queue: TaskQueue | None = None,
        worker_capabilities: Capabilities | None = None,
    ) -> None:
        super().__init__()
        self.limits = limits
        self._limits = startup_snapshot(limits)
        self.store = store if store is not None else PreferencesStore()
        self.loaded = self.store.load()
        self._shortcuts: list[QShortcut] = []
        self.setObjectName("root")
        self.setWindowTitle("叠页 PDF")
        area = self.screen().availableGeometry()
        self.setMinimumSize(930, 540)
        self.resize(min(area.width() - 28, 1060), min(area.height() - 50, 708))
        self.setAcceptDrops(True)
        # 内置队列与本程序共用同一版本的 worker。外部注入的队列可能指向旧 EXE，
        # 由调用方提供已确认的能力，缺省仍可使用全部旧工具。
        if queue is None:
            capabilities = DEFAULT_ROUTER.parse(
                {"version": VERSION, "operation": "capabilities"}, self._limits.limits
            )
            assert isinstance(capabilities, Capabilities)
            worker_capabilities = capabilities
        worker_tools = worker_capabilities.tool_ids if worker_capabilities else ()
        self.registry = registry.for_desktop(worker_tools)
        self.password_workspace: PasswordWorkspace | None = None
        self.offline_workspaces: dict[str, OfflineWorkspace] = {}
        self.page_workspace: PageWorkspace | None = None
        self._page_destination: Path | None = None
        self._page_parent: Path | None = None
        self._page_plan: PagePlan | None = None
        self._page_generation = 0
        self._page_saved = False
        self._page_result: TaskEvent | None = None
        self._page_exports: dict[str, _PageExport] = {}
        self._page_submitting: _PageExport | None = None
        self.workspaces = WorkspaceFactory(registry)
        self.workspaces.set_default_directory(self.loaded.preferences.default_directory)
        self.workspace = self.workspaces.build(self.workspaces.id_for(Tool.MERGE))
        self._active = self.workspace.spec
        self._submitting: WorkspaceRequest | None = None
        self._pending: dict[str, TaskEvent] = {}
        self._pressed_action: tuple[str, int] | None = None
        self._cancel_target: str | None = None
        self._closing = False
        self._close_prompt: QMessageBox | None = None
        self.queue = queue if queue is not None else TaskQueue(self, registry=registry)
        self.queue.changed.connect(self._task_event)
        self.queue.progress.connect(self._legacy_progress)
        self.history = TaskHistory(self)
        self.history.cancel_requested.connect(self.queue.cancel)
        root = _row(self, 0)
        self.rail = Sidebar(
            registry=self.registry,
            current_tool_id=self.workspace.spec.id,
            expansion=self.loaded.preferences.expansion,
        )
        self._saved_expansion = self.rail.expansion_state()
        self._expansion_timer = QTimer(self)
        self._expansion_timer.setSingleShot(True)
        self._expansion_timer.setInterval(600)
        self._expansion_timer.timeout.connect(self._save_expansion)
        self.rail.expansion_changed.connect(lambda: self._expansion_timer.start())
        self.rail.tool_activated.connect(self.select_tool)
        self.rail.help_requested.connect(self._help)
        self.rail.settings_requested.connect(self._open_preferences)
        self.rail.settings_button.setCheckable(True)
        self.rail.settings_button.setStyleSheet(
            "QPushButton:checked { background: #fff0eb; color: #d8422f; font-weight: 600; }"
        )
        # 保留旧调用方的枚举入口，复用侧栏已创建的按钮。
        self.nav = {tool: self.rail.tool_button(self.workspaces.id_for(tool)) for tool in Tool}
        for group in self.registry.groups():
            for spec in self.registry.tools_for(group.id):
                # 侧栏只为不同工具发出激活信号。再次点击当前工具也要能退出设置。
                self.rail.tool_button(spec.id).clicked.connect(self._return_to_tool)
        root.addWidget(self.rail)
        main = QVBoxLayout()
        self._main_layout = main
        main.setContentsMargins(36, 30, 36, 20)
        main.setSpacing(16)
        root.addLayout(main, 1)
        top = _row()
        self.title = label("", "title")
        self.subtitle = label("", "muted")
        top.addWidget(self.title)
        top.addStretch()
        self.privacy_badge = PrivacyBadge()
        top.addWidget(self.privacy_badge)
        heading = QVBoxLayout()
        heading.setSpacing(6)
        heading.addLayout(top)
        heading.addWidget(self.subtitle)
        main.addLayout(heading)
        main.addSpacing(1)
        self.workspace_stack = QStackedWidget()
        self._views = {"legacy": self._file_workspace()}
        for page in self._views.values():
            self.workspace_stack.addWidget(page)
        self.preferences_page = PreferencesPage(self.registry, limits)
        self.workspace_stack.addWidget(self.preferences_page)
        main.addWidget(self.workspace_stack, 1)
        self.output_box = self._output_box()
        main.addWidget(self.output_box)
        self.preference_actions = self._preference_actions()
        main.addWidget(self.preference_actions)
        self.preference_actions.hide()
        self.privacy = PrivacyState(self._render_privacy)
        self._preview_minimum = self.preview.minimumHeight()
        self.privacy_bar = PrivacyBar(self.privacy)
        main.addWidget(self.privacy_bar)
        self._render_privacy(self.privacy.view)
        main.addLayout(self._footer())
        self._bind_shortcuts()
        self.select_tool(self.workspace.spec.id)
        self._focus_tool()
        if self.loaded.warning:
            self._message(self.loaded.warning, "error")

    @property
    def runner(self) -> TaskQueue:
        """为原有状态订阅者保留 active 与 progress，窗口不持有工作进程。"""
        return self.queue

    @property
    def _document(self) -> PasswordWorkspace | OfflineWorkspace | None:
        return (
            self.password_workspace
            if self._active.id == PASSWORD_TOOL
            else self.offline_workspaces.get(self._active.id)
        )

    @property
    def _locked(self) -> bool:
        if self._active.id in OFFLINE:
            return self._closing or self._document is None or self._document.busy
        if self._active.id == PASSWORD_TOOL:
            return self._closing or self.password_workspace is None or self.password_workspace.busy
        if self._active.id == PAGE_TOOL:
            return self._closing or self._page_submitting is not None
        return self._closing or self._submitting is not None or self.workspace.inspecting

    @property
    def current_task_id(self) -> str | None:
        return next(iter(self._pending), None)

    def _render_privacy(self, view: PrivacyView) -> None:
        self.privacy_badge.render_view(view)
        self.privacy_bar.render_view(view)
        self._fit_status_rows()

    def _fit_status_rows(self) -> None:
        privacy = self.privacy.view.stage is not Stage.OFFLINE
        self.preview.setMinimumHeight(48 if privacy or self._pending else self._preview_minimum)
        compact = privacy or self._active.id in (PAGE_TOOL, PASSWORD_TOOL, *OFFLINE)
        self._main_layout.setSpacing(8 if compact and self._pending else 16)

    @property
    def editing_preferences(self) -> bool:
        return self.workspace_stack.currentWidget() is self.preferences_page

    def _focus_tool(self) -> None:
        header = self.rail.group_button(self._active.group_id)
        control = self.rail.tool_button(self._active.id) if header.isChecked() else header
        control.setFocus(Qt.FocusReason.OtherFocusReason)

    def _preference_actions(self) -> QFrame:
        box = _box()
        row = _row(box, 12)
        row.setContentsMargins(20, 17, 20, 17)
        self.reload_preferences = button("重新加载", "flat")
        self.reload_preferences.clicked.connect(self._reload_preferences)
        row.addWidget(self.reload_preferences)
        row.addStretch()
        self.cancel_preferences = button("取消")
        self.cancel_preferences.clicked.connect(self._return_to_tool)
        row.addWidget(self.cancel_preferences)
        self.save_preferences = button("保存设置", "primary")
        self.save_preferences.setMinimumWidth(137)
        self.save_preferences.setFixedHeight(42)
        self.save_preferences.clicked.connect(self._save_preferences)
        row.addWidget(self.save_preferences)
        self._escape = QShortcut(QKeySequence("Esc"), self)
        self._escape.setEnabled(False)
        self._escape.activated.connect(self._return_to_tool)
        return box

    def _bind_shortcuts(self) -> None:
        for shortcut in self._shortcuts:
            shortcut.setEnabled(False)
            shortcut.deleteLater()
        self._shortcuts.clear()
        # 外部队列可能只支持旧工具，未显示的绑定仍保存在配置中。
        for tool_id in self.preferences_page.shortcuts:
            nav = self.rail.tool_button(tool_id)
            key = self.loaded.preferences.shortcuts.get(tool_id)
            if not key:
                nav.setToolTip("")
                continue
            nav.setToolTip(f"{nav.accessibleName()}  ·  {key}")
            sequence = QKeySequence.fromString(key, QKeySequence.SequenceFormat.PortableText)
            shortcut = QShortcut(sequence, self)
            shortcut.setAutoRepeat(False)
            shortcut.setEnabled(not self.editing_preferences)
            shortcut.activated.connect(partial(self.select_tool, tool_id))
            self._shortcuts.append(shortcut)

    def _open_preferences(self) -> None:
        if self._closing:
            return
        self.rail.settings_button.setChecked(True)
        if self.editing_preferences:
            return
        nav = self.rail.tool_button(self._active.id)
        nav.setChecked(False)
        if self._active.icon_key:
            nav.setIcon(icon(self._active.icon_key, MUTED))
        self.workspace_stack.setCurrentWidget(self.preferences_page)
        self.output_box.hide()
        self.preference_actions.show()
        self.setAcceptDrops(False)
        self._escape.setEnabled(True)
        for shortcut in self._shortcuts:
            shortcut.setEnabled(False)
        self.title.setText("设置")
        self.subtitle.setText("管理本机保存位置、工具快捷键和运行配置。")
        self._restore_preferences()

    def _restore_preferences(self) -> None:
        self.preferences_page.restore(self.loaded.preferences)
        self.save_preferences.setEnabled(not self.loaded.warning)
        self.preferences_page.setEnabled(not self.loaded.warning)
        if self.loaded.warning:
            self._message(self.loaded.warning, "error")
            self.reload_preferences.setFocus()
        else:
            self._message("设置仅保存在本机。取消或切换工具会放弃未保存的更改。")
            self.preferences_page.directory.setFocus()

    def _reload_preferences(self) -> None:
        self.loaded = self.store.load()
        self.workspaces.set_default_directory(self.loaded.preferences.default_directory)
        self._bind_shortcuts()
        self.rail.restore_expansion(self.loaded.preferences.expansion)
        self._saved_expansion = self.rail.expansion_state()
        self._restore_preferences()

    def _save_preferences(self) -> None:
        try:
            expansion = self.rail.expansion_state()
            draft = self.preferences_page.draft(self.loaded.preferences, expansion)
            inactive = {
                tool_id: key
                for tool_id, key in self.loaded.preferences.shortcuts.items()
                if tool_id not in self.preferences_page.shortcuts
            }
            if inactive:
                if set(inactive.values()).intersection(draft.shortcuts.values()):
                    self.preferences_page.tabs.setCurrentIndex(1)
                    raise UserError("该快捷键已由当前版本未启用的工具使用，请换一个组合键。")
                draft = replace(draft, shortcuts={**inactive, **draft.shortcuts})
            self.loaded = self.store.save(draft, previous=self.loaded)
        except UserError as exc:
            self._message(str(exc), "error")
            return
        self._saved_expansion = expansion
        self.workspaces.set_default_directory(draft.default_directory)
        self._bind_shortcuts()
        self._return_to_tool()
        self.status.setText("设置已保存。" + self.status.text())

    def _save_expansion(self) -> None:
        self._expansion_timer.stop()
        if self.queue.active:
            self._expansion_timer.start()
            return
        expansion = self.rail.expansion_state()
        if self.loaded.warning or expansion == self._saved_expansion:
            return
        try:
            # 只合并已提交的设置，避免把设置页尚未确认的内容写入磁盘。
            updated = replace(self.loaded.preferences, expansion=expansion)
            self.loaded = self.store.save(updated, previous=self.loaded)
        except UserError as exc:
            self._message(f"侧栏状态未保存。{exc}", "error")
            return
        self._saved_expansion = expansion

    def _return_to_tool(self) -> None:
        if self.editing_preferences:
            self.select_tool(self._active.id)
            self._focus_tool()

    def _file_workspace(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        self.content = QStackedWidget()
        self.drop = DropArea()
        self.drop.choose.connect(self._choose)
        self.content.addWidget(self.drop)
        self.files_page = self._queue_box()
        self.content.addWidget(self.files_page)
        layout.addWidget(self.content, 1)
        self.settings = Settings()
        self.settings.changed.connect(self._draft_changed)
        layout.addWidget(self.settings)
        return page

    @property
    def tool(self) -> Tool:
        return self.workspace.tool

    @property
    def sources(self) -> Sequence[Source]:
        return self.workspace.sources

    @property
    def result_path(self) -> Path | None:
        if self._document:
            return self._document.result_path
        if self._active.id == PAGE_TOOL:
            result_event = self._page_result
            return result_event.result.directory if result_event and result_event.result else None
        result = self.workspace.last_result
        return result.directory if result else None

    def _describe(self) -> None:
        description = self.workspace.spec.description
        if self.tool is Tool.UNSTAMP and self.workspace.draft.manual_removal:
            description = "移除与输入内容完全相同的独立文字块。相同的正文块也会被移除，请核对副本。"
        self.subtitle.setText(description)

    def _draft_changed(self) -> None:
        if self._active.id in (PAGE_TOOL, PASSWORD_TOOL, *OFFLINE):
            return
        had_result = self.workspace.last_result is not None or bool(self.workspace.last_error)
        self.workspace.set_draft(self.settings.draft())
        self._describe()
        if had_result and self.workspace.last_result is None:
            self._show_result()

    def _queue_box(self) -> QFrame:
        frame = _box()
        box = QVBoxLayout(frame)
        box.setContentsMargins(18, 13, 18, 12)
        top = _row()
        self.summary = label("", "field")
        self.summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.summary, 1)
        self.compare = button("查看原件", "flat")
        self.compare.setCheckable(True)
        self.compare.clicked.connect(self._compare)
        top.addWidget(self.compare)
        clear = button("清空", "flat")
        clear.clicked.connect(self._clear)
        top.addWidget(clear)
        self.add = button(" 添加文件", "", "plus")
        self.add.clicked.connect(self._choose)
        top.addWidget(self.add)
        box.addLayout(top)
        self.files = QListWidget()
        self.files.setAcceptDrops(False)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.files.currentRowChanged.connect(self._select_row)
        box.addWidget(self.files, 1)
        self.preview = Preview()
        box.addWidget(self.preview, 1)
        return frame

    def _select_row(self, index: int) -> None:
        self.workspace.selection = index

    def _compare(self, original: bool) -> None:
        result = self.workspace.last_result
        if result is None or result.comparison is None:
            return
        self.workspace.show_original = original
        number, before, after = result.comparison
        self.compare.setText("查看结果" if original else "查看原件")
        title = "原件" if original else "去水印后"
        self.preview.display(before if original else after, f"{title} · 第 {number} 页")

    def _show_result(self) -> None:
        result = self.workspace.last_result
        has_comparison = result is not None and result.comparison is not None
        self.compare.setVisible(has_comparison)
        self.compare.setChecked(has_comparison and self.workspace.show_original)
        if has_comparison:
            self._compare(self.workspace.show_original)
        elif self.sources and not self.workspace.policy.multiple:
            self.preview.display(self.sources[0].thumbnail)
        else:
            self.preview.display("")
        if result is not None:
            self._message(result.message, "success")
            self.open_folder.show()
        elif self.tool is Tool.MERGE and len(self.sources) == 1:
            self._message("再添加一份 PDF 即可合并。")
        else:
            self._message("结果将保存到独立文件夹，原文件保持不变。")
        if self.workspace.last_error:
            self._message(self.workspace.last_error, "error")

    def _output_box(self) -> QFrame:
        box = _box()
        row = _row(box, 12)
        row.setContentsMargins(20, 17, 20, 17)
        row.addWidget(label("保存位置", "field"))
        self.location = QLineEdit()
        self.location.setReadOnly(True)
        self.location.setAccessibleName("保存位置")
        self.location.addAction(icon("folder"), QLineEdit.ActionPosition.LeadingPosition)
        self.location.setPlaceholderText("与源文件相同的目录")
        self.location.setMinimumHeight(38)
        row.addWidget(self.location, 1)
        self.browse = button("更改")
        self.browse.setMinimumHeight(38)
        self.browse.clicked.connect(self._browse)
        row.addWidget(self.browse)
        self.reset = button("", "flat", "remove")
        self.reset.setToolTip("恢复默认保存位置")
        self.reset.setAccessibleName("恢复默认保存位置")
        self.reset.clicked.connect(self._reset)
        self.reset.hide()
        row.addWidget(self.reset)
        row.addSpacing(4)
        self.action = button("", "primary")
        self.action.setMinimumWidth(137)
        self.action.setFixedHeight(42)
        self.action.pressed.connect(self._capture_action)
        self.action.clicked.connect(self._action)
        row.addWidget(self.action)
        return box

    def _footer(self) -> QVBoxLayout:
        footer = QVBoxLayout()
        footer.setSpacing(0)
        self.task_row = QWidget()
        running = _row(self.task_row, 8)
        self.running_label = label("", "field")
        self.running_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        running.addWidget(self.running_label, 1)
        self.bar = QProgressBar()
        self.bar.setFixedSize(116, 6)
        self.bar.setTextVisible(False)
        running.addWidget(self.bar)
        self.waiting_label = label("", "muted")
        running.addWidget(self.waiting_label)
        self.cancel_current = button("取消当前任务", "flat")
        self.cancel_current.pressed.connect(self._capture_cancel)
        self.cancel_current.clicked.connect(self._cancel_current)
        running.addWidget(self.cancel_current)
        footer.addWidget(self.task_row)
        self.task_row.hide()
        row = _row()
        # 工作进程的回执可能在布局更新期间到达。使用固定样式，避免手动重入 Qt 的样式刷新。
        self._status_labels = {key: label("", key) for key in ("muted", "success", "error")}
        self.status = self._status_labels["muted"]
        for item in self._status_labels.values():
            item.setWordWrap(True)
            item.setMinimumHeight(34)
            row.addWidget(item, 1)
            item.setVisible(item is self.status)
        self.open_folder = button(" 打开结果文件夹", "flat", "browse")
        self.open_folder.hide()
        self.open_folder.clicked.connect(self._open)
        row.addWidget(self.open_folder)
        self.show_history = button("任务记录", "flat")
        self.show_history.hide()
        self.show_history.clicked.connect(self._show_history)
        row.addWidget(self.show_history)
        footer.addLayout(row)
        return footer

    def _show_history(self) -> None:
        self.history.show_tasks(self.current_task_id)

    def _capture_cancel(self) -> None:
        self._cancel_target = self.current_task_id

    def _cancel_current(self) -> None:
        target, self._cancel_target = self._cancel_target, None
        if target is not None and target == self.current_task_id:
            self.queue.cancel(target)

    def select(self, tool: Tool) -> None:
        self.select_tool(self.workspaces.id_for(tool))

    def select_tool(self, tool_id: str) -> None:
        if self._closing:
            return
        spec = self.registry.resolve(tool_id)
        if spec.workspace_key == "password" and self.password_workspace is None:
            passwords = PasswordWorkspace(self.queue, self._limits)
            passwords.state_changed.connect(self._password_changed)
            self.password_workspace = passwords
            self._views["password"] = passwords
            self.workspace_stack.addWidget(passwords)
        if spec.workspace_key == "pages" and self.page_workspace is None:
            pages = PageWorkspace(self.queue, self._limits)
            pages.state_changed.connect(self._page_changed)
            pages.message.connect(self._page_message)
            self.page_workspace = pages
            self._views["pages"] = pages
            self.workspace_stack.addWidget(pages)
        if spec.workspace_key is None:
            raise UserError("工具工作区不可用。")
        if tool_id in OFFLINE and tool_id not in self.offline_workspaces:
            offline = OfflineWorkspace(
                tool_id, spec.action_label or "保存副本", self.queue, self._limits
            )
            offline.state_changed.connect(self._offline_changed)
            self.offline_workspaces[tool_id] = offline
            self._views[spec.workspace_key] = offline
            self.workspace_stack.addWidget(offline)
        page = self._views[spec.workspace_key]
        self._active = spec
        if self.editing_preferences:
            self.preference_actions.hide()
            self.output_box.show()
            self._escape.setEnabled(False)
            for shortcut in self._shortcuts:
                shortcut.setEnabled(True)
            self.rail.settings_button.setChecked(False)
            if spec.icon_key:
                self.rail.tool_button(tool_id).setIcon(icon(spec.icon_key, ACCENT))
        if self.rail.current_tool_id != tool_id:
            self.rail.set_current_tool(tool_id)
        self.rail.tool_button(tool_id).setChecked(True)
        self.setAcceptDrops(tool_id not in (PAGE_TOOL, PASSWORD_TOOL, *OFFLINE))
        self.workspace_stack.setCurrentWidget(page)
        self.title.setText(spec.title)
        self._fit_status_rows()
        if isinstance(page, (PasswordWorkspace, OfflineWorkspace)):
            self.subtitle.setText(spec.description)
            page.set_output(self.loaded.preferences, page.destination)
            return
        if tool_id == PAGE_TOOL:
            self.subtitle.setText(spec.description)
            self._page_changed()
            return
        state = self.workspaces.build(tool_id)
        self.workspace = state
        self.settings.restore(state.tool, state.draft)
        self._describe()
        hint = "选择一份 PDF"
        if state.tool is Tool.MERGE:
            hint = "支持多选，添加后可调整合并顺序"
        elif state.tool is Tool.COMPOSE:
            hint = "支持 JPG、PNG、WebP 和 BMP"
        elif state.tool is Tool.UNSTAMP:
            hint = "选择一份带水印的 PDF，处理后另存副本"
        self.drop.set_tool(state.tool, f"{hint}  ·  上限 {self.limits.max_bytes // 1024**2} MB")
        self.add.setText(" 添加文件" if state.policy.multiple else "更换文件")
        self.add.setIcon(icon("plus" if state.policy.multiple else "browse"))
        self._refresh()

    def _offline_changed(self) -> None:
        if self.editing_preferences:
            return
        page = self.offline_workspaces.get(self._active.id)
        if page is None or self.sender() is not page:
            return
        self._location()
        self._update_controls()
        if page.result_path:
            self._message(page.notice or "已保存副本，原文件保持不变。", "success")
            self.open_folder.show()
        elif page.notice:
            self._message(page.notice, "error")
        else:
            self._message("结果将保存到独立文件夹，原文件保持不变。")

    def _password_changed(self) -> None:
        page = self.password_workspace
        if page is None or self._active.id != PASSWORD_TOOL or self.editing_preferences:
            return
        self._location()
        self._update_controls()
        if page.result_path is not None:
            description = "解密" if page.source and page.source.encrypted else "加密"
            self._message(f"已保存{description}副本，原文件保持不变。" + page.notice, "success")
            self.open_folder.show()
        elif page.notice:
            self._message(page.notice, "error")
        else:
            self._message("结果将保存到独立文件夹，原文件保持不变。")

    def _page_message(self, message: str) -> None:
        if self._active.id == PAGE_TOOL and not self.editing_preferences:
            self._message(message, "error")

    def _page_changed(self) -> None:
        pages = self.page_workspace
        if pages is None:
            return
        parent = self.loaded.preferences.output_parent(self._page_destination, pages.path)
        # 同一路径再次打开时 revision 可能从零开始，计划对象的身份也必须参与判断。
        if pages.plan is not self._page_plan:
            self._page_saved = False
        if pages.plan is not self._page_plan or parent != self._page_parent:
            self._page_generation += 1
            self._page_plan = pages.plan
            self._page_parent = parent
            self._page_result = None
        if self._active.id != PAGE_TOOL or self.editing_preferences:
            return
        self._location()
        self._update_controls()
        event = self._page_result
        if event and event.phase is Phase.COMPLETED and event.result:
            self._message("已导出页面管理副本。" + event.result.note, "success")
            self.open_folder.setVisible(self.result_path is not None)
        elif event:
            self._message(event.message, "error")
        else:
            self._message("结果将保存到独立文件夹，原文件保持不变。")

    def _export_pages(self) -> None:
        pages = self.page_workspace
        if (
            not pages
            or not pages.can_export
            or not pages.plan
            or not pages.path
            or not self._page_parent
        ):
            return
        self._page_submitting = _PageExport(
            pages.path, self._page_parent, self._page_generation, pages.plan.revision
        )
        try:
            pages.export_to(self._page_parent)
        except UserError as exc:
            self._page_message(str(exc))
        finally:
            self._page_submitting = None

    def _refresh(self) -> None:
        # 切换工具时，清空旧列表产生的信号不能改写新工具的选择。
        with QSignalBlocker(self.files):
            self.files.clear()
            if self.workspace.policy.multiple and self.sources:
                self._populate_files()
        self.content.setCurrentWidget(self.files_page if self.sources else self.drop)
        self.preview.setVisible(not self.workspace.policy.multiple)
        self.files.setVisible(self.workspace.policy.multiple)
        self.summary.setToolTip("")
        if self.sources and not self.workspace.policy.multiple:
            first = self.sources[0]
            name = self.summary.fontMetrics().elidedText(
                Path(first.path).name, Qt.TextElideMode.ElideMiddle, 260
            )
            self.summary.setText(f"{name}   ·   共 {first.pages} 页")
            self.summary.setToolTip(first.path)
        self._location()
        self._update_controls()
        self._show_result()

    def _populate_files(self) -> None:
        self.summary.setText(
            f"已选 {len(self.sources)} 个文件   ·   共 {sum(s.pages for s in self.sources)} 页"
        )
        for index, source in enumerate(self.sources):
            item = QListWidgetItem(self.files)
            item.setSizeHint(QSize(0, 74))
            self.files.setItemWidget(item, FileRow(source, index, len(self.sources), self._change))
        if 0 <= self.workspace.selection < len(self.sources):
            self.files.setCurrentRow(self.workspace.selection)

    def _change(self, index: int, step: int) -> None:
        if self._locked or self._active.id in (PAGE_TOOL, PASSWORD_TOOL, *OFFLINE):
            return
        try:
            self.workspace.change(index, step)
        except UserError as exc:
            self._message(str(exc), "error")
            return
        self._refresh()

    def _clear(self) -> None:
        if self._document is not None:
            self._document.clear()
        elif not self._locked and self._active.id != PAGE_TOOL:
            self.workspace.clear()
            self._refresh()

    def _choose(self) -> None:
        if self._locked or self.editing_preferences:
            return
        if self._document is not None:
            self._document.choose()
            return
        if self._active.id == PAGE_TOOL and self.page_workspace:
            self.page_workspace.choose()
            return
        state = self.workspace
        policy = state.policy
        patterns = " ".join(f"*{suffix}" for suffix in sorted(policy.extensions))
        filters = f"图片 ({patterns})" if self.tool is Tool.COMPOSE else f"PDF ({patterns})"
        if policy.multiple:
            files, _ = QFileDialog.getOpenFileNames(self, "选择文件", "", filters)
        else:
            name, _ = QFileDialog.getOpenFileName(self, "选择 PDF", "", filters)
            files = [name] if name else []
        if files and self.workspace is state and self._active.id == state.spec.id:
            self.inspect(files)

    def inspect(self, paths: list[str]) -> None:
        if self.editing_preferences or self._locked:
            return
        if isinstance(self._document, OfflineWorkspace):
            self._document.open_files([Path(p) for p in paths])
            return
        if self._active.id == PASSWORD_TOOL:
            if len(paths) == 1 and self.password_workspace is not None:
                self.password_workspace.open_document(Path(paths[0]))
            else:
                self._message("加密或解密一次只接受一份 PDF。", "error")
            return
        if self._active.id == PAGE_TOOL:
            if len(paths) == 1 and self.page_workspace is not None:
                self.page_workspace.open_document(Path(paths[0]))
            else:
                self._page_message("页面管理一次只接受一份 PDF。")
            return
        try:
            self._start(self.workspace.inspect(paths))
        except UserError as exc:
            self._message(str(exc), "error")

    def _location(self) -> None:
        if self._document is not None:
            path = self._document.output_parent
            manual = self._document.destination
        elif self._active.id == PAGE_TOOL:
            path, manual = self._page_parent, self._page_destination
        else:
            path, manual = self.workspace.output_parent, self.workspace.destination
        self.location.setText(str(path) if path else "")
        self.location.setToolTip(self.location.text())
        self.reset.setVisible(manual is not None)

    def _browse(self) -> None:
        selected = self._active
        directory = QFileDialog.getExistingDirectory(self, "选择保存位置", self.location.text())
        if directory and selected is self._active:
            self._set_destination(Path(directory))

    def _set_destination(self, directory: Path | None) -> None:
        if self._locked or self.editing_preferences:
            return
        try:
            destination = self.loaded.preferences.output_parent(directory, None)
            if self._document is not None:
                self._document.set_output(
                    self.loaded.preferences, destination if directory else None
                )
                return
        except UserError as exc:
            self._message(str(exc), "error")
            return
        if self._active.id == PAGE_TOOL:
            self._page_destination = destination if directory else None
            self._page_changed()
            return
        self.workspace.set_destination(destination if directory else None)
        self._location()
        self._show_result()

    def _reset(self) -> None:
        self._set_destination(None)

    def _capture_action(self) -> None:
        self._pressed_action = self._action_key()

    def _action_key(self) -> tuple[str, int]:
        if self._document is not None:
            return self._active.id, self._document.generation
        revision = (
            self._page_generation if self._active.id == PAGE_TOOL else self.workspace.revision
        )
        return self._active.id, revision

    def _action(self) -> None:
        # 按下到松开之间可能切换了工作区或改变了输入。
        pressed, self._pressed_action = self._pressed_action, None
        if pressed != self._action_key():
            return
        if self.editing_preferences or self._locked:
            return
        if self._document is not None:
            self._document.submit()
            return
        if self._active.id == PAGE_TOOL:
            self._export_pages()
            return
        if not self.sources:
            return
        try:
            self._start(self.workspace.snapshot())
        except UserError as exc:
            self._message(str(exc), "error")

    def _start(self, request: WorkspaceRequest) -> None:
        self._submitting = request
        try:
            self.queue.submit(request, self._limits)
        except UserError as exc:
            self._message(str(exc), "error")
        finally:
            self._submitting = None

    def _update_controls(self) -> None:
        # 预检只占用所属工具的输入。写入使用不可变快照，编辑新草稿不会改变排队任务。
        if self._document is not None:
            page = self._document
            self.browse.setEnabled(not page.busy)
            self.reset.setEnabled(not page.busy)
            self.action.setEnabled(page.ready and not self._closing)
            self.action.setText(page.action_label)
            return
        if self._active.id == PAGE_TOOL:
            ready = self.page_workspace is not None and self.page_workspace.can_export
            self.browse.setEnabled(True)
            self.reset.setEnabled(True)
            self.action.setEnabled(ready and self._page_parent is not None)
            self.action.setText(
                "加入队列" if self._pending and ready else self._active.action_label or ""
            )
            return
        inspecting = self.workspace.inspecting
        for widget in (self.content, self.settings, self.browse, self.reset):
            widget.setEnabled(not inspecting)
        self.action.setEnabled(
            not inspecting and len(self.sources) >= self.workspace.policy.min_files
        )
        if inspecting:
            self.action.setText("文件预检中")
        elif self._pending and self.action.isEnabled():
            self.action.setText("加入队列")
        else:
            self.action.setText(self.workspace.action_label)

    def _update_running(self) -> None:
        self._fit_status_rows()
        self.task_row.setVisible(bool(self._pending))
        self.show_history.show()
        if not self._pending:
            return
        event = next(iter(self._pending.values()))
        title = (
            _PASSWORD_TITLES[event.password_action]
            if event.password_action is not None
            else self.registry.resolve(event.tool_id).title
        )
        percent = event.percent
        self.bar.setRange(0, 0 if percent is None else 100)
        self.bar.setValue(percent or 0)
        suffix = "" if percent is None else f"  {percent}%"
        text = f"{title} · {event.message}{suffix}"
        self.running_label.setText(text)
        self.running_label.setToolTip(text)
        self.waiting_label.setText(f"等待 {len(self._pending) - 1} 项")
        self.cancel_current.setEnabled(event.phase is not Phase.CANCELLING)

    def _message(self, message: str, style: str = "muted") -> None:
        current = self._status_labels[style]
        if current is not self.status:
            self.status.hide()
            self.status.clear()
            self.status = current
            current.show()
        self.status.setText(message)
        self.open_folder.hide()

    def _legacy_progress(self, percent: int, message: str) -> None:
        if not self._closing and not self._pending and 0 <= percent < 100:
            self._message(f"{message}   {percent}%")

    def _task_event(self, event: TaskEvent) -> None:
        if event.tool_id in OFFLINE:
            if event.tool_id in self.offline_workspaces and event.kind != TaskKind.PREVIEW:
                self._document_event(event, self.registry.resolve(event.tool_id).title)
            return
        if event.tool_id == PASSWORD_TOOL:
            self._password_event(event)
            return
        if event.tool_id == PAGE_TOOL:
            if self.page_workspace is not None and event.kind is not TaskKind.PREVIEW:
                self._page_event(event)
            return
        key = event.task_id
        if event.phase is Phase.QUEUED:
            request = self._submitting
            if request is None or key in self._pending:
                return
            kind = TaskKind.INSPECT if request.destination is None else TaskKind.EXECUTE
            if (event.tool_id, event.revision, event.kind) != (
                request.tool_id,
                request.revision,
                kind,
            ):
                return
            state = self.workspaces.build(event.tool_id)
            had_error = bool(state.last_error)
            state.track(key, request)
            self._pending[key] = event
            self.history.record(event, state.spec.title, request)
            self._update_controls()
            self._update_running()
            if had_error and state.spec.id == self._active.id and not self.editing_preferences:
                self._show_result()
            return
        previous = self._pending.get(key)
        if previous is None or (event.tool_id, event.revision, event.kind) != (
            previous.tool_id,
            previous.revision,
            previous.kind,
        ):
            return
        state = self.workspaces.build(event.tool_id)
        request = state.request_for(key)
        if not event.terminal:
            if previous.phase is Phase.CANCELLING:
                return
            self._pending[key] = event
            self.history.record(event, state.spec.title, request)
            self._update_running()
            return

        del self._pending[key]
        state.retire(key)
        self._finish_task(state, request, event)
        self._update_controls()
        self._update_running()
        if self._close_prompt is not None and not self._pending and not self._unsaved_pages:
            self._close_prompt.reject()

    def _password_event(self, event: TaskEvent) -> None:
        action = event.password_action
        if not isinstance(action, PasswordAction):
            return
        kind = TaskKind.INSPECT if action is PasswordAction.INSPECT else TaskKind.EXECUTE
        if event.kind is not kind:
            return
        self._document_event(event, _PASSWORD_TITLES[action])

    def _document_event(self, event: TaskEvent, title: str) -> None:
        kind = event.kind
        action = event.password_action
        key = event.task_id
        previous = self._pending.get(key)
        if event.phase is Phase.QUEUED:
            if previous is not None:
                return
        elif (
            previous is None
            or previous.tool_id != event.tool_id
            or previous.kind != kind
            or previous.password_action is not action
            or previous.revision != event.revision
            or (previous.phase is Phase.CANCELLING and not event.terminal)
        ):
            return
        if event.terminal:
            del self._pending[key]
            if event.phase is Phase.COMPLETED:
                self.bar.setRange(0, 100)
                self.bar.setValue(100)
        else:
            self._pending[key] = event
        # 任务记录仅展示操作和结果目录，不接收源文件、密码请求或预检快照。
        summary = replace(event, result=None) if kind is TaskKind.INSPECT else event
        self.history.record(summary, title, None)
        self._update_controls()
        self._update_running()
        if self._close_prompt is not None and not self._pending and not self._unsaved_pages:
            self._close_prompt.reject()

    def _page_event(self, event: TaskEvent) -> None:
        key = event.task_id
        previous = self._pending.get(key)
        if event.phase is Phase.QUEUED:
            if previous is not None:
                return
            if event.kind is TaskKind.EXECUTE:
                captured = self._page_submitting
                if captured is None or captured.revision != event.revision:
                    return
                self._page_exports[key] = captured
        elif (
            previous is None
            or (previous.kind, previous.revision) != (event.kind, event.revision)
            or (previous.phase is Phase.CANCELLING and not event.terminal)
        ):
            return
        request = self._page_exports.get(key)
        note = ""
        if event.terminal:
            del self._pending[key]
            self._page_exports.pop(key, None)
            if request is not None:
                if request.generation == self._page_generation:
                    self._page_result = event
                    if event.phase is Phase.COMPLETED:
                        self._page_saved = True
                    self._page_changed()
                elif event.phase is Phase.COMPLETED:
                    note = "已导出先前的页面计划，当前编辑保持不变。"
            if event.phase is Phase.COMPLETED:
                self.bar.setRange(0, 100)
                self.bar.setValue(100)
        else:
            self._pending[key] = event
        self.history.record(event, self.registry.resolve(PAGE_TOOL).title, request, note)
        self._update_controls()
        self._update_running()
        if self._close_prompt is not None and not self._pending and not self._unsaved_pages:
            self._close_prompt.reject()

    def _finish_task(
        self, state: WorkspaceState, request: WorkspaceRequest, event: TaskEvent
    ) -> None:
        current = state.matches(request)
        visible = state.spec.id == self._active.id and not self.editing_preferences
        note = ""
        error = ""
        if not current:
            if event.phase is Phase.COMPLETED:
                note = "任务已完成。当前草稿已变化，保留原有预览。"
        elif event.phase is Phase.COMPLETED and event.result is not None:
            try:
                state.present_result(request, event.result.payload(), self._limits.limits)
            except UserError as exc:
                error = str(exc)
            except (ValueError, TypeError, KeyError):
                error = "工作进程的结果不完整，请重新执行。"
            if error:
                # 工作者可以通过单批预检，合并进已有列表后仍可能超出总限额。
                event = replace(event, phase=Phase.FAILED, message=error, result=None)
        else:
            error = event.message
        self.history.record(event, state.spec.title, request, note)
        if event.phase is Phase.COMPLETED:
            self.bar.setRange(0, 100)
            self.bar.setValue(100)
        if request.destination is None:
            state.set_default_directory(self.loaded.preferences.default_directory)
        if current:
            state.last_error = error
        if visible and current:
            if request.destination is None:
                self._refresh()
            else:
                self._show_result()

    def _open(self) -> None:
        if self.result_path and not QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(self.result_path))
        ):
            self._message(f"无法打开文件夹，请手动访问 {self.result_path}", "error")

    def _help(self) -> None:
        QMessageBox.information(
            self,
            "使用帮助",
            "选择左侧工具，拖入文件或点击选择。合并时使用行尾箭头调整顺序。\n\n"
            "页码示例  1-3,5,8-10\n拆分会分别生成三份文件。水印仅作用于指定页，其他页面保留。\n\n"
            "去水印时请先用自动识别。若水印文字可选但未被识别，可改用指定文字。"
            "整块文字相同的正文也会被移除，请核对副本。\n\n"
            f"每次最多 {MAX_FILES} 个文件、{self.limits.pages} 页、{self.limits.max_bytes // 1024**2} MB。"
            f"单次任务限时 {self.limits.timeout} 秒。\n\n"
            "只处理可信的本机文件。结果保存在独立目录，原文件不变。"
            "请保留原件，导出的文档可能不包含原有书签、附件及可交互内容。",
        )

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        urls = event.mimeData().urls()
        if (
            not self.editing_preferences
            and self._active.id not in (PAGE_TOOL, PASSWORD_TOOL, *OFFLINE)
            and not self._locked
            and urls
            and all(u.isLocalFile() for u in urls)
        ):
            event.acceptProposedAction()
            self.drop.highlight = True
            self.drop.update()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self.drop.highlight = False
        self.drop.update()
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self.drop.highlight = False
        self.drop.update()
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths and not self._locked and not self.editing_preferences:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.inspect(paths)

    @property
    def _unsaved_pages(self) -> bool:
        if any(view.dirty for view in self.offline_workspaces.values()):
            return True
        pages = self.page_workspace
        return pages is not None and (
            pages.canvas.cropping or (pages.dirty and not self._page_saved)
        )

    def _ask_before_close(self) -> None:
        if self._close_prompt is not None:
            self._close_prompt.raise_()
            return
        prompt = QMessageBox(self)
        self._close_prompt = prompt
        running = bool(self._pending)
        prompt.setWindowTitle("任务正在运行" if running else "页面编辑尚未导出")
        question = (
            "仍有任务正在运行或排队。是否取消全部未完成任务并退出？" if running else "确定退出？"
        )
        if self._unsaved_pages:
            question = "退出会丢弃尚未导出的页面编辑。" + question
        prompt.setText(question)
        prompt.setInformativeText("已保存的结果会保留，原文件保持不变。")
        wait = prompt.addButton(
            "继续等待" if running else "继续编辑", QMessageBox.ButtonRole.RejectRole
        )
        leave = prompt.addButton(
            "取消任务并退出" if running else "放弃编辑并退出",
            QMessageBox.ButtonRole.DestructiveRole,
        )
        prompt.setDefaultButton(wait)
        prompt.setEscapeButton(wait)

        def answered() -> None:
            self._close_prompt = None
            prompt.deleteLater()
            if prompt.clickedButton() is leave:
                self._begin_shutdown()
                if self.queue.is_stopped:
                    self.close()

        prompt.finished.connect(answered)
        prompt.open()

    def _begin_shutdown(self) -> None:
        self._closing = True
        if self.password_workspace:
            self.password_workspace.forget_password()
        self._expansion_timer.stop()
        self.queue.shutdown()
        if not self.queue.is_stopped:
            self.setEnabled(False)
            # 不在主线程等待 QThread，保留事件循环直至最后一份回执送达。
            self.queue.stopped.connect(self.close)

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self.queue.is_stopped:
            if self._closing:
                event.ignore()
                return
            if self._pending or self._unsaved_pages:
                event.ignore()
                self._ask_before_close()
                return
            self._begin_shutdown()
        if self.queue.is_stopped:
            self.history.close()
            self._save_expansion()
            event.accept()
        else:
            event.ignore()
