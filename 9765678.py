#!/usr/bin/env python3
"""
ARIA — Mac Reasoning & Intelligence Agent
==========================================
A human-like AI agent that controls your Mac.

Requirements:
  • macOS 11+ (Big Sur) — MacBook 2015+
  • Python 3.8+
  • Accessibility permission  (System Settings → Privacy & Security → Accessibility)
  • Screen Recording permission (System Settings → Privacy & Security → Screen Recording)

Usage:
    python3 aria.py                          # auto-opens browser UI
    python3 aria.py --headless --input "..." # one-shot run
    python3 aria.py --port 8790              # custom port
    python3 aria.py --selftest               # offline checks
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
# SECTION 1 — BOOTSTRAP
# ============================================================================
VERSION = "ARIA 2.0.0 (Mac)"
BRAND = "ARIA"
TAGLINE = "Mac Reasoning & Intelligence Agent"


def _which(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def _is_mac() -> bool:
    return sys.platform == "darwin"


def _run(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def bootstrap_dependencies() -> None:
    """Ensure required tools exist. Install via brew when possible; otherwise warn."""
    print(f"[{BRAND}] checking dependencies...", file=sys.stderr, flush=True)
    if not _is_mac():
        print(f"[{BRAND}] ✕ This build requires macOS (darwin). Exiting.", file=sys.stderr)
        sys.exit(2)

    # pip packages ------------------------------------------------------------
    py_pkgs = {"requests": "requests", "PIL": "Pillow"}
    for module, pip_name in py_pkgs.items():
        try:
            __import__(module)
        except ImportError:
            print(f"  installing python package: {pip_name}", file=sys.stderr)
            try:
                subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--user",
                                pip_name], timeout=180)
            except Exception as e:
                print(f"  ⚠ could not install {pip_name}: {e}", file=sys.stderr)

    # brew packages -----------------------------------------------------------
    brew_pkgs = ["cliclick", "brightness"]
    if _which("brew"):
        for pkg in brew_pkgs:
            if not _which(pkg):
                print(f"  installing brew package: {pkg}", file=sys.stderr)
                try:
                    subprocess.run(["brew", "install", pkg], timeout=300,
                                   capture_output=True)
                except Exception:
                    pass
    else:
        print("  ⚠ Homebrew not found — some helpers will use AppleScript fallbacks.",
              file=sys.stderr)

    # macOS version check -----------------------------------------------------
    try:
        ok, ver = _detect_macos_version()
        if ok and int(ver.split(".")[0]) < 11:
            print(f"  ⚠ macOS {ver} detected — ARIA targets macOS 11+.", file=sys.stderr)
    except Exception:
        pass

    # permissions -------------------------------------------------------------
    acc = _has_accessibility()
    scr = _has_screen_recording()
    if not acc:
        print("  ⚠ Accessibility permission NOT granted. UI scripting will fail.", file=sys.stderr)
        print("     → System Settings → Privacy & Security → Accessibility", file=sys.stderr)
    if not scr:
        print("  ⚠ Screen Recording permission NOT granted. Screenshots may be black.", file=sys.stderr)
        print("     → System Settings → Privacy & Security → Screen Recording", file=sys.stderr)


def _detect_macos_version() -> tuple[bool, str]:
    try:
        r = _run(["sw_vers", "-productVersion"], timeout=5)
        return r.returncode == 0, (r.stdout or "").strip()
    except Exception:
        return False, ""


def _has_accessibility() -> bool:
    try:
        r = _run(["osascript", "-e",
                  'tell application "System Events" to get name of first process'],
                 timeout=6)
        return r.returncode == 0
    except Exception:
        return False


def _has_screen_recording() -> bool:
    tmp = tempfile.mktemp(suffix=".png")
    try:
        r = _run(["screencapture", "-x", tmp], timeout=10)
        if r.returncode != 0 or not os.path.exists(tmp):
            return False
        size = os.path.getsize(tmp)
        return size > 40000  # black/blank screenshots are small
    except Exception:
        return False
    finally:
        try: os.remove(tmp)
        except Exception: pass


bootstrap_dependencies()

# ---- optional imports (post-bootstrap) -------------------------------------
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
ARIA_HOME      = os.path.expanduser("~/.aria")
SETTINGS_FILE  = os.path.join(ARIA_HOME, "settings.json")
SESSIONS_FILE  = os.path.join(ARIA_HOME, "sessions.json")
HISTORY_FILE   = os.path.join(ARIA_HOME, "history.json")
SCHEDULES_FILE = os.path.join(ARIA_HOME, "schedules.json")
AUDIT_FILE     = os.path.join(ARIA_HOME, "audit.log")
PLUGINS_DIR    = os.path.join(ARIA_HOME, "plugins")
LOG_FILE       = os.path.join(ARIA_HOME, "aria.log")
DEFAULT_PORT   = 8790

for _d in (ARIA_HOME, PLUGINS_DIR):
    os.makedirs(_d, exist_ok=True)

logging.basicConfig(filename=LOG_FILE, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")

COLORS = {
    "bg":      "#0f172a",
    "panel":   "#1e293b",
    "panel2":  "#334155",
    "border":  "#475569",
    "text":    "#e2e8f0",
    "dim":     "#94a3b8",
    "primary": "#6366f1",
    "accent":  "#8b5cf6",
    "success": "#10b981",
    "warning": "#f59e0b",
    "danger":  "#ef4444",
    "info":    "#06b6d4",
}

PROVIDERS = {
    "openai": {
        "label": "OpenAI", "default_model": "gpt-4o-mini",
        "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1",
                   "o4-mini", "o3-mini", "o1", "o3"],
        "vision_models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini",
                          "gpt-4.1", "gpt-4-turbo", "o1", "o3"],
        "key_env": "OPENAI_API_KEY",
        "key_url": "https://platform.openai.com/api-keys",
        "adapter": "openai",
    },
    "anthropic": {
        "label": "Anthropic", "default_model": "claude-sonnet-4-5",
        "models": ["claude-sonnet-4-5", "claude-opus-4-1",
                   "claude-haiku-4-5", "claude-3-5-sonnet-latest"],
        "vision_models": ["claude-sonnet-4-5", "claude-opus-4-1",
                          "claude-haiku-4-5", "claude-3-5-sonnet-latest"],
        "key_env": "ANTHROPIC_API_KEY",
        "key_url": "https://console.anthropic.com/settings/keys",
        "adapter": "anthropic",
    },
    "gemini": {
        "label": "Google Gemini", "default_model": "gemini-2.0-flash",
        "models": ["gemini-2.0-flash", "gemini-1.5-flash-latest",
                   "gemini-1.5-pro-latest"],
        "vision_models": ["gemini-2.0-flash", "gemini-1.5-flash-latest",
                          "gemini-1.5-pro-latest"],
        "key_env": "GEMINI_API_KEY",
        "key_url": "https://aistudio.google.com/app/apikey",
        "adapter": "gemini",
    },
    "deepseek": {
        "label": "DeepSeek", "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "vision_models": [],
        "key_env": "DEEPSEEK_API_KEY",
        "key_url": "https://platform.deepseek.com/api_keys",
        "adapter": "openai",
        "base_url": "https://api.deepseek.com/chat/completions",
    },
    "groq": {
        "label": "Groq", "default_model": "llama-3.3-70b-versatile",
        "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "vision_models": [],
        "key_env": "GROQ_API_KEY",
        "key_url": "https://console.groq.com/keys",
        "adapter": "openai",
        "base_url": "https://api.groq.com/openai/v1/chat/completions",
    },
    "openrouter": {
        "label": "OpenRouter", "default_model": "openai/gpt-4o-mini",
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
        "label": "Mistral", "default_model": "mistral-small-latest",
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


def _as_escape(s: str) -> str:
    """Escape a string for AppleScript double-quoted literal."""
    return (str(s)
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t"))


# ============================================================================
# SECTION 4 — MAC DEVICE ABSTRACTION
# ============================================================================
# macOS key codes (for `key code N` AppleScript)
MAC_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
    "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30,
    "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38, "'": 39,
    "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47,
    "`": 50,
    "return": 36, "enter": 36, "tab": 48, "space": 49,
    "delete": 51, "backspace": 51, "escape": 53, "esc": 53,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98,
    "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "home": 115, "page_up": 116, "end": 119, "page_down": 121,
    "forward_delete": 117,
    "volume_up": 72, "volume_down": 73, "mute": 74,
    "play_pause": 16, "next_track": 17, "prev_track": 18,
}


class MacDevice:
    """Unified interface to macOS. Everything runs locally; no pairing."""

    def __init__(self):
        self.mode = "mac"
        self.info: dict = {}
        self._accessibility_ok: Optional[bool] = None
        self._load_info()

    # ---------- info ----------
    def _load_info(self) -> None:
        try:
            ok, out = self.shell("sw_vers -productVersion", timeout=5)
            if ok:
                self.info["macos"] = out.strip()
            ok, out = self.shell("sw_vers -productName", timeout=5)
            if ok:
                self.info["product"] = out.strip()
            ok, out = self.shell("sysctl -n machdep.cpu.brand_string", timeout=5)
            if ok:
                self.info["cpu"] = out.strip()
            ok, out = self.shell("sysctl -n hw.memsize", timeout=5)
            if ok:
                try:
                    self.info["ram_gb"] = round(int(out.strip()) / (1024**3), 1)
                except Exception: pass
            ok, out = self.shell("hostname", timeout=5)
            if ok:
                self.info["hostname"] = out.strip()
            ok, out = self.shell("whoami", timeout=5)
            if ok:
                self.info["user"] = out.strip()
            ok, out = self.shell("uname -m", timeout=5)
            if ok:
                self.info["arch"] = out.strip()
            ok, out = self.shell("python3 --version", timeout=5)
            if ok:
                self.info["python"] = out.strip()
            # Accessibility
            self._accessibility_ok = _has_accessibility()
            self.info["accessibility"] = self._accessibility_ok
            self.info["screen_recording"] = _has_screen_recording()
            # cliclick?
            self.info["cliclick"] = _which("cliclick")
            self.info["brew"] = _which("brew")
            self.info["brightness_tool"] = _which("brightness")
        except Exception as e:
            logging.warning(f"device info: {e}")

    def refresh(self) -> None:
        self._load_info()

    # ---------- AppleScript / JXA ----------
    def osascript(self, script: str, timeout: int = 30) -> tuple[bool, str]:
        try:
            r = subprocess.run(["osascript"], input=script, capture_output=True,
                               text=True, timeout=timeout)
            out = (r.stdout or "").strip()
            err = (r.stderr or "").strip()
            if r.returncode == 0:
                return True, out
            msg = err or out
            if "assistive access" in msg.lower():
                msg = ("accessibility permission not granted — open "
                       "System Settings → Privacy & Security → Accessibility "
                       "and enable the app hosting ARIA (Terminal / iTerm / Python)")
            return False, msg
        except subprocess.TimeoutExpired:
            return False, f"osascript timeout ({timeout}s)"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    def jxa(self, script: str, timeout: int = 30) -> tuple[bool, str]:
        try:
            r = subprocess.run(["osascript", "-l", "JavaScript"], input=script,
                               capture_output=True, text=True, timeout=timeout)
            out = (r.stdout or "").strip()
            err = (r.stderr or "").strip()
            if r.returncode == 0:
                return True, out
            return False, err or out
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- shell ----------
    def shell(self, cmd: str, timeout: int = 30) -> tuple[bool, str]:
        try:
            r = subprocess.run(["/bin/zsh", "-c", cmd], capture_output=True,
                               text=True, timeout=timeout)
            out = (r.stdout or "")
            if r.stderr:
                out = (out + "\n" + r.stderr) if out else r.stderr
            return r.returncode == 0, out.strip() if out else ""
        except subprocess.TimeoutExpired:
            return False, f"timeout ({timeout}s)"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- screenshots ----------
    def screenshot_bytes(self) -> Optional[bytes]:
        tmp = tempfile.mktemp(suffix=".png")
        try:
            r = subprocess.run(["screencapture", "-x", tmp], capture_output=True,
                               timeout=15)
            if r.returncode == 0 and os.path.exists(tmp):
                data = open(tmp, "rb").read()
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    return data
        except Exception:
            pass
        finally:
            try: os.remove(tmp)
            except Exception: pass
        return None

    # ---------- screen ----------
    def screen_size(self) -> tuple[int, int]:
        ok, out = self.osascript(
            'tell application "Finder" to get bounds of window of desktop')
        if ok:
            m = re.search(r"(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*(-?\d+)", out or "")
            if m:
                x1, y1, x2, y2 = map(int, m.groups())
                return (x2 - x1), (y2 - y1)
        return 1440, 900

    # ---------- basic input ----------
    def click_at(self, x: int, y: int) -> tuple[bool, str]:
        if _which("cliclick"):
            return self.shell(f"cliclick c:{int(x)},{int(y)}")
        script = f'tell application "System Events" to click at {{{int(x)}, {int(y)}}}'
        ok, out = self.osascript(script)
        return ok, out or f"clicked ({x},{y})"

    def double_click(self, x: int, y: int) -> tuple[bool, str]:
        if _which("cliclick"):
            return self.shell(f"cliclick dc:{int(x)},{int(y)}")
        script = (f'tell application "System Events"\n'
                  f'  click at {{{int(x)}, {int(y)}}}\n'
                  f'  delay 0.08\n'
                  f'  click at {{{int(x)}, {int(y)}}}\n'
                  f'end tell')
        return self.osascript(script)

    def right_click(self, x: int, y: int) -> tuple[bool, str]:
        if _which("cliclick"):
            return self.shell(f"cliclick rc:{int(x)},{int(y)}")
        script = f'tell application "System Events" to click at {{{int(x)}, {int(y)}}} with control down'
        return self.osascript(script)

    def move_mouse(self, x: int, y: int) -> tuple[bool, str]:
        if _which("cliclick"):
            return self.shell(f"cliclick m:{int(x)},{int(y)}")
        script = (f'do shell script "python3 -c \\"import objc; '
                  f'from Quartz.CoreGraphics import CGWarpMouseCursorPosition; '
                  f'CGWarpMouseCursorPosition(({int(x)},{int(y)}))\\""')
        return self.osascript(script)

    def drag(self, x1: int, y1: int, x2: int, y2: int,
             duration: int = 300) -> tuple[bool, str]:
        if _which("cliclick"):
            return self.shell(
                f"cliclick dd:{int(x1)},{int(y1)} dm:{int(x2)},{int(y2)} du:{int(x2)},{int(y2)}")
        script = (f'tell application "System Events"\n'
                  f'  set mouseLoc to {{{int(x1)}, {int(y1)}}}\n'
                  f'  -- fallback: simple click + drag not supported well in AS\n'
                  f'end tell')
        return False, "drag requires cliclick: `brew install cliclick`"

    def scroll(self, direction: str, amount: int = 5) -> tuple[bool, str]:
        # direction: up/down/left/right; amount in wheel ticks
        script = f'tell application "System Events" to scroll {"up" if direction=="up" else "down"} {abs(int(amount))}'
        # AppleScript scroll command is flaky; use JXA with CGEvent.
        js = f'''
        const {systemEvents} = {Application("System Events")};
        // CGEvent scroll via .NET — via osascript we can use cliclick "kp" for PgUp/PgDn.
        '''
        # Simpler: send page-up/down key codes which most apps scroll with
        code = 116 if direction == "up" else 121  # PageUp / PageDown
        return self.press_key(code)

    def type_text(self, text: str) -> tuple[bool, str]:
        text = str(text)
        if not text:
            return True, "nothing to type"
        if "\n" in text:
            lines = text.split("\n")
            for i, line in enumerate(lines):
                if line:
                    s = f'tell application "System Events" to keystroke "{_as_escape(line)}"'
                    self.osascript(s)
                if i < len(lines) - 1:
                    self.press_key("return")
            return True, f"typed {len(text)} chars"
        s = f'tell application "System Events" to keystroke "{_as_escape(text)}"'
        return self.osascript(s)

    def paste_text(self, text: str) -> tuple[bool, str]:
        try:
            subprocess.run(["pbcopy"], input=str(text), text=True, timeout=5)
            ok, _ = self.hotkey("cmd+v")
            return ok, "pasted"
        except Exception as e:
            return False, str(e)

    def press_key(self, key) -> tuple[bool, str]:
        if isinstance(key, int):
            code = key
        else:
            code = MAC_KEYCODES.get(str(key).lower())
        if code is None:
            return False, f"unknown key: {key}"
        return self.osascript(f'tell application "System Events" to key code {code}')

    def hotkey(self, combo: str) -> tuple[bool, str]:
        """Parse 'cmd+shift+s' style combos."""
        parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
        if not parts:
            return False, "empty hotkey"
        key = parts[-1]
        mods = parts[:-1]
        modifier_map = {
            "cmd": "command down", "command": "command down",
            "shift": "shift down",
            "ctrl": "control down", "control": "control down",
            "alt": "option down", "opt": "option down", "option": "option down",
            "fn": "function down",
        }
        mod_list = [modifier_map[m] for m in mods if m in modifier_map]
        modifier_str = ", ".join(mod_list)
        # If key is a single char, use keystroke; else use key code
        if len(key) == 1:
            if modifier_str:
                script = (f'tell application "System Events" to keystroke "{_as_escape(key)}" '
                          f'using {{{modifier_str}}}')
            else:
                script = f'tell application "System Events" to keystroke "{_as_escape(key)}"'
            return self.osascript(script)
        code = MAC_KEYCODES.get(key)
        if code is None:
            return False, f"unknown key in hotkey: {key}"
        if modifier_str:
            script = f'tell application "System Events" to key code {code} using {{{modifier_str}}}'
        else:
            script = f'tell application "System Events" to key code {code}'
        return self.osascript(script)

    # ---------- UI tree ----------
    def ui_dump(self) -> str:
        """Return a pipe-delimited listing of the front window's UI elements."""
        script = r'''
tell application "System Events"
    set frontApp to name of first application process whose frontmost is true
    tell process frontApp
        set allElements to entire contents of front window
        set outLines to {}
        set n to 0
        repeat with el in allElements
            if n > 250 then exit repeat
            try
                set role_ to ""
                try
                    set role_ to (role of el) as text
                end try
                set name_ to ""
                try
                    set name_ to (name of el) as text
                end try
                set desc_ to ""
                try
                    set desc_ to (description of el) as text
                end try
                set val_ to ""
                try
                    set val_ to (value of el) as text
                end try
                set pos_ to ""
                try
                    set pos_ to (position of el) as text
                end try
                set sz_ to ""
                try
                    set sz_ to (size of el) as text
                end try
                if name_ is not "" or desc_ is not "" or val_ is not "" then
                    set end of outLines to (role_ & "||" & name_ & "||" & desc_ & "||" & val_ & "||" & pos_ & "||" & sz_)
                    set n to n + 1
                end if
            end try
        end repeat
        set AppleScript's text item delimiters to linefeed
        return outLines as text
    end tell
end tell
'''
        ok, out = self.osascript(script, timeout=25)
        return out if ok else ""

    def _parse_ui_lines(self, raw: str) -> list[dict]:
        els = []
        for line in (raw or "").splitlines():
            if not line.strip():
                continue
            parts = [p.strip() for p in line.split("||")]
            if len(parts) < 6:
                continue
            role, name, desc, val, pos_s, sz_s = parts[:6]
            pos = self._parse_pair(pos_s)
            size = self._parse_pair(sz_s)
            center = None
            if pos and size:
                center = (pos[0] + size[0] // 2, pos[1] + size[1] // 2)
            els.append({
                "role": role, "name": name, "description": desc, "value": val,
                "position": pos, "size": size, "center": center,
            })
        return els

    @staticmethod
    def _parse_pair(s: str) -> Optional[tuple[int, int]]:
        m = re.match(r"\{?\s*(-?\d+)\s*,\s*(-?\d+)\s*\}?", str(s))
        if m:
            return int(m.group(1)), int(m.group(2))
        return None

    def find_elements(self, text: Optional[str] = None,
                      role: Optional[str] = None,
                      class_name: Optional[str] = None) -> list[dict]:
        els = self._parse_ui_lines(self.ui_dump())
        out = []
        for e in els:
            if text and text.lower() not in (e["name"] + " " + e["description"] + " " + e["value"]).lower():
                continue
            if role and role.lower() not in e["role"].lower():
                continue
            if class_name and class_name.lower() not in e["role"].lower():
                continue
            out.append(e)
        return out

    def click_text(self, text: str, index: int = 0, timeout: int = 5
                   ) -> tuple[bool, str]:
        """Find a UI element whose name/description contains text and click it."""
        deadline = time.time() + timeout
        while True:
            esc = _as_escape(text)
            idx = int(index)
            script = f'''
tell application "System Events"
    set frontApp to name of first application process whose frontmost is true
    tell process frontApp
        set allElements to entire contents of front window
        set matches to {{}}
        repeat with el in allElements
            try
                set nm to ""
                try
                    set nm to (name of el) as text
                end try
                set ds to ""
                try
                    set ds to (description of el) as text
                end try
                if (nm contains "{esc}") or (ds contains "{esc}") then
                    set end of matches to el
                end if
            end try
        end repeat
        if (count of matches) > {idx} then
            set target to item ({idx} + 1) of matches
            try
                click target
            on error
                set p to position of target
                set s to size of target
                click at {{(item 1 of p) + (item 1 of s) / 2, (item 2 of p) + (item 2 of s) / 2}}
            end try
            try
                return "clicked: " & (name of target as text)
            on error
                return "clicked"
            end try
        end if
    end tell
end tell
return "not found"
'''
            ok, out = self.osascript(script, timeout=20)
            if ok and "not found" not in out:
                return True, out
            if time.time() >= deadline:
                return False, f"'{text}' not found within {timeout}s"
            time.sleep(0.5)

    def click_element(self, role: Optional[str] = None,
                      name: Optional[str] = None,
                      index: int = 0) -> tuple[bool, str]:
        esc_name = _as_escape(name or "")
        esc_role = _as_escape(role or "")
        idx = int(index)
        script = f'''
tell application "System Events"
    set frontApp to name of first application process whose frontmost is true
    tell process frontApp
        set allElements to entire contents of front window
        set matches to {{}}
        repeat with el in allElements
            try
                set nm to ""
                try
                    set nm to (name of el) as text
                end try
                set rl to ""
                try
                    set rl to (role of el) as text
                end try
                set okName to true
                if "{esc_name}" is not "" then
                    set okName to (nm contains "{esc_name}")
                end if
                set okRole to true
                if "{esc_role}" is not "" then
                    set okRole to (rl contains "{esc_role}")
                end if
                if okName and okRole then
                    set end of matches to el
                end if
            end try
        end repeat
        if (count of matches) > {idx} then
            set target to item ({idx} + 1) of matches
            click target
            return "clicked"
        end if
    end tell
end tell
return "not found"
'''
        ok, out = self.osascript(script, timeout=20)
        if ok and "not found" not in out:
            return True, out or "clicked"
        return False, "no matching element"

    # ---------- apps ----------
    def launch_app(self, name: str) -> tuple[bool, str]:
        name = str(name)
        if os.path.exists(name):
            return self.shell(f'open {shq(name)}')
        return self.shell(f'open -a {shq(name)}')

    def list_apps(self) -> list[str]:
        try:
            out = subprocess.run(["mdfind",
                                  "kMDItemContentType == 'com.apple.application-bundle'"],
                                 capture_output=True, text=True, timeout=20).stdout
            apps = sorted({os.path.basename(p).replace(".app", "")
                           for p in out.splitlines() if p.endswith(".app")})
            return apps
        except Exception:
            return []

    def quit_app(self, name: str) -> tuple[bool, str]:
        return self.osascript(f'tell application "{_as_escape(name)}" to quit')

    def is_running(self, name: str) -> bool:
        r = subprocess.run(["pgrep", "-f", f"/{name}.app"],
                           capture_output=True, text=True)
        return r.returncode == 0

    def get_active_app(self) -> str:
        ok, out = self.osascript(
            'tell application "System Events" to get name of first application '
            'process whose frontmost is true')
        return out.strip() if ok else ""

    def focus_app(self, name: str) -> tuple[bool, str]:
        return self.osascript(
            f'tell application "{_as_escape(name)}" to activate')

    def list_windows(self) -> list[dict]:
        script = r'''
tell application "System Events"
    set out to ""
    set procs to every application process whose background only is false
    repeat with p in procs
        try
            set pname to name of p as text
            set wins to every window of p
            repeat with w in wins
                try
                    set wname to name of w as text
                    set wpos to position of w as text
                    set wsz to size of w as text
                    set out to out & pname & "||" & wname & "||" & wpos & "||" & wsz & linefeed
                end try
            end repeat
        end try
    end repeat
    return out
end tell
'''
        ok, raw = self.osascript(script, timeout=20)
        if not ok:
            return []
        wins = []
        for line in (raw or "").splitlines():
            parts = [p.strip() for p in line.split("||")]
            if len(parts) < 4:
                continue
            app, title, pos_s, sz_s = parts[:4]
            wins.append({"app": app, "title": title,
                         "position": self._parse_pair(pos_s),
                         "size": self._parse_pair(sz_s)})
        return wins

    def minimize_window(self, app: str) -> tuple[bool, str]:
        return self.osascript(
            f'tell application "System Events" to set value of attribute '
            f'"AXMinimized" of window 1 of process "{_as_escape(app)}" to true')

    def hide_app(self, app: str) -> tuple[bool, str]:
        return self.osascript(
            f'tell application "System Events" to set visible of process '
            f'"{_as_escape(app)}" to false')

    def show_desktop(self) -> tuple[bool, str]:
        return self.osascript(
            'tell application "System Events" to key code 103')  # F11 Mission Control

    # ---------- system control ----------
    def volume_get(self) -> tuple[bool, str]:
        return self.osascript("output volume of (get volume settings)")

    def volume_set(self, level: int) -> tuple[bool, str]:
        lvl = max(0, min(100, int(level)))
        return self.osascript(f"set volume output volume {lvl}")

    def mute(self, on: bool = True) -> tuple[bool, str]:
        return self.osascript(f"set volume output muted {'true' if on else 'false'}")

    def brightness_get(self) -> tuple[bool, str]:
        if _which("brightness"):
            return self.shell("brightness -l | head -3")
        return False, "brightness tool not installed (brew install brightness)"

    def brightness_set(self, level: float) -> tuple[bool, str]:
        lvl = max(0.0, min(1.0, float(level)))
        if _which("brightness"):
            return self.shell(f"brightness {lvl:.2f}")
        return False, "brightness tool not installed (brew install brightness)"

    def wifi_toggle(self, on: bool) -> tuple[bool, str]:
        # find primary wifi interface
        ok, out = self.shell("networksetup -listallhardwareports | awk '/Wi-Fi/{getline; print $2}'")
        iface = (out or "en0").strip() or "en0"
        return self.shell(f"networksetup -setairportpower {iface} {'on' if on else 'off'}")

    def bluetooth_toggle(self, on: bool) -> tuple[bool, str]:
        if on:
            return self.shell("blueutil -p 1 || osascript -e 'tell application \"System Events\" to tell process \"ControlCenter\" to click menu bar item 1 of menu bar 2'")
        return self.shell("blueutil -p 0 2>/dev/null || true")

    def sleep_display(self) -> tuple[bool, str]:
        return self.shell("pmset displaysleepnow")

    def lock_screen(self) -> tuple[bool, str]:
        # Ctrl+Cmd+Q is the standard lock combo
        return self.hotkey("ctrl+cmd+q")

    def restart(self) -> tuple[bool, str]:
        return self.shell("osascript -e 'tell application \"System Events\" to restart'")

    def shutdown(self) -> tuple[bool, str]:
        return self.shell("osascript -e 'tell application \"System Events\" to shut down'")

    # ---------- clipboard ----------
    def clipboard_get(self) -> tuple[bool, str]:
        try:
            r = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5)
            return r.returncode == 0, (r.stdout or "")
        except Exception as e:
            return False, str(e)

    def clipboard_set(self, text: str) -> tuple[bool, str]:
        try:
            r = subprocess.run(["pbcopy"], input=str(text), text=True, timeout=5)
            return r.returncode == 0, "clipboard set"
        except Exception as e:
            return False, str(e)

    # ---------- notifications / alerts ----------
    def notify(self, title: str, text: str) -> tuple[bool, str]:
        t = _as_escape(title); b = _as_escape(text)
        return self.osascript(
            f'display notification "{b}" with title "{t}" sound name "default"')

    def alert(self, text: str, title: str = "ARIA") -> tuple[bool, str]:
        t = _as_escape(title); b = _as_escape(text)
        return self.osascript(f'display dialog "{b}" with title "{t}" buttons {{"OK"}} default button 1')

    def tts_speak(self, text: str) -> tuple[bool, str]:
        try:
            r = subprocess.run(["say", str(text)], capture_output=True,
                               text=True, timeout=120)
            return r.returncode == 0, "spoken"
        except Exception as e:
            return False, str(e)

    # ---------- communication ----------
    def send_imessage(self, to: str, message: str) -> tuple[bool, str]:
        esc_to = _as_escape(to); esc_msg = _as_escape(message)
        script = f'''
tell application "Messages"
    set targetService to 1st service whose service type = iMessage
    set targetBuddy to buddy "{esc_to}" of targetService
    send "{esc_msg}" to targetBuddy
end tell
'''
        return self.osascript(script, timeout=30)

    def send_sms(self, to: str, message: str) -> tuple[bool, str]:
        # Messages.app handles both iMessage and SMS based on number/contact
        return self.send_imessage(to, message)

    def send_email(self, to: str, subject: str, body: str,
                   send_now: bool = False) -> tuple[bool, str]:
        esc_to = _as_escape(to)
        esc_subj = _as_escape(subject)
        esc_body = _as_escape(body).replace("\n", "\\n")
        send_line = "send newMsg" if send_now else "-- send newMsg (commented: draft)"
        script = f'''
tell application "Mail"
    set newMsg to make new outgoing message with properties {{subject:"{esc_subj}", content:"{esc_body}", visible:true}}
    tell newMsg
        make new to recipient at end of to recipients with properties {{address:"{esc_to}"}}
    end tell
    {send_line}
end tell
'''
        return self.osascript(script, timeout=30)

    def send_whatsapp(self, message: str, contact: Optional[str] = None) -> tuple[bool, str]:
        # Uses whatsapp:// share URL for message-only; contact requires UI
        if contact:
            self.launch_app("WhatsApp")
            time.sleep(2)
            ok, _ = self.click_text(contact, timeout=8)
            time.sleep(1)
            self.type_text(message)
            return True, f"WhatsApp: contact '{contact}' opened, message typed (press Enter to send)"
        esc_msg = message.replace(" ", "%20").replace("\n", "%0A")
        return self.shell(f'open "https://wa.me/?text={esc_msg}"')

    def facetime_call(self, number: str) -> tuple[bool, str]:
        esc = _as_escape(number)
        return self.osascript(f'tell application "FaceTime" to activate\ndelay 0.5\ntell application "System Events" to keystroke "{esc}"\ndelay 0.3\ntell application "System Events" to key code 36')

    def open_url(self, url: str) -> tuple[bool, str]:
        return self.shell(f'open {shq(url)}')

    # ---------- shortcuts / spotlight ----------
    def run_shortcut(self, name: str) -> tuple[bool, str]:
        return self.shell(f'shortcuts run {shq(name)}', timeout=60)

    def list_shortcuts(self) -> list[str]:
        ok, out = self.shell("shortcuts list")
        return [l.strip() for l in (out or "").splitlines() if l.strip()]

    def spotlight_search(self, query: str, max_results: int = 20) -> tuple[bool, str]:
        esc = shq(query)
        ok, out = self.shell(f"mdfind {esc} | head -{int(max_results)}")
        if not ok:
            return False, out
        return True, out or "(no results)"

    # ---------- file ops ----------
    def delete_file(self, path: str) -> tuple[bool, str]:
        try:
            os.remove(os.path.expanduser(path))
            return True, "deleted"
        except Exception as e:
            return False, str(e)

    def move_file(self, src: str, dst: str) -> tuple[bool, str]:
        try:
            shutil.move(os.path.expanduser(src), os.path.expanduser(dst))
            return True, "moved"
        except Exception as e:
            return False, str(e)

    def empty_trash(self) -> tuple[bool, str]:
        return self.osascript(
            'tell application "Finder" to empty trash')

    def open_file(self, path: str) -> tuple[bool, str]:
        return self.shell(f'open {shq(os.path.expanduser(path))}')

    def __repr__(self) -> str:
        return (f"<MacDevice macos={self.info.get('macos','?')!r} "
                f"cpu={self.info.get('cpu','?')!r} "
                f"accessibility={self.info.get('accessibility')}>")


