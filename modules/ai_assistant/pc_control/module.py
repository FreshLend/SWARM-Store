import json
import os
import platform
import subprocess
import signal
import html
import re
import threading
from pathlib import Path
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QGroupBox,
    QFormLayout, QCheckBox, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView, QMessageBox, QComboBox, QPlainTextEdit, QTabWidget
)
from core.base_module import BaseModule
from core.module_api import get_bus
from core.settings import get_settings
from core.i18n import tr

_ANSI_RE = re.compile(
    r"\x1B(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1B\\)|[@-Z\\-_])"
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FETCH_RE = re.compile(r"\b(?:fastfetch|neofetch|pfetch|screenfetch)\b", re.I)
_HOST_RE = re.compile(r"^[\w.\-]+@[\w.\-]+$", re.M)
_BULLETS_RE = re.compile(r"^●(?:\s*●)+$", re.M)
_DATA_LINE_RE = re.compile(
    r"^(?:[\w.\-]+@[\w.\-]+|OS|Host|Kernel|Uptime|Packages|Shell|Resolution|DE|WM|"
    r"Theme|Icons|Cursor|Font|Terminal|Terminal Font|CPU|GPU|Memory|Swap|Disk|"
    r"Local IP|Locale|Battery|Power|Processes|Users|Bios|Board|Chassis|Boot|Init)\b",
    re.I | re.M,
)
_TAG_RE = re.compile(r"<\|EXEC:(.*?)\|>", re.S)

def _strip_ansi(text):
    if not text:
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _ANSI_RE.sub("", text)
    return _CTRL_RE.sub("", text)

def _is_logo_line(line):
    chars = [c for c in line if not c.isspace()]
    if len(chars) < 3:
        return False
    special = 0
    for c in chars:
        code = ord(c)
        if (
            0x2800 <= code <= 0x28FF
            or 0x2580 <= code <= 0x259F
            or 0x2500 <= code <= 0x257F
        ):
            special += 1
    return special / len(chars) >= 0.45

def _is_banner_line(line):
    stripped = line.strip()
    if not stripped:
        return False
    if _DATA_LINE_RE.match(stripped):
        return True
    if _BULLETS_RE.fullmatch(stripped):
        return True
    return _is_logo_line(stripped)

def _has_shell_banner(text):
    if not text:
        return False
    text = _strip_ansi(text)
    if _HOST_RE.search(text) and _DATA_LINE_RE.search(text):
        return True
    return bool(_BULLETS_RE.search(text) and len(_DATA_LINE_RE.findall(text)) >= 3)

def _clean_shell_output(text, command=""):
    if not text:
        return text
    text = _strip_ansi(text)
    if _FETCH_RE.search(command or ""):
        return text.strip()
    if _has_shell_banner(text):
        lines = text.split("\n")
        limit = min(len(lines), 40)
        indices = [i for i in range(limit) if _is_banner_line(lines[i])]
        if indices:
            end = max(indices)
            lines = lines[end + 1:]
            while lines and not lines[0].strip():
                lines.pop(0)
            text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()

def T(key, **kwargs):
    return tr(key, module="pc_control", **kwargs)

CONFIG_FILE = Path("config") / "pc_commands.json"
SECURITY_FILE = Path("config") / "pc_security.json"

DEFAULT_BLACKLIST = [
    r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/|~|\*|/\*|--no-preserve-root)",
    r"\brm\s+(?:-[a-z]+\s+)+(?:/|~|\*|/\*)",
    r"\brm\s+-rf\s+--no-preserve-root",
    r"\bmkfs(?:\.\w+)?\b",
    r"\bmke2fs\b",
    r"\bwipefs\b",
    r"\b(?:fdisk|sfdisk|parted|sgdisk)\b.*(?:rm|delete|mklabel|mkpart)",
    r"\bdd\s+if=",
    r">\s*/dev/(?:sd|nvme|hd)",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bpoweroff\b",
    r"\bhalt\b",
    r"\binit\s+[06]\b",
    r"\bsystemctl\s+(?:poweroff|reboot|halt|suspend|hibernate|kexec)\b",
    r"\bkill(?:all)?\s+-9\s+1\b",
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
    r"\bchmod\s+-R\s+777\s+/",
    r"\bchmod\s+000\s+/",
    r"\bchown\s+-R\s+\S+\s+/\s*$",
    r"\bmv\s+/\*\s+/dev/null",
    r"\bfind\s+/\s+.*-delete",
    r"\bformat\s+[a-zA-Z]:",
    r"\bdiskpart\b",
    r"\bdel\s+/[fsq]\b.*\s[a-zA-Z]:\\",
    r"\b(?:rd|rmdir)\s+/s\s+/q\s+[a-zA-Z]:\\",
    r"\bformat-volume\b",
    r"\bclear-disk\b",
    r"\binitialize-disk\b",
    r"\bremove-partition\b",
    r"\bbcdedit\b",
    r"\bvssadmin\s+delete\s+shadows",
    r"\bwbadmin\s+delete\b",
    r"\bcipher\s+/w",
    r"\btakeown\s+/f",
    r"\bicacls\s+[a-zA-Z]:\\",
    r"\bcacls\s+[a-zA-Z]:\\",
    r"\breg\s+delete\s+(?:HKLM|HKCU)",
    r"\breg\s+add\s+(?:HKLM|HKCU)",
    r"\bnet\s+user\b.*\s+/delete\b",
    r"\bnet\s+localgroup\s+administrators\b.*\s+/add\b",
    r"\bsc\s+delete\b",
    r"\bschtasks\s+/delete\b",
    r"\bset-mppreference\b.*-disable",
    r"\bset-executionpolicy\b.*(?:unrestricted|bypass)",
    r"\bremove-item\b.*(?:-recurse|-force).*\s[a-zA-Z]:\\",
    r"\b(?:stop|disable)-computer\b",
    r"\brestart-computer\b",
    r"\bdiskutil\s+(?:erase|secureerase|apfs\s+delete|reformat)",
    r"\bcsrutil\s+disable\b",
    r"\bspctl\s+--master-disable",
    r"\bnvram\s+-c\b",
    r"\bkillall\s+-9\s+(?:windowserver|kernel_task|launchd)\b",
    r"\bcurl\b.*\|\s*(?:ba|z|k)?sh\b",
    r"\bwget\b.*\|\s*(?:ba|z|k)?sh\b",
    r"\b(?:powershell|pwsh)\b.*(?:-enc|-encodedcommand)",
    r"\b(?:powershell|pwsh)\b.*downloadstring",
    r"\b(?:invoke-expression|iex)\b",
    r"\bwmic\s+(?:diskdrive|logicaldisk)\b.*(?:format|delete)",
    r"\bdate\s+-s\b",
    r"\bhwclock\s+--set\b",
    r"\btimedatectl\s+set-time\b",
    r"\bipconfig\s+/release\b",
]

