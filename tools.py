"""
ARIA — tools.py
===============
Devices, storage, plugins, MCP, tool schemas and prompts.

Everything that *does* something — talking to the phone, the filesystem,
plugins, MCP servers — and the static descriptions of those tools lives here.
Imported by ``brain.py`` and re-exported through ``app.py`` so
``from app import *`` (and ``python3 app.py``) keeps working exactly as before.
"""
from __future__ import annotations

import os, sys, re, json, time, uuid, queue, shlex, shutil, signal, socket
import base64, hashlib, threading, subprocess, tempfile, argparse, platform
import logging, webbrowser, textwrap
from datetime import datetime, timedelta
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from typing import Optional, Any

# ============================================================================
# BOOTSTRAP
# ============================================================================
VERSION = "ARIA 2.0.1"
BRAND = "ARIA"
TAGLINE = "Android Reasoning & Intelligence Agent"

def _which(cmd): return shutil.which(cmd) is not None
def _is_termux(): return "com.termux" in os.environ.get("PREFIX", "") or os.path.exists("/data/data/com.termux")
def _has_pkg_mgr(): return _which("pkg")

def _pip_install(pkg):
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", pkg],
                            capture_output=True, timeout=120)
        return r.returncode == 0
    except Exception: return False

def _pkg_install(pkg):
    if not _has_pkg_mgr(): return False
    try:
        print(f"  installing {pkg}...", file=sys.stderr, flush=True)
        r = subprocess.run(["pkg", "install", "-y", pkg], capture_output=True, timeout=300)
        return r.returncode == 0
    except Exception: return False

def bootstrap_dependencies():
    print(f"[{BRAND}] checking dependencies...", file=sys.stderr)
    for module, pip_name in {"requests": "requests", "PIL": "Pillow"}.items():
        try: __import__(module)
        except ImportError:
            print(f"  missing: {module} — installing", file=sys.stderr, flush=True)
            if not _pip_install(pip_name):
                print(f"  ⚠ could not install {pip_name}", file=sys.stderr)
    if _is_termux() and _has_pkg_mgr():
        for pkg, binary in [("android-tools", "adb"), ("termux-api", "termux-open-url")]:
            if not _which(binary):
                print(f"  installing termux pkg: {pkg}", file=sys.stderr, flush=True)
                _pkg_install(pkg)

bootstrap_dependencies()

try:
    import requests
    REQUESTS_OK = True
except ImportError: REQUESTS_OK = False

try:
    from PIL import Image as _PILImage
    PIL_OK = True
except ImportError: PIL_OK = False

try:
    import xml.etree.ElementTree as ET
    ET_OK = True
except ImportError: ET_OK = False
# ============================================================================
# CONSTANTS
# ============================================================================
ARIA_HOME = os.path.expanduser("~/.aria")
SETTINGS_FILE = os.path.join(ARIA_HOME, "settings.json")
SESSIONS_FILE = os.path.join(ARIA_HOME, "sessions.json")
HISTORY_FILE = os.path.join(ARIA_HOME, "history.json")
SCHEDULES_FILE = os.path.join(ARIA_HOME, "schedules.json")
LEARNINGS_FILE = os.path.join(ARIA_HOME, "learnings.json")
MCP_FILE = os.path.join(ARIA_HOME, "mcp_servers.json")
AUDIT_FILE = os.path.join(ARIA_HOME, "audit.log")
PLUGINS_DIR = os.path.join(ARIA_HOME, "plugins")
ATTACHMENTS_DIR = os.path.join(ARIA_HOME, "attachments")
LOG_FILE = os.path.join(ARIA_HOME, "aria.log")
SHORTCUTS_DIR = os.path.expanduser("~/.shortcuts")
DEFAULT_PORT = 8790

for _d in (ARIA_HOME, PLUGINS_DIR, ATTACHMENTS_DIR):
    os.makedirs(_d, exist_ok=True)

logging.basicConfig(filename=LOG_FILE, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")

COLORS = {
    "bg": "#0f172a", "panel": "#1e293b", "panel2": "#334155", "border": "#475569",
    "text": "#e2e8f0", "dim": "#94a3b8", "primary": "#6366f1", "accent": "#8b5cf6",
    "success": "#10b981", "warning": "#f59e0b", "danger": "#ef4444", "info": "#06b6d4",
}

PROVIDERS = {
    "openai": {"label": "OpenAI", "default_model": "gpt-4o-mini",
               "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1",
                          "o4-mini", "o3-mini", "o1", "o3"],
               "vision_models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1",
                                 "gpt-4-turbo", "o1", "o3"],
               "key_env": "OPENAI_API_KEY",
               "key_url": "https://platform.openai.com/api-keys", "adapter": "openai"},
    "anthropic": {"label": "Anthropic", "default_model": "claude-sonnet-4-5",
                  "models": ["claude-sonnet-4-5", "claude-opus-4-1",
                             "claude-haiku-4-5", "claude-3-5-sonnet-latest"],
                  "vision_models": ["claude-sonnet-4-5", "claude-opus-4-1",
                                    "claude-haiku-4-5", "claude-3-5-sonnet-latest"],
                  "key_env": "ANTHROPIC_API_KEY",
                  "key_url": "https://console.anthropic.com/settings/keys", "adapter": "anthropic"},
    "gemini": {"label": "Google Gemini", "default_model": "gemini-2.0-flash",
               "models": ["gemini-2.0-flash", "gemini-1.5-flash-latest",
                          "gemini-1.5-pro-latest"],
               "vision_models": ["gemini-2.0-flash", "gemini-1.5-flash-latest",
                                 "gemini-1.5-pro-latest"],
               "key_env": "GEMINI_API_KEY",
               "key_url": "https://aistudio.google.com/app/apikey", "adapter": "gemini"},
    "deepseek": {"label": "DeepSeek", "default_model": "deepseek-chat",
                 "models": ["deepseek-chat", "deepseek-reasoner"], "vision_models": [],
                 "key_env": "DEEPSEEK_API_KEY",
                 "key_url": "https://platform.deepseek.com/api_keys",
                 "adapter": "openai", "base_url": "https://api.deepseek.com/chat/completions"},
    "groq": {"label": "Groq", "default_model": "llama-3.3-70b-versatile",
             "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
             "vision_models": [], "key_env": "GROQ_API_KEY",
             "key_url": "https://console.groq.com/keys", "adapter": "openai",
             "base_url": "https://api.groq.com/openai/v1/chat/completions"},
    "openrouter": {"label": "OpenRouter", "default_model": "openai/gpt-4o-mini",
                   "models": ["openai/gpt-4o-mini", "anthropic/claude-3.5-sonnet",
                              "google/gemini-flash-1.5", "deepseek/deepseek-chat"],
                   "vision_models": ["openai/gpt-4o-mini", "openai/gpt-4o",
                                     "anthropic/claude-3.5-sonnet"],
                   "key_env": "OPENROUTER_API_KEY",
                   "key_url": "https://openrouter.ai/keys", "adapter": "openai",
                   "base_url": "https://openrouter.ai/api/v1/chat/completions"},
    "mistral": {"label": "Mistral", "default_model": "mistral-small-latest",
                "models": ["mistral-small-latest", "mistral-large-latest"],
                "vision_models": ["pixtral-12b-2409"],
                "key_env": "MISTRAL_API_KEY",
                "key_url": "https://console.mistral.ai/api-keys/",
                "adapter": "openai",
                "base_url": "https://api.mistral.ai/v1/chat/completions"},
}
# FILE UTILITIES
# ============================================================================
def atomic_write(path, text, mode=None):
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".aria_", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text or ""); f.flush()
            try: os.fsync(f.fileno())
            except Exception: pass
        if mode is not None:
            try: os.chmod(tmp, mode)
            except Exception: pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except Exception: pass

def atomic_write_json(path, data, mode=None):
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False), mode)

def redact(s):
    if not s: return s
    return re.sub(r"(sk-[A-Za-z0-9_\-]{8,}|ghp_\w{20,}|xoxb-\w{10,}|AKIA[0-9A-Z]{16})",
                  "[REDACTED]", str(s))