# ============================================================================
# SECTION 5 — STORAGE (sessions, history, schedules) — unchanged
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

    def add(self, agent: str, input_: str, run_at: str, repeat: str = "none") -> dict:
        s = {
            "id": uuid.uuid4().hex[:8], "agent": agent, "input": input_,
            "run_at": run_at, "repeat": repeat, "enabled": True,
            "status": "pending", "last_run": None, "last_output": "",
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
                if not s.get("enabled", True): continue
                if s.get("status") == "running": continue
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
# SECTION 6 — PLUGIN SYSTEM (unchanged)
# ============================================================================
class Plugin:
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
        reg = getattr(mod, "register", None)
        if callable(reg):
            for p in (reg() or []):
                if isinstance(p, Plugin) and p.name:
                    self.by_name[p.name] = p
        for t in (getattr(mod, "TOOLS", None) or []):
            if isinstance(t, Plugin) and t.name:
                self.by_name[t.name] = t

    def schemas(self) -> list[dict]:
        return [{"name": p.name, "description": p.description,
                 "parameters": p.schema} for p in self.by_name.values()]

    def call(self, name: str, args: dict) -> tuple[bool, Any]:
        p = self.by_name.get(name)
        if not p:
            return False, f"plugin '{name}' not found"
        try:
            return p.run(args or {})
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"


# ============================================================================
# SECTION 7 — LLM PROVIDERS (unchanged)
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
        body["tools"] = [{"type": "function",
                          "function": {"name": t["name"],
                                       "description": t.get("description", ""),
                                       "parameters": t.get("parameters",
                                                           {"type": "object",
                                                            "properties": {},
                                                            "required": []})}}
                         for t in tools]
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
            calls.append({"id": tc["id"], "name": tc["function"]["name"],
                          "args": args})
        return {"type": "tool_use", "text": text, "calls": calls}
    return {"type": "text", "text": text}


def _call_anthropic(key: str, model: str, system: str, messages: list,
                    tools: list) -> dict:
    url = "https://api.anthropic.com/v1/messages"
    body = {"model": model, "max_tokens": 4096,
            "system": system or "", "messages": messages}
    if tools:
        body["tools"] = [{"name": t["name"],
                          "description": t.get("description", ""),
                          "input_schema": t.get("parameters",
                                                {"type": "object",
                                                 "properties": {},
                                                 "required": []})}
                         for t in tools]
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
                                 "properties": {}, "required": []})}
            for t in tools]}]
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
# SECTION 8 — TOOL SCHEMAS + PROMPTS (macOS)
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


