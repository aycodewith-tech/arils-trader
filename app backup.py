#!/usr/bin/env python3
"""
ARIA — Android Reasoning & Intelligence Agent
==============================================
A human-like AI agent that controls your Android device.

Works on Termux (Android 11+) via:
  • ROOT — su shell, full system access
  • ADB — Wireless Debugging on localhost (non-root)

Usage:
    python3 aria.py                          # auto-opens browser UI
    python3 aria.py --headless --input "..." # one-shot run
    python3 aria.py --port 8790              # custom port
    python3 aria.py --selftest               # offline checks
    python3 aria.py --pair <port> <code>     # pair via wireless debugging

First run:
    ARIA will auto-install missing packages, detect your device,
    and print pairing instructions if needed. The UI opens in
    your browser automatically.
"""
from __future__ import annotations

import os, sys, re, json, time, uuid, queue, shlex, shutil, signal, socket
import base64, hashlib, threading, subprocess, tempfile, argparse, platform
import logging, webbrowser, textwrap
from datetime import datetime, timedelta
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from typing import Optional, Any

# ============================================================================
# SECTION 1 — BOOTSTRAP: auto-install missing deps
# ============================================================================
VERSION = "ARIA 1.0.0"
BRAND = "ARIA"
TAGLINE = "Android Reasoning & Intelligence Agent"

def _which(cmd: str) -> bool:
    return shutil.which(cmd) is not None

def _is_termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "") or os.path.exists("/data/data/com.termux")

def _has_pkg_mgr() -> bool:
    return _which("pkg")

def _pip_install(pkg: str) -> bool:
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", pkg],
                            capture_output=True, timeout=120)
        return r.returncode == 0
    except Exception:
        return False

def _pkg_install(pkg: str) -> bool:
    if not _has_pkg_mgr():
        return False
    try:
        print(f"  installing {pkg}...", file=sys.stderr, flush=True)
        r = subprocess.run(["pkg", "install", "-y", pkg],
                            capture_output=True, timeout=300)
        return r.returncode == 0
    except Exception:
        return False

def bootstrap_dependencies() -> None:
    """Auto-install Python and Termux deps when missing."""
    print(f"[{BRAND}] checking dependencies...", file=sys.stderr)

    # Python packages
    py_pkgs = {
        "requests": "requests",
        "PIL": "Pillow",
    }
    for module, pip_name in py_pkgs.items():
        try:
            __import__(module)
        except ImportError:
            print(f"  missing python module: {module} — installing {pip_name}",
                  file=sys.stderr, flush=True)
            if not _pip_install(pip_name):
                print(f"  ⚠ could not install {pip_name}", file=sys.stderr)

    # Termux packages (Android-only)
    if _is_termux() and _has_pkg_mgr():
        termux_pkgs = []
        if not _which("adb"):
            termux_pkgs.append("android-tools")
        if not _which("termux-open-url"):
            termux_pkgs.append("termux-api")
        if not _which("python3"):
            pass  # we're running
        for pkg in termux_pkgs:
            print(f"  installing termux package: {pkg}", file=sys.stderr, flush=True)
            _pkg_install(pkg)

# Run bootstrap before importing optional deps
bootstrap_dependencies()

# ---- optional imports (post-bootstrap) ----
try:
    import requests
    REQUESTS_OK = True
except ImportError:
    REQUESTS_OK = False

try:
    from PIL import Image as _PILImage
    PIL_OK = True
except ImportError:
    PIL_OK = False

try:
    import xml.etree.ElementTree as ET
    ET_OK = True
except ImportError:
    ET_OK = False


# ============================================================================
# SECTION 2 — CONSTANTS
# ============================================================================
ARIA_HOME = os.path.expanduser("~/.aria")
SETTINGS_FILE = os.path.join(ARIA_HOME, "settings.json")
SESSIONS_FILE = os.path.join(ARIA_HOME, "sessions.json")
HISTORY_FILE = os.path.join(ARIA_HOME, "history.json")
SCHEDULES_FILE = os.path.join(ARIA_HOME, "schedules.json")
AUDIT_FILE = os.path.join(ARIA_HOME, "audit.log")
PLUGINS_DIR = os.path.join(ARIA_HOME, "plugins")
LOG_FILE = os.path.join(ARIA_HOME, "aria.log")
SHORTCUTS_DIR = os.path.expanduser("~/.shortcuts")  # Termux:Widget

DEFAULT_PORT = 8790

for _d in (ARIA_HOME, PLUGINS_DIR):
    os.makedirs(_d, exist_ok=True)

logging.basicConfig(filename=LOG_FILE, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")

# ARIA brand palette
COLORS = {
    "bg":      "#0f172a",   # slate 900
    "panel":   "#1e293b",   # slate 800
    "panel2":  "#334155",   # slate 700
    "border":  "#475569",
    "text":    "#e2e8f0",
    "dim":     "#94a3b8",
    "primary": "#6366f1",   # indigo
    "accent":  "#8b5cf6",   # violet
    "success": "#10b981",
    "warning": "#f59e0b",
    "danger":  "#ef4444",
    "info":    "#06b6d4",
}

PROVIDERS = {
    "openai": {
        "label": "OpenAI",
        "default_model": "gpt-4o-mini",
        "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1",
                   "o4-mini", "o3-mini", "o1", "o3"],
        "vision_models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini",
                          "gpt-4.1", "gpt-4-turbo", "o1", "o3"],
        "key_env": "OPENAI_API_KEY",
        "key_url": "https://platform.openai.com/api-keys",
        "adapter": "openai",
    },
    "anthropic": {
        "label": "Anthropic",
        "default_model": "claude-sonnet-4-5",
        "models": ["claude-sonnet-4-5", "claude-opus-4-1",
                   "claude-haiku-4-5", "claude-3-5-sonnet-latest"],
        "vision_models": ["claude-sonnet-4-5", "claude-opus-4-1",
                          "claude-haiku-4-5", "claude-3-5-sonnet-latest"],
        "key_env": "ANTHROPIC_API_KEY",
        "key_url": "https://console.anthropic.com/settings/keys",
        "adapter": "anthropic",
    },
    "gemini": {
        "label": "Google Gemini",
        "default_model": "gemini-2.0-flash",
        "models": ["gemini-2.0-flash", "gemini-1.5-flash-latest",
                   "gemini-1.5-pro-latest"],
        "vision_models": ["gemini-2.0-flash", "gemini-1.5-flash-latest",
                          "gemini-1.5-pro-latest"],
        "key_env": "GEMINI_API_KEY",
        "key_url": "https://aistudio.google.com/app/apikey",
        "adapter": "gemini",
    },
    "deepseek": {
        "label": "DeepSeek",
        "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "vision_models": [],
        "key_env": "DEEPSEEK_API_KEY",
        "key_url": "https://platform.deepseek.com/api_keys",
        "adapter": "openai",
        "base_url": "https://api.deepseek.com/chat/completions",
    },
    "groq": {
        "label": "Groq",
        "default_model": "llama-3.3-70b-versatile",
        "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "vision_models": [],
        "key_env": "GROQ_API_KEY",
        "key_url": "https://console.groq.com/keys",
        "adapter": "openai",
        "base_url": "https://api.groq.com/openai/v1/chat/completions",
    },
    "openrouter": {
        "label": "OpenRouter",
        "default_model": "openai/gpt-4o-mini",
        "models": ["openai/gpt-4o-mini", "anthropic/claude-3.5-sonnet",
                   "google/gemini-flash-1.5", "deepseek/deepseek-chat"],
        "vision_models": ["openai/gpt-4o-mini", "openai/gpt-4o",
                          "anthropic/claude-3.5-sonnet"],
        "key_env": "OPENROUTER_API_KEY",
        "key_url": "https://openrouter.ai/keys",
        "adapter": "openai",
        "base_url": "https://openrouter.ai/api/v1/chat/completions",
    },
    "mistral": {
        "label": "Mistral",
        "default_model": "mistral-small-latest",
        "models": ["mistral-small-latest", "mistral-large-latest"],
        "vision_models": ["pixtral-12b-2409"],
        "key_env": "MISTRAL_API_KEY",
        "key_url": "https://console.mistral.ai/api-keys/",
        "adapter": "openai",
        "base_url": "https://api.mistral.ai/v1/chat/completions",
    },
}

# ============================================================================
# SECTION 3 — FILE UTILITIES
# ============================================================================
def atomic_write(path: str, text: str, mode: Optional[int] = None) -> None:
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".aria_", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text or "")
            f.flush()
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

def atomic_write_json(path: str, data: Any, mode: Optional[int] = None) -> None:
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False), mode)

def redact(s: str) -> str:
    if not s: return s
    return re.sub(r"(sk-[A-Za-z0-9_\-]{8,}|ghp_\w{20,}|xoxb-\w{10,}|AKIA[0-9A-Z]{16})",
                  "[REDACTED]", str(s))

def safe_filename(s: str) -> str:
    return re.sub(r"[^\w\-.]", "_", str(s)) or "x"

def shq(s: str) -> str:
    return shlex.quote(str(s))


# ============================================================================
# SECTION 4 — ANDROID DEVICE ABSTRACTION
# ============================================================================
class AndroidDevice:
    """
    Unified interface to Android via root (su) or ADB (Wireless Debugging).

    Modes:
      'root' — su shell, all system access, no pairing needed
      'adb'  — Wireless Debugging on localhost (Android 11+)
      'none' — no access; UI shows pairing instructions
    """

    def __init__(self):
        self.mode: str = "none"
        self.serial: Optional[str] = None
        self.info: dict = {}
        self._detect()

    # ---------- detection ----------
    def _detect(self) -> None:
        if self._try_root():
            self.mode = "root"
        elif self._try_adb():
            self.mode = "adb"
        if self.mode != "none":
            self._load_info()

    def refresh_mode(self) -> bool:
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

    def _try_root(self) -> bool:
        if not _which("su"):
            return False
        try:
            r = subprocess.run(["su", "-c", "id"], capture_output=True,
                                text=True, timeout=4)
            return "uid=0" in (r.stdout or "")
        except Exception:
            return False

    def _try_adb(self) -> bool:
        if not _which("adb"):
            return False
        try:
            r = subprocess.run(["adb", "devices"], capture_output=True,
                                text=True, timeout=6)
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
        except Exception:
            pass
        return False

    def _load_info(self) -> None:
        props = {
            "model":        "ro.product.model",
            "manufacturer": "ro.product.manufacturer",
            "android":      "ro.build.version.release",
            "sdk":          "ro.build.version.sdk",
            "brand":        "ro.product.brand",
        }
        for k, prop in props.items():
            ok, out = self.shell(f"getprop {prop}")
            if ok and out.strip():
                self.info[k] = out.strip()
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

    # ---------- shell ----------
    def shell(self, cmd: str, timeout: int = 30) -> tuple[bool, str]:
        """Route a shell command through su or adb shell."""
        if self.mode == "root":
            return self._su(cmd, timeout)
        if self.mode == "adb":
            return self._adb_shell(cmd, timeout)
        return False, "no device access (pair ADB or run on rooted device)"

    def _su(self, cmd: str, timeout: int) -> tuple[bool, str]:
        try:
            r = subprocess.run(["su", "-c", cmd], capture_output=True,
                                text=True, timeout=timeout)
            out = (r.stdout or "")
            # Always keep stderr: Android tools (uiautomator, am, svc, input)
            # write their real message to stderr while still exiting 0.
            if r.stderr:
                out = (out + r.stderr) if out else r.stderr
            return r.returncode == 0, out
        except subprocess.TimeoutExpired:
            return False, f"timeout ({timeout}s)"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    def _adb_shell(self, cmd: str, timeout: int) -> tuple[bool, str]:
        try:
            r = subprocess.run(["adb", "-s", self.serial, "shell", cmd],
                                capture_output=True, text=True, timeout=timeout)
            out = (r.stdout or "")
            # Always keep stderr — see _su() above.
            if r.stderr:
                out = (out + r.stderr) if out else r.stderr
            return r.returncode == 0, out
        except subprocess.TimeoutExpired:
            return False, f"timeout ({timeout}s)"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- screenshots ----------
    def screenshot_bytes(self) -> Optional[bytes]:
        """Return raw PNG bytes. Handles both root and adb paths."""
        if self.mode == "root":
            try:
                r = subprocess.run(["su", "-c", "screencap -p"],
                                    capture_output=True, timeout=15)
                if r.returncode == 0 and r.stdout[:8] == b'\x89PNG\r\n\x1a\n':
                    return r.stdout
            except Exception:
                pass
        elif self.mode == "adb":
            # exec-out is binary-safe on modern adb
            try:
                r = subprocess.run(["adb", "-s", self.serial, "exec-out",
                                     "screencap", "-p"],
                                    capture_output=True, timeout=15)
                if r.returncode == 0 and r.stdout[:8] == b'\x89PNG\r\n\x1a\n':
                    return r.stdout
            except Exception:
                pass
            # Fallback: file + pull
            try:
                self.shell("screencap -p /sdcard/_aria_shot.png")
                tmp = tempfile.mktemp(suffix=".png")
                subprocess.run(["adb", "-s", self.serial, "pull",
                                 "/sdcard/_aria_shot.png", tmp],
                                capture_output=True, timeout=15)
                if os.path.exists(tmp):
                    data = open(tmp, "rb").read()
                    try: os.remove(tmp)
                    except Exception: pass
                    if data[:8] == b'\x89PNG\r\n\x1a\n':
                        return data
            except Exception:
                pass
        return None

    # ---------- UI automation ----------
    def ui_dump(self) -> str:
        """Return the raw uiautomator XML (or empty string)."""
        # /data/local/tmp is writable by the shell UID on Android 11+;
        # /sdcard is not (scoped storage), so dumping there silently
        # produced an empty tree and every click_text() failed to find
        # anything. Try the reliable path first, then the legacy one.
        for target in ("/data/local/tmp/_aria_ui.xml",
                       "/sdcard/_aria_ui.xml"):
            ok, out = self.shell(
                f"uiautomator dump {target} >/dev/null 2>&1 && "
                f"cat {target}")
            if ok and out.strip().startswith("<?xml"):
                return out
        # Fallback: dump then pull (adb path)
        if self.mode == "adb":
            self.shell("uiautomator dump /data/local/tmp/_aria_ui.xml")
            tmp = tempfile.mktemp(suffix=".xml")
            subprocess.run(["adb", "-s", self.serial, "pull",
                             "/data/local/tmp/_aria_ui.xml", tmp],
                            capture_output=True, timeout=10)
            if os.path.exists(tmp):
                try:
                    data = open(tmp, encoding="utf-8", errors="replace").read()
                finally:
                    try: os.remove(tmp)
                    except Exception: pass
                if data.strip().startswith("<?xml"):
                    return data
        return ""

    def find_elements(self, text: Optional[str] = None,
                       resource_id: Optional[str] = None,
                       class_name: Optional[str] = None,
                       package: Optional[str] = None) -> list[dict]:
        """Parse the UI tree and return matching elements."""
        xml = self.ui_dump()
        if not xml or not ET_OK:
            return []
        try:
            root = ET.fromstring(xml)
        except Exception:
            return []
        results = []
        for node in root.iter("node"):
            a = node.attrib
            if text is not None and text not in (a.get("text", "") or ""):
                continue
            if resource_id and a.get("resource-id", "") != resource_id:
                continue
            if class_name and a.get("class", "") != class_name:
                continue
            if package and a.get("package", "") != package:
                continue
            bounds = a.get("bounds", "")
            m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
            if not m:
                continue
            x1, y1, x2, y2 = map(int, m.groups())
            results.append({
                "text": a.get("text", ""),
                "resource_id": a.get("resource-id", ""),
                "class": a.get("class", ""),
                "package": a.get("package", ""),
                "content_desc": a.get("content-desc", ""),
                "bounds": (x1, y1, x2, y2),
                "center": ((x1 + x2) // 2, (y1 + y2) // 2),
                "clickable": a.get("clickable", "false") == "true",
                "enabled": a.get("enabled", "true") == "true",
            })
        return results

    def click_element(self, text: Optional[str] = None,
                       resource_id: Optional[str] = None,
                       class_name: Optional[str] = None,
                       index: int = 0) -> tuple[bool, str]:
        matches = self.find_elements(text=text, resource_id=resource_id,
                                       class_name=class_name)
        if not matches:
            return False, f"no element matching text={text!r} id={resource_id!r}"
        if index >= len(matches):
            return False, f"only {len(matches)} matches, wanted index {index}"
        el = matches[index]
        cx, cy = el["center"]
        self.tap(cx, cy)
        label = el["text"] or el["content_desc"] or el["resource_id"] or "element"
        return True, f"tapped {label[:40]!r} at ({cx},{cy})"

    # ---------- basic input ----------
    def tap(self, x: int, y: int) -> tuple[bool, str]:
        return self.shell(f"input tap {int(x)} {int(y)}")

    def swipe(self, x1: int, y1: int, x2: int, y2: int,
               duration: int = 300) -> tuple[bool, str]:
        return self.shell(f"input swipe {int(x1)} {int(y1)} "
                          f"{int(x2)} {int(y2)} {int(duration)}")

    def type_text(self, text: str) -> tuple[bool, str]:
        """Android's `input text` needs `%s` for spaces and shell-escaped quotes."""
        s = str(text).replace(" ", "%s")
        # Double-escape single quotes for shell
        s = "'" + s.replace("'", "'\\''") + "'"
        return self.shell(f"input text {s}")

    def press_key(self, keycode: int) -> tuple[bool, str]:
        return self.shell(f"input keyevent {int(keycode)}")

    # ---------- app control ----------
    def launch_app(self, package: str, activity: Optional[str] = None
                    ) -> tuple[bool, str]:
        if activity:
            return self.shell(f"am start -n {package}/{activity}")
        # monkey works without knowing the activity
        return self.shell(
            f"monkey -p {package} -c android.intent.category.LAUNCHER 1")

    def force_stop(self, package: str) -> tuple[bool, str]:
        return self.shell(f"am force-stop {package}")

    def open_url(self, url: str) -> tuple[bool, str]:
        q = "'" + url.replace("'", "'\\''") + "'"
        return self.shell(f"am start -a android.intent.action.VIEW -d {q}")

    def screen_size(self) -> tuple[int, int]:
        ok, out = self.shell("wm size")
        m = re.search(r"(\d+)x(\d+)", out or "")
        if m:
            return int(m.group(1)), int(m.group(2))
        return 1080, 2400

    def list_packages(self) -> list[str]:
        ok, out = self.shell("pm list packages")
        if not ok:
            return []
        return [l.replace("package:", "").strip()
                for l in (out or "").splitlines()
                if l.startswith("package:")]

    # ---------- wireless debugging (non-root) ----------
    def pair_wireless(self, pair_port: int, code: str
                       ) -> tuple[bool, str]:
        """`adb pair localhost:<port>` then feed the 6-digit code on stdin."""
        try:
            r = subprocess.run(
                ["adb", "pair", f"localhost:{int(pair_port)}"],
                input=f"{code}\n",
                capture_output=True, text=True, timeout=30)
            return r.returncode == 0, (r.stdout + r.stderr).strip()
        except Exception as e:
            return False, str(e)

    def connect_wireless(self, connect_port: int = 5555
                          ) -> tuple[bool, str]:
        try:
            r = subprocess.run(
                ["adb", "connect", f"localhost:{int(connect_port)}"],
                capture_output=True, text=True, timeout=15)
            self._has_adb = self._try_adb()
            if self._has_adb:
                self.mode = "adb"
                self._load_info()
            return r.returncode == 0, (r.stdout + r.stderr).strip()
        except Exception as e:
            return False, str(e)

    def __repr__(self) -> str:
        return (f"<AndroidDevice mode={self.mode} serial={self.serial!r} "
                f"model={self.info.get('model', '?')!r} "
                f"android={self.info.get('android', '?')!r}>")


# ============================================================================
# SECTION 5 — STORAGE (sessions, history, schedules)
# ============================================================================
class Session:
    def __init__(self, sid: str, title: str = "", agent: str = "",
                 messages: Optional[list] = None):
        self.id = sid
        self.title = title or "New chat"
        self.agent = agent
        self.messages: list[dict] = list(messages or [])
        self.created = datetime.now().isoformat(timespec="seconds")
        self.updated = self.created

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "agent": self.agent,
                "messages": self.messages[-80:],
                "created": self.created, "updated": self.updated}

    @classmethod
    def from_dict(cls, d: dict) -> "Session":
        s = cls(d.get("id", ""), d.get("title", ""), d.get("agent", ""),
                d.get("messages") or [])
        s.created = d.get("created", s.created)
        s.updated = d.get("updated", s.updated)
        return s

    def add(self, role: str, content: str) -> None:
        self.messages.append({"role": role, "content": content or "",
                              "ts": datetime.now().isoformat(timespec="seconds")})
        if len(self.messages) > 80:
            self.messages = self.messages[-80:]
        self.updated = datetime.now().isoformat(timespec="seconds")

    def preview(self) -> str:
        for m in reversed(self.messages):
            if m.get("role") == "user" and (m.get("content") or "").strip():
                return " ".join(str(m["content"]).split())[:60]
        return ""