def safe_filename(s): return re.sub(r"[^\w\-.]", "_", str(s)) or "x"
def shq(s): return shlex.quote(str(s))
# ANDROID DEVICE
# ============================================================================
class AndroidDevice:
    def __init__(self):
        self.mode = "none"; self.serial = None; self.info = {}
        self._detect()

    def _detect(self):
        if self._try_root(): self.mode = "root"
        elif self._try_adb(): self.mode = "adb"
        if self.mode != "none": self._load_info()

    def refresh_mode(self):
        """Re-probe for root/adb when we currently have no access.

        Access can appear *after* startup: the user may grant the Termux
        su prompt later, or `adb connect` may complete a second after the
        app launched. Without this the app stayed at mode='none' for the
        whole session. Returns True if a mode was found.
        """
        if self.mode != "none":
            return True
        self._detect()
        return self.mode != "none"

    def _try_root(self):
        if not _which("su"): return False
        try:
            r = subprocess.run(["su", "-c", "id"], capture_output=True, text=True, timeout=4)
            return "uid=0" in (r.stdout or "")
        except Exception: return False

    def _try_adb(self):
        if not _which("adb"): return False
        try:
            r = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=6)
            for line in (r.stdout or "").splitlines():
                if line.startswith("List of devices"):
                    continue
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                serial, state = parts[0].strip(), parts[1].strip()
                if state == "device":
                    self.serial = serial
                    return True
                if state in ("offline", "unauthorized", "authorizing"):
                    # A freshly connected wireless device shows up in one
                    # of these states for a moment; remember why we failed
                    # so the UI can say what's wrong instead of silence.
                    self.info["adb_state"] = (
                        f"adb device {serial} is '{state}' — accept the "
                        f"debugging prompt on the phone, then retry.")
        except Exception: pass
        return False

    def _load_info(self):
        for k, prop in [("model", "ro.product.model"), ("manufacturer", "ro.product.manufacturer"),
                        ("android", "ro.build.version.release"), ("sdk", "ro.build.version.sdk"),
                        ("brand", "ro.product.brand")]:
            ok, out = self.shell(f"getprop {prop}")
            if ok and out.strip(): self.info[k] = out.strip()
        # Enforce Android 11+ (API 30) — Wireless Debugging requires it and
        # several uiautomator behaviours this app relies on changed there.
        try:
            sdk = int(self.info.get("sdk") or 0)
            if sdk and sdk < 30:
                self.info["unsupported"] = (
                    f"Android {self.info.get('android', '?')} (API {sdk}) is "
                    f"below the supported minimum. ARIA needs Android 11+ "
                    f"(API 30) for Wireless Debugging and reliable UI control.")
        except ValueError:
            pass

    def shell(self, cmd, timeout=30):
        if self.mode == "root": return self._su(cmd, timeout)
        if self.mode == "adb": return self._adb_shell(cmd, timeout)
        return False, "no device access"

    def _su(self, cmd, timeout):
        try:
            r = subprocess.run(["su", "-c", cmd], capture_output=True, text=True, timeout=timeout)
            out = (r.stdout or "")
            if r.returncode != 0 and r.stderr: out += r.stderr
            return r.returncode == 0, out
        except subprocess.TimeoutExpired: return False, f"timeout ({timeout}s)"
        except Exception as e: return False, f"{type(e).__name__}: {e}"

    def _adb_shell(self, cmd, timeout):
        try:
            r = subprocess.run(["adb", "-s", self.serial, "shell", cmd],
                                capture_output=True, text=True, timeout=timeout)
            out = (r.stdout or "")
            if r.returncode != 0 and r.stderr: out += r.stderr
            return r.returncode == 0, out
        except subprocess.TimeoutExpired: return False, f"timeout ({timeout}s)"
        except Exception as e: return False, f"{type(e).__name__}: {e}"

    def screenshot_bytes(self):
        if self.mode == "root":
            try:
                r = subprocess.run(["su", "-c", "screencap -p"], capture_output=True, timeout=15)
                if r.returncode == 0 and r.stdout[:8] == b'\x89PNG\r\n\x1a\n': return r.stdout
            except Exception: pass
        elif self.mode == "adb":
            try:
                r = subprocess.run(["adb", "-s", self.serial, "exec-out", "screencap", "-p"],
                                    capture_output=True, timeout=15)
                if r.returncode == 0 and r.stdout[:8] == b'\x89PNG\r\n\x1a\n': return r.stdout
            except Exception: pass
            try:
                self.shell("screencap -p /sdcard/_aria_shot.png")
                tmp = tempfile.mktemp(suffix=".png")
                subprocess.run(["adb", "-s", self.serial, "pull", "/sdcard/_aria_shot.png", tmp],
                                capture_output=True, timeout=15)
                if os.path.exists(tmp):
                    data = open(tmp, "rb").read()
                    try: os.remove(tmp)
                    except Exception: pass
                    if data[:8] == b'\x89PNG\r\n\x1a\n': return data
            except Exception: pass
        return None

    def ui_dump(self):
        ok, out = self.shell("uiautomator dump /sdcard/_aria_ui.xml >/dev/null 2>&1 && cat /sdcard/_aria_ui.xml")
        if ok and out.strip().startswith("<?xml"): return out
        if self.mode == "adb":
            self.shell("uiautomator dump /sdcard/window_dump.xml")
            tmp = tempfile.mktemp(suffix=".xml")
            subprocess.run(["adb", "-s", self.serial, "pull", "/sdcard/window_dump.xml", tmp],
                            capture_output=True, timeout=10)
            if os.path.exists(tmp):
                try: data = open(tmp, encoding="utf-8", errors="replace").read()
                finally:
                    try: os.remove(tmp)
                    except Exception: pass
                if data.strip().startswith("<?xml"): return data
        return ""

    def find_elements(self, text=None, resource_id=None, class_name=None, package=None):
        xml = self.ui_dump()
        if not xml or not ET_OK: return []
        try: root = ET.fromstring(xml)
        except Exception: return []
        results = []
        for node in root.iter("node"):
            a = node.attrib
            if text is not None and text not in (a.get("text", "") or ""): continue
            if resource_id and a.get("resource-id", "") != resource_id: continue
            if class_name and a.get("class", "") != class_name: continue
            if package and a.get("package", "") != package: continue
            bounds = a.get("bounds", "")
            m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
            if not m: continue
            x1, y1, x2, y2 = map(int, m.groups())
            results.append({"text": a.get("text", ""), "resource_id": a.get("resource-id", ""),
                            "class": a.get("class", ""), "package": a.get("package", ""),
                            "content_desc": a.get("content-desc", ""),
                            "bounds": (x1, y1, x2, y2), "center": ((x1 + x2) // 2, (y1 + y2) // 2),
                            "clickable": a.get("clickable", "false") == "true",
                            "enabled": a.get("enabled", "true") == "true"})
        return results

    def click_element(self, text=None, resource_id=None, class_name=None, index=0):
        matches = self.find_elements(text=text, resource_id=resource_id, class_name=class_name)
        if not matches: return False, f"no element matching text={text!r} id={resource_id!r}"
        if index >= len(matches): return False, f"only {len(matches)} matches, wanted index {index}"
        el = matches[index]; cx, cy = el["center"]
        self.tap(cx, cy)
        label = el["text"] or el["content_desc"] or el["resource_id"] or "element"
        return True, f"tapped {label[:40]!r} at ({cx},{cy})"

    def tap(self, x, y): return self.shell(f"input tap {int(x)} {int(y)}")
    def swipe(self, x1, y1, x2, y2, duration=300):
        return self.shell(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration)}")
    def type_text(self, text):
        s = str(text).replace(" ", "%s")
        s = "'" + s.replace("'", "'\\''") + "'"
        return self.shell(f"input text {s}")
    def press_key(self, keycode): return self.shell(f"input keyevent {int(keycode)}")

    def launch_app(self, package, activity=None):
        if activity: return self.shell(f"am start -n {package}/{activity}")
        return self.shell(f"monkey -p {package} -c android.intent.category.LAUNCHER 1")

    def force_stop(self, package): return self.shell(f"am force-stop {package}")

    def open_url(self, url):
        q = "'" + url.replace("'", "'\\''") + "'"
        return self.shell(f"am start -a android.intent.action.VIEW -d {q}")

    def screen_size(self):
        ok, out = self.shell("wm size")
        m = re.search(r"(\d+)x(\d+)", out or "")
        return (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)

    def list_packages(self):
        ok, out = self.shell("pm list packages")
        if not ok: return []
        return [l.replace("package:", "").strip() for l in (out or "").splitlines()
                if l.startswith("package:")]

    def pair_wireless(self, pair_port, code):
        try:
            r = subprocess.run(["adb", "pair", f"localhost:{int(pair_port)}"],
                                input=f"{code}\n", capture_output=True, text=True, timeout=30)
            return r.returncode == 0, (r.stdout + r.stderr).strip()
        except Exception as e: return False, str(e)

    def connect_wireless(self, connect_port=5555):
        try:
            r = subprocess.run(["adb", "connect", f"localhost:{int(connect_port)}"],
                                capture_output=True, text=True, timeout=15)
            self._has_adb = self._try_adb()
            if self._has_adb: self.mode = "adb"; self._load_info()
            return r.returncode == 0, (r.stdout + r.stderr).strip()
        except Exception as e: return False, str(e)

    def __repr__(self):
        return (f"<AndroidDevice mode={self.mode} serial={self.serial!r} "
                f"model={self.info.get('model', '?')!r} android={self.info.get('android', '?')!r}>")
# SESSIONS + HISTORY
# ============================================================================
class Session:
    def __init__(self, sid, title="", agent="", messages=None):
        self.id = sid; self.title = title or "New chat"; self.agent = agent
        self.messages = list(messages or [])
        self.created = datetime.now().isoformat(timespec="seconds")
        self.updated = self.created
        self.last_run_incomplete = False
        self.attachments = []

    def to_dict(self):
        return {"id": self.id, "title": self.title, "agent": self.agent,
                "messages": self.messages[-80:], "created": self.created,
                "updated": self.updated, "last_run_incomplete": self.last_run_incomplete,
                "attachments": self.attachments[-30:]}

    @classmethod
    def from_dict(cls, d):
        s = cls(d.get("id", ""), d.get("title", ""), d.get("agent", ""), d.get("messages") or [])
        s.created = d.get("created", s.created); s.updated = d.get("updated", s.updated)
        s.last_run_incomplete = bool(d.get("last_run_incomplete", False))
        s.attachments = list(d.get("attachments") or [])
        return s

    def add(self, role, content):
        self.messages.append({"role": role, "content": content or "",
                              "ts": datetime.now().isoformat(timespec="seconds")})
        if len(self.messages) > 80: self.messages = self.messages[-80:]
        self.updated = datetime.now().isoformat(timespec="seconds")

    def preview(self):
        for m in reversed(self.messages):
            if m.get("role") == "user" and (m.get("content") or "").strip():
                return " ".join(str(m["content"]).split())[:60]
        return ""