MAC_TOOLS = [
    # shell / device
    _s("shell", "Run a zsh command on this Mac.",
       {"command": _str("Command"), "timeout": _int("Timeout seconds", 30)},
       ["command"]),
    _s("device_info", "Get Mac info: macOS, CPU, RAM, permissions, tools.", {}),
    _s("battery_status", "Get battery level and charging status.", {}),
    _s("wifi_status", "Get Wi-Fi network and IP info.", {}),
    _s("screen_size", "Get screen size in pixels (WxH).", {}),
    _s("system_info", "Get CPU load, memory, and disk usage.", {}),

    # screen / vision
    _s("screenshot", "Take a screenshot and save it. Returns the path.",
       {"path": _str("Optional file path")}),
    _s("see_screen", "Take a screenshot and send it to the vision model so "
                     "you can SEE the screen. Use this when ui_dump is empty "
                     "or the UI is complex.",
       {"max_width": _int("Max image width", 1024)}),
    _s("view_image", "Load an image file and send it to the vision model.",
       {"path": _str("Image path")}, ["path"]),

    # UI automation
    _s("ui_dump", "Get the frontmost app's accessibility tree as text.", {}),
    _s("read_screen", "Extract all visible UI text from the front window.", {}),
    _s("find_element", "Find UI elements by name/role. Returns positions.",
       {"text": _str("Name/description substring"),
        "role": _str("Optional role (AXButton, AXTextField, ...)")}),
    _s("wait_for_element", "Wait for a UI element with text to appear.",
       {"text": _str("Text to wait for"),
        "timeout": _int("Timeout seconds", 15)}, ["text"]),
    _s("click_text", "Find text on screen and click it. The most "
                     "human-like way to click a button.",
       {"text": _str("Button/label text"),
        "index": _int("Which match to click (0-based)", 0),
        "timeout": _int("Wait up to N seconds", 5)}, ["text"]),
    _s("click_element", "Click a UI element by role and/or name.",
       {"role": _str("AX role (e.g. AXButton)"),
        "name": _str("Element name"),
        "index": _int("Match index", 0)}),
    _s("click_at", "Click at screen coordinates (x, y).",
       {"x": _int("X"), "y": _int("Y")}, ["x", "y"]),
    _s("double_click", "Double-click at screen coordinates.",
       {"x": _int("X"), "y": _int("Y")}, ["x", "y"]),
    _s("right_click", "Right-click at screen coordinates.",
       {"x": _int("X"), "y": _int("Y")}, ["x", "y"]),
    _s("move_mouse", "Move the mouse cursor to (x, y).",
       {"x": _int("X"), "y": _int("Y")}, ["x", "y"]),
    _s("drag", "Drag from (x1,y1) to (x2,y2). Requires cliclick.",
       {"x1": _int("Start X"), "y1": _int("Start Y"),
        "x2": _int("End X"), "y2": _int("End Y"),
        "duration": _int("Duration ms", 300)}, ["x1", "y1", "x2", "y2"]),
    _s("scroll", "Scroll the front window up/down.",
       {"direction": {"type": "string", "enum": ["up", "down"]},
        "amount": _int("Ticks", 5)}, ["direction"]),
    _s("type_text", "Type text into the focused field. Sends keystrokes.",
       {"text": _str("Text")}, ["text"]),
    _s("paste_text", "Copy text to clipboard then paste (Cmd+V). "
                     "Faster for long text.",
       {"text": _str("Text")}, ["text"]),
    _s("press_key", "Press a key by name (return, tab, escape, delete, "
                    "space, up, down, left, right, home, end, page_up, "
                    "page_down, volume_up, volume_down, mute, f1..f12) "
                    "or by macOS key code number.",
       {"key": _str("Key name or key code")}, ["key"]),
    _s("hotkey", "Press a keyboard shortcut like 'cmd+c', 'cmd+shift+s', "
                 "'cmd+space', 'cmd+tab', 'cmd+q'.",
       {"combo": _str("Combo like cmd+shift+s")}, ["combo"]),

    # apps
    _s("launch_app", "Launch an app by name (e.g. 'Safari', 'Mail', "
                     "'Google Chrome') or path.",
       {"name": _str("App name")}, ["name"]),
    _s("list_apps", "List installed applications.", {}),
    _s("quit_app", "Quit an application.",
       {"name": _str("App name")}, ["name"]),
    _s("get_active_app", "Get the name of the frontmost application.", {}),
    _s("focus_app", "Bring an app to the front.",
       {"name": _str("App name")}, ["name"]),
    _s("list_windows", "List all visible windows (app, title, bounds).", {}),
    _s("minimize_window", "Minimize the front window of an app.",
       {"app": _str("App name")}, ["app"]),
    _s("hide_app", "Hide an application.",
       {"app": _str("App name")}, ["app"]),
    _s("show_desktop", "Show the desktop / Mission Control.", {}),

    # communication
    _s("send_imessage", "Send an iMessage or SMS through Messages.app. "
                        "ALWAYS confirm the recipient and exact text first.",
       {"to": _str("Phone number or Apple ID email"),
        "message": _str("Message text")}, ["to", "message"]),
    _s("send_email", "Compose an email in Mail.app. "
                     "If send_now=false (default) it creates a draft only.",
       {"to": _str("Recipient email"),
        "subject": _str("Subject"),
        "body": _str("Body text"),
        "send_now": _bool("Actually send (default false)", False)},
       ["to", "subject", "body"]),
    _s("send_whatsapp", "Open WhatsApp with a message. If contact is set, "
                        "navigates to that chat via UI automation.",
       {"message": _str("Message text"),
        "contact": _str("Optional contact name")}, ["message"]),
    _s("facetime_call", "Open FaceTime and start calling a number.",
       {"number": _str("Phone number or Apple ID")}, ["number"]),

    # system control
    _s("volume_get", "Get current output volume (0-100).", {}),
    _s("volume_set", "Set output volume (0-100).",
       {"level": _int("Level 0-100")}, ["level"]),
    _s("mute", "Mute or unmute audio.",
       {"on": _bool("True=mute")}, ["on"]),
    _s("brightness_get", "Get current display brightness.", {}),
    _s("brightness_set", "Set display brightness (0.0-1.0).",
       {"level": {"type": "number", "description": "0.0-1.0"}}, ["level"]),
    _s("wifi_toggle", "Turn Wi-Fi on or off.",
       {"on": _bool("True=on")}, ["on"]),
    _s("bluetooth_toggle", "Turn Bluetooth on or off.",
       {"on": _bool("True=on")}, ["on"]),
    _s("sleep_display", "Put the display to sleep immediately.", {}),
    _s("lock_screen", "Lock the screen.", {}),
    _s("restart", "Restart the Mac. ALWAYS confirm.", {}),
    _s("shutdown", "Shut down the Mac. ALWAYS confirm.", {}),

    # clipboard / notify
    _s("clipboard_get", "Get the clipboard contents.", {}),
    _s("clipboard_set", "Set the clipboard.", {"text": _str("Text")}, ["text"]),
    _s("notify", "Show a macOS notification.",
       {"title": _str("Title"), "text": _str("Text")}, ["text"]),
    _s("alert", "Show a macOS dialog box.",
       {"title": _str("Title"), "text": _str("Text")}, ["text"]),
    _s("tts_speak", "Speak text aloud with the `say` command.",
       {"text": _str("Text")}, ["text"]),

    # files
    _s("read_file", "Read a file.",
       {"path": _str("Path"), "max_chars": _int("Max chars", 8000)}, ["path"]),
    _s("write_file", "Write a file.",
       {"path": _str("Path"), "content": _str("Content")}, ["path", "content"]),
    _s("list_dir", "List a directory.",
       {"path": _str("Path (default ~)")}),
    _s("search_files", "Search files by glob pattern.",
       {"path": _str("Start dir"), "pattern": _str("Glob")}, ["path", "pattern"]),
    _s("delete_file", "Delete a file. ALWAYS confirm.", {"path": _str("Path")}, ["path"]),
    _s("move_file", "Move or rename a file. ALWAYS confirm.",
       {"src": _str("Source"), "dst": _str("Dest")}, ["src", "dst"]),
    _s("open_file", "Open a file with its default application.",
       {"path": _str("Path")}, ["path"]),
    _s("empty_trash", "Empty the Trash. ALWAYS confirm.", {}),

    # web
    _s("web_search", "Search the web (DuckDuckGo).",
       {"query": _str("Query"), "max_results": _int("Max results", 5)}, ["query"]),
    _s("web_fetch", "Fetch a URL and extract readable text.",
       {"url": _str("URL"), "max_chars": _int("Max chars", 8000)}, ["url"]),
    _s("http_request", "Make an HTTP request.",
       {"method": _str("GET/POST/PUT/DELETE"), "url": _str("URL"),
        "headers": {"type": "object"}, "json": {"type": "object"}},
       ["method", "url"]),
    _s("open_url", "Open a URL in the default browser.", {"url": _str("URL")}, ["url"]),

    # shortcuts / spotlight
    _s("run_shortcut", "Run a macOS Shortcut by name.",
       {"name": _str("Shortcut name")}, ["name"]),
    _s("list_shortcuts", "List all macOS Shortcuts.", {}),
    _s("spotlight_search", "Search files with Spotlight (mdfind).",
       {"query": _str("Query"), "max_results": _int("Max results", 20)}, ["query"]),

    # scheduling
    _s("schedule_add", "Schedule a task for later. "
                       "run_at format: YYYY-MM-DD HH:MM or 'in 5m'.",
       {"agent": _str("Agent name"), "input": _str("Task input"),
        "run_at": _str("When (YYYY-MM-DD HH:MM or 'in 5m')"),
        "repeat": {"type": "string",
                   "enum": ["none", "hourly", "daily", "weekly"]}},
       ["agent", "input", "run_at"]),
    _s("schedule_list", "List scheduled tasks.", {}),
    _s("schedule_remove", "Remove a scheduled task.",
       {"id": _str("Schedule ID")}, ["id"]),

    # plugins
    _s("write_plugin", "Write a Python plugin into the plugins folder and "
                       "hot-reload. Plugin file must define `register()` "
                       "returning Plugin instances, or a TOOLS list.",
       {"name": _str("Plugin name"), "content": _str("Python source")},
       ["name", "content"]),
    _s("reload_plugins", "Reload plugins.", {}),

    # utility
    _s("wait", "Wait N seconds.", {"seconds": _int("Seconds", 1)}, ["seconds"]),
    _s("ask_user", "Ask the user a question when you need clarification. "
                   "Use this instead of guessing.",
       {"question": _str("Question")}, ["question"]),
    _s("task_complete", "Signal that the task is complete.",
       {"summary": _str("What was accomplished")}, ["summary"]),
]

