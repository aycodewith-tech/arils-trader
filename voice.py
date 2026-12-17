"""
ARIA — voice.py
===============
Speech-to-text (STT) and text-to-speech (TTS) for the ARIA web UI, plus the
"speak the answer" summarisation path.

Design
------
* STT is done **in the browser** (Web Speech API — `SpeechRecognition` /
  `webkitSpeechRecognition`) which on Android/Chrome/Edge/Safari is the
  platform's own high-accuracy, low-latency streaming engine. The server only
  needs to tell the browser which language to use and whether it is
  available.
* TTS is also done in the browser (`speechSynthesis`) so the voice is the
  native system voice of the device the UI is open on (sharp, no round-trip).
  As a server-side fallback (and for headless/automation), a `speak` endpoint
  can render audio, but that is only used if the browser cannot.
* Long answers are **summarised before they are spoken** — ONLY on the voice
  path — so a 4-paragraph agent reply becomes a 2-3 sentence spoken summary
  instead of being read out verbatim. The summary is produced by a cheap,
  deterministic extractive summariser (no extra LLM call, no tokens, works
  offline) and the threshold is configurable.

Everything in this module is self-contained: it imports nothing from the rest
of ARIA and has no side effects at import time.
"""
from __future__ import annotations

import os
import re
import json
import time
import html
import threading
import subprocess
import sys
from datetime import datetime
from typing import Optional, Any, List, Dict

# ---------------------------------------------------------------------------
# DEFAULTS
# ---------------------------------------------------------------------------
#: Speech recognition language (BCP-47). ``auto`` = use the browser's own
#: default language; otherwise one of VOICE_LANGUAGES.
DEFAULT_STT_LANG = "en-US"
#: Text-to-speech language.
DEFAULT_TTS_LANG = "en-US"
#: When a reply is longer than this many characters (or words), speak a
#: summary instead of the full text. Only used in voice mode.
DEFAULT_SUMMARY_THRESHOLD = 280
#: Speaking rate (0.5 – 2.0).
DEFAULT_TTS_RATE = 1.0
#: Voice pitch (0 – 2).
DEFAULT_TTS_PITCH = 1.0
#: Speak replies automatically when a run finishes (voice mode).
DEFAULT_AUTO_SPEAK = True

# Languages offered by the picker. The value is what the browser's
# SpeechRecognition.lang / SpeechSynthesisUtterance.lang expects (BCP-47).
VOICE_LANGUAGES = [
    {"code": "en-US", "label": "English (US)"},
    {"code": "en-GB", "label": "English (UK)"},
    {"code": "en-AU", "label": "English (Australia)"},
    {"code": "en-IN", "label": "English (India)"},
    {"code": "es-ES", "label": "Español (España)"},
    {"code": "es-MX", "label": "Español (México)"},
    {"code": "fr-FR", "label": "Français (France)"},
    {"code": "fr-CA", "label": "Français (Canada)"},
    {"code": "de-DE", "label": "Deutsch (Deutschland)"},
    {"code": "it-IT", "label": "Italiano"},
    {"code": "pt-BR", "label": "Português (Brasil)"},
    {"code": "pt-PT", "label": "Português (Portugal)"},
    {"code": "nl-NL", "label": "Nederlands"},
    {"code": "pl-PL", "label": "Polski"},
    {"code": "ru-RU", "label": "Русский"},
    {"code": "uk-UA", "label": "Українська"},
    {"code": "tr-TR", "label": "Türkçe"},
    {"code": "ar-SA", "label": "العربية"},
    {"code": "he-IL", "label": "עברית"},
    {"code": "fa-IR", "label": "فارسی"},
    {"code": "hi-IN", "label": "हिन्दी (India)"},
    {"code": "bn-IN", "label": "বাংলা (India)"},
    {"code": "ta-IN", "label": "தமிழ் (India)"},
    {"code": "te-IN", "label": "తెలుగు (India)"},
    {"code": "ml-IN", "label": "മലയാളം (India)"},
    {"code": "mr-IN", "label": "मराठी (India)"},
    {"code": "gu-IN", "label": "ગુજરાતી (India)"},
    {"code": "ur-PK", "label": "اردو (Pakistan)"},
    {"code": "zh-CN", "label": "中文 (简体)"},
    {"code": "zh-TW", "label": "中文 (繁體)"},
    {"code": "ja-JP", "label": "日本語"},
    {"code": "ko-KR", "label": "한국어"},
    {"code": "id-ID", "label": "Bahasa Indonesia"},
    {"code": "ms-MY", "label": "Bahasa Melayu"},
    {"code": "th-TH", "label": "ไทย"},
    {"code": "vi-VN", "label": "Tiếng Việt"},
    {"code": "fil-PH", "label": "Filipino"},
    {"code": "sv-SE", "label": "Svenska"},
    {"code": "da-DK", "label": "Dansk"},
    {"code": "nb-NO", "label": "Norsk"},
    {"code": "fi-FI", "label": "Suomi"},
    {"code": "cs-CZ", "label": "Čeština"},
    {"code": "sk-SK", "label": "Slovenčina"},
    {"code": "hu-HU", "label": "Magyar"},
    {"code": "ro-RO", "label": "Română"},
    {"code": "bg-BG", "label": "Български"},
    {"code": "el-GR", "label": "Ελληνικά"},
    {"code": "sw-KE", "label": "Kiswahili"},
    {"code": "af-ZA", "label": "Afrikaans"},
]