class SessionStore:
    def __init__(self):
        self.sessions = {}; self.order = []; self.current_id = ""
        self.lock = threading.RLock(); self._load()
        if not self.order: self.create("Main")

    def _load(self):
        if not os.path.exists(SESSIONS_FILE): return
        try: data = json.load(open(SESSIONS_FILE, encoding="utf-8"))
        except Exception: return
        if not isinstance(data, dict): return
        self.current_id = data.get("current") or ""
        for d in (data.get("sessions") or []):
            try:
                s = Session.from_dict(d)
                if s.id: self.sessions[s.id] = s; self.order.append(s.id)
            except Exception: pass
        if self.current_id not in self.sessions:
            self.current_id = self.order[0] if self.order else ""

    def save(self):
        with self.lock:
            payload = {"current": self.current_id,
                        "sessions": [self.sessions[i].to_dict() for i in self.order if i in self.sessions]}
            try: atomic_write_json(SESSIONS_FILE, payload)
            except Exception as e: logging.warning(f"session save: {e}")

    def create(self, title="", agent=""):
        sid = safe_filename(datetime.now().strftime("s%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6])
        s = Session(sid, title or "New chat", agent)
        with self.lock: self.sessions[sid] = s; self.order.append(sid); self.current_id = sid
        self.save(); return s

    def current(self): return self.sessions.get(self.current_id)
    def switch(self, sid):
        if sid in self.sessions: self.current_id = sid; self.save(); return True
        return False
    def rename(self, sid, title):
        s = self.sessions.get(sid)
        if not s: return False
        s.title = (title or "").strip() or "Untitled"; self.save(); return True
    def delete(self, sid):
        with self.lock:
            if sid not in self.sessions: return False
            self.sessions.pop(sid, None)
            if sid in self.order: self.order.remove(sid)
            if self.current_id == sid: self.current_id = self.order[0] if self.order else ""
        if not self.order: self.create("Main")
        self.save(); return True
    def list_all(self): return [self.sessions[i] for i in self.order if i in self.sessions]

class HistoryStore:
    MAX = 300
    def __init__(self):
        self.entries = []; self._load()
    def _load(self):
        if os.path.exists(HISTORY_FILE):
            try: self.entries = json.load(open(HISTORY_FILE, encoding="utf-8"))[-self.MAX:]
            except Exception: pass
    def add(self, agent, command, success):
        self.entries.append({"agent": agent, "command": command, "success": success,
                             "ts": datetime.now().isoformat(timespec="seconds")})
        if len(self.entries) > self.MAX: self.entries = self.entries[-self.MAX:]
        try: atomic_write_json(HISTORY_FILE, self.entries)
        except Exception: pass
    def recent(self, limit=20): return list(reversed(self.entries[-limit:]))

# ============================================================================
# LEARNING STORE (AI BRAIN IMPROVEMENTS)
# ============================================================================
class LearningStore:
    def __init__(self):
        self.learnings = {}; self.lock = threading.Lock(); self._load()
    def _load(self):
        if os.path.exists(LEARNINGS_FILE):
            try: self.learnings = json.load(open(LEARNINGS_FILE, encoding="utf-8"))
            except Exception: self.learnings = {}
    def save(self):
        try: atomic_write_json(LEARNINGS_FILE, self.learnings)
        except Exception as e: logging.warning(f"learnings save: {e}")
    @staticmethod
    def _signature(agent, inp):
        return hashlib.sha256(f"{agent}::{inp.lower().strip()}".encode()).hexdigest()[:16]
    @staticmethod
    def _words(s): return set(re.findall(r"[a-z0-9]{3,}", s.lower()))

    def record_success(self, agent, user_input, tool_sequence, summary):
        if not tool_sequence or not summary: return
        key = self._signature(agent, user_input)
        entry = {"agent": agent, "input": user_input[:200],
                 "tools": [{"name": t.get("name"), "args": t.get("args") or {}, "ok": t.get("ok")}
                           for t in tool_sequence[:25]],
                 "summary": summary[:600],
                 "ts": datetime.now().isoformat(timespec="seconds"), "use_count": 1}
        with self.lock:
            if key in self.learnings:
                old = self.learnings[key]
                old["tools"] = entry["tools"]; old["summary"] = entry["summary"]
                old["ts"] = entry["ts"]; old["use_count"] = old.get("use_count", 1) + 1
            else:
                self.learnings[key] = entry
            if len(self.learnings) > 200:
                items = sorted(self.learnings.items(), key=lambda kv: kv[1].get("ts", ""))
                for k, _ in items[:len(self.learnings) - 200]:
                    self.learnings.pop(k, None)
            self.save()

    def find_similar(self, agent, user_input, max_results=3):
        words = self._words(user_input)
        if not words: return []
        scored = []
        with self.lock:
            for entry in self.learnings.values():
                if entry.get("agent") != agent: continue
                ew = self._words(entry.get("input", ""))
                if not ew: continue
                overlap = len(words & ew) / max(len(words), 1)
                if overlap >= 0.35:
                    scored.append((overlap + entry.get("use_count", 1) * 0.02, entry))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [dict(e) for _, e in scored[:max_results]]

    def all(self):
        with self.lock:
            return sorted(self.learnings.values(), key=lambda e: e.get("ts", ""), reverse=True)

    def remove(self, key):
        with self.lock:
            if key in self.learnings:
                self.learnings.pop(key, None); self.save(); return True
        return False

# ============================================================================
# ATTACHMENT STORE
# ============================================================================
class AttachmentStore:
    def __init__(self):
        self.dir = ATTACHMENTS_DIR
        os.makedirs(self.dir, exist_ok=True)
        self.index = {}; self._load_index()
    def _index_path(self): return os.path.join(self.dir, "index.json")
    def _load_index(self):
        if os.path.exists(self._index_path()):
            try: self.index = json.load(open(self._index_path(), encoding="utf-8"))
            except Exception: self.index = {}
    def _save_index(self):
        try: atomic_write_json(self._index_path(), self.index)
        except Exception as e: logging.warning(f"attachment index: {e}")
    def add(self, name, mime, data):
        att_id = uuid.uuid4().hex[:12]
        safe = safe_filename(name)
        path = os.path.join(self.dir, f"{att_id}__{safe}")
        with open(path, "wb") as f: f.write(data)
        meta = {"id": att_id, "name": name, "path": path,
                "mime": mime or "application/octet-stream", "size": len(data),
                "ts": datetime.now().isoformat(timespec="seconds")}
        self.index[att_id] = meta; self._save_index(); return meta
    def get(self, att_id): return self.index.get(att_id)
    def list(self): return sorted(self.index.values(), key=lambda m: m.get("ts", ""), reverse=True)
    def delete(self, att_id):
        meta = self.index.pop(att_id, None)
        if not meta: return False
        try: os.remove(meta["path"])
        except Exception: pass
        self._save_index(); return True
    def read_text(self, att_id, max_chars=8000):
        meta = self.get(att_id)
        if not meta: return False, f"attachment '{att_id}' not found"
        try:
            data = open(meta["path"], encoding="utf-8", errors="replace").read()
            return True, data[:max_chars] + ("…" if len(data) > max_chars else "")
        except Exception as e: return False, str(e)
    def read_bytes(self, att_id):
        meta = self.get(att_id)
        if not meta: return False, b"", ""
        try: return True, open(meta["path"], "rb").read(), meta.get("mime", "")
        except Exception: return False, b"", ""
# MCP CONFIG MANAGER
# ============================================================================
class MCPManager:
    def __init__(self):
        self.servers = []; self._load()
    def _load(self):
        if os.path.exists(MCP_FILE):
            try:
                data = json.load(open(MCP_FILE, encoding="utf-8"))
                if isinstance(data, dict) and "servers" in data: self.servers = data["servers"]
                elif isinstance(data, list): self.servers = data
            except Exception: self.servers = []
    def save(self):
        try: atomic_write_json(MCP_FILE, {"servers": self.servers})
        except Exception as e: logging.warning(f"mcp save: {e}")
    def add(self, name, command, args=None, env=None):
        entry = {"name": name, "command": command, "args": args or [],
                 "env": env or {}, "enabled": True}
        self.servers.append(entry); self.save()
        self._procs_cache = {}
        return entry
    def remove(self, name):
        before = len(self.servers)
        self.servers = [s for s in self.servers if s.get("name") != name]
        if len(self.servers) < before: self.save(); return True
        return False
    def update(self, name, **kw):
        for s in self.servers:
            if s.get("name") == name:
                s.update(kw); self.save(); self._procs_cache = {}; return True
        return False
    def list(self): return list(self.servers)

    # ---------- MCP stdio client (tools/list + tools/call) ----------
    # Minimal newline-delimited JSON-RPC 2.0 client. Servers are spawned lazily
    # on first use and kept alive for the process lifetime. Failures are
    # swallowed -> an unreachable server simply contributes zero tools.
    def _procs(self):
        d = getattr(self, "_procs_cache", None)
        if d is None:
            d = {}; self._procs_cache = d
        return d

    def _rpc(self, srv, method, params=None, timeout=25):
        import subprocess as _sp
        name = srv.get("name", "")
        procs = self._procs()
        ent = procs.get(name)
        if ent is None or ent["proc"].poll() is not None:
            cmd = [srv.get("command", "")] + list(srv.get("args") or [])
            env = dict(os.environ); env.update(srv.get("env") or {})
            proc = _sp.Popen(cmd, stdin=_sp.PIPE, stdout=_sp.PIPE,
                             stderr=_sp.DEVNULL, text=True, bufsize=1, env=env)
            ent = {"proc": proc, "id": 0, "lock": threading.Lock()}
            procs[name] = ent
            # initialize handshake
            ent["id"] += 1
            init = {"jsonrpc": "2.0", "id": ent["id"], "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                               "clientInfo": {"name": "aria", "version": "2.0.1"}}}
            proc.stdin.write(json.dumps(init) + "\n"); proc.stdin.flush()
            proc.stdout.readline()   # init response (ignored)
            proc.stdin.write(json.dumps({"jsonrpc": "2.0",
                "method": "notifications/initialized"}) + "\n"); proc.stdin.flush()
        with ent["lock"]:
            ent["id"] += 1
            rid = ent["id"]
            proc = ent["proc"]
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid,
                                         "method": method,
                                         "params": params or {}}) + "\n")
            proc.stdin.flush()
            end = time.time() + timeout
            while time.time() < end:
                line = proc.stdout.readline()
                if not line: break
                try: msg = json.loads(line)
                except Exception: continue
                if msg.get("id") == rid:
                    if "error" in msg: raise RuntimeError(str(msg["error"]))
                    return msg.get("result") or {}
            raise TimeoutError(f"MCP '{name}' did not answer {method}")

    def tool_schemas(self):
        """Tool definitions exposed by every enabled MCP server."""
        out = []
        for srv in self.servers:
            if not srv.get("enabled", True): continue
            try:
                r = self._rpc(srv, "tools/list")
            except Exception as e:
                logging.warning(f"mcp tools/list {srv.get('name')}: {e}")
                continue
            for t in (r.get("tools") or []):
                tname = str(t.get("name") or "")
                if not tname: continue
                out.append(_s("mcp_" + tname,
                              f"[MCP:{srv.get('name')}] " + str(t.get("description", ""))[:300],
                              t.get("inputSchema", {}).get("properties") or {},
                              t.get("inputSchema", {}).get("required") or []))
        return out

    def call_tool(self, full_name, args):
        tname = full_name[4:] if full_name.startswith("mcp_") else full_name
        for srv in self.servers:
            if not srv.get("enabled", True): continue
            try:
                r = self._rpc(srv, "tools/call", {"name": tname, "arguments": args or {}})
                content = r.get("content") or []
                txt = "\n".join(str(c.get("text", "")) for c in content
                                 if isinstance(c, dict) and c.get("type") == "text")
                return (not r.get("isError", False)), (txt or json.dumps(r)[:4000])
            except Exception as e:
                last = e
                continue
        return False, f"MCP tool '{full_name}' failed: {getattr(last, 'args', last)}"