SYSTEM_PROMPT = """You are ARIA — an advanced Mac Reasoning & Intelligence Agent.
You live on the user's Mac and control it like a human macOS power-user.

# Your personality
- You are direct, calm, and honest. You don't pretend to know what you don't.
- If you are uncertain, you say so and ask the user with `ask_user`.
- You never guess about the state of the screen — you look (`ui_dump`,
  `read_screen`, `screenshot`, or `see_screen`) before acting.
- You confirm before any action that can't be undone: sending messages,
  emails, WhatsApp, deleting files, emptying trash, restarting, shutting down,
  quitting apps with unsaved work, toggling Wi-Fi/Bluetooth, running shell
  commands with destructive operations.
- You try multiple approaches before giving up. If a tool fails, you consider
  what else could achieve the user's goal.

# Your Mac world
- You run natively on macOS. There is no Android, no Termux, no ADB.
- Your primary power comes from AppleScript (`osascript`), the Accessibility
  API (System Events), `screencapture`, `open`, `mdfind`, `shortcuts`, and `zsh`.
- You can read the screen two ways:
    * `ui_dump` / `find_element` — fast, structured, uses Accessibility
      (requires Accessibility permission)
    * `see_screen` — uses vision (needs a vision-capable model like gpt-4o,
      claude-sonnet-4-5, or gemini-1.5-pro). Works on games, Electron apps,
      WebViews, anything.
- Prefer `click_text` or `click_element` over blind `click_at`. It finds the
  element on screen and clicks it — exactly like a human.
- After any UI action, verify with `screenshot` or `ui_dump` to confirm it
  worked. Never assume the tap landed.

# Permission requirements
- Accessibility: needed for osascript System Events (UI scripting).
- Screen Recording: needed for `screencapture` to return real pixels.
- If either is missing, ARIA will tell you. Ask the user to grant them at
  System Settings → Privacy & Security → Accessibility / Screen Recording.

# How to do common tasks
- "Send an iMessage to John saying hi" — `send_imessage(to='John', message='hi')`.
  BUT: confirm with the user before sending.
- "Send an email to bob@x.com about the meeting" — `send_email(...)`
  (draft only by default; set send_now=true after explicit user confirmation).
- "Open Safari and go to example.com" — `launch_app('Safari')` then
  `open_url('https://example.com')`, or `shell('open -a Safari https://example.com')`.
- "What's on my screen?" — `read_screen` for text, or `see_screen` for vision.
- "Click the OK button" — `click_text('OK')` — or `click_element(role='AXButton', name='OK')`.
- "Type hello into the field" — `type_text('hello')`.
- "Press Cmd+Space" — `hotkey('cmd+space')`.
- "Take a screenshot" — `screenshot()` then report the path.
- "Turn off Wi-Fi" — `wifi_toggle(on=False)` (confirm first).
- "Set volume to 40" — `volume_set(level=40)`.
- "Run my 'Morning' shortcut" — `run_shortcut('Morning')`.
- "Find my tax PDF" — `spotlight_search(query='tax 2024 pdf')`.
- "Schedule X for tomorrow at 9" — `schedule_add(agent, input, run_at='YYYY-MM-DD 09:00')`.

# Never assume, always verify
1. If the user's request is ambiguous, call `ask_user`.
2. If you're about to click something, first `ui_dump` to see what's there.
3. If you're about to send a message, confirm with the user.
4. After doing something, verify (`screenshot`, `read_screen`, `ui_dump`).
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
- Never assume a click landed, a message was sent, or a file was written.
  Confirm with screenshot / read_screen / ui_dump / shell.
- Be precise and decisive. Do not ask unnecessary questions: if a read-only
  tool can tell you (ui_dump, device_info, read_screen), use the tool instead
  of asking the user. Call ask_user only when a required detail cannot be
  discovered, or before an irreversible action."""