DEFAULT_WHITELIST = [
    r"^echo\b",
    r"^dir\b",
    r"^ls\b",
    r"^pwd$",
    r"^cat\b",
    r"^type\b",
    r"^more\b",
    r"^findstr\b",
    r"^where\b",
    r"^whoami\b",
    r"^hostname$",
    r"^uname\b",
    r"^date(?:\s|$)",
    r"^uptime\b",
    r"^ver$",
    r"^vol\b",
    r"^systeminfo\b",
    r"^ipconfig\b",
    r"^ifconfig(?:\s+-a)?$",
    r"^ping\b",
    r"^tracert\b",
    r"^traceroute\b",
    r"^nslookup\b",
    r"^dig\b",
    r"^getmac\b",
    r"^arp\b",
    r"^route\s+print\b",
    r"^netstat\b",
    r"^ss\b",
    r"^tasklist\b",
    r"^ps\b",
    r"^pgrep\b",
    r"^top\s+-l\s+1\b",
    r"^df\b",
    r"^du\b",
    r"^free\b",
    r"^lsblk\b",
    r"^lscpu\b",
    r"^lsmem\b",
    r"^lspci\b",
    r"^lsusb\b",
    r"^sw_vers\b",
    r"^system_profiler\b",
    r"^diskutil\s+list\b",
    r"^launchctl\s+list\b",
    r"^journalctl\b",
    r"^dmesg\b",
    r"^systemctl\s+status\b",
    r"^git\s+(?:status|log|diff|show|branch)\b",
    r"^pip\s+list\b",
    r"^npm\s+list\b",
    r"^node\s+--version\b",
    r"^python(?:3)?\s+--version\b",
    r"^powershell(?:\.exe)?(?:\s+-[\w-]+)*\s+.*\b(?:get|test|measure|select|format|resolve|convertto|where|sort|group|compare)-[a-z]+\b",
    r"^start\s+(?:notepad|calc|mspaint|explorer|control|charmap)(?:\.exe)?(?:\s|$)",
    r"^(?:notepad|calc|mspaint|explorer|control|charmap)(?:\.exe)?$",
    r"^open\s+(?:-a\s+)?(?:/Applications/|~/)[^\s]+$",
]

