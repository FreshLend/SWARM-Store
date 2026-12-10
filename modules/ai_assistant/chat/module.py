import threading
import json
import re
import html
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from pathlib import Path
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QScrollArea, QListWidget, QListWidgetItem,
    QTextEdit, QPushButton, QInputDialog, QMessageBox,
    QLabel, QFrame, QSizePolicy, QSplitter, QCheckBox, QFileDialog
)
from PySide6.QtCore import Qt, Signal, QObject, QTimer, QSize
from PySide6.QtGui import QFont, QTextOption, QTextDocument, QImage, QTextCursor
from core.base_module import BaseModule
from core.module_api import get_bus
from core.settings import get_settings
from core.i18n import tr
from core.utils import color

def T(key, **kwargs):
    return tr(key, module="chat", **kwargs)

SESSIONS_FILE = Path("config") / "chat_sessions.json"

class ToolCancel:
    def __init__(self, parent=None):
        self.parent = parent
        self.local = threading.Event()

    def is_set(self):
        if self.local.is_set():
            return True
        return bool(self.parent is not None and self.parent.is_set())

    def set(self):
        self.local.set()

class ChatInput(QTextEdit):
    send_triggered = Signal()
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if event.modifiers() & Qt.ShiftModifier:
                super().keyPressEvent(event)
            else:
                self.send_triggered.emit()
                event.accept()
        else:
            super().keyPressEvent(event)

class WrappedLabel(QLabel):
    def __init__(self, text=""):
        super().__init__(text)
        self.setWordWrap(True)
        self.setTextFormat(Qt.RichText)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Minimum)
        self.setMinimumWidth(80)

    def sizeHint(self):
        if not self.text():
            return QSize(0, 0)
        doc = QTextDocument()
        doc.setDefaultFont(self.font())
        doc.setHtml(self.text())
        doc.setTextWidth(-1)
        ideal_w = doc.idealWidth()
        max_w = 600
        width = min(ideal_w, max_w)
        width = max(width, 80)
        doc.setTextWidth(width)
        height = doc.size().height()
        return QSize(int(width), int(height))

    def heightForWidth(self, width):
        if not self.text():
            return 0
        doc = QTextDocument()
        doc.setDefaultFont(self.font())
        doc.setHtml(self.text())
        doc.setTextWidth(width)
        return int(doc.size().height())