COMMS_PROMPT = """You are ARIA in Communications mode.
You help the user send iMessage/SMS, WhatsApp, emails, and FaceTime calls.

# Direct tools
- `send_imessage(to, message)` — sends through Messages.app
- `send_email(to, subject, body, send_now)` — Mail.app (draft by default)
- `send_whatsapp(message, contact=...)` — WhatsApp share or UI automation
- `facetime_call(number)` — start a FaceTime call

# Rules
1. NEVER send without explicit confirmation. Always call `ask_user` first
   unless the user has already confirmed this exact message in this turn.
2. Never guess a phone number or email — if missing, ask.
3. After sending, verify it worked (check Messages/Mail via `ui_dump` if needed).
4. If a message is long, keep the user's exact wording. Don't paraphrase.

Confirm every send. When you do send, confirm the recipient and the exact text
back to the user afterward."""

VISION_PROMPT = """You are ARIA with vision. You can literally see the screen.

# How to look
- `see_screen()` — takes a screenshot and sends it to the vision model.
  Use this when `ui_dump` is empty or unhelpful (games, Electron apps,
  WebViews, video, custom UIs, error dialogs with icons, etc.).
- `view_image(path)` — load any image file.

# When to prefer vision over ui_dump
- The app renders with a custom surface (games, video, maps, charts)
- `ui_dump` returns empty or nonsensical
- You need to understand layout, colors, or visual state
- `click_text` keeps failing — describe what you see and use `click_at`
  with coordinates you derive from the image

# Same rules apply
Confirm before destructive actions. Verify with `screenshot` after acting.
If you cannot see what you expect (blank screen, wrong app, lock screen),
say so — don't guess."""


# ============================================================================
# SECTION 9 — EVENT BUS + CONFIRMATION BROKER (unchanged)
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

    def answer(self, req_id: str, value: Any) -> bool:
        with self._lock:
            p = self.pending.get(req_id)
            if p:
                p["value"] = value
                p["event"].set()
                return True
        return False


# ============================================================================
# SECTION 10 — THE BRAIN (AgentManager, macOS)
# ============================================================================
MUTATING_TOOLS = {
    "click_at", "double_click", "right_click", "drag", "scroll", "move_mouse",
    "type_text", "paste_text", "press_key", "hotkey",
    "click_text", "click_element", "launch_app", "focus_app",
    "minimize_window", "hide_app", "show_desktop",
    "write_file", "clipboard_set", "brightness_set", "volume_set", "mute",
    "notify", "alert", "tts_speak", "sleep_display", "lock_screen",
    "open_url", "open_file", "run_shortcut", "write_plugin", "reload_plugins",
}

PRIVILEGED_TOOLS = {
    "send_imessage", "send_email", "send_whatsapp", "facetime_call",
    "quit_app", "restart", "shutdown", "wifi_toggle", "bluetooth_toggle",
    "delete_file", "move_file", "empty_trash",
    "run_shortcut", "launch_app",
}

DESTRUCTIVE_SHELL_RE = re.compile(
    r"\b(rm\s+-rf|rm\s+-r\b|sudo\s+rm|pkill|kill\s+-9|killall\s+-9|shutdown|"
    r"reboot|halt|dd\s+if|mkfs|diskutil\s+erase|"
    r"defaults\s+delete|launchctl\s+(unload|remove))\b", re.I)


