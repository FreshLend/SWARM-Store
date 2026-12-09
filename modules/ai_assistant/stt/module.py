import importlib.util
import io
import threading
import time
import wave
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QLabel, QLineEdit, QComboBox,
    QPushButton, QGroupBox, QFormLayout, QMessageBox, QPlainTextEdit,
    QCheckBox
)
from PySide6.QtCore import Qt, QThread, Signal, QTimer
from core.base_module import BaseModule
from core.module_api import get_bus
from core.i18n import tr
from core.settings import get_settings

def T(key, **kwargs):
    return tr(key, module="stt", **kwargs)

GIGAAM_PRESETS = {
    "GigaAM v3 Fast (CTC, int8)": "gigaam-v3-e2e-ctc",
    "GigaAM v3 Accurate (RNNT, int8)": "gigaam-v3-e2e-rnnt",
    "GigaAM v4 Fast (CTC, int8)": "gigaam-v4-e2e-ctc",
    "GigaAM v4 Accurate (RNNT, int8)": "gigaam-v4-e2e-rnnt",
}

ENGINE_DEPS = {
    "faster_whisper": ["faster_whisper"],
    "onnx_asr": ["onnx_asr"],
    "openai": ["requests"],
}

ENGINE_INSTALL = {
    "faster_whisper": "pip install faster-whisper",
    "onnx_asr": "pip install onnx-asr[cpu,hub]",
    "openai": "pip install requests",
}

class STTWorker(QThread):
    status_update = Signal(str)
    text_recognized = Signal(str)
    worker_crashed = Signal(str)

    def __init__(self, engine, config, target_session="Default"):
        super().__init__()
        self.engine = engine
        self.config = config
        self.target_session = target_session
        self.running = True
        self.audio_buffer = []
        self.buffer_lock = threading.Lock()

    def _emit_text(self, text):
        text = text.strip()
        if len(text) < 2:
            return
        self.text_recognized.emit(text)
        text_lower = text.lower()
        wake_words = [w.strip().lower() for w in self.config.get("wake_words", "").split(",") if w.strip()]
        if wake_words and any(word in text_lower for word in wake_words):
            get_bus().emit_event(
                "chat.inject_message",
                text=text,
                session_name=self.target_session,
            )

    def _audio_callback(self, indata, frames, time_info, status):
        if status:
            print(f"[STT] Audio status: {status}")
        with self.buffer_lock:
            self.audio_buffer.append(indata.copy())

    def _capture_loop(self, process_chunk):
        import sounddevice as sd
        import numpy as np

        with sd.InputStream(samplerate=16000, channels=1,
                            callback=self._audio_callback, blocksize=4000):
            active_buffer = []
            silence_frames = 0
            is_speaking = False
            
            SILENCE_THRESHOLD = 0.015
            SILENCE_LIMIT = 4

            while self.running:
                time.sleep(0.05)
                
                with self.buffer_lock:
                    if not self.audio_buffer:
                        continue
                    chunks = self.audio_buffer
                    self.audio_buffer = []
                
                for chunk in chunks:
                    rms = float(np.sqrt(np.mean(chunk**2)))
                    
                    if rms > SILENCE_THRESHOLD:
                        is_speaking = True
                        silence_frames = 0
                        active_buffer.append(chunk)
                    elif is_speaking:
                        silence_frames += 1
                        active_buffer.append(chunk)
                        
                        if silence_frames >= SILENCE_LIMIT:
                            is_speaking = False
                            silence_frames = 0
                            if active_buffer:
                                audio_data = np.concatenate(active_buffer, axis=0)
                                active_buffer = []
                                process_chunk(audio_data)
                    else:
                        pass

    def run(self):
        try:
            if self.engine == "faster_whisper":
                self._run_faster_whisper()
            elif self.engine == "onnx_asr":
                self._run_onnx_asr()
            elif self.engine == "openai":
                self._run_openai()
        except Exception as e:
            self.status_update.emit(f"{T('err_prefix')} {e}")
            self.worker_crashed.emit(str(e))
        finally:
            self.status_update.emit(T("status_off"))

    def _run_faster_whisper(self):
        self.status_update.emit(T("status_loading"))
        from faster_whisper import WhisperModel
        model = WhisperModel(
            self.config.get("model_size", "base"),
            device=self.config.get("device", "cpu"),
            compute_type="int8",
            cpu_threads=4,
        )
        if not self.running:
            return
        self.status_update.emit(T("status_on"))

        def process(audio_data):
            audio_data = audio_data.flatten()
            if len(audio_data) < 8000:
                return
            lang_code = None if self.config.get("language") == "auto" else self.config.get("language")
            segments, info = model.transcribe(
                audio_data,
                beam_size=1,
                vad_filter=True,
                vad_parameters=dict(min_silence_duration_ms=500),
                condition_on_previous_text=False,
                temperature=0.0,
                language=lang_code,
            )
            text = "".join([segment.text for segment in segments]).strip()
            if text:
                self._emit_text(text)

        self._capture_loop(process)

    def _run_onnx_asr(self):
        self.status_update.emit(T("status_loading"))
        import onnx_asr
        
        model_name = self.config.get("gigaam_model", "gigaam-v3-e2e-ctc")
        model = onnx_asr.load_model(model_name, quantization="int8")
        
        if self.config.get("use_vad", True):
            try:
                vad = onnx_asr.load_vad("silero")
                model = model.with_vad(vad)
            except Exception:
                pass
        if not self.running:
            return
        self.status_update.emit(T("status_on"))

        def process(audio_data):
            audio_data = audio_data.flatten()
            if len(audio_data) < 8000:
                return
            result = model.recognize(audio_data)
            if isinstance(result, str):
                if result.strip():
                    self._emit_text(result)
            else:
                for segment in result:
                    if segment.text.strip():
                        self._emit_text(segment.text)

        self._capture_loop(process)

    def _run_openai(self):
        import requests
        import numpy as np
        self.status_update.emit(T("status_on"))
        base_url = self.config.get("base_url", "https://api.openai.com/v1").rstrip("/")
        api_key = self.config.get("api_key", "")
        model_name = self.config.get("openai_model", "whisper-1")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        url = f"{base_url}/audio/transcriptions"

        def process(audio_data):
            audio_data = audio_data.flatten()
            if len(audio_data) < 8000:
                return
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes((np.clip(audio_data, -1, 1) * 32767).astype(np.int16).tobytes())
            buf.seek(0)
            files = {"file": ("audio.wav", buf, "audio/wav")}
            data = {"model": model_name, "response_format": "text"}
            try:
                resp = requests.post(url, headers=headers, files=data, timeout=30)
                resp.raise_for_status()
                text = resp.text.strip()
                if text:
                    self._emit_text(text)
            except Exception as e:
                print(f"[STT] OpenAI STT error: {e}")

        self._capture_loop(process)

    def stop(self):
        self.running = False