class MessageBubble(QWidget):
    def __init__(self, content, is_user, is_tool=False):
        super().__init__()
        self.is_tool = is_tool
        self.outer_layout = QHBoxLayout(self)
        self.outer_layout.setContentsMargins(0, 4, 0, 4)
        self.bubble = QFrame()
        self.bubble.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Minimum)
        self.bubble_layout = QVBoxLayout(self.bubble)
        self.bubble_layout.setContentsMargins(12, 8, 12, 8)
        self.label = WrappedLabel()
        self.bubble_layout.addWidget(self.label)
        
        if is_tool:
            text_color = color('fg_soft')
            self.bubble.setStyleSheet(
                f"QFrame {{ background-color: {color('bg2')}; "
                f"border: 1px solid {color('warning')}; border-radius: 8px; }}"
            )
            self.label.setFont(QFont("Consolas", 10))
            self.outer_layout.addWidget(self.bubble)
            self.outer_layout.addStretch()
        elif is_user:
            text_color = color('sel_fg')
            self.bubble.setStyleSheet(
                f"QFrame {{ background-color: {color('border_hi')}; "
                f"border-radius: 12px; border-bottom-right-radius: 2px; }}"
            )
            self.outer_layout.addStretch()
            self.outer_layout.addWidget(self.bubble)
        else:
            text_color = color('fg')
            self.bubble.setStyleSheet(
                f"QFrame {{ background-color: {color('bg3')}; "
                f"border-radius: 12px; border-bottom-left-radius: 2px; }}"
            )
            self.outer_layout.addWidget(self.bubble)
            self.outer_layout.addStretch()
            
        self.label.setStyleSheet(f"background: transparent; color: {text_color};")
        self.setContent(content)

    @staticmethod
    def _inject_wrap(text):
        parts = re.split(r'(<[^>]+>)', text)
        for i in range(0, len(parts), 2):
            parts[i] = re.sub(r'([^\s]{25})', r'\1&#8203;', parts[i])
        return ''.join(parts)

    def setContent(self, content, is_markdown=False, hide_tags=False):
        if isinstance(content, list):
            html_parts = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        t = html.escape(item.get("text", ""), quote=False)
                        html_parts.append(t.replace("\n", "<br>"))
                    elif item.get("type") == "image_url":
                        url = item.get("image_url", {}).get("url", "")
                        html_parts.append(f'<br><img src="{url}" width="200"><br>')
            safe_text = "".join(html_parts)
        else:
            text = str(content or "")
            text = html.unescape(text)
            safe_text = html.escape(text, quote=False)
            safe_text = safe_text.replace("&amp;quot;", '"').replace("&amp;quote;", '"')
            safe_text = safe_text.replace("&quot;", '"').replace("&quote;", '"')
            safe_text = safe_text.replace("&#x27;", "'").replace("&#x22;", '"')

            if hide_tags and not self.is_tool:
                safe_text = re.sub(r'&lt;\|.*?\|&gt;', '', safe_text).strip()
                if not safe_text:
                    self.label.setText("")
                    self.label.updateGeometry()
                    return

            if is_markdown:
                safe_text = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', safe_text)
                safe_text = re.sub(r'(?<!\*)\*(?!\*)(.*?)(?<!\*)\*(?!\*)', r'<i>\1</i>', safe_text)

            safe_text = safe_text.replace("\n", "<br>")

            if self.is_tool:
                tag_style = (
                    f"background-color:{color('bg4')}; color:{color('warning')}; "
                    f"font-family:Consolas; border-radius:4px; padding:0 3px;"
                )
                safe_text = f'<span style="{tag_style}">{safe_text}</span>'
            elif not hide_tags:
                tag_style = (
                    f"background-color:{color('bg2')}; color:{color('warning')}; "
                    f"font-family:Consolas; border-radius:4px; padding:0 3px; border: 1px solid {color('border')};"
                )
                safe_text = re.sub(r'(&lt;\|.*?\|&gt;)', rf'<span style="{tag_style}">\1</span>', safe_text)

            safe_text = self._inject_wrap(safe_text)
            
        self.label.setText(safe_text)
        self.label.updateGeometry()

class ChatSignals(QObject):
    token_received = Signal(str, str, int)
    finished = Signal(str, str, int)
    inject_received = Signal(str, str, bool, object)
    tool_started = Signal(str)
    tool_finished = Signal(str)