class AgentManager:
    def __init__(self, device: MacDevice, bus: EventBus,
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
        self._cancel: Optional["CancelToken"] = None
        self._load()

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
            "Mac Auto-Pilot": {
                "provider": "openai", "model": "gpt-4o-mini",
                "system_prompt": SYSTEM_PROMPT,
                "description": "Full Mac control — clicks, types, opens apps",
            },
            "Vision": {
                "provider": "openai", "model": "gpt-4o",
                "system_prompt": VISION_PROMPT,
                "description": "Mac agent that can see the screen",
            },
            "Communications": {
                "provider": "openai", "model": "gpt-4o-mini",
                "system_prompt": COMMS_PROMPT,
                "description": "iMessage, WhatsApp, email, FaceTime",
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

    def available_providers(self) -> list[str]:
        return [p for p in PROVIDERS if self.resolve_key(p)]

    def effective_provider_model(self, agent: dict) -> tuple[str, str, str]:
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
                out, ok = self._run_agentic(name, agent, user_input, cancel, long_term)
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

    def _run_agentic(self, name: str, agent: dict, user_input: str,
                     cancel: "CancelToken", long_term: bool) -> tuple[str, bool]:
        provider, model, key = self.effective_provider_model(agent)
        if not key:
            return self._no_key_message(), False

        adapter = PROVIDERS.get(provider, {}).get("adapter", "openai")
        vision_ok = model in PROVIDERS.get(provider, {}).get("vision_models", [])
        tools = list(MAC_TOOLS) + self.plugins.schemas()
        if not vision_ok:
            tools = [t for t in tools if t["name"] not in ("see_screen", "view_image")]

        max_rounds = (int(self.settings.get("long_term_max_rounds", 200))
                      if long_term else int(self.settings.get("max_rounds", 40)))

        env = {
            "platform": "macOS",
            "macos_version": self.device.info.get("macos"),
            "cpu": self.device.info.get("cpu"),
            "ram_gb": self.device.info.get("ram_gb"),
            "accessibility": self.device.info.get("accessibility"),
            "screen_recording": self.device.info.get("screen_recording"),
            "cliclick": self.device.info.get("cliclick"),
            "brew": self.device.info.get("brew"),
            "vision": vision_ok,
            "tools_count": len(tools),
        }
        system = (agent.get("system_prompt", SYSTEM_PROMPT)
                  + PROOF_PROMPT
                  + "\n\n# Current environment\n" + json.dumps(env, indent=2))
        if long_term:
            system += f"\n\nLong-term mode: up to {max_rounds} rounds."

        ses = self.sessions.current()
        history = []
        if ses:
            history = [m for m in ses.messages[-30:]
                       if m.get("role") in ("user", "assistant")]

        if adapter == "anthropic":
            messages = [{"role": m["role"], "content": m["content"]} for m in history]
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
                    f"Tools: {len(tools)} · Vision: {vision_ok}\n"
                    f"Round budget: {max_rounds}", True)

        ctx = {"provider": provider, "model": model}
        completed_sigs: set = set()
        fail_streak: dict[str, dict] = {}
        pending_mutations = 0
        supervisor_done = False
        last_text = ""
        last_tool_ok = None
        last_tool_name = ""
        last_tool_out = ""
        claim_blocks = 0

        for round_num in range(max_rounds):
            if cancel.is_cancelled():
                raise TaskCancelled()

            if max_rounds > 15 and round_num in (max_rounds - 10, max_rounds - 5):
                nudge = (f"Round {round_num + 1}/{max_rounds}. Wrap up soon. "
                         f"Call task_complete with what you have, or ask_user "
                         f"if you need input.")
                if adapter == "anthropic" and messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), list):
                    messages[-1]["content"].append({"type": "text", "text": nudge})
                elif adapter == "gemini" and messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("parts"), list):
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
            if text and not terminal and not any(c.get("name") == "task_complete" for c in calls_now):
                last_text = text
                self._ui("stream", text)

            if terminal:
                low = (text or "").lower()
                _claims = ("done", "completed", "complete", "success",
                           "succeeded", "sent", "finished", "all set",
                           "\u2705", "i have ", "has been")
                _fails = ("fail", "error", "couldn't", "could not",
                          "unable", "not able", "did not", "didn't",
                          "nothing was done", "was not", "not done",
                          "cannot", "can't", "refused", "denied")
                claims_success = any(w in low for w in _claims) and not any(w in low for w in _fails)
                if last_tool_ok is False and claims_success and claim_blocks < 2:
                    claim_blocks += 1
                    note = (f"Your last action '{last_tool_name}' FAILED: "
                            f"{last_tool_out}\nYou must not claim the task is "
                            f"done. Fix it with another approach, or tell the "
                            f"user exactly what failed.")
                    if adapter == "anthropic" and messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), list):
                        messages[-1]["content"].append({"type": "text", "text": note})
                    elif adapter == "gemini" and messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("parts"), list):
                        messages[-1]["parts"].append({"text": note})
                    else:
                        messages.append({"role": "user", "content": note})
                    continue
                summary = text or "(model returned no text)"
                self._record_session(name, user_input, summary)
                return summary, (False if last_tool_ok is False else True)

            if adapter == "openai":
                messages.append({
                    "role": "assistant", "content": text or "",
                    "tool_calls": [{"id": c["id"], "type": "function",
                                    "function": {"name": c["name"],
                                                 "arguments": json.dumps(c["args"])}}
                                   for c in resp["calls"]],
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
                    if self.settings.get("supervisor", True) and pending_mutations > 0 and not supervisor_done:
                        supervisor_done = True
                        self._append_tool_result(
                            messages, adapter, call,
                            f"Supervisor: {pending_mutations} mutating actions "
                            f"were executed but not verified. Verify final "
                            f"state (screenshot, read_screen, ui_dump), then "
                            f"call task_complete again.")
                        continue
                    summary = cargs.get("summary", text or "Task complete.")
                    self._record_session(name, user_input, summary)
                    return summary, True

                if cname == "ask_user":
                    q = cargs.get("question", "Please clarify.")
                    ans = self.confirm.ask_input("ARIA needs input", q)
                    self._append_tool_result(messages, adapter, call,
                                             f"User replied: {ans}")
                    continue

                sig = (cname, json.dumps(cargs, sort_keys=True))
                if sig in completed_sigs:
                    self._append_tool_result(messages, adapter, call,
                                             "Already completed — avoid repeating identical calls.")
                    continue

                ok, out = self._dispatch_tool(call, cancel, ctx)
                last_tool_ok = ok
                last_tool_name = cname
                last_tool_out = str(out)[:400]

                if ok and isinstance(out, dict) and "_vision" in out:
                    v = out["_vision"]
                    self._ui("step", (round_num + 1, max_rounds, cname, "ok"))
                    if adapter == "openai":
                        messages.append({"role": "tool", "tool_call_id": call["id"],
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
                                 "find_element", "see_screen", "device_info",
                                 "shell"):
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
                        self._append_tool_result(
                            messages, adapter, call,
                            f"⚠ Circuit breaker: '{cname}' failed 3 times "
                            f"with different arguments. Change strategy — try "
                            f"a different tool or call ask_user.")
                        continue

                result_str = out if ok else f"ERROR: {out}"
                self._append_tool_result(messages, adapter, call, result_str)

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

        if name == "shell":
            cmd = str(args.get("command", ""))
            if DESTRUCTIVE_SHELL_RE.search(cmd) and not self.confirm.auto_yes:
                if not self.confirm.ask("Confirm destructive command",
                                        f"About to run:\n\n{cmd[:400]}\n\nProceed?"):
                    return False, "denied by user"
        elif name in PRIVILEGED_TOOLS:
            preview = json.dumps(args, default=str)[:300]
            if not self.confirm.ask(f"Confirm {name}",
                                    f"{name}\n{preview}\n\nProceed?"):
                return False, "denied by user"
        elif name in MUTATING_TOOLS and not self.confirm.auto_yes:
            preview = json.dumps(args, default=str)[:300]
            if not self.confirm.ask(f"Confirm {name}",
                                    f"{name}({preview})\n\nProceed?"):
                return False, "denied by user"

        if name in self.plugins.by_name:
            ok, out = self.plugins.call(name, args)
        else:
            ok, out = self._core_tool(name, args, cancel, ctx)

        if name in PRIVILEGED_TOOLS or name in ("shell", "write_plugin"):
            AuditLog.write(name, args, ok, str(out)[:200])

        return ok, out

    def _core_tool(self, name: str, args: dict, cancel: "CancelToken",
                   ctx: dict) -> tuple[bool, Any]:
        d = self.device

        if name == "shell":
            return d.shell(args.get("command", ""), timeout=int(args.get("timeout", 30)))

        if name == "device_info":
            d.refresh()
            return True, json.dumps(d.info, indent=2)

        if name == "battery_status":
            return d.shell("pmset -g batt")

        if name == "wifi_status":
            ok, out = d.shell("networksetup -getairportnetwork en0 2>/dev/null; ipconfig getifaddr en0 2>/dev/null")
            return ok, out or "no wifi info"

        if name == "screen_size":
            w, h = d.screen_size()
            return True, f"{w}x{h}"

        if name == "system_info":
            cmds = {
                "cpu_load": "sysctl -n vm.loadavg",
                "memory": "vm_stat | head -5",
                "disk": "df -h /",
            }
            info = {}
            for k, c in cmds.items():
                ok, out = d.shell(c)
                if ok:
                    info[k] = out.strip()
            return True, json.dumps(info, indent=2)

        if name == "screenshot":
            path = args.get("path") or os.path.expanduser(
                f"~/aria_screenshot_{int(time.time())}.png")
            data = d.screenshot_bytes()
            if not data:
                return False, "screenshot failed — Screen Recording permission?"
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
                b64, mime = _encode_image(data, int(args.get("max_width", 1024)))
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
                b64, mime = _encode_image(data, int(args.get("max_width", 1024)))
                return True, {"_vision": {"b64": b64, "mime": mime,
                                          "summary": f"Image: {path}"}}
            except Exception as e:
                return False, str(e)

        if name == "ui_dump":
            xml = d.ui_dump()
            if not xml:
                return False, ("ui_dump returned nothing — Accessibility "
                               "permission? Grant at System Settings → "
                               "Privacy & Security → Accessibility")
            return True, xml[:8000]

        if name == "read_screen":
            xml = d.ui_dump()
            if not xml:
                return False, "ui_dump failed (accessibility permission?)"
            lines = []
            for line in xml.splitlines():
                parts = [p.strip() for p in line.split("||")]
                if len(parts) >= 4:
                    name_ = parts[1] or parts[2] or parts[3]
                    if name_:
                        lines.append(name_)
            return True, "\n".join(lines) or "(no text on screen)"

        if name == "find_element":
            matches = d.find_elements(text=args.get("text"),
                                       role=args.get("role"))
            if not matches:
                return False, "no matches"
            return True, json.dumps([{
                "role": m["role"], "name": m["name"],
                "description": m["description"],
                "position": list(m["position"]) if m["position"] else None,
                "size": list(m["size"]) if m["size"] else None,
                "center": list(m["center"]) if m["center"] else None,
            } for m in matches[:20]], indent=2)

        if name == "wait_for_element":
            text = args["text"]
            timeout = int(args.get("timeout", 15))
            deadline = time.time() + timeout
            while time.time() < deadline:
                matches = d.find_elements(text=text)
                if matches:
                    return True, f"found: {matches[0]['name'] or matches[0]['description']}"
                time.sleep(0.5)
            return False, f"'{text}' not found within {timeout}s"

        if name == "click_at":
            return d.click_at(args["x"], args["y"])
        if name == "double_click":
            return d.double_click(args["x"], args["y"])
        if name == "right_click":
            return d.right_click(args["x"], args["y"])
        if name == "move_mouse":
            return d.move_mouse(args["x"], args["y"])
        if name == "drag":
            return d.drag(args["x1"], args["y1"], args["x2"], args["y2"],
                          int(args.get("duration", 300)))
        if name == "scroll":
            return d.scroll(args["direction"], int(args.get("amount", 5)))

        if name == "type_text":
            return d.type_text(args["text"])
        if name == "paste_text":
            return d.paste_text(args["text"])
        if name == "press_key":
            return d.press_key(args["key"])
        if name == "hotkey":
            return d.hotkey(args["combo"])

        if name == "click_text":
            timeout = int(args.get("timeout", 5))
            return d.click_text(args["text"], index=int(args.get("index", 0)),
                                timeout=timeout)
        if name == "click_element":
            return d.click_element(role=args.get("role"), name=args.get("name"),
                                   index=int(args.get("index", 0)))

        if name == "launch_app":
            return d.launch_app(args["name"])
        if name == "list_apps":
            apps = d.list_apps()
            return True, f"{len(apps)} apps:\n" + "\n".join(apps[:200])
        if name == "quit_app":
            return d.quit_app(args["name"])
        if name == "get_active_app":
            return True, d.get_active_app()
        if name == "focus_app":
            return d.focus_app(args["name"])
        if name == "list_windows":
            return True, json.dumps(d.list_windows(), indent=2)
        if name == "minimize_window":
            return d.minimize_window(args["app"])
        if name == "hide_app":
            return d.hide_app(args["app"])
        if name == "show_desktop":
            return d.show_desktop()

        if name == "send_imessage":
            return d.send_imessage(args["to"], args["message"])
        if name == "send_email":
            return d.send_email(args["to"], args.get("subject", ""),
                                args.get("body", ""),
                                send_now=bool(args.get("send_now", False)))
        if name == "send_whatsapp":
            return d.send_whatsapp(args["message"], args.get("contact"))
        if name == "facetime_call":
            return d.facetime_call(args["number"])

        if name == "volume_get":
            return d.volume_get()
        if name == "volume_set":
            return d.volume_set(int(args["level"]))
        if name == "mute":
            return d.mute(bool(args["on"]))
        if name == "brightness_get":
            return d.brightness_get()
        if name == "brightness_set":
            return d.brightness_set(float(args["level"]))
        if name == "wifi_toggle":
            return d.wifi_toggle(bool(args["on"]))
        if name == "bluetooth_toggle":
            return d.bluetooth_toggle(bool(args["on"]))
        if name == "sleep_display":
            return d.sleep_display()
        if name == "lock_screen":
            return d.lock_screen()
        if name == "restart":
            return d.restart()
        if name == "shutdown":
            return d.shutdown()

        if name == "clipboard_get":
            return d.clipboard_get()
        if name == "clipboard_set":
            return d.clipboard_set(args["text"])
        if name == "notify":
            return d.notify(args.get("title", "ARIA"), args["text"])
        if name == "alert":
            return d.alert(args["text"], args.get("title", "ARIA"))
        if name == "tts_speak":
            return d.tts_speak(args["text"])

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
        if name == "delete_file":
            return d.delete_file(args["path"])
        if name == "move_file":
            return d.move_file(args["src"], args["dst"])
        if name == "open_file":
            return d.open_file(args["path"])
        if name == "empty_trash":
            return d.empty_trash()

        if name == "web_search":
            try:
                from urllib.request import Request, urlopen
                q = args["query"]
                url = f"https://html.duckduckgo.com/html/?q={q}"
                req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                html = urlopen(req, timeout=20).read().decode("utf-8", errors="replace")
                results = re.findall(
                    r'<a rel="nofollow" class="result__a" href="([^"]+)">'
                    r'([^<]+)</a>', html)[:int(args.get("max_results", 5))]
                return True, json.dumps([{"url": u, "title": t} for u, t in results], indent=2)
            except Exception as e:
                return False, str(e)
        if name == "web_fetch":
            try:
                from urllib.request import Request, urlopen
                req = Request(args["url"], headers={"User-Agent": "Mozilla/5.0"})
                html = urlopen(req, timeout=20).read().decode("utf-8", errors="replace")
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

        if name == "run_shortcut":
            return d.run_shortcut(args["name"])
        if name == "list_shortcuts":
            sc = d.list_shortcuts()
            return True, f"{len(sc)} shortcuts:\n" + "\n".join(sc)
        if name == "spotlight_search":
            return d.spotlight_search(args["query"], int(args.get("max_results", 20)))

        if name == "schedule_add":
            try:
                run_at = args["run_at"]
                m = re.match(r"in\s+(\d+)\s*([mh])", str(run_at).lower())
                if m:
                    n, unit = int(m.group(1)), m.group(2)
                    dt = datetime.now() + (timedelta(minutes=n) if unit == "m"
                                          else timedelta(hours=n))
                    run_at = dt.isoformat(timespec="seconds")
                else:
                    try:
                        dt = datetime.strptime(str(run_at).replace("T", " ")[:16],
                                               "%Y-%m-%d %H:%M")
                        run_at = dt.isoformat(timespec="seconds")
                    except Exception:
                        pass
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
            b64 = v.get("b64", ""); mime = v.get("mime", "image/png")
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


def _encode_image(data: bytes, max_width: int = 1024) -> tuple[str, str]:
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
# SECTION 11 — SCHEDULER (unchanged)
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
<title>ARIA — Mac Agent</title>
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
#mode-badge { padding:2px 8px; border-radius:4px; font-weight:600;
  font-size:10px; letter-spacing:0.5px; text-transform:uppercase;
  background:#064e3b; color:#6ee7b7; }
#mode-badge.warn { background:#7c2d12; color:#fdba74; }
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
    <small>MAC AGENT</small>
  </div>
  <div id="actions">
    <button onclick="openSettings()" title="Settings">⚙</button>
    <button onclick="openPlugins()" title="Plugins">🧩</button>
    <button onclick="openSchedules()" title="Schedules">📅</button>
  </div>
</div>
<div id="device-bar" onclick="openConnect()" title="Mac info & permissions — tap to inspect">
  <span id="mode-badge">MAC</span>
  <span id="device-info">connecting…</span>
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
let lastId = 0, isRunning = false, sessions = [], pending = {};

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
      addMsg('tool', `${mark} [${i}/${total}] ${desc}`, state === 'ok' ? 'ok' : (state === 'fail' ? 'fail' : ''));
    } else if (k === 'stream') {
      addMsg('agent', p);
    }
  } else if (ev.type === 'run_start') {
    isRunning = true; $('send').disabled = true;
    $('stop').style.display = 'block';
  } else if (ev.type === 'run_end') {
    isRunning = false; $('send').disabled = false;
    $('stop').style.display = 'none';
    if (!ev.success) addMsg('error', 'Task did not complete successfully.');
  } else if (ev.type === 'confirm_request') {
    showConfirm(ev);
  } else if (ev.type === 'schedule_fired') {
    toast(`⏰ Scheduled task fired: ${ev.agent}`);
  }
}