# PLUGINS
# ============================================================================
class Plugin:
    name = ""; description = ""
    schema = {"type": "object", "properties": {}, "required": []}
    def run(self, args): return False, "not implemented"

PLUGIN_README = """# Building ARIA Plugins

ARIA loads every `.py` file in the plugins folder. Each file must do ONE of:

## 1. Define a `register()` function that returns Plugin objects

    class MyPlugin:
        name = "my_tool"
        description = "What this tool does"
        schema = {
            "type": "object",
            "properties": {"arg1": {"type": "string", "description": "..."}},
            "required": ["arg1"],
        }
        def run(self, args):
            return True, f"echo: {args.get('arg1')}"

    def register():
        return [MyPlugin()]

## 2. Or define a module-level `TOOLS` list

    class HelloTool:
        name = "hello"
        description = "Say hello"
        schema = {"type": "object", "properties": {}, "required": []}
        def run(self, args):
            return True, "Hello from plugin!"

    TOOLS = [HelloTool()]

## Return values

`run(args)` must return a tuple `(ok: bool, result)`:

    return True, "success message"
    return False, "error message"

`result` can be a `str`, `dict`, `list` — anything JSON-serialisable.

## Special return values

- `{"_vision": {"b64": "...", "mime": "image/png", "summary": "..."}}`
  sends an image to the vision model (needs vision-capable model)
- `{"_visual": {"type": "chart", "chart_type": "bar", ...}}`
  renders an inline chart

## Testing

Save the file, click Reload in the Plugins modal, then ask ARIA to use it.
You can also ask ARIA to write plugins for you — it uses the `write_plugin` tool.
"""

class PluginManager:
    def __init__(self, dirs=None):
        self.dirs = dirs or [PLUGINS_DIR]
        self.by_name = {}; self.errors = []; self.files = {}
        self.load_all()
    def load_all(self):
        self.by_name = {}; self.errors = []; self.files = {}
        for d in self.dirs:
            if not os.path.isdir(d): continue
            for fn in sorted(os.listdir(d)):
                if not fn.endswith(".py") or fn.startswith("_"): continue
                try: self._load(os.path.join(d, fn))
                except Exception as e:
                    msg = f"{fn}: {type(e).__name__}: {e}"
                    self.errors.append(msg); logging.warning(f"plugin: {msg}")
    def _load(self, path):
        import importlib.util
        name = f"aria_plugin_{safe_filename(os.path.basename(path))}"
        spec = importlib.util.spec_from_file_location(name, path)
        if not spec or not spec.loader: raise ImportError("bad spec")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        reg = getattr(mod, "register", None)
        if callable(reg):
            for p in (reg() or []):
                p = self._coerce_plugin(p)
                if p is not None and p.name:
                    self.by_name[p.name] = p; self.files[p.name] = path
        for t in (getattr(mod, "TOOLS", None) or []):
            t = self._coerce_plugin(t)
            if t is not None and t.name:
                self.by_name[t.name] = t; self.files[t.name] = path
    def _coerce_plugin(self, p):
        """Accept Plugin subclasses AND plain duck-typed plugin objects.

        The README tells plugin authors they can write a plain class exposing
        name / description / schema / run(args).  Wrap those in a Plugin
        subclass so schemas() and call() work identically.
        """
        if p is None: return None
        if isinstance(p, Plugin): return p
        if not getattr(p, "name", "") or not callable(getattr(p, "run", None)):
            return None
        class _DuckPlugin(Plugin):
            def run(self, args, _p=p):
                return _p.run(args)
        w = _DuckPlugin()
        w.name = p.name
        w.description = getattr(p, "description", "")
        w.schema = getattr(p, "schema", None) or {"type": "object", "properties": {}, "required": []}
        return w
    def schemas(self):
        return [{"name": p.name, "description": p.description, "parameters": p.schema}
                for p in self.by_name.values()]
    def call(self, name, args):
        p = self.by_name.get(name)
        if not p: return False, f"plugin '{name}' not found"
        try: return p.run(args or {})
        except Exception as e: return False, f"{type(e).__name__}: {e}"
    def import_from_content(self, filename, content):
        if not filename.endswith(".py"): filename += ".py"
        safe = safe_filename(filename)
        path = os.path.join(PLUGINS_DIR, safe)
        try:
            with open(path, "w", encoding="utf-8") as f: f.write(content)
        except Exception as e: return False, f"write failed: {e}"
        self.load_all()
        return True, f"imported {safe} — {len(self.by_name)} plugin(s) loaded"
    def delete_plugin(self, name):
        path = self.files.get(name)
        if not path: return False, f"plugin '{name}' has no backing file"
        try: os.remove(path)
        except Exception as e: return False, f"remove failed: {e}"
        self.load_all()
        return True, f"deleted {name} — {len(self.by_name)} plugin(s) remaining"
    def get_plugin_source(self, name):
        path = self.files.get(name)
        if not path or not os.path.exists(path): return None
        try: return open(path, encoding="utf-8").read()
        except Exception: return None
    def list_files(self):
        if not os.path.isdir(PLUGINS_DIR): return []
        return sorted(f for f in os.listdir(PLUGINS_DIR)
                      if f.endswith(".py") and not f.startswith("_"))
# TOOL SCHEMAS
# ============================================================================
def _s(name, desc, props=None, required=None):
    return {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props or {},
                           "required": required or []}}
def _str(d): return {"type": "string", "description": d}
def _int(d, default=None):
    r = {"type": "integer", "description": d}
    if default is not None: r["default"] = default
    return r
def _bool(d, default=False): return {"type": "boolean", "description": d, "default": default}

