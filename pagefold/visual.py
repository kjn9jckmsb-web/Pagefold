"""窗口主题、矢量图标及可缩放的投放区。"""

import os
from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from .model import Tool

ACCENT = "#e04b38"
MUTED = "#667181"

PATHS = {
    "merge": "M9 3h8l4 4v10h-4 M17 3v5h4 M3 7h9l4 4v10H3Z M12 7v5h4 M6 16h6 M9 13v6",
    "split": "M9 7a3.2 3.2 0 1 1-6.4 0 3.2 3.2 0 0 1 6.4 0 M9 17a3.2 3.2 0 1 1-6.4 0 3.2 3.2 0 0 1 6.4 0 M8.4 8.7 21 20 M8.4 15.3 21 4",
    "text": "M3 5V3h18v2 M3 19v2h18v-2 M7 9V7h10v2 M12 7v10 M9 17h6",
    "stamp": "M3 21h18M3 17v-2q0-2 2-2h4v-2c0-2-1-3-1-5a4 4 0 0 1 8 0c0 2-1 3-1 5v2h4q2 0 2 2v2Z",
    "unstamp": "M4 17l-1-1q-1.5-1.5 0-3L13 3q1.5-1.5 3 0l5 5q1.5 1.5 0 3L11 21H8Z M8 8l8 8 M10 21h11",
    "render": "M4 4h16q2 0 2 2v12q0 2-2 2H4q-2 0-2-2V6q0-2 2-2Z M3 17l5-5 4 4 4-5 6 6 M10 9a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0",
    "compose": "M4 3h10l6 6v12H4Z M14 3v6h6 M7 17l3-4 2 2 2-3 3 5Z",
    "help": "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M9 9a3 3 0 1 1 5 2q-2 1-2 3 M12 17h.1",
    "folder": "M2 7V5q0-1 2-1h5l3 3h8q2 0 2 2v9q0 2-2 2H4q-2 0-2-2Z M2 10h20",
    "safe": "M12 2l8 3v6q0 7-8 11-8-4-8-11V5Z M8 11l3 3 5-5",
    "plus": "M12 4v16 M4 12h16",
    "arrow": "M3 12h17 M14 5l7 7-7 7",
    "up": "M5 15l7-7 7 7",
    "down": "M5 9l7 7 7-7",
    "chevron_right": "M9 5l7 7-7 7",
    "settings": (
        "M10 2h4l.6 2.6 2 .9 2.4-1.3 2.8 4.6-2.1 1.9v2.6l2.1 1.9-2.8 4.6-2.4-1.3"
        "-2 .9L14 22h-4l-.6-2.6-2-.9L5 19.8l-2.8-4.6 2.1-1.9v-2.6L2.2 8.8 5 4.2"
        "l2.4 1.3 2-.9Z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0"
    ),
    "remove": "M5 5l14 14 M5 19 19 5",
    "browse": "M3 6q0-2 2-2h5l2 3h7q2 0 2 2v1 M3 6v13q0 1 2 1h14l3-10H6l-3 9",
    "check": "M4 12l5 5L20 6",
}