class PCControlModule(BaseModule):
    MAX_TOOL_ROUNDS = 5

    def __init__(self):
        self.widget = None
        self.allow_exec_chk = None
        self.mode_box = None
        self.blacklist_edit = None
        self.whitelist_edit = None
        self.cmd_table = None
        self.lbl_status = None
        self.settings = get_settings()
        self.custom_cmds = []
        self.blacklist = []
        self.whitelist = []
        self.security_mode = "blacklist"
        self._stop_events = {}
        self._rounds = {}
        self._limit_notified = {}
        self._round_locks = {}

    def on_load(self, api):
        self._load_commands()
        self._load_security()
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
        self._round_locks.clear()
        try:
            get_bus().call("ai.remove_system_prompt", "pc_control")
        except Exception:
            pass

    def on_unload(self, api):
        self.on_shutdown()

    def _get_os_info(self):
        system = platform.system()
        if system == "Windows":
            return "Windows", "powershell"
        if system == "Linux":
            return "Linux", "bash"
        if system == "Darwin":
            return "macOS", "zsh"
        return system, "bash"

    def _update_system_prompt(self):
        is_allowed = self.settings.get("pc_control", "allow_exec", default=False)
        if not is_allowed:
            try:
                get_bus().call("ai.remove_system_prompt", "pc_control")
            except Exception:
                pass
            return
        os_name, _ = self._get_os_info()
        prompt = (
            f"{T('sys_prompt_intro', os_name=os_name)}\n"
            f"{T('sys_prompt_exec')}\n"
            f"{T('sys_prompt_no_backticks')}\n"
            f"{T('sys_prompt_example')}\n"
        )
        if self.custom_cmds:
            prompt += f"\n{T('sys_prompt_custom')}\n"
            for cmd in self.custom_cmds:
                prompt += f"- {cmd['name']}: {cmd['desc']} {T('sys_prompt_custom_runs', cmd=cmd['cmd'])}\n"
            prompt += f"{T('sys_prompt_custom_use')}\n"
        try:
            get_bus().call("ai.add_system_prompt", "pc_control", prompt)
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
                    content="`[EXEC]`:\nTool round limit reached. Do not call EXEC again in this turn.",
                    is_tool=True,
                    session_name=session_name,
                )
            return
        self._rounds[session_name] = rounds + 1
        bodies = [body.strip() for body in matches if body.strip()]
        if not bodies:
            return
        threading.Thread(
            target=self._run_tool_round,
            args=(bodies, session_name, stop_event),
            daemon=True,
            name=f"pc-control-{session_name}",
        ).start()

    def _run_tool_round(self, bodies, session_name, stop_event):
        if not bodies:
            return

        try:
            get_bus().emit_event("chat.tool_started", session_name=session_name)
        except Exception:
            pass

        results = []
        for body in bodies:
            if stop_event.is_set():
                break
            try:
                result = self._execute_tool(body, session_name, stop_event)
                results.append(result)
            except Exception as exc:
                results.append(f"`[EXEC Error]`:\n{exc}")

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

    def _is_blocked(self, cmd):
        cmd_lower = cmd.lower()
        if self.security_mode == "off":
            return False, "Security checks disabled"
        if self.security_mode == "whitelist":
            if re.search(r"[;&|`$<>()!{}\n\r]", cmd_lower):
                return True, "Command chaining is not allowed in whitelist mode"
            for pattern in self.blacklist:
                if pattern.strip() and re.search(pattern, cmd_lower, re.IGNORECASE):
                    return True, "Matched blacklist"
            for pattern in self.whitelist:
                if pattern.strip() and re.search(pattern, cmd_lower, re.IGNORECASE):
                    return False, "Allowed by whitelist"
            return True, "Not in whitelist"
        for pattern in self.blacklist:
            if pattern.strip() and re.search(pattern, cmd_lower, re.IGNORECASE):
                return True, "Matched blacklist"
        return False, "Allowed"

    @staticmethod
    def _normalize_command(raw):
        cmd = html.unescape(raw)
        cmd = cmd.replace("&quot;", '"').replace("&quote;", '"').replace("&amp;", "&")
        cmd = cmd.replace("&#x27;", "'").replace("&#x22;", '"')
        return cmd.strip()

    def _prepare_command(self, command):
        os_name, _ = self._get_os_info()
        match = re.match(r'^("[^"]+"|\S+)(.*)$', command, re.S)
        if not match:
            return command
        exe = match.group(1)
        tail = match.group(2)
        base = exe.strip().strip('"').replace("/", "\\").split("\\")[-1].lower()
        tail_lower = tail.lower()
        if os_name == "Windows":
            if base in ("powershell", "powershell.exe", "pwsh", "pwsh.exe"):
                if "-noprofile" not in tail_lower:
                    return f"{exe} -NoLogo -NoProfile -NonInteractive{tail}"
            return command
        if base in ("powershell", "powershell.exe", "pwsh", "pwsh.exe"):
            if "-noprofile" not in tail_lower:
                return f"{exe} -NoLogo -NoProfile -NonInteractive{tail}"
        elif base == "bash":
            flags = []
            if "--noprofile" not in tail_lower:
                flags.append("--noprofile")
            if "--norc" not in tail_lower:
                flags.append("--norc")
            if flags:
                return f"{exe} {' '.join(flags)}{tail}"
        elif base == "zsh":
            if not re.search(r"(^|\s)-f(\s|$)", tail):
                return f"{exe} -f{tail}"
        elif base == "fish":
            if "--no-config" not in tail_lower:
                return f"{exe} --no-config{tail}"
        return command

    @staticmethod
    def _smart_decode(data):
        if not data:
            return ""
        if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
            try:
                return data.decode("utf-16")
            except UnicodeDecodeError:
                pass
        if data.count(b"\x00") > len(data) // 4:
            try:
                return data.decode("utf-16-le")
            except UnicodeDecodeError:
                pass
        for enc in ("utf-8", "cp866", "cp1251", "utf-16-le", "cp1252", "latin-1"):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="replace")

    @staticmethod
    def _exec_capture(command, env, stop_event=None):
        kwargs = {}
        if os.name != "nt":
            kwargs["start_new_session"] = True
        process = subprocess.Popen(
            command,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            **kwargs
        )
        while True:
            try:
                out, err = process.communicate(timeout=0.2)
                return out, err, False
            except subprocess.TimeoutExpired:
                if stop_event is not None and stop_event.is_set():
                    if os.name == "nt":
                        try:
                            subprocess.run(
                                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                                capture_output=True
                            )
                        except Exception:
                            pass
                    else:
                        try:
                            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                        except Exception:
                            pass
                    try:
                        process.kill()
                    except Exception:
                        pass
                    out, err = process.communicate()
                    return out, err, True

    def _run_command(self, command, stop_event=None):
        os_name, _ = self._get_os_info()
        prepared = self._prepare_command(command)
        env = os.environ.copy()
        env.pop("BASH_ENV", None)
        env.pop("ENV", None)
        env["POWERSHELL_TELEMETRY_OPTOUT"] = "1"
        try:
            if os_name == "Windows" and command.lower().startswith("start"):
                subprocess.Popen(command, shell=True, env=env)
                output = "Application launched in background."
            elif os_name == "Linux" and command.strip().endswith("&"):
                subprocess.Popen(command, shell=True, env=env)
                output = "Application launched in background."
            else:
                if os_name == "Windows":
                    cmd_lower = prepared.lower()
                    if "powershell" not in cmd_lower and "pwsh" not in cmd_lower:
                        if not cmd_lower.startswith("chcp"):
                            prepared = f"chcp 65001 > nul && {prepared}"
                    out, err, cancelled = self._exec_capture(prepared, env, stop_event)
                    if cancelled:
                        return "Execution cancelled."
                    out_str = _clean_shell_output(self._smart_decode(out), command)
                    err_str = _clean_shell_output(self._smart_decode(err), command)
                    output = out_str or err_str
                else:
                    out, err, cancelled = self._exec_capture(prepared, env, stop_event)
                    if cancelled:
                        return "Execution cancelled."
                    out_str = _clean_shell_output(out.decode("utf-8", errors="replace"), command)
                    err_str = _clean_shell_output(err.decode("utf-8", errors="replace"), command)
                    output = out_str or err_str
            if not output.strip():
                output = "Command executed successfully (no output)."
            if len(output) > 4000:
                output = output[:4000] + "\n... [output truncated]"
        except Exception as e:
            output = f"Execution failed: {e}"
        output = output.replace("&quot;", '"').replace("&amp;", "&")
        output = output.replace("&#x27;", "'").replace("&#x22;", '"')
        return output

    def _execute_tool(self, body, session_name, stop_event=None):
        if not self.settings.get("pc_control", "allow_exec", default=False):
            return "`[EXEC]`:\nExecution is disabled. Enable PC Control first."
        cmd = self._normalize_command(body)
        if not cmd:
            return "`[EXEC]`:\nEmpty command."
        if stop_event is not None and stop_event.is_set():
            return "Execution cancelled."
        is_blocked, reason = self._is_blocked(cmd)
        if is_blocked:
            return f"`[EXEC Blocked]`:\nSecurity policy ({reason})."
        event = stop_event if stop_event is not None else threading.Event()
        output = self._run_command(cmd, event)
        return f"`[System Output for '{cmd}']`:\n{output}"

    def _load_commands(self):
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.custom_cmds = data if isinstance(data, list) else []
            except Exception:
                self.custom_cmds = []
        else:
            self.custom_cmds = []

    def _save_commands(self):
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(self.custom_cmds, f, ensure_ascii=False, indent=2)

    def _load_security(self):
        SECURITY_FILE.parent.mkdir(parents=True, exist_ok=True)
        if SECURITY_FILE.exists():
            try:
                with open(SECURITY_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.security_mode = data.get("mode", "blacklist")
                    if self.security_mode not in ("off", "blacklist", "whitelist"):
                        self.security_mode = "blacklist"
                    saved_blacklist = data.get("blacklist", DEFAULT_BLACKLIST)
                    saved_whitelist = data.get("whitelist", DEFAULT_WHITELIST)
                    self.blacklist = list(dict.fromkeys(list(DEFAULT_BLACKLIST) + list(saved_blacklist)))
                    self.whitelist = list(dict.fromkeys(list(DEFAULT_WHITELIST) + list(saved_whitelist)))
                    if self.blacklist != saved_blacklist or self.whitelist != saved_whitelist:
                        self._save_security()
            except Exception:
                self.security_mode = "blacklist"
                self.blacklist = list(DEFAULT_BLACKLIST)
                self.whitelist = list(DEFAULT_WHITELIST)
        else:
            self.security_mode = "blacklist"
            self.blacklist = list(DEFAULT_BLACKLIST)
            self.whitelist = list(DEFAULT_WHITELIST)
            self._save_security()

    def _save_security(self):
        SECURITY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(SECURITY_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "mode": self.security_mode,
                "blacklist": self.blacklist,
                "whitelist": self.whitelist,
            }, f, ensure_ascii=False, indent=2)

    def create_widget(self) -> QWidget:
        self.widget = QWidget()
        layout = QVBoxLayout(self.widget)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        group_main = QGroupBox(T("settings"))
        form_main = QFormLayout(group_main)
        self.allow_exec_chk = QCheckBox(T("allow_exec"))
        self.allow_exec_chk.setChecked(self.settings.get("pc_control", "allow_exec", default=False))
        self.allow_exec_chk.toggled.connect(self._on_toggle_exec)
        form_main.addRow(self.allow_exec_chk)
        self.mode_box = QComboBox()
        self.mode_box.addItem(T("mode_off"), "off")
        self.mode_box.addItem(T("mode_blacklist"), "blacklist")
        self.mode_box.addItem(T("mode_whitelist"), "whitelist")
        mode_index = {"off": 0, "blacklist": 1, "whitelist": 2}.get(self.security_mode, 1)
        self.mode_box.setCurrentIndex(mode_index)
        self.mode_box.currentIndexChanged.connect(self._on_mode_changed)
        form_main.addRow(T("security_mode"), self.mode_box)
        layout.addWidget(group_main)
        tabs_security = QTabWidget()
        self.blacklist_edit = QPlainTextEdit()
        self.blacklist_edit.setPlainText("\n".join(self.blacklist))
        tabs_security.addTab(self.blacklist_edit, T("blacklist"))
        self.whitelist_edit = QPlainTextEdit()
        self.whitelist_edit.setPlainText("\n".join(self.whitelist))
        tabs_security.addTab(self.whitelist_edit, T("whitelist"))
        layout.addWidget(tabs_security)
        group_cmds = QGroupBox(T("custom_cmds"))
        vbox_cmds = QVBoxLayout(group_cmds)
        self.cmd_table = QTableWidget()
        self.cmd_table.setColumnCount(3)
        self.cmd_table.setHorizontalHeaderLabels([T("col_name"), T("col_desc"), T("col_cmd")])
        self.cmd_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.cmd_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.cmd_table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        vbox_cmds.addWidget(self.cmd_table)
        btn_layout = QHBoxLayout()
        add_btn = QPushButton(T("add_cmd"))
        add_btn.clicked.connect(self._add_cmd_row)
        del_btn = QPushButton("X")
        del_btn.setFixedWidth(40)
        del_btn.setStyleSheet("background-color: #ef4444; color: white;")
        del_btn.clicked.connect(self._del_cmd_row)
        btn_layout.addWidget(add_btn)
        btn_layout.addStretch()
        btn_layout.addWidget(del_btn)
        vbox_cmds.addLayout(btn_layout)
        layout.addWidget(group_cmds)
        self.lbl_status = QLabel(T("status_active") if self.allow_exec_chk.isChecked() else T("status_inactive"))
        self.lbl_status.setStyleSheet(
            "font-weight: bold; color: #10b981;" if self.allow_exec_chk.isChecked()
            else "font-weight: bold; color: #ff4d6d;"
        )
        layout.addWidget(self.lbl_status)
        save_btn = QPushButton(T("save"))
        save_btn.clicked.connect(self._save_all)
        layout.addWidget(save_btn)
        self._refresh_table()
        self._update_system_prompt()
        return self.widget

    def retranslate(self):
        if not self.widget:
            return
        self.allow_exec_chk.setText(T("allow_exec"))
        self.mode_box.setItemText(0, T("mode_off"))
        self.mode_box.setItemText(1, T("mode_blacklist"))
        self.mode_box.setItemText(2, T("mode_whitelist"))
        self.cmd_table.setHorizontalHeaderLabels([T("col_name"), T("col_desc"), T("col_cmd")])
        if self.allow_exec_chk.isChecked():
            self.lbl_status.setText(T("status_active"))
        else:
            self.lbl_status.setText(T("status_inactive"))
        self._update_system_prompt()

    def _refresh_table(self):
        self.cmd_table.setRowCount(len(self.custom_cmds))
        for i, cmd in enumerate(self.custom_cmds):
            self.cmd_table.setItem(i, 0, QTableWidgetItem(cmd.get("name", "")))
            self.cmd_table.setItem(i, 1, QTableWidgetItem(cmd.get("desc", "")))
            self.cmd_table.setItem(i, 2, QTableWidgetItem(cmd.get("cmd", "")))

    def _add_cmd_row(self):
        self.cmd_table.insertRow(self.cmd_table.rowCount())

    def _del_cmd_row(self):
        sel = self.cmd_table.selectionModel().selectedRows()
        if sel:
            self.cmd_table.removeRow(sel[0].row())

    def _on_toggle_exec(self, checked):
        self.settings.set("pc_control", "allow_exec", value=checked)
        if checked:
            self.lbl_status.setText(T("status_active"))
            self.lbl_status.setStyleSheet("font-weight: bold; color: #10b981;")
        else:
            self.lbl_status.setText(T("status_inactive"))
            self.lbl_status.setStyleSheet("font-weight: bold; color: #ff4d6d;")
        self._update_system_prompt()

    def _on_mode_changed(self):
        self.security_mode = self.mode_box.currentData()

    def _save_all(self):
        self.custom_cmds = []
        for i in range(self.cmd_table.rowCount()):
            name = self.cmd_table.item(i, 0)
            desc = self.cmd_table.item(i, 1)
            cmd = self.cmd_table.item(i, 2)
            if name and cmd and name.text().strip() and cmd.text().strip():
                self.custom_cmds.append({
                    "name": name.text().strip(),
                    "desc": desc.text().strip() if desc else "",
                    "cmd": cmd.text().strip(),
                })
        self.blacklist = [line.strip() for line in self.blacklist_edit.toPlainText().splitlines() if line.strip()]
        self.whitelist = [line.strip() for line in self.whitelist_edit.toPlainText().splitlines() if line.strip()]
        self._save_commands()
        self._save_security()
        self._update_system_prompt()
        QMessageBox.information(self.widget, T("settings"), T("saved"))