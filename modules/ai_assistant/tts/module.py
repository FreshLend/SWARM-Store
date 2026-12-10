import array
import importlib.util
import math
import os
import re
import queue
import time
import wave
import multiprocessing
import threading
from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox, QLineEdit,
    QGroupBox, QFormLayout, QCheckBox, QPlainTextEdit, QPushButton, QFileDialog,
    QMessageBox, QListWidget
)
from core.base_module import BaseModule
from core.module_api import get_bus
from core.i18n import tr
from core.settings import get_settings

_TAG_RE = re.compile(r"<\|.*?\|>", re.S)

class TTSQtSignals(QObject):
    refresh_queue = Signal()

    def __init__(self):
        super().__init__()
        self.handler = None
        self.refresh_queue.connect(self._dispatch, Qt.QueuedConnection)

    @Slot()
    def _dispatch(self):
        if self.handler is not None:
            self.handler()

class EditableComboBox(QComboBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.lineEdit().setReadOnly(True)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.showPopup()
            event.accept()
        else:
            super().mousePressEvent(event)

    def keyPressEvent(self, event):
        self.lineEdit().setReadOnly(False)
        super().keyPressEvent(event)

    def hidePopup(self):
        self.lineEdit().setReadOnly(True)
        super().hidePopup()

def T(key, **kwargs):
    return tr(key, module="tts", **kwargs)

def _tts_process_main(config, text_queue, log_queue, control_queue, event_queue):
    import tempfile

    def log(message):
        try:
            log_queue.put(message)
        except Exception:
            pass

    def emit(message):
        try:
            event_queue.put(message)
        except Exception:
            pass

    def drain(queue_ref):
        while True:
            try:
                queue_ref.get_nowait()
            except queue.Empty:
                break
            except Exception:
                break

    def envelope_from_wav(path):
        with wave.open(path, "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            count = wf.getnframes()
            raw = wf.readframes(count)
        if not raw or rate <= 0:
            return 0.0, []
        duration = count / float(rate)
        if width == 1:
            values = array.array("B", raw)
            center = 128.0
            scale = 128.0
        elif width == 2:
            values = array.array("h", raw)
            center = 0.0
            scale = 32768.0
        elif width == 4:
            values = array.array("i", raw)
            center = 0.0
            scale = 2147483648.0
        else:
            return duration, []
        if channels > 1:
            mixed = []
            limit = len(values) - channels + 1
            for index in range(0, limit, channels):
                mixed.append(sum(values[index:index + channels]) / channels)
            values = mixed
        frame_size = max(1, int(rate / 30))
        samples = []
        peak = 0.0
        for start in range(0, len(values), frame_size):
            chunk = values[start:start + frame_size]
            if not chunk:
                continue
            total = 0.0
            for value in chunk:
                sample = (value - center) / scale
                total += sample * sample
            rms = math.sqrt(total / len(chunk))
            samples.append(rms)
            if rms > peak:
                peak = rms
        if peak > 0:
            samples = [min(1.0, (value / peak) ** 0.65) for value in samples]
        return duration, samples

    def synthetic_envelope(text, duration):
        frames = max(1, int(duration * 30))
        seed = sum(ord(ch) for ch in text) % 997
        samples = []
        for index in range(frames):
            current = index / 30.0
            first = 0.5 + 0.5 * math.sin(current * 11 + seed * 0.13)
            second = 0.5 + 0.5 * math.sin(current * 23 + seed * 0.7)
            samples.append(max(0.0, min(1.0, 0.08 + 0.62 * first * second)))
        return samples

    try:
        import pygame
        if not pygame.mixer.get_init():
            pygame.mixer.init()
    except Exception as e:
        log(f"Audio init failed: {e}")
        emit({"type": "failed_startup", "error": f"Audio init failed: {e}"})
        return

    engine = config.get("engine")
    model_instance = None
    supertonic_style = None

    log("Initializing TTS engine...")

    if engine == "chatterbox":
        try:
            import torch
            import torchaudio as ta
            import chatterbox.models.tokenizers.tokenizer as cb_tokenizer
            if cb_tokenizer._russian_stresser is None:
                try:
                    from ruaccent import RUAccent
                    class RUAccentWrapper:
                        def __init__(self):
                            self.accent = RUAccent()
                            self.accent.load(omograph_model_size='turbo', use_dictionary=True)
                        def process(self, text):
                            return self.accent.process_all(text)
                        def stress_text(self, text):
                            return self.accent.process_all(text)
                    cb_tokenizer._russian_stresser = RUAccentWrapper()
                except Exception:
                    pass
            from chatterbox.mtl_tts import ChatterboxMultilingualTTS
            device = config.get("device", "auto")
            if device == "auto":
                device = "cuda" if torch.cuda.is_available() else "cpu"
            model_instance = ChatterboxMultilingualTTS.from_pretrained(device=device)
            log("Chatterbox loaded. Warming up...")
            try:
                model_instance.generate("Warmup", language_id="en", repetition_penalty=1.2, temperature=0.7)
            except Exception:
                pass
        except Exception as e:
            log(f"Failed to load Chatterbox: {e}")
            emit({"type": "failed_startup", "error": str(e)})
            return
    elif engine == "supertonic":
        try:
            from supertonic import TTS
            model_instance = TTS(auto_download=True)
            voice_name = config.get("supertonic_voice", "F1")
            if voice_name not in ["M1", "M2", "M3", "M4", "M5", "F1", "F2", "F3", "F4", "F5"]:
                voice_name = "F1"
            supertonic_style = model_instance.get_voice_style(voice_name=voice_name)
            log(f"Supertonic 3 loaded successfully (voice: {voice_name}). Warming up...")
            try:
                model_instance.synthesize(text="Warmup", voice_style=supertonic_style, lang="en")
            except Exception:
                pass
        except Exception as e:
            log(f"Failed to load Supertonic 3: {e}")
            emit({"type": "failed_startup", "error": str(e)})
            return
    else:
        log("OpenAI Compatible engine ready.")

    emit({"type": "ready"})

    audio_queue = queue.Queue()
    stop_event = threading.Event()
    shutdown_event = threading.Event()

    def gen_worker():
        while not shutdown_event.is_set():
            try:
                item = text_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            except Exception:
                break

            if stop_event.is_set():
                continue

            line_id = item.get("id")
            text = item.get("text", "")
            if not text:
                continue

            tmp_path = None
            try:
                suffix = ".mp3" if engine == "openai" else ".wav"
                tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
                tmp_path = tmp.name
                tmp.close()

                if engine == "openai":
                    import requests
                    headers = {
                        "Authorization": f"Bearer {config.get('api_key')}",
                        "Content-Type": "application/json"
                    }
                    payload = {
                        "model": config.get("model"),
                        "input": text,
                        "voice": config.get("voice"),
                        "response_format": "mp3"
                    }
                    url = f"{config.get('base_url', 'https://api.openai.com/v1').rstrip('/')}/audio/speech"
                    resp = requests.post(url, headers=headers, json=payload, timeout=30)
                    resp.raise_for_status()
                    with open(tmp_path, "wb") as f:
                        f.write(resp.content)
                elif engine == "supertonic":
                    try:
                        import numpy as np
                        lang_id = "ru" if any('\u0400' <= c <= '\u04FF' for c in text) else "en"
                        wav, _ = model_instance.synthesize(
                            text=text,
                            voice_style=supertonic_style,
                            lang=lang_id
                        )
                        if hasattr(model_instance, "save_audio"):
                            model_instance.save_audio(wav, tmp_path)
                        else:
                            sr = getattr(model_instance, "sample_rate", 24000)
                            wav_arr = np.asarray(wav, dtype=np.float32).flatten()
                            wav_int16 = np.int16(np.clip(wav_arr, -1.0, 1.0) * 32767)
                            with wave.open(tmp_path, "wb") as wf:
                                wf.setnchannels(1)
                                wf.setsampwidth(2)
                                wf.setframerate(sr)
                                wf.writeframes(wav_int16.tobytes())
                    except Exception as e:
                        log(f"Supertonic generation error: {e}")
                        raise e
                else:
                    import torchaudio as ta
                    lang_id = "en"
                    if any('\u0400' <= c <= '\u04FF' for c in text):
                        lang_id = "ru"
                    kwargs = {
                        "language_id": lang_id,
                        "repetition_penalty": 1.2,
                        "temperature": 0.7
                    }
                    tmp_wav_path = None
                    ref_audio = config.get("ref_audio")
                    if ref_audio and os.path.exists(ref_audio):
                        if not ref_audio.lower().endswith(".wav"):
                            try:
                                wav_data, sr = ta.load(ref_audio)
                                tmp_wav = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
                                tmp_wav_path = tmp_wav.name
                                tmp_wav.close()
                                ta.save(tmp_wav_path, wav_data, sr)
                                kwargs["audio_prompt_path"] = tmp_wav_path
                            except Exception:
                                pass
                        else:
                            kwargs["audio_prompt_path"] = ref_audio
                    try:
                        wav = model_instance.generate(text, **kwargs)
                        ta.save(tmp_path, wav, model_instance.sr)
                    finally:
                        if tmp_wav_path and os.path.exists(tmp_wav_path):
                            try:
                                os.remove(tmp_wav_path)
                            except Exception:
                                pass

                if stop_event.is_set():
                    if tmp_path and os.path.exists(tmp_path):
                        os.remove(tmp_path)
                    continue

                audio_queue.put({"id": line_id, "path": tmp_path, "text": text})
            except Exception as e:
                log(f"TTS generation error: {e}")
                emit({"type": "failed", "id": line_id, "error": str(e)})
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass

    def play_worker():
        while not shutdown_event.is_set():
            try:
                item = audio_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            except Exception:
                break

            if stop_event.is_set():
                try:
                    os.remove(item["path"])
                except Exception:
                    pass
                continue

            line_id = item["id"]
            text = item["text"]
            path = item["path"]

            try:
                sound = pygame.mixer.Sound(path)
                duration = float(sound.get_length() or 0.0)
                envelope = []
                try:
                    wav_duration, envelope = envelope_from_wav(path)
                    if wav_duration > 0:
                        duration = wav_duration
                except Exception:
                    envelope = []
                if duration <= 0:
                    duration = max(0.6, len(text) / 14.0)
                if not envelope:
                    envelope = synthetic_envelope(text, duration)

                start_at = time.time()
                channel = sound.play()
                emit({
                    "type": "started",
                    "id": line_id,
                    "duration": duration,
                    "envelope": envelope,
                    "start_at": start_at,
                })

                while channel.get_busy():
                    if stop_event.is_set():
                        channel.stop()
                        break
                    pygame.time.wait(40)

                if not stop_event.is_set():
                    emit({"type": "finished", "id": line_id})
            except Exception as e:
                log(f"TTS playback error: {e}")
                emit({"type": "failed", "id": line_id, "error": str(e)})
            finally:
                try:
                    os.remove(path)
                except Exception:
                    pass

    t_gen = threading.Thread(target=gen_worker, daemon=True)
    t_play = threading.Thread(target=play_worker, daemon=True)
    t_gen.start()
    t_play.start()

    while not shutdown_event.is_set():
        try:
            command = control_queue.get(timeout=0.2)
            if command == "stop":
                stop_event.set()
                drain(text_queue)
                while not audio_queue.empty():
                    try:
                        p = audio_queue.get_nowait()["path"]
                        os.remove(p)
                    except queue.Empty:
                        break
                    except Exception:
                        pass
                emit({"type": "stopped"})
                time.sleep(0.1)
                stop_event.clear()
            elif command == "shutdown":
                stop_event.set()
                shutdown_event.set()
                break
        except queue.Empty:
            pass
        except Exception:
            break

    t_gen.join(timeout=2.0)
    t_play.join(timeout=2.0)

    try:
        pygame.mixer.quit()
    except Exception:
        pass
    if model_instance is not None:
        del model_instance
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass

class TTSModule(BaseModule):
    def __init__(self):
        self.widget = None
        self.engine_box = None
        self.device_box = None
        self.voice_box = None
        self.supertonic_voice_box = None
        self.model_input = None
        self.api_key_input = None
        self.base_url_input = None
        self.ref_audio_input = None
        self.enable_chk = None
        self.lbl_status = None
        self.log_area = None
        self.process = None
        self.text_queue = None
        self.log_queue = None
        self.control_queue = None
        self.event_queue = None
        self.queue_list = None
        self.stop_btn = None
        self.lbl_now = None
        self.lbl_queue = None
        self.group_queue = None
        self.lbl_supertonic_voice = None
        self._buffer = ""
        self._suppress = False
        self._session_name = "Default"
        self._queue_items = {}
        self._line_meta = {}
        self._next_line_id = 1
        self._active_line_id = None
        self._punct = {'.', '!', '?', '\n', '。', '！', '？'}
        
        self.settings = get_settings()
        self.engine = self.settings.get("tts", "engine", default="OpenAI Compatible")
        self.device = self.settings.get("tts", "device", default="auto")
        self.voice = self.settings.get("tts", "voice", default="alloy")
        self.supertonic_voice = self.settings.get("tts", "supertonic_voice", default="F1")
        self.model = self.settings.get("tts", "model", default="tts-1")
        self.api_key = self.settings.get("tts", "api_key", default="")
        self.base_url = self.settings.get("tts", "base_url", default="https://api.openai.com/v1")
        self.ref_audio = self.settings.get("tts", "ref_audio", default="")
        self.is_enabled = self.settings.get("tts", "enabled", default=False)
        
        self._qt = TTSQtSignals()
        self._qt.handler = self._refresh_queue_ui
        self.log_timer = QTimer()
        self.log_timer.setInterval(40)
        self.log_timer.timeout.connect(self._poll_logs)

    def _save_settings(self):
        self.settings.update("tts", values={
            "engine": self.engine,
            "device": self.device,
            "voice": self.voice,
            "supertonic_voice": self.supertonic_voice,
            "model": self.model,
            "api_key": self.api_key,
            "base_url": self.base_url,
            "ref_audio": self.ref_audio,
            "enabled": self.is_enabled,
        })

    def on_load(self, api):
        api.event.connect(self._on_bus_event)
        self.log_timer.start()
        if self.is_enabled:
            self._start_process()

    def on_unload(self, api):
        self.on_shutdown()

    def _on_bus_event(self, name, payload):
        if name == "chat.user_message":
            self._suppress = False
            self._buffer = ""
            return
        if not self.is_enabled or not self.process or not self.process.is_alive():
            return
        if name == "ai.token_generated":
            if payload.get("session_name"):
                self._session_name = payload.get("session_name")
            if self._suppress:
                return
            token = payload.get("token", "")
            self._buffer += token
            self._drain_ready()
        elif name == "ai.generation_done":
            if payload.get("session_name"):
                self._session_name = payload.get("session_name")
            if self._suppress:
                self._suppress = False
                self._buffer = ""
                return
            self._flush_buffer()

    def _drain_ready(self):
        buffer = self._buffer
        pieces = []
        start = 0
        index = 0
        in_tag = False
        
        while index < len(buffer):
            if not in_tag and buffer.startswith("<|", index):
                in_tag = True
                index += 2
                continue
            if in_tag:
                if buffer.startswith("|>", index):
                    in_tag = False
                    index += 2
                    continue
                index += 1
                continue
                
            char = buffer[index]
            is_end = False
            
            if char in self._punct:
                if char == '.':
                    if index == len(buffer) - 1:
                        break
                    next_char = buffer[index + 1]
                    if next_char.isspace() or next_char in ('"', '»', ')', ']', '}', '*'):
                        is_end = True
                else:
                    is_end = True
                    
            index += 1
            if is_end:
                pieces.append(buffer[start:index])
                start = index
                
        self._buffer = buffer[start:]
        for piece in pieces:
            self._process_line(piece)

    def _flush_buffer(self):
        text = self._buffer
        self._buffer = ""
        if text:
            self._process_line(text)

    def _process_line(self, text):
        emotes = []
        def replace(match):
            body = match.group(1).strip()
            parts = body.split("|")
            if parts:
                name = parts[0].strip()
                duration = None
                for part in parts[1:]:
                    if "=" in part:
                        k, v = part.split("=", 1)
                        if k.strip().lower() == "duration":
                            try:
                                duration = float(v.strip())
                            except ValueError:
                                pass
                if duration is not None and duration <= 0:
                    duration = None
                emotes.append({"name": name, "duration": duration})
            return ""
        
        clean_text = re.sub(r"<\|EMOTE:(.*?)\|>", replace, text).strip()
        clean_text = _TAG_RE.sub("", clean_text).strip()

        if not clean_text and not emotes:
            return

        if not clean_text and emotes:
            for e in emotes:
                if e["duration"] is None:
                    e["duration"] = 3.0
            self._emit_emote_only(emotes, self._session_name)
            return

        if not any(ch.isalnum() for ch in clean_text):
            return

        self._enqueue_line(clean_text, emotes, self._session_name)

    def _emit_emote_only(self, emotes, session_name):
        line_id = self._next_line_id
        self._next_line_id += 1
        bus = get_bus()
        bus.emit_event(
            "tts.line_started",
            line_id=line_id,
            text="",
            duration=0.0,
            envelope=[],
            emotes=emotes,
            start_at=time.time(),
            session_name=session_name,
        )
        bus.emit_event(
            "tts.line_finished",
            line_id=line_id,
            session_name=session_name,
        )

    def _enqueue_line(self, text, emotes, session_name):
        queue_ref = self.text_queue
        if not queue_ref:
            return
        line_id = self._next_line_id
        self._next_line_id += 1
        self._line_meta[line_id] = {
            "text": text,
            "emotes": emotes,
            "session_name": session_name,
        }
        self._queue_items[line_id] = text
        queue_ref.put({
            "id": line_id,
            "text": text,
        })
        self._qt.refresh_queue.emit()
        self._emit_queue_event()

    def _emit_queue_event(self):
        items = [{"id": key, "text": value} for key, value in list(self._queue_items.items())]
        try:
            get_bus().emit_event(
                "tts.queue_changed",
                items=items,
                active=self._active_line_id,
            )
        except Exception:
            pass

    def _refresh_queue_ui(self):
        if not self.widget:
            return
        if self.queue_list:
            self.queue_list.clear()
            for text in list(self._queue_items.values()):
                self.queue_list.addItem(text)
        if self.lbl_queue:
            self.lbl_queue.setText(f"{T('queue')} ({len(self._queue_items)})")
        if self.stop_btn:
            self.stop_btn.setEnabled(
                bool(self._queue_items) or self._active_line_id is not None)

    def _set_now_text(self, text):
        if not self.lbl_now:
            return
        if text:
            self.lbl_now.setText(f"{T('now_playing')} {text}")
        else:
            self.lbl_now.setText(T("queue_idle"))

    def _handle_process_event(self, event):
        event_type = event.get("type")
        if event_type == "ready":
            self._update_ui_state()
            if self.widget and self.test_btn:
                self.test_btn.setEnabled(True)
        elif event_type == "failed_startup":
            self._log(f"Startup failed: {event.get('error')}")
            self.is_enabled = False
            self._save_settings()
            self._stop_process()
            if self.widget:
                QMessageBox.warning(self.widget, T("settings"), f"Failed to load TTS engine:\n{event.get('error')}")
        elif event_type == "started":
            line_id = event.get("id")
            meta = self._line_meta.get(line_id, {})
            self._active_line_id = line_id
            self._queue_items.pop(line_id, None)
            text = meta.get("text", "")
            if self.widget:
                self._set_now_text(text)
            self._refresh_queue_ui()
            self._emit_queue_event()
            try:
                get_bus().emit_event(
                    "tts.line_started",
                    line_id=line_id,
                    text=text,
                    duration=event.get("duration", 0.0),
                    envelope=event.get("envelope", []),
                    emotes=meta.get("emotes", []),
                    start_at=event.get("start_at"),
                    session_name=meta.get("session_name", self._session_name),
                )
            except Exception:
                pass
        elif event_type == "finished":
            line_id = event.get("id")
            self._line_meta.pop(line_id, None)
            if self._active_line_id == line_id:
                self._active_line_id = None
                if self.widget:
                    self._set_now_text("")
            self._refresh_queue_ui()
            self._emit_queue_event()
            try:
                get_bus().emit_event(
                    "tts.line_finished",
                    line_id=line_id,
                    session_name=self._session_name,
                )
            except Exception:
                pass
        elif event_type == "stopped":
            self._line_meta.clear()
            self._queue_items.clear()
            self._active_line_id = None
            if self.widget:
                self._set_now_text("")
            self._refresh_queue_ui()
            self._emit_queue_event()
            try:
                get_bus().emit_event("tts.stopped")
            except Exception:
                pass
        elif event_type == "failed":
            line_id = event.get("id")
            self._line_meta.pop(line_id, None)
            if self._active_line_id == line_id:
                self._active_line_id = None
                if self.widget:
                    self._set_now_text("")
            self._refresh_queue_ui()
            self._emit_queue_event()
            try:
                get_bus().emit_event(
                    "tts.line_finished",
                    line_id=line_id,
                    session_name=self._session_name,
                )
            except Exception:
                pass

    def _check_dependencies(self):
        missing = []
        if importlib.util.find_spec("pygame") is None:
            missing.append("pygame")
        if importlib.util.find_spec("requests") is None:
            missing.append("requests")
        return missing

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
                bl.addWidget(QLabel("\u2022 " + m))
            bl.addWidget(QLabel(T("install_cmd")))
            cmd_label = QLabel(f"pip install {' '.join(missing)}")
            cmd_label.setStyleSheet("background: #333; padding: 8px; font-family: Consolas;")
            cmd_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            bl.addWidget(cmd_label)
            layout.addWidget(box)
            layout.addStretch()
            return self.widget
        self.group_settings = QGroupBox(T("settings"))
        self.form_layout = QFormLayout(self.group_settings)
        self.engine_box = QComboBox()
        self.engine_box.addItems(["OpenAI Compatible", "Chatterbox Multilingual", "Supertonic 3"])
        if self.engine in ["OpenAI Compatible", "Chatterbox Multilingual", "Supertonic 3"]:
            self.engine_box.setCurrentText(self.engine)
        self.engine_box.currentTextChanged.connect(self._on_engine_changed)
        self.lbl_engine = QLabel(T("engine"))
        self.form_layout.addRow(self.lbl_engine, self.engine_box)
        self.device_box = QComboBox()
        self.device_box.addItems(["auto", "cuda", "cpu"])
        self.device_box.setCurrentText(self.device)
        self.lbl_device = QLabel(T("device"))
        self.form_layout.addRow(self.lbl_device, self.device_box)
        self.voice_box = EditableComboBox()
        self.voice_box.addItems(["alloy", "echo", "fable", "onyx", "nova", "shimmer"])
        self.voice_box.setCurrentText(self.voice)
        self.lbl_voice = QLabel(T("voice"))
        self.form_layout.addRow(self.lbl_voice, self.voice_box)
        self.supertonic_voice_box = QComboBox()
        self.supertonic_voice_box.addItems(["F1", "F2", "F3", "F4", "F5", "M1", "M2", "M3", "M4", "M5"])
        self.supertonic_voice_box.setCurrentText(self.supertonic_voice)
        self.lbl_supertonic_voice = QLabel(T("voice"))
        self.form_layout.addRow(self.lbl_supertonic_voice, self.supertonic_voice_box)
        self.model_input = QLineEdit(self.model)
        self.lbl_model = QLabel(T("model"))
        self.form_layout.addRow(self.lbl_model, self.model_input)
        self.api_key_input = QLineEdit(self.api_key)
        self.api_key_input.setEchoMode(QLineEdit.Password)
        self.lbl_api_key = QLabel(T("api_key"))
        self.form_layout.addRow(self.lbl_api_key, self.api_key_input)
        self.base_url_input = QLineEdit(self.base_url)
        self.lbl_base_url = QLabel(T("base_url"))
        self.form_layout.addRow(self.lbl_base_url, self.base_url_input)
        ref_layout = QHBoxLayout()
        self.ref_audio_input = QLineEdit(self.ref_audio)
        self.ref_audio_btn = QPushButton(T("browse"))
        self.ref_audio_btn.clicked.connect(self._browse_ref_audio)
        ref_layout.addWidget(self.ref_audio_input, 1)
        ref_layout.addWidget(self.ref_audio_btn)
        self.lbl_ref_audio = QLabel(T("ref_audio"))
        self.form_layout.addRow(self.lbl_ref_audio, ref_layout)
        layout.addWidget(self.group_settings)
        self.enable_chk = QCheckBox(T("enable_tts"))
        self.enable_chk.blockSignals(True)
        self.enable_chk.setChecked(self.is_enabled)
        self.enable_chk.blockSignals(False)
        self.enable_chk.toggled.connect(self._toggle_tts)
        layout.addWidget(self.enable_chk)
        self.lbl_status = QLabel()
        layout.addWidget(self.lbl_status)
        test_layout = QHBoxLayout()
        self.test_input = QLineEdit()
        self.test_input.setPlaceholderText(T("test_placeholder"))
        self.test_btn = QPushButton(T("test_btn"))
        self.test_btn.clicked.connect(self._test_tts)
        test_layout.addWidget(self.test_input, 1)
        test_layout.addWidget(self.test_btn)
        layout.addLayout(test_layout)
        self.group_queue = QGroupBox(T("queue"))
        queue_layout = QVBoxLayout(self.group_queue)
        self.lbl_now = QLabel(T("queue_idle"))
        self.lbl_now.setWordWrap(True)
        self.lbl_now.setStyleSheet("color: #8fc9ff;")
        queue_layout.addWidget(self.lbl_now)
        self.lbl_queue = QLabel(T("queue"))
        queue_layout.addWidget(self.lbl_queue)
        self.queue_list = QListWidget()
        self.queue_list.setMaximumHeight(110)
        queue_layout.addWidget(self.queue_list)
        self.stop_btn = QPushButton(T("stop_speech"))
        self.stop_btn.setStyleSheet("background-color: #ef4444; color: white;")
        self.stop_btn.clicked.connect(self._stop_speech)
        queue_layout.addWidget(self.stop_btn)
        layout.addWidget(self.group_queue)
        self.lbl_log = QLabel(T("log"))
        layout.addWidget(self.lbl_log)
        self.log_area = QPlainTextEdit()
        self.log_area.setReadOnly(True)
        layout.addWidget(self.log_area)
        self._on_engine_changed(self.engine_box.currentText())
        self._refresh_queue_ui()
        self._update_ui_state()
        return self.widget

    def _update_ui_state(self):
        if not self.widget:
            return
        self.enable_chk.blockSignals(True)
        self.enable_chk.setChecked(self.is_enabled)
        self.enable_chk.blockSignals(False)
        
        if self.is_enabled:
            if self.process and self.process.is_alive():
                self.lbl_status.setText(T("status_on"))
                self.lbl_status.setStyleSheet("font-weight: bold; color: #10b981;")
            else:
                self.lbl_status.setText(T("status_loading"))
                self.lbl_status.setStyleSheet("font-weight: bold; color: #f59e0b;")
        else:
            self.lbl_status.setText(T("status_off"))
            self.lbl_status.setStyleSheet("font-weight: bold; color: #ff4d6d;")

    def retranslate(self):
        if not self.widget:
            return
        self.group_settings.setTitle(T("settings"))
        self.lbl_engine.setText(T("engine"))
        self.lbl_device.setText(T("device"))
        self.lbl_voice.setText(T("voice"))
        if self.lbl_supertonic_voice:
            self.lbl_supertonic_voice.setText(T("voice"))
        self.lbl_model.setText(T("model"))
        self.lbl_api_key.setText(T("api_key"))
        self.lbl_base_url.setText(T("base_url"))
        self.lbl_ref_audio.setText(T("ref_audio"))
        self.ref_audio_btn.setText(T("browse"))
        self.enable_chk.setText(T("enable_tts"))
        self.test_btn.setText(T("test_btn"))
        self.test_input.setPlaceholderText(T("test_placeholder"))
        if self.group_queue:
            self.group_queue.setTitle(T("queue"))
        if self.stop_btn:
            self.stop_btn.setText(T("stop_speech"))
        if self.queue_list:
            self._refresh_queue_ui()
        self.lbl_log.setText(T("log"))
        self._update_ui_state()

    def _on_engine_changed(self, engine_text):
        if not self.widget:
            return
        is_openai = engine_text == "OpenAI Compatible"
        is_supertonic = engine_text == "Supertonic 3"
        is_chatterbox = engine_text == "Chatterbox Multilingual"
        self.lbl_device.setVisible(is_chatterbox)
        self.device_box.setVisible(is_chatterbox)
        self.lbl_voice.setVisible(is_openai)
        self.voice_box.setVisible(is_openai)
        self.lbl_supertonic_voice.setVisible(is_supertonic)
        self.supertonic_voice_box.setVisible(is_supertonic)
        self.lbl_model.setVisible(is_openai)
        self.model_input.setVisible(is_openai)
        self.lbl_api_key.setVisible(is_openai)
        self.api_key_input.setVisible(is_openai)
        self.lbl_base_url.setVisible(is_openai)
        self.base_url_input.setVisible(is_openai)
        self.lbl_ref_audio.setVisible(is_chatterbox)
        self.ref_audio_input.setVisible(is_chatterbox)
        self.ref_audio_btn.setVisible(is_chatterbox)

    def _browse_ref_audio(self):
        path, _ = QFileDialog.getOpenFileName(self.widget, T("ref_audio"), "", "Audio Files (*.wav *.mp3 *.flac)")
        if path:
            self.ref_audio_input.setText(path)

    def _test_tts(self):
        text = self.test_input.text().strip()
        if not text:
            return
        if not self.is_enabled or not self.process or not self.process.is_alive():
            QMessageBox.warning(self.widget, T("settings"), T("test_warn"))
            return
        self._enqueue_line(text, [], "test")
        self._log(f"[TEST] {text}")

    def _poll_logs(self):
        if self.log_queue:
            while True:
                try:
                    msg = self.log_queue.get_nowait()
                    self._log(msg)
                except queue.Empty:
                    break
                except Exception:
                    break
        if self.event_queue:
            while True:
                try:
                    event = self.event_queue.get_nowait()
                except queue.Empty:
                    break
                except Exception:
                    break
                if isinstance(event, dict):
                    self._handle_process_event(event)
        if self.is_enabled and self.process and not self.process.is_alive():
            self._log("TTS process died unexpectedly.")
            self.is_enabled = False
            self._save_settings()
            self._stop_process()
            if self.widget:
                self._update_ui_state()

    def _stop_speech(self):
        self._suppress = True
        self._buffer = ""
        self._queue_items.clear()
        self._line_meta.clear()
        self._active_line_id = None
        if self.control_queue:
            try:
                self.control_queue.put("stop")
            except Exception:
                pass
        if self.widget:
            self._set_now_text("")
        self._refresh_queue_ui()
        self._emit_queue_event()
        try:
            get_bus().emit_event("tts.stopped")
        except Exception:
            pass

    def _start_process(self):
        if self.process and self.process.is_alive():
            return
        engine_choice = self.engine
        if engine_choice == "OpenAI Compatible":
            engine_val = "openai"
        elif engine_choice == "Supertonic 3":
            engine_val = "supertonic"
        else:
            engine_val = "chatterbox"
            
        config = {
            "engine": engine_val,
            "device": self.device,
            "voice": self.voice,
            "supertonic_voice": self.supertonic_voice,
            "model": self.model,
            "api_key": self.api_key,
            "base_url": self.base_url,
            "ref_audio": self.ref_audio
        }
        self.text_queue = multiprocessing.Queue()
        self.log_queue = multiprocessing.Queue()
        self.control_queue = multiprocessing.Queue()
        self.event_queue = multiprocessing.Queue()
        self._suppress = False
        self._queue_items.clear()
        self._line_meta.clear()
        self._active_line_id = None
        if self.widget:
            self._set_now_text("")
        self._refresh_queue_ui()
        self.process = multiprocessing.Process(
            target=_tts_process_main,
            args=(config, self.text_queue, self.log_queue,
                  self.control_queue, self.event_queue)
        )
        self.process.daemon = True
        self.process.start()
        self._update_ui_state()
        if self.widget and self.test_btn:
            self.test_btn.setEnabled(False)

    def _stop_process(self):
        if self.process and self.process.is_alive():
            try:
                if self.control_queue:
                    self.control_queue.put("shutdown")
                self.process.join(timeout=2.0)
            except Exception:
                pass
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(timeout=1.0)
        self.process = None
        self.text_queue = None
        self.log_queue = None
        self.control_queue = None
        self.event_queue = None
        self._queue_items.clear()
        self._line_meta.clear()
        self._active_line_id = None
        self._buffer = ""
        if self.widget:
            self._refresh_queue_ui()
            if self.test_btn:
                self.test_btn.setEnabled(True)
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass
        self._update_ui_state()

    def _toggle_tts(self, checked):
        self.is_enabled = checked
        if self.widget:
            self.engine = self.engine_box.currentText()
            self.device = self.device_box.currentText()
            self.voice = self.voice_box.currentText()
            self.supertonic_voice = self.supertonic_voice_box.currentText()
            self.model = self.model_input.text()
            self.api_key = self.api_key_input.text()
            self.base_url = self.base_url_input.text()
            self.ref_audio = self.ref_audio_input.text()
        self._save_settings()
        
        if checked:
            self._start_process()
        else:
            self._stop_process()

    def _log(self, msg):
        if self.log_area:
            self.log_area.appendPlainText(msg)

    def on_shutdown(self):
        self.log_timer.stop()
        if self.process and self.process.is_alive():
            self._stop_speech()
            try:
                if self.control_queue:
                    self.control_queue.put("shutdown")
                self.process.join(timeout=2.0)
            except Exception:
                pass
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(timeout=1.0)
        self.process = None
        self.text_queue = None
        self.log_queue = None
        self.control_queue = None
        self.event_queue = None