class SessionStore:
    def __init__(self):
        self.sessions: dict[str, Session] = {}
        self.order: list[str] = []
        self.current_id: str = ""
        self.lock = threading.RLock()
        self._load()
        if not self.order:
            self.create("Main")

    def _load(self) -> None:
        if not os.path.exists(SESSIONS_FILE):
            return
        try:
            data = json.load(open(SESSIONS_FILE, encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        self.current_id = data.get("current") or ""
        for d in (data.get("sessions") or []):
            try:
                s = Session.from_dict(d)
                if s.id:
                    self.sessions[s.id] = s
                    self.order.append(s.id)
            except Exception:
                pass
        if self.current_id not in self.sessions:
            self.current_id = self.order[0] if self.order else ""

    def save(self) -> None:
        with self.lock:
            payload = {"current": self.current_id,
                        "sessions": [self.sessions[i].to_dict()
                                      for i in self.order if i in self.sessions]}
            try:
                atomic_write_json(SESSIONS_FILE, payload)
            except Exception as e:
                logging.warning(f"session save: {e}")

    def create(self, title: str = "", agent: str = "") -> Session:
        sid = safe_filename(datetime.now().strftime("s%Y%m%d-%H%M%S-")
                             + uuid.uuid4().hex[:6])
        s = Session(sid, title or "New chat", agent)
        with self.lock:
            self.sessions[sid] = s
            self.order.append(sid)
            self.current_id = sid
        self.save()
        return s

    def current(self) -> Optional[Session]:
        return self.sessions.get(self.current_id)

    def switch(self, sid: str) -> bool:
        if sid in self.sessions:
            self.current_id = sid
            self.save()
            return True
        return False

    def rename(self, sid: str, title: str) -> bool:
        s = self.sessions.get(sid)
        if not s:
            return False
        s.title = (title or "").strip() or "Untitled"
        self.save()
        return True

    def delete(self, sid: str) -> bool:
        with self.lock:
            if sid not in self.sessions:
                return False
            self.sessions.pop(sid, None)
            if sid in self.order:
                self.order.remove(sid)
            if self.current_id == sid:
                self.current_id = self.order[0] if self.order else ""
        if not self.order:
            self.create("Main")
        self.save()
        return True

    def list_all(self) -> list[Session]:
        return [self.sessions[i] for i in self.order if i in self.sessions]


class HistoryStore:
    MAX = 300
    def __init__(self):
        self.entries: list[dict] = []
        self._load()

    def _load(self) -> None:
        if os.path.exists(HISTORY_FILE):
            try:
                self.entries = json.load(open(HISTORY_FILE, encoding="utf-8"))[-self.MAX:]
            except Exception:
                pass

    def add(self, agent: str, command: str, success: bool) -> None:
        self.entries.append({
            "agent": agent, "command": command, "success": success,
            "ts": datetime.now().isoformat(timespec="seconds"),
        })
        if len(self.entries) > self.MAX:
            self.entries = self.entries[-self.MAX:]
        try:
            atomic_write_json(HISTORY_FILE, self.entries)
        except Exception:
            pass

    def recent(self, limit: int = 20) -> list[dict]:
        return list(reversed(self.entries[-limit:]))


class ScheduleStore:
    """Persistent scheduled tasks."""
    def __init__(self):
        self.items: list[dict] = []
        self.lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        if os.path.exists(SCHEDULES_FILE):
            try:
                data = json.load(open(SCHEDULES_FILE, encoding="utf-8"))
                if isinstance(data, list):
                    self.items = data
            except Exception:
                self.items = []

    def save(self) -> None:
        try:
            atomic_write_json(SCHEDULES_FILE, self.items)
        except Exception as e:
            logging.warning(f"schedule save: {e}")

    def add(self, agent: str, input_: str, run_at: str,
             repeat: str = "none") -> dict:
        s = {
            "id": uuid.uuid4().hex[:8],
            "agent": agent,
            "input": input_,
            "run_at": run_at,
            "repeat": repeat,
            "enabled": True,
            "status": "pending",
            "last_run": None,
            "last_output": "",
            "created": datetime.now().isoformat(timespec="seconds"),
        }
        with self.lock:
            self.items.append(s)
            self.save()
        return dict(s)

    def update(self, sid: str, **kw) -> None:
        with self.lock:
            for s in self.items:
                if s["id"] == sid:
                    s.update(kw)
                    break
            self.save()

    def remove(self, sid: str) -> None:
        with self.lock:
            self.items = [s for s in self.items if s["id"] != sid]
            self.save()

    def get(self, sid: str) -> Optional[dict]:
        with self.lock:
            for s in self.items:
                if s["id"] == sid:
                    return dict(s)
        return None

    def all(self) -> list[dict]:
        with self.lock:
            return [dict(s) for s in self.items]

    def due(self) -> list[dict]:
        now = datetime.now()
        out = []
        with self.lock:
            for s in self.items:
                if not s.get("enabled", True):
                    continue
                if s.get("status") == "running":
                    continue
                try:
                    when = datetime.fromisoformat(s["run_at"])
                except Exception:
                    continue
                if when <= now:
                    out.append(dict(s))
        return out

    def mark_running(self, sid: str) -> None:
        self.update(sid, status="running",
                    last_run=datetime.now().isoformat(timespec="seconds"))

    def mark_done(self, sid: str, output: str) -> None:
        with self.lock:
            for s in self.items:
                if s["id"] != sid:
                    continue
                s["last_output"] = (output or "")[:2000]
                repeat = s.get("repeat", "none")
                if repeat and repeat != "none":
                    s["status"] = "pending"
                    try:
                        when = datetime.fromisoformat(s["run_at"])
                        delta = {"hourly": timedelta(hours=1),
                                  "daily": timedelta(days=1),
                                  "weekly": timedelta(weeks=1)}.get(repeat)
                        if delta:
                            s["run_at"] = (when + delta).isoformat(timespec="seconds")
                    except Exception:
                        pass
                else:
                    s["status"] = "done"
                break
            self.save()


# ============================================================================
# SECTION 6 — PLUGIN SYSTEM
# ============================================================================
class Plugin:
    """Base class for ARIA plugins. Override name, description, schema, run()."""
    name: str = ""
    description: str = ""
    schema: dict = {"type": "object", "properties": {}, "required": []}

    def run(self, args: dict) -> tuple[bool, Any]:
        return False, "not implemented"


class PluginManager:
    def __init__(self, dirs: Optional[list[str]] = None):
        self.dirs = dirs or [PLUGINS_DIR]
        self.by_name: dict[str, Plugin] = {}
        self.errors: list[str] = []
        self.load_all()

    def load_all(self) -> None:
        self.by_name = {}
        self.errors = []
        for d in self.dirs:
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if not fn.endswith(".py") or fn.startswith("_"):
                    continue
                try:
                    self._load(os.path.join(d, fn))
                except Exception as e:
                    msg = f"{fn}: {type(e).__name__}: {e}"
                    self.errors.append(msg)
                    logging.warning(f"plugin load: {msg}")

    def _load(self, path: str) -> None:
        import importlib.util
        name = f"aria_plugin_{safe_filename(os.path.basename(path))}"
        spec = importlib.util.spec_from_file_location(name, path)
        if not spec or not spec.loader:
            raise ImportError("bad spec")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        # Style 1: register() returns list of Plugin instances
        reg = getattr(mod, "register", None)
        if callable(reg):
            for p in (reg() or []):
                if isinstance(p, Plugin) and p.name:
                    self.by_name[p.name] = p
        # Style 2: module-level TOOLS list
        for t in (getattr(mod, "TOOLS", None) or []):
            if isinstance(t, Plugin) and t.name:
                self.by_name[t.name] = t

    def schemas(self) -> list[dict]:
        return [{"name": p.name, "description": p.description,
                 "parameters": p.schema}
                for p in self.by_name.values()]

    def call(self, name: str, args: dict) -> tuple[bool, Any]:
        p = self.by_name.get(name)
        if not p:
            return False, f"plugin '{name}' not found"
        try:
            return p.run(args or {})
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"


# ============================================================================
# SECTION 7 — LLM PROVIDERS
# ============================================================================
class LLMError(Exception):
    pass

def _session() -> Optional["requests.Session"]:
    if not REQUESTS_OK:
        return None
    global _HTTP_SESSION
    try:
        return _HTTP_SESSION
    except NameError:
        _HTTP_SESSION = requests.Session()
        return _HTTP_SESSION

def _call_openai(key: str, model: str, system: str, messages: list,
                 tools: list, base_url: str = "") -> dict:
    url = base_url or "https://api.openai.com/v1/chat/completions"
    msgs = list(messages)
    if not any(m.get("role") == "system" for m in msgs):
        msgs.insert(0, {"role": "system", "content": system or ""})
    body = {"model": model, "messages": msgs}
    if tools:
        body["tools"] = [{
            "type": "function",
            "function": {"name": t["name"], "description": t.get("description", ""),
                          "parameters": t.get("parameters",
                                              {"type": "object",
                                               "properties": {},
                                               "required": []})}
        } for t in tools]
        body["tool_choice"] = "auto"
    s = _session()
    if not s:
        raise LLMError("requests library not available")
    try:
        r = s.post(url, headers={"Authorization": f"Bearer {key}",
                                  "Content-Type": "application/json"},
                    json=body, timeout=180)
    except Exception as e:
        raise LLMError(f"request failed: {e}")
    if r.status_code != 200:
        raise LLMError(f"HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError) as e:
        raise LLMError(f"bad response shape: {e}")
    text = msg.get("content") or ""
    tcs = msg.get("tool_calls") or []
    if tcs:
        calls = []
        for tc in tcs:
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except Exception:
                args = {}
            calls.append({"id": tc["id"],
                          "name": tc["function"]["name"],
                          "args": args})
        return {"type": "tool_use", "text": text, "calls": calls}
    return {"type": "text", "text": text}

def _call_anthropic(key: str, model: str, system: str, messages: list,
                    tools: list) -> dict:
    url = "https://api.anthropic.com/v1/messages"
    body = {"model": model, "max_tokens": 4096,
            "system": system or "", "messages": messages}
    if tools:
        body["tools"] = [{
            "name": t["name"], "description": t.get("description", ""),
            "input_schema": t.get("parameters",
                                   {"type": "object",
                                    "properties": {}, "required": []})
        } for t in tools]
    s = _session()
    if not s:
        raise LLMError("requests library not available")
    try:
        r = s.post(url, headers={"x-api-key": key,
                                  "anthropic-version": "2023-06-01",
                                  "Content-Type": "application/json"},
                    json=body, timeout=180)
    except Exception as e:
        raise LLMError(f"request failed: {e}")
    if r.status_code != 200:
        raise LLMError(f"HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    content = data.get("content", [])
    text = ""
    calls = []
    for b in content:
        if b.get("type") == "text":
            text += b.get("text", "")
        elif b.get("type") == "tool_use":
            calls.append({"id": b.get("id"), "name": b.get("name"),
                          "args": b.get("input") or {}})
    if calls:
        return {"type": "tool_use", "text": text, "calls": calls}
    return {"type": "text", "text": text}

def _call_gemini(key: str, model: str, system: str, messages: list,
                 tools: list) -> dict:
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{model}:generateContent?key={key}")
    body = {"contents": messages}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        body["tools"] = [{"function_declarations": [{
            "name": t["name"], "description": t.get("description", ""),
            "parameters": t.get("parameters",
                                {"type": "object",
                                 "properties": {}, "required": []})
        } for t in tools]}]
    s = _session()
    if not s:
        raise LLMError("requests library not available")
    try:
        r = s.post(url, headers={"Content-Type": "application/json"},
                    json=body, timeout=180)
    except Exception as e:
        raise LLMError(f"request failed: {e}")
    if r.status_code != 200:
        raise LLMError(f"HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    cands = data.get("candidates", [])
    if not cands:
        raise LLMError("no candidates")
    parts = cands[0].get("content", {}).get("parts", [])
    text = ""
    calls = []
    for p in parts:
        if "text" in p:
            text += p["text"]
        elif "functionCall" in p:
            fc = p["functionCall"]
            calls.append({"id": f"call_{uuid.uuid4().hex[:8]}",
                          "name": fc.get("name"),
                          "args": fc.get("args") or {}})
    if calls:
        return {"type": "tool_use", "text": text, "calls": calls}
    return {"type": "text", "text": text}

def call_llm(provider: str, key: str, model: str, system: str,
             messages: list, tools: list) -> dict:
    meta = PROVIDERS.get(provider)
    if not meta:
        raise LLMError(f"unknown provider: {provider}")
    adapter = meta.get("adapter", "openai")
    if adapter == "anthropic":
        return _call_anthropic(key, model, system, messages, tools)
    if adapter == "gemini":
        return _call_gemini(key, model, system, messages, tools)
    return _call_openai(key, model, system, messages, tools,
                        meta.get("base_url", ""))


# ============================================================================
# SECTION 8 — TOOL SCHEMAS + PROMPTS
# ============================================================================
def _s(name, desc, props=None, required=None):
    return {"name": name, "description": desc,
            "parameters": {"type": "object",
                           "properties": props or {},
                           "required": required or []}}

def _str(d): return {"type": "string", "description": d}
def _int(d, default=None):
    r = {"type": "integer", "description": d}
    if default is not None: r["default"] = default
    return r
def _bool(d, default=False):
    return {"type": "boolean", "description": d, "default": default}

ANDROID_TOOLS = [
    # shell / device
    _s("shell", "Run a shell command on the Android device.",
       {"command": _str("Command"), "timeout": _int("Timeout seconds", 30)},
       ["command"]),
    _s("device_info", "Get device info: model, android version, battery, storage.",
       {}),
    _s("battery_status", "Get battery level and charging status.", {}),
    _s("wifi_status", "Get Wi-Fi connection status.", {}),
    _s("screen_size", "Get screen size in pixels (WxH).", {}),

    # screen / vision
    _s("screenshot", "Take a screenshot and save it. Returns the path.",
       {"path": _str("Optional file path")}),
    _s("see_screen", "Take a screenshot and send it to the vision model so "
                     "you can SEE the screen. Use this when ui_dump is empty "
                     "or the UI is complex. Requires a vision model.",
       {"max_width": _int("Max image width", 1024)}),
    _s("view_image", "Load an image file and send it to the vision model.",
       {"path": _str("Image path")}, ["path"]),

    # UI automation
    _s("ui_dump", "Get the raw accessibility tree (uiautomator XML).", {}),
    _s("read_screen", "Extract all visible text from the screen.",
       {}),
    _s("find_element", "Find UI elements matching text/resource-id/class. "
                       "Returns bounds and center coordinates.",
       {"text": _str("Text to match"),
        "resource_id": _str("Resource ID"),
        "class_name": _str("Class name")}),
    _s("wait_for_element", "Wait for an element with text to appear.",
       {"text": _str("Text to wait for"),
        "timeout": _int("Timeout seconds", 15)}, ["text"]),
    _s("click_text", "Find text on screen and tap its center. The most "
                     "human-like way to click a button.",
       {"text": _str("Button/label text"),
        "index": _int("Which match to tap (0-based)", 0),
        "timeout": _int("Wait up to N seconds", 5)}, ["text"]),
    _s("click_element", "Tap a UI element by resource-id or class.",
       {"resource_id": _str("Resource ID"),
        "class_name": _str("Class name"),
        "index": _int("Match index", 0)}),

    # raw input
    _s("tap", "Tap at (x, y).",
       {"x": _int("X"), "y": _int("Y")}, ["x", "y"]),
    _s("swipe", "Swipe from (x1,y1) to (x2,y2).",
       {"x1": _int("Start X"), "y1": _int("Start Y"),
        "x2": _int("End X"), "y2": _int("End Y"),
        "duration": _int("Duration ms", 300)}, ["x1", "y1", "x2", "y2"]),
    _s("scroll", "Scroll the screen.",
       {"direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
        "amount": _int("Pixels", 600)}, ["direction"]),
    _s("long_press", "Long-press at (x, y).",
       {"x": _int("X"), "y": _int("Y")}, ["x", "y"]),
    _s("type_text", "Type text into the focused field.",
       {"text": _str("Text")}, ["text"]),
    _s("press_key", "Press a key. Names: home, back, recents, enter, del, "
                    "tab, esc, up, down, left, right, volume_up, volume_down, "
                    "power, wake, sleep. Or a numeric keycode.",
       {"key": _str("Key name or keycode")}, ["key"]),
    _s("home", "Press Home.", {}),
    _s("back", "Press Back.", {}),
    _s("recents", "Show recent apps.", {}),
    _s("wake_screen", "Wake the screen.", {}),
    _s("lock_screen", "Lock the screen.", {}),
    _s("unlock_screen", "Unlock the screen (PIN optional).",
       {"pin": _str("Optional PIN")}),

    # apps
    _s("launch_app", "Launch an app by package name (e.g. com.whatsapp).",
       {"package": _str("Package name"),
        "activity": _str("Optional activity")}, ["package"]),
    _s("list_apps", "List installed app packages.", {}),
    _s("force_stop", "Force-stop an app.",
       {"package": _str("Package name")}, ["package"]),
    _s("install_app", "Install an APK from a local path.",
       {"path": _str("APK path")}, ["path"]),
    _s("uninstall_app", "Uninstall an app.",
       {"package": _str("Package name")}, ["package"]),
    _s("clear_app_data", "Clear an app's data.",
       {"package": _str("Package name")}, ["package"]),

    # comms
    _s("send_sms", "Send an SMS. Requires termux-api or falls back to intent.",
       {"number": _str("Phone number"),
        "message": _str("Message text")}, ["number", "message"]),
    _s("send_whatsapp", "Open WhatsApp with a message. If contact is set, "
                        "navigates to that chat via UI automation.",
       {"message": _str("Message text"),
        "contact": _str("Optional contact name")}, ["message"]),
    _s("send_email", "Open the mail app with a pre-filled draft.",
       {"to": _str("Recipient"),
        "subject": _str("Subject"),
        "body": _str("Body")}, ["to"]),
    _s("call_number", "Open the dialer with a phone number.",
       {"number": _str("Phone number")}, ["number"]),
    _s("share_text", "Share text via the Android share sheet.",
       {"text": _str("Text")}, ["text"]),

    # system control
    _s("brightness_get", "Get screen brightness.", {}),
    _s("brightness_set", "Set screen brightness (0-255).",
       {"level": _int("Level", 128)}, ["level"]),
    _s("volume_set", "Set media volume.",
       {"level": _int("Level")}, ["level"]),
    _s("wifi_toggle", "Turn Wi-Fi on or off.",
       {"on": _bool("True=on")}, ["on"]),
    _s("airplane_toggle", "Turn airplane mode on or off.",
       {"on": _bool("True=on")}, ["on"]),
    _s("reboot", "Reboot the device (root or ADB).",
       {"mode": {"type": "string",
                 "enum": ["normal", "recovery", "bootloader"]}}),

    # clipboard / notify
    _s("clipboard_get", "Get the clipboard contents.", {}),
    _s("clipboard_set", "Set the clipboard.",
       {"text": _str("Text")}, ["text"]),
    _s("notify", "Show an Android notification.",
       {"title": _str("Title"), "text": _str("Text")}, ["text"]),
    _s("toast", "Show an Android toast message.",
       {"text": _str("Text")}, ["text"]),
    _s("tts_speak", "Speak text aloud with Android TTS.",
       {"text": _str("Text")}, ["text"]),
    _s("vibrate", "Vibrate the device.",
       {"duration": _int("Milliseconds", 500)}),

    # files
    _s("read_file", "Read a file.",
       {"path": _str("Path"),
        "max_chars": _int("Max chars", 8000)}, ["path"]),
    _s("write_file", "Write a file.",
       {"path": _str("Path"),
        "content": _str("Content")}, ["path", "content"]),
    _s("list_dir", "List a directory.",
       {"path": _str("Path (default ~)")}),
    _s("search_files", "Search files by glob.",
       {"path": _str("Start dir"),
        "pattern": _str("Glob (e.g. *.py)")}, ["path", "pattern"]),

    # web
    _s("web_search", "Search the web (DuckDuckGo).",
       {"query": _str("Query"),
        "max_results": _int("Max results", 5)}, ["query"]),
    _s("web_fetch", "Fetch a URL and extract readable text.",
       {"url": _str("URL"),
        "max_chars": _int("Max chars", 8000)}, ["url"]),
    _s("http_request", "Make an HTTP request.",
       {"method": _str("GET/POST/PUT/DELETE"),
        "url": _str("URL"),
        "headers": {"type": "object"},
        "json": {"type": "object"}}, ["method", "url"]),
    _s("open_url", "Open a URL in the browser.",
       {"url": _str("URL")}, ["url"]),

    # scheduling
    _s("schedule_add", "Schedule a task for later. "
                       "run_at format: YYYY-MM-DD HH:MM or 'in 5m'.",
       {"agent": _str("Agent name"),
        "input": _str("Task input"),
        "run_at": _str("When (YYYY-MM-DD HH:MM or 'in 5m')"),
        "repeat": {"type": "string",
                   "enum": ["none", "hourly", "daily", "weekly"]}},
       ["agent", "input", "run_at"]),
    _s("schedule_list", "List scheduled tasks.", {}),
    _s("schedule_remove", "Remove a scheduled task.",
       {"id": _str("Schedule ID")}, ["id"]),

    # plugins (self-install)
    _s("write_plugin", "Write a Python plugin into the plugins folder and "
                       "hot-reload. Plugin file must define `register()` "
                       "returning Plugin instances, or a TOOLS list.",
       {"name": _str("Plugin name"),
        "content": _str("Python source code")}, ["name", "content"]),
    _s("reload_plugins", "Reload plugins.", {}),

    # utilities
    _s("wait", "Wait N seconds.",
       {"seconds": _int("Seconds", 1)}, ["seconds"]),
    _s("ask_user", "Ask the user a question when you need clarification. "
                   "Use this instead of guessing.",
       {"question": _str("Question")}, ["question"]),
    _s("task_complete", "Signal that the task is complete.",
       {"summary": _str("What was accomplished")}, ["summary"]),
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

Environment info is appended below — use it to inform your actions."""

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


# ============================================================================
# SECTION 9 — EVENT BUS + CONFIRMATION BROKER
# ============================================================================
class EventBus:
    def __init__(self):
        self.events: list[dict] = []
        self._id = 0
        self._cond = threading.Condition()

    def publish(self, event: dict) -> None:
        with self._cond:
            self._id += 1
            event["_id"] = self._id
            self.events.append(event)
            if len(self.events) > 3000:
                self.events = self.events[-1500:]
            self._cond.notify_all()

    def poll(self, since: int, timeout: int = 25) -> tuple[list, int]:
        deadline = time.time() + timeout
        with self._cond:
            while True:
                new = [e for e in self.events if e.get("_id", 0) > since]
                if new or time.time() >= deadline:
                    return new, self._id
                remaining = deadline - time.time()
                if remaining <= 0:
                    return [], self._id
                self._cond.wait(timeout=remaining)


class ConfirmationBroker:
    """Blocks the agent thread until the web UI answers."""
    def __init__(self, bus: EventBus):
        self.bus = bus
        self.pending: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._counter = 0
        self.auto_yes = False

    def _next_id(self) -> str:
        with self._lock:
            self._counter += 1
            return f"c{self._counter}_{uuid.uuid4().hex[:6]}"

    def ask(self, title: str, message: str, timeout: int = 180) -> bool:
        if self.auto_yes:
            return True
        rid = self._next_id()
        ev = threading.Event()
        with self._lock:
            self.pending[rid] = {"event": ev, "value": False}
        self.bus.publish({"type": "confirm_request", "req_id": rid,
                          "kind": "yesno", "title": title, "message": message})
        ev.wait(timeout=timeout)
        with self._lock:
            r = self.pending.pop(rid, {})
        return bool(r.get("value", False))

    def ask_input(self, title: str, message: str, default: str = "",
                   timeout: int = 300) -> str:
        if self.auto_yes:
            return default or ""
        rid = self._next_id()
        ev = threading.Event()
        with self._lock:
            self.pending[rid] = {"event": ev, "value": None}
        self.bus.publish({"type": "confirm_request", "req_id": rid,
                          "kind": "input", "title": title,
                          "message": message, "default": default})
        ev.wait(timeout=timeout)
        with self._lock:
            r = self.pending.pop(rid, {})
        return r.get("value") or ""

    def ask_choice(self, title: str, message: str, options: list[str],
                    timeout: int = 300) -> Optional[str]:
        if self.auto_yes:
            return options[0] if options else None
        rid = self._next_id()
        ev = threading.Event()
        with self._lock:
            self.pending[rid] = {"event": ev, "value": None}
        self.bus.publish({"type": "confirm_request", "req_id": rid,
                          "kind": "choice", "title": title,
                          "message": message, "options": options})
        ev.wait(timeout=timeout)
        with self._lock:
            r = self.pending.pop(rid, {})
        return r.get("value")

    def answer(self, req_id: str, value: Any) -> bool:
        with self._lock:
            p = self.pending.get(req_id)
            if p:
                p["value"] = value
                p["event"].set()
                return True
        return False


# ============================================================================
# SECTION 10 — THE BRAIN (AgentManager)
# ============================================================================
# Which tools require confirmation (mutating actions)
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

PRIVILEGED_TOOLS = {
    "install_app", "uninstall_app", "clear_app_data", "reboot",
    "wifi_toggle", "airplane_toggle",
}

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


class AgentManager:
    def __init__(self, device: AndroidDevice, bus: EventBus,
                 confirm: ConfirmationBroker, plugins: PluginManager):
        self.device = device
        self.bus = bus
        self.confirm = confirm
        self.plugins = plugins
        self.sessions = SessionStore()
        self.history = HistoryStore()
        self.schedules = ScheduleStore()
        self.settings: dict = {}
        self.agents: dict = {}
        self._cancel: Optional[CancelToken] = None
        self._load()

    # ---------- persistence ----------
    def _load(self) -> None:
        if os.path.exists(SETTINGS_FILE):
            try:
                self.settings = json.load(open(SETTINGS_FILE, encoding="utf-8"))
            except Exception:
                self.settings = {}
        for k, v in [
            ("keys", {}), ("auto_confirm", False),
            ("max_rounds", 40), ("long_term_max_rounds", 200),
            ("supervisor", True), ("dry_run", False),
        ]:
            self.settings.setdefault(k, v)
        self.agents = self._default_agents()
        # restore user-chosen provider/model (custom ids included)
        saved_agents = self.settings.get("agents") or {}
        if isinstance(saved_agents, dict):
            for n, cfg in saved_agents.items():
                if n in self.agents and isinstance(cfg, dict):
                    if cfg.get("provider") in PROVIDERS:
                        self.agents[n]["provider"] = cfg["provider"]
                    if cfg.get("model"):
                        self.agents[n]["model"] = str(cfg["model"])[:120]

    def save_settings(self) -> None:
        self.settings["agents"] = {
            n: {"provider": a.get("provider", "openai"),
                "model": a.get("model", "")}
            for n, a in self.agents.items()
        }
        atomic_write_json(SETTINGS_FILE, self.settings, mode=0o600)

    @staticmethod
    def _default_agents() -> dict:
        return {
            "Android Auto-Pilot": {
                "provider": "openai", "model": "gpt-4o-mini",
                "system_prompt": SYSTEM_PROMPT,
                "description": "Full Android control — taps, types, opens apps",
            },
            "Vision": {
                "provider": "openai", "model": "gpt-4o",
                "system_prompt": VISION_PROMPT,
                "description": "Android agent that can see the screen",
            },
            "Communications": {
                "provider": "openai", "model": "gpt-4o-mini",
                "system_prompt": COMMS_PROMPT,
                "description": "SMS, WhatsApp, email, calls",
            },
        }

    def get_agent_names(self) -> list[str]:
        return sorted(self.agents.keys())

    def resolve_key(self, provider: str) -> str:
        env = PROVIDERS.get(provider, {}).get("key_env")
        if env and os.getenv(env):
            return os.getenv(env) or ""
        return (self.settings.get("keys") or {}).get(provider, "") or ""

    def _ui(self, kind: str, payload: Any) -> None:
        self.bus.publish({"type": "agent_event", "kind": kind, "payload": payload})

    def cancel_current(self) -> None:
        if self._cancel:
            self._cancel.cancel()

    # ---------- run loop ----------
    def run_agent(self, name: str, user_input: str, callback,
                   long_term: bool = False) -> None:
        agent = self.agents.get(name)
        if not agent:
            callback(f"Agent '{name}' not found.")
            return

        cancel = CancelToken()
        self._cancel = cancel
        self.bus.publish({"type": "run_start"})

        def worker() -> None:
            out = ""
            ok = False
            try:
                out, ok = self._run_agentic(name, agent, user_input,
                                             cancel, long_term)
            except TaskCancelled:
                out = "✕ Stopped by user."
            except Exception as e:
                logging.exception("agent run error")
                out = f"✕ {type(e).__name__}: {e}"
            self.history.add(name, user_input, ok)
            self._cancel = None
            self.bus.publish({"type": "run_end", "success": ok,
                              "output": out, "agent": name})
            callback(out)

        threading.Thread(target=worker, daemon=True).start()

    def available_providers(self) -> list[str]:
        """Providers for which we can actually resolve a key right now."""
        return [p for p in PROVIDERS if self.resolve_key(p)]

    def effective_provider_model(self, agent: dict
                                  ) -> tuple[str, str, str]:
        """Pick the provider/model to use.

        Honours the agent's configured provider when its key resolves.
        Otherwise falls back to ANY provider the user has a key for,
        using that provider's default model. This is what makes a
        pasted key usable without hand-editing settings.json.
        """
        provider = agent.get("provider", "openai")
        model = agent.get("model", "gpt-4o-mini")
        key = self.resolve_key(provider)
        if key:
            return provider, model, key
        for cand in self.available_providers():
            return (cand, PROVIDERS[cand].get("default_model", model),
                    self.resolve_key(cand))
        return provider, model, ""

    def _no_key_message(self) -> str:
        have = self.available_providers()
        if have:
            return ("⚠ No usable API key. You have keys for: "
                    + ", ".join(have) + ". Set that provider as the agent's "
                    "provider in Settings → Agent models.")
        return ("⚠ No API key configured. Open Settings → API Keys and paste "
                "one (OpenAI / Anthropic / Gemini / DeepSeek / Groq / "
                "OpenRouter / Mistral), or export e.g. OPENAI_API_KEY.")

    def _run_agentic(self, name: str, agent: dict, user_input: str,
                      cancel: "CancelToken", long_term: bool
                      ) -> tuple[str, bool]:
        provider, model, key = self.effective_provider_model(agent)
        if not key:
            return self._no_key_message(), False
        if provider != agent.get("provider") or model != agent.get("model"):
            self._ui("phase", f"Using {PROVIDERS.get(provider, {}).get('label', provider)}"
                              f" / {model}")

        adapter = PROVIDERS.get(provider, {}).get("adapter", "openai")
        vision_ok = model in PROVIDERS.get(provider, {}).get("vision_models", [])
        tools = list(ANDROID_TOOLS) + self.plugins.schemas()
        if not vision_ok:
            tools = [t for t in tools if t["name"] not in ("see_screen", "view_image")]

        max_rounds = (int(self.settings.get("long_term_max_rounds", 200))
                      if long_term else int(self.settings.get("max_rounds", 40)))

        # Build environment context
        env = {
            "mode": self.device.mode,
            "device": self.device.info,
            "termux": _is_termux(),
            "vision": vision_ok,
            "tools_count": len(tools),
        }
        system = agent.get("system_prompt", SYSTEM_PROMPT) + \
                 PROOF_PROMPT + \
                 "\n\n# Current environment\n" + json.dumps(env, indent=2)
        if long_term:
            system += f"\n\nLong-term mode: up to {max_rounds} rounds. Verify thoroughly."

        # Load conversation history from session
        ses = self.sessions.current()
        history = []
        if ses:
            history = [m for m in ses.messages[-30:]
                       if m.get("role") in ("user", "assistant")]

        # Build messages per adapter
        if adapter == "anthropic":
            messages = [{"role": m["role"], "content": m["content"]}
                        for m in history]
            messages.append({"role": "user", "content": user_input})
        elif adapter == "gemini":
            messages = [{"role": "model" if m["role"] == "assistant" else "user",
                         "parts": [{"text": m["content"]}]} for m in history]
            messages.append({"role": "user", "parts": [{"text": user_input}]})
        else:
            messages = [{"role": "system", "content": system}]
            for m in history:
                messages.append({"role": m["role"], "content": m["content"]})
            messages.append({"role": "user", "content": user_input})

        if self.settings.get("dry_run"):
            return (f"🧪 DRY RUN — no execution.\n"
                    f"Agent: {name} · Model: {provider}/{model}\n"
                    f"Mode: {self.device.mode} · Tools: {len(tools)} · "
                    f"Vision: {vision_ok}\nRound budget: {max_rounds}", True)

        ctx = {"provider": provider, "model": model}
        completed_sigs: set = set()
        fail_streak: dict[str, dict] = {}
        pending_mutations = 0
        supervisor_done = False
        last_text = ""
        last_tool_ok = None          # None = no tool dispatched yet
        last_tool_name = ""
        last_tool_out = ""
        claim_blocks = 0             # times a "done" claim was refused

        for round_num in range(max_rounds):
            if cancel.is_cancelled():
                raise TaskCancelled()

            # Round-budget nudge
            if max_rounds > 15 and round_num in (max_rounds - 10, max_rounds - 5):
                nudge = (f"Round {round_num + 1}/{max_rounds}. Wrap up soon. "
                         f"Call task_complete with what you have, or ask_user "
                         f"if you need input.")
                if adapter == "anthropic" and messages and \
                        messages[-1].get("role") == "user" and \
                        isinstance(messages[-1].get("content"), list):
                    messages[-1]["content"].append({"type": "text", "text": nudge})
                elif adapter == "gemini" and messages and \
                        messages[-1].get("role") == "user" and \
                        isinstance(messages[-1].get("parts"), list):
                    messages[-1]["parts"].append({"text": nudge})
                else:
                    messages.append({"role": "user", "content": nudge})

            self._ui("phase", f"Thinking (round {round_num + 1}/{max_rounds})")

            try:
                resp = call_llm(provider, key, model, system, messages, tools)
            except LLMError as e:
                return f"✕ LLM error: {e}", False

            text = resp.get("text")
            terminal = resp["type"] == "text"
            calls_now = resp.get("calls") or []
            # The final answer is delivered ONCE through run_end/output.
            # Streaming it here as well made every reply print twice.
            if text and not terminal and \
                    not any(c.get("name") == "task_complete"
                            for c in calls_now):
                last_text = text
                self._ui("stream", text)

            if terminal:
                # Never accept a success claim right after a failed action.
                low = (text or "").lower()
                _claims = ("done", "completed", "complete", "success",
                           "succeeded", "sent", "finished", "all set",
                           "\u2705", "i have ", "has been")
                _fails = ("fail", "error", "couldn't", "could not",
                          "unable", "not able", "did not", "didn't",
                          "nothing was done", "was not", "not done",
                          "cannot", "can't", "refused", "denied")
                claims_success = any(w in low for w in _claims) and \
                                 not any(w in low for w in _fails)
                if last_tool_ok is False and claims_success and \
                        claim_blocks < 2:
                    claim_blocks += 1
                    note = (f"Your last action '{last_tool_name}' FAILED: "
                            f"{last_tool_out}\nYou must not claim the task "
                            f"is done. Fix it with another approach, or tell "
                            f"the user exactly what failed.")
                    if adapter == "anthropic" and messages and \
                            messages[-1].get("role") == "user" and \
                            isinstance(messages[-1].get("content"), list):
                        messages[-1]["content"].append(
                            {"type": "text", "text": note})
                    elif adapter == "gemini" and messages and \
                            messages[-1].get("role") == "user" and \
                            isinstance(messages[-1].get("parts"), list):
                        messages[-1]["parts"].append({"text": note})
                    else:
                        messages.append({"role": "user", "content": note})
                    continue
                summary = text or "(model returned no text)"
                self._record_session(name, user_input, summary)
                return summary, (False if last_tool_ok is False else True)

            # Append assistant turn
            if adapter == "openai":
                messages.append({
                    "role": "assistant", "content": text or "",
                    "tool_calls": [{
                        "id": c["id"], "type": "function",
                        "function": {"name": c["name"],
                                      "arguments": json.dumps(c["args"])}
                    } for c in resp["calls"]],
                })
            elif adapter == "anthropic":
                blocks = []
                if text:
                    blocks.append({"type": "text", "text": text})
                for c in resp["calls"]:
                    blocks.append({"type": "tool_use", "id": c["id"],
                                    "name": c["name"], "input": c["args"]})
                messages.append({"role": "assistant", "content": blocks})
            elif adapter == "gemini":
                parts = []
                if text:
                    parts.append({"text": text})
                for c in resp["calls"]:
                    parts.append({"functionCall": {"name": c["name"],
                                                    "args": c["args"]}})
                messages.append({"role": "model", "parts": parts})

            pending_vision: list[dict] = []

            for call in resp["calls"]:
                cname = call["name"]
                cargs = call["args"] or {}
                self._ui("step", (round_num + 1, max_rounds,
                                   f"{cname}({_short_args(cargs)})", "running"))

                # --- task_complete ---
                if cname == "task_complete":
                    if last_tool_ok is False and claim_blocks < 2:
                        claim_blocks += 1
                        self._append_tool_result(
                            messages, adapter, call,
                            f"Cannot mark complete: your last action "
                            f"'{last_tool_name}' FAILED: {last_tool_out}\n"
                            f"Do not claim success. Try another approach, or "
                            f"tell the user exactly what failed.")
                        continue
                    if self.settings.get("supervisor", True) and \
                            pending_mutations > 0 and not supervisor_done:
                        supervisor_done = True
                        self._append_tool_result(
                            messages, adapter, call,
                            f"Supervisor: {pending_mutations} mutating actions "
                            f"were executed but not verified. Verify final "
                            f"state (screenshot, read_screen, assert_file, etc.), "
                            f"then call task_complete again.")
                        continue
                    summary = cargs.get("summary", text or "Task complete.")
                    self._record_session(name, user_input, summary)
                    return summary, True

                # --- ask_user ---
                if cname == "ask_user":
                    q = cargs.get("question", "Please clarify.")
                    ans = self.confirm.ask_input("ARIA needs input", q)
                    self._append_tool_result(messages, adapter, call,
                                              f"User replied: {ans}")
                    continue

                # Dedup
                sig = (cname, json.dumps(cargs, sort_keys=True))
                if sig in completed_sigs:
                    self._append_tool_result(messages, adapter, call,
                        "Already completed — avoid repeating identical calls.")
                    continue

                ok, out = self._dispatch_tool(call, cancel, ctx)
                last_tool_ok = ok
                last_tool_name = cname
                last_tool_out = str(out)[:400]

                # Vision result handling
                if ok and isinstance(out, dict) and "_vision" in out:
                    v = out["_vision"]
                    self._ui("step", (round_num + 1, max_rounds, cname, "ok"))
                    if adapter == "openai":
                        messages.append({
                            "role": "tool", "tool_call_id": call["id"],
                            "content": v.get("summary", "Image captured")})
                        pending_vision.append(v)
                    else:
                        self._append_tool_result(messages, adapter, call, out)
                    if pending_mutations > 0 and cname in ("see_screen", "screenshot"):
                        pending_mutations = 0
                    continue

                self._ui("step", (round_num + 1, max_rounds, cname,
                                   "ok" if ok else "fail"))

                if ok:
                    fail_streak.pop(cname, None)
                    completed_sigs.add(sig)
                    if cname in MUTATING_TOOLS:
                        pending_mutations += 1
                    if cname in ("screenshot", "read_screen", "ui_dump",
                                 "find_element", "see_screen", "assert_file",
                                 "assert_cmd", "device_info"):
                        pending_mutations = 0
                else:
                    entry = fail_streak.setdefault(cname, {"count": 0, "last": None})
                    sig_s = json.dumps(cargs, sort_keys=True)
                    if entry["last"] != sig_s:
                        entry["count"] += 1
                        entry["last"] = sig_s
                    if entry["count"] >= 3:
                        fail_streak.pop(cname, None)
                        completed_sigs.add(sig)
                        self._append_tool_result(messages, adapter, call,
                            f"⚠ Circuit breaker: '{cname}' failed 3 times "
                            f"with different arguments. Change strategy — try "
                            f"a different tool or call ask_user.")
                        continue

                result_str = out if ok else f"ERROR: {out}"
                self._append_tool_result(messages, adapter, call, result_str)

            # Attach images for openai adapter
            if pending_vision and adapter == "openai":
                content = [{"type": "text", "text": "Attached images:"}]
                for v in pending_vision:
                    content.append({"type": "image_url",
                                    "image_url": {"url": f"data:{v['mime']};base64,{v['b64']}"}})
                messages.append({"role": "user", "content": content})

        if last_text.strip():
            summary = (last_text.strip()
                       + f"\n\n_Stopped at max rounds ({max_rounds})._")
            self._record_session(name, user_input, summary)
            return summary, True
        return f"✕ Reached {max_rounds} rounds without task_complete.", False

    def _record_session(self, name: str, user_input: str, reply: str) -> None:
        ses = self.sessions.current()
        if not ses:
            return
        ses.add("user", user_input)
        ses.add("assistant", reply)
        if not ses.agent:
            ses.agent = name
        if ses.title in ("", "New chat", "Main"):
            t = " ".join(str(user_input).split())[:50]
            if t:
                ses.title = t
        self.sessions.save()

    # ---------- tool dispatch ----------
    def _dispatch_tool(self, call: dict, cancel: "CancelToken",
                        ctx: dict) -> tuple[bool, Any]:
        name = call["name"]
        args = call.get("args") or {}

        # Confirmation gate
        if name == "shell":
            cmd = str(args.get("command", ""))
            if DESTRUCTIVE_SHELL_RE.search(cmd) and not self.confirm.auto_yes:
                if not self.confirm.ask("Confirm destructive command",
                                        f"About to run:\n\n{cmd[:400]}\n\nProceed?"):
                    return False, "denied by user"
        elif name in PRIVILEGED_TOOLS:
            # NEVER auto-confirmed. auto_confirm is meant for routine UI
            # taps, not for uninstalling apps, clearing app data, rebooting
            # or toggling radios. Requirement: dangerous actions must ask.
            preview = json.dumps(args, default=str)[:300]
            if not self.confirm.ask(f"Confirm {name}",
                                    f"{name}\n{preview}\n\nProceed?"):
                return False, "denied by user"
        elif name in MUTATING_TOOLS and not self.confirm.auto_yes:
            preview = json.dumps(args, default=str)[:300]
            if not self.confirm.ask(f"Confirm {name}",
                                    f"{name}({preview})\n\nProceed?"):
                return False, "denied by user"

        # Plugin dispatch first
        if name in self.plugins.by_name:
            ok, out = self.plugins.call(name, args)
        else:
            ok, out = self._core_tool(name, args, cancel, ctx)

        # Audit
        if name in PRIVILEGED_TOOLS or name in ("shell", "write_plugin"):
            AuditLog.write(name, args, ok, str(out)[:200])

        return ok, out

    def _core_tool(self, name: str, args: dict, cancel: "CancelToken",
                    ctx: dict) -> tuple[bool, Any]:
        d = self.device

        # --- shell ---
        if name == "shell":
            return d.shell(args.get("command", ""),
                           timeout=int(args.get("timeout", 30)))

        # --- device info ---
        if name == "device_info":
            info = dict(d.info)
            info["mode"] = d.mode
            info["termux"] = _is_termux()
            ok, bat = d.shell("dumpsys battery | grep level")
            if ok:
                info["battery"] = bat.strip()
            ok, storage = d.shell("df -h /data 2>/dev/null | tail -1")
            if ok:
                info["storage"] = storage.strip()
            return True, json.dumps(info, indent=2)

        if name == "battery_status":
            return d.shell("dumpsys battery")

        if name == "wifi_status":
            if _which("termux-wifi-connectioninfo"):
                r = subprocess.run(["termux-wifi-connectioninfo"],
                                    capture_output=True, text=True, timeout=10)
                return r.returncode == 0, r.stdout[:2000]
            return d.shell("dumpsys wifi | head -40")

        if name == "screen_size":
            w, h = d.screen_size()
            return True, f"{w}x{h}"

        # --- screen ---
        if name == "screenshot":
            path = args.get("path") or os.path.expanduser(
                f"~/aria_screenshot_{int(time.time())}.png")
            data = d.screenshot_bytes()
            if not data:
                return False, "screenshot failed (no root/ADB access?)"
            try:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "wb") as f:
                    f.write(data)
                return True, f"screenshot saved: {path} ({len(data)} bytes)"
            except Exception as e:
                return False, str(e)

        if name == "see_screen":
            vision_ok = ctx.get("model") in PROVIDERS.get(
                ctx.get("provider", ""), {}).get("vision_models", [])
            if not vision_ok:
                return False, (f"Model '{ctx.get('model')}' doesn't support "
                               f"vision. Use gpt-4o, claude-sonnet-4-5, or "
                               f"gemini-1.5-pro.")
            data = d.screenshot_bytes()
            if not data:
                return False, "screenshot failed"
            try:
                b64, mime = _encode_image(data,
                                          int(args.get("max_width", 1024)))
                return True, {"_vision": {"b64": b64, "mime": mime,
                                          "summary": "Screen captured"}}
            except Exception as e:
                return False, str(e)

        if name == "view_image":
            vision_ok = ctx.get("model") in PROVIDERS.get(
                ctx.get("provider", ""), {}).get("vision_models", [])
            if not vision_ok:
                return False, "Vision not supported by this model"
            path = os.path.expanduser(args.get("path", ""))
            if not os.path.exists(path):
                return False, f"file not found: {path}"
            try:
                data = open(path, "rb").read()
                b64, mime = _encode_image(data,
                                          int(args.get("max_width", 1024)))
                return True, {"_vision": {"b64": b64, "mime": mime,
                                          "summary": f"Image: {path}"}}
            except Exception as e:
                return False, str(e)

        # --- UI inspection ---
        if name == "ui_dump":
            xml = d.ui_dump()
            if not xml:
                return False, "ui_dump returned nothing"
            return True, xml[:8000]

        if name == "read_screen":
            xml = d.ui_dump()
            if not xml:
                return False, "ui_dump failed"
            try:
                root = ET.fromstring(xml)
                texts = []
                for n in root.iter("node"):
                    t = (n.attrib.get("text", "") or "").strip()
                    if t:
                        texts.append(t)
                return True, "\n".join(texts) or "(no text on screen)"
            except Exception as e:
                return False, str(e)

        if name == "find_element":
            matches = d.find_elements(
                text=args.get("text"),
                resource_id=args.get("resource_id"),
                class_name=args.get("class_name"))
            if not matches:
                return False, "no matches"
            return True, json.dumps([{
                "text": m["text"],
                "resource_id": m["resource_id"],
                "class": m["class"],
                "center": list(m["center"]),
                "bounds": list(m["bounds"]),
                "clickable": m["clickable"],
            } for m in matches[:20]], indent=2)

        if name == "wait_for_element":
            text = args["text"]
            timeout = int(args.get("timeout", 15))
            deadline = time.time() + timeout
            while time.time() < deadline:
                matches = d.find_elements(text=text)
                if matches:
                    return True, f"found at {matches[0]['center']}"
                time.sleep(0.5)
            return False, f"'{text}' not found within {timeout}s"

        # --- UI actions ---
        if name == "tap":
            return d.tap(args["x"], args["y"])

        if name == "swipe":
            return d.swipe(args["x1"], args["y1"], args["x2"], args["y2"],
                           int(args.get("duration", 300)))

        if name == "scroll":
            w, h = d.screen_size()
            cx, cy = w // 2, h // 2
            amt = int(args.get("amount", 600))
            d_ = args["direction"]
            if d_ == "down":
                return d.swipe(cx, cy + amt // 2, cx, cy - amt // 2, 400)
            if d_ == "up":
                return d.swipe(cx, cy - amt // 2, cx, cy + amt // 2, 400)
            if d_ == "right":
                return d.swipe(cx + amt // 2, cy, cx - amt // 2, cy, 400)
            if d_ == "left":
                return d.swipe(cx - amt // 2, cy, cx + amt // 2, cy, 400)
            return False, f"unknown direction: {d_}"

        if name == "long_press":
            return d.swipe(args["x"], args["y"], args["x"], args["y"], 1000)

        if name == "type_text":
            return d.type_text(args["text"])

        if name == "press_key":
            k = args["key"]
            if str(k).isdigit():
                code = int(k)
            else:
                code = KEYCODES.get(str(k).lower())
            if code is None:
                return False, f"unknown key: {k}"
            return d.press_key(code)

        if name == "home": return d.press_key(3)
        if name == "back": return d.press_key(4)
        if name == "recents": return d.press_key(187)
        if name == "wake_screen": return d.press_key(224)
        if name == "lock_screen": return d.press_key(223)

        if name == "unlock_screen":
            d.press_key(224)
            time.sleep(0.3)
            w, h = d.screen_size()
            d.swipe(w // 2, h * 3 // 4, w // 2, h // 4, 300)
            if args.get("pin"):
                time.sleep(0.5)
                d.type_text(str(args["pin"]))
                d.press_key(66)
            return True, "unlock sequence sent"

        if name == "click_text":
            timeout = int(args.get("timeout", 5))
            deadline = time.time() + timeout
            while time.time() < deadline:
                ok, out = d.click_element(text=args["text"],
                                           index=int(args.get("index", 0)))
                if ok:
                    return True, out
                time.sleep(0.4)
            return False, f"'{args['text']}' not found within {timeout}s"

        if name == "click_element":
            return d.click_element(
                resource_id=args.get("resource_id"),
                class_name=args.get("class_name"),
                index=int(args.get("index", 0)))

        # --- apps ---
        if name == "launch_app":
            return d.launch_app(args["package"], args.get("activity"))
        if name == "list_apps":
            pkgs = d.list_packages()
            return True, f"{len(pkgs)} packages:\n" + "\n".join(pkgs[:200])
        if name == "force_stop":
            return d.force_stop(args["package"])
        if name == "install_app":
            path = os.path.expanduser(args["path"])
            if not os.path.exists(path):
                return False, f"not found: {path}"
            if d.mode == "adb":
                r = subprocess.run(["adb", "-s", d.serial, "install", "-r", path],
                                    capture_output=True, text=True, timeout=120)
                return r.returncode == 0, (r.stdout + r.stderr).strip()
            return d.shell(f"pm install -r {shq(path)}", timeout=120)
        if name == "uninstall_app":
            pkg = args["package"]
            if d.mode == "adb":
                r = subprocess.run(["adb", "-s", d.serial, "uninstall", pkg],
                                    capture_output=True, text=True, timeout=60)
                return r.returncode == 0, (r.stdout + r.stderr).strip()
            return d.shell(f"pm uninstall {pkg}")
        if name == "clear_app_data":
            return d.shell(f"pm clear {args['package']}")

        # --- comms ---
        if name == "send_sms":
            num = str(args["number"])
            msg = str(args["message"])
            if _which("termux-sms-send"):
                r = subprocess.run(["termux-sms-send", "-n", num, msg],
                                    capture_output=True, text=True, timeout=20)
                return r.returncode == 0, (r.stdout + r.stderr).strip()
            q = "'" + f"sms:{num}?body={msg}".replace("'", "'\\''") + "'"
            return d.shell(f"am start -a android.intent.action.SENDTO -d {q}")

        if name == "send_whatsapp":
            msg = args["message"]
            contact = args.get("contact")
            if contact:
                d.launch_app("com.whatsapp")
                time.sleep(2)
                d.press_key(84)  # search
                time.sleep(0.5)
                d.type_text(contact)
                time.sleep(1)
                d.press_key(66)  # enter
                time.sleep(1)
                d.type_text(msg)
                return True, (f"WhatsApp open with '{contact}'. Message typed — "
                              f"tap send to deliver.")
            q = "'" + msg.replace("'", "'\\''") + "'"
            return d.shell(
                f"am start -a android.intent.action.SEND -t text/plain "
                f"--es android.intent.extra.TEXT {q} -p com.whatsapp")

        if name == "send_email":
            to = args["to"]
            subj = args.get("subject", "")
            body = args.get("body", "")
            url = f"mailto:{to}?subject={subj}&body={body}"
            q = "'" + url.replace("'", "'\\''") + "'"
            return d.shell(f"am start -a android.intent.action.SENDTO -d {q}")

        if name == "call_number":
            num = args["number"]
            q = "'" + f"tel:{num}".replace("'", "'\\''") + "'"
            return d.shell(f"am start -a android.intent.action.DIAL -d {q}")

        if name == "share_text":
            q = "'" + args["text"].replace("'", "'\\''") + "'"
            return d.shell(
                f"am start -a android.intent.action.SEND -t text/plain "
                f"--es android.intent.extra.TEXT {q}")

        # --- system ---
        if name == "brightness_get":
            ok, out = d.shell("settings get system screen_brightness")
            return ok, out.strip()
        if name == "brightness_set":
            lvl = max(0, min(255, int(args["level"])))
            return d.shell(f"settings put system screen_brightness {lvl}")
        if name == "volume_set":
            return d.shell(f"media volume --set {int(args['level'])}")
        if name == "wifi_toggle":
            return d.shell(f"svc wifi {'enable' if args['on'] else 'disable'}")
        if name == "airplane_toggle":
            on = 1 if args["on"] else 0
            d.shell(f"settings put global airplane_mode_on {on}")
            d.shell(f"am broadcast -a android.intent.action.AIRPLANE_MODE "
                    f"--ez state {str(bool(args['on'])).lower()}")
            return True, f"airplane mode {'on' if on else 'off'}"
        if name == "reboot":
            mode = args.get("mode", "normal")
            if d.mode == "adb":
                cmd = ["adb", "-s", d.serial, "reboot"]
                if mode != "normal":
                    cmd.append(mode)
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                return r.returncode == 0, (r.stdout + r.stderr).strip()
            if mode == "normal":
                return d.shell("reboot")
            if mode == "recovery":
                return d.shell("reboot recovery")
            if mode == "bootloader":
                return d.shell("reboot bootloader")
            return False, f"unknown mode: {mode}"

        # --- clipboard / notify ---
        if name == "clipboard_get":
            if _which("termux-clipboard-get"):
                r = subprocess.run(["termux-clipboard-get"], capture_output=True,
                                    text=True, timeout=10)
                return r.returncode == 0, r.stdout
            return False, "termux-api not installed (pkg install termux-api)"
        if name == "clipboard_set":
            if _which("termux-clipboard-set"):
                r = subprocess.run(["termux-clipboard-set", args["text"]],
                                    capture_output=True, text=True, timeout=10)
                return r.returncode == 0, "clipboard set"
            return False, "termux-api not installed"
        if name == "notify":
            if _which("termux-notification"):
                r = subprocess.run(["termux-notification",
                                     "--title", args.get("title", "ARIA"),
                                     "--content", args["text"]],
                                    capture_output=True, text=True, timeout=10)
                return r.returncode == 0, "notification shown"
            return False, "termux-api not installed"
        if name == "toast":
            if _which("termux-toast"):
                r = subprocess.run(["termux-toast", args["text"]],
                                    capture_output=True, text=True, timeout=10)
                return r.returncode == 0, "toast shown"
            return False, "termux-api not installed"
        if name == "tts_speak":
            if _which("termux-tts-speak"):
                r = subprocess.run(["termux-tts-speak", args["text"]],
                                    capture_output=True, text=True, timeout=30)
                return r.returncode == 0, "spoken"
            return False, "termux-api not installed"
        if name == "vibrate":
            if _which("termux-vibrate"):
                r = subprocess.run(["termux-vibrate", "-d",
                                     str(int(args.get("duration", 500)))],
                                    capture_output=True, text=True, timeout=10)
                return r.returncode == 0, "vibrated"
            return False, "termux-api not installed"

        # --- files ---
        if name == "read_file":
            try:
                path = os.path.expanduser(args["path"])
                data = open(path, encoding="utf-8", errors="replace").read()
                mc = int(args.get("max_chars", 8000))
                return True, data[:mc] + ("…" if len(data) > mc else "")
            except Exception as e:
                return False, str(e)
        if name == "write_file":
            try:
                path = os.path.expanduser(args["path"])
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(args.get("content", ""))
                return True, f"wrote {len(args.get('content', ''))} chars to {path}"
            except Exception as e:
                return False, str(e)
        if name == "list_dir":
            try:
                path = os.path.expanduser(args.get("path", "~"))
                entries = []
                for e in sorted(os.listdir(path))[:200]:
                    p = os.path.join(path, e)
                    tag = "DIR " if os.path.isdir(p) else "    "
                    try:
                        sz = os.path.getsize(p) if os.path.isfile(p) else 0
                    except Exception:
                        sz = 0
                    entries.append(f"{tag}{sz:>10} {e}")
                return True, "\n".join(entries)
            except Exception as e:
                return False, str(e)
        if name == "search_files":
            import glob as _glob
            try:
                path = os.path.expanduser(args["path"])
                pattern = args["pattern"]
                matches = _glob.glob(os.path.join(path, "**", pattern),
                                      recursive=True)[:200]
                return True, "\n".join(matches) if matches else "(no matches)"
            except Exception as e:
                return False, str(e)

        # --- web ---
        if name == "web_search":
            try:
                from urllib.request import Request, urlopen
                q = args["query"]
                url = f"https://html.duckduckgo.com/html/?q={q}"
                req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                html = urlopen(req, timeout=20).read().decode("utf-8",
                                                               errors="replace")
                results = re.findall(
                    r'<a rel="nofollow" class="result__a" href="([^"]+)">'
                    r'([^<]+)</a>', html)[:int(args.get("max_results", 5))]
                return True, json.dumps([{"url": u, "title": t}
                                         for u, t in results], indent=2)
            except Exception as e:
                return False, str(e)
        if name == "web_fetch":
            try:
                from urllib.request import Request, urlopen
                req = Request(args["url"],
                              headers={"User-Agent": "Mozilla/5.0"})
                html = urlopen(req, timeout=20).read().decode("utf-8",
                                                               errors="replace")
                text = re.sub(r"<script.*?</script>", "", html, flags=re.S)
                text = re.sub(r"<style.*?</style>", "", text, flags=re.S)
                text = re.sub(r"<[^>]+>", "", text)
                text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
                mc = int(args.get("max_chars", 8000))
                return True, text[:mc] + ("…" if len(text) > mc else "")
            except Exception as e:
                return False, str(e)
        if name == "http_request":
            if not REQUESTS_OK:
                return False, "requests library not available"
            try:
                method = args["method"].upper()
                url = args["url"]
                s = _session()
                if method == "GET":
                    r = s.get(url, headers=args.get("headers"), timeout=30)
                elif method == "POST":
                    r = s.post(url, headers=args.get("headers"),
                                json=args.get("json"), timeout=30)
                else:
                    return False, f"unsupported method: {method}"
                return True, f"status {r.status_code}\n{r.text[:4000]}"
            except Exception as e:
                return False, str(e)
        if name == "open_url":
            return d.open_url(args["url"])

        # --- scheduling ---
        if name == "schedule_add":
            try:
                run_at = args["run_at"]
                # Support "in 5m" shorthand
                m = re.match(r"in\s+(\d+)\s*([mh])", str(run_at).lower())
                if m:
                    n, unit = int(m.group(1)), m.group(2)
                    dt = datetime.now() + (timedelta(minutes=n) if unit == "m"
                                            else timedelta(hours=n))
                    run_at = dt.isoformat(timespec="seconds")
                else:
                    # Try several formats
                    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S",
                                "%Y-%m-%dT%H:%M"):
                        try:
                            dt = datetime.strptime(run_at.replace("T", " ")[:16],
                                                    "%Y-%m-%d %H:%M")
                            run_at = dt.isoformat(timespec="seconds")
                            break
                        except Exception:
                            continue
                s = self.schedules.add(
                    agent=args["agent"], input_=args["input"],
                    run_at=run_at, repeat=args.get("repeat", "none"))
                return True, f"scheduled: {s['id']} for {run_at}"
            except Exception as e:
                return False, str(e)
        if name == "schedule_list":
            return True, json.dumps(self.schedules.all(), indent=2)
        if name == "schedule_remove":
            self.schedules.remove(args["id"])
            return True, f"removed {args['id']}"

        # --- plugins ---
        if name == "write_plugin":
            try:
                pname = args["name"]
                if not pname.endswith(".py"):
                    pname += ".py"
                safe = safe_filename(pname)
                path = os.path.join(PLUGINS_DIR, safe)
                os.makedirs(PLUGINS_DIR, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(args["content"])
                self.plugins = PluginManager()
                return True, (f"plugin '{safe}' written and loaded. "
                              f"Total tools: {len(self.plugins.by_name)} "
                              f"({', '.join(sorted(self.plugins.by_name))})")
            except Exception as e:
                return False, str(e)
        if name == "reload_plugins":
            self.plugins = PluginManager()
            return True, (f"reloaded {len(self.plugins.by_name)} plugins: "
                          + ", ".join(sorted(self.plugins.by_name)))

        # --- utility ---
        if name == "wait":
            secs = float(args.get("seconds", 1))
            end = time.time() + secs
            while time.time() < end:
                if cancel and cancel.is_cancelled():
                    raise TaskCancelled()
                time.sleep(min(0.15, max(0.0, end - time.time())))
            return True, f"waited {secs}s"

        return False, f"unknown tool: {name}"

    @staticmethod
    def _append_tool_result(messages: list, adapter: str, call: dict,
                             result: Any) -> None:
        if isinstance(result, dict) and "_vision" in result:
            v = result["_vision"]
            b64 = v.get("b64", "")
            mime = v.get("mime", "image/png")
            summary = v.get("summary", "image")
            if adapter == "anthropic":
                messages.append({"role": "user", "content": [{
                    "type": "tool_result", "tool_use_id": call["id"],
                    "content": [
                        {"type": "text", "text": summary},
                        {"type": "image", "source": {"type": "base64",
                                                      "media_type": mime,
                                                      "data": b64}}]}]})
                return
            if adapter == "gemini":
                messages.append({"role": "user", "parts": [
                    {"functionResponse": {"name": call["name"],
                                          "response": {"result": summary}}},
                    {"inlineData": {"mimeType": mime, "data": b64}}]})
                return
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": summary})
            messages.append({"role": "user", "content": [
                {"type": "text", "text": "Image attached:"},
                {"type": "image_url", "image_url": {
                    "url": f"data:{mime};base64,{b64}"}}]})
            return

        if adapter == "openai":
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": str(result)[:8000]})
        elif adapter == "anthropic":
            messages.append({"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": call["id"],
                "content": str(result)[:8000]}]})
        elif adapter == "gemini":
            messages.append({"role": "user", "parts": [{
                "functionResponse": {"name": call["name"],
                                     "response": {"result": str(result)[:8000]}}}]})


class CancelToken:
    def __init__(self):
        self._ev = threading.Event()
    def cancel(self): self._ev.set()
    def is_cancelled(self): return self._ev.is_set()


class TaskCancelled(Exception):
    pass


class AuditLog:
    _lock = threading.Lock()

    @classmethod
    def write(cls, action: str, args: dict, ok: bool, note: str = "") -> None:
        try:
            with cls._lock:
                line = json.dumps({
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "action": action,
                    "args": redact(json.dumps(args, default=str))[:1500],
                    "ok": bool(ok),
                    "note": redact(note)[:300],
                })
                os.makedirs(os.path.dirname(AUDIT_FILE), exist_ok=True)
                with open(AUDIT_FILE, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:
            pass


def _short_args(args: dict) -> str:
    try:
        s = json.dumps(args, default=str)
        return s if len(s) < 70 else s[:67] + "…"
    except Exception:
        return str(args)[:70]


def _encode_image(data: bytes, max_width: int = 1024
                   ) -> tuple[str, str]:
    if not data:
        raise ValueError("empty image data")
    if PIL_OK:
        import io
        img = _PILImage.open(io.BytesIO(data))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        if img.width > max_width:
            ratio = max_width / img.width
            img = img.resize((max_width, max(1, int(img.height * ratio))),
                             _PILImage.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        png = buf.getvalue()
        if len(png) <= 1_000_000:
            return base64.b64encode(png).decode("ascii"), "image/png"
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    if len(data) > 1_500_000:
        raise ValueError("image too large and Pillow not installed")
    return base64.b64encode(data).decode("ascii"), "image/png"


# ============================================================================
# SECTION 11 — SCHEDULER THREAD
# ============================================================================
class Scheduler:
    def __init__(self, store: ScheduleStore, agent: AgentManager,
                 bus: EventBus, tick: int = 30):
        self.store = store
        self.agent = agent
        self.bus = bus
        self.tick = tick
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._check()
            except Exception as e:
                logging.warning(f"scheduler: {e}")
            self._stop.wait(self.tick)

    def _check(self) -> None:
        for sched in self.store.due():
            self._fire(sched)

    def _fire(self, sched: dict) -> None:
        sid = sched["id"]
        self.store.mark_running(sid)

        def cb(out: str) -> None:
            self.store.mark_done(sid, out)
            self.bus.publish({"type": "schedule_fired",
                              "schedule_id": sid,
                              "agent": sched.get("agent"),
                              "output": (out or "")[:200]})

        try:
            self.agent.run_agent(sched["agent"], sched["input"], cb)
        except Exception as e:
            self.store.mark_done(sid, f"error: {e}")


# ============================================================================
# SECTION 12 — WEB SERVER
# ============================================================================
WEB_HTML = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,user-scalable=no">
<meta name="theme-color" content="#0f172a">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>ARIA — Android Agent</title>
<style>
:root {
  --bg:#0f172a; --panel:#1e293b; --panel2:#334155; --border:#475569;
  --text:#e2e8f0; --dim:#94a3b8;
  --primary:#6366f1; --accent:#8b5cf6;
  --success:#10b981; --warning:#f59e0b; --danger:#ef4444; --info:#06b6d4;
  --mono:'SF Mono','Menlo','Consolas',monospace;
}
* { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
html,body { margin:0; padding:0; height:100%; background:var(--bg); color:var(--text);
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
  font-size:14px; overflow:hidden; }
body { display:flex; flex-direction:column; }

#header { display:flex; align-items:center; gap:8px; padding:10px 14px;
  background:var(--panel); border-bottom:1px solid var(--border); flex-shrink:0; }
#brand { display:flex; align-items:baseline; gap:6px; }
#brand h1 { margin:0; font-size:17px; font-weight:700;
  background:linear-gradient(135deg,var(--primary),var(--accent));
  -webkit-background-clip:text; -webkit-text-fill-color:transparent;
  background-clip:text; letter-spacing:0.5px; }
#brand small { font-size:10px; color:var(--dim); letter-spacing:0.5px; }
#actions { display:flex; gap:4px; margin-left:auto; }
#actions button { background:transparent; border:1px solid var(--border);
  color:var(--text); width:34px; height:34px; border-radius:6px;
  font-size:15px; cursor:pointer; display:flex; align-items:center;
  justify-content:center; transition:background 0.15s; }
#actions button:hover { background:var(--panel2); }
#actions button:active { transform:scale(0.95); }

#device-bar { display:flex; align-items:center; gap:8px; padding:6px 14px;
  background:var(--panel); border-bottom:1px solid var(--border);
  font-size:11px; color:var(--dim); flex-shrink:0; cursor:pointer; }
#device-bar:hover { background:var(--panel2); }
#device-bar .conn-cta { margin-left:auto; color:var(--primary);
  font-weight:600; white-space:nowrap; }
#conn-steps { margin:8px 0 12px; padding-left:18px; font-size:13px;
  line-height:1.6; color:var(--dim); }
#conn-steps li { margin-bottom:2px; }
#conn-steps code { background:var(--panel2); padding:1px 5px;
  border-radius:3px; font-family:var(--mono); font-size:12px; }
.conn-row { display:flex; gap:6px; align-items:center; margin-bottom:8px; }
.conn-row input { margin:0; }
.conn-row input[type=number] { flex:1; min-width:0; }
.conn-row .btn-primary, .conn-row .btn-secondary { padding:8px 14px;
  border-radius:8px; border:none; cursor:pointer; font-size:13px; }
.conn-row .btn-secondary { background:var(--panel2); color:var(--text);
  border:1px solid var(--border); }
.conn-status { font-size:12px; margin:4px 0 10px; min-height:16px; }
.conn-ok { color:var(--success); }
.conn-bad { color:var(--danger); }
.conn-wait { color:var(--warning); }
#mode-badge { padding:2px 8px; border-radius:4px; font-weight:600;
  font-size:10px; letter-spacing:0.5px; text-transform:uppercase; }
#mode-badge.root { background:#064e3b; color:#6ee7b7; }
#mode-badge.adb { background:#1e3a8a; color:#93c5fd; }
#mode-badge.none { background:#7f1d1d; color:#fca5a5; }
#device-info { flex:1; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; }

#session-bar { display:flex; gap:4px; padding:6px 14px;
  background:var(--panel); border-bottom:1px solid var(--border);
  flex-shrink:0; overflow-x:auto; align-items:center; }
#session-bar select { background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:4px; padding:4px 8px;
  font-size:12px; flex:1; max-width:240px; min-width:120px; }
#session-bar button { background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:4px; padding:4px 10px;
  font-size:11px; cursor:pointer; white-space:nowrap; }
#session-bar button:active { background:var(--border); }

#chat { flex:1; overflow-y:auto; padding:16px 14px; display:flex;
  flex-direction:column; gap:8px; -webkit-overflow-scrolling:touch; }
.msg { max-width:85%; word-wrap:break-word; white-space:pre-wrap;
  line-height:1.5; font-size:14px; animation:slideIn 0.15s ease-out; }
@keyframes slideIn {
  from { opacity:0; transform:translateY(4px); }
  to { opacity:1; transform:translateY(0); }
}
.msg.user { align-self:flex-end; background:linear-gradient(135deg,#4f46e5,#7c3aed);
  padding:10px 14px; border-radius:16px 16px 4px 16px; color:white; }
.msg.agent { align-self:flex-start; background:var(--panel);
  padding:10px 14px; border-radius:16px 16px 16px 4px; }
.msg.tool { align-self:flex-start; font-family:var(--mono); font-size:11px;
  color:var(--dim); padding:3px 10px; margin-left:12px;
  border-left:2px solid var(--border); max-width:90%; }
.msg.tool.ok { color:var(--success); border-left-color:var(--success); }
.msg.tool.fail { color:var(--danger); border-left-color:var(--danger); }
.msg.phase { align-self:center; font-size:11px; color:var(--dim);
  font-style:italic; padding:2px 10px; }
.msg.error { align-self:stretch; color:var(--danger); background:#3f1d1d;
  padding:10px 14px; border-radius:8px; border:1px solid var(--danger);
  font-size:12px; }

#input-area { background:var(--panel); border-top:1px solid var(--border);
  padding:10px 14px; flex-shrink:0;
  padding-bottom:calc(10px + env(safe-area-inset-bottom)); }
#input-top { display:flex; gap:6px; margin-bottom:8px; align-items:center; }
#agent-select { flex:1; background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:6px; padding:6px 10px;
  font-size:13px; }
#long-term-label { display:flex; align-items:center; gap:4px;
  font-size:11px; color:var(--dim); white-space:nowrap; }
#input-bottom { display:flex; gap:8px; align-items:flex-end; }
#input { flex:1; background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:10px; padding:10px 12px;
  font-family:inherit; font-size:14px; resize:none; min-height:44px;
  max-height:180px; line-height:1.4; }
#input:focus { outline:none; border-color:var(--primary); }
#send { background:linear-gradient(135deg,var(--primary),var(--accent));
  color:white; border:none; padding:0 18px; height:44px;
  border-radius:10px; font-size:14px; font-weight:600; cursor:pointer;
  white-space:nowrap; }
#send:disabled { opacity:0.4; cursor:not-allowed; }
#stop { display:none; background:var(--danger); color:white; border:none;
  width:44px; height:44px; border-radius:10px; font-size:18px;
  cursor:pointer; }

.modal-bg { position:fixed; inset:0; background:rgba(0,0,0,0.75);
  display:flex; align-items:center; justify-content:center;
  z-index:1000; padding:16px; animation:fadeIn 0.15s; }
@keyframes fadeIn { from{opacity:0} to{opacity:1} }
.modal { background:var(--panel); border:1px solid var(--border);
  border-radius:12px; padding:20px; max-width:520px; width:100%;
  max-height:85vh; overflow-y:auto;
  box-shadow:0 20px 60px rgba(0,0,0,0.5); }
.modal h3 { margin:0 0 14px; font-size:17px; color:var(--text); }
.modal p { margin:0 0 16px; font-size:14px; line-height:1.5;
  white-space:pre-wrap; word-break:break-word; color:var(--dim); }
.modal-buttons { display:flex; gap:8px; justify-content:flex-end;
  flex-wrap:wrap; margin-top:16px; }
.modal-buttons button { padding:10px 18px; border-radius:8px; border:none;
  font-size:13px; font-weight:600; cursor:pointer; }
.btn-primary { background:linear-gradient(135deg,var(--primary),var(--accent));
  color:white; }
.btn-secondary { background:var(--panel2); color:var(--text);
  border:1px solid var(--border); }
.btn-danger { background:var(--danger); color:white; }
.modal input[type=text], .modal input[type=password], .modal textarea,
.modal select {
  width:100%; background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:8px; padding:10px 12px;
  font-family:inherit; font-size:13px; margin-bottom:12px; }
.modal textarea { min-height:80px; resize:vertical; font-family:var(--mono); }
.modal label { display:block; font-size:12px; color:var(--dim);
  margin-bottom:6px; font-weight:500; }
.modal label.check { display:flex; align-items:center; gap:8px;
  color:var(--text); font-size:13px; margin-bottom:10px; cursor:pointer; }
.modal input[type=checkbox] { width:16px; height:16px; }
.modal h4 { margin:16px 0 10px; font-size:13px; color:var(--primary);
  text-transform:uppercase; letter-spacing:1px; font-weight:600; }
.modal table { width:100%; font-size:12px; border-collapse:collapse; }
.modal table th { text-align:left; padding:8px 6px;
  border-bottom:1px solid var(--border); color:var(--dim);
  font-weight:600; font-size:11px; text-transform:uppercase; }
.modal table td { padding:8px 6px; border-bottom:1px solid var(--panel2); }
.modal table td button { background:var(--danger); color:white;
  border:none; padding:4px 10px; border-radius:4px; font-size:11px;
  cursor:pointer; }

#toast { position:fixed; bottom:80px; left:50%; transform:translateX(-50%);
  background:var(--panel2); color:var(--text); padding:10px 20px;
  border-radius:20px; font-size:12px; opacity:0; transition:opacity 0.3s;
  z-index:2000; pointer-events:none; border:1px solid var(--border); }
#toast.show { opacity:1; }

@media (max-width: 600px) {
  #brand small { display:none; }
  .msg { max-width:95%; }
  .modal { padding:16px; }
}
</style>
</head>
<body>
<div id="header">
  <div id="brand">
    <h1>ARIA</h1>
    <small>ANDROID AGENT</small>
  </div>
  <div id="actions">
    <button onclick="openSettings()" title="Settings">⚙</button>
    <button onclick="openPlugins()" title="Plugins">🧩</button>
    <button onclick="openSchedules()" title="Schedules">📅</button>
  </div>
</div>
<div id="device-bar" onclick="openConnect()" title="Device connection — tap to pair or check root">
  <span id="mode-badge">…</span>
  <span id="device-info">connecting…</span>
  <span class="conn-cta" id="conn-cta">Connect</span>
</div>
<div id="session-bar">
  <select id="session-select" onchange="switchSession(this.value)"></select>
  <button onclick="newSession()">+ New</button>
  <button onclick="renameSession()">Rename</button>
  <button onclick="deleteSession()">✕</button>
</div>
<div id="chat"></div>
<div id="input-area">
  <div id="input-top">
    <select id="agent-select"></select>
    <label id="long-term-label">
      <input type="checkbox" id="long-term-cb"> Long-term
    </label>
  </div>
  <div id="input-bottom">
    <textarea id="input" placeholder="Ask ARIA to do something…" rows="1"></textarea>
    <button id="stop" onclick="stopRun()">■</button>
    <button id="send" onclick="sendMessage()">Send</button>
  </div>
</div>
<div id="modals"></div>
<div id="toast"></div>

<script>
let lastId = 0, isRunning = false, sessions = [];

function $(id) { return document.getElementById(id); }
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
    '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
  }[c]));
}
async function api(path, opts) {
  try {
    const r = await fetch(path, opts);
    return await r.json();
  } catch (e) {
    return {error: String(e)};
  }
}
function toast(msg) {
  const t = $('toast'); t.textContent = msg; t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 2000);
}
function addMsg(role, text, extra) {
  const c = $('chat');
  const d = document.createElement('div');
  d.className = 'msg ' + role + (extra ? ' ' + extra : '');
  d.textContent = text;
  c.appendChild(d);
  c.scrollTop = c.scrollHeight;
  return d;
}
function clearChat() { $('chat').innerHTML = ''; }

async function poll() {
  try {
    const r = await api(`/api/poll?since=${lastId}&timeout=25`);
    if (r.events) for (const ev of r.events) handleEvent(ev);
    if (r.next_id) lastId = r.next_id;
  } catch (e) {}
  setTimeout(poll, 100);
}

function handleEvent(ev) {
  if (ev.type === 'agent_event') {
    const k = ev.kind, p = ev.payload;
    if (k === 'phase') addMsg('phase', p);
    else if (k === 'step') {
      const [i, total, desc, state] = p;
      const mark = {running:'▸', ok:'✓', fail:'✕'}[state] || '·';
      addMsg('tool', `[${i}/${total}] ${mark} ${desc}`,
              state === 'ok' ? 'ok' : (state === 'fail' ? 'fail' : ''));
    } else if (k === 'stream') {
      addMsg('agent', String(p));
    }
  } else if (ev.type === 'confirm_request') {
    showConfirm(ev);
  } else if (ev.type === 'run_start') {
    isRunning = true;
    $('send').disabled = true;
    $('stop').style.display = 'block';
  } else if (ev.type === 'run_end') {
    isRunning = false;
    $('send').disabled = false;
    $('stop').style.display = 'none';
    if (ev.output) {
      const last = $('chat').lastElementChild;
      const dup = last && last.classList.contains('msg') &&
                  last.textContent === ev.output;
      if (!dup) addMsg(ev.success ? 'agent' : 'error', ev.output);
    }
    refreshSessions();
  } else if (ev.type === 'schedule_fired') {
    addMsg('phase', `📅 Schedule fired: ${ev.agent}`);
  }
}

function showConfirm(ev) {
  const modal = document.createElement('div');
  modal.className = 'modal-bg';
  let body = `<h3>${esc(ev.title)}</h3><p>${esc(ev.message)}</p>`;
  let btns = '';
  if (ev.kind === 'yesno') {
    btns = `<button class="btn-danger" onclick="answer('${ev.req_id}', false)">Cancel</button>
            <button class="btn-primary" onclick="answer('${ev.req_id}', true)">Confirm</button>`;
  } else if (ev.kind === 'input') {
    body += `<input type="text" id="ci-${ev.req_id}" value="${esc(ev.default || '')}" placeholder="Your answer…">`;
    btns = `<button class="btn-secondary" onclick="answer('${ev.req_id}', '')">Skip</button>
            <button class="btn-primary" onclick="answerInput('${ev.req_id}')">Send</button>`;
  } else if (ev.kind === 'choice') {
    btns = ev.options.map((o, i) =>
      `<button class="${i === 0 ? 'btn-primary' : 'btn-secondary'}"
        onclick='answer(${JSON.stringify(ev.req_id)}, ${JSON.stringify(o)})'>${esc(o)}</button>`
    ).join('');
  }
  modal.innerHTML = `<div class="modal">${body}<div class="modal-buttons">${btns}</div></div>`;
  $('modals').appendChild(modal);
  // Focus input if it exists
  const inp = modal.querySelector('input[type=text]');
  if (inp) setTimeout(() => inp.focus(), 100);
}

async function answer(reqId, value) {
  await api('/api/confirm', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({req_id: reqId, value}),
  });
  $('modals').innerHTML = '';
}
function answerInput(reqId) {
  const val = $('ci-' + reqId).value;
  answer(reqId, val);
}

async function sendMessage() {
  if (isRunning) return;
  const input = $('input').value.trim();
  const agent = $('agent-select').value;
  if (!input) return;
  addMsg('user', input);
  $('input').value = '';
  $('input').style.height = 'auto';
  await api('/api/run', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      agent, input,
      long_term: $('long-term-cb').checked,
    }),
  });
}

async function stopRun() {
  await api('/api/cancel', {method: 'POST'});
}

let lastMode = null;

async function refreshStatus() {
  const d = await api('/api/status');
  if (d.error) return;
  const badge = $('mode-badge');
  badge.textContent = d.mode;
  badge.className = d.mode;
  $('device-info').textContent = d.mode === 'none'
    ? 'No device access — pair ADB or run as root'
    : `${d.device || 'unknown'} · Android ${d.android || '?'}`;
  $('device-info').style.color = '';
  if (d.unsupported) {
    $('device-info').textContent = '⚠ ' + d.unsupported;
    $('device-info').style.color = 'var(--danger)';
  }
  const cta = $('conn-cta');
  if (cta) {
    if (d.mode === 'none') {
      cta.textContent = 'Connect →';
      if (d.adb_state) $('device-info').textContent = d.adb_state;
    } else {
      cta.textContent = d.mode === 'root' ? 'Root ✓' : 'ADB ✓';
    }
  }
  // Auto-open the connect panel once per page load when there is no
  // device yet, so the user can't miss how to connect.
  if (d.mode === 'none' && lastMode !== 'none' && !sessionStorage.getItem('connAsked')) {
    sessionStorage.setItem('connAsked', '1');
    openConnect(d);
  }
  lastMode = d.mode;
}

function openConnect(status) {
  const already = $('connect-modal');
  if (already) return;
  const d = status || {};
  const mode = d.mode || 'none';
  const adbNote = mode === 'none'
    ? `<div class="conn-status conn-wait" id="conn-now">${esc(d.adb_state || 'No device access yet.')}</div>`
    : (mode === 'root'
        ? `<div class="conn-status conn-ok" id="conn-now">Connected as root — ${esc(d.device || 'device')} · Android ${esc(d.android || '?')}</div>`
        : `<div class="conn-status conn-ok" id="conn-now">Connected via wireless ADB — ${esc(d.device || 'device')} · Android ${esc(d.android || '?')}</div>`);
  const html = `<div class="modal">
    <h3>Connect device</h3>
    ${adbNote}
    <h4 style="margin:12px 0 4px;font-size:13px">Wireless debugging (non-root)</h4>
    <ol id="conn-steps">
      <li>Settings → Developer options → Wireless debugging → on</li>
      <li>Tap <b>Pair device with pairing code</b></li>
      <li>Enter the <b>pairing port</b> and 6-digit <b>code</b> below</li>
      <li>Then enter the <b>debugging port</b> (IP &amp; port screen) and Connect</li>
    </ol>
    <div class="conn-row">
      <input type="number" id="pair-port" placeholder="pairing port" inputmode="numeric">
      <input type="number" id="pair-code" placeholder="6-digit code" inputmode="numeric">
      <button class="btn-primary" id="pair-btn" onclick="doPair()">Pair</button>
    </div>
    <div class="conn-status" id="pair-result"></div>
    <div class="conn-row">
      <input type="number" id="dbg-port" placeholder="debug port" inputmode="numeric">
      <button class="btn-secondary" id="connect-btn" onclick="doConnect()">Connect</button>
    </div>
    <div class="conn-status" id="connect-result"></div>
    <h4 style="margin:12px 0 4px;font-size:13px">Root</h4>
    <div class="conn-row">
      <button class="btn-secondary" id="root-btn" onclick="checkRoot()">Check root (su)</button>
    </div>
    <div class="conn-status" id="root-result"></div>
    <div class="modal-buttons">
      <button class="btn-secondary" onclick="closeModal(false)">Close</button>
    </div>
  </div>`;
  const wrap = document.createElement('div');
  wrap.className = 'modal-bg'; wrap.id = 'connect-modal';
  wrap.innerHTML = html;
  $('modals').appendChild(wrap);
}

function connSet(id, text, cls) {
  const el = $(id); if (!el) return;
  el.textContent = text; el.className = 'conn-status' + (cls ? ' ' + cls : '');
}
function connBusy(btn, on, label) {
  const b = $(btn); if (!b) return;
  b.disabled = on;
  if (on) { b.dataset.label = b.textContent; b.textContent = label || '…'; }
  else if (b.dataset.label) { b.textContent = b.dataset.label; }
}

async function doPair() {
  const port = ($('pair-port').value || '').trim();
  const code = ($('pair-code').value || '').trim();
  if (!/^\d+$/.test(port) || !/^\d+$/.test(code)) {
    connSet('pair-result', 'Port and code must be numbers.', 'conn-bad'); return;
  }
  connBusy('pair-btn', true, 'Pairing…');
  connSet('pair-result', 'Pairing…', 'conn-wait');
  const r = await api(`/api/pair?port=${encodeURIComponent(port)}&code=${encodeURIComponent(code)}`);
  connBusy('pair-btn', false);
  if (r.ok) {
    connSet('pair-result', '✓ Paired. ' + (r.output || '') +
            ' — now enter the debug port and Connect.', 'conn-ok');
  } else {
    connSet('pair-result', '✕ ' + (r.error || r.output || 'pairing failed'), 'conn-bad');
  }
  await refreshStatus();
}

async function doConnect() {
  const port = ($('dbg-port').value || '').trim();
  if (!/^\d+$/.test(port)) {
    connSet('connect-result', 'Debug port must be a number.', 'conn-bad'); return;
  }
  connBusy('connect-btn', true, 'Connecting…');
  connSet('connect-result', 'Connecting…', 'conn-wait');
  const r = await api(`/api/connect?port=${encodeURIComponent(port)}`);
  connBusy('connect-btn', false);
  if (r.ok) {
    connSet('connect-result', '✓ ' + ((r.output || '').trim() || 'Connected') +
            (r.mode && r.mode !== 'none' ? ' (' + r.mode + ')' : ''), 'conn-ok');
    if (r.mode && r.mode !== 'none') toast('Device connected via ' + r.mode);
  } else {
    connSet('connect-result', '✕ ' + (r.error || r.output || 'connect failed'), 'conn-bad');
  }
  await refreshStatus();
}

async function checkRoot() {
  connBusy('root-btn', true, 'Checking…');
  connSet('root-result', 'Running su -c id…', 'conn-wait');
  const r = await api('/api/root/check');
  connBusy('root-btn', false);
  if (r.root) {
    connSet('root-result', '✓ Root granted — ' + (r.uid || 'uid=0'), 'conn-ok');
    toast('Root access granted');
  } else {
    connSet('root-result', '✕ ' + (r.error || 'no root'), 'conn-bad');
  }
  await refreshStatus();
}

async function refreshAgents() {
  const d = await api('/api/agents');
  const sel = $('agent-select');
  sel.innerHTML = '';
  for (const a of d.agents || []) {
    const o = document.createElement('option');
    o.value = a.name; o.textContent = a.name;
    sel.appendChild(o);
  }
}

async function refreshSessions() {
  const d = await api('/api/sessions');
  sessions = d.sessions || [];
  const sel = $('session-select');
  sel.innerHTML = '';
  for (const s of sessions) {
    const o = document.createElement('option');
    o.value = s.id;
    o.textContent = s.title + (s.current ? ' ●' : '') + ` (${s.count})`;
    if (s.current) o.selected = true;
    sel.appendChild(o);
  }
}

async function loadMessages() {
  const d = await api('/api/session/messages');
  clearChat();
  for (const m of d.messages || []) {
    addMsg(m.role === 'user' ? 'user' : 'agent', m.content);
  }
}

async function switchSession(id) {
  await api('/api/sessions/switch', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id}),
  });
  await loadMessages();
  await refreshSessions();
}

async function newSession() {
  const title = prompt('Session title (blank = auto):', '');
  if (title === null) return;
  await api('/api/sessions/new', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title}),
  });
  await loadMessages();
  await refreshSessions();
}

async function renameSession() {
  const id = $('session-select').value;
  const s = sessions.find(x => x.id === id);
  const title = prompt('New title:', s?.title || '');
  if (title === null) return;
  await api('/api/sessions/rename', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id, title}),
  });
  await refreshSessions();
}

async function deleteSession() {
  const id = $('session-select').value;
  if (!confirm('Delete this session?')) return;
  await api('/api/sessions/delete', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id}),
  });
  await loadMessages();
  await refreshSessions();
}

async function openSettings() {
  const d = await api('/api/settings');
  const pd = await api('/api/providers');
  const s = d.settings || {};
  const keys = s.keys || {};
  const provs = pd.providers || {};
  const avail = pd.available || [];
  const agentNames = (await api('/api/agents')).agents || [];
  let agentHtml = '';
  for (const a of agentNames) {
    const prov = a.configured_provider || 'openai';
    const provOpts = Object.keys(provs).map(p =>
      `<option value="${p}" ${p === prov ? 'selected' : ''}>${esc(provs[p].label)}${provs[p].has_key ? ' ✓' : ''}</option>`).join('');
    const mdls = (provs[prov] && provs[prov].models) || [];
    const curMdl = a.configured_model || '';
    const mdlList = mdls.includes(curMdl) || !curMdl ? mdls : [curMdl, ...mdls];
    const mdlOpts = mdlList.map(m =>
      `<option value="${esc(m)}"></option>`).join('');
    agentHtml += `<label>${esc(a.name)} — provider</label>
      <select id="prov-${esc(a.name)}" onchange="syncModels('${esc(a.name)}')">${provOpts}</select>
      <label>${esc(a.name)} — model <span style="color:var(--dim);font-weight:400">(pick or type any model id)</span></label>
      <input id="mdl-${esc(a.name)}" list="mdllist-${esc(a.name.replace(/\s+/g, '_'))}" value="${esc(curMdl)}"
             placeholder="${esc((mdls[0] || 'model id'))}" autocomplete="off" spellcheck="false">
      <datalist id="mdllist-${esc(a.name.replace(/\s+/g, '_'))}">${mdlOpts}</datalist>`;
  }
  let html = `<div class="modal">
    <h3>Settings</h3>
    ${avail.length ? `<p style="color:var(--success)">Keys detected: ${avail.join(', ')}</p>`
      : `<p style="color:var(--warning)">⚠ No API key detected yet — paste one below.</p>`}
    <label class="check">
      <input type="checkbox" id="s-auto-confirm" ${s.auto_confirm ? 'checked' : ''}>
      Auto-confirm all actions <span style="color:var(--warning)">⚠ (not recommended)</span>
    </label>
    <label class="check">
      <input type="checkbox" id="s-dry-run" ${s.dry_run ? 'checked' : ''}>
      Dry run (plan only, no execution)
    </label>
    <label class="check">
      <input type="checkbox" id="s-supervisor" ${s.supervisor ? 'checked' : ''}>
      Supervisor verification (check results before completing)
    </label>
    <h4>Round limits</h4>
    <label>Max rounds (normal runs)</label>
    <input type="number" id="s-max-rounds" min="1" max="2000" step="1"
           value="${esc(String(s.max_rounds ?? 40))}">
    <label>Max rounds (long-term mode)</label>
    <input type="number" id="s-long-term-max-rounds" min="1" max="2000" step="1"
           value="${esc(String(s.long_term_max_rounds ?? 200))}">
    <h4>Agent models</h4>
    ${agentHtml}
    <h4>API Keys</h4>`;
  const provList = ['openai', 'anthropic', 'gemini', 'deepseek', 'groq', 'openrouter', 'mistral'];
  for (const p of provList) {
    html += `<label>${esc((provs[p] && provs[p].label) || p)}</label>
             <input type="password" id="key-${p}" value="${esc(keys[p] || '')}"
                    placeholder="paste your ${p} key">
             <button class="btn-secondary" onclick="testKey('${p}')">Test</button>
             <span id="keytest-${p}" style="font-size:12px"></span>`;
  }
  html += `<div class="modal-buttons">
    <button class="btn-secondary" onclick="closeModal()">Cancel</button>
    <button class="btn-primary" onclick="saveSettings()">Save</button>
  </div></div>`;
  const m = document.createElement('div');
  m.className = 'modal-bg'; m.innerHTML = html;
  $('modals').appendChild(m);
}

async function syncModels(agentName) {
  const pd = await api('/api/providers');
  const provs = pd.providers || {};
  const prov = $('prov-' + agentName).value;
  const inp = $('mdl-' + agentName);
  const dl = $('mdllist-' + agentName.replace(/\s+/g, '_'));
  if (!inp || !dl) return;
  const mdls = (provs[prov] && provs[prov].models) || [];
  dl.innerHTML = '';
  for (const m of mdls) {
    const o = document.createElement('option');
    o.value = m; dl.appendChild(o);
  }
  // keep the user's value if it's a known model for the new provider,
  // otherwise switch to the provider's first suggestion.
  if (!mdls.includes(inp.value)) inp.value = mdls[0] || '';
}

async function testKey(prov) {
  const el = $('keytest-' + prov);
  el.textContent = 'testing…'; el.style.color = 'var(--dim)';
  const v = $('key-' + prov).value.trim();
  if (v && !v.startsWith('•')) {
    await api('/api/settings', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({keys: {[prov]: v}}),
    });
  }
  const r = await api('/api/key/test', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({provider: prov}),
  });
  if (r.ok) { el.textContent = '✓ works'; el.style.color = 'var(--success)'; }
  else { el.textContent = '✕ ' + (r.error || 'failed'); el.style.color = 'var(--danger)'; }
}

async function saveSettings() {
  const keys = {};
  for (const p of ['openai', 'anthropic', 'gemini', 'deepseek', 'groq', 'openrouter', 'mistral']) {
    const v = $('key-' + p).value.trim();
    if (v && !v.startsWith('•')) keys[p] = v;
  }
  await api('/api/settings', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      auto_confirm: $('s-auto-confirm').checked,
      dry_run: $('s-dry-run').checked,
      supervisor: $('s-supervisor').checked,
      max_rounds: Number($('s-max-rounds').value) || 40,
      long_term_max_rounds: Number($('s-long-term-max-rounds').value) || 200,
      keys,
    }),
  });
  // persist each agent's provider/model
  const agents = (await api('/api/agents')).agents || [];
  for (const a of agents) {
    const pe = $('prov-' + a.name), me = $('mdl-' + a.name);
    if (pe && me) {
      const mdl = me.value.trim();
      await api('/api/agent/model', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({agent: a.name, provider: pe.value, model: mdl}),
      });
    }
  }
  closeModal();
  toast('Settings saved');
}

async function openPlugins() {
  const d = await api('/api/plugins');
  const list = (d.plugins || []).map(p => `<li><code>${esc(p)}</code></li>`).join('');
  const m = document.createElement('div'); m.className = 'modal-bg';
  m.innerHTML = `<div class="modal">
    <h3>Plugins (${(d.plugins || []).length})</h3>
    <p>Plugin folder: <code>${esc(d.dir)}</code></p>
    <ul>${list || '<li><em>none loaded</em></li>'}</ul>
    <p style="font-size:12px;margin-top:12px">
      Drop a .py file in the folder and click Reload.
      ARIA can also write plugins itself — just ask!
    </p>
    <div class="modal-buttons">
      <button class="btn-secondary" onclick="closeModal()">Close</button>
      <button class="btn-primary" onclick="reloadPlugins()">Reload</button>
    </div></div>`;
  $('modals').appendChild(m);
}
async function reloadPlugins() {
  await api('/api/plugins/reload', {method: 'POST'});
  closeModal(); openPlugins();
}

async function openSchedules() {
  const d = await api('/api/schedules');
  const rows = (d.schedules || []).map(s => `<tr>
    <td>${esc(s.run_at.replace('T', ' ').slice(0, 16))}</td>
    <td>${esc(s.agent)}</td>
    <td>${esc(s.repeat)}</td>
    <td>${esc(s.status)}</td>
    <td><button onclick="delSchedule('${s.id}')">✕</button></td>
  </tr>`).join('');
  const m = document.createElement('div'); m.className = 'modal-bg';
  m.innerHTML = `<div class="modal">
    <h3>Scheduled Tasks</h3>
    <table>
      <thead><tr><th>When</th><th>Agent</th><th>Repeat</th><th>Status</th><th></th></tr></thead>
      <tbody>${rows || '<tr><td colspan="5"><em>no schedules</em></td></tr>'}</tbody>
    </table>
    <div class="modal-buttons">
      <button class="btn-primary" onclick="newSchedule()">+ New</button>
      <button class="btn-secondary" onclick="closeModal()">Close</button>
    </div></div>`;
  $('modals').appendChild(m);
}
async function newSchedule() {
  const agent = prompt('Agent name:', 'Android Auto-Pilot');
  if (!agent) return;
  const input = prompt('Task input:');
  if (!input) return;
  const when = prompt('When (YYYY-MM-DD HH:MM or "in 5m"):',
    'in 5m');
  if (!when) return;
  const repeat = prompt('Repeat: none / hourly / daily / weekly', 'none') || 'none';
  await api('/api/schedules/new', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({agent, input, run_at: when, repeat}),
  });
  closeModal(); openSchedules();
}
async function delSchedule(id) {
  await api('/api/schedules/delete', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id}),
  });
  closeModal(); openSchedules();
}

function closeModal(alsoConnect) {
  const m = $('modals'); if (m.lastChild) m.removeChild(m.lastChild);
  if (alsoConnect === false) {
    const cm = $('connect-modal');
    if (cm && cm.parentNode) cm.parentNode.removeChild(cm);
  }
}

$('input').addEventListener('input', function() {
  this.style.height = 'auto';
  this.style.height = Math.min(this.scrollHeight, 180) + 'px';
});
$('input').addEventListener('keydown', function(e) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault(); sendMessage();
  }
});

async function init() {
  await refreshStatus();
  await refreshAgents();
  await refreshSessions();
  await loadMessages();
  poll();
  setInterval(refreshStatus, 5000);
  setInterval(refreshSessions, 15000);
}
init();
</script>
</body>
</html>'''


class WebServer:
    def __init__(self, device: AndroidDevice, agent: AgentManager,
                 bus: EventBus, confirm: ConfirmationBroker,
                 schedules: ScheduleStore, plugins: PluginManager,
                 port: int = DEFAULT_PORT):
        self.device = device
        self.agent = agent
        self.bus = bus
        self.confirm = confirm
        self.schedules = schedules
        self.plugins = plugins
        self.port = port

    def make_handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, data, code=200):
                b = json.dumps(data, default=str).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b)

            def _body(self):
                n = int(self.headers.get("Content-Length", 0) or 0)
                if not n:
                    return {}
                try:
                    return json.loads(self.rfile.read(n).decode("utf-8"))
                except Exception:
                    return {}

            def do_GET(self):
                p = urlparse(self.path)
                path = p.path
                if path in ("/", "/index.html"):
                    b = WEB_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(b)
                    return
                if path == "/api/poll":
                    qs = parse_qs(p.query)
                    since = int(qs.get("since", ["0"])[0])
                    timeout = int(qs.get("timeout", ["25"])[0])
                    events, nid = srv.bus.poll(since, timeout)
                    self._json({"events": events, "next_id": nid})
                    return
                if path == "/api/status":
                    d = srv.device
                    # Re-probe if we have no access — su may have been
                    # granted or adb may have connected since startup.
                    if d.mode == "none":
                        d.refresh_mode()
                    self._json({
                        "mode": d.mode,
                        "device": d.info.get("model", "") if d.mode != "none" else "",
                        "android": d.info.get("android", ""),
                        "serial": d.serial,
                        "termux": _is_termux(),
                        "sdk": d.info.get("sdk", ""),
                        "unsupported": d.info.get("unsupported", ""),
                        "adb_state": d.info.get("adb_state", ""),
                    })
                    return
                if path == "/api/root/check":
                    # Report the real outcome of a root probe so the
                    # connect panel can show "grant the su prompt on the
                    # phone" instead of a silent failure.
                    if not _which("su"):
                        self._json({"root": False,
                                    "error": "su not available on this device"})
                        return
                    try:
                        r = subprocess.run(["su", "-c", "id"],
                                           capture_output=True, text=True,
                                           timeout=6)
                        out = ((r.stdout or "") + (r.stderr or "")).strip()
                        ok = "uid=0" in (r.stdout or "")
                        if ok:
                            srv.device.refresh_mode()
                        self._json({"root": ok,
                                    "uid": out[:200] if ok else "",
                                    "error": "" if ok else (
                                        out[:200] or
                                        "su denied — grant the Termux superuser "
                                        "prompt on your phone")})
                    except subprocess.TimeoutExpired:
                        self._json({"root": False,
                                    "error": "su timed out — grant the Termux "
                                             "superuser prompt on your phone"})
                    except Exception as e:
                        self._json({"root": False, "error": str(e)})
                    return
                if path == "/api/pair":
                    # Non-root wireless-debugging path: run the pairing
                    # handshake from inside the app so the user never has
                    # to leave for a Termux prompt.
                    port = str((parse_qs(p.query).get("port") or [""])[0])
                    code = str((parse_qs(p.query).get("code") or [""])[0])
                    if not port.isdigit() or not code.isdigit():
                        self._json({"ok": False,
                                    "error": "port and code must be numeric"},
                                   400)
                        return
                    r = subprocess.run(
                        ["adb", "pair", f"localhost:{port}", code],
                        capture_output=True, text=True, timeout=25)
                    ok = r.returncode == 0
                    if ok:
                        srv.device.refresh_mode()
                    self._json({"ok": ok,
                                "output": ((r.stdout or "") +
                                           (r.stderr or "")).strip(),
                                "mode": srv.device.mode})
                    return
                if path == "/api/connect":
                    port = str((parse_qs(p.query).get("port") or [""])[0])
                    if not port.isdigit():
                        self._json({"ok": False,
                                    "error": "port must be numeric"}, 400)
                        return
                    r = subprocess.run(
                        ["adb", "connect", f"localhost:{port}"],
                        capture_output=True, text=True, timeout=15)
                    ok = r.returncode == 0
                    if ok:
                        srv.device.refresh_mode()
                    self._json({"ok": ok,
                                "output": ((r.stdout or "") +
                                           (r.stderr or "")).strip(),
                                "mode": srv.device.mode})
                    return
                if path == "/api/sessions":
                    out = []
                    for s in srv.agent.sessions.list_all():
                        out.append({
                            "id": s.id, "title": s.title,
                            "current": s.id == srv.agent.sessions.current_id,
                            "count": len(s.messages),
                        })
                    self._json({"sessions": out})
                    return
                if path == "/api/session/messages":
                    ses = srv.agent.sessions.current()
                    self._json({"messages": ses.messages if ses else []})
                    return
                if path == "/api/agents":
                    out = []
                    for n in srv.agent.get_agent_names():
                        a = srv.agent.agents.get(n, {})
                        prov, mdl, _ = srv.agent.effective_provider_model(a)
                        out.append({"name": n,
                                    "description": a.get("description", ""),
                                    "provider": prov, "model": mdl,
                                    "configured_provider": a.get("provider", ""),
                                    "configured_model": a.get("model", "")})
                    self._json({"agents": out})
                    return
                if path == "/api/providers":
                    self._json({
                        "providers": {p: {
                            "label": v.get("label", p),
                            "default_model": v.get("default_model", ""),
                            "models": v.get("models", []),
                            "has_key": bool(srv.agent.resolve_key(p)),
                        } for p, v in PROVIDERS.items()},
                        "available": srv.agent.available_providers(),
                    })
                    return
                if path == "/api/settings":
                    s = dict(srv.agent.settings)
                    keys = dict(s.get("keys") or {})
                    s["keys"] = {p: ("•" * 10 if keys.get(p) else "")
                                  for p in PROVIDERS}
                    self._json({"settings": s})
                    return
                if path == "/api/plugins":
                    self._json({"plugins": sorted(srv.plugins.by_name),
                                "dir": PLUGINS_DIR,
                                "errors": srv.plugins.errors})
                    return
                if path == "/api/schedules":
                    self._json({"schedules": srv.schedules.all()})
                    return
                self.send_response(404); self.end_headers()

            def do_POST(self):
                path = urlparse(self.path).path
                data = self._body()
                if path == "/api/run":
                    agent = data.get("agent", "Android Auto-Pilot")
                    inp = data.get("input", "")
                    lt = bool(data.get("long_term", False))
                    # run_agent() already spawns a worker thread and returns
                    # immediately; the final output arrives via run_end/stream
                    # events. Calling it directly here is correct and does
                    # NOT block the HTTP handler.
                    srv.agent.run_agent(agent, inp, lambda out: None,
                                        long_term=lt)
                    self._json({"ok": True}); return
                if path == "/api/cancel":
                    srv.agent.cancel_current()
                    self._json({"ok": True}); return
                if path == "/api/confirm":
                    ok = srv.confirm.answer(data.get("req_id", ""),
                                            data.get("value"))
                    self._json({"ok": ok}); return
                if path == "/api/sessions/new":
                    s = srv.agent.sessions.create(title=data.get("title", ""))
                    self._json({"id": s.id}); return
                if path == "/api/sessions/switch":
                    ok = srv.agent.sessions.switch(data.get("id", ""))
                    self._json({"ok": ok}); return
                if path == "/api/sessions/rename":
                    ok = srv.agent.sessions.rename(data.get("id", ""),
                                                    data.get("title", ""))
                    self._json({"ok": ok}); return
                if path == "/api/sessions/delete":
                    ok = srv.agent.sessions.delete(data.get("id", ""))
                    self._json({"ok": ok}); return
                if path == "/api/settings":
                    s = srv.agent.settings
                    for k in ("auto_confirm", "dry_run", "supervisor"):
                        if k in data:
                            s[k] = bool(data[k])
                    for k in ("max_rounds", "long_term_max_rounds"):
                        if k in data:
                            try:
                                v = int(data[k])
                            except (TypeError, ValueError):
                                continue
                            if v >= 1:
                                s[k] = min(v, 2000)
                    if "keys" in data and isinstance(data["keys"], dict):
                        # Merge: don't overwrite with masked placeholders
                        cur = dict(s.get("keys") or {})
                        for p, v in data["keys"].items():
                            if v and not v.startswith("•"):
                                cur[p] = v
                        s["keys"] = cur
                    srv.agent.save_settings()
                    srv.confirm.auto_yes = bool(s.get("auto_confirm", False))
                    self._json({"ok": True}); return
                if path == "/api/agent/model":
                    n = data.get("agent", "")
                    a = srv.agent.agents.get(n)
                    if not a:
                        self._json({"ok": False, "error": "no such agent"}, 400)
                        return
                    prov = data.get("provider", a.get("provider", "openai"))
                    if prov not in PROVIDERS:
                        self._json({"ok": False,
                                    "error": f"unknown provider {prov}"}, 400)
                        return
                    mdl = str(data.get("model") or "").strip()[:120]
                    if not mdl:
                        mdl = PROVIDERS[prov].get("default_model", "")
                    a["provider"] = prov
                    a["model"] = mdl
                    srv.agent.save_settings()
                    self._json({"ok": True, "provider": prov, "model": mdl})
                    return
                if path == "/api/key/test":
                    prov = data.get("provider", "")
                    if prov not in PROVIDERS:
                        self._json({"ok": False,
                                    "error": f"unknown provider {prov}"}, 400)
                        return
                    key = srv.agent.resolve_key(prov)
                    if not key:
                        self._json({"ok": False, "error": "no key stored"}, 400)
                        return
                    try:
                        r = call_llm(
                            prov, key,
                            PROVIDERS[prov].get("default_model", ""),
                            "Reply with the single word OK.",
                            [{"role": "user", "content": "ping"}], [])
                        self._json({"ok": True,
                                    "reply": (r.get("text") or "")[:80]})
                    except LLMError as e:
                        self._json({"ok": False, "error": str(e)[:300]}, 200)
                    return
                if path == "/api/plugins/reload":
                    srv.plugins = PluginManager()
                    srv.agent.plugins = srv.plugins
                    self._json({"plugins": sorted(srv.plugins.by_name)}); return
                if path == "/api/schedules/new":
                    try:
                        run_at = data.get("run_at", "")
                        m = re.match(r"in\s+(\d+)\s*([mh])", str(run_at).lower())
                        if m:
                            n, unit = int(m.group(1)), m.group(2)
                            dt = datetime.now() + (timedelta(minutes=n)
                                                    if unit == "m"
                                                    else timedelta(hours=n))
                            run_at = dt.isoformat(timespec="seconds")
                        else:
                            try:
                                dt = datetime.strptime(
                                    run_at.replace("T", " ")[:16],
                                    "%Y-%m-%d %H:%M")
                                run_at = dt.isoformat(timespec="seconds")
                            except Exception:
                                pass
                        s = srv.schedules.add(
                            agent=data.get("agent", "Android Auto-Pilot"),
                            input_=data.get("input", ""),
                            run_at=run_at,
                            repeat=data.get("repeat", "none"))
                        self._json({"ok": True, "id": s["id"]}); return
                    except Exception as e:
                        self._json({"ok": False, "error": str(e)}, 400); return
                if path == "/api/schedules/delete":
                    srv.schedules.remove(data.get("id", ""))
                    self._json({"ok": True}); return
                self.send_response(404); self.end_headers()

        return H

    def serve_forever(self):
        server = ThreadingHTTPServer(("127.0.0.1", self.port),
                                      self.make_handler())
        return server


# ============================================================================
# SECTION 13 — HOME SHORTCUT (Termux:Widget)
# ============================================================================
def install_home_shortcut(script_path: str) -> None:
    """Create ~/.shortcuts/aria.sh for Termux:Widget."""
    os.makedirs(SHORTCUTS_DIR, exist_ok=True)
    sh = os.path.join(SHORTCUTS_DIR, "aria.sh")
    try:
        with open(sh, "w") as f:
            f.write("#!/data/data/com.termux/files/usr/bin/sh\n")
            f.write(f"cd {os.path.dirname(os.path.abspath(script_path))}\n")
            f.write(f"exec python3 {os.path.abspath(script_path)}\n")
        os.chmod(sh, 0o755)
        print(f"[{BRAND}] home shortcut: {sh}", file=sys.stderr)
        print(f"[{BRAND}] To use: install Termux:Widget from F-Droid, "
              f"add widget, pick aria.sh", file=sys.stderr)
    except Exception as e:
        print(f"[{BRAND}] shortcut failed: {e}", file=sys.stderr)


def open_browser(url: str) -> None:
    """Try multiple methods to open the browser."""
    try:
        if _which("termux-open-url"):
            subprocess.Popen(["termux-open-url", url],
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
            return
        if _which("am"):
            subprocess.Popen(["am", "start", "-a",
                              "android.intent.action.VIEW", "-d", url],
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
            return
        webbrowser.open(url)
    except Exception as e:
        print(f"[{BRAND}] could not auto-open browser: {e}", file=sys.stderr)
        print(f"[{BRAND}] open manually: {url}", file=sys.stderr)


# ============================================================================
# SECTION 14 — MAIN
# ============================================================================
def print_pairing_guide() -> None:
    print(f"""
╭──────────────────────────────────────────────────────────╮
│  {BRAND}: no device access — here's how to connect        │
╰──────────────────────────────────────────────────────────╯

  You have TWO options:

  ROOT (if your device is rooted):
    • Nothing to do — ARIA will detect su automatically

  NON-ROOT (Wireless Debugging, Android 11+):
    1. Open Settings → Developer options → Wireless debugging → ON
    2. Tap "Pair device with pairing code"
    3. Note the 6-digit code and the port
    4. In Termux run:
         adb pair localhost:<pair_port>
         (enter the 6-digit code when prompted)
    5. On the Wireless debugging screen, note the debug port
    6. Run:
         adb connect localhost:<debug_port>
    7. Restart ARIA — it will detect the connection

  If you don't have adb installed:
         pkg install android-tools

  You can also pair from ARIA itself:
         python3 aria.py --pair <port> <code>
""", file=sys.stderr)


def headless(device: AndroidDevice, agent: AgentManager,
              confirm: ConfirmationBroker, agent_name: str,
              user_input: str) -> int:
    confirm.auto_yes = True
    done = threading.Event()
    result = {"out": ""}
    def cb(out):
        result["out"] = out
        done.set()
    agent.run_agent(agent_name, user_input, cb)
    if not done.wait(timeout=900):
        print("(timed out waiting for agent)", file=sys.stderr)
    print(result["out"])
    return 0


def selftest() -> int:
    print(f"{VERSION} — selftest")
    print("=" * 60)
    print(f"\n[1] Environment")
    print(f"    termux   = {_is_termux()}")
    print(f"    platform = {platform.system()} {platform.release()}")
    print(f"    python   = {sys.version.split()[0]}")
    print(f"    requests = {REQUESTS_OK}")
    print(f"    Pillow   = {PIL_OK}")
    print(f"    ET       = {ET_OK}")

    print(f"\n[2] Device")
    d = AndroidDevice()
    print(f"    mode   = {d.mode}")
    print(f"    serial = {d.serial}")
    print(f"    info   = {d.info}")
    if d.mode != "none":
        w, h = d.screen_size()
        print(f"    screen = {w}x{h}")

    print(f"\n[3] Tool schemas")
    names = [t["name"] for t in ANDROID_TOOLS]
    assert len(names) == len(set(names)), "duplicate tool names"
    print(f"    {len(names)} unique tools")
    required = ["shell", "tap", "swipe", "type_text", "screenshot",
                 "see_screen", "launch_app", "click_text", "send_sms",
                 "send_whatsapp", "send_email", "device_info",
                 "schedule_add", "write_plugin", "ask_user", "task_complete"]
    for r in required:
        assert r in names, f"missing required tool: {r}"
    print(f"    all {len(required)} required tools present")

    print(f"\n[4] Providers")
    for p in PROVIDERS:
        print(f"    {p:12s} {PROVIDERS[p]['label']} "
              f"(default: {PROVIDERS[p]['default_model']})")

    print(f"\n[5] Sessions")
    ss = SessionStore()
    print(f"    {len(ss.list_all())} session(s), current={ss.current_id[:12]}")

    print(f"\n[6] Schedules round-trip")
    tmp = os.path.join(tempfile.gettempdir(),
                        f"aria_sched_{uuid.uuid4().hex[:6]}.json")
    old = SCHEDULES_FILE
    try:
        globals()["SCHEDULES_FILE"] = tmp
        st = ScheduleStore()
        s = st.add("TestAgent", "echo hi", "2026-01-01 00:00")
        assert s["id"] and len(st.all()) == 1
        st.update(s["id"], enabled=False)
        assert st.get(s["id"])["enabled"] is False
        st.remove(s["id"])
        assert len(st.all()) == 0
        print(f"    add/update/remove ok")
    finally:
        globals()["SCHEDULES_FILE"] = old
        if os.path.exists(tmp):
            os.remove(tmp)

    print(f"\n[7] Plugins")
    pm = PluginManager()
    print(f"    {len(pm.by_name)} plugin(s) loaded")
    for n in pm.by_name:
        print(f"      - {n}")
    if pm.errors:
        print(f"    errors:")
        for e in pm.errors:
            print(f"      ! {e}")

    print(f"\n{BRAND} selftest complete.\n")
    print("To launch:")
    print(f"  python3 {os.path.basename(__file__)}")
    print("UI opens in your browser automatically.\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=f"{BRAND} — {TAGLINE}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(f"""
            examples:
              python3 aria.py                        # start UI
              python3 aria.py --port 8790            # custom port
              python3 aria.py --headless --input "take a screenshot"
              python3 aria.py --pair 37045 123456    # pair ADB
        """))
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--agent", default="Android Auto-Pilot")
    parser.add_argument("--input", default="")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-shortcut", action="store_true")
    parser.add_argument("--pair", nargs=2, metavar=("PORT", "CODE"),
                        help="pair ADB via wireless debugging")
    parser.add_argument("--connect", type=int, metavar="PORT",
                        help="connect ADB after pairing")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    # ---- ADB pairing shortcut ----
    if args.pair:
        d = AndroidDevice()
        port, code = args.pair
        print(f"[{BRAND}] pairing on port {port}...", file=sys.stderr)
        ok, msg = d.pair_wireless(int(port), code)
        print(msg, file=sys.stderr)
        if not ok:
            return 1
        if args.connect:
            print(f"[{BRAND}] connecting on port {args.connect}...",
                  file=sys.stderr)
            ok2, msg2 = d.connect_wireless(args.connect)
            print(msg2, file=sys.stderr)
            return 0 if ok2 else 1
        return 0

    print(f"\n{BRAND} v{VERSION}", file=sys.stderr)
    print(f"{TAGLINE}\n", file=sys.stderr)

    # ---- bootstrap device ----
    device = AndroidDevice()
    print(f"[{BRAND}] device: {device}", file=sys.stderr)
    if device.mode == "none":
        print_pairing_guide()

    # ---- build core ----
    bus = EventBus()
    confirm = ConfirmationBroker(bus)
    plugins = PluginManager()
    agent = AgentManager(device, bus, confirm, plugins)
    confirm.auto_yes = bool(agent.settings.get("auto_confirm", False))
    schedules = ScheduleStore()
    scheduler = Scheduler(schedules, agent, bus)

    if args.headless:
        if not args.input:
            print("--headless requires --input", file=sys.stderr)
            return 1
        return headless(device, agent, confirm, args.agent, args.input)

    # ---- scheduling ----
    scheduler.start()

    # ---- web ----
    web = WebServer(device, agent, bus, confirm, schedules, plugins, args.port)
    server = web.serve_forever()
    url = f"http://127.0.0.1:{args.port}/"
    print(f"[{BRAND}] UI: {url}", file=sys.stderr)
    print(f"[{BRAND}] plugins: {len(plugins.by_name)} loaded", file=sys.stderr)
    print(f"[{BRAND}] scheduler: running", file=sys.stderr)

    # ---- shortcut + browser ----
    if not args.no_shortcut:
        install_home_shortcut(__file__)
    if not args.no_browser:
        open_browser(url)

    print(f"[{BRAND}] press Ctrl+C to stop\n", file=sys.stderr)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"\n[{BRAND}] shutting down...", file=sys.stderr)
        scheduler.stop()
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())