_LANG_CODES = {l["code"] for l in VOICE_LANGUAGES}


def normalize_lang(code: Any, default: str = DEFAULT_STT_LANG) -> str:
    """Accept a language code (or a 'auto' marker) and return a known code."""
    if not code:
        return default
    c = str(code).strip()
    if c.lower() in ("auto", "default"):
        return default
    # exact match first, then case-insensitive / prefix (e.g. 'en' -> en-US)
    if c in _LANG_CODES:
        return c
    for known in _LANG_CODES:
        if known.lower() == c.lower():
            return known
    base = c.lower().split("-")[0]
    for known in _LANG_CODES:
        if known.lower().split("-")[0] == base:
            return known
    return default


# ---------------------------------------------------------------------------
# SUMMARISER (extractive, deterministic, no LLM, no tokens)
# ---------------------------------------------------------------------------
_STOPWORDS = set("""a an the and or but if then else when while for to of in on
at by from with as is are was were be been being it its this that these those
i you he she they we me my your his her their our us them not no so do does did
can could will would should may might must have has had about into over after
before between under above again more most some any all each other such only
own same than too very just also here there where how what why who whom which
one two get got make made""".split())

_SENTENCE_RE = re.compile(r"(?<=[.!?。！？])\s+|\n{2,}")
_ABBREV = {"mr", "mrs", "ms", "dr", "vs", "etc", "e.g", "i.e", "no", "fig", "st", "jr", "sr"}


