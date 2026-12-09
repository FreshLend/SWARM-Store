import importlib.util
import shutil
import tempfile
import threading
import urllib.parse
import webbrowser
import zipfile
from pathlib import Path
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame,
    QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QScrollArea, QSlider, QSpinBox, QVBoxLayout, QWidget
)
from core.base_module import BaseModule
from core.i18n import tr
from core.module_api import get_bus
from core.settings import get_settings
from core.utils import color
from .server import AvatarServer
from .window import AvatarWindow

def T(key, **kwargs):
    return tr(key, module="avatar", **kwargs)

class AvatarSignals(QObject):
    window_command = Signal(dict)
    import_finished = Signal(bool, str, str)

    def __init__(self):
        super().__init__()
        self.handler = None
        self.import_handler = None
        self.window_command.connect(self._dispatch, Qt.QueuedConnection)
        self.import_finished.connect(self._dispatch_import, Qt.QueuedConnection)

    @Slot(dict)
    def _dispatch(self, data):
        if self.handler is not None:
            self.handler(data)

    @Slot(bool, str, str)
    def _dispatch_import(self, ok, name, error):
        if self.import_handler is not None:
            self.import_handler(ok, name, error)

class AvatarModule(BaseModule):
    def __init__(self):
        self.widget = None
        self._scroll = None
        self._bus = None
        self.settings = get_settings()
        self.server = None
        self.server_error = None
        self.window = None
        self.models = {}
        self.model_name = ""
        self.transform = {"x": 0.0, "y": 0.0, "zoom": 1.0}
        self.subtitle_enabled = True
        self.subtitle_style = "default"
        self.window_width = 520
        self.window_height = 720
        self.window_opacity = 1.0
        self.always_on_top = True
        self.window_geometry = None
        self.auto_open_window = False
        self._signals = AvatarSignals()
        self._signals.handler = self._on_window_command
        self._signals.import_handler = self._on_import_finished
        self._importing = False
        self._geom_timer = QTimer()
        self._geom_timer.setSingleShot(True)
        self._geom_timer.setInterval(400)
        self._geom_timer.timeout.connect(self._save_window_geometry)
        self._transform_timer = QTimer()
        self._transform_timer.setSingleShot(True)
        self._transform_timer.setInterval(220)
        self._transform_timer.timeout.connect(self._apply_transform)
        self.model_combo = None
        self.model_hint = None
        self.open_models_btn = None
        self.reload_models_btn = None
        self.import_btn = None
        self.delete_btn = None
        self.apply_model_btn = None
        self.open_window_btn = None
        self.close_window_btn = None
        self.open_browser_btn = None
        self.copy_url_btn = None
        self.server_status = None
        self.subtitle_chk = None
        self.style_combo = None
        self.reload_subs_btn = None
        self.open_subs_btn = None
        self.preview_sub_btn = None
        self.emotion_list = None
        self.emotion_combo = None
        self.emotion_duration = None
        self.preview_emotion_btn = None
        self.x_spin = None
        self.y_spin = None
        self.zoom_spin = None
        self.width_spin = None
        self.height_spin = None
        self.opacity_slider = None
        self.on_top_chk = None
        self.status_label = None
        self._deps_warning = None
        self._group_models = None
        self._group_server = None
        self._group_window = None
        self._group_subtitles = None
        self._group_emotions = None

    def on_load(self, api):
        self._bus = api
        self._load_settings()
        self._scan_models()
        if self.model_name not in self.models and self.models:
            self.model_name = sorted(self.models.keys())[0]
            self._save_settings()
        self._update_system_prompt()
        api.event.connect(self._on_bus_event)
        api.register_service(self.name, "avatar.get_state", self._state,
                             "avatar.get_state() -> dict")
        api.register_service(self.name, "avatar.get_models",
                             lambda: sorted(self.models.keys()),
                             "avatar.get_models() -> list[str]")
        api.register_service(self.name, "avatar.switch_model", self.set_model,
                             "avatar.switch_model(name) -> bool")
        api.register_service(self.name, "avatar.emote", self.emit_emote,
                             "avatar.emote(name, duration=None)")
        self._start_server()
        
        if self.auto_open_window:
            QTimer.singleShot(1000, self._open_window)

    def _start_server(self):
        self.server_error = None
        missing = self._check_dependencies()
        if "fastapi" in missing or "uvicorn" in missing:
            self.server_error = "fastapi/uvicorn not installed"
            if self.widget:
                self._refresh_server_status()
            return
        try:
            if self.server is None:
                self.server = AvatarServer(
                    Path(__file__).resolve().parent,
                    self._state,
                    self._server_command,
                )
            if not self.server.is_running():
                self.server.start()
            if not self.server.is_running():
                self.server_error = self.server.error or "server did not start"
        except Exception as exc:
            self.server_error = str(exc)
            if self.server is not None:
                self.server.error = str(exc)
        if self.widget:
            self._refresh_server_status()

    def _load_settings(self):
        cfg = self.settings.get("avatar", default={}) or {}
        self.model_name = cfg.get("model", "")
        transform = cfg.get("transform", {}) or {}
        self.transform = {
            "x": float(transform.get("x", 0.0)),
            "y": float(transform.get("y", 0.0)),
            "zoom": float(transform.get("zoom", 1.0)),
        }
        self.subtitle_enabled = bool(cfg.get("subtitles_enabled", True))
        self.subtitle_style = cfg.get("subtitle_style", "default") or "default"
        self.window_width = int(cfg.get("window_width", 520))
        self.window_height = int(cfg.get("window_height", 720))
        self.window_opacity = float(cfg.get("window_opacity", 1.0))
        self.always_on_top = bool(cfg.get("always_on_top", True))
        self.window_geometry = cfg.get("window_geometry")
        self.auto_open_window = bool(cfg.get("auto_open_window", False))

    def _save_settings(self):
        self.settings.update("avatar", values={
            "model": self.model_name,
            "transform": self.transform,
            "subtitles_enabled": self.subtitle_enabled,
            "subtitle_style": self.subtitle_style,
            "window_width": self.window_width,
            "window_height": self.window_height,
            "window_opacity": self.window_opacity,
            "always_on_top": self.always_on_top,
            "window_geometry": self.window_geometry,
            "auto_open_window": self.auto_open_window,
        })

    def _scan_models(self):
        self.models = {}
        models_dir = Path(__file__).resolve().parent / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        for entry in sorted(models_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            files = [p for p in entry.rglob("*.model3.json")
                     if "__MACOSX" not in p.parts]
            if not files:
                continue
            model_file = sorted(files, key=lambda p: (len(p.parts), str(p).lower()))[0]
            expression_files = sorted(model_file.parent.rglob("*.exp3.json"))
            expressions = []
            seen = set()
            for path in expression_files:
                name = path.name[:-len(".exp3.json")]
                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)
                expressions.append({"name": name, "path": path})
            self.models[entry.name] = {
                "dir": entry,
                "model3": model_file,
                "expressions": expressions,
            }

    def _model_info(self):
        return self.models.get(self.model_name)

    def _model_payload(self):
        info = self._model_info()
        if not info:
            return None
        models_dir = Path(__file__).resolve().parent / "models"
        rel_model = info["model3"].relative_to(models_dir)
        url = "/models/" + "/".join(urllib.parse.quote(part) for part in rel_model.parts)
        expressions = []
        for item in info["expressions"]:
            rel = item["path"].relative_to(models_dir)
            expressions.append({
                "name": item["name"],
                "url": "/models/" + "/".join(urllib.parse.quote(part) for part in rel.parts),
            })
        return {"name": self.model_name, "url": url, "expressions": expressions}

    def _subtitle_payload(self):
        styles_dir = Path(__file__).resolve().parent / "subs"
        style = self.subtitle_style
        if not (styles_dir / style / "style.css").exists():
            style = "default"
        return {
            "enabled": self.subtitle_enabled,
            "style": style,
            "url": "/subs/" + urllib.parse.quote(style) + "/style.css",
        }

    def _state(self):
        return {
            "model": self._model_payload(),
            "transform": dict(self.transform),
            "subtitles": self._subtitle_payload(),
        }

    def _server_command(self, data):
        self._signals.window_command.emit(dict(data))

    def _on_window_command(self, data):
        if not self.window:
            return
        action = data.get("action")
        if action in ("move", "resize"):
            self._geom_timer.start()
        self.window.handle_command(data)

    def _save_window_geometry(self):
        if not self.window:
            return
        geom = self.window.geometry()
        self.window_geometry = {
            "x": geom.x(),
            "y": geom.y(),
            "w": geom.width(),
            "h": geom.height(),
        }
        self.window_width = geom.width()
        self.window_height = geom.height()
        self._save_settings()
        if self.width_spin and self.height_spin:
            self.width_spin.blockSignals(True)
            self.height_spin.blockSignals(True)
            self.width_spin.setValue(self.window_width)
            self.height_spin.setValue(self.window_height)
            self.width_spin.blockSignals(False)
            self.height_spin.blockSignals(False)

    def _on_window_closed(self):
        self._save_window_geometry()
        self.window = None
        if self.close_window_btn:
            self.close_window_btn.setEnabled(False)

    def _close_window(self):
        if self.window:
            self.window.close()

    def set_model(self, name):
        if name not in self.models:
            return False
        self.model_name = name
        self.transform = {"x": 0.0, "y": 0.0, "zoom": 1.0}
        self._save_settings()
        self._update_system_prompt()
        if self.server:
            self.server.broadcast({"type": "state", "state": self._state()})
        if self.widget:
            self._refresh_models_ui()
            self._refresh_emotions()
            if self.x_spin:
                self.x_spin.setValue(self.transform["x"])
                self.y_spin.setValue(self.transform["y"])
                self.zoom_spin.setValue(self.transform["zoom"])
        return True

    def emit_emote(self, name, duration=None):
        self._broadcast({
            "type": "emote_preview",
            "emotes": [{"name": name, "duration": duration}],
            "line_id": "service-" + str(name),
        })

    def _broadcast(self, payload):
        if self.server:
            self.server.broadcast(payload)

    def _update_system_prompt(self):
        bus = self._bus or get_bus()
        info = self._model_info()
        emotions = [item["name"] for item in info["expressions"]] if info else []
        if not emotions:
            try:
                bus.call("ai.remove_system_prompt", "avatar")
            except Exception:
                pass
            return
        prompt = T("sys_prompt", emotions=", ".join(emotions))
        try:
            bus.call("ai.add_system_prompt", "avatar", prompt)
        except Exception:
            pass

    def _on_bus_event(self, name, payload):
        session_name = payload.get("session_name", "Default")
        if name == "module.loaded":
            self._update_system_prompt()
            return
        if name == "tts.line_started":
            self._broadcast({
                "type": "speak",
                "line_id": payload.get("line_id"),
                "text": payload.get("text", ""),
                "duration": payload.get("duration", 0.0),
                "envelope": payload.get("envelope", []),
                "emotes": payload.get("emotes", []),
                "start_at": payload.get("start_at"),
                "session_name": payload.get("session_name"),
            })
        elif name == "tts.line_finished":
            self._broadcast({
                "type": "line_end",
                "line_id": payload.get("line_id"),
                "session_name": payload.get("session_name"),
            })
        elif name == "tts.stopped":
            self._broadcast({"type": "stopped"})

    def _check_dependencies(self):
        missing = []
        for module_name, package in (
            ("fastapi", "fastapi"),
            ("uvicorn", "uvicorn"),
        ):
            if importlib.util.find_spec(module_name) is None:
                missing.append(package)
        if (importlib.util.find_spec("websockets") is None
                and importlib.util.find_spec("wsproto") is None):
            missing.append("websockets")
        try:
            if importlib.util.find_spec("PySide6.QtWebEngineWidgets") is None:
                missing.append("PySide6-WebEngine")
        except Exception:
            missing.append("PySide6-WebEngine")
        return missing

    def _deps_install_command(self, missing):
        packages = ["PySide6" if item == "PySide6-WebEngine" else item
                    for item in missing]
        return "pip install " + " ".join(packages)

    def create_widget(self) -> QWidget:
        self.widget = QWidget()
        content_layout = QVBoxLayout(self.widget)
        content_layout.setContentsMargins(16, 16, 16, 16)
        content_layout.setSpacing(12)
        missing = self._check_dependencies()
        if missing:
            self._deps_warning = QGroupBox(T("missing_deps"))
            warn_layout = QVBoxLayout(self._deps_warning)
            warn_layout.addWidget(QLabel(T("missing_deps_text")))
            for item in missing:
                warn_layout.addWidget(QLabel("\u2022 " + item))
            warn_layout.addWidget(QLabel(T("install_cmd")))
            cmd = QLabel(self._deps_install_command(missing))
            cmd.setStyleSheet("background: #222; padding: 8px; font-family: Consolas;")
            cmd.setTextInteractionFlags(Qt.TextSelectableByMouse)
            warn_layout.addWidget(cmd)
            content_layout.addWidget(self._deps_warning)
        self._group_models = QGroupBox(T("model_group"))
        models_layout = QVBoxLayout(self._group_models)
        model_row = QHBoxLayout()
        self.model_combo = QComboBox()
        model_row.addWidget(self.model_combo, 1)
        self.apply_model_btn = QPushButton(T("apply_model"))
        self.apply_model_btn.clicked.connect(self._apply_model)
        model_row.addWidget(self.apply_model_btn)
        models_layout.addLayout(model_row)
        model_actions = QHBoxLayout()
        self.open_models_btn = QPushButton(T("open_models_folder"))
        self.open_models_btn.clicked.connect(self._open_models_folder)
        self.reload_models_btn = QPushButton(T("reload_models"))
        self.reload_models_btn.clicked.connect(self._reload_models)
        self.import_btn = QPushButton(T("import_zip"))
        self.import_btn.clicked.connect(self._import_zip)
        self.delete_btn = QPushButton(T("delete_model"))
        self.delete_btn.clicked.connect(self._delete_model)
        
        model_actions.addWidget(self.open_models_btn)
        model_actions.addWidget(self.reload_models_btn)
        model_actions.addWidget(self.import_btn)
        model_actions.addWidget(self.delete_btn)
        model_actions.addStretch()
        models_layout.addLayout(model_actions)
        open_row = QHBoxLayout()
        self.open_window_btn = QPushButton(T("open_window"))
        self.open_window_btn.clicked.connect(self._open_window)
        self.close_window_btn = QPushButton(T("close_window"))
        self.close_window_btn.clicked.connect(self._close_window)
        self.open_browser_btn = QPushButton(T("open_browser"))
        self.open_browser_btn.clicked.connect(self._open_browser)
        self.copy_url_btn = QPushButton(T("copy_url"))
        self.copy_url_btn.clicked.connect(self._copy_url)
        open_row.addWidget(self.open_window_btn)
        open_row.addWidget(self.close_window_btn)
        open_row.addWidget(self.open_browser_btn)
        open_row.addWidget(self.copy_url_btn)
        self.close_window_btn.setEnabled(False)
        models_layout.addLayout(open_row)
        self.auto_open_chk = QCheckBox(T("auto_open_window"))
        self.auto_open_chk.setChecked(self.auto_open_window)
        self.auto_open_chk.toggled.connect(self._on_auto_open_toggled)
        models_layout.addWidget(self.auto_open_chk)
        self.model_hint = QLabel("")
        self.model_hint.setWordWrap(True)
        self.model_hint.setStyleSheet(f"color: {color('fg_dim')}; font-size: 11px;")
        models_layout.addWidget(self.model_hint)
        content_layout.addWidget(self._group_models)
        self._group_server = QGroupBox(T("server_group"))
        server_layout = QHBoxLayout(self._group_server)
        self.server_label = QLabel(T("server"))
        server_layout.addWidget(self.server_label)
        self.server_status = QLabel("")
        self.server_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.server_status.setWordWrap(True)
        server_layout.addWidget(self.server_status, 1)
        content_layout.addWidget(self._group_server)
        self._group_window = QGroupBox(T("window_group"))
        window_form = QFormLayout(self._group_window)
        self.x_spin = self._make_spin(-5000, 5000, self.transform["x"], 10)
        self.y_spin = self._make_spin(-5000, 5000, self.transform["y"], 10)
        self.zoom_spin = self._make_spin(0.1, 5.0, self.transform["zoom"], 0.05, 2)
        self.x_label = QLabel(T("position_x"))
        self.y_label = QLabel(T("position_y"))
        self.zoom_label = QLabel(T("zoom"))
        window_form.addRow(self.x_label, self.x_spin)
        window_form.addRow(self.y_label, self.y_spin)
        window_form.addRow(self.zoom_label, self.zoom_spin)
        self.width_spin = QSpinBox()
        self.width_spin.setRange(180, 4000)
        self.width_spin.setValue(self.window_width)
        self.height_spin = QSpinBox()
        self.height_spin.setRange(220, 4000)
        self.height_spin.setValue(self.window_height)
        size_row = QHBoxLayout()
        size_row.addWidget(self.width_spin)
        size_row.addWidget(self.height_spin)
        self.size_label = QLabel(T("window_width"))
        window_form.addRow(self.size_label, size_row)
        self.opacity_slider = QSlider(Qt.Horizontal)
        self.opacity_slider.setRange(15, 100)
        self.opacity_slider.setValue(int(round(self.window_opacity * 100)))
        self.opacity_label = QLabel(T("opacity"))
        window_form.addRow(self.opacity_label, self.opacity_slider)
        self.on_top_chk = QCheckBox(T("always_on_top"))
        self.on_top_chk.setChecked(self.always_on_top)
        window_form.addRow(self.on_top_chk)
        for spin in (self.x_spin, self.y_spin, self.zoom_spin,
                     self.width_spin, self.height_spin):
            spin.valueChanged.connect(self._schedule_transform)
        self.opacity_slider.valueChanged.connect(self._schedule_transform)
        self.on_top_chk.toggled.connect(self._schedule_transform)
        hint = QLabel(T("transform_hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {color('fg_dim')}; font-size: 11px;")
        window_form.addRow(hint)
        content_layout.addWidget(self._group_window)
        self._group_subtitles = QGroupBox(T("subtitles_group"))
        subtitle_form = QFormLayout(self._group_subtitles)
        self.subtitle_chk = QCheckBox(T("enable_subtitles"))
        self.subtitle_chk.setChecked(self.subtitle_enabled)
        self.subtitle_chk.toggled.connect(self._on_subtitle_toggled)
        subtitle_form.addRow(self.subtitle_chk)
        style_row = QHBoxLayout()
        self.style_combo = QComboBox()
        self.style_combo.currentTextChanged.connect(self._on_style_changed)
        style_row.addWidget(self.style_combo, 1)
        self.reload_subs_btn = QPushButton(T("reload_subs"))
        self.reload_subs_btn.clicked.connect(self._reload_subs)
        style_row.addWidget(self.reload_subs_btn)
        self.open_subs_btn = QPushButton(T("open_subs"))
        self.open_subs_btn.clicked.connect(self._open_subs)
        style_row.addWidget(self.open_subs_btn)
        self.style_label = QLabel(T("subtitle_style"))
        subtitle_form.addRow(self.style_label, style_row)
        self.preview_sub_btn = QPushButton(T("preview_subtitle"))
        self.preview_sub_btn.clicked.connect(self._preview_subtitle)
        subtitle_form.addRow(self.preview_sub_btn)
        content_layout.addWidget(self._group_subtitles)
        self._group_emotions = QGroupBox(T("emotions_group"))
        emotion_layout = QVBoxLayout(self._group_emotions)
        self.available_label = QLabel(T("available_emotions"))
        emotion_layout.addWidget(self.available_label)
        self.emotion_list = QLabel("")
        self.emotion_list.setWordWrap(True)
        self.emotion_list.setStyleSheet(f"color: {color('fg_soft')};")
        emotion_layout.addWidget(self.emotion_list)
        emotion_row = QHBoxLayout()
        self.emotion_combo = QComboBox()
        emotion_row.addWidget(self.emotion_combo, 1)
        self.emotion_duration = self._make_spin(0.5, 60.0, 3.0, 0.5, 1)
        self.duration_label = QLabel(T("test_duration"))
        emotion_row.addWidget(self.duration_label)
        emotion_row.addWidget(self.emotion_duration)
        self.preview_emotion_btn = QPushButton(T("test_emotion"))
        self.preview_emotion_btn.clicked.connect(self._preview_emotion)
        emotion_row.addWidget(self.preview_emotion_btn)
        emotion_layout.addLayout(emotion_row)
        emotion_hint = QLabel(T("emotion_hint"))
        emotion_hint.setWordWrap(True)
        emotion_hint.setStyleSheet(f"color: {color('fg_dim')}; font-size: 11px;")
        emotion_layout.addWidget(emotion_hint)
        content_layout.addWidget(self._group_emotions)
        self.status_label = QLabel("")
        self.status_label.setStyleSheet(f"color: {color('fg_dim')}; font-size: 11px;")
        content_layout.addWidget(self.status_label)
        content_layout.addStretch()
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setWidget(self.widget)
        self._refresh_models_ui()
        self._refresh_subs()
        self._refresh_emotions()
        self._refresh_server_status()
        return self._scroll

    def _on_auto_open_toggled(self, checked):
        self.auto_open_window = checked
        self._save_settings()

    def _make_spin(self, minimum, maximum, value, step, decimals=0):
        spin = QDoubleSpinBox()
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        spin.setDecimals(decimals)
        spin.setValue(float(value))
        return spin

    def _refresh_models_ui(self):
        if not self.model_combo:
            return
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for name in sorted(self.models.keys()):
            self.model_combo.addItem(name)
        index = self.model_combo.findText(self.model_name)
        if index >= 0:
            self.model_combo.setCurrentIndex(index)
        self.model_combo.blockSignals(False)
        has_model = bool(self.models)
        if self.model_hint:
            self.model_hint.setText("" if has_model else T("no_models"))
        if self.apply_model_btn:
            self.apply_model_btn.setEnabled(has_model)
        if self.delete_btn:
            self.delete_btn.setEnabled(has_model)

    def _refresh_subs(self):
        if not self.style_combo:
            return
        styles_dir = Path(__file__).resolve().parent / "subs"
        styles = sorted(p.parent.name for p in styles_dir.glob("*/style.css"))
        if "default" not in styles:
            styles.insert(0, "default")
        self.style_combo.blockSignals(True)
        self.style_combo.clear()
        self.style_combo.addItems(styles)
        index = self.style_combo.findText(self.subtitle_style)
        if index < 0 and styles:
            index = 0
            self.subtitle_style = styles[0]
        if index >= 0:
            self.style_combo.setCurrentIndex(index)
        self.style_combo.blockSignals(False)

    def _refresh_emotions(self):
        if not self.emotion_combo:
            return
        info = self._model_info()
        emotions = [item["name"] for item in info["expressions"]] if info else []
        self.emotion_combo.clear()
        if emotions:
            self.emotion_combo.addItems(emotions)
            self.emotion_combo.setEnabled(True)
            self.preview_emotion_btn.setEnabled(True)
            self.emotion_list.setText(", ".join(emotions))
        else:
            self.emotion_combo.setEnabled(False)
            self.preview_emotion_btn.setEnabled(False)
            self.emotion_list.setText(T("no_expressions"))

    def _refresh_server_status(self):
        if not self.server_status:
            return
        if self.server and self.server.is_running():
            self.server_status.setText(T("server_running", port=self.server.port))
            self.server_status.setStyleSheet(f"color: {color('success', '#10b981')};")
            return
        missing = self._check_dependencies()
        if missing:
            self.server_status.setText(
                T("server_missing_deps", cmd=self._deps_install_command(missing)))
            self.server_status.setStyleSheet(f"color: {color('danger', '#ef4444')};")
            return
        error = self.server_error or (self.server.error if self.server else None)
        if error:
            self.server_status.setText(T("server_error", error=error))
            self.server_status.setStyleSheet(f"color: {color('danger', '#ef4444')};")
            return
        self.server_status.setText(T("server_stopped"))
        self.server_status.setStyleSheet(f"color: {color('danger', '#ef4444')};")

    def _apply_model(self):
        if not self.model_combo:
            return
        name = self.model_combo.currentText()
        if not name:
            QMessageBox.warning(self.widget, T("model_group"), T("no_model_selected"))
            return
        if self.set_model(name):
            self.status_label.setText(T("saved"))

    def _open_models_folder(self):
        models_dir = Path(__file__).resolve().parent / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(models_dir)))

    def _reload_models(self):
        self._scan_models()
        if self.model_name not in self.models and self.models:
            self.model_name = sorted(self.models.keys())[0]
            self._save_settings()
            self._update_system_prompt()
            if self.server:
                self.server.broadcast({"type": "state", "state": self._state()})
        self._refresh_models_ui()
        self._refresh_emotions()
        self.status_label.setText(T("saved"))

    def _import_zip(self):
        if self._importing:
            return
        path, _ = QFileDialog.getOpenFileName(
            self.widget, T("import_zip"), "", "Live2D Archive (*.zip)")
        if not path:
            return
        self._importing = True
        self._set_import_busy(True)
        self.status_label.setText(T("importing"))
        def worker():
            try:
                name = self._extract_zip(Path(path))
                self._signals.import_finished.emit(True, name, "")
            except Exception as exc:
                self._signals.import_finished.emit(False, "", str(exc))
        threading.Thread(target=worker, daemon=True).start()

    def _set_import_busy(self, busy):
        if self.import_btn:
            self.import_btn.setEnabled(not busy)
        if self.delete_btn:
            self.delete_btn.setEnabled(not busy)
        if self.apply_model_btn:
            self.apply_model_btn.setEnabled(not busy)
        if self.reload_models_btn:
            self.reload_models_btn.setEnabled(not busy)

    def _on_import_finished(self, ok, name, error):
        self._importing = False
        self._set_import_busy(False)
        if not ok:
            QMessageBox.warning(self.widget, T("import_zip"),
                                T("import_error", error=error))
            self.status_label.setText("")
            self._refresh_models_ui()
            return
        self._scan_models()
        self.model_name = name
        self.transform = {"x": 0.0, "y": 0.0, "zoom": 1.0}
        self._save_settings()
        self._update_system_prompt()
        self._refresh_models_ui()
        self._refresh_emotions()
        if self.x_spin:
            self.x_spin.setValue(self.transform["x"])
            self.y_spin.setValue(self.transform["y"])
            self.zoom_spin.setValue(self.transform["zoom"])
        if self.server:
            self.server.broadcast({"type": "state", "state": self._state()})
        self.status_label.setText(T("import_success", name=name))

    def _extract_zip(self, archive):
        models_dir = Path(__file__).resolve().parent / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix="swarm_avatar_"))
        try:
            with zipfile.ZipFile(archive) as zf:
                for info in zf.infolist():
                    name = info.filename.replace("\\", "/")
                    target = (temp_dir / name).resolve()
                    if (name.startswith("/") or ".." in Path(name).parts
                            or not str(target).startswith(str(temp_dir.resolve()))):
                        raise ValueError("unsafe archive path")
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
            candidates = [p for p in temp_dir.rglob("*.model3.json")
                          if "__MACOSX" not in p.parts]
            if not candidates:
                raise ValueError("no .model3.json found in archive")
            model_file = sorted(candidates,
                                key=lambda p: (len(p.parts), str(p).lower()))[0]
            source = model_file.parent
            if source == temp_dir:
                base_name = model_file.name[:-len(".model3.json")]
            else:
                base_name = source.name
            safe_name = "".join(
                ch if ch.isalnum() or ch in (" ", "-", "_") else "_"
                for ch in base_name
            ).strip() or "model"
            target_dir = models_dir / safe_name
            counter = 2
            while target_dir.exists():
                target_dir = models_dir / f"{safe_name}_{counter}"
                counter += 1
            shutil.copytree(source, target_dir)
            return target_dir.name
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _delete_model(self):
        if not self.model_combo:
            return
        name = self.model_combo.currentText()
        info = self.models.get(name)
        if not info:
            return
        reply = QMessageBox.question(
            self.widget, T("delete_title"),
            T("confirm_delete_model", name=name),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        shutil.rmtree(info["dir"], ignore_errors=True)
        self._scan_models()
        if self.model_name == name:
            self.model_name = sorted(self.models.keys())[0] if self.models else ""
        self._save_settings()
        self._update_system_prompt()
        self._refresh_models_ui()
        self._refresh_emotions()
        if self.server:
            self.server.broadcast({"type": "state", "state": self._state()})

    def _schedule_transform(self, *args):
        if self.widget and not self._importing:
            self._transform_timer.start()

    def _apply_transform(self):
        if not self.x_spin:
            return
        new_transform = {
            "x": float(self.x_spin.value()),
            "y": float(self.y_spin.value()),
            "zoom": float(self.zoom_spin.value()),
        }
        new_width = int(self.width_spin.value())
        new_height = int(self.height_spin.value())
        new_opacity = max(0.15, min(1.0, self.opacity_slider.value() / 100.0))
        new_on_top = self.on_top_chk.isChecked()
        transform_changed = new_transform != self.transform
        size_changed = (new_width != self.window_width
                        or new_height != self.window_height)
        opacity_changed = abs(new_opacity - self.window_opacity) > 1e-3
        top_changed = new_on_top != self.always_on_top
        self.transform = new_transform
        self.window_width = new_width
        self.window_height = new_height
        self.window_opacity = new_opacity
        self.always_on_top = new_on_top
        self._save_settings()
        if self.window:
            if opacity_changed:
                self.window.set_opacity(self.window_opacity)
            if top_changed:
                self.window.set_on_top(self.always_on_top)
            if size_changed:
                self.window.resize(self.window_width, self.window_height)
        if transform_changed:
            self._broadcast({"type": "transform", "transform": dict(self.transform)})
        self.status_label.setText(T("saved"))

    def _on_subtitle_toggled(self, checked):
        self.subtitle_enabled = bool(checked)
        self._save_settings()
        self._broadcast({"type": "subtitles", "subtitles": self._subtitle_payload()})

    def _on_style_changed(self, name):
        if not name:
            return
        self.subtitle_style = name
        self._save_settings()
        self._broadcast({"type": "subtitles", "subtitles": self._subtitle_payload()})

    def _reload_subs(self):
        self._refresh_subs()
        self._broadcast({"type": "subtitles", "subtitles": self._subtitle_payload()})
        self.status_label.setText(T("saved"))

    def _open_subs(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(
            str(Path(__file__).resolve().parent / "subs")))

    def _has_clients(self):
        if not self.server or not self.server.is_running():
            if self.status_label:
                self.status_label.setText(T("no_clients"))
            return False
        if self.server.client_count <= 0:
            if self.status_label:
                self.status_label.setText(T("no_clients"))
            return False
        return True

    def _preview_subtitle(self):
        if not self._has_clients():
            return
        self._broadcast({
            "type": "subtitle_preview",
            "text": T("preview_text"),
            "duration": 4.0,
        })
        if self.status_label:
            self.status_label.setText(T("sent_to_clients"))

    def _preview_emotion(self):
        if not self.emotion_combo or not self.emotion_combo.currentText():
            return
        if not self._has_clients():
            return
        self._broadcast({
            "type": "emote_preview",
            "emotes": [{
                "name": self.emotion_combo.currentText(),
                "duration": float(self.emotion_duration.value()),
            }],
            "line_id": "preview-emotion",
        })
        if self.status_label:
            self.status_label.setText(T("sent_to_clients"))

    def _server_url(self):
        if not self.server or not self.server.is_running() or not self.server.port:
            return None
        return f"http://127.0.0.1:{self.server.port}/"

    def _open_browser(self):
        url = self._server_url()
        if not url:
            self._start_server()
            url = self._server_url()
        if not url:
            missing = self._check_dependencies()
            if missing:
                QMessageBox.warning(
                    self.widget, T("server_group"),
                    T("server_missing_deps", cmd=self._deps_install_command(missing)))
            else:
                QMessageBox.warning(
                    self.widget, T("server_group"),
                    T("server_error", error=self.server_error or "server is not running"))
            return
        webbrowser.open(url)

    def _open_window(self):
        if self.window:
            self.window.show()
            self.window.raise_()
            self.window.activateWindow()
            return
        self._start_server()
        url = self._server_url()
        if not url:
            missing = self._check_dependencies()
            if missing:
                QMessageBox.warning(
                    self.widget, T("server_group"),
                    T("server_missing_deps", cmd=self._deps_install_command(missing)))
            else:
                QMessageBox.warning(
                    self.widget, T("server_group"),
                    T("window_open_error", error=self.server_error or "server is not running"))
            return
        try:
            self.window = AvatarWindow(
                url + "?window=1",
                width=self.window_width,
                height=self.window_height,
                always_on_top=self.always_on_top,
                opacity=self.window_opacity,
            )
            self.window.closed.connect(self._on_window_closed)
            if isinstance(self.window_geometry, dict):
                try:
                    self.window.setGeometry(
                        int(self.window_geometry.get("x", 0)),
                        int(self.window_geometry.get("y", 0)),
                        int(self.window_geometry.get("w", self.window_width)),
                        int(self.window_geometry.get("h", self.window_height)),
                    )
                except Exception:
                    pass
            else:
                screen = QGuiApplication.primaryScreen().availableGeometry()
                x = screen.x() + (screen.width() - self.window_width) // 2
                y = screen.y() + (screen.height() - self.window_height) // 2
                self.window.move(x, y)
            self.window.show()
            self.window.raise_()
            if self.close_window_btn:
                self.close_window_btn.setEnabled(True)
        except Exception as exc:
            self.window = None
            missing = self._check_dependencies()
            if "PySide6-WebEngine" in missing:
                QMessageBox.warning(
                    self.widget, T("window_group"),
                    T("window_missing_webengine",
                      cmd=self._deps_install_command(["PySide6-WebEngine"])))
            else:
                QMessageBox.warning(self.widget, T("window_group"),
                                    T("window_open_error", error=str(exc)))

    def _copy_url(self):
        url = self._server_url()
        if not url:
            self._start_server()
            url = self._server_url()
        if not url:
            return
        QGuiApplication.clipboard().setText(url)
        self.status_label.setText(T("url_copied"))

    def retranslate(self):
        if not self.widget:
            return
        if self._deps_warning:
            self._deps_warning.setTitle(T("missing_deps"))
        self._group_models.setTitle(T("model_group"))
        self._group_server.setTitle(T("server_group"))
        self._group_window.setTitle(T("window_group"))
        self._group_subtitles.setTitle(T("subtitles_group"))
        self._group_emotions.setTitle(T("emotions_group"))
        self.apply_model_btn.setText(T("apply_model"))
        self.open_models_btn.setText(T("open_models_folder"))
        self.reload_models_btn.setText(T("reload_models"))
        self.import_btn.setText(T("import_zip"))
        self.delete_btn.setText(T("delete_model"))
        self.open_window_btn.setText(T("open_window"))
        self.close_window_btn.setText(T("close_window"))
        self.open_browser_btn.setText(T("open_browser"))
        self.copy_url_btn.setText(T("copy_url"))
        self.auto_open_chk.setText(T("auto_open_window"))
        self.subtitle_chk.setText(T("enable_subtitles"))
        self.reload_subs_btn.setText(T("reload_subs"))
        self.open_subs_btn.setText(T("open_subs"))
        self.preview_sub_btn.setText(T("preview_subtitle"))
        self.preview_emotion_btn.setText(T("test_emotion"))
        self.on_top_chk.setText(T("always_on_top"))
        self.server_label.setText(T("server"))
        self.x_label.setText(T("position_x"))
        self.y_label.setText(T("position_y"))
        self.zoom_label.setText(T("zoom"))
        self.size_label.setText(T("window_width"))
        self.opacity_label.setText(T("opacity"))
        self.style_label.setText(T("subtitle_style"))
        self.available_label.setText(T("available_emotions"))
        self.duration_label.setText(T("test_duration"))
        self._refresh_models_ui()
        self._refresh_emotions()
        self._refresh_server_status()
        self._update_system_prompt()

    def on_unload(self, api):
        self._shutdown()

    def on_shutdown(self):
        self._shutdown()

    def _shutdown(self):
        self._geom_timer.stop()
        self._transform_timer.stop()
        if self.window:
            try:
                self.window.close()
            except Exception:
                pass
            self.window = None
        if self.server:
            try:
                self.server.stop()
            except Exception:
                pass
            self.server = None
        self.server_error = None
        try:
            (self._bus or get_bus()).call("ai.remove_system_prompt", "avatar")
        except Exception:
            pass
        try:
            self._save_settings()
        except Exception:
            pass