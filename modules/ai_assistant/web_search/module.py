import asyncio
import importlib.util
import json
import re
import threading
import urllib.parse
import html
import requests
from pathlib import Path
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QComboBox, QSpinBox, QCheckBox,
    QPushButton, QGroupBox, QMessageBox, QLabel, QLineEdit
)
from core.base_module import BaseModule
from core.module_api import get_bus
from core.settings import get_settings
from core.i18n import tr

def T(key, **kwargs):
    return tr(key, module="web_search", **kwargs)

CONFIG_FILE = Path("config") / "web_search_config.json"
_TAG_RE = re.compile(r"<\|(SEARCH|FETCH):(.*?)\|>", re.S)

class SearchWebModule(BaseModule):
    MAX_TOOL_ROUNDS = 5

    def __init__(self):
        self.widget = None
        self.backend_combo = None
        self.searxng_url_input = None
        self.engine_combo = None
        self.max_results_spin = None
        self.auto_extract_chk = None
        self.auto_extract_count_spin = None
        self.group_settings = None
        self.group_missing = None
        self.lbl_missing_text = None
        self.lbl_backend = None
        self.lbl_searxng_url = None
        self.lbl_engine = None
        self.lbl_max_results = None
        self.lbl_auto_extract_count = None
        self.save_btn = None
        self.settings = get_settings()
        
        self.backend = "SearXNG"
        self.searxng_url = "http://localhost:8080"
        self.engine = "DuckDuckGo"
        self.max_results = 5
        self.auto_extract = False
        self.auto_extract_count = 2
        
        self._stop_events = {}
        self._rounds = {}
        self._limit_notified = {}

    def on_load(self, api):
        self._load_config()
        api.event.connect(self._on_bus_event)
        self._update_system_prompt()

    def on_shutdown(self):
        for stop_event in list(self._stop_events.values()):
            try:
                stop_event.set()
            except Exception:
                pass
        self._stop_events.clear()
        self._rounds.clear()
        self._limit_notified.clear()
        try:
            get_bus().call("ai.remove_system_prompt", "web_search")
        except Exception:
            pass

    def on_unload(self, api):
        self.on_shutdown()

    def _has_patchright(self):
        return importlib.util.find_spec("patchright") is not None

    def _load_config(self):
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                self.backend = data.get("backend", "SearXNG")
                self.searxng_url = data.get("searxng_url", "http://localhost:8080")
                self.engine = data.get("engine", "DuckDuckGo")
                self.max_results = int(data.get("max_results", 5))
                self.auto_extract = bool(data.get("auto_extract", False))
                self.auto_extract_count = int(data.get("auto_extract_count", 2))
            except Exception:
                pass

    def _save_config(self):
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "backend": self.backend,
            "searxng_url": self.searxng_url,
            "engine": self.engine,
            "max_results": self.max_results,
            "auto_extract": self.auto_extract,
            "auto_extract_count": self.auto_extract_count,
        }
        CONFIG_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def _update_system_prompt(self):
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
        try:
            get_bus().call("ai.add_system_prompt", "web_search", prompt)
        except Exception:
            pass

    def _on_bus_event(self, name, payload):
        session_name = payload.get("session_name", "Default")
        if name == "chat.user_message":
            old_event = self._stop_events.get(session_name)
            if old_event is not None:
                old_event.set()
            self._stop_events[session_name] = threading.Event()
            self._rounds[session_name] = 0
            self._limit_notified[session_name] = False
            return
        if name == "chat.stop_generation":
            stop_event = self._stop_events.get(session_name)
            if stop_event is not None:
                stop_event.set()
            return
        if name == "module.loaded":
            self._update_system_prompt()
            return
        if name == "ai.generation_done":
            self._handle_generation(payload.get("text", ""), session_name)
            return

    def _handle_generation(self, text, session_name):
        if not text:
            return
        matches = _TAG_RE.findall(text)
        if not matches:
            return
        stop_event = self._stop_events.get(session_name)
        if stop_event is None:
            stop_event = threading.Event()
            self._stop_events[session_name] = stop_event
        if stop_event.is_set():
            return
        rounds = self._rounds.get(session_name, 0)
        if rounds >= self.MAX_TOOL_ROUNDS:
            if not self._limit_notified.get(session_name):
                self._limit_notified[session_name] = True
                get_bus().emit_event(
                    "chat.inject_message",
                    content="`[Web Search]`:\nTool round limit reached. Do not call SEARCH or FETCH again in this turn.",
                    is_tool=True,
                    session_name=session_name,
                )
            return
        self._rounds[session_name] = rounds + 1
        calls = [(kind, body.strip()) for kind, body in matches if body.strip()]
        if not calls:
            return
        threading.Thread(
            target=self._run_tool_round,
            args=(calls, session_name, stop_event),
            daemon=True,
            name=f"web-search-{session_name}",
        ).start()

    def _run_tool_round(self, calls, session_name, stop_event):
        if not calls:
            return

        try:
            get_bus().emit_event("chat.tool_started", session_name=session_name)
        except Exception:
            pass

        results = []
        for kind, body in calls:
            if stop_event.is_set():
                break
            try:
                if kind == "SEARCH":
                    result = self._execute_search(body, session_name, stop_event)
                else:
                    result = self._execute_fetch(body, session_name, stop_event)
                results.append(result)
            except Exception as exc:
                results.append(f"`[{kind} Error]`:\n{exc}")

        if results and not stop_event.is_set():
            combined = "\n\n".join(results)
            try:
                get_bus().emit_event(
                    "chat.inject_message",
                    content=combined,
                    is_tool=True,
                    session_name=session_name,
                )
            except Exception:
                pass

        try:
            get_bus().emit_event("chat.tool_finished", session_name=session_name)
        except Exception:
            pass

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

    # --- SearXNG Methods ---
    def _searxng_search(self, query, count):
        url = f"{self.searxng_url.rstrip('/')}/search"
        params = {"q": query, "format": "json"}
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            results = []
            for item in data.get("results", [])[:count]:
                results.append({
                    "title": item.get("title", ""),
                    "href": item.get("url", ""),
                    "body": item.get("content", "")
                })
            return results
        except requests.exceptions.ConnectionError:
            raise RuntimeError(f"Не удалось подключиться к SearXNG по адресу {self.searxng_url}. Убедитесь, что контейнер запущен.")
        except Exception as e:
            raise RuntimeError(f"Ошибка SearXNG: {e}")

    def _searxng_fetch(self, url):
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            raw = resp.text
            raw = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
            raw = re.sub(r"(?i)</?(?:p|div|br|li|tr|h[1-6])[^>]*>", "\n", raw)
            raw = re.sub(r"(?s)<[^>]+>", " ", raw)
            raw = html.unescape(raw)
            raw = re.sub(r"[ \t]+", " ", raw)
            raw = re.sub(r"\n\s*\n+", "\n", raw)
            return raw.strip()
        except Exception as e:
            raise RuntimeError(f"Ошибка загрузки страницы: {e}")

    # --- Patchright Methods ---
    async def _async_search(self, query, count, stop_event):
        from patchright.async_api import async_playwright
        engine = self.engine
        if engine == "Google":
            url = f"https://www.google.com/search?q={urllib.parse.quote_plus(query)}&hl=en"
            item_sel = "div.MjjYud, div.g"
            title_sel = "h3"
            link_sel = "a"
            snippet_sel = "div.VwiC3b, div.IsZvec"
        elif engine == "Yandex":
            url = f"https://yandex.ru/search/?text={urllib.parse.quote_plus(query)}"
            item_sel = "li.serp-item"
            title_sel = "h2"
            link_sel = "a"
            snippet_sel = "div.TextContainer"
        else:
            url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(query)}"
            item_sel = ".result, .web-result"
            title_sel = ".result__a"
            link_sel = ".result__a"
            snippet_sel = ".result__snippet"

        results = []
        async with async_playwright() as p:
            user_data_dir = Path("config") / "web_search_profile"
            user_data_dir.mkdir(parents=True, exist_ok=True)
            
            try:
                context = await p.chromium.launch_persistent_context(
                    user_data_dir=str(user_data_dir),
                    channel="chrome",
                    headless=False,
                    no_viewport=True,
                    args=["--window-position=-32000,-32000", "--mute-audio"]
                )
            except Exception:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context()

            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(url, timeout=30000, wait_until="domcontentloaded")
                await page.wait_for_timeout(1500)
                
                if stop_event.is_set():
                    return []
                
                items = await page.query_selector_all(item_sel)
                for item in items[:count]:
                    if stop_event.is_set():
                        break
                    title_el = await item.query_selector(title_sel)
                    if not title_el:
                        continue
                    title = (await title_el.inner_text()).strip()
                    
                    link_el = await item.query_selector(link_sel)
                    if not link_el:
                        continue
                    href = await link_el.get_attribute("href")
                    if not href:
                        continue
                    
                    if href.startswith("/url?q="):
                        href = urllib.parse.unquote(href.split("/url?q=")[1].split("&")[0])
                    elif href.startswith("/l/?uddg="):
                        href = urllib.parse.unquote(href.split("uddg=")[1].split("&")[0])
                    elif href.startswith("//"):
                        href = "https:" + href

                    snippet_el = await item.query_selector(snippet_sel)
                    snippet = (await snippet_el.inner_text()).strip() if snippet_el else ""
                    results.append({"title": title, "href": href, "body": snippet})
            except Exception as e:
                print(f"Search error ({engine}): {e}")
            finally:
                await context.close()
        return results

    async def _async_fetch(self, url, stop_event):
        from patchright.async_api import async_playwright
        async with async_playwright() as p:
            user_data_dir = Path("config") / "web_search_profile"
            user_data_dir.mkdir(parents=True, exist_ok=True)
            
            try:
                context = await p.chromium.launch_persistent_context(
                    user_data_dir=str(user_data_dir),
                    channel="chrome",
                    headless=False,
                    no_viewport=True,
                    args=["--window-position=-32000,-32000", "--mute-audio"]
                )
            except Exception:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context()

            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(url, timeout=30000, wait_until="domcontentloaded")
                if stop_event.is_set():
                    return ""
                
                try:
                    await page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
                    
                text = await page.inner_text("body")
                return text.strip()
            finally:
                await context.close()

    # --- Core Execution ---
    def _execute_search(self, body, session_name, stop_event=None):
        query, opts = self._parse_call(body)
        if not query:
            return "`[Search Error]`:\nEmpty query."
        if stop_event is not None and stop_event.is_set():
            return "Search cancelled."
        count = max(1, min(opts.get("count", self.max_results) or self.max_results, 20))
        
        try:
            if self.backend == "SearXNG":
                results = self._searxng_search(query, count)
            else:
                results = asyncio.run(self._async_search(query, count, stop_event))
                
            if not results:
                return f"`[Search Results for '{query}']`:\nNo results found."
            output = f"`[Search Results for '{query}']`:\n"
            for i, r in enumerate(results, 1):
                output += f"{i}. {r['title']}\n   {r['href']}\n   {r['body']}\n\n"
                
            if self.auto_extract:
                for r in results[:self.auto_extract_count]:
                    if stop_event is not None and stop_event.is_set():
                        break
                    try:
                        if self.backend == "SearXNG":
                            text = self._searxng_fetch(r["href"])
                        else:
                            text = asyncio.run(self._async_fetch(r["href"], stop_event))
                        output += f"`[Fetched Content for '{r['href']}']`:\n{text[:2000]}\n\n"
                    except Exception:
                        pass
            return output
        except Exception as exc:
            return f"`[Search Error for '{query}']`:\n{exc}"

    def _execute_fetch(self, body, session_name, stop_event=None):
        url, opts = self._parse_call(body)
        if not url:
            return "`[Fetch Error]`:\nEmpty URL."
        if stop_event is not None and stop_event.is_set():
            return "Fetch cancelled."
        try:
            if self.backend == "SearXNG":
                text = self._searxng_fetch(url)
            else:
                text = asyncio.run(self._async_fetch(url, stop_event))
                
            if not text:
                return f"`[Fetch Error for '{url}']`:\nNo content found."
                
            keywords = opts.get("keywords", "").strip()
            if keywords:
                terms = [t.strip().lower() for t in keywords.split(",") if t.strip()]
                lines = text.splitlines()
                matches = []
                for i, line in enumerate(lines):
                    if any(t in line.lower() for t in terms):
                        start = max(0, i - 1)
                        end = min(len(lines), i + 2)
                        block = "\n".join(f"{j+1}: {lines[j].strip()}" for j in range(start, end) if lines[j].strip())
                        if block:
                            matches.append(block)
                if not matches:
                    return f"`[Fetched Content for '{url}']` matching '{keywords}':\nNo matches found."
                return f"`[Fetched Content for '{url}']` matching '{keywords}':\n" + "\n\n".join(matches[:5])
            limit = opts.get("count", 3000)
            return f"`[Fetched Content for '{url}']` (chars 0-{min(limit, len(text))} of {len(text)}):\n{text[:limit]}"
        except Exception as exc:
            return f"`[Fetch Error for '{url}']`:\n{exc}"

    # --- UI ---
    def create_widget(self) -> QWidget:
        self.widget = QWidget()
        layout = QVBoxLayout(self.widget)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        if not self._has_patchright():
            self.group_missing = QGroupBox(T("optional_deps"))
            bl = QVBoxLayout(self.group_missing)
            self.lbl_missing_text = QLabel(T("optional_deps_text"))
            self.lbl_missing_text.setWordWrap(True)
            bl.addWidget(self.lbl_missing_text)
            bl.addWidget(QLabel("\u2022 patchright"))
            cmd_label = QLabel("pip install patchright && patchright install chromium")
            cmd_label.setStyleSheet("background: #333; padding: 8px; font-family: Consolas;")
            cmd_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            bl.addWidget(cmd_label)
            layout.addWidget(self.group_missing)

        self.group_settings = QGroupBox(T("settings"))
        form = QFormLayout(self.group_settings)
        
        self.backend_combo = QComboBox()
        self.backend_combo.addItems(["SearXNG", "Patchright"])
        self.backend_combo.setCurrentText(self.backend)
        self.backend_combo.currentTextChanged.connect(self._on_backend_changed)
        self.lbl_backend = QLabel(T("backend"))
        form.addRow(self.lbl_backend, self.backend_combo)

        self.searxng_url_input = QLineEdit(self.searxng_url)
        self.searxng_url_input.setPlaceholderText("http://localhost:8080")
        self.lbl_searxng_url = QLabel(T("searxng_url"))
        form.addRow(self.lbl_searxng_url, self.searxng_url_input)

        self.engine_combo = QComboBox()
        self.engine_combo.addItems(["DuckDuckGo", "Google", "Yandex"])
        self.engine_combo.setCurrentText(self.engine)
        self.lbl_engine = QLabel(T("engine"))
        form.addRow(self.lbl_engine, self.engine_combo)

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
        
        self._on_backend_changed(self.backend)
        return self.widget

    def _on_backend_changed(self, backend):
        is_searxng = backend == "SearXNG"
        self.lbl_searxng_url.setVisible(is_searxng)
        self.searxng_url_input.setVisible(is_searxng)
        self.lbl_engine.setVisible(not is_searxng)
        self.engine_combo.setVisible(not is_searxng)

    def _save(self):
        self.backend = self.backend_combo.currentText()
        self.searxng_url = self.searxng_url_input.text().strip() or "http://localhost:8080"
        self.engine = self.engine_combo.currentText()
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
            self.group_missing.setTitle(T("optional_deps"))
            self.lbl_missing_text.setText(T("optional_deps_text"))
        if self.group_settings:
            self.group_settings.setTitle(T("settings"))
            self.lbl_backend.setText(T("backend"))
            self.lbl_searxng_url.setText(T("searxng_url"))
            self.lbl_engine.setText(T("engine"))
            self.lbl_max_results.setText(T("max_results"))
            self.auto_extract_chk.setText(T("auto_extract"))
            self.lbl_auto_extract_count.setText(T("auto_extract_count"))
            self.save_btn.setText(T("save"))
        self._update_system_prompt()