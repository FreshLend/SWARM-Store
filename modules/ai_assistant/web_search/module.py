import json
import threading
import re
import html
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import importlib.util
from pathlib import Path
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QComboBox, QSpinBox, QCheckBox,
    QPushButton, QGroupBox, QMessageBox, QLabel
)
from core.base_module import BaseModule
from core.module_api import get_bus
from core.settings import get_settings
from core.i18n import tr

def T(key, **kwargs):
    return tr(key, module="web_search", **kwargs)

CONFIG_FILE = Path("config") / "web_search_config.json"
BING_RSS_URL = "https://www.bing.com/search?format=rss&q={query}"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

class SearchWebModule(BaseModule):
    BACKENDS = ["auto", "bing", "duckduckgo", "brave", "mojeek", "startpage", "yahoo", "wikipedia"]
    DDGS_BACKENDS = {"auto", "duckduckgo", "brave", "mojeek", "startpage", "yahoo", "wikipedia", "grokipedia"}

    def __init__(self):
        self.widget = None
        self.backend_combo = None
        self.max_results_spin = None
        self.auto_extract_chk = None
        self.auto_extract_count_spin = None
        self.group_settings = None
        self.group_missing = None
        self.lbl_missing_text = None
        self.lbl_backend = None
        self.lbl_max_results = None
        self.lbl_auto_extract_count = None
        self.save_btn = None
        self.settings = get_settings()
        self.backend = "auto"
        self.max_results = 1
        self.auto_extract = False
        self.auto_extract_count = 2
        self._stop_events = {}

    def on_load(self, api):
        self._load_config()
        api.event.connect(self._on_bus_event)
        self._update_system_prompt()
        try:
            get_bus().call("chat.register_tool_pattern", r"<\|(?:SEARCH|FETCH):\s*.*?\|>")
        except Exception:
            pass

    def _normalize_backend(self, backend):
        backend = (backend or "auto").strip().lower()
        if backend not in self.BACKENDS:
            return "auto"
        return backend

    def _load_config(self):
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                self.backend = self._normalize_backend(data.get("backend", "auto"))
                self.max_results = data.get("max_results", 1)
                self.auto_extract = data.get("auto_extract", False)
                self.auto_extract_count = data.get("auto_extract_count", 2)
            except Exception:
                pass

    def _save_config(self):
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "backend": self.backend,
            "max_results": self.max_results,
            "auto_extract": self.auto_extract,
            "auto_extract_count": self.auto_extract_count
        }
        CONFIG_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def _update_system_prompt(self):
        if importlib.util.find_spec("ddgs") is None:
            get_bus().call("ai.remove_system_prompt", "web_search")
            return
        prompt = (
            f"{T('sys_prompt_intro')}\n"
            f"{T('sys_prompt_search_syntax')}\n"
            f"{T('sys_prompt_search_args', count=self.max_results)}\n"
            f"{T('sys_prompt_fetch_syntax')}\n"
            f"{T('sys_prompt_fetch_args')}\n"
            f"{T('sys_prompt_hint')}\n"
            f"{T('sys_prompt_engine', backend=self.backend, count=self.max_results)}\n"
        )
        if self.auto_extract:
            prompt += f"{T('sys_prompt_auto_extract', count=self.auto_extract_count)}\n"
        get_bus().call("ai.add_system_prompt", "web_search", prompt)

    def _on_bus_event(self, name, payload):
        session_name = payload.get("session_name", "Default")

        if name == "chat.user_message":
            old_event = self._stop_events.get(session_name)
            if old_event is not None:
                old_event.set()
            self._stop_events[session_name] = threading.Event()
            return

        if name == "chat.stop_generation":
            stop_event = self._stop_events.get(session_name)
            if stop_event is not None:
                stop_event.set()
            return

        if name == "ai.generation_done":
            text = payload.get("text", "")
            self._process_commands(text, session_name)

    def _bing_search(self, query, max_results=None):
        limit = max_results or self.max_results
        url = BING_RSS_URL.format(query=urllib.parse.quote_plus(query))
        req = urllib.request.Request(url, headers=HTTP_HEADERS)
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        root = ET.fromstring(data)
        items = root.findall(".//item")
        results = []
        for item in items:
            title = (item.findtext("title") or "").strip()
            href = (item.findtext("link") or "").strip()
            body = (item.findtext("description") or "").strip()
            if href:
                results.append({"title": title, "href": href, "body": body})
            if len(results) >= limit:
                break
        if not results:
            raise RuntimeError("No results found.")
        return results

    def _ddgs_search(self, query, max_results=None):
        from ddgs import DDGS
        backend = self.backend if self.backend in self.DDGS_BACKENDS else "auto"
        region = "ru-ru" if re.search(r"[а-яА-ЯёЁ]", query) else "us-en"
        return DDGS().text(
            query,
            max_results=max_results or self.max_results,
            backend=backend,
            region=region
        )

    def _extract_text(self, url):
        errors = []
        if importlib.util.find_spec("ddgs") is not None:
            try:
                from ddgs import DDGS
                extracted = DDGS().extract(url, fmt="text_markdown")
                content = extracted.get("content", "")
                if content:
                    return content
            except Exception as e:
                errors.append(str(e))
        req = urllib.request.Request(url, headers=HTTP_HEADERS)
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        raw = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
        raw = re.sub(r"(?i)</?(?:p|div|br|li|tr|h[1-6])[^>]*>", "\n", raw)
        raw = re.sub(r"(?s)<[^>]+>", " ", raw)
        raw = html.unescape(raw)
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n\s*\n+", "\n", raw)
        text = raw.strip()
        if not text:
            raise RuntimeError("; ".join(errors) or "No content found.")
        return text

    @staticmethod
    def _parse_call(body):
        parts = body.split("|")
        target = parts[0].strip()
        opts = {}
        for part in parts[1:]:
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            key = key.strip().lower()
            value = value.strip()
            if key in ("count", "offset", "limit"):
                try:
                    opts[key] = int(value)
                except ValueError:
                    continue
            elif key in ("keywords", "keyword", "q"):
                opts["keywords"] = value
        return target, opts

    def _format_fetch(self, url, text, opts):
        keywords = (opts.get("keywords") or "").strip()
        offset = max(0, opts.get("offset", 0))
        count = opts.get("count") or opts.get("limit")

        if keywords:
            terms = [part.strip().lower() for part in keywords.split(",") if part.strip()]
            if not terms:
                terms = [keywords.lower()]
            lines = text.splitlines()
            blocks = []
            last = -1
            for idx, line in enumerate(lines):
                low = line.lower()
                if not any(term in low for term in terms):
                    continue
                start = max(0, idx - 1)
                end = min(len(lines), idx + 2)
                if start <= last:
                    start = last + 1
                if start >= end:
                    continue
                chunk_lines = []
                for n in range(start, end):
                    content = lines[n].strip()
                    if len(content) > 400:
                        content = content[:400] + "..."
                    if content:
                        chunk_lines.append(f"{n + 1}: {content}")
                if not chunk_lines:
                    continue
                blocks.append("\n".join(chunk_lines))
                last = end - 1

            limit = max(1, count or 5)
            total = len(blocks)
            if not total:
                return f"`[Fetched Content for '{url}']` matching '{keywords}':\nNo matches found."
            if offset >= total:
                return (
                    f"`[Fetched Content for '{url}']` matching '{keywords}':\n"
                    f"offset {offset} is beyond {total} matches."
                )
            selected = blocks[offset:offset + limit]
            header = (
                f"`[Fetched Content for '{url}']` matching '{keywords}' "
                f"(matches {offset + 1}-{offset + len(selected)} of {total}):\n"
            )
            return header + "\n\n".join(selected)

        limit = max(1, count or 3000)
        total = len(text)
        if offset >= total:
            return (
                f"`[Fetched Content for '{url}']`:\n"
                f"offset {offset} is beyond page length {total}."
            )
        chunk = text[offset:offset + limit]
        return (
            f"`[Fetched Content for '{url}']` "
            f"(chars {offset}-{offset + len(chunk)} of {total}):\n{chunk}"
        )

    def _process_commands(self, text, session_name):
        search_pattern = r"<\|SEARCH:\s*(.*?)\s*\|>"
        fetch_pattern = r"<\|FETCH:\s*(.*?)\s*\|>"
        searches = re.findall(search_pattern, text)
        fetches = re.findall(fetch_pattern, text)
        if not searches and not fetches:
            return

        stop_event = self._stop_events.get(session_name)
        if stop_event is None:
            stop_event = threading.Event()
            self._stop_events[session_name] = stop_event
        if stop_event.is_set():
            return

        results = []
        lock = threading.Lock()

        def process_search(query, count, offset):
            if stop_event.is_set():
                return
            try:
                search_results = []
                errors = []
                needed = offset + count
                if self.backend != "bing":
                    try:
                        search_results = self._ddgs_search(query, needed)
                    except Exception as e:
                        errors.append(str(e))
                if not search_results and not stop_event.is_set():
                    try:
                        search_results = self._bing_search(query, needed)
                    except Exception as e:
                        errors.append(str(e))
                if stop_event.is_set():
                    return
                if not search_results:
                    raise RuntimeError("; ".join(errors) or "No results found.")

                page = search_results[offset:offset + count]
                if not page:
                    raise RuntimeError(f"No results at offset {offset}.")
                output = (
                    f"`[Search Results for '{query}']` "
                    f"(results {offset + 1}-{offset + len(page)} of {len(search_results)}):\n"
                )
                for i, res in enumerate(page, offset + 1):
                    output += f"{i}. {res.get('title')}\n   {res.get('href')}\n   {res.get('body')}\n\n"
                if self.auto_extract:
                    for res in page[:self.auto_extract_count]:
                        if stop_event.is_set():
                            return
                        url = res.get("href")
                        if url:
                            try:
                                extracted = self._extract_text(url)
                                output += f"`[Fetched Content for '{url}']`:\n{extracted[:2000]}\n\n"
                            except Exception:
                                pass
                with lock:
                    if not stop_event.is_set():
                        results.append(output)
            except Exception as e:
                if not stop_event.is_set():
                    with lock:
                        results.append(f"`[Search Error for '{query}']`:\n{str(e)}")

        def process_fetch(url, opts):
            if stop_event.is_set():
                return
            try:
                extracted = self._extract_text(url)
                if stop_event.is_set():
                    return
                output = self._format_fetch(url, extracted, opts)
                with lock:
                    if not stop_event.is_set():
                        results.append(output)
            except Exception as e:
                if not stop_event.is_set():
                    with lock:
                        results.append(f"`[Fetch Error for '{url}']`:\n{str(e)}")

        threads = []
        get_bus().emit_event("chat.tool_started", session_name=session_name)
        for body in searches:
            query, opts = self._parse_call(body)
            if not query:
                continue
            count = max(1, min(opts.get("count", self.max_results) or self.max_results, 20))
            offset = max(0, min(opts.get("offset", 0), 100))
            t = threading.Thread(target=process_search, args=(query, count, offset))
            t.start()
            threads.append(t)
        for body in fetches:
            url, opts = self._parse_call(body)
            if not url:
                continue
            t = threading.Thread(target=process_fetch, args=(url, opts))
            t.start()
            threads.append(t)

        def wait_and_send():
            for t in threads:
                t.join()
            try:
                if not stop_event.is_set() and results:
                    combined = "\n\n".join(results)
                    get_bus().emit_event(
                        "chat.inject_message",
                        text=combined,
                        session_name=session_name,
                        is_tool=True
                    )
            finally:
                get_bus().emit_event("chat.tool_finished", session_name=session_name)

        threading.Thread(target=wait_and_send, daemon=True).start()

    def create_widget(self) -> QWidget:
        self.widget = QWidget()
        layout = QVBoxLayout(self.widget)

        missing = []
        if importlib.util.find_spec("ddgs") is None:
            missing.append("ddgs")

        if missing:
            self.group_missing = QGroupBox(T("missing_deps"))
            bl = QVBoxLayout(self.group_missing)
            self.lbl_missing_text = QLabel(T("missing_deps_text"))
            bl.addWidget(self.lbl_missing_text)
            for m in missing:
                bl.addWidget(QLabel(f"• {m}"))
            cmd_label = QLabel(f"pip install {' '.join(missing)}")
            cmd_label.setStyleSheet("background: #333; padding: 8px; font-family: Consolas;")
            bl.addWidget(cmd_label)
            layout.addWidget(self.group_missing)
            layout.addStretch()
            return self.widget

        self.group_settings = QGroupBox(T("settings"))
        form = QFormLayout(self.group_settings)

        self.backend_combo = QComboBox()
        self.backend_combo.addItems(self.BACKENDS)
        self.backend_combo.setCurrentText(self.backend)
        self.lbl_backend = QLabel(T("backend"))
        form.addRow(self.lbl_backend, self.backend_combo)

        self.max_results_spin = QSpinBox()
        self.max_results_spin.setRange(1, 20)
        self.max_results_spin.setValue(self.max_results)
        self.lbl_max_results = QLabel(T("max_results"))
        form.addRow(self.lbl_max_results, self.max_results_spin)

        self.auto_extract_chk = QCheckBox(T("auto_extract"))
        self.auto_extract_chk.setChecked(self.auto_extract)
        form.addRow(self.auto_extract_chk)

        self.auto_extract_count_spin = QSpinBox()
        self.auto_extract_count_spin.setRange(1, 10)
        self.auto_extract_count_spin.setValue(self.auto_extract_count)
        self.auto_extract_count_spin.setEnabled(self.auto_extract)
        self.auto_extract_chk.toggled.connect(self.auto_extract_count_spin.setEnabled)
        self.lbl_auto_extract_count = QLabel(T("auto_extract_count"))
        form.addRow(self.lbl_auto_extract_count, self.auto_extract_count_spin)

        layout.addWidget(self.group_settings)

        self.save_btn = QPushButton(T("save"))
        self.save_btn.clicked.connect(self._save)
        layout.addWidget(self.save_btn)
        layout.addStretch()
        return self.widget

    def _save(self):
        self.backend = self._normalize_backend(self.backend_combo.currentText())
        self.max_results = self.max_results_spin.value()
        self.auto_extract = self.auto_extract_chk.isChecked()
        self.auto_extract_count = self.auto_extract_count_spin.value()
        self._save_config()
        self._update_system_prompt()
        QMessageBox.information(self.widget, T("settings"), T("saved"))

    def retranslate(self):
        if not self.widget:
            return
        if self.group_missing:
            self.group_missing.setTitle(T("missing_deps"))
            self.lbl_missing_text.setText(T("missing_deps_text"))
        if self.group_settings:
            self.group_settings.setTitle(T("settings"))
        if self.lbl_backend:
            self.lbl_backend.setText(T("backend"))
        if self.lbl_max_results:
            self.lbl_max_results.setText(T("max_results"))
        if self.auto_extract_chk:
            self.auto_extract_chk.setText(T("auto_extract"))
        if self.lbl_auto_extract_count:
            self.lbl_auto_extract_count.setText(T("auto_extract_count"))
        if self.save_btn:
            self.save_btn.setText(T("save"))
        self._update_system_prompt()

    def on_shutdown(self):
        for stop_event in self._stop_events.values():
            stop_event.set()
        try:
            get_bus().call("ai.remove_system_prompt", "web_search")
            get_bus().call("chat.unregister_tool_pattern", r"<\|(?:SEARCH|FETCH):\s*.*?\|>")
        except Exception:
            pass