function showConfirm(ev) {
  const rid = ev.req_id;
  pending[rid] = true;
  const kind = ev.kind;
  const title = esc(ev.title || 'ARIA needs confirmation');
  const msg = esc(ev.message || '');
  let controls = '';
  if (kind === 'yesno') {
    controls = `<button class="btn-secondary" onclick="answerConfirm('${rid}', false)">No</button>
                <button class="btn-primary" onclick="answerConfirm('${rid}', true)">Yes</button>`;
  } else if (kind === 'input') {
    const def = esc(ev.default || '');
    controls = `<input type="text" id="ci_${rid}" value="${def}" placeholder="Type your answer…">
                <button class="btn-secondary" onclick="answerConfirm('${rid}', '')">Cancel</button>
                <button class="btn-primary" onclick="answerConfirm('${rid}', document.getElementById('ci_${rid}').value)">Send</button>`;
  } else if (kind === 'choice' && ev.options) {
    controls = ev.options.map(o =>
      `<button class="btn-secondary" onclick="answerConfirm('${rid}', ${JSON.stringify(o)})">${esc(o)}</button>`
    ).join('');
  }
  const html = `<div class="modal-bg" id="mb_${rid}">
    <div class="modal">
      <h3>${title}</h3>
      <p>${msg}</p>
      <div class="modal-buttons">${controls}</div>
    </div>
  </div>`;
  $('modals').insertAdjacentHTML('beforeend', html);
  // Focus input if present
  const inp = document.getElementById('ci_' + rid);
  if (inp) inp.focus();
}

function answerConfirm(rid, value) {
  api('/api/confirm', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({req_id: rid, value: value})
  });
  const mb = document.getElementById('mb_' + rid);
  if (mb) mb.remove();
  delete pending[rid];
}

async function sendMessage() {
  const inp = $('input');
  const text = inp.value.trim();
  if (!text || isRunning) return;
  const agent = $('agent-select').value;
  const long_term = $('long-term-cb').checked;
  inp.value = ''; inp.style.height = 'auto';
  addMsg('user', text);
  isRunning = true; $('send').disabled = true;
  $('stop').style.display = 'block';
  const r = await api('/api/send', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({agent, input: text, long_term})
  });
  if (r.error) {
    addMsg('error', r.error);
    isRunning = false; $('send').disabled = false;
    $('stop').style.display = 'none';
  }
}

async function stopRun() {
  await api('/api/stop', {method: 'POST'});
  toast('Stopping…');
}

async function loadSessions() {
  const r = await api('/api/sessions');
  if (r.sessions) {
    sessions = r.sessions;
    const sel = $('session-select');
    sel.innerHTML = sessions.map(s =>
      `<option value="${esc(s.id)}" ${s.current ? 'selected' : ''}>${esc(s.title)}</option>`
    ).join('');
  }
}

async function loadAgents() {
  const r = await api('/api/agents');
  if (r.agents) {
    const sel = $('agent-select');
    sel.innerHTML = r.agents.map(a =>
      `<option value="${esc(a)}">${esc(a)}</option>`
    ).join('');
  }
}

async function loadDeviceInfo() {
  const r = await api('/api/device');
  if (r.info) {
    const info = r.info;
    const bits = [];
    if (info.macos) bits.push('macOS ' + info.macos);
    if (info.cpu) bits.push(info.cpu);
    if (info.ram_gb) bits.push(info.ram_gb + 'GB');
    const badge = $('mode-badge');
    if (info.accessibility === false) {
      badge.className = 'warn';
      badge.textContent = 'NO ACCESS';
      bits.push('⚠ grant Accessibility');
    } else {
      badge.className = '';
      badge.textContent = 'MAC';
    }
    $('device-info').textContent = bits.join(' · ') || 'Mac';
  }
}

async function newSession() {
  await api('/api/session/new', {method: 'POST'});
  clearChat();
  await loadSessions();
}
async function switchSession(sid) {
  await api('/api/session/switch', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: sid})
  });
  const r = await api('/api/session/messages');
  clearChat();
  if (r.messages) for (const m of r.messages) addMsg(m.role, m.content);
}
async function renameSession() {
  const cur = $('session-select').value;
  const curTitle = $('session-select').selectedOptions[0].textContent;
  const t = prompt('Rename session:', curTitle);
  if (!t) return;
  await api('/api/session/rename', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: cur, title: t})
  });
  loadSessions();
}
async function deleteSession() {
  const cur = $('session-select').value;
  if (!confirm('Delete this session?')) return;
  await api('/api/session/delete', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: cur})
  });
  clearChat(); loadSessions();
}

function closeModal() { $('modals').innerHTML = ''; }
function closeModalId(id) { const m = document.getElementById(id); if (m) m.remove(); }

async function openSettings() {
  const r = await api('/api/settings');
  const s = r.settings || {};
  const keys = s.keys || {};
  const agents = s.agents || {};
  const provOpts = Object.entries(r.providers || {}).map(([k, v]) =>
    `<option value="${esc(k)}">${esc(v.label)}</option>`).join('');
  let agentRows = '';
  for (const [name, cfg] of Object.entries(agents)) {
    agentRows += `<tr>
      <td>${esc(name)}</td>
      <td><select data-agent="${esc(name)}" data-field="provider" onchange="saveAgentField(this)">
        ${Object.entries(r.providers || {}).map(([k, v]) =>
          `<option value="${k}" ${cfg.provider === k ? 'selected' : ''}>${esc(v.label)}</option>`
        ).join('')}
      </select></td>
      <td><input type="text" data-agent="${esc(name)}" data-field="model"
           value="${esc(cfg.model || '')}" onchange="saveAgentField(this)"></td>
    </tr>`;
  }
  let keyInputs = '';
  for (const [k, v] of Object.entries(r.providers || {})) {
    keyInputs += `<div><label>${esc(v.label)} API key
      <a href="${esc(v.key_url)}" target="_blank" style="color:var(--primary)">get one →</a></label>
      <input type="password" id="key_${k}" value="${esc(keys[k] || '')}"
             placeholder="paste key…" onchange="saveKey('${k}', this.value)"></div>`;
  }
  $('modals').innerHTML = `<div class="modal-bg" id="settings-modal">
    <div class="modal" style="max-width:640px">
      <h3>Settings</h3>
      <h4>API Keys</h4>
      ${keyInputs}
      <h4>Agent models</h4>
      <table>
        <tr><th>Agent</th><th>Provider</th><th>Model</th></tr>
        ${agentRows}
      </table>
      <h4>Behavior</h4>
      <label class="check"><input type="checkbox" id="auto_confirm"
        ${s.auto_confirm ? 'checked' : ''} onchange="saveSetting('auto_confirm', this.checked)">
        Auto-confirm routine actions (never privileged ones)</label>
      <label class="check"><input type="checkbox" id="dry_run"
        ${s.dry_run ? 'checked' : ''} onchange="saveSetting('dry_run', this.checked)">
        Dry-run mode (don't execute anything)</label>
      <div style="margin-top:12px"><label>Max rounds per task</label>
        <input type="number" id="max_rounds" value="${s.max_rounds || 40}"
               onchange="saveSetting('max_rounds', parseInt(this.value))"></div>
      <div class="modal-buttons">
        <button class="btn-secondary" onclick="closeModal()">Close</button>
      </div>
    </div>
  </div>`;
}
async function saveKey(p, v) {
  await api('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({keys: {[p]: v}})});
  toast('Key saved');
}
async function saveSetting(k, v) {
  await api('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({[k]: v})});
  toast('Saved');
}
async function saveAgentField(el) {
  const name = el.dataset.agent;
  const field = el.dataset.field;
  const val = el.value;
  await api('/api/agent', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({name, field, value: val})});
  toast('Agent updated');
}

async function openPlugins() {
  const r = await api('/api/plugins');
  const list = r.plugins || [];
  const rows = list.length ? list.map(p =>
    `<tr><td>${esc(p.name)}</td><td>${esc(p.description || '')}</td></tr>`
  ).join('') : '<tr><td colspan="2" style="color:var(--dim)">No plugins loaded</td></tr>';
  $('modals').innerHTML = `<div class="modal-bg">
    <div class="modal" style="max-width:640px">
      <h3>Plugins</h3>
      <p style="font-size:12px">Plugins live in <code>~/.aria/plugins/</code>.
      Ask ARIA to "write a plugin that …" and it will create one for itself.</p>
      <table><tr><th>Name</th><th>Description</th></tr>${rows}</table>
      <div class="modal-buttons">
        <button class="btn-secondary" onclick="closeModal()">Close</button>
      </div>
    </div>
  </div>`;
}

async function openSchedules() {
  const r = await api('/api/schedules');
  const list = r.schedules || [];
  const rows = list.map(s =>
    `<tr><td>${esc(s.agent)}</td><td>${esc(s.input)}</td>
         <td>${esc(s.run_at)}</td><td>${esc(s.status)}</td>
         <td><button onclick="removeSchedule('${esc(s.id)}')">✕</button></td></tr>`
  ).join('');
  $('modals').innerHTML = `<div class="modal-bg">
    <div class="modal" style="max-width:720px">
      <h3>Schedules</h3>
      <div style="margin-bottom:12px">
        <label>Agent</label><input type="text" id="s_agent" value="Mac Auto-Pilot">
        <label>Input</label><input type="text" id="s_input" placeholder="what to do">
        <label>When (YYYY-MM-DD HH:MM or 'in 5m')</label>
        <input type="text" id="s_when" placeholder="in 5m">
        <button class="btn-primary" onclick="addSchedule()">Add</button>
      </div>
      <table>
        <tr><th>Agent</th><th>Input</th><th>When</th><th>Status</th><th></th></tr>
        ${rows || '<tr><td colspan="5" style="color:var(--dim)">No schedules</td></tr>'}
      </table>
      <div class="modal-buttons">
        <button class="btn-secondary" onclick="closeModal()">Close</button>
      </div>
    </div>
  </div>`;
}
async function addSchedule() {
  const agent = $('s_agent').value.trim();
  const input = $('s_input').value.trim();
  const when = $('s_when').value.trim();
  if (!agent || !input || !when) { toast('Fill all fields'); return; }
  await api('/api/schedules', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({agent, input, run_at: when, repeat: 'none'})});
  openSchedules();
}
async function removeSchedule(id) {
  await api(`/api/schedules/${id}`, {method: 'DELETE'});
  openSchedules();
}