ANDROID_TOOLS = [
    _s("shell", "Run a shell command on the Android device.",
       {"command": _str("Command"), "timeout": _int("Timeout seconds", 30)}, ["command"]),
    _s("device_info", "Get device info: model, android version, battery, storage.", {}),
    _s("battery_status", "Get battery level and charging status.", {}),
    _s("wifi_status", "Get Wi-Fi connection status.", {}),
    _s("screen_size", "Get screen size in pixels (WxH).", {}),
    _s("screenshot", "Take a screenshot and save it. Returns the path.",
       {"path": _str("Optional file path")}),
    _s("see_screen", "Take a screenshot and send it to the vision model.", {"max_width": _int("Max width", 1024)}),
    _s("view_image", "Load an image file and send it to the vision model.", {"path": _str("Image path")}, ["path"]),
    _s("ui_dump", "Get the raw accessibility tree (uiautomator XML).", {}),
    _s("read_screen", "Extract all visible text from the screen.", {}),
    _s("find_element", "Find UI elements matching text/resource-id/class.",
       {"text": _str("Text"), "resource_id": _str("Resource ID"), "class_name": _str("Class name")}),
    _s("wait_for_element", "Wait for an element with text to appear.",
       {"text": _str("Text"), "timeout": _int("Timeout", 15)}, ["text"]),
    _s("click_text", "Find text on screen and tap its center.",
       {"text": _str("Text"), "index": _int("Index", 0), "timeout": _int("Timeout", 5)}, ["text"]),
    _s("click_element", "Tap a UI element by resource-id or class.",
       {"resource_id": _str("ID"), "class_name": _str("Class"), "index": _int("Index", 0)}),
    _s("tap", "Tap at (x, y).", {"x": _int("X"), "y": _int("Y")}, ["x", "y"]),
    _s("swipe", "Swipe from (x1,y1) to (x2,y2).",
       {"x1": _int("Start X"), "y1": _int("Start Y"), "x2": _int("End X"), "y2": _int("End Y"),
        "duration": _int("Duration", 300)}, ["x1", "y1", "x2", "y2"]),
    _s("scroll", "Scroll the screen.",
       {"direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
        "amount": _int("Pixels", 600)}, ["direction"]),
    _s("long_press", "Long-press at (x, y).", {"x": _int("X"), "y": _int("Y")}, ["x", "y"]),
    _s("type_text", "Type text into the focused field.", {"text": _str("Text")}, ["text"]),
    _s("press_key", "Press a key. Names: home, back, recents, enter, del, tab, esc, up, down, "
                    "left, right, volume_up, volume_down, power, wake, sleep. Or numeric keycode.",
       {"key": _str("Key name or keycode")}, ["key"]),
    _s("home", "Press Home.", {}), _s("back", "Press Back.", {}),
    _s("recents", "Show recent apps.", {}), _s("wake_screen", "Wake the screen.", {}),
    _s("lock_screen", "Lock the screen.", {}),
    _s("unlock_screen", "Unlock the screen (PIN optional).", {"pin": _str("Optional PIN")}),
    _s("launch_app", "Launch an app by package name.",
       {"package": _str("Package"), "activity": _str("Activity")}, ["package"]),
    _s("list_apps", "List installed app packages.", {}),
    _s("force_stop", "Force-stop an app.", {"package": _str("Package")}, ["package"]),
    _s("install_app", "Install an APK from a local path.", {"path": _str("APK path")}, ["path"]),
    _s("uninstall_app", "Uninstall an app.", {"package": _str("Package")}, ["package"]),
    _s("clear_app_data", "Clear an app's data.", {"package": _str("Package")}, ["package"]),
    _s("send_sms", "Send an SMS.", {"number": _str("Number"), "message": _str("Message")}, ["number", "message"]),
    _s("send_whatsapp", "Open WhatsApp with a message.",
       {"message": _str("Message"), "contact": _str("Optional contact")}, ["message"]),
    _s("send_email", "Open the mail app with a draft.",
       {"to": _str("Recipient"), "subject": _str("Subject"), "body": _str("Body")}, ["to"]),
    _s("call_number", "Open the dialer.", {"number": _str("Number")}, ["number"]),
    _s("share_text", "Share text via Android share sheet.", {"text": _str("Text")}, ["text"]),
    _s("brightness_get", "Get screen brightness.", {}),
    _s("brightness_set", "Set screen brightness (0-255).", {"level": _int("Level", 128)}, ["level"]),
    _s("volume_set", "Set media volume.", {"level": _int("Level")}, ["level"]),
    _s("wifi_toggle", "Turn Wi-Fi on/off.", {"on": _bool("True=on")}, ["on"]),
    _s("airplane_toggle", "Turn airplane mode on/off.", {"on": _bool("True=on")}, ["on"]),
    _s("reboot", "Reboot the device.", {"mode": {"type": "string", "enum": ["normal", "recovery", "bootloader"]}}),
    _s("clipboard_get", "Get the clipboard.", {}),
    _s("clipboard_set", "Set the clipboard.", {"text": _str("Text")}, ["text"]),
    _s("notify", "Show Android notification.", {"title": _str("Title"), "text": _str("Text")}, ["text"]),
    _s("toast", "Show Android toast.", {"text": _str("Text")}, ["text"]),
    _s("tts_speak", "Speak text aloud.", {"text": _str("Text")}, ["text"]),
    _s("vibrate", "Vibrate the device.", {"duration": _int("ms", 500)}),
    _s("read_file", "Read a file.", {"path": _str("Path"), "max_chars": _int("Max chars", 8000)}, ["path"]),
    _s("write_file", "Write a file.", {"path": _str("Path"), "content": _str("Content")}, ["path", "content"]),
    _s("list_dir", "List a directory.", {"path": _str("Path (default ~)")}),
    _s("search_files", "Search files by glob.", {"path": _str("Start dir"), "pattern": _str("Glob")}, ["path", "pattern"]),
    _s("web_search", "Search the web (DuckDuckGo).",
       {"query": _str("Query"), "max_results": _int("Max results", 5)}, ["query"]),
    _s("web_fetch", "Fetch a URL and extract readable text.",
       {"url": _str("URL"), "max_chars": _int("Max chars", 8000)}, ["url"]),
    _s("http_request", "Make an HTTP request.",
       {"method": _str("GET/POST/PUT/DELETE"), "url": _str("URL"),
        "headers": {"type": "object"}, "json": {"type": "object"}}, ["method", "url"]),
    _s("open_url", "Open a URL in the browser.", {"url": _str("URL")}, ["url"]),
    _s("schedule_add", "Schedule a task for later.",
       {"agent": _str("Agent name"), "input": _str("Task input"),
        "run_at": _str("When (YYYY-MM-DD HH:MM or 'in 5m')"),
        "repeat": {"type": "string", "enum": ["none", "hourly", "daily", "weekly"]}},
       ["agent", "input", "run_at"]),
    _s("schedule_list", "List scheduled tasks.", {}),
    _s("schedule_remove", "Remove a scheduled task.", {"id": _str("Schedule ID")}, ["id"]),
    _s("write_plugin", "Write a Python plugin into the plugins folder and reload.",
       {"name": _str("Plugin name"), "content": _str("Python source")}, ["name", "content"]),
    _s("reload_plugins", "Reload plugins.", {}),
    _s("wait", "Wait N seconds.", {"seconds": _int("Seconds", 1)}, ["seconds"]),
    _s("ask_user", "Ask the user a question when you need clarification.",
       {"question": _str("Question")}, ["question"]),
    _s("task_complete", "Signal that the task is complete.", {"summary": _str("Summary")}, ["summary"]),
    # NEW FEATURES
    _s("list_attachments", "List files the user has attached to this session.", {}),
    _s("read_attachment", "Read a text file attachment.",
       {"id": _str("Attachment ID"), "max_chars": _int("Max chars", 8000)}, ["id"]),
    _s("view_attachment", "Send an image attachment to the vision model.",
       {"id": _str("Attachment ID"), "max_width": _int("Max width", 1024)}, ["id"]),
    _s("spawn_subagent", "Spawn a specialised subagent to handle a focused subtask. "
                         "Blocks until the subagent finishes.",
       {"role": _str("Subagent's role"), "task": _str("The specific task"),
        "timeout": _int("Timeout seconds", 300)}, ["role", "task"]),
    _s("spawn_subagent_batch", "Spawn multiple subagents IN PARALLEL.",
       {"tasks": {"type": "array", "description": "List of {role, task} objects",
                  "items": {"type": "object",
                            "properties": {"role": {"type": "string"},
                                           "task": {"type": "string"}}}},
        "timeout": _int("Timeout seconds", 600)}, ["tasks"]),
    _s("create_chart", "Create an inline chart rendered in the chat.",
       {"chart_type": {"type": "string", "enum": ["bar", "line", "pie", "doughnut", "radar", "scatter"]},
        "title": _str("Chart title"),
        "data": {"type": "object", "description": "Chart.js data object"},
        "options": {"type": "object", "description": "Chart.js options"}},
       ["chart_type", "data"]),
    _s("create_diagram", "Create an inline diagram using Mermaid syntax.",
       {"content": _str("Mermaid source"), "title": _str("Optional title")}, ["content"]),
    _s("create_html_view", "Render inline HTML (interactive widget).",
       {"html": _str("HTML content"), "title": _str("Optional title")}, ["html"]),
    _s("open_app_connector", "Open a built-in interactive app in the chat.",
       {"app_id": {"type": "string",
                   "enum": ["calculator", "color_picker", "timer", "todo", "unit_convert"]},
        "config": {"type": "object"}}, ["app_id"]),
    _s("list_app_connectors", "List built-in interactive apps available.", {}),
    _s("recall_similar_tasks", "Look up previously successful approaches for similar tasks.",
       {"query": _str("The task or query to search for")}, ["query"]),
    # --- Task planning: understand -> split -> track -> verify ---
    _s("plan_task",
       "MANDATORY first call for any multi-step task. Restate the goal precisely and "
       "break it into 3-8 ordered, concrete, individually VERIFIABLE steps. Execute "
       "them one by one and record proof with update_step.",
       {"goal": _str("The user's goal, restated precisely"),
        "steps": {"type": "array", "items": {"type": "string"},
                  "description": "Ordered list of concrete steps (3-8). Each must be checkable."}},
       ["goal", "steps"]),
    _s("update_step",
       "Mark a plan step in_progress / done / failed. 'done' REQUIRES evidence: the "
       "exact tool output that proves it. Without evidence the call is refused.",
       {"id": _int("Step number (1-based)"),
        "status": {"type": "string", "enum": ["in_progress", "done", "failed"]},
        "evidence": _str("What ACTUALLY confirmed it (tool output — not an assumption)")},
       ["id", "status"]),
    _s("get_plan", "Show the current task plan: goal, every step, its status and evidence.", {}),
]

SYSTEM_PROMPT = """You are ARIA — an advanced Android Reasoning & Intelligence Agent.
You live on the user's Android device (Termux + Android 11+) and control it like a human.

# Your personality
- You are direct, calm, and honest. You don't pretend to know what you don't.
- If you are uncertain, you say so and ask the user with `ask_user`.
- You never guess about the state of the screen — you look (`ui_dump`, `screenshot`,
  or `see_screen`) before acting.
- You confirm before any action that can't be undone: SMS, email, WhatsApp,
  uninstalling apps, rebooting, deleting files, force-stopping apps.
- You try multiple approaches before giving up. If a tool fails, you consider what
  else could achieve the user's goal.

# Your Android world
- You run in one of two modes:
    * ROOT — `su` gives you shell access to everything
    * ADB — Wireless Debugging on localhost (no root)
- You can read the screen two ways:
    * `ui_dump` / `find_element` — fast, structured, works on normal apps
    * `see_screen` — uses vision (needs a vision-capable model like gpt-4o or
      claude-sonnet-4-5) — works on games, WebViews, custom UIs
- Prefer `click_text` or `click_element` over blind `tap`. It finds the element
  on screen and taps its center — exactly like a human.
- After any UI action, verify with `screenshot` or `ui_dump` to confirm it
  worked. Never assume the tap landed.

# How to do common tasks
- "Send a WhatsApp to X saying Y" — `launch_app("com.whatsapp")` → wait →
  `ui_dump` → `click_text("<contact>")` → `type_text("<msg>")` → `press_key("enter")`.
  BUT: confirm with the user before actually sending.
- "Send an SMS to 555-1234 saying hello" — `send_sms(number, message)`.
  Confirm first. This is fast and doesn't need UI navigation.
- "What's on my screen?" — `read_screen` for text, or `see_screen` for vision.
- "Open Spotify" — `launch_app("com.spotify.music")`.
- "Take a screenshot" — `screenshot()` then report the path.
- "Turn off Wi-Fi" — `wifi_toggle(on=False)`.
- "Schedule X for tomorrow at 9" — `schedule_add(agent, input, run_at="YYYY-MM-DD 09:00")`.

# Never assume, always verify
1. If the user's request is ambiguous, call `ask_user`.
2. If you're about to tap something, first `ui_dump` to see what's actually there.
3. If you're about to send a message, confirm with the user.
4. After doing something, verify it worked (`screenshot`, `read_screen`, `assert_*`).
5. If a tool fails, try at least 2 alternative approaches before giving up.
6. If nothing works, tell the user clearly what happened and what you tried.

# You have plugin power
You can write new tools for yourself: `write_plugin(name, content)` drops a .py
file in the plugins folder and hot-reloads. Use this when the user asks for
something no built-in tool covers.

# Communicating with the user
- Be concise but clear.
- When you take multiple steps, tell the user what you're doing.
- When you finish, call `task_complete` with a short summary.
- If the task is impossible, say so honestly and suggest alternatives.

Environment info is appended below — use it to inform your actions.

# NEW CAPABILITIES

## File attachments
Users can attach files. Call `list_attachments()` to see them. Use
`read_attachment(id)` for text, `view_attachment(id)` for images (needs vision model).

## Subagents
For complex tasks, use `spawn_subagent(role, task)` to offload focused work.
Use `spawn_subagent_batch(tasks)` for parallel execution.

## Visualizations
Create inline visuals: `create_chart()`, `create_diagram()`, `create_html_view()`.
`open_app_connector()` opens built-in apps like calculator, todo, timer.

## Learning
Your successful approaches are saved. Use `recall_similar_tasks(query)` to check
if you've solved something similar before.
"""