class STTModule(BaseModule):
    def __init__(self):
        self.widget = None
        self.engine_box = None
        self.wake_input = None
        self.model_box = None
        self.device_box = None
        self.lang_box = None
        self.session_box = None
        self.gigaam_box = None
        self.vad_chk = None
        self.openai_model_input = None
        self.openai_base_input = None
        self.openai_key_input = None
        self.btn_toggle = None
        self.lbl_status = None
        self.log_area = None
        self._fw_container = None
        self._onnx_container = None
        self._openai_container = None
        self._fw_layout = None
        self._onnx_layout = None
        self._openai_layout = None
        self.worker = None
        self._pending_logs = []
        
        self.settings = get_settings()
        self._load_settings()

    def _load_settings(self):
        cfg = self.settings.get("stt", default={}) or {}
        self.wake_words = cfg.get("wake_words", "Aura, Аура")
        self.model_size = cfg.get("model_size", "base")
        self.device = cfg.get("device", "cpu")
        self.language = cfg.get("language", "ru")
        self.engine = cfg.get("engine", "faster_whisper")
        self.gigaam_model = cfg.get("gigaam_model", "gigaam-v3-e2e-ctc")
        self.use_vad = bool(cfg.get("use_vad", True))
        self.openai_model = cfg.get("openai_model", "whisper-1")
        self.openai_base = cfg.get("openai_base", "https://api.openai.com/v1")
        self.openai_key = cfg.get("openai_key", "")
        self.target_session = cfg.get("target_session", "Default")
        self.is_listening = bool(cfg.get("is_listening", False))

    def _save_settings(self):
        self.settings.update("stt", values={
            "wake_words": self.wake_words,
            "model_size": self.model_size,
            "device": self.device,
            "language": self.language,
            "engine": self.engine,
            "gigaam_model": self.gigaam_model,
            "use_vad": self.use_vad,
            "openai_model": self.openai_model,
            "openai_base": self.openai_base,
            "openai_key": self.openai_key,
            "target_session": self.target_session,
            "is_listening": self.is_listening,
        })

    def on_load(self, api):
        api.event.connect(self._on_bus_event)
        if self.is_listening:
            QTimer.singleShot(2000, self._start_worker)

    def _on_bus_event(self, name, payload):
        if name == "chat.sessions_changed":
            if self.session_box:
                current_text = self.session_box.currentText()
                self._refresh_sessions()
                idx = self.session_box.findText(current_text)
                if idx >= 0:
                    self.session_box.setCurrentIndex(idx)

    def _check_dependencies(self):
        missing = []
        if importlib.util.find_spec("sounddevice") is None:
            missing.append("sounddevice")
        if importlib.util.find_spec("numpy") is None:
            missing.append("numpy")
        return missing

    def _missing_engine_deps(self, engine):
        return [p for p in ENGINE_DEPS.get(engine, [])
                if importlib.util.find_spec(p) is None]

    def _engine_install_cmd(self, engine):
        return ENGINE_INSTALL.get(engine, "")

    def _refresh_sessions(self):
        if not self.session_box:
            return
        self.session_box.clear()
        try:
            sessions = get_bus().call("chat.get_sessions")
            if sessions:
                self.session_box.addItems(sessions)
                idx = self.session_box.findText(self.target_session)
                if idx >= 0:
                    self.session_box.setCurrentIndex(idx)
                return
        except Exception:
            pass
        self.session_box.addItem("Default")

    def create_widget(self) -> QWidget:
        self.widget = QWidget()
        layout = QVBoxLayout(self.widget)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        missing = self._check_dependencies()
        if missing:
            box = QGroupBox(T("missing_deps"))
            bl = QVBoxLayout(box)
            bl.addWidget(QLabel(T("missing_deps_text")))
            for m in missing:
                bl.addWidget(QLabel(f"• {m}"))
            bl.addWidget(QLabel(T("install_cmd")))
            cmd_label = QLabel(f"pip install {' '.join(missing)}")
            cmd_label.setStyleSheet("background: #333; padding: 8px; font-family: Consolas;")
            cmd_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            bl.addWidget(cmd_label)
            layout.addWidget(box)
            layout.addStretch()
            return self.widget

        group = QGroupBox(T("settings"))
        self.form_layout = QFormLayout(group)

        self.engine_box = QComboBox()
        self.engine_box.addItems([
            T("engine_faster_whisper"),
            T("engine_onnx_asr"),
            T("engine_openai"),
        ])
        
        idx = 0
        if self.engine == "onnx_asr":
            idx = 1
        elif self.engine == "openai":
            idx = 2
        self.engine_box.setCurrentIndex(idx)
        
        self.engine_box.currentIndexChanged.connect(self._on_engine_changed)
        self.form_layout.addRow(T("engine"), self.engine_box)

        self.wake_input = QLineEdit(self.wake_words)
        self.form_layout.addRow(T("wake_words"), self.wake_input)

        self.model_box = QComboBox()
        self.model_box.addItems(["tiny", "base", "small", "medium", "large-v3"])
        self.model_box.setCurrentText(self.model_size)

        self.lang_box = QComboBox()
        self.lang_box.addItems(["auto", "ru", "en"])
        self.lang_box.setCurrentText(self.language)

        self.device_box = QComboBox()
        self.device_box.addItems(["cpu", "cuda"])
        self.device_box.setCurrentText(self.device)

        self._fw_container = QWidget()
        self._fw_layout = QFormLayout(self._fw_container)
        self._fw_layout.setContentsMargins(0, 0, 0, 0)
        self._fw_layout.addRow(T("model_size"), self.model_box)
        self._fw_layout.addRow(T("language"), self.lang_box)
        self._fw_layout.addRow(T("device"), self.device_box)
        self.form_layout.addRow(self._fw_container)

        self.gigaam_box = QComboBox()
        self.gigaam_box.addItems(list(GIGAAM_PRESETS.keys()))
        self.gigaam_box.setCurrentText(next(
            (k for k, v in GIGAAM_PRESETS.items() if v == self.gigaam_model),
            list(GIGAAM_PRESETS.keys())[0],
        ))

        self.vad_chk = QCheckBox(T("vad_silero"))
        self.vad_chk.setChecked(self.use_vad)

        self._onnx_container = QWidget()
        self._onnx_layout = QFormLayout(self._onnx_container)
        self._onnx_layout.setContentsMargins(0, 0, 0, 0)
        self._onnx_layout.addRow(T("gigaam_model"), self.gigaam_box)
        self._onnx_layout.addRow(self.vad_chk)
        self.form_layout.addRow(self._onnx_container)

        self.openai_model_input = QLineEdit(self.openai_model)
        self.openai_base_input = QLineEdit(self.openai_base)
        self.openai_key_input = QLineEdit(self.openai_key)
        self.openai_key_input.setEchoMode(QLineEdit.Password)

        self._openai_container = QWidget()
        self._openai_layout = QFormLayout(self._openai_container)
        self._openai_layout.setContentsMargins(0, 0, 0, 0)
        self._openai_layout.addRow(T("openai_model"), self.openai_model_input)
        self._openai_layout.addRow(T("openai_base"), self.openai_base_input)
        self._openai_layout.addRow(T("openai_key"), self.openai_key_input)
        self.form_layout.addRow(self._openai_container)

        self.session_box = QComboBox()
        self._refresh_sessions()
        self.form_layout.addRow(T("target_session"), self.session_box)

        layout.addWidget(group)

        self.btn_toggle = QPushButton()
        self.btn_toggle.clicked.connect(self._toggle_listening)
        layout.addWidget(self.btn_toggle)

        self.lbl_status = QLabel(T("status_off"))
        self.lbl_status.setStyleSheet("font-weight: bold; color: #ff4d6d;")
        layout.addWidget(self.lbl_status)

        self.lbl_log = QLabel(T("log"))
        layout.addWidget(self.lbl_log)
        self.log_area = QPlainTextEdit()
        self.log_area.setReadOnly(True)
        layout.addWidget(self.log_area)

        if self._pending_logs:
            for msg in self._pending_logs:
                self.log_area.appendPlainText(msg)
            self._pending_logs.clear()

        self._on_engine_changed(self.engine_box.currentIndex())
        self._update_ui_state()
        return self.widget

    def _log(self, msg):
        if hasattr(self, "log_area") and self.log_area:
            self.log_area.appendPlainText(msg)
        else:
            self._pending_logs.append(msg)

    def _engine_key(self, index):
        return "faster_whisper" if index == 0 else "onnx_asr" if index == 1 else "openai"

    def _on_engine_changed(self, index):
        if not self.widget:
            return
        self._fw_container.setVisible(index == 0)
        self._onnx_container.setVisible(index == 1)
        self._openai_container.setVisible(index == 2)
        
        self.engine = self._engine_key(index)
        self._save_settings()
        
        missing = self._missing_engine_deps(self.engine)
        if missing:
            name = self.engine_box.itemText(index)
            self._log(
                f"[{time.strftime('%H:%M:%S')}] "
                f"{T('engine_missing_deps', engine=name, packages=', '.join(missing))}"
            )
            self._log(self._engine_install_cmd(self.engine))

    def _set_controls_enabled(self, enabled):
        if not self.widget:
            return
        self.engine_box.setEnabled(enabled)
        self.wake_input.setEnabled(enabled)
        self.session_box.setEnabled(enabled)
        self._fw_container.setEnabled(enabled)
        self._onnx_container.setEnabled(enabled)
        self._openai_container.setEnabled(enabled)

    def _update_ui_state(self):
        if not self.widget:
            return
        if self.is_listening:
            self.btn_toggle.setText(T("stop_listening"))
            self.btn_toggle.setStyleSheet("background-color: #ef4444; color: white;")
            self.lbl_status.setStyleSheet("font-weight: bold; color: #10b981;")
            self._set_controls_enabled(False)
        else:
            self.btn_toggle.setText(T("start_listening"))
            self.btn_toggle.setStyleSheet("")
            self.lbl_status.setStyleSheet("font-weight: bold; color: #ff4d6d;")
            self.lbl_status.setText(T("status_off"))
            self._set_controls_enabled(True)

    def retranslate(self):
        if not self.widget:
            return
        self.engine_box.setItemText(0, T("engine_faster_whisper"))
        self.engine_box.setItemText(1, T("engine_onnx_asr"))
        self.engine_box.setItemText(2, T("engine_openai"))
        self.form_layout.labelForField(self.engine_box).setText(T("engine"))
        self.form_layout.labelForField(self.wake_input).setText(T("wake_words"))
        self.form_layout.labelForField(self.session_box).setText(T("target_session"))
        self._fw_layout.labelForField(self.model_box).setText(T("model_size"))
        self._fw_layout.labelForField(self.lang_box).setText(T("language"))
        self._fw_layout.labelForField(self.device_box).setText(T("device"))
        self._onnx_layout.labelForField(self.gigaam_box).setText(T("gigaam_model"))
        self.vad_chk.setText(T("vad_silero"))
        self._openai_layout.labelForField(self.openai_model_input).setText(T("openai_model"))
        self._openai_layout.labelForField(self.openai_base_input).setText(T("openai_base"))
        self._openai_layout.labelForField(self.openai_key_input).setText(T("openai_key"))
        self.lbl_log.setText(T("log"))
        self._update_ui_state()

    def _reset_ui(self, error=""):
        self.is_listening = False
        self._save_settings()
        self._update_ui_state()
        self.worker = None
        if error:
            self._log(f"[{time.strftime('%H:%M:%S')}] {T('err_prefix')} {error}")

    def _start_worker(self):
        missing = self._missing_engine_deps(self.engine)
        if missing:
            cmd = self._engine_install_cmd(self.engine)
            self._log(
                f"[{time.strftime('%H:%M:%S')}] "
                f"{T('engine_missing_deps', engine=self.engine, packages=', '.join(missing))}"
            )
            self._log(cmd)
            self.is_listening = False
            self._save_settings()
            self._update_ui_state()
            return

        config = {
            "wake_words": self.wake_words,
            "model_size": self.model_size,
            "device": self.device,
            "language": self.language,
            "gigaam_model": self.gigaam_model,
            "use_vad": self.use_vad,
            "openai_model": self.openai_model,
            "base_url": self.openai_base,
            "api_key": self.openai_key,
        }
        
        self.worker = STTWorker(self.engine, config, self.target_session)
        self.worker.status_update.connect(self._on_status)
        self.worker.text_recognized.connect(self._on_text)
        self.worker.worker_crashed.connect(self._reset_ui)
        self.worker.start()
        self.is_listening = True
        self._save_settings()
        self._update_ui_state()

    def _stop_worker(self):
        if self.worker:
            self.worker.stop()
            self.worker.wait(3000)
            self.worker = None
        self.is_listening = False
        self._save_settings()
        self._update_ui_state()

    def _toggle_listening(self):
        if not self.is_listening:
            self.wake_words = self.wake_input.text().strip()
            self.model_size = self.model_box.currentText()
            self.device = self.device_box.currentText()
            self.language = self.lang_box.currentText()
            self.gigaam_model = GIGAAM_PRESETS.get(self.gigaam_box.currentText(), "gigaam-v3-e2e-ctc")
            self.use_vad = self.vad_chk.isChecked()
            self.openai_model = self.openai_model_input.text().strip() or "whisper-1"
            self.openai_base = self.openai_base_input.text().strip() or "https://api.openai.com/v1"
            self.openai_key = self.openai_key_input.text().strip()
            self.target_session = self.session_box.currentText() if self.session_box else "Default"
            
            if not self.wake_words:
                QMessageBox.warning(self.widget, T("warn_title"), T("warn_no_wake_words"))
                return
                
            self._start_worker()
        else:
            self._stop_worker()

    def _on_status(self, msg):
        if self.lbl_status:
            self.lbl_status.setText(msg)
        if msg.startswith(T("err_prefix")):
            self._log(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def _on_text(self, text):
        self._log(f"[{time.strftime('%H:%M:%S')}] Recognized: {text}")

    def on_shutdown(self):
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait(3000)