LOGO = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" width="48" height="48">
<defs><linearGradient id="a" x2="0.6" y2="1"><stop stop-color="#ff7853"/><stop offset="1" stop-color="#e83d30"/></linearGradient></defs>
<rect width="48" height="48" rx="13" fill="url(#a)"/>
<path d="M10 11h18q3 0 3 3v19L10 36Z" fill="#fff" opacity=".54" transform="rotate(-10 20 23)"/>
<path d="M17 11h13l8 8v17q0 2-2 2H18q-2 0-2-2V13q0-2 1-2Z" fill="white"/>
<path d="M29 11v7q0 2 2 2h7" fill="#ffc1ab"/>
<path d="M21 26h11M21 31h7" stroke="#f45942" stroke-width="2.6" stroke-linecap="round"/>
</svg>
"""

FOLDER = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 220 128" width="220" height="128">
<defs>
<linearGradient id="body" x1="0" y1="0" x2="0.4" y2="1">
<stop stop-color="#ff9871"/><stop offset="1" stop-color="#fa5c3d"/></linearGradient>
<linearGradient id="paper" x2="0" y2="1"><stop stop-color="#fff"/><stop offset="1" stop-color="#fff2ed"/></linearGradient>
</defs>
<ellipse cx="110" cy="114" rx="72" ry="6" fill="#fee8df"/>
<path d="M64 82C0 79 23 30 43 48S-6 66 6 37M154 88C213 94 188 51 213 53" fill="none" stroke="#e6c3b3" stroke-width="1.5" stroke-dasharray="4 4"/>
<path d="M48 45q-1-8 7-8h34l11 10h62q8 0 8 8l-3 49q-1 9-10 9H66q-9 0-10-9Z" fill="#e84833"/>
<g transform="rotate(-12 99 61)"><rect x="65" y="20" width="67" height="76" rx="6" fill="#ffe0ce" stroke="#ffb592" stroke-width="1.4"/>
<path d="M73 32h38M73 40h28" stroke="#faab8d" stroke-width="3" stroke-linecap="round"/></g>
<g transform="rotate(8 127 54)">
<path d="M98 10h38l20 20v62H91V17q0-7 7-7Z" fill="url(#paper)" stroke="#efc9b9" stroke-width="1.5"/>
<path d="M136 10v15q0 5 5 5h15" fill="#ffd4bf"/>
<path d="M103 28h21M103 39h39M103 48h32" stroke-linecap="round" stroke="#efb29d" stroke-width="4"/>
</g>
<path d="M49 64q-2-8 6-8h40l10 8h61q9 0 7 8l-6 33q-1 9-11 9H65q-8 0-10-8Z" fill="url(#body)"/>
<path d="M55 59h38l11 8h63" stroke="#ffb28d" stroke-linecap="round" stroke-width="2" fill="none"/>
<path d="M111 80v20M101 90h20" stroke="white" stroke-width="4" stroke-linecap="round"/>
<path d="M177 13v14M170 20h14M34 94v10M29 99h10" stroke="#ffa583" stroke-width="2.7" stroke-linecap="round"/>
<circle cx="194" cy="40" r="3" fill="#ffc29f"/><circle cx="48" cy="18" r="3" fill="#ffd4be"/>
</svg>
"""