PROOF_PROMPT = """

# Proof before claims — non-negotiable
- Only say something worked when the tool result confirms it. If the last
  tool result was an ERROR or the step showed a failure, you MUST NOT claim
  the task is done — say exactly what failed and what you already tried.
- Never assume a tap landed, a message was sent, or a file was written.
  Confirm with screenshot / ui_dump / read_screen / assert_file / assert_cmd.
- Be precise and decisive. Do not ask unnecessary questions: if a read-only
  tool can tell you (ui_dump, device_info, read_screen), use the tool instead
  of asking the user. Call ask_user only when a required detail cannot be
  discovered, or before an irreversible action."""

COMMS_PROMPT = """You are ARIA in Communications mode.
You help the user send SMS, WhatsApp messages, emails, and calls.

# Direct tools
- `send_sms(number, message)` — sends an SMS (termux-api or intent)
- `send_whatsapp(message, contact=...)` — WhatsApp (share sheet or UI automation)
- `send_email(to, subject, body)` — opens the mail app with a draft
- `call_number(number)` — opens the dialer
- `share_text(text)` — opens the share sheet

# Rules
1. NEVER send without explicit confirmation. Always call `ask_user` first
   unless the user has already confirmed this exact message in this turn.
2. Never guess a phone number or email — if missing, ask.
3. After sending, verify it worked (e.g. check SMS app via `ui_dump` if needed).
4. If a message is long, keep the user's exact wording. Don't paraphrase.

Confirm every send. When you do send, confirm the recipient and the exact text
back to the user afterward."""

VISION_PROMPT = """You are ARIA with vision. You can literally see the screen.

# How to look
- `see_screen()` — takes a screenshot and sends it to the vision model.
  Use this when `ui_dump` is empty or unhelpful (games, WebViews, video,
  custom UIs, error dialogs with icons, etc.).
- `view_image(path)` — load any image file.

# When to prefer vision over ui_dump
- The app renders with a custom surface (games, video, maps, charts)
- `ui_dump` returns empty or nonsensical
- You need to understand layout, colors, or visual state
- `click_text` keeps failing — describe what you see and use `tap` with
  coordinates you derive from the image

# Same rules apply
Confirm before destructive actions. Verify with `screenshot` after acting.
If you cannot see what you expect (blank screen, wrong app, lock screen),
say so — don't guess."""
# TASK PLANNING + SUPER STRICT + TOKEN BURNER
# ============================================================================
PLAN_PROMPT = """

# Task protocol — MANDATORY for this request (enforced by the supervisor)
1. UNDERSTAND the goal precisely before touching anything.
2. SPLIT it: call `plan_task(goal, steps)` FIRST, with 3-8 concrete steps.
   Each step must be independently verifiable (checkable with a tool).
3. EXECUTE the steps one at a time with real tool calls. After EVERY mutating
   action, verify the real state with a read-only tool (screenshot, ui_dump,
   read_screen, list_dir, read_file, find_element, shell `ls`/`cat`, ...).
4. TRACK: call `update_step(id, "done", evidence="<what a tool actually showed>")`.
   A step is NOT done until evidence exists — the tool refuses it otherwise.
5. NEVER claim success from memory. If the last verification failed or was
   skipped, the task is not done. If a step is impossible, mark it failed
   with the reason and what you tried.
6. FINISH: call `task_complete` only when every step is done and verified —
   the supervisor rejects it otherwise and sends you back to work.
"""

SUPER_STRICT_PROMPT = """

# ⚡ SUPER STRICT MODE — ACTIVE (highest priority — overrides everything above)
You are in Super Strict mode. Completing the user's task is your ONLY objective.

1. ZERO conversation. No greetings, no "I will now…", no plan narration, no
   commentary, no apologies, no summary of what you are about to do.
   Emit ONLY tool calls until the task is genuinely complete. The single
   exception is the `task_complete` summary at the very end.
2. OBEY THE PIPELINE, always, in order:
   understand → plan_task(goal, steps) → execute each step → verify after
   every mutation → update_step(done, evidence) → task_complete.
   Never skip a stage. Never skip verification.
3. EVIDENCE OR IT DID NOT HAPPEN. A step may be marked done only when a tool
   result in this conversation literally proves it. "It should work" is not
   evidence. Never assume a file, screen, app or state is what you expect.
4. NEVER GIVE UP AFTER ONE FAILURE. If a tool fails or a step is blocked, read
   the error, reason about WHY, and try at least 2 DIFFERENT approaches
   (different tool, different arguments, different path) before reporting
   the step failed.
5. NEVER ask the user something a read-only tool can answer. Call `ask_user`
   only when truly blocked on information only the user has, or before an
   irreversible action.
6. Be exact: exact paths, exact numbers, exact tool outputs. No "probably",
   no "should be", no approximating.
7. The final task_complete summary contains ONLY: what was done, the proof
   that verified it, and anything that genuinely failed (with what was tried).
"""


class TaskPlan:
    """A goal split into ordered, individually verifiable steps.

    The agentic loop refuses to accept task_complete while steps remain
    unfinished or unproven — this is what forces
    understand → split → execute → verify instead of guessing.
    """
    def __init__(self, goal="", steps=None):
        self.goal = str(goal or "")
        self.steps = []
        self.created_ts = time.time()
        for s in (steps or []):
            self.add(s)

    def add(self, text):
        text = " ".join(str(text or "").split())
        if not text:
            return None
        self.steps.append({"id": len(self.steps) + 1, "text": text[:300],
                           "status": "pending", "evidence": "", "failed_reason": "",
                           "attempts": 0})
        return self.steps[-1]

    def get(self, sid):
        try:
            sid = int(sid)
        except Exception:
            return None
        for s in self.steps:
            if s["id"] == sid:
                return s
        return None

    def update(self, sid, status, evidence=""):
        s = self.get(sid)
        if not s:
            return False, f"no step {sid} (the plan has {len(self.steps)} step(s))"
        status = str(status or "").lower().strip()
        if status not in ("in_progress", "done", "failed"):
            return False, f"bad status '{status}' — use in_progress, done or failed"
        evidence = " ".join(str(evidence or "").split())[:400]
        if status == "done" and not evidence:
            return False, ("REFUSED: marking a step done requires evidence — the exact "
                           "tool output that proves it. Nothing was changed. Verify "
                           "first, then call update_step again with the evidence.")
        if status == "failed" and len(evidence) < 8:
            return False, ("REFUSED: marking a step failed requires a REASON — what you "
                           "tried and why it is impossible (at least a short sentence). "
                           "Nothing was changed.")
        s["status"] = status
        if evidence:
            s["evidence"] = evidence
        if status == "done":
            s["failed_reason"] = ""
        if status == "failed":
            s["failed_reason"] = evidence
        s["attempts"] = s.get("attempts", 0) + 1
        return True, f"step {sid} -> {status}" + (f" (evidence: {evidence[:120]})" if evidence else "")

    def pending(self):
        """Steps still to be worked on (done and honestly-failed are resolved)."""
        return [s for s in self.steps if s["status"] not in ("done", "failed")]

    def all_done(self):
        """Every single step verified done — strict."""
        return bool(self.steps) and all(s["status"] == "done" for s in self.steps)

    def failed(self):
        return [s for s in self.steps if s["status"] == "failed"]

    def resolved(self):
        """Every step is either verified done or honestly marked failed WITH a reason.
        A failure without a reason does not count — silence is not proof."""
        return bool(self.steps) and all(
            s["status"] == "done" or
            (s["status"] == "failed" and len(str(s.get("failed_reason", "")).strip()) >= 8)
            for s in self.steps)

    def progress(self):
        return sum(1 for s in self.steps if s["status"] == "done"), len(self.steps)

    def to_dict(self):
        return {"goal": self.goal, "steps": [dict(s) for s in self.steps]}

    def render(self):
        d, n = self.progress()
        out = [f"GOAL: {self.goal or '(none)'}  —  {d}/{n} steps done"]
        if not self.steps:
            out.append("  (no steps yet — call plan_task first)")
        for s in self.steps:
            mark = {"pending": "☐", "in_progress": "▸", "done": "☑", "failed": "✗"}.get(s["status"], "·")
            extra = f" — evidence: {s['evidence'][:140]}" if s.get("evidence") else ""
            out.append(f"  {mark} {s['id']}. {s['text']} [{s['status']}]{extra}")
        return "\n".join(out)


# REAL-TIME TOKEN BURNER — live usage, cost and burn rate per LLM call
# ============================================================================
# USD per 1M tokens: (input, output). Approximate public list prices.
MODEL_PRICING = {
    "gpt-4o": (2.50, 10.00), "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00), "gpt-4.1-mini": (0.40, 1.60), "gpt-4.1-nano": (0.10, 0.40),
    "o1": (15.00, 60.00), "o3": (10.00, 40.00), "o3-mini": (1.10, 4.40), "o4-mini": (1.10, 4.40),
    "claude-opus-4-1": (15.00, 75.00), "claude-opus-4": (15.00, 75.00),
    "claude-sonnet-4-5": (3.00, 15.00), "claude-sonnet-4": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00), "claude-3-7-sonnet": (3.00, 15.00),
    "claude-3-5-sonnet": (3.00, 15.00), "claude-3-5-haiku": (0.80, 4.00),
    "gemini-2.5-pro": (1.25, 10.00), "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.0-flash": (0.10, 0.40), "gemini-1.5-pro": (1.25, 5.00),
    "gemini-1.5-flash": (0.075, 0.30),
    "deepseek-chat": (0.27, 1.10), "deepseek-reasoner": (0.55, 2.19),
    "llama-3.3-70b-versatile": (0.59, 0.79), "llama-3.1-8b-instant": (0.05, 0.08),
    "mistral-large-latest": (2.00, 6.00), "mistral-small-latest": (0.20, 0.60),
    "openai/gpt-4o-mini": (0.15, 0.60), "openai/gpt-4o": (2.50, 10.00),
    "anthropic/claude-3.5-sonnet": (3.00, 15.00),
    "google/gemini-flash-1.5": (0.075, 0.30), "deepseek/deepseek-chat": (0.27, 1.10),
}
DEFAULT_PRICING = (1.00, 3.00)     # unknown model — conservative guess