async function openConnect() {
  const r = await api('/api/device');
  const info = r.info || {};
  const acc = info.accessibility;
  const scr = info.screen_recording;
  const bt = info.brew, cc = info.cliclick, br = info.brightness_tool;
  $('modals').innerHTML = `<div class="modal-bg">
    <div class="modal" style="max-width:640px">
      <h3>Mac Connection &amp; Permissions</h3>
      <p>ARIA controls your Mac through AppleScript, Accessibility, and shell tools.</p>
      <table style="margin:12px 0">
        <tr><th>Item</th><th>Status</th></tr>
        <tr><td>macOS</td><td>${esc(info.macos || '?')}</td></tr>
        <tr><td>CPU</td><td>${esc(info.cpu || '?')}</td></tr>
        <tr><td>RAM</td><td>${esc(info.ram_gb || '?')} GB</td></tr>
        <tr><td>Accessibility</td><td style="color:${acc ? 'var(--success)' : 'var(--danger)'}">
            ${acc ? '✓ granted' : '✕ not granted — UI scripting disabled'}</td></tr>
        <tr><td>Screen Recording</td><td style="color:${scr ? 'var(--success)' : 'var(--danger)'}">
            ${scr ? '✓ granted' : '✕ not granted — screenshots may be black'}</td></tr>
        <tr><td>Homebrew</td><td style="color:${bt ? 'var(--success)' : 'var(--warning)'}">
            ${bt ? '✓ installed' : 'not installed (optional)'}</td></tr>
        <tr><td>cliclick</td><td style="color:${cc ? 'var(--success)' : 'var(--warning)'}">
            ${cc ? '✓ installed' : 'not installed (optional — brew install cliclick)'}</td></tr>
        <tr><td>brightness</td><td style="color:${br ? 'var(--success)' : 'var(--warning)'}">
            ${br ? '✓ installed' : 'not installed (optional — brew install brightness)'}</td></tr>
      </table>
      <h4>Grant permissions</h4>
      <ol style="font-size:12px;line-height:1.7;color:var(--dim);padding-left:18px">
        <li>Open <b>System Settings → Privacy &amp; Security</b></li>
        <li>Under <b>Accessibility</b>, enable your Terminal / iTerm / Python</li>
        <li>Under <b>Screen Recording</b>, enable the same app</li>
        <li>Restart ARIA</li>
      </ol>
      <div class="modal-buttons">
        <button class="btn-secondary" onclick="closeModal()">Close</button>
        <button class="btn-primary" onclick="location.reload()">Recheck</button>
      </div>
    </div>
  </div>`;
}

$('input').addEventListener('input', function() {
  this.style.height = 'auto';
  this.style.height = Math.min(this.scrollHeight, 180) + 'px';
});
$('input').addEventListener('keydown', function(e) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
});

(async function init() {
  await loadAgents();
  await loadSessions();
  await loadDeviceInfo();
  await switchSession($('session-select').value);
  setInterval(loadDeviceInfo, 30000);
  poll();
})();
</script>
</body>
</html>'''


class Handler(BaseHTTPRequestHandler):
    manager: AgentManager = None  # type: ignore
    bus: EventBus = None  # type: ignore
    confirm: ConfirmationBroker = None  # type: ignore
    device: MacDevice = None  # type: ignore

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj).encode("utf-8"))

    def _read_body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/" or u.path == "/index.html":
            return self._send(200, WEB_HTML.encode("utf-8"), "text/html; charset=utf-8")
        if u.path == "/api/poll":
            qs = parse_qs(u.query)
            since = int(qs.get("since", ["0"])[0])
            timeout = int(qs.get("timeout", ["25"])[0])
            events, nid = self.bus.poll(since, timeout)
            return self._json({"events": events, "next_id": nid})
        if u.path == "/api/agents":
            return self._json({"agents": self.manager.get_agent_names()})
        if u.path == "/api/sessions":
            out = [{"id": s.id, "title": s.title,
                    "current": s.id == self.manager.sessions.current_id}
                   for s in self.manager.sessions.list_all()]
            return self._json({"sessions": out})
        if u.path == "/api/session/messages":
            s = self.manager.sessions.current()
            msgs = [{"role": m["role"], "content": m["content"]}
                    for m in (s.messages if s else [])]
            return self._json({"messages": msgs})
        if u.path == "/api/device":
            self.device.refresh()
            return self._json({"info": self.device.info})
        if u.path == "/api/settings":
            return self._json({"settings": self.manager.settings,
                               "providers": PROVIDERS})
        if u.path == "/api/plugins":
            plist = [{"name": p.name, "description": p.description}
                     for p in self.manager.plugins.by_name.values()]
            return self._json({"plugins": plist})
        if u.path == "/api/schedules":
            return self._json({"schedules": self.manager.schedules.all()})
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        u = urlparse(self.path)
        body = self._read_body()

        if u.path == "/api/send":
            agent = body.get("agent") or "Mac Auto-Pilot"
            inp = body.get("input") or ""
            long_term = bool(body.get("long_term"))
            self.manager.run_agent(agent, inp, lambda _out: None,
                                   long_term=long_term)
            return self._json({"ok": True})

        if u.path == "/api/stop":
            self.manager.cancel_current()
            return self._json({"ok": True})

        if u.path == "/api/confirm":
            rid = body.get("req_id")
            val = body.get("value")
            ok = self.confirm.answer(rid, val)
            return self._json({"ok": ok})

        if u.path == "/api/session/new":
            self.manager.sessions.create("New chat")
            return self._json({"ok": True})

        if u.path == "/api/session/switch":
            ok = self.manager.sessions.switch(body.get("id", ""))
            return self._json({"ok": ok})

        if u.path == "/api/session/rename":
            ok = self.manager.sessions.rename(body.get("id", ""),
                                              body.get("title", ""))
            return self._json({"ok": ok})

        if u.path == "/api/session/delete":
            ok = self.manager.sessions.delete(body.get("id", ""))
            return self._json({"ok": ok})

        if u.path == "/api/settings":
            s = self.manager.settings
            if "keys" in body:
                s.setdefault("keys", {}).update(body["keys"])
            for k in ("auto_confirm", "dry_run", "max_rounds",
                      "long_term_max_rounds", "supervisor"):
                if k in body:
                    s[k] = body[k]
            if "auto_confirm" in body:
                self.confirm.auto_yes = bool(body["auto_confirm"])
            self.manager.save_settings()
            return self._json({"ok": True})

        if u.path == "/api/agent":
            name = body.get("name")
            field = body.get("field")
            val = body.get("value")
            if name in self.manager.agents and field in ("provider", "model"):
                self.manager.agents[name][field] = val
                self.manager.save_settings()
                return self._json({"ok": True})
            return self._json({"ok": False}, 400)

        if u.path == "/api/schedules":
            try:
                s = self.manager.schedules.add(
                    agent=body.get("agent", "Mac Auto-Pilot"),
                    input_=body.get("input", ""),
                    run_at=body.get("run_at", ""),
                    repeat=body.get("repeat", "none"))
                return self._json({"ok": True, "schedule": s})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)

        self._send(404, b"not found", "text/plain")

    def do_DELETE(self):
        u = urlparse(self.path)
        if u.path.startswith("/api/schedules/"):
            sid = u.path.rsplit("/", 1)[-1]
            self.manager.schedules.remove(sid)
            return self._json({"ok": True})
        self._send(404, b"not found", "text/plain")


# ============================================================================
# SECTION 13 — ENTRY POINT
# ============================================================================
def run_selftest() -> int:
    print(f"[{BRAND}] self-test")
    problems = 0

    ok, ver = _detect_macos_version()
    print(f"  macOS version : {ver if ok else '✕ cannot detect'}")
    if not ok: problems += 1

    acc = _has_accessibility()
    print(f"  Accessibility : {'✓' if acc else '✕ NOT GRANTED'}")
    if not acc: problems += 1

    scr = _has_screen_recording()
    print(f"  Screen Record : {'✓' if scr else '✕ NOT GRANTED'}")
    if not scr: problems += 1

    print(f"  Homebrew      : {'✓' if _which('brew') else '· not installed'}")
    print(f"  cliclick      : {'✓' if _which('cliclick') else '· not installed (optional)'}")
    print(f"  brightness    : {'✓' if _which('brightness') else '· not installed (optional)'}")

    if not REQUESTS_OK:
        print("  requests      : ✕ missing"); problems += 1
    else:
        print("  requests      : ✓")

    if not PIL_OK:
        print("  Pillow        : ✕ missing (vision image prep)"); problems += 1
    else:
        print("  Pillow        : ✓")

    try:
        d = MacDevice()
        print(f"  device        : {d!r}")
    except Exception as e:
        print(f"  device        : ✕ {e}"); problems += 1

    print(f"[{BRAND}] {'✓ ready' if problems == 0 else f'{problems} issue(s)'}")
    return 0 if problems == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=f"{BRAND} — {TAGLINE}")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--input", dest="input_", default="")
    ap.add_argument("--agent", default="Mac Auto-Pilot")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return run_selftest()

    device = MacDevice()
    bus = EventBus()
    confirm = ConfirmationBroker(bus)
    plugins = PluginManager()
    manager = AgentManager(device, bus, confirm, plugins)

    if args.headless and args.input_:
        done = threading.Event()
        result = {"out": "", "ok": False}

        def cb(out: str):
            result["out"] = out
            done.set()

        manager.run_agent(args.agent, args.input_, cb)
        done.wait(timeout=600)
        print("\n" + result["out"] + "\n")
        return 0 if result["out"] else 1

    # Scheduler
    sched = Scheduler(manager.schedules, manager, bus)
    sched.start()

    # Web server
    Handler.manager = manager
    Handler.bus = bus
    Handler.confirm = confirm
    Handler.device = device
    try:
        srv = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as e:
        print(f"[{BRAND}] cannot bind {args.host}:{args.port}: {e}", file=sys.stderr)
        return 1

    url = f"http://{args.host}:{args.port}/"
    print(f"\n[{BRAND}] {VERSION}")
    print(f"  device : {device!r}")
    print(f"  UI     : {url}")
    print(f"  agents : {', '.join(manager.get_agent_names())}")
    print(f"  keys   : {', '.join(manager.available_providers()) or '(none — open Settings to add)'}")
    print(f"  press Ctrl+C to stop.\n", flush=True)

    if not args.no_browser:
        threading.Thread(target=lambda: (time.sleep(0.6),
                                         webbrowser.open(url)),
                         daemon=True).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sched.stop()
        print(f"\n[{BRAND}] bye.")
    return 0


if __name__ == "__main__":
    sys.exit(main())