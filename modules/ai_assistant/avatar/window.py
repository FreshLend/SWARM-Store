import os
from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QVBoxLayout, QWidget

_flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
for _flag in ("--ignore-gpu-blocklist", "--enable-unsafe-swiftshader"):
    if _flag not in _flags:
        _flags = (_flags + " " + _flag).strip()
os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = _flags

class AvatarWindow(QWidget):
    closed = Signal()

    def __init__(self, url, width=520, height=720, always_on_top=True, opacity=1.0):
        flags = Qt.FramelessWindowHint | Qt.Tool
        if always_on_top:
            flags |= Qt.WindowStaysOnTopHint
        super().__init__(None, flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setWindowOpacity(opacity)
        self.resize(width, height)

        try:
            from PySide6.QtWebEngineWidgets import QWebEngineView
        except Exception as exc:
            raise RuntimeError(f"QtWebEngine is not available: {exc}")

        self.view = QWebEngineView(self)
        self.view.setAttribute(Qt.WA_TranslucentBackground, True)
        self.view.setAttribute(Qt.WA_NoSystemBackground, True)
        self.view.setStyleSheet("background: transparent;")
        self.view.setContextMenuPolicy(Qt.NoContextMenu)
        self.view.page().setBackgroundColor(QColor(0, 0, 0, 0))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.view)

        self.view.load(QUrl(url))

    def _resize_by(self, edge, dx, dy):
        geom = self.geometry()
        x, y, w, h = geom.x(), geom.y(), geom.width(), geom.height()
        min_w, min_h = 180, 220
        if "e" in edge:
            w = max(min_w, w + dx)
        if "w" in edge:
            new_w = max(min_w, w - dx)
            x += w - new_w
            w = new_w
        if "s" in edge:
            h = max(min_h, h + dy)
        if "n" in edge:
            new_h = max(min_h, h - dy)
            y += h - new_h
            h = new_h
        self.setGeometry(x, y, w, h)

    def handle_command(self, data):
        action = data.get("action")
        if action == "move":
            self.move(self.x() + int(data.get("dx", 0)),
                      self.y() + int(data.get("dy", 0)))
        elif action == "resize":
            self._resize_by(str(data.get("edge", "se")),
                            int(data.get("dx", 0)), int(data.get("dy", 0)))
        elif action == "close":
            self.close()

    def set_on_top(self, enabled):
        enabled = bool(enabled)
        current = bool(self.windowFlags() & Qt.WindowStaysOnTopHint)
        if current == enabled:
            return
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, enabled)
        if visible:
            self.show()
            self.raise_()

    def set_opacity(self, value):
        self.setWindowOpacity(max(0.15, min(1.0, float(value))))

    def closeEvent(self, event):
        self.closed.emit()
        super().closeEvent(event)