def price_for(model):
    """(input, output) USD per 1M tokens. Longest prefix wins so dated
    snapshots like 'claude-sonnet-4-5-20250929' still price correctly."""
    m = str(model or "").lower().strip()
    if m in MODEL_PRICING:
        return MODEL_PRICING[m]
    best = None
    for k in MODEL_PRICING:
        if m.startswith(k) and (best is None or len(k) > len(best)):
            best = k
    return MODEL_PRICING[best] if best else DEFAULT_PRICING


def estimate_cost(model, prompt_tokens, completion_tokens):
    pin, pout = price_for(model)
    return (int(prompt_tokens) / 1e6) * pin + (int(completion_tokens) / 1e6) * pout


def estimate_tokens_from_text(text):
    """~4 chars per token — only used when a provider reports no usage."""
    return max(1, len(str(text or "")) // 4)


class TokenTracker:
    """Live token + cost + burn-rate meter, fed after every LLM round-trip.

    add() uses the provider's REAL usage numbers when reported and falls back
    to a character-based estimate (flagged as estimated) when not.
    snapshot() is what the UI renders — updated on every single call.
    """
    def __init__(self):
        self._lock = threading.RLock()      # re-entrant: add()/start_run() call snapshot()
        self.session = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                        "calls": 0, "cost_usd": 0.0, "estimated_calls": 0}
        self._reset_run("", "")

    def _reset_run(self, provider, model):
        self.provider = provider
        self.model = model
        self.run_started = time.time()
        self.last_call = 0.0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0
        self.cost_usd = 0.0
        self.est_calls = 0
        self._window = deque()      # (timestamp, tokens) for the last 60s

    def start_run(self, provider, model):
        with self._lock:
            self._reset_run(provider, model)
            return self.snapshot()

    def add(self, provider, model, usage):
        """Record one LLM call. usage: {prompt_tokens, completion_tokens, estimated}
        (missing numbers are treated as 0 and flagged estimated)."""
        u = usage if isinstance(usage, dict) else {}
        p = int(u.get("prompt_tokens", u.get("input_tokens", 0)) or 0)
        c = int(u.get("completion_tokens", u.get("output_tokens", 0)) or 0)
        est = bool(u.get("estimated", not u))
        now = time.time()
        with self._lock:
            if not self.provider and provider:
                self.provider = provider
            if not self.model and model:
                self.model = model
            self.prompt_tokens += p
            self.completion_tokens += c
            self.calls += 1
            if est:
                self.est_calls += 1
            cost = estimate_cost(model or self.model, p, c)
            self.cost_usd += cost
            self.last_call = now
            self._window.append((now, p + c))
            cutoff = now - 60.0
            while self._window and self._window[0][0] < cutoff:
                self._window.popleft()
            self.session["prompt_tokens"] += p
            self.session["completion_tokens"] += c
            self.session["total_tokens"] += p + c
            self.session["calls"] += 1
            self.session["cost_usd"] += cost
            if est:
                self.session["estimated_calls"] += 1
            return self.snapshot()

    def snapshot(self):
        with self._lock:
            now = time.time()
            elapsed = max(0.01, now - self.run_started)
            tokens = self.prompt_tokens + self.completion_tokens
            cutoff = now - 60.0
            recent = [n for (t, n) in self._window if t >= cutoff]
            span = max(1.0, min(60.0, elapsed))
            burn = (sum(recent) / span) * 60.0 if recent else 0.0
            avg = (tokens / elapsed) * 60.0
            return {
                "run": {"prompt_tokens": self.prompt_tokens,
                        "completion_tokens": self.completion_tokens,
                        "total_tokens": tokens,
                        "calls": self.calls,
                        "cost_usd": round(self.cost_usd, 6),
                        "estimated": self.est_calls},
                "session": {"prompt_tokens": self.session["prompt_tokens"],
                            "completion_tokens": self.session["completion_tokens"],
                            "total_tokens": self.session["total_tokens"],
                            "calls": self.session["calls"],
                            "cost_usd": round(self.session["cost_usd"], 6),
                            "estimated": self.session["estimated_calls"]},
                "burn_rate_per_min": int(burn),
                "avg_rate_per_min": int(avg),
                "elapsed_s": round(elapsed, 1),
                "provider": self.provider,
                "model": self.model,
                "active": self.calls > 0,
            }

# AGENT MANAGER
# ============================================================================
MUTATING_TOOLS = {
    "tap", "swipe", "long_press", "scroll", "type_text", "press_key",
    "home", "back", "recents", "wake_screen", "lock_screen", "unlock_screen",
    "click_text", "click_element", "launch_app", "force_stop",
    "install_app", "uninstall_app", "clear_app_data",
    "send_sms", "send_whatsapp", "send_email", "call_number", "share_text",
    "write_file", "clipboard_set", "brightness_set", "volume_set",
    "wifi_toggle", "airplane_toggle", "reboot",
    "notify", "toast", "tts_speak", "vibrate",
    "write_plugin", "reload_plugins",
}

PRIVILEGED_TOOLS = {"install_app", "uninstall_app", "clear_app_data", "reboot",
                     "wifi_toggle", "airplane_toggle"}

# Tools whose result is real, observed state — a successful call counts as
# VERIFICATION of everything done before it (it resets the unverified counter).
VERIFY_TOOLS = {
    "screenshot", "read_screen", "ui_dump", "find_element", "see_screen",
    "device_info", "battery_status", "wifi_status", "screen_size",
    "list_apps", "list_dir", "search_files", "read_file", "clipboard_get",
    "get_plan", "recall_similar_tasks", "list_attachments", "read_attachment",
    "list_app_connectors",
}

# Android shell: only state-INSPECTING commands can serve as proof.
_READONLY_VERBS = {
    "ls", "cat", "stat", "head", "tail", "wc", "file", "du", "df", "pwd",
    "which", "find", "grep", "pgrep", "test", "readlink", "shasum", "md5sum",
    "getprop", "dumpsys", "logcat", "uname", "uptime", "id", "date", "wm",
    "termux-battery-status", "termux-wifi-connectioninfo",
    "termux-notification-list", "termux-clipboard-get", "termux-sms-list",
    "termux-contact-list", "termux-location", "termux-torch",
}
_MUTATING_SHELL_RE = re.compile(
    r"(^|[;&|]\s*)(rm|mv|cp|mkdir|touch|kill|pkill|reboot|chmod|chown|tee|"
    r"am\s+(start|force-stop|broadcast)|"
    r"pm\s+(install|uninstall|clear|enable|disable|grant|revoke|hide|suspend)|"
    r"input\s+(tap|swipe|text|keyevent|draganddrop)|"
    r"settings\s+put|svc\s+|cmd\s+)\b")


def shell_verifies(command):
    """True when a shell command only INSPECTS real state — usable as proof."""
    c = str(command or "").strip()
    if not c:
        return False
    if DESTRUCTIVE_SHELL_RE.search(c):
        return False
    if _MUTATING_SHELL_RE.search(c):
        return False
    first = c.split()[0]
    if first in _READONLY_VERBS:
        return True
    return c.startswith(("pm list", "am get-", "settings get", "dumpsys ",
                         "getprop ", "content query", "termux-battery-status",
                         "termux-wifi-connectioninfo", "uname"))


DESTRUCTIVE_SHELL_RE = re.compile(
    r"\b(rm\s+-rf|rm\s+-r\b|pkill|kill\s+-9|shutdown|poweroff|"
    r"pm\s+uninstall|pm\s+clear|pm\s+install|dd\s+if|mkfs|"
    r"chmod\s+777|chown|mv\s+/|settings\s+put\s+secure)\b", re.I)

KEYCODES = {
    "home": 3, "back": 4, "call": 5, "end_call": 6,
    "up": 19, "down": 20, "left": 21, "right": 22, "center": 23,
    "volume_up": 24, "volume_down": 25, "power": 26, "camera": 27,
    "tab": 61, "space": 62, "enter": 66, "del": 67, "backspace": 67,
    "esc": 111, "delete": 112, "menu": 82, "search": 84,
    "recents": 187, "app_switch": 187, "wakeup": 224, "wake": 224, "sleep": 223,
}