class ChatModule(BaseModule):
    def __init__(self):
        self.widget = None
        self.scroll_area = None
        self.chat_container = None
        self.chat_layout = None
        self.input_field = None
        self.send_btn = None
        self.attach_btn = None
        self.sessions_list = None
        self.sessions = {}
        self.current_session = "Default"
        self.current_ai_text = ""
        self.current_ai_bubble = None
        self.is_thinking = False
        self.hide_tool_calls = False
        self.hide_tool_calls_chk = None
        self.tool_handlers = {}
        self.tool_rounds = {}
        self.tool_limit_notified = {}
        self.MAX_TOOL_ROUNDS = 5
        self.pending_attachments = []
        
        self.active_generations = set()
        self.cancelled_sessions = set()
        self.stop_events = {}
        self.pending = {}
        self.tool_activity = {}
        self.tool_status_bubble = None
        self.generation_ids = {}
        
        self.load_limit = 30
        self.current_session_loaded_count = 30
        
        self.signals = ChatSignals()
        self.signals.token_received.connect(self._append_token)
        self.signals.finished.connect(self._on_ai_finished)
        self.signals.inject_received.connect(self._handle_injection)
        self.signals.tool_started.connect(self._on_tool_started)
        self.signals.tool_finished.connect(self._on_tool_finished)

    def on_load(self, api):
        self._load_sessions()
        self.hide_tool_calls = get_settings().get("chat", "hide_tool_calls", default=False)
        api.event.connect(self._on_bus_event)
        api.register_service(
            self.name, "chat.get_sessions", lambda: list(self.sessions.keys()),
            "chat.get_sessions() -> list[str]"
        )
        api.register_service(
            self.name, "chat.register_tool", self.register_tool,
            "chat.register_tool(name, handler)"
        )
        api.register_service(
            self.name, "chat.unregister_tool", self.unregister_tool,
            "chat.unregister_tool(name)"
        )

    def on_shutdown(self):
        try:
            get_bus().emit_event("chat.stop_generation")
        except Exception:
            pass

    def register_tool(self, name, handler):
        self.tool_handlers[str(name).upper()] = handler

    def unregister_tool(self, name):
        self.tool_handlers.pop(str(name).upper(), None)

    def _on_bus_event(self, name, payload):
        target_session = payload.get("session_name", self.current_session)

        if name == "chat.tool_started":
            self.signals.tool_started.emit(target_session)
            return

        if name == "chat.tool_finished":
            self.signals.tool_finished.emit(target_session)
            return

        if name != "chat.inject_message":
            return
        content = payload.get("text", payload.get("content", ""))
        is_tool = payload.get("is_tool", False)
        if is_tool and target_session in self.cancelled_sessions:
            return
        if content:
            self.signals.inject_received.emit(content, target_session, is_tool, payload.get("images"))

    def _on_tool_started(self, session_name):
        if session_name in self.cancelled_sessions:
            return
        count = self.tool_activity.get(session_name, 0) + 1
        self.tool_activity[session_name] = count
        
        if self.current_session == session_name:
            self._update_ui_state()
            if self.widget:
                if not self.tool_status_bubble:
                    self.tool_status_bubble = MessageBubble(f"{T('executing_tools')}", is_user=False)
                    self.tool_status_bubble.label.setStyleSheet(f"background: transparent; color: {color('fg_dim')}; font-style: italic;")
                    self.chat_layout.addWidget(self.tool_status_bubble)
                    self._scroll_to_bottom()
                else:
                    self.tool_status_bubble.setContent(f"{T('executing_tools')} ({count})...", is_markdown=False)

    def _on_tool_finished(self, session_name):
        count = self.tool_activity.get(session_name, 0) - 1
        if count > 0:
            self.tool_activity[session_name] = count
            if self.current_session == session_name and self.tool_status_bubble:
                self.tool_status_bubble.setContent(f"{T('executing_tools')} ({count})...", is_markdown=False)
        else:
            self.tool_activity.pop(session_name, None)
            if self.current_session == session_name and self.tool_status_bubble:
                self.chat_layout.removeWidget(self.tool_status_bubble)
                self.tool_status_bubble.deleteLater()
                self.tool_status_bubble = None
                
        if self.current_session == session_name:
            self._update_ui_state()

        if self.tool_activity.get(session_name, 0) == 0:
            queue = self.pending.get(session_name)
            if queue:
                combined_content = []
                update_ui = False
                is_tool_flag = True
                imgs = None
                
                while queue:
                    content, ui_upd, is_t, i = queue.popleft()
                    if content:
                        combined_content.append(str(content))
                    update_ui = update_ui or ui_upd
                    if not is_t:
                        is_tool_flag = False
                    if i:
                        imgs = i
                        
                self.pending.pop(session_name, None)
                
                if combined_content:
                    final_content = "\n\n".join(combined_content)
                    show = bool(update_ui and self.widget and self.current_session == session_name)
                    self._process_user_message(final_content, session_name, update_ui=show, is_tool=is_tool_flag, images=imgs)

    def _handle_injection(self, content, target_session, is_tool, images=None):
        if target_session not in self.sessions:
            self.sessions[target_session] = []

        if is_tool and target_session in self.cancelled_sessions:
            return

        if not is_tool:
            self.cancelled_sessions.discard(target_session)
            try:
                get_bus().emit_event("chat.user_message", session_name=target_session)
            except Exception:
                pass

            if (
                self.widget
                and target_session != self.current_session
                and self.current_session not in self.active_generations
                and target_session not in self.active_generations
            ):
                self.current_session = target_session
                self._refresh_sessions_list()
                self._render_current_session()

        show = bool(self.widget and self.current_session == target_session)

        if is_tool and self.tool_activity.get(target_session, 0) > 0:
            self.pending.setdefault(target_session, deque()).append((content, show, is_tool, images))
            return

        self._process_user_message(content, target_session, update_ui=show, is_tool=is_tool, images=images)

    def create_widget(self) -> QWidget:
        self.widget = QWidget()
        main_layout = QVBoxLayout(self.widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        splitter = QSplitter(Qt.Horizontal)
        
        sidebar_widget = QWidget()
        sidebar_widget.setStyleSheet(f"background-color: {color('bg')};")
        sidebar_widget.setMinimumWidth(180)
        sidebar_widget.setMaximumWidth(250)
        sidebar_layout = QVBoxLayout(sidebar_widget)
        sidebar_layout.setContentsMargins(12, 12, 12, 12)
        sidebar_layout.setSpacing(10)

        new_btn = QPushButton(T("new_session"))
        new_btn.clicked.connect(self._new_session)
        sidebar_layout.addWidget(new_btn)

        self.sessions_list = QListWidget()
        self.sessions_list.setStyleSheet(
            f"background-color: {color('bg2')}; border: 1px solid {color('border')}; border-radius: 6px;"
        )
        self.sessions_list.itemClicked.connect(self._on_session_clicked)
        sidebar_layout.addWidget(self.sessions_list, 1)

        self.hide_tool_calls_chk = QCheckBox(T("hide_tool_calls"))
        self.hide_tool_calls_chk.setChecked(self.hide_tool_calls)
        self.hide_tool_calls_chk.toggled.connect(self._on_hide_tool_calls_toggled)
        sidebar_layout.addWidget(self.hide_tool_calls_chk)

        del_btn = QPushButton(T("delete_session"))
        del_btn.setStyleSheet(f"background-color: {color('danger')}; color: white;")
        del_btn.clicked.connect(self._delete_session)
        sidebar_layout.addWidget(del_btn)

        self.current_session = T("default_session")
        splitter.addWidget(sidebar_widget)

        chat_widget = QWidget()
        chat_layout = QVBoxLayout(chat_widget)
        chat_layout.setContentsMargins(20, 12, 20, 12)
        chat_layout.setSpacing(10)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        
        self.chat_container = QWidget()
        self.chat_container.setStyleSheet("background: transparent;")
        self.chat_layout = QVBoxLayout(self.chat_container)
        self.chat_layout.setAlignment(Qt.AlignTop)
        self.chat_layout.setSpacing(4)
        
        self.scroll_area.setWidget(self.chat_container)
        chat_layout.addWidget(self.scroll_area, 1)

        bottom = QHBoxLayout()
        self.input_field = ChatInput()
        font = QFont("Consolas", 11)
        self.input_field.setFont(font)
        self.input_field.setPlaceholderText(T("placeholder") + " (Shift+Enter for new line)")
        self.input_field.setFixedHeight(80)
        self.input_field.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.input_field.send_triggered.connect(self._on_send_clicked)
        bottom.addWidget(self.input_field, 1)

        btn_v_layout = QVBoxLayout()
        self.attach_btn = QPushButton("📎")
        self.attach_btn.setFixedSize(40, 38)
        self.attach_btn.clicked.connect(self._on_attach_clicked)
        
        self.send_btn = QPushButton(T("send"))
        self.send_btn.setFixedHeight(38)
        self.send_btn.clicked.connect(self._on_send_clicked)
        
        btn_v_layout.addWidget(self.attach_btn)
        btn_v_layout.addWidget(self.send_btn)
        bottom.addLayout(btn_v_layout)

        chat_layout.addLayout(bottom)
        splitter.addWidget(chat_widget)
        
        splitter.setSizes([200, 800])
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        
        main_layout.addWidget(splitter)
        self._load_sessions()
        return self.widget

    def _on_attach_clicked(self):
        files, _ = QFileDialog.getOpenFileNames(
            self.widget, "Select Images", "", "Images (*.png *.jpg *.jpeg *.webp)"
        )
        if not files:
            return
        for f in files:
            try:
                with open(f, "rb") as image_file:
                    encoded = base64.b64encode(image_file.read()).decode('utf-8')
                    ext = f.split('.')[-1].lower()
                    mime = f"image/{ext}" if ext in ["png", "jpg", "jpeg", "webp"] else "image/jpeg"
                    data_url = f"data:{mime};base64,{encoded}"
                    self.pending_attachments.append(data_url)
            except Exception:
                pass
        if self.pending_attachments and self.input_field:
            self.input_field.setPlaceholderText(f"Attached images: {len(self.pending_attachments)}")

    def _on_hide_tool_calls_toggled(self, checked):
        self.hide_tool_calls = checked
        get_settings().set("chat", "hide_tool_calls", value=checked)
        self._render_current_session()

    def _load_older_messages(self):
        self.current_session_loaded_count += self.load_limit
        self._render_current_session()

    def _load_sessions(self):
        SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        default_name = T("default_session")
        if SESSIONS_FILE.exists():
            try:
                with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
                    self.sessions = json.load(f)
            except Exception:
                self.sessions = {default_name: []}
        else:
            self.sessions = {default_name: []}
            self._save_sessions()

        if not self.sessions:
            self.sessions = {default_name: []}
        if self.current_session not in self.sessions:
            self.current_session = list(self.sessions.keys())[0]

        if hasattr(self, "sessions_list") and self.sessions_list:
            self._refresh_sessions_list()
            self._render_current_session()

    def _refresh_sessions_list(self):
        if not self.sessions_list:
            return
        self.sessions_list.clear()
        for name in self.sessions.keys():
            item = QListWidgetItem(name)
            self.sessions_list.addItem(item)
            
        for i in range(self.sessions_list.count()):
            if self.sessions_list.item(i).text() == self.current_session:
                self.sessions_list.setCurrentRow(i)
                break

    def _save_sessions(self):
        SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(SESSIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(self.sessions, f, ensure_ascii=False, indent=2)

    def _new_session(self):
        name, ok = QInputDialog.getText(self.widget, T("new_session"), T("session_name_prompt"))
        if not ok or not name.strip():
            return
        name = name.strip()
        if name in self.sessions:
            QMessageBox.warning(self.widget, T("new_session"), T("session_exists"))
            return
        self.sessions[name] = []
        self._save_sessions()
        self.current_session = name
        self._refresh_sessions_list()
        self.current_session_loaded_count = self.load_limit
        self._render_current_session()
        get_bus().emit_event("chat.sessions_changed")

    def _delete_session(self):
        reply = QMessageBox.question(self.widget, T("delete_session"), T("confirm_delete"), 
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply == QMessageBox.Yes:
            session_to_delete = self.current_session
            self.cancelled_sessions.add(session_to_delete)
            if session_to_delete in self.stop_events:
                self.stop_events[session_to_delete].set()
            self.active_generations.discard(session_to_delete)
            self.tool_activity.pop(session_to_delete, None)
            self.generation_ids.pop(session_to_delete, None)
            try:
                get_bus().emit_event("chat.stop_generation", session_name=session_to_delete)
            except Exception:
                pass
            self.pending.pop(session_to_delete, None)
            del self.sessions[session_to_delete]
            if not self.sessions:
                self.sessions = {T("default_session"): []}
            self.current_session = list(self.sessions.keys())[0]
            self._save_sessions()
            self._refresh_sessions_list()
            self.current_session_loaded_count = self.load_limit
            self._render_current_session()
            get_bus().emit_event("chat.sessions_changed")

    def _on_session_clicked(self, item):
        self.current_session = item.text()
        self.current_session_loaded_count = self.load_limit
        self._render_current_session()

    def _clear_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

    def _is_busy(self, session_name):
        return (
            session_name in self.active_generations
            or self.tool_activity.get(session_name, 0) > 0
        )

    def _update_ui_state(self):
        if not self.widget or not self.input_field:
            return
        busy = self._is_busy(self.current_session)
        self.input_field.setEnabled(not busy)
        self.send_btn.setEnabled(True)
        self.send_btn.setText(T("stop") if busy else T("send"))

    def _on_send_clicked(self):
        if self._is_busy(self.current_session):
            self._stop_generation()
        else:
            self._send_message()

    def _stop_generation(self):
        session_name = self.current_session
        self.cancelled_sessions.add(session_name)
        stop_event = self.stop_events.get(session_name)
        if stop_event is not None:
            stop_event.set()
        self.pending.pop(session_name, None)
        self.active_generations.discard(session_name)
        self.tool_activity.pop(session_name, None)
        self.is_thinking = False
        self.current_ai_text = ""
        if self.current_ai_bubble:
            self.current_ai_bubble.setVisible(False)
            self.current_ai_bubble = None
        if self.tool_status_bubble:
            self.tool_status_bubble.deleteLater()
            self.tool_status_bubble = None
        try:
            get_bus().emit_event("chat.stop_generation", session_name=session_name)
        except Exception:
            pass
        self._update_ui_state()

    def _render_current_session(self):
        self._clear_layout(self.chat_layout)
        self.current_ai_bubble = None
        self.tool_status_bubble = None
        self.current_ai_text = ""
        
        history = self.sessions.get(self.current_session, [])
        total_msgs = len(history)
        
        start_idx = max(0, total_msgs - self.current_session_loaded_count)
        
        if start_idx > 0:
            btn_load = QPushButton(T("load_older"))
            btn_load.setStyleSheet(
                f"background-color: {color('bg2')}; color: {color('fg')}; "
                f"border: 1px solid {color('border')}; padding: 6px; border-radius: 6px;"
            )
            btn_load.clicked.connect(self._load_older_messages)
            self.chat_layout.addWidget(btn_load)
            
        for msg in history[start_idx:]:
            role = msg.get("role")
            content = msg.get("content", "")
            is_tool = bool(msg.get("is_tool", False))
            if self.hide_tool_calls and is_tool:
                continue
            is_user = (role == "user")
            if not is_user and self.hide_tool_calls:
                stripped = re.sub(r"<\|.*?\|>", "", str(content)).strip()
                if not stripped:
                    continue
            bubble = MessageBubble(content, is_user, is_tool=is_tool)
            if not is_user:
                bubble.setContent(content, is_markdown=True, hide_tags=self.hide_tool_calls)
            self.chat_layout.addWidget(bubble)
            
        self._update_ui_state()
        self._scroll_to_bottom()

    def retranslate(self):
        if self.widget:
            self.input_field.setPlaceholderText(T("placeholder") + " (Shift+Enter for new line)")
            if self.hide_tool_calls_chk:
                self.hide_tool_calls_chk.setText(T("hide_tool_calls"))
            self._update_ui_state()

    def _scroll_to_bottom(self):
        QTimer.singleShot(50, self._do_scroll)

    def _do_scroll(self):
        if self.scroll_area:
            sb = self.scroll_area.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _append_token(self, token, session_name, gen_id):
        if self.generation_ids.get(session_name) != gen_id:
            return
        if session_name in self.cancelled_sessions:
            return
        if self.current_session != session_name:
            return
            
        if self.is_thinking and self.current_ai_bubble:
            if not token.strip():
                return
            self.is_thinking = False
            self.current_ai_text = ""
            self.current_ai_bubble.bubble.setStyleSheet(
                f"QFrame {{ background-color: {color('bg3')}; "
                f"border-radius: 12px; border-bottom-left-radius: 2px; }}"
            )
            self.current_ai_bubble.label.setStyleSheet(f"background: transparent; color: {color('fg')};")
            self.current_ai_bubble.setContent("", is_markdown=False, hide_tags=False)

        self.current_ai_text += token
        if self.current_ai_bubble:
            self.current_ai_bubble.setContent(self.current_ai_text, is_markdown=False, hide_tags=self.hide_tool_calls)
        
        if self.scroll_area:
            sb = self.scroll_area.verticalScrollBar()
            if sb.value() >= sb.maximum() - 100:
                sb.setValue(sb.maximum())

    def _on_ai_finished(self, full_text, session_name, gen_id):
        if self.generation_ids.get(session_name) != gen_id:
            return
        if session_name not in self.sessions:
            self.active_generations.discard(session_name)
            self.stop_events.pop(session_name, None)
            self.pending.pop(session_name, None)
            if self.current_session == session_name:
                self._update_ui_state()
            return

        if session_name in self.cancelled_sessions:
            self.active_generations.discard(session_name)
            self.stop_events.pop(session_name, None)
            self.pending.pop(session_name, None)
            if self.current_session == session_name:
                self.is_thinking = False
                self.current_ai_text = ""
                self.current_ai_bubble = None
                self._update_ui_state()
            return

        clean_text = full_text.strip()
        if clean_text:
            self.sessions[session_name].append({
                "role": "assistant",
                "content": clean_text,
                "is_tool": False,
            })
            self._save_sessions()
        
        if self.current_session == session_name:
            self.is_thinking = False
            self.current_ai_text = ""
            if self.current_ai_bubble and self.widget:
                display_text = clean_text
                if self.hide_tool_calls:
                    display_text = re.sub(r"<\|.*?\|>", "", display_text).strip()
                
                self.current_ai_bubble.setVisible(bool(display_text))
                self.current_ai_bubble.setContent(display_text, is_markdown=True, hide_tags=False)
                self._scroll_to_bottom()
            self.current_ai_bubble = None

        queue = self.pending.get(session_name)
        if queue:
            content, update_ui, is_tool, imgs = queue.popleft()
            if not queue:
                self.pending.pop(session_name, None)
            show = bool(update_ui and self.widget and self.current_session == session_name)
            self._start_user_message(content, session_name, show, is_tool, imgs)
            return

        self.active_generations.discard(session_name)
        self.stop_events.pop(session_name, None)
        if self.current_session == session_name:
            self._update_ui_state()
            if self.widget:
                self.input_field.setFocus()

    def _send_message(self):
        if self._is_busy(self.current_session):
            return
        text = self.input_field.toPlainText().strip()
        if not text and not self.pending_attachments:
            return
        self.input_field.clear()
        
        content = text
        if self.pending_attachments:
            content = [{"type": "text", "text": text}]
            for img_url in self.pending_attachments:
                content.append({"type": "image_url", "image_url": {"url": img_url}})
            self.pending_attachments = []
            self.input_field.setPlaceholderText(T("placeholder") + " (Shift+Enter for new line)")

        try:
            get_bus().emit_event("chat.user_message", session_name=self.current_session)
        except Exception:
            pass
        self._process_user_message(content, self.current_session, update_ui=True, is_tool=False)

    def _process_user_message(self, content, session_name=None, update_ui=True, is_tool=False, images=None):
        if session_name is None:
            session_name = self.current_session
        if session_name not in self.sessions:
            self.sessions[session_name] = []

        if is_tool and session_name in self.cancelled_sessions:
            return
        if not is_tool:
            self.cancelled_sessions.discard(session_name)

        if session_name in self.active_generations:
            self.pending.setdefault(session_name, deque()).append((content, update_ui, is_tool, images))
            return

        self._start_user_message(content, session_name, update_ui, is_tool, images)

    def _start_user_message(self, content, session_name, update_ui=True, is_tool=False, images=None):
        if session_name not in self.sessions:
            self.sessions[session_name] = []

        if not is_tool:
            self.tool_rounds[session_name] = 0
            self.tool_limit_notified[session_name] = False

        if images and isinstance(content, str):
            payload_content = [{"type": "text", "text": content}]
            for img_url in images:
                payload_content.append({"type": "image_url", "image_url": {"url": img_url}})
            content = payload_content

        gen_id = self.generation_ids.get(session_name, 0) + 1
        self.generation_ids[session_name] = gen_id

        show = bool(update_ui and self.widget and self.current_session == session_name)
        hide_this = self.hide_tool_calls and is_tool

        if show:
            if not hide_this:
                user_bubble = MessageBubble(content, is_user=True, is_tool=is_tool)
                self.chat_layout.addWidget(user_bubble)
            
            self.current_ai_text = ""
            self.current_ai_bubble = MessageBubble(T("thinking"), is_user=False)
            self.current_ai_bubble.bubble.setStyleSheet(
                f"QFrame {{ background-color: {color('bg3')}; "
                f"border-radius: 12px; border-bottom-left-radius: 2px; }}"
            )
            self.current_ai_bubble.label.setStyleSheet(f"background: transparent; color: {color('fg_dim')}; font-style: italic;")
            self.is_thinking = True
            self.chat_layout.addWidget(self.current_ai_bubble)
            self._scroll_to_bottom()
        elif self.current_session == session_name:
            self.current_ai_bubble = None
            self.current_ai_text = ""
            self.is_thinking = False

        self.sessions[session_name].append({"role": "user", "content": content, "is_tool": is_tool})
        self._save_sessions()

        try:
            bus = get_bus()
            if not bus.has_service("ai.generate"):
                self._on_ai_finished(f"[Error: {T('no_ai')}]", session_name, gen_id)
                return

            messages = [
                {"role": item.get("role", "user"), "content": item.get("content", "")}
                for item in self.sessions[session_name]
            ]
            
            self.active_generations.add(session_name)
            self.stop_events[session_name] = threading.Event()
            self._update_ui_state()

            threading.Thread(
                target=self._run_generation, 
                args=(messages, session_name, self.stop_events[session_name], gen_id), 
                daemon=True
            ).start()

        except Exception as e:
            self._on_ai_finished(f"[Error: {e}]", session_name, gen_id)

    def _run_generation(self, messages, session_name, stop_event, gen_id):
        def callback(token):
            if stop_event.is_set() or self.generation_ids.get(session_name) != gen_id:
                raise Exception("__cancelled__")
            self.signals.token_received.emit(token, session_name, gen_id)

        try:
            result = get_bus().call("ai.generate", messages, callback, session_name=session_name)
            if result.get("ok"):
                text = result.get("text", "")
                self.signals.finished.emit(text, session_name, gen_id)
            else:
                err = result.get("error", "")
                if "__cancelled__" in err or stop_event.is_set():
                    self.signals.finished.emit("", session_name, gen_id)
                    return
                self.signals.token_received.emit(f"\n[Error: {err}]", session_name, gen_id)
                self.signals.finished.emit(f"[Error: {err}]", session_name, gen_id)
        except Exception as e:
            if "__cancelled__" in str(e) or stop_event.is_set():
                self.signals.finished.emit("", session_name, gen_id)
                return
            self.signals.token_received.emit(f"\n[Error: {e}]", session_name, gen_id)
            self.signals.finished.emit(f"[Error: {e}]", session_name, gen_id)