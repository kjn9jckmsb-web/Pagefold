"""叠页 PDF 入口，同时用于源码启动和 Windows 打包。"""

import sys


def main() -> int:
    if sys.argv[1:] == ["--worker"]:
        from pagefold.worker import main as work

        return work()

    from PySide6.QtWidgets import QApplication, QMessageBox

    from pagefold.model import Limits, UserError
    from pagefold.ui import Window
    from pagefold.visual import configure

    app = QApplication(sys.argv[:1])
    configure(app)
    try:
        window = Window(Limits.from_env())
    except UserError as exc:
        QMessageBox.critical(None, "配置无效", str(exc))
        return 2
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