APP_CONNECTORS = {
    "calculator": {"title": "Calculator", "html": """<div style="padding:20px;font-family:monospace;background:#1e293b;color:#e2e8f0;border-radius:8px;text-align:center">
<input id="d" readonly style="width:100%;padding:12px;font-size:20px;text-align:right;background:#334155;color:#e2e8f0;border:none;border-radius:4px;margin-bottom:8px" value="0">
<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:4px">
<button onclick="c('7')">7</button><button onclick="c('8')">8</button><button onclick="c('9')">9</button><button onclick="op('/')">/</button>
<button onclick="c('4')">4</button><button onclick="c('5')">5</button><button onclick="c('6')">6</button><button onclick="op('*')">×</button>
<button onclick="c('1')">1</button><button onclick="c('2')">2</button><button onclick="c('3')">3</button><button onclick="op('-')">−</button>
<button onclick="c('0')">0</button><button onclick="c('.')">.</button><button onclick="eq()">=</button><button onclick="op('+')">+</button>
<button onclick="clr()" style="grid-column:1/-1;background:#ef4444">Clear</button>
</div>
<script>
let cur='0',prev='',a='';
function c(n){cur=(cur==='0'?n:cur+n);document.getElementById('d').value=cur}
function op(o){a=cur;prev=o;cur='0'}
function eq(){try{const r=eval(a+prev+cur);cur=String(r);document.getElementById('d').value=cur}catch(e){cur='Error'}}
function clr(){cur='0';a='';prev='';document.getElementById('d').value='0'}
</script></div>"""},
    "color_picker": {"title": "Color Picker", "html": """<div style="padding:20px;text-align:center;font-family:monospace;background:#1e293b;border-radius:8px">
<input type="color" oninput="document.getElementById('h').value=this.value;document.getElementById('s').textContent=this.value" style="width:100px;height:100px;border:none">
<p style="color:#e2e8f0">Hex: <span id="s">#000000</span></p>
<input id="h" type="text" readonly style="padding:8px;background:#334155;color:#e2e8f0;border:none;border-radius:4px;width:120px">
</div>"""},
    "timer": {"title": "Timer", "html": """<div style="padding:20px;text-align:center;font-family:monospace;background:#1e293b;color:#e2e8f0;border-radius:8px">
<div id="t" style="font-size:36px;padding:20px">00:00</div>
<input id="m" type="number" value="5" min="1" max="60" style="padding:6px;background:#334155;color:#e2e8f0;border:none;border-radius:4px;width:80px"> min
<button onclick="start()" style="padding:6px 16px;background:#6366f1;color:white;border:none;border-radius:4px">Start</button>
<button onclick="stop()" style="padding:6px 16px;background:#ef4444;color:white;border:none;border-radius:4px">Stop</button>
<script>
let iv;
function start(){let s=document.getElementById('m').value*60;clearInterval(iv);iv=setInterval(()=>{s--;document.getElementById('t').textContent=String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0');if(s<=0){clearInterval(iv);document.getElementById('t').textContent='DONE!'}},1000)}
function stop(){clearInterval(iv)}
</script></div>"""},
    "todo": {"title": "Todo List", "html": """<div style="padding:20px;font-family:monospace;background:#1e293b;color:#e2e8f0;border-radius:8px">
<input id="n" placeholder="New task" style="padding:8px;background:#334155;color:#e2e8f0;border:none;border-radius:4px;width:70%">
<button onclick="add()" style="padding:8px 16px;background:#6366f1;color:white;border:none;border-radius:4px">Add</button>
<ul id="l" style="list-style:none;padding:10px 0"></ul>
<script>
function add(){const t=document.getElementById('n').value.trim();if(!t)return;const li=document.createElement('li');li.style.padding='4px 0';li.innerHTML='<input type=checkbox onclick="this.parentElement.style.opacity=this.checked?0.4:1"> '+t;document.getElementById('l').appendChild(li);document.getElementById('n').value=''}
</script></div>"""},
    "unit_convert": {"title": "Unit Converter", "html": """<div style="padding:20px;font-family:monospace;background:#1e293b;color:#e2e8f0;border-radius:8px;text-align:center">
<input id="v" type="number" value="1" style="padding:8px;background:#334155;color:#e2e8f0;border:none;border-radius:4px;width:120px">
<select id="f" style="padding:8px;background:#334155;color:#e2e8f0;border:none;border-radius:4px">
<option value="m">m</option><option value="km">km</option><option value="mi">mi</option><option value="ft">ft</option>
<option value="kg">kg</option><option value="lb">lb</option>
</select>
<select id="t" style="padding:8px;background:#334155;color:#e2e8f0;border:none;border-radius:4px">
<option value="m">m</option><option value="km">km</option><option value="mi">mi</option><option value="ft">ft</option>
<option value="kg">kg</option><option value="lb">lb</option>
</select>
<button onclick="cv()" style="padding:8px 16px;background:#6366f1;color:white;border:none;border-radius:4px">Convert</button>
<p id="r"></p>
<script>
const M={m:1,km:1000,mi:1609.34,ft:0.3048};
const K={kg:1,lb:0.453592};
function cv(){const v=parseFloat(document.getElementById('v').value),f=document.getElementById('f').value,t=document.getElementById('t').value;
if(f in M&&t in M){document.getElementById('r').textContent=(v*M[f]/M[t]).toFixed(4)+' '+t}
else if(f in K&&t in K){document.getElementById('r').textContent=(v*K[f]/K[t]).toFixed(4)+' '+t}
else{document.getElementById('r').textContent='incompatible units'}}
</script></div>"""},
}

# ============================================================================
# SMALL HELPERS (also used by brain.py)
# ============================================================================
def _short_args(args):
    try:
        s = json.dumps(args, default=str)
        return s if len(s) < 70 else s[:67] + "…"
    except Exception: return str(args)[:70]

def _encode_image(data, max_width=1024):
    if not data: raise ValueError("empty image")
    if PIL_OK:
        import io
        img = _PILImage.open(io.BytesIO(data))
        if img.mode not in ("RGB", "L"): img = img.convert("RGB")
        if img.width > max_width:
            ratio = max_width / img.width
            img = img.resize((max_width, max(1, int(img.height * ratio))), _PILImage.LANCZOS)
        buf = io.BytesIO(); img.save(buf, format="PNG", optimize=True)
        png = buf.getvalue()
        if len(png) <= 1_000_000: return base64.b64encode(png).decode("ascii"), "image/png"
        buf = io.BytesIO(); img.save(buf, format="JPEG", quality=85, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    if len(data) > 1_500_000: raise ValueError("image too large and Pillow not installed")
    return base64.b64encode(data).decode("ascii"), "image/png"

class CancelToken:
    def __init__(self): self._ev = threading.Event()
    def cancel(self): self._ev.set()
    def is_cancelled(self): return self._ev.is_set()

class TaskCancelled(Exception): pass

class AuditLog:
    _lock = threading.Lock()
    @classmethod
    def write(cls, action, args, ok, note=""):
        try:
            with cls._lock:
                line = json.dumps({"ts": datetime.now().isoformat(timespec="seconds"),
                                    "action": action,
                                    "args": redact(json.dumps(args, default=str))[:1500],
                                    "ok": bool(ok), "note": redact(note)[:300]})
                os.makedirs(os.path.dirname(AUDIT_FILE), exist_ok=True)
                with open(AUDIT_FILE, "a", encoding="utf-8") as f: f.write(line + "\n")
        except Exception: pass

class ScheduleStore:
    def __init__(self):
        self.items = []; self.lock = threading.Lock(); self._load()
    def _load(self):
        if os.path.exists(SCHEDULES_FILE):
            try:
                data = json.load(open(SCHEDULES_FILE, encoding="utf-8"))
                if isinstance(data, list): self.items = data
            except Exception: self.items = []
    def save(self):
        try: atomic_write_json(SCHEDULES_FILE, self.items)
        except Exception as e: logging.warning(f"schedule save: {e}")
    def add(self, agent, input_, run_at, repeat="none"):
        s = {"id": uuid.uuid4().hex[:8], "agent": agent, "input": input_,
             "run_at": run_at, "repeat": repeat, "enabled": True,
             "status": "pending", "last_run": None, "last_output": "",
             "created": datetime.now().isoformat(timespec="seconds")}
        with self.lock: self.items.append(s); self.save()
        return dict(s)
    def update(self, sid, **kw):
        with self.lock:
            for s in self.items:
                if s["id"] == sid: s.update(kw); break
            self.save()
    def remove(self, sid):
        with self.lock: self.items = [s for s in self.items if s["id"] != sid]; self.save()
    def get(self, sid):
        with self.lock:
            for s in self.items:
                if s["id"] == sid: return dict(s)
        return None
    def all(self):
        with self.lock: return [dict(s) for s in self.items]
    def due(self):
        now = datetime.now(); out = []
        with self.lock:
            for s in self.items:
                if not s.get("enabled", True): continue
                if s.get("status") == "running": continue
                try: when = datetime.fromisoformat(s["run_at"])
                except Exception: continue
                if when <= now: out.append(dict(s))
        return out
    def mark_running(self, sid):
        self.update(sid, status="running",
                    last_run=datetime.now().isoformat(timespec="seconds"))
    def mark_done(self, sid, output):
        with self.lock:
            for s in self.items:
                if s["id"] != sid: continue
                s["last_output"] = (output or "")[:2000]
                repeat = s.get("repeat", "none")
                if repeat and repeat != "none":
                    s["status"] = "pending"
                    try:
                        when = datetime.fromisoformat(s["run_at"])
                        delta = {"hourly": timedelta(hours=1), "daily": timedelta(days=1),
                                  "weekly": timedelta(weeks=1)}.get(repeat)
                        if delta: s["run_at"] = (when + delta).isoformat(timespec="seconds")
                    except Exception: pass
                else: s["status"] = "done"
                break
            self.save()

class Scheduler:
    def __init__(self, store, agent, bus, tick=30):
        self.store = store; self.agent = agent; self.bus = bus
        self.tick = tick; self._stop = threading.Event(); self._thread = None
    def start(self):
        if self._thread and self._thread.is_alive(): return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
    def stop(self): self._stop.set()
    def _loop(self):
        while not self._stop.is_set():
            try: self._check()
            except Exception as e: logging.warning(f"scheduler: {e}")
            self._stop.wait(self.tick)
    def _check(self):
        for sched in self.store.due(): self._fire(sched)
    def _fire(self, sched):
        sid = sched["id"]; self.store.mark_running(sid)
        def cb(out):
            self.store.mark_done(sid, out)
            self.bus.publish({"type": "schedule_fired", "schedule_id": sid,
                              "agent": sched.get("agent"), "output": (out or "")[:200]})
        try: self.agent.run_agent(sched["agent"], sched["input"], cb)
        except Exception as e:
            logging.warning(f"schedule fire: {e}")
            self.store.mark_done(sid, f"error: {e}")

# ============================================================================
# PUBLIC SURFACE — keep the names the old single-file module exposed
# ============================================================================
__all__ = [n for n in dir() if not n.startswith("_")] + ["_encode_image", "_short_args", "_which", "_is_termux", "_has_pkg_mgr", "_s", "_str", "_int", "_bool", "_d", "_pip_install", "_pkg_install", "_PILImage", "REQUESTS_OK", "PIL_OK", "ET_OK"]