def _split_sentences(text: str) -> List[str]:
    """Split text into sentences, tolerating common abbreviations."""
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text:
        return []
    parts: List[str] = []
    buf = ""
    for chunk in re.split(r"(?<=[.!?。！？])\s+", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        # re-join if the previous chunk ended in an abbreviation
        if buf:
            last = buf.rstrip().rsplit(" ", 1)[-1].rstrip(".").lower()
            if last in _ABBREV:
                buf += " " + chunk
                continue
        if buf:
            parts.append(buf.strip())
            buf = chunk
        else:
            buf = chunk
        # split newline-separated paragraphs
        if "\n" in buf:
            lines = [l.strip() for l in buf.split("\n") if l.strip()]
            parts.extend(lines[:-1]); buf = lines[-1] if lines else ""
    if buf.strip():
        parts.append(buf.strip())
    return parts


def _words(text: str) -> List[str]:
    return re.findall(r"[A-Za-zÀ-ÿ0-9'’_]+", text.lower())


def _word_count(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def _is_mostly_code(text: str) -> bool:
    """Detect blocks that are code / logs / tables / JSON — poor TTS targets."""
    sample = text[:4000]
    if not sample.strip():
        return False
    fences = sample.count("```")
    punct = sum(sample.count(c) for c in "{}[]<>;=|\\")
    letters = sum(c.isalpha() for c in sample)
    if fences >= 2:
        return True
    if letters and punct / max(1, letters) > 0.22:
        return True
    return False


def _extractive_summary(text: str, max_sentences: int = 3) -> str:
    """Pick the highest-scoring sentences (word-frequency scoring)."""
    sents = _split_sentences(text)
    if len(sents) <= max_sentences:
        return " ".join(sents)

    freq: Dict[str, float] = {}
    for s in sents:
        for w in _words(s):
            if w in _STOPWORDS or len(w) < 3:
                continue
            freq[w] = freq.get(w, 0.0) + 1.0
    if not freq:
        return " ".join(sents[:max_sentences])

    max_f = max(freq.values())
    scores = []
    for idx, s in enumerate(sents):
        ws = [w for w in _words(s) if w not in _STOPWORDS and len(w) >= 3]
        if not ws:
            scores.append((0.0, idx, s)); continue
        sc = sum(freq.get(w, 0.0) / max_f for w in ws) / (len(ws) ** 0.6)
        # lead bias: first sentences often carry the conclusion
        if idx == 0:
            sc *= 1.35
        elif idx == 1:
            sc *= 1.12
        if 6 <= len(ws) <= 40:
            sc *= 1.05
        scores.append((sc, idx, s))

    top = sorted(scores, key=lambda t: t[0], reverse=True)[:max_sentences]
    top.sort(key=lambda t: t[1])  # restore original order
    out = " ".join(t[2] for t in top).strip()
    return out


def _clean_for_speech(text: str) -> str:
    """Strip markdown/links/emoji so the voice doesn't read them literally."""
    t = text
    # remove fenced code blocks but keep a short marker
    def _code(m):
        body = m.group(2).strip()
        first_line = body.splitlines()[0][:80] if body else ""
        return f" [code example: {first_line}] " if first_line else " "
    t = re.sub(r"```(\w+)?\n?(.*?)```", _code, t, flags=re.S)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", t)          # images
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)        # links -> text
    t = re.sub(r"https?://\S+", "link", t)
    t = re.sub(r"^#+\s*", "", t, flags=re.M)              # headings
    t = re.sub(r"[*_]{2,}", "", t)
    t = re.sub(r"(?m)^\s*[-*+]\s+", "", t)                # bullets
    t = re.sub(r"^\s*\d+[.)]\s+", "", t, flags=re.M)
    t = re.sub(r"\|", " ", t)
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip()


def summarize_for_speech(text: str, threshold: int = DEFAULT_SUMMARY_THRESHOLD,
                         max_sentences: int = 3) -> Dict[str, Any]:
    """Return {"spoken": ..., "summarized": bool, "original_chars": n}.

    Short replies are spoken verbatim. Long replies (>= ``threshold`` chars
    or > 55 words) are reduced to the most informative sentences. Only the
    **voice** path calls this — the on-screen answer is always the full text.
    """
    original = text or ""
    cleaned = _clean_for_speech(original)
    n_chars = len(cleaned)
    n_words = _word_count(cleaned)
    too_long = n_chars >= max(40, int(threshold)) or n_words > 55

    if not too_long and not _is_mostly_code(original):
        return {"spoken": cleaned, "summarized": False, "original_chars": n_chars}
    if not too_long and _is_mostly_code(original):
        # short code snippet: still better to describe than read symbols out
        first = cleaned.split("\n")[0][:200]
        return {"spoken": first, "summarized": True, "original_chars": n_chars}

    if _is_mostly_code(original):
        # Code/log output: don't read it out; give a short description
        first = cleaned.split("\n")[0][:200]
        n_lines = len([l for l in original.splitlines() if l.strip()])
        spoken = f"{first}. The rest is {n_lines} lines of code or output shown on screen."
        return {"spoken": spoken, "summarized": True, "original_chars": n_chars}

    # scale sentence count a little with length but keep it short for the ear
    if n_chars > 2400:
        max_sentences = 4
    elif n_chars > 1200:
        max_sentences = 3
    else:
        max_sentences = 2

    summary = _extractive_summary(cleaned, max_sentences=max_sentences)
    if _word_count(summary) > 90:
        # hard stop: keep at most ~85 words
        summary = " ".join(summary.split()[:85]).rsplit(" ", 1)[0] + "…"
    if not summary:
        summary = cleaned[:threshold].rsplit(" ", 1)[0] + "…"
    return {"spoken": summary, "summarized": True, "original_chars": n_chars}


# ---------------------------------------------------------------------------
# SERVER-SIDE VOICE SETTINGS SNAPSHOT
# ---------------------------------------------------------------------------
DEFAULT_VOICE_SETTINGS = {
    "voice_enabled": True,          # show the voice controls in the UI
    "stt_lang": DEFAULT_STT_LANG,
    "tts_lang": DEFAULT_TTS_LANG,
    "tts_rate": DEFAULT_TTS_RATE,
    "tts_pitch": DEFAULT_TTS_PITCH,
    "tts_voice": "",                # preferred system voice name ("" = auto)
    "auto_speak": DEFAULT_AUTO_SPEAK,
    "summary_threshold": DEFAULT_SUMMARY_THRESHOLD,
}


def coerce_settings(raw: Any) -> Dict[str, Any]:
    """Normalise a dict of voice settings coming from settings.json / API."""
    s = dict(DEFAULT_VOICE_SETTINGS)
    if not isinstance(raw, dict):
        return s
    if "voice_enabled" in raw: s["voice_enabled"] = bool(raw["voice_enabled"])
    if "auto_speak" in raw: s["auto_speak"] = bool(raw["auto_speak"])
    s["stt_lang"] = normalize_lang(raw.get("stt_lang"), DEFAULT_STT_LANG)
    s["tts_lang"] = normalize_lang(raw.get("tts_lang"), DEFAULT_TTS_LANG)
    try:
        s["tts_rate"] = max(0.5, min(2.0, float(raw.get("tts_rate", DEFAULT_TTS_RATE))))
    except Exception:
        pass
    try:
        s["tts_pitch"] = max(0.0, min(2.0, float(raw.get("tts_pitch", DEFAULT_TTS_PITCH))))
    except Exception:
        pass
    s["tts_voice"] = str(raw.get("tts_voice") or "")
    try:
        s["summary_threshold"] = max(60, min(5000, int(raw.get("summary_threshold", DEFAULT_SUMMARY_THRESHOLD))))
    except Exception:
        pass
    return s


def payload() -> Dict[str, Any]:
    """The JSON the UI fetches from /api/voice/languages (static info)."""
    return {
        "languages": VOICE_LANGUAGES,
        "defaults": dict(DEFAULT_VOICE_SETTINGS),
        "summarize_supported": True,
    }


# ---------------------------------------------------------------------------
# OPTIONAL SERVER-SIDE TTS (fallback only  —  macOS `say`, else espeak)
# ---------------------------------------------------------------------------
def server_tts_available() -> bool:
    if sys.platform == "darwin":
        return bool(_which("say"))
    return bool(_which("espeak") or _which("espeak-ng"))


def _which(name: str) -> Optional[str]:
    import shutil
    return shutil.which(name)


def synthesize_to_file(text: str, lang: str = DEFAULT_TTS_LANG,
                       rate: float = 1.0, voice: str = "",
                       out_path: Optional[str] = None) -> tuple:
    """Render ``text`` to an audio file (AIFF on macOS). Returns (ok, path/err).

    This is only a fallback for when the browser's speechSynthesis is not
    available (e.g. automation). Normal UI playback is done in-browser.
    """
    if not text.strip():
        return False, "empty text"
    if sys.platform == "darwin" and _which("say"):
        out_path = out_path or os.path.join("/tmp", f"aria_tts_{int(time.time()*1000)}.aiff")
        cmd = ["say", "-v", voice] if voice else ["say"]
        # `say -v ?` voice names don't map to BCP-47, so pick by lang prefix
        if not voice:
            # `say` accepts utterance from stdin
            pass
        cmd += ["-r", str(int(200 * max(0.5, min(2.0, rate)))), "-o", out_path]
        try:
            p = subprocess.run(cmd, input=text, text=True, capture_output=True, timeout=60)
            if p.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                return True, out_path
            return False, (p.stderr or "say failed")[:300]
        except Exception as e:
            return False, str(e)
    for exe in ("espeak-ng", "espeak"):
        if _which(exe):
            out_path = out_path or os.path.join("/tmp", f"aria_tts_{int(time.time()*1000)}.wav")
            base = (lang or "en").split("-")[0]
            try:
                p = subprocess.run([exe, "-v", base, "-s", str(int(160 * rate)),
                                    "-w", out_path, text],
                                   capture_output=True, text=True, timeout=60)
                if p.returncode == 0 and os.path.exists(out_path):
                    return True, out_path
                return False, (p.stderr or "espeak failed")[:300]
            except Exception as e:
                return False, str(e)
    return False, "no server-side TTS engine available"


# ---------------------------------------------------------------------------
# VOICE MODE STATE (per-server, in memory)
# ---------------------------------------------------------------------------
class VoiceState:
    """Tracks whether the UI is currently in 'voice mode' (mic open / speaking).

    The UI is the source of truth for the mic; this only remembers the last
    language and whether the user asked for the last answer to be spoken.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.voice_mode = False
        self.last_spoken = ""     # what was last sent to TTS
        self.last_summary = False

    def set_mode(self, on: bool):
        with self.lock:
            self.voice_mode = bool(on)

    def is_on(self) -> bool:
        with self.lock:
            return self.voice_mode

    def note_spoken(self, spoken: str, summarized: bool):
        with self.lock:
            self.last_spoken = spoken
            self.last_summary = bool(summarized)


# ---------------------------------------------------------------------------
# INTEGRATION HOOK — called by app.py's WebServer for /api/voice/* routes
# ---------------------------------------------------------------------------
def handle_route(path: str, data: dict, agent, method: str = "GET") -> Optional[dict]:
    """Handle a voice API route. Returns a JSON-able dict or None if unknown.

    ``agent`` is the AgentManager; settings are stored inside
    ``agent.settings["voice"]`` so they persist with the rest of ARIA's
    settings.
    """
    if path == "/api/voice/languages":
        out = payload()
        out["settings"] = coerce_settings(agent.settings.get("voice", {}))
        return out

    if path == "/api/voice/settings" and method == "POST":
        cur = coerce_settings(agent.settings.get("voice", {}))
        for k, v in (data or {}).items():
            if k not in DEFAULT_VOICE_SETTINGS:
                continue
            cur[k] = v
        cur = coerce_settings(cur)
        agent.settings["voice"] = cur
        try:
            agent.save_settings()
        except Exception:
            pass
        return {"ok": True, "settings": cur}

    if path == "/api/voice/summarize":
        text = str((data or {}).get("text", ""))
        cur = coerce_settings(agent.settings.get("voice", {}))
        res = summarize_for_speech(text, threshold=int(cur.get("summary_threshold", DEFAULT_SUMMARY_THRESHOLD)))
        res["ok"] = True
        return res

    return None


if __name__ == "__main__":     # quick manual sanity check
    long = ("Sure — I looked at the battery screen. Your device is at 84 percent "
            "and currently charging on the lock screen. I then checked the Wi-Fi "
            "settings and saw you are connected to HomeNet-5G.\n\n"
            "Finally, I took a screenshot and noticed three notifications waiting. "
            "Would you like me to clear them?")
    r = summarize_for_speech(long, 120)
    print(json.dumps(r, indent=2))
    print("langs:", len(VOICE_LANGUAGES))