def svg(source: str, width: int, height: int, ratio: int = 2) -> QPixmap:
    pixmap = QPixmap(width * ratio, height * ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        QSvgRenderer(QByteArray(source.encode("utf-8"))).render(painter)
    pixmap.setDevicePixelRatio(float(ratio))
    return pixmap


def icon(name: str, color: str = MUTED) -> QIcon:
    source = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<path d="{PATHS[name]}" fill="none" stroke="{color}" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    return QIcon(svg(source, 22, 22))


def label(text: str, style: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(style)
    return widget


def button(text: str, style: str = "", symbol: str = "", color: str = MUTED) -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(style)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    if symbol:
        widget.setIcon(icon(symbol, color))
        widget.setIconSize(QSize(18, 18))
    return widget


class Preview(QFrame):
    """按可用空间等比显示工作进程渲染的文档页。"""

    def __init__(self) -> None:
        super().__init__()
        self.image = QPixmap()
        self.caption = "原件首页"
        self.setMinimumHeight(115)

    def display(self, thumbnail: str, caption: str = "原件首页") -> None:
        self.caption = caption
        self.setAccessibleName(caption)
        self.image = QPixmap()
        if thumbnail:
            self.image.loadFromData(
                QByteArray.fromBase64(QByteArray(thumbnail.encode("ascii"))), "PNG"
            )
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        with QPainter(self) as painter:
            painter.setRenderHints(
                QPainter.RenderHint.SmoothPixmapTransform | QPainter.RenderHint.Antialiasing
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#f3f5f8"))
            painter.drawRoundedRect(self.rect(), 10, 10)
            if self.image.isNull():
                return
            box = self.rect().adjusted(16, 15, -16, -15)
            size = self.image.size().scaled(box.size(), Qt.AspectRatioMode.KeepAspectRatio)
            box.setSize(size)
            box.moveCenter(self.rect().center())
            painter.fillRect(box.adjusted(-1, -1, 1, 2), QColor("#dce0e7"))
            painter.drawPixmap(box, self.image)
            if box.left() > self.fontMetrics().horizontalAdvance(self.caption) + 28:
                painter.setPen(QColor("#748093"))
                painter.drawText(15, 23, self.caption)


class DropArea(QFrame):
    choose = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.highlight = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        box = QVBoxLayout(self)
        box.setContentsMargins(16, 12, 16, 20)
        box.setSpacing(9)
        self.art = label("")
        self.art.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.art.setPixmap(svg(FOLDER, 198, 115))
        self.title = label("", "dropTitle")
        self.tip = label("", "muted")
        self.pick = button("", "primary", "plus", "white")
        self.pick.setMinimumWidth(170)
        self.pick.setFixedHeight(42)
        self.pick.clicked.connect(self.choose)
        box.addStretch()
        for child in (self.art, self.title, self.tip):
            box.addWidget(child, 0, Qt.AlignmentFlag.AlignCenter)
        box.addSpacing(9)
        box.addWidget(self.pick, 0, Qt.AlignmentFlag.AlignCenter)
        box.addStretch()

    def set_tool(self, tool: Tool, limits: str) -> None:
        self.title.setText("拖放图片到这里" if tool == Tool.COMPOSE else "拖放 PDF 文件到这里")
        self.tip.setText(limits)
        self.pick.setText(" 选择" + ("图片" if tool == Tool.COMPOSE else " PDF 文件"))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.art.setVisible(event.size().height() >= 265)

    def paintEvent(self, event: QPaintEvent) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(QColor(ACCENT if self.highlight else "#e4bcb3"), 1.4)
            pen.setDashPattern([5, 4])
            painter.setPen(pen)
            painter.setBrush(QColor("#ffede7" if self.highlight else "#fffbfa"))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 16, 16)


def configure(app: QApplication) -> None:
    if not QFontDatabase.families():
        fonts = Path(os.getenv("SYSTEMROOT", r"C:\Windows")) / "Fonts"
        for name in ("msyh.ttc", "msyhbd.ttc"):
            QFontDatabase.addApplicationFont(str(fonts / name))
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    app.setApplicationName("叠页 PDF")
    app.setWindowIcon(QIcon(svg(LOGO, 128, 128)))
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setStyle("Fusion")
    app.setStyleSheet("""
        QWidget { color: #202a39; font-size: 14px; }
        QWidget#root { background: #f7f8fa; }
        QFrame#rail { background: white; border-right: 1px solid #e5e8ed; }
        QLabel#brand { font-size: 21px; font-weight: 700; letter-spacing: 0.6px; }
        QLabel#section { color: #929aa8; font-size: 12px; font-weight: 600; }
        QLabel#title { font-size: 27px; font-weight: 700; }
        QLabel#dropTitle { font-size: 19px; font-weight: 600; }
        QLabel#muted { font-size: 13px; color: #707b8a; }
        QLabel#field { color: #4e5969; font-size: 13px; font-weight: 600; }
        QLabel#success { font-size: 13px; color: #117755; }
        QLabel#error { font-size: 13px; color: #bc3e2d; }
        QFrame#safe { background: #e8f5ef; border-radius: 15px; }
        QFrame#safe QLabel { color: #27775a; font-size: 12px; }
        QFrame#box { background: white; border: 1px solid #e4e7ed; border-radius: 14px; }
        QFrame#line { background: #eceef2; max-height: 1px; min-height: 1px; }
        QPushButton { background: white; border: 1px solid #dce1e7; padding: 0 14px;
            border-radius: 8px; font-weight: 500; min-height: 34px; }
        QPushButton:hover { background: #f8fafc; border-color: #aeb8c5; }
        QPushButton:pressed { background: #eff2f6; }
        QPushButton:disabled { color: #a5aeba; }
        QPushButton#nav { background: transparent; border: none; padding: 0 16px;
            min-height: 42px; text-align: left; color: #495466; border-radius: 9px; }
        QPushButton#nav:hover, QPushButton#flat:hover { background: #f4f5f8; }
        QPushButton#nav:checked { background: #fff0eb; color: #d8422f; font-weight: 600; }
        QScrollArea#railScroll, QWidget#railMenu, QWidget#railViewport {
            background: white; border: none; }
        QScrollArea#railScroll QScrollBar:vertical {
            width: 6px; margin: 0; background: white; }
        QScrollArea#railScroll QScrollBar::handle:vertical {
            min-height: 28px; background: #dce1e7; border-radius: 3px; }
        QScrollArea#railScroll QScrollBar::handle:vertical:hover { background: #adb6c2; }
        QScrollArea#railScroll QScrollBar::add-line:vertical,
        QScrollArea#railScroll QScrollBar::sub-line:vertical { height: 0; }
        QScrollArea#railScroll QScrollBar::add-page:vertical,
        QScrollArea#railScroll QScrollBar::sub-page:vertical { background: none; }
        QPushButton#railGroup { text-align: left; color: #687485; font-size: 13px;
            font-weight: 600; background: transparent; min-height: 32px;
            border: 1px solid transparent; border-radius: 8px; padding: 0 11px; }
        QPushButton#railGroup:hover { background: #f4f5f8; }
        QPushButton#railGroup[currentHidden="true"] { background: #fff0eb; color: #d8422f; }
        QLabel#railState { color: #768191; font-size: 11px; background: transparent; }
        QLabel#railNote { color: #687485; background: #f7f8fa; border-radius: 8px;
            font-size: 12px; padding: 9px 11px; }
        QWidget#railMenu QPushButton#nav { border: 1px solid transparent;
            min-height: 40px; padding: 0 15px; }
        QPushButton#railFooter { text-align: left; color: #586577; padding: 0 11px;
            font-size: 13px; background: transparent; border: 1px solid transparent; }
        QPushButton#railFooter:hover { background: #f4f5f8; }
        QWidget#railMenu QPushButton#nav:focus, QPushButton#railGroup:focus,
        QPushButton#railFooter:focus { border: 1px solid #ef806b; }
        QPushButton#flat { color: #586577; border: none; background: transparent; padding: 0 7px; font-size: 13px; }
        QPushButton#primary { color: white; background: #ed503b; border: none;
            padding: 0 21px; font-weight: 600; border-radius: 9px; min-height: 40px; }
        QPushButton#primary:hover { background: #dc402d; }
        QPushButton#primary:pressed { background: #cb3622; }
        QPushButton#primary:disabled { color: white; background: #e9a092; }
        QPushButton:focus { border: 1px solid #ef806b; }
        QLineEdit { min-height: 34px; background: #fff;
            border: 1px solid #dce1e7; border-radius: 7px; padding: 0 9px; font-size: 13px; }
        QLineEdit:focus { border: 1px solid #ed715f; }
        QSpinBox, QComboBox { min-height: 34px; font-size: 13px; }
        QListWidget { background: #fff; border: none; outline: none; }
        QListWidget::item { border-bottom: 1px solid #eff1f4; }
        QListWidget::item:selected { background: #fff4ef; border-radius: 8px; }
        QListWidget::item:hover:!selected { background: #f8f9fb; }
        QProgressBar { border: none; background: #e6e8ec; border-radius: 3px; }
        QProgressBar::chunk { background: #ed503b; border-radius: 3px; }
    """)
