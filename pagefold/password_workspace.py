"""PDF 密码工作区。界面只接收预检摘要，文件和密码副本由受限工作进程处理。"""

from pathlib import Path

from PySide6.QtCore import QMimeData, QSignalBlocker, Qt, Signal, Slot
from PySide6.QtGui import (
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QHideEvent,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
)

from .model import UserError, local_path
from .preferences import LimitSnapshot, Preferences
from .requests_v2 import PASSWORD_TOOL
from .task_queue import PasswordAction, PasswordInspection, Phase, TaskEvent, TaskQueue
from .visual import ACCENT, DropArea, button, icon, label


def _password_field(title: str) -> QLineEdit:
    field = QLineEdit()
    field.setAccessibleName(title)
    field.setEchoMode(QLineEdit.EchoMode.Password)
    field.setAcceptDrops(False)
    field.setDragEnabled(False)
    field.setInputMethodHints(
        Qt.InputMethodHint.ImhSensitiveData
        | Qt.InputMethodHint.ImhNoPredictiveText
        | Qt.InputMethodHint.ImhNoAutoUppercase
    )
    # 允许多输入一位，以免超长密码被控件静默截断为有效的 127 字节。
    field.setMaxLength(128)
    return field


class PasswordWorkspace(QStackedWidget):
    """一个窗口一次编辑一份文件。只接受与当前任务编号和文档版本匹配的结果。"""

    state_changed = Signal()

    def __init__(self, queue: TaskQueue, limits: LimitSnapshot) -> None:
        super().__init__()
        self.queue = queue
        self.limits = limits
        self.source: PasswordInspection | None = None
        self.destination: Path | None = None
        self.output_parent: Path | None = None
        self.result_path: Path | None = None
        self.notice = ""
        self.generation = 0
        self._preferences = Preferences()
        self._revision = 0
        self._task: str | None = None
        self._submitting = False
        self._submitted_parent: Path | None = None
        self.setAcceptDrops(True)
        self.drop = DropArea()
        self.drop.art.setMinimumHeight(1)
        self.drop.title.setText("拖放 PDF 文件到这里")
        self.drop.tip.setText(
            f"自动识别加密状态  ·  一次一份 PDF  ·  上限 {limits.values['max_mb']} MB"
        )
        self.drop.pick.setText(" 选择 PDF 文件")
        self.drop.choose.connect(self.choose)
        self.addWidget(self.drop)
        self.form = self._form()
        self.addWidget(self.form)
        self.queue.changed.connect(self._event)
        application = QApplication.instance()
        if isinstance(application, QApplication):
            application.applicationStateChanged.connect(self._application_state)

    def _form(self) -> QFrame:
        card = QFrame()
        card.setObjectName("box")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 12, 22, 14)
        layout.setSpacing(10)
        header = QHBoxLayout()
        self.name = label("", "field")
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.name, 1)
        self.replace_file = button("更换文件", "flat", "browse")
        self.replace_file.clicked.connect(self.choose)
        header.addWidget(self.replace_file)
        self.clear_file = button("清空", "flat")
        self.clear_file.clicked.connect(self.clear)
        header.addWidget(self.clear_file)
        layout.addLayout(header)
        line = QFrame()
        line.setObjectName("line")
        line.setFixedHeight(1)
        layout.addWidget(line)
        layout.addStretch()
        heading = QHBoxLayout()
        heading.setSpacing(8)
        shield = label("")
        shield.setPixmap(icon("safe", ACCENT).pixmap(23, 23))
        heading.addWidget(shield)
        self.protection = label("", "dropTitle")
        heading.addWidget(self.protection)
        self.detail = label("", "muted")
        heading.addWidget(self.detail)
        heading.addStretch()
        layout.addLayout(heading)
        self.hint = label("", "muted")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        self.prompt = label("", "field")
        self.password = _password_field("打开密码")
        self.confirm_label = label("确认密码", "field")
        self.confirm = _password_field("确认密码")
        self.confirm.setPlaceholderText("再次输入新密码")
        self.reveal = button("按住查看", "flat")
        self.reveal.setAccessibleName("按住显示密码，松开隐藏")
        self.reveal.pressed.connect(self._show_password)
        self.reveal.released.connect(self._mask)
        grid.addWidget(self.prompt, 0, 0)
        grid.addWidget(self.password, 0, 1)
        grid.addWidget(self.reveal, 0, 2)
        grid.addWidget(self.confirm_label, 1, 0)
        grid.addWidget(self.confirm, 1, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        self.validation = label("", "error")
        self.validation.setMinimumHeight(20)
        layout.addWidget(self.validation)
        layout.addStretch()
        for field in (self.password, self.confirm):
            field.textChanged.connect(self._edited)
        return card

    @property
    def busy(self) -> bool:
        return self._submitting or self._task is not None

    @property
    def action_label(self) -> str:
        if self.source is None:
            return "检查中" if self.busy else "保存副本"
        return "保存解密副本" if self.source.encrypted else "保存加密副本"

    @property
    def ready(self) -> bool:
        return (
            self.source is not None
            and self.output_parent is not None
            and not self.busy
            and bool(self.password.text())
            and not self._validation_error()
        )

    def _validation_error(self) -> str:
        value = self.password.text()
        if not value or self.source is None:
            return ""
        try:
            size = len(value.encode("utf-8"))
        except UnicodeError:
            return "密码含有无效字符。"
        if "\x00" in value or size > 127:
            return "密码不能包含空字符，且 UTF-8 编码后不能超过 127 字节。"
        if not self.source.encrypted:
            if not value.strip():
                return "新密码不能全为空格。"
            if not self.confirm.text():
                return "请再次输入新密码。"
            if value != self.confirm.text():
                return "两次输入的密码不一致。"
        return ""

    @Slot()
    def _edited(self) -> None:
        self.generation += 1
        self.result_path = None
        self.notice = ""
        self.validation.setText(self._validation_error())
        self.state_changed.emit()

    @Slot()
    def _show_password(self) -> None:
        if not self.busy and self.isVisible():
            for field in (self.password, self.confirm):
                field.setEchoMode(QLineEdit.EchoMode.Normal)

    @Slot()
    def _mask(self) -> None:
        for field in (self.password, self.confirm):
            field.setEchoMode(QLineEdit.EchoMode.Password)

    def _application_state(self, state: Qt.ApplicationState) -> None:
        if state != Qt.ApplicationState.ApplicationActive:
            self._mask()

    def forget_password(self) -> None:
        self._mask()
        # setText 重置撤销栈。避免用 clear 后仍可通过撤销恢复上次的输入。
        for field in (self.password, self.confirm):
            with QSignalBlocker(field):
                field.setText("")
        self.validation.clear()
        self.generation += 1

    def hideEvent(self, event: QHideEvent) -> None:
        self.forget_password()
        super().hideEvent(event)
        self.state_changed.emit()

    def set_output(self, preferences: Preferences, destination: Path | None) -> None:
        parent = preferences.output_parent(destination, self.source.path if self.source else None)
        self._preferences = preferences
        self.destination = destination
        if parent != self.output_parent:
            self.output_parent = parent
            self.result_path = None
            self.notice = ""
            self.generation += 1
        self.state_changed.emit()

    def _refresh(self) -> None:
        self.drop.pick.setEnabled(not self.busy)
        self.drop.pick.setText(" 正在检查保护状态" if self.busy else " 选择 PDF 文件")
        self.form.setEnabled(not self.busy)
        self.setCurrentWidget(self.form if self.source else self.drop)
        self.state_changed.emit()

    @Slot()
    def clear(self) -> None:
        if self.busy:
            return
        self._revision += 1
        self.forget_password()
        self.source = None
        self.result_path = None
        self.notice = ""
        self.name.clear()
        self.name.setToolTip("")
        self.output_parent = self._preferences.output_parent(self.destination, None)
        self._refresh()

    @Slot()
    def choose(self) -> None:
        if not self.busy:
            name, _ = QFileDialog.getOpenFileName(self, "选择 PDF 文件", "", "PDF 文件 (*.pdf)")
            if name and self.isVisible():
                self.open_document(Path(name))

    def open_document(self, path: Path) -> bool:
        if self.busy:
            return False
        self.clear()
        self._submitting = True
        try:
            # 预检前验证默认保存目录的语法。文件访问和保护状态检查只在工作进程进行。
            if not isinstance(path, Path):
                raise UserError("请选择一份本机 PDF 文件。")
            self._preferences.output_parent(self.destination, path)
            self._task = self.queue.inspect_password(
                path, revision=self._revision, limits=self.limits
            )
        except UserError as exc:
            self.notice = str(exc)
        finally:
            self._submitting = False
        self._refresh()
        return self._task is not None

    def submit(self) -> None:
        source, parent = self.source, self.output_parent
        if source is None or parent is None or not self.ready:
            return
        action = PasswordAction.DECRYPT if source.encrypted else PasswordAction.ENCRYPT
        self._submitting = True
        self._submitted_parent = parent
        self.result_path = None
        self.notice = ""
        # 队列同步通知订阅者，发出排队事件前先移除控件里可读取的密码。
        password = self.password.text()
        self.forget_password()
        try:
            self._task = self.queue.submit_password(
                source, parent, action=action, password=password, limits=self.limits
            )
        except UserError as exc:
            self.notice = str(exc)
        finally:
            del password
            self._submitting = False
        self._refresh()

    @Slot(object)
    def _event(self, event: TaskEvent) -> None:
        if (
            event.tool_id != PASSWORD_TOOL
            or event.task_id != self._task
            or event.revision != self._revision
            or not event.terminal
        ):
            return
        self._task = None
        self.generation += 1
        result = event.result
        if event.phase is not Phase.COMPLETED or result is None:
            self.notice = event.message
        elif event.password_action is PasswordAction.INSPECT:
            source = result.password_inspection
            if source is None or source.revision != self._revision:
                self.notice = "无法确认文档的保护状态，请重新选择文件。"
            else:
                self.source = source
                self.output_parent = self._preferences.output_parent(self.destination, source.path)
                self._display(source)
        elif self.output_parent == self._submitted_parent:
            self.result_path = result.directory
            self.notice = result.note
        self._submitted_parent = None
        self._refresh()
        if self.isVisible() and self.source and self.result_path is None:
            self.password.setFocus()

    def _display(self, source: PasswordInspection) -> None:
        self.name.setToolTip(str(source.path))
        self._elide()
        locked = source.encrypted
        self.protection.setText("已加密" if locked else "未加密")
        size = (
            f"{source.size / 1024**2:.1f} MB"
            if source.size >= 1024**2
            else f"{max(1, source.size // 1024)} KB"
        )
        self.detail.setText(size if locked else f"{source.pages} 页  ·  {size}")
        self.prompt.setText("打开密码" if locked else "新密码")
        self.password.setAccessibleName(self.prompt.text())
        self.password.setPlaceholderText("输入原文件密码" if locked else "设置打开副本时使用的密码")
        self.confirm_label.setVisible(not locked)
        self.confirm.setVisible(not locked)
        self.hint.setText(
            "解密副本无需密码即可打开。请确认保存位置安全。"
            if locked
            else "副本将使用 AES-256 加密。请妥善保管密码，叠页不会保存密码。"
        )

    def _elide(self) -> None:
        if self.source:
            self.name.setText(
                self.name.fontMetrics().elidedText(
                    self.source.path.name,
                    Qt.TextElideMode.ElideMiddle,
                    max(120, self.width() - 270),
                )
            )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._elide()

    @staticmethod
    def _dropped(data: QMimeData) -> Path | None:
        urls = data.urls()
        if len(urls) != 1 or not urls[0].isLocalFile():
            return None
        try:
            path = local_path(urls[0].toLocalFile())
        except UserError:
            return None
        return path if path.suffix.lower() == ".pdf" else None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if not self.busy and self._dropped(event.mimeData()) is not None:
            event.acceptProposedAction()
            self.drop.highlight = True
            self.drop.update()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self.drop.highlight = False
        self.drop.update()
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self.drop.highlight = False
        self.drop.update()
        path = self._dropped(event.mimeData())
        if path is not None and self.open_document(path):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()
