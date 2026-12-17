"""
ARIA — brain.py
===============
LLM providers, the agentic loop, the agent manager, subagents, scheduling and
the event bus.

This is the reasoning core. It imports tools/state from ``tools.py`` and the
summariser from ``voice.py`` (for the voice-only summary endpoint); it does
not know about HTTP or the UI.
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

from tools import *  # noqa: F401,F403  (state, device, plugins, schemas)
import tools as _tools

# LLM PROVIDERS
# ============================================================================
class LLMError(Exception): pass
_HTTP_SESSION = None

def _session():
    global _HTTP_SESSION
    if not REQUESTS_OK: return None
    if _HTTP_SESSION is None:
        try: _HTTP_SESSION = requests.Session()
        except Exception: return None
    return _HTTP_SESSION

def _build_thinking_params(provider, model, effort):
    if effort not in ("low", "medium", "high"): return {}
    if provider == "anthropic":
        budgets = {"low": 2000, "medium": 5000, "high": 10000}
        return {"thinking": {"type": "enabled", "budget_tokens": budgets[effort]}}
    if provider == "openai" and model in ("o1", "o3", "o3-mini", "o4-mini"):
        return {"reasoning_effort": effort}
    return {}

def _estimate_prompt_tokens(system, messages, tools):
    """Rough prompt size when the provider does not report usage."""
    n = estimate_tokens_from_text(system)
    try:
        n += estimate_tokens_from_text(json.dumps(messages, default=str))
    except Exception:
        pass
    try:
        n += estimate_tokens_from_text(json.dumps(tools or [], default=str))
    except Exception:
        pass
    return n


def _usage_for(data, system, messages, tools, text, calls):
    """Normalised usage dict: {prompt_tokens, completion_tokens, total_tokens,
    estimated}. Uses the provider's REAL usage when present, estimates when not."""
    d = data or {}
    u = d.get("usage") or d.get("usageMetadata") or {}
    p = u.get("prompt_tokens", u.get("input_tokens", u.get("promptTokenCount")))
    c = u.get("completion_tokens", u.get("output_tokens", u.get("candidatesTokenCount")))
    est = False
    if p is None:
        p = _estimate_prompt_tokens(system, messages, tools)
        est = True
    if c is None:
        c = estimate_tokens_from_text(text) + 24 * len(calls or [])
        est = True
    p = int(p or 0); c = int(c or 0)
    return {"prompt_tokens": p, "completion_tokens": c,
            "total_tokens": p + c, "estimated": est}


def _call_openai(key, model, system, messages, tools, base_url="", thinking=None):
    url = base_url or "https://api.openai.com/v1/chat/completions"
    msgs = list(messages)
    if not any(m.get("role") == "system" for m in msgs):
        msgs.insert(0, {"role": "system", "content": system or ""})
    body = {"model": model, "messages": msgs}
    if tools:
        body["tools"] = [{"type": "function",
                           "function": {"name": t["name"], "description": t.get("description", ""),
                                        "parameters": t.get("parameters",
                                                            {"type": "object", "properties": {},
                                                             "required": []})}}
                          for t in tools]
        body["tool_choice"] = "auto"
    if thinking: body.update(thinking)
    s = _session()
    if not s: raise LLMError("requests not available")
    try:
        r = s.post(url, headers={"Authorization": f"Bearer {key}",
                                  "Content-Type": "application/json"},
                    json=body, timeout=180)
    except Exception as e: raise LLMError(f"request failed: {e}")
    if r.status_code != 200: raise LLMError(f"HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    try: msg = data["choices"][0]["message"]
    except (KeyError, IndexError) as e: raise LLMError(f"bad response: {e}")
    text = msg.get("content") or ""
    tcs = msg.get("tool_calls") or []
    if tcs:
        calls = []
        for tc in tcs:
            try: args = json.loads(tc["function"].get("arguments") or "{}")
            except Exception: args = {}
            calls.append({"id": tc["id"], "name": tc["function"]["name"], "args": args})
        usage = _usage_for(data, system, messages, tools, text, calls)
        return {"type": "tool_use", "text": text, "calls": calls, "usage": usage}
    usage = _usage_for(data, system, messages, tools, text, None)
    return {"type": "text", "text": text, "usage": usage}

def _call_anthropic(key, model, system, messages, tools, thinking=None):
    url = "https://api.anthropic.com/v1/messages"
    body = {"model": model, "max_tokens": 4096, "system": system or "", "messages": messages}
    if tools:
        body["tools"] = [{"name": t["name"], "description": t.get("description", ""),
                          "input_schema": t.get("parameters",
                                                 {"type": "object", "properties": {},
                                                  "required": []})} for t in tools]
    if thinking: body.update(thinking)
    s = _session()
    if not s: raise LLMError("requests not available")
    try:
        r = s.post(url, headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                  "Content-Type": "application/json"},
                    json=body, timeout=180)
    except Exception as e: raise LLMError(f"request failed: {e}")
    if r.status_code != 200: raise LLMError(f"HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    content = data.get("content", []); text = ""; calls = []
    for b in content:
        if b.get("type") == "text": text += b.get("text", "")
        elif b.get("type") == "tool_use":
            calls.append({"id": b.get("id"), "name": b.get("name"), "args": b.get("input") or {}})
    usage = _usage_for(data, system, messages, tools, text, calls)
    if calls: return {"type": "tool_use", "text": text, "calls": calls, "usage": usage}
    return {"type": "text", "text": text, "usage": usage}

def _call_gemini(key, model, system, messages, tools, thinking=None):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
    body = {"contents": messages}
    if system: body["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        body["tools"] = [{"function_declarations": [
            {"name": t["name"], "description": t.get("description", ""),
             "parameters": t.get("parameters",
                                  {"type": "object", "properties": {}, "required": []})}
            for t in tools]}]
    if thinking and "thinking" in thinking:
        body["generationConfig"] = {"thinkingConfig": {
            "thinkingBudget": thinking["thinking"]["budget_tokens"]}}
    s = _session()
    if not s: raise LLMError("requests not available")
    try:
        r = s.post(url, headers={"Content-Type": "application/json"}, json=body, timeout=180)
    except Exception as e: raise LLMError(f"request failed: {e}")
    if r.status_code != 200: raise LLMError(f"HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    cands = data.get("candidates", [])
    if not cands: raise LLMError("no candidates")
    parts = cands[0].get("content", {}).get("parts", [])
    text = ""; calls = []
    for p in parts:
        if "text" in p: text += p["text"]
        elif "functionCall" in p:
            fc = p["functionCall"]
            calls.append({"id": f"call_{uuid.uuid4().hex[:8]}",
                          "name": fc.get("name"), "args": fc.get("args") or {}})
    usage = _usage_for(data, system, messages, tools, text, calls)
    if calls: return {"type": "tool_use", "text": text, "calls": calls, "usage": usage}
    return {"type": "text", "text": text, "usage": usage}

def call_llm(provider, key, model, system, messages, tools, thinking=None):
    meta = PROVIDERS.get(provider)
    if not meta: raise LLMError(f"unknown provider: {provider}")
    adapter = meta.get("adapter", "openai")
    if adapter == "anthropic":
        return _call_anthropic(key, model, system, messages, tools, thinking)
    if adapter == "gemini":
        return _call_gemini(key, model, system, messages, tools, thinking)
    return _call_openai(key, model, system, messages, tools, meta.get("base_url", ""), thinking)

# EVENT BUS + CONFIRMATION BROKER
# ============================================================================
class EventBus:
    def __init__(self):
        self.events = []; self._id = 0; self._cond = threading.Condition()
    def publish(self, event):
        with self._cond:
            self._id += 1; event["_id"] = self._id
            self.events.append(event)
            if len(self.events) > 3000: self.events = self.events[-1500:]
            self._cond.notify_all()
    def poll(self, since, timeout=25):
        deadline = time.time() + timeout
        with self._cond:
            while True:
                new = [e for e in self.events if e.get("_id", 0) > since]
                if new or time.time() >= deadline: return new, self._id
                remaining = deadline - time.time()
                if remaining <= 0: return [], self._id
                self._cond.wait(timeout=remaining)

class ConfirmationBroker:
    def __init__(self, bus):
        self.bus = bus; self.pending = {}; self._lock = threading.Lock()
        self._counter = 0; self.auto_yes = False
    def _next_id(self):
        with self._lock:
            self._counter += 1
            return f"c{self._counter}_{uuid.uuid4().hex[:6]}"
    def ask(self, title, message, timeout=180):
        if self.auto_yes: return True
        rid = self._next_id(); ev = threading.Event()
        with self._lock: self.pending[rid] = {"event": ev, "value": False}
        self.bus.publish({"type": "confirm_request", "req_id": rid,
                          "kind": "yesno", "title": title, "message": message})
        ev.wait(timeout=timeout)
        with self._lock: r = self.pending.pop(rid, {})
        return bool(r.get("value", False))
    def ask_input(self, title, message, default="", timeout=300):
        if self.auto_yes: return default or ""
        rid = self._next_id(); ev = threading.Event()
        with self._lock: self.pending[rid] = {"event": ev, "value": None}
        self.bus.publish({"type": "confirm_request", "req_id": rid,
                          "kind": "input", "title": title, "message": message, "default": default})
        ev.wait(timeout=timeout)
        with self._lock: r = self.pending.pop(rid, {})
        return r.get("value") or ""
    def ask_choice(self, title, message, options, timeout=300):
        if self.auto_yes: return options[0] if options else None
        rid = self._next_id(); ev = threading.Event()
        with self._lock: self.pending[rid] = {"event": ev, "value": None}
        self.bus.publish({"type": "confirm_request", "req_id": rid,
                          "kind": "choice", "title": title, "message": message, "options": options})
        ev.wait(timeout=timeout)
        with self._lock: r = self.pending.pop(rid, {})
        return r.get("value")
    def answer(self, req_id, value):
        with self._lock:
            p = self.pending.get(req_id)
            if p: p["value"] = value; p["event"].set(); return True
        return False

class AgentManager:
    def __init__(self, device, bus, confirm, plugins, learnings, attachments, mcp):
        self.device = device; self.bus = bus; self.confirm = confirm
        self.plugins = plugins; self.learnings = learnings
        self.attachments = attachments; self.mcp = mcp
        self.sessions = SessionStore(); self.history = HistoryStore()
        self.schedules = ScheduleStore()
        self.settings = {}; self.agents = {}
        self._cancel = None; self._last_agent_name = "Android Auto-Pilot"
        self._last_run_incomplete = False
        self._subagent_lock = threading.Lock(); self._subagents = {}
        self.tokens = TokenTracker()
        self._load()

    def _load(self):
        if os.path.exists(SETTINGS_FILE):
            try: self.settings = json.load(open(SETTINGS_FILE, encoding="utf-8"))
            except Exception: self.settings = {}
        for k, v in [("keys", {}), ("auto_confirm", False), ("max_rounds", 40),
                     ("long_term_max_rounds", 200), ("supervisor", True), ("dry_run", False),
                     ("brain_improvements", True), ("adaptive_thinking", True),
                     ("super_strict", False), ("token_meter", True), ("plan_mode", True),
                     ("thinking_effort", "auto"), ("max_subagents", 5),
                     ("default_provider", ""), ("default_model", ""),
                     ("voice", {"voice_enabled": True, "stt_lang": "en-US",
                                "tts_lang": "en-US", "tts_rate": 1.0,
                                "tts_pitch": 1.0, "tts_voice": "",
                                "auto_speak": True, "summary_threshold": 280})]:
            self.settings.setdefault(k, v)
        self.agents = self._default_agents()

    def save_settings(self):
        atomic_write_json(SETTINGS_FILE, self.settings, mode=0o600)

    def _provider_has_key(self, provider):
        """True if we have a usable key for this provider (env var or saved)."""
        env = PROVIDERS.get(provider, {}).get("key_env")
        if env and os.getenv(env): return True
        keys = self.settings.get("keys") or {}
        return bool(keys.get(provider))

    def _providers_with_keys(self):
        """Providers that have a key, in PROVIDERS dict order."""
        return [p for p in PROVIDERS if self._provider_has_key(p)]

    def get_default_provider(self):
        """Effective default provider.

        Priority:
          1. Explicit user choice (settings.default_provider) if it has a key
          2. Auto-pick: first provider that has a key (env var or saved)
          3. Explicit choice even without a key (so UI shows something)
          4. "openai" as last resort
        """
        chosen = (self.settings.get("default_provider") or "").strip()
        if chosen in PROVIDERS and self._provider_has_key(chosen):
            return chosen
        for p in self._providers_with_keys():
            return p
        if chosen in PROVIDERS:
            return chosen
        return "openai"

    def get_default_model(self, provider=None):
        """Effective default model.

        Any non-empty string stored in settings.default_model is honoured as-is
        (allows custom/newer models not in the preset PROVIDERS list). Falls back
        to the provider's preset default only when the setting is empty.
        """
        p = provider or self.get_default_provider()
        m = (self.settings.get("default_model") or "").strip()
        if m:
            return m
        return PROVIDERS.get(p, {}).get("default_model", "gpt-4o-mini")

    def apply_defaults_to_agents(self):
        """Rebuild the built-in agents using the current effective provider/model."""
        self.agents = self._default_agents()

    def _default_agents(self):
        dp = self.get_default_provider()
        dm = self.get_default_model(dp)
        vision_models = PROVIDERS.get(dp, {}).get("vision_models", [])
        if dm in vision_models:
            vm = dm
        elif vision_models:
            vm = vision_models[0]
        else:
            vm = dm
        return {
            "Android Auto-Pilot": {"provider": dp, "model": dm,
                                    "system_prompt": SYSTEM_PROMPT,
                                    "description": "Full Android control"},
            "Vision": {"provider": dp, "model": vm,
                        "system_prompt": VISION_PROMPT,
                        "description": "Android agent with vision"},
            "Communications": {"provider": dp, "model": dm,
                                "system_prompt": COMMS_PROMPT,
                                "description": "SMS, WhatsApp, email, calls"},
        }

    def get_agent_names(self): return sorted(self.agents.keys())

    def resolve_key(self, provider):
        env = PROVIDERS.get(provider, {}).get("key_env")
        if env and os.getenv(env): return os.getenv(env) or ""
        return (self.settings.get("keys") or {}).get(provider, "") or ""

    def _ui(self, kind, payload):
        self.bus.publish({"type": "agent_event", "kind": kind, "payload": payload})

    def cancel_current(self):
        if self._cancel: self._cancel.cancel()

    def run_agent(self, name, user_input, callback, long_term=False):
        agent = self.agents.get(name)
        if not agent:
            self.bus.publish({"type": "final_output",
                              "text": f"✕ Agent '{name}' not found."})
            callback(f"Agent '{name}' not found.")
            return

        self._last_agent_name = name
        cancel = CancelToken()
        self._cancel = cancel
        self.bus.publish({"type": "run_start"})

        def worker():
            out = ""; ok = False
            try:
                out, ok = self._run_agentic(name, agent, user_input, cancel, long_term)
            except TaskCancelled:
                out = "✕ Stopped by user."
            except Exception as e:
                logging.exception("agent run error")
                out = f"✕ {type(e).__name__}: {e}"
            try:
                self.history.add(name, user_input, ok)
            except Exception as e:
                logging.warning(f"history add: {e}")
            self._cancel = None
            try:
                if out:
                    self.bus.publish({"type": "final_output", "text": out})
            except Exception as e:
                logging.warning(f"final_output publish: {e}")
            try:
                self.bus.publish({"type": "run_end", "success": ok,
                                  "incomplete": self._last_run_incomplete,
                                  "tokens": self.tokens.snapshot()})
            except Exception as e:
                logging.warning(f"run_end publish: {e}")
            try:
                callback(out)
            except Exception as e:
                logging.warning(f"callback: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def _run_agentic(self, name, agent, user_input, cancel, long_term):
        provider = agent.get("provider", "openai")
        model = agent.get("model", "gpt-4o-mini")
        key = self.resolve_key(provider)
        if not key:
            return (f"⚠ No API key for '{provider}'. Open Settings → API Keys, "
                    f"or export {PROVIDERS.get(provider, {}).get('key_env', '')}."), False

        adapter = PROVIDERS.get(provider, {}).get("adapter", "openai")
        vision_ok = model in PROVIDERS.get(provider, {}).get("vision_models", [])
        tools = list(ANDROID_TOOLS) + self.plugins.schemas()
        try:
            tools += self.mcp.tool_schemas()
        except Exception as e:
            logging.warning(f"mcp tool schemas: {e}")
        if not vision_ok:
            tools = [t for t in tools if t["name"] not in ("see_screen", "view_image", "view_attachment")]
        max_rounds = (int(self.settings.get("long_term_max_rounds", 200))
                      if long_term else int(self.settings.get("max_rounds", 40)))
        effort = self._compute_thinking_effort(user_input)
        thinking_params = _build_thinking_params(provider, model, effort) if effort != "off" else None
        if self.settings.get("super_strict", False):
            # Super Strict: maximum reasoning effort and room to finish the job
            effort = "high"
            thinking_params = _build_thinking_params(provider, model, effort)
            if not long_term:
                max_rounds = max(max_rounds, 60)

        env = {"mode": self.device.mode, "device": self.device.info,
               "termux": _is_termux(), "vision": vision_ok,
               "tools_count": len(tools), "thinking_effort": effort}
        plan_required = bool(self.settings.get("plan_mode", True) and
                             (self._needs_plan(user_input) or
                              self.settings.get("super_strict", False)))
        system = agent.get("system_prompt", SYSTEM_PROMPT) + PROOF_PROMPT
        if plan_required:
            system += PLAN_PROMPT
        if self.settings.get("super_strict", False):
            system += SUPER_STRICT_PROMPT
        system += "\n\n# Current environment\n" + json.dumps(env, indent=2)
        if long_term:
            system += f"\n\nLong-term mode: up to {max_rounds} rounds. Verify thoroughly."

        if self.settings.get("brain_improvements", True):
            similar = self.learnings.find_similar(name, user_input)
            if similar:
                hints = "\n\n# Previously successful approaches (learned)\n"
                for s in similar:
                    tools_used = ", ".join(t.get("name", "?") for t in s.get("tools", [])[:10])
                    hints += f"- Similar task: {s.get('input', '')[:100]}\n"
                    hints += f"  Tools that worked: {tools_used}\n"
                    hints += f"  Outcome: {s.get('summary', '')[:200]}\n"
                system += hints

        ses = self.sessions.current()
        if ses and ses.attachments:
            att_lines = []
            for aid in ses.attachments[-10:]:
                meta = self.attachments.get(aid)
                if meta:
                    att_lines.append(f"- id={aid}, name={meta['name']}, size={meta['size']}, mime={meta['mime']}")
            if att_lines:
                system += ("\n\n# Attached files in this session\n"
                           "Use read_attachment(id) for text, view_attachment(id) for images:\n"
                           + "\n".join(att_lines))

        history = []
        if ses:
            history = [m for m in ses.messages[-30:] if m.get("role") in ("user", "assistant")]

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
            return (f"🧪 DRY RUN — no execution.\nAgent: {name} · Model: {provider}/{model}\n"
                    f"Mode: {self.device.mode} · Tools: {len(tools)} · "
                    f"Vision: {vision_ok} · Effort: {effort}\nRound budget: {max_rounds}"), True

        ctx = {"provider": provider, "model": model, "plan": TaskPlan(),
               "plan_required": plan_required,
               "super_strict": bool(self.settings.get("super_strict", False))}
        completed_sigs = set(); fail_streak = {}
        pending_mutations = 0; supervisor_done = False
        gate_blocks = 0; text_pushbacks = 0
        last_text = ""; tool_sequence = []
        self._last_run_incomplete = False
        try:
            self._ui("tokens", self.tokens.start_run(provider, model))
        except Exception as e:
            logging.warning(f"token meter start: {e}")

        for round_num in range(max_rounds):
            if cancel.is_cancelled(): raise TaskCancelled()

            if max_rounds > 15 and round_num in (max_rounds - 10, max_rounds - 5):
                nudge = (f"Round {round_num + 1}/{max_rounds}. Wrap up soon. "
                         f"Call task_complete with what you have, or ask_user if blocked.")
                if adapter == "anthropic" and messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), list):
                    messages[-1]["content"].append({"type": "text", "text": nudge})
                elif adapter == "gemini" and messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("parts"), list):
                    messages[-1]["parts"].append({"text": nudge})
                else:
                    messages.append({"role": "user", "content": nudge})

            self._ui("phase", f"Thinking (round {round_num + 1}/{max_rounds}) · effort={effort}")

            try:
                resp = call_llm(provider, key, model, system, messages, tools, thinking_params)
            except LLMError as e:
                self._last_run_incomplete = True
                self._record_session(name, user_input, f"✕ LLM error: {e}")
                return f"✕ LLM error: {e}", False

            # --- real-time token burner: metered on every round-trip ---
            try:
                self._ui("tokens", self.tokens.add(provider, model, resp.get("usage")))
            except Exception as e:
                logging.warning(f"token meter add: {e}")

            text = resp.get("text")
            if text:
                last_text = text
                if not ctx.get("super_strict"):
                    self._ui("stream", text)

            if resp["type"] == "text":
                block = self._completion_block(ctx, pending_mutations, supervisor_done)
                if block and text_pushbacks < 4:
                    # Supervisor refuses a premature "done" — push it back to work.
                    text_pushbacks += 1
                    if "not verified" in block.lower():
                        supervisor_done = True
                    self._append_assistant_text(messages, adapter, text or "")
                    self._append_user_text(messages, adapter,
                        block + "\n\nContinue working with tool calls now. Do not answer "
                                "with text until every step is executed and verified.")
                    self._ui("phase", f"Supervisor rejected premature finish (#{text_pushbacks})")
                    continue
                if block:
                    # Still blocked after 4 push-backs — never report this as success.
                    self._last_run_incomplete = True
                    summary = ((text or "(model returned no text)")
                               + "\n\n⚠ NOT VERIFIED — " + block.split("\n")[0])
                    self._record_session(name, user_input, summary)
                    return summary, False
                summary = text or "(model returned no text)"
                self._last_run_incomplete = False
                self._record_session(name, user_input, summary)
                if self.settings.get("brain_improvements", True) and tool_sequence:
                    self.learnings.record_success(name, user_input, tool_sequence, summary)
                return summary, True

            if adapter == "openai":
                messages.append({"role": "assistant", "content": text or "",
                                  "tool_calls": [{"id": c["id"], "type": "function",
                                                  "function": {"name": c["name"],
                                                               "arguments": json.dumps(c["args"])}}
                                                 for c in resp["calls"]]})
            elif adapter == "anthropic":
                blocks = []
                if text: blocks.append({"type": "text", "text": text})
                for c in resp["calls"]:
                    blocks.append({"type": "tool_use", "id": c["id"],
                                    "name": c["name"], "input": c["args"]})
                messages.append({"role": "assistant", "content": blocks})
            elif adapter == "gemini":
                parts = []
                if text: parts.append({"text": text})
                for c in resp["calls"]:
                    parts.append({"functionCall": {"name": c["name"], "args": c["args"]}})
                messages.append({"role": "model", "parts": parts})

            pending_vision = []

            for call in resp["calls"]:
                cname = call["name"]; cargs = call["args"] or {}
                self._ui("step", (round_num + 1, max_rounds,
                                   f"{cname}({_short_args(cargs)})", "running"))

                if cname == "task_complete":
                    block = self._completion_block(ctx, pending_mutations, supervisor_done)
                    if block:
                        gate_blocks += 1
                        if "not verified" in block.lower():
                            supervisor_done = True     # warn once about unverified mutations
                        if gate_blocks <= 6:
                            self._ui("phase", f"Supervisor blocked task_complete (#{gate_blocks})")
                            self._append_tool_result(messages, adapter, call, block)
                            continue
                        # Blocked 6 times — never report this as success.
                        self._last_run_incomplete = True
                        summary = ("⚠ INCOMPLETE — supervisor refused task_complete.\n"
                                   + block + "\n\nModel claimed: "
                                   + str(cargs.get("summary", ""))[:400])
                        self._record_session(name, user_input, summary)
                        return summary, False
                    summary = cargs.get("summary", text or "Task complete.")
                    self._last_run_incomplete = False
                    self._record_session(name, user_input, summary)
                    if self.settings.get("brain_improvements", True) and tool_sequence:
                        self.learnings.record_success(name, user_input, tool_sequence, summary)
                    return summary, True

                if cname == "ask_user":
                    q = cargs.get("question", "Please clarify.")
                    ans = self.confirm.ask_input("ARIA needs input", q)
                    self._append_tool_result(messages, adapter, call, f"User replied: {ans}")
                    continue

                sig = (cname, json.dumps(cargs, sort_keys=True))
                if sig in completed_sigs:
                    self._append_tool_result(messages, adapter, call,
                                              "Already completed — avoid repeating identical calls.")
                    continue

                ok, out = self._dispatch_tool(call, cancel, ctx)
                tool_sequence.append({"name": cname, "args": cargs, "ok": ok})

                if ok and isinstance(out, dict) and "_vision" in out:
                    v = out["_vision"]
                    self._ui("step", (round_num + 1, max_rounds, cname, "ok"))
                    if adapter == "openai":
                        messages.append({"role": "tool", "tool_call_id": call["id"],
                                          "content": v.get("summary", "Image captured")})
                        pending_vision.append(v)
                    else:
                        self._append_tool_result(messages, adapter, call, out)
                    if pending_mutations > 0 and cname in ("see_screen", "screenshot", "view_attachment"):
                        pending_mutations = 0
                    continue

                if ok and isinstance(out, dict) and "_visual" in out:
                    v = out["_visual"]
                    self.bus.publish({"type": "visual", "data": v})
                    self._ui("step", (round_num + 1, max_rounds, cname, "ok"))
                    summary_line = v.get("title", v.get("type", "visualization")) + f" rendered — id={v.get('id', '')}"
                    self._append_tool_result(messages, adapter, call, summary_line)
                    completed_sigs.add(sig)
                    continue

                self._ui("step", (round_num + 1, max_rounds, cname,
                                   "ok" if ok else "fail"))

                if ok:
                    fail_streak.pop(cname, None); completed_sigs.add(sig)
                    if cname in MUTATING_TOOLS: pending_mutations += 1
                    if self._is_verification(cname, cargs):
                        pending_mutations = 0
                        ctx["last_verify_ts"] = time.time()
                else:
                    entry = fail_streak.setdefault(cname, {"count": 0, "last": None})
                    sig_s = json.dumps(cargs, sort_keys=True)
                    if entry["last"] != sig_s:
                        entry["count"] += 1; entry["last"] = sig_s
                    if entry["count"] >= 3:
                        fail_streak.pop(cname, None); completed_sigs.add(sig)
                        self._append_tool_result(messages, adapter, call,
                            f"⚠ Circuit breaker: '{cname}' failed 3 times. Change strategy — "
                            f"use a DIFFERENT tool or a different approach.")
                        continue
                    if entry["count"] == 2:
                        self._append_tool_result(messages, adapter, call,
                            f"ERROR: {out}\n⚠ That approach failed twice. Try an alternative now: "
                            f"a different tool, different arguments, or split the step.")
                        continue

                self._append_tool_result(messages, adapter, call, out if ok else f"ERROR: {out}")

            if pending_vision and adapter == "openai":
                content = [{"type": "text", "text": "Attached images:"}]
                for v in pending_vision:
                    content.append({"type": "image_url",
                                    "image_url": {"url": f"data:{v['mime']};base64,{v['b64']}"}})
                messages.append({"role": "user", "content": content})

        self._last_run_incomplete = True
        if last_text.strip():
            summary = last_text.strip() + f"\n\n_Stopped at max rounds ({max_rounds})._"
            self._record_session(name, user_input, summary)
            return summary, True
        summary = f"✕ Reached {max_rounds} rounds without task_complete."
        self._record_session(name, user_input, summary)
        return summary, False

    def _compute_thinking_effort(self, user_input):
        if self.settings.get("super_strict", False):
            return "high"
        if not self.settings.get("adaptive_thinking", True):
            eff = self.settings.get("thinking_effort", "auto")
            return "off" if eff == "off" else eff
        eff = self.settings.get("thinking_effort", "auto")
        if eff != "auto": return eff
        words = len(re.findall(r"\w+", user_input))
        complex_hints = ["plan", "design", "architect", "analyze", "debug",
                         "research", "explain", "compare", "optimize", "refactor"]
        simple_hints = ["hi", "hello", "thanks", "ok", "yes", "no", "screenshot"]
        low = user_input.lower().strip()
        if any(h in low for h in simple_hints) and words < 5: return "low"
        if any(h in low for h in complex_hints) or words > 30: return "high"
        if words > 12: return "medium"
        return "low"

    @staticmethod
    def _needs_plan(user_input):
        """True when the request is a real task rather than a one-shot command or chat."""
        t = (user_input or "").strip().lower()
        if not t or len(t) > 4000:
            return False
        if t in ("hi", "hello", "hey", "thanks", "thank you", "ok", "okay", "yes", "no", "yo"):
            return False
        words = re.findall(r"\w+", t)
        action_words = ("open", "launch", "create", "write", "build", "fix", "install",
                        "remove", "delete", "make", "set", "move", "copy", "rename", "send",
                        "draft", "add", "update", "change", "edit", "run", "download",
                        "upload", "save", "organize", "sort", "find", "search", "check",
                        "verify", "test", "debug", "configure", "schedule", "convert",
                        "extract", "summarize", "compare", "analyze", "plan", "research",
                        "backup", "clean", "compile", "deploy", "refactor", "optimize")
        if any(w in t for w in (" and ", " then ", ",", " after ", "->", "→")) and \
                any(a in t for a in action_words):
            return True
        if any(t.startswith(a) or f" {a}" in t for a in action_words):
            return len(words) >= 4
        return len(words) >= 12

    def _completion_block(self, ctx, pending_mutations, supervisor_done=False):
        """Return a rejection message when the run cannot honestly be declared done.
        None means completion is allowed."""
        if not (self.settings.get("supervisor", True) or
                self.settings.get("super_strict", False)):
            return None
        if pending_mutations > 0 and not supervisor_done:
            return (f"Supervisor: {pending_mutations} mutating action(s) were NOT verified. "
                    f"Proof before claims — re-read the real state with a read-only tool "
                    f"(screenshot, ui_dump, read_screen, read_file, list_dir, shell ls/cat) "
                    f"before declaring done.")
        plan = ctx.get("plan")
        if plan is not None and plan.steps and not plan.resolved():
            pend = plan.pending()
            lines = "; ".join(f"{s['id']}. {s['text']} [{s['status']}]" for s in pend[:8])
            return (f"Supervisor: the task plan is NOT complete — {len(pend)} step(s) "
                    f"unfinished: {lines}. Finish and verify them, or update the plan "
                    f"with update_step (status failed + the reason) if a step is impossible.")
        if ctx.get("plan_required") and (plan is None or not plan.steps):
            return ("Supervisor: no plan exists for this task. Call plan_task(goal, steps) "
                    "first, then execute and verify each step.")
        return None

    @staticmethod
    def _is_verification(cname, cargs):
        """True when a successful call re-read real state (proof, not assumption)."""
        if cname in VERIFY_TOOLS or cname.startswith("verify_") or cname.startswith("assert_"):
            return True
        if cname == "shell" and shell_verifies((cargs or {}).get("command", "")):
            return True
        return False

    @staticmethod
    def _append_assistant_text(messages, adapter, text):
        if adapter == "anthropic":
            messages.append({"role": "assistant", "content": [{"type": "text", "text": text}]})
        elif adapter == "gemini":
            messages.append({"role": "model", "parts": [{"text": text}]})
        else:
            messages.append({"role": "assistant", "content": text})

    @staticmethod
    def _append_user_text(messages, adapter, text):
        if adapter == "anthropic":
            messages.append({"role": "user", "content": [{"type": "text", "text": text}]})
        elif adapter == "gemini":
            messages.append({"role": "user", "parts": [{"text": text}]})
        else:
            messages.append({"role": "user", "content": text})

    def _record_session(self, name, user_input, reply):
        ses = self.sessions.current()
        if not ses: return
        ses.last_run_incomplete = bool(getattr(self, "_last_run_incomplete", False))
        ses.add("user", user_input); ses.add("assistant", reply)
        if not ses.agent: ses.agent = name
        if ses.title in ("", "New chat", "Main"):
            t = " ".join(str(user_input).split())[:50]
            if t: ses.title = t
        self.sessions.save()

    def _dispatch_tool(self, call, cancel, ctx):
        name = call["name"]; args = call.get("args") or {}
        if name == "shell":
            cmd = str(args.get("command", ""))
            if DESTRUCTIVE_SHELL_RE.search(cmd) and not self.confirm.auto_yes:
                if not self.confirm.ask("Confirm destructive command",
                                         f"About to run:\n\n{cmd[:400]}\n\nProceed?"):
                    return False, "denied by user"
        elif name in PRIVILEGED_TOOLS and not self.confirm.auto_yes:
            preview = json.dumps(args, default=str)[:300]
            if not self.confirm.ask(f"Confirm {name}", f"{name}\n{preview}\n\nProceed?"):
                return False, "denied by user"
        elif name in MUTATING_TOOLS and not self.confirm.auto_yes:
            preview = json.dumps(args, default=str)[:300]
            if not self.confirm.ask(f"Confirm {name}", f"{name}({preview})\n\nProceed?"):
                return False, "denied by user"

        if name in self.plugins.by_name:
            ok, out = self.plugins.call(name, args)
        elif name.startswith("mcp_"):
            ok, out = self.mcp.call_tool(name, args)
        else:
            ok, out = self._core_tool(name, args, cancel, ctx)

        if name in PRIVILEGED_TOOLS or name in ("shell", "write_plugin"):
            AuditLog.write(name, args, ok, str(out)[:200])
        return ok, out

    def _core_tool(self, name, args, cancel, ctx):
        d = self.device

        if name == "plan_task":
            plan = (ctx or {}).get("plan")
            if plan is None:
                plan = TaskPlan()
                if isinstance(ctx, dict): ctx["plan"] = plan
            goal = str(args.get("goal", "") or "").strip()
            steps = args.get("steps") or []
            if isinstance(steps, str):
                steps = [s.strip() for s in steps.split("\n") if s.strip()]
            steps = [s for s in steps if str(s).strip()]
            if not goal:
                return False, "goal is required"
            if not steps:
                return False, "steps must be a non-empty list of concrete, verifiable steps"
            plan.goal = goal
            plan.steps = []
            for s in steps:
                plan.add(s)
            return True, "Plan created.\n" + plan.render()
        if name == "update_step":
            plan = (ctx or {}).get("plan")
            if plan is None or not plan.steps:
                return False, "no plan exists yet — call plan_task first"
            ok, msg = plan.update(args.get("id"), args.get("status"), args.get("evidence", ""))
            return (ok, msg + "\n" + plan.render()) if ok else (False, msg)
        if name == "get_plan":
            plan = (ctx or {}).get("plan")
            if plan is None or not plan.steps:
                return True, "No plan yet — call plan_task(goal, steps)."
            return True, plan.render()

        if name == "shell": return d.shell(args.get("command", ""), timeout=int(args.get("timeout", 30)))
        if name == "device_info":
            info = dict(d.info); info["mode"] = d.mode; info["termux"] = _is_termux()
            ok, bat = d.shell("dumpsys battery | grep level")
            if ok: info["battery"] = bat.strip()
            ok, storage = d.shell("df -h /data 2>/dev/null | tail -1")
            if ok: info["storage"] = storage.strip()
            return True, json.dumps(info, indent=2)
        if name == "battery_status": return d.shell("dumpsys battery")
        if name == "wifi_status":
            if _which("termux-wifi-connectioninfo"):
                r = subprocess.run(["termux-wifi-connectioninfo"], capture_output=True, text=True, timeout=10)
                return r.returncode == 0, r.stdout[:2000]
            return d.shell("dumpsys wifi | head -40")
        if name == "screen_size":
            w, h = d.screen_size(); return True, f"{w}x{h}"
        if name == "screenshot":
            path = args.get("path") or os.path.expanduser(f"~/aria_screenshot_{int(time.time())}.png")
            data = d.screenshot_bytes()
            if not data: return False, "screenshot failed"
            try:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "wb") as f: f.write(data)
                return True, f"screenshot: {path} ({len(data)} bytes)"
            except Exception as e: return False, str(e)
        if name == "see_screen":
            vision_ok = ctx.get("model") in PROVIDERS.get(ctx.get("provider", ""), {}).get("vision_models", [])
            if not vision_ok:
                return False, f"Model '{ctx.get('model')}' doesn't support vision."
            data = d.screenshot_bytes()
            if not data: return False, "screenshot failed"
            try:
                b64, mime = _encode_image(data, int(args.get("max_width", 1024)))
                return True, {"_vision": {"b64": b64, "mime": mime, "summary": "Screen captured"}}
            except Exception as e: return False, str(e)
        if name == "view_image":
            vision_ok = ctx.get("model") in PROVIDERS.get(ctx.get("provider", ""), {}).get("vision_models", [])
            if not vision_ok: return False, "Vision not supported by this model"
            path = os.path.expanduser(args.get("path", ""))
            if not os.path.exists(path): return False, f"file not found: {path}"
            try:
                data = open(path, "rb").read()
                b64, mime = _encode_image(data, int(args.get("max_width", 1024)))
                return True, {"_vision": {"b64": b64, "mime": mime, "summary": f"Image: {path}"}}
            except Exception as e: return False, str(e)
        if name == "ui_dump":
            xml = d.ui_dump()
            if not xml: return False, "ui_dump returned nothing"
            return True, xml[:8000]
        if name == "read_screen":
            xml = d.ui_dump()
            if not xml: return False, "ui_dump failed"
            try:
                root = ET.fromstring(xml); texts = []
                for n in root.iter("node"):
                    t = (n.attrib.get("text", "") or "").strip()
                    if t: texts.append(t)
                return True, "\n".join(texts) or "(no text on screen)"
            except Exception as e: return False, str(e)
        if name == "find_element":
            matches = d.find_elements(text=args.get("text"), resource_id=args.get("resource_id"),
                                       class_name=args.get("class_name"))
            if not matches: return False, "no matches"
            return True, json.dumps([{"text": m["text"], "resource_id": m["resource_id"],
                                       "class": m["class"], "center": list(m["center"]),
                                       "bounds": list(m["bounds"]), "clickable": m["clickable"]}
                                      for m in matches[:20]], indent=2)
        if name == "wait_for_element":
            text = args["text"]; timeout = int(args.get("timeout", 15))
            deadline = time.time() + timeout
            while time.time() < deadline:
                matches = d.find_elements(text=text)
                if matches: return True, f"found at {matches[0]['center']}"
                time.sleep(0.5)
            return False, f"'{text}' not found within {timeout}s"
        if name == "tap": return d.tap(args["x"], args["y"])
        if name == "swipe":
            return d.swipe(args["x1"], args["y1"], args["x2"], args["y2"], int(args.get("duration", 300)))
        if name == "scroll":
            w, h = d.screen_size(); cx, cy = w // 2, h // 2
            amt = int(args.get("amount", 600)); dn = args["direction"]
            if dn == "down": return d.swipe(cx, cy + amt // 2, cx, cy - amt // 2, 400)
            if dn == "up": return d.swipe(cx, cy - amt // 2, cx, cy + amt // 2, 400)
            if dn == "right": return d.swipe(cx + amt // 2, cy, cx - amt // 2, cy, 400)
            if dn == "left": return d.swipe(cx - amt // 2, cy, cx + amt // 2, cy, 400)
            return False, f"unknown direction: {dn}"
        if name == "long_press":
            return d.swipe(args["x"], args["y"], args["x"], args["y"], 1000)
        if name == "type_text": return d.type_text(args["text"])
        if name == "press_key":
            k = args["key"]
            code = int(k) if str(k).isdigit() else KEYCODES.get(str(k).lower())
            if code is None: return False, f"unknown key: {k}"
            return d.press_key(code)
        if name == "home": return d.press_key(3)
        if name == "back": return d.press_key(4)
        if name == "recents": return d.press_key(187)
        if name == "wake_screen": return d.press_key(224)
        if name == "lock_screen": return d.press_key(223)
        if name == "unlock_screen":
            d.press_key(224); time.sleep(0.3)
            w, h = d.screen_size(); d.swipe(w // 2, h * 3 // 4, w // 2, h // 4, 300)
            if args.get("pin"): time.sleep(0.5); d.type_text(str(args["pin"])); d.press_key(66)
            return True, "unlock sequence sent"
        if name == "click_text":
            timeout = int(args.get("timeout", 5)); deadline = time.time() + timeout
            while time.time() < deadline:
                ok, out = d.click_element(text=args["text"], index=int(args.get("index", 0)))
                if ok: return True, out
                time.sleep(0.4)
            return False, f"'{args['text']}' not found"
        if name == "click_element":
            return d.click_element(resource_id=args.get("resource_id"),
                                    class_name=args.get("class_name"),
                                    index=int(args.get("index", 0)))
        if name == "launch_app": return d.launch_app(args["package"], args.get("activity"))
        if name == "list_apps":
            pkgs = d.list_packages()
            return True, f"{len(pkgs)} packages:\n" + "\n".join(pkgs[:200])
        if name == "force_stop": return d.force_stop(args["package"])
        if name == "install_app":
            path = os.path.expanduser(args["path"])
            if not os.path.exists(path): return False, f"not found: {path}"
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
        if name == "clear_app_data": return d.shell(f"pm clear {args['package']}")
        if name == "send_sms":
            num, msg = str(args["number"]), str(args["message"])
            if _which("termux-sms-send"):
                r = subprocess.run(["termux-sms-send", "-n", num, msg],
                                    capture_output=True, text=True, timeout=20)
                return r.returncode == 0, (r.stdout + r.stderr).strip()
            q = "'" + f"sms:{num}?body={msg}".replace("'", "'\\''") + "'"
            return d.shell(f"am start -a android.intent.action.SENDTO -d {q}")
        if name == "send_whatsapp":
            msg = args["message"]; contact = args.get("contact")
            if contact:
                d.launch_app("com.whatsapp"); time.sleep(2)
                d.press_key(84); time.sleep(0.5); d.type_text(contact)
                time.sleep(1); d.press_key(66); time.sleep(1); d.type_text(msg)
                return True, f"WhatsApp open with '{contact}' — message typed."
            q = "'" + msg.replace("'", "'\\''") + "'"
            return d.shell(f"am start -a android.intent.action.SEND -t text/plain "
                           f"--es android.intent.extra.TEXT {q} -p com.whatsapp")
        if name == "send_email":
            to, subj, body = args["to"], args.get("subject", ""), args.get("body", "")
            url = f"mailto:{to}?subject={subj}&body={body}"
            q = "'" + url.replace("'", "'\\''") + "'"
            return d.shell(f"am start -a android.intent.action.SENDTO -d {q}")
        if name == "call_number":
            q = "'" + f"tel:{args['number']}".replace("'", "'\\''") + "'"
            return d.shell(f"am start -a android.intent.action.DIAL -d {q}")
        if name == "share_text":
            q = "'" + args["text"].replace("'", "'\\''") + "'"
            return d.shell(f"am start -a android.intent.action.SEND -t text/plain "
                           f"--es android.intent.extra.TEXT {q}")
        if name == "brightness_get":
            ok, out = d.shell("settings get system screen_brightness")
            return ok, out.strip()
        if name == "brightness_set":
            return d.shell(f"settings put system screen_brightness {max(0, min(255, int(args['level'])))}")
        if name == "volume_set": return d.shell(f"media volume --set {int(args['level'])}")
        if name == "wifi_toggle":
            return d.shell(f"svc wifi {'enable' if args['on'] else 'disable'}")
        if name == "airplane_toggle":
            on = 1 if args["on"] else 0
            d.shell(f"settings put global airplane_mode_on {on}")
            d.shell(f"am broadcast -a android.intent.action.AIRPLANE_MODE --ez state {str(bool(args['on'])).lower()}")
            return True, f"airplane mode {'on' if on else 'off'}"
        if name == "reboot":
            mode = args.get("mode", "normal")
            if d.mode == "adb":
                cmd = ["adb", "-s", d.serial, "reboot"]
                if mode != "normal": cmd.append(mode)
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                return r.returncode == 0, (r.stdout + r.stderr).strip()
            if mode == "normal": return d.shell("reboot")
            if mode == "recovery": return d.shell("reboot recovery")
            if mode == "bootloader": return d.shell("reboot bootloader")
            return False, f"unknown mode: {mode}"
        if name == "clipboard_get":
            if _which("termux-clipboard-get"):
                r = subprocess.run(["termux-clipboard-get"], capture_output=True, text=True, timeout=10)
                return r.returncode == 0, r.stdout
            return False, "termux-api not installed"
        if name == "clipboard_set":
            if _which("termux-clipboard-set"):
                r = subprocess.run(["termux-clipboard-set", args["text"]], capture_output=True, text=True, timeout=10)
                return r.returncode == 0, "clipboard set"
            return False, "termux-api not installed"
        if name == "notify":
            if _which("termux-notification"):
                r = subprocess.run(["termux-notification", "--title", args.get("title", "ARIA"),
                                     "--content", args["text"]], capture_output=True, text=True, timeout=10)
                return r.returncode == 0, "notification shown"
            return False, "termux-api not installed"
        if name == "toast":
            if _which("termux-toast"):
                r = subprocess.run(["termux-toast", args["text"]], capture_output=True, text=True, timeout=10)
                return r.returncode == 0, "toast shown"
            return False, "termux-api not installed"
        if name == "tts_speak":
            if _which("termux-tts-speak"):
                r = subprocess.run(["termux-tts-speak", args["text"]], capture_output=True, text=True, timeout=30)
                return r.returncode == 0, "spoken"
            return False, "termux-api not installed"
        if name == "vibrate":
            if _which("termux-vibrate"):
                r = subprocess.run(["termux-vibrate", "-d", str(int(args.get("duration", 500)))],
                                    capture_output=True, text=True, timeout=10)
                return r.returncode == 0, "vibrated"
            return False, "termux-api not installed"
        if name == "read_file":
            try:
                path = os.path.expanduser(args["path"])
                data = open(path, encoding="utf-8", errors="replace").read()
                mc = int(args.get("max_chars", 8000))
                return True, data[:mc] + ("…" if len(data) > mc else "")
            except Exception as e: return False, str(e)
        if name == "write_file":
            try:
                path = os.path.expanduser(args["path"])
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "w", encoding="utf-8") as f: f.write(args.get("content", ""))
                return True, f"wrote {len(args.get('content', ''))} chars to {path}"
            except Exception as e: return False, str(e)
        if name == "list_dir":
            try:
                path = os.path.expanduser(args.get("path", "~"))
                entries = []
                for e in sorted(os.listdir(path))[:200]:
                    p = os.path.join(path, e)
                    tag = "DIR " if os.path.isdir(p) else "    "
                    try: sz = os.path.getsize(p) if os.path.isfile(p) else 0
                    except Exception: sz = 0
                    entries.append(f"{tag}{sz:>10} {e}")
                return True, "\n".join(entries)
            except Exception as e: return False, str(e)
        if name == "search_files":
            import glob as _glob
            try:
                path = os.path.expanduser(args["path"])
                matches = _glob.glob(os.path.join(path, "**", args["pattern"]), recursive=True)[:200]
                return True, "\n".join(matches) if matches else "(no matches)"
            except Exception as e: return False, str(e)
        if name == "web_search":
            try:
                from urllib.request import Request, urlopen
                q = args["query"]
                url = f"https://html.duckduckgo.com/html/?q={q}"
                req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                html = urlopen(req, timeout=20).read().decode("utf-8", errors="replace")
                results = re.findall(
                    r'<a rel="nofollow" class="result__a" href="([^"]+)">([^<]+)</a>',
                    html)[:int(args.get("max_results", 5))]
                return True, json.dumps([{"url": u, "title": t} for u, t in results], indent=2)
            except Exception as e: return False, str(e)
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
            except Exception as e: return False, str(e)
        if name == "http_request":
            if not REQUESTS_OK: return False, "requests library not available"
            try:
                method = args["method"].upper(); url = args["url"]; s = _session()
                if method == "GET": r = s.get(url, headers=args.get("headers"), timeout=30)
                elif method == "POST": r = s.post(url, headers=args.get("headers"),
                                                   json=args.get("json"), timeout=30)
                else: return False, f"unsupported method: {method}"
                return True, f"status {r.status_code}\n{r.text[:4000]}"
            except Exception as e: return False, str(e)
        if name == "open_url": return d.open_url(args["url"])
        if name == "schedule_add":
            try:
                run_at = args["run_at"]
                m = re.match(r"in\s+(\d+)\s*([mh])", str(run_at).lower())
                if m:
                    n, unit = int(m.group(1)), m.group(2)
                    dt = datetime.now() + (timedelta(minutes=n) if unit == "m" else timedelta(hours=n))
                    run_at = dt.isoformat(timespec="seconds")
                else:
                    try:
                        dt = datetime.strptime(run_at.replace("T", " ")[:16], "%Y-%m-%d %H:%M")
                        run_at = dt.isoformat(timespec="seconds")
                    except Exception: pass
                s = self.schedules.add(agent=args["agent"], input_=args["input"],
                                        run_at=run_at, repeat=args.get("repeat", "none"))
                return True, f"scheduled: {s['id']} for {run_at}"
            except Exception as e: return False, str(e)
        if name == "schedule_list": return True, json.dumps(self.schedules.all(), indent=2)
        if name == "schedule_remove":
            self.schedules.remove(args["id"]); return True, f"removed {args['id']}"
        if name == "write_plugin":
            try:
                pname = args["name"]
                if not pname.endswith(".py"): pname += ".py"
                safe = safe_filename(pname)
                path = os.path.join(PLUGINS_DIR, safe)
                os.makedirs(PLUGINS_DIR, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f: f.write(args["content"])
                self.plugins.load_all()
                return True, f"plugin '{safe}' written and loaded ({len(self.plugins.by_name)} total)"
            except Exception as e: return False, str(e)
        if name == "reload_plugins":
            self.plugins.load_all()
            return True, f"reloaded {len(self.plugins.by_name)}: " + ", ".join(sorted(self.plugins.by_name))
        if name == "wait":
            secs = float(args.get("seconds", 1)); end = time.time() + secs
            while time.time() < end:
                if cancel and cancel.is_cancelled(): raise TaskCancelled()
                time.sleep(min(0.15, max(0.0, end - time.time())))
            return True, f"waited {secs}s"
        if name == "list_attachments":
            atts = self.attachments.list()
            if not atts: return True, "(no attachments)"
            return True, json.dumps([{"id": a["id"], "name": a["name"],
                                        "size": a["size"], "mime": a["mime"],
                                        "ts": a["ts"]} for a in atts], indent=2)
        if name == "read_attachment":
            return self.attachments.read_text(args["id"], int(args.get("max_chars", 8000)))
        if name == "view_attachment":
            vision_ok = ctx.get("model") in PROVIDERS.get(ctx.get("provider", ""), {}).get("vision_models", [])
            if not vision_ok:
                return False, f"Model '{ctx.get('model')}' doesn't support vision."
            ok, data, mime = self.attachments.read_bytes(args["id"])
            if not ok: return False, f"attachment '{args['id']}' not found"
            try:
                b64, mime2 = _encode_image(data, int(args.get("max_width", 1024)))
                return True, {"_vision": {"b64": b64, "mime": mime2,
                                          "summary": f"Attachment: {args['id']}"}}
            except Exception as e: return False, str(e)
        if name == "spawn_subagent":
            return self._spawn_subagent(args["role"], args["task"], int(args.get("timeout", 300)), ctx)
        if name == "spawn_subagent_batch":
            return self._spawn_subagents_batch(args["tasks"], int(args.get("timeout", 600)), ctx)
        if name == "create_chart":
            return True, {"_visual": {"id": uuid.uuid4().hex[:8], "type": "chart",
                                       "chart_type": args.get("chart_type", "bar"),
                                       "title": args.get("title", ""),
                                       "data": args.get("data", {}),
                                       "options": args.get("options", {})}}
        if name == "create_diagram":
            return True, {"_visual": {"id": uuid.uuid4().hex[:8], "type": "diagram",
                                       "title": args.get("title", ""),
                                       "content": args.get("content", "")}}
        if name == "create_html_view":
            return True, {"_visual": {"id": uuid.uuid4().hex[:8], "type": "html",
                                       "title": args.get("title", ""),
                                       "content": args.get("html", "")}}
        if name == "open_app_connector":
            app_id = args["app_id"]
            if app_id not in APP_CONNECTORS:
                return False, f"unknown app: {app_id}. Available: {list(APP_CONNECTORS)}"
            app = APP_CONNECTORS[app_id]
            return True, {"_visual": {"id": uuid.uuid4().hex[:8], "type": "html",
                                       "title": app["title"], "content": app["html"]}}
        if name == "list_app_connectors":
            return True, json.dumps([{"app_id": k, "title": v["title"]}
                                      for k, v in APP_CONNECTORS.items()], indent=2)
        if name == "recall_similar_tasks":
            similar = self.learnings.find_similar(self._last_agent_name, args["query"])
            if not similar: return True, "(no similar tasks found)"
            return True, json.dumps([{"input": s.get("input"),
                                        "tools": [t.get("name") for t in s.get("tools", [])[:10]],
                                        "summary": s.get("summary", "")[:300],
                                        "use_count": s.get("use_count", 1)}
                                       for s in similar], indent=2)
        return False, f"unknown tool: {name}"

    def _spawn_subagent(self, role, task, timeout, ctx):
        sub_id = uuid.uuid4().hex[:8]
        result = {"out": None, "done": threading.Event()}
        self.bus.publish({"type": "subagent_start", "id": sub_id, "role": role, "task": task[:200]})
        self._ui("phase", f"Spawning subagent [{role}] for: {task[:80]}")
        def run():
            try:
                out, _ = self._run_subagent_loop(role, task, ctx)
                result["out"] = out
            except Exception as e: result["out"] = f"error: {e}"
            finally:
                result["done"].set()
                self.bus.publish({"type": "subagent_end", "id": sub_id, "role": role})
        threading.Thread(target=run, daemon=True).start()
        result["done"].wait(timeout=timeout)
        if not result["done"].is_set(): return False, f"subagent [{role}] timed out"
        out = result["out"] or "(no output)"
        self.bus.publish({"type": "subagent_output", "id": sub_id, "role": role, "output": out[:500]})
        return True, f"[{role}]\n{out}"

    def _spawn_subagents_batch(self, tasks, timeout, ctx):
        if not isinstance(tasks, list) or not tasks: return False, "tasks must be non-empty list"
        max_subs = int(self.settings.get("max_subagents", 5))
        if len(tasks) > max_subs: return False, f"too many subagents ({len(tasks)} > {max_subs})"
        slots = []
        for i, t in enumerate(tasks):
            role = t.get("role", f"helper_{i}"); task_text = t.get("task", "")
            if not task_text: continue
            sub_id = uuid.uuid4().hex[:8]
            slot = {"id": sub_id, "role": role, "task": task_text,
                    "out": None, "done": threading.Event()}
            slots.append(slot)
            self.bus.publish({"type": "subagent_start", "id": sub_id, "role": role, "task": task_text[:200]})
        if not slots: return False, "no valid tasks"
        def run_slot(slot):
            try:
                out, _ = self._run_subagent_loop(slot["role"], slot["task"], ctx)
                slot["out"] = out
            except Exception as e: slot["out"] = f"error: {e}"
            finally:
                slot["done"].set()
                self.bus.publish({"type": "subagent_end", "id": slot["id"], "role": slot["role"]})
        threads = [threading.Thread(target=run_slot, args=(s,), daemon=True) for s in slots]
        for th in threads: th.start()
        deadline = time.time() + timeout
        for s in slots:
            remaining = max(0, deadline - time.time())
            s["done"].wait(timeout=remaining)
        out_lines = []
        for s in slots:
            status = "done" if s["done"].is_set() else "timed out"
            out_lines.append(f"=== [{s['role']}] ({status}) ===")
            out_lines.append(s["out"] or "(no output)")
            self.bus.publish({"type": "subagent_output", "id": s["id"],
                              "role": s["role"], "output": (s["out"] or "")[:500]})
        return True, "\n".join(out_lines)

    def _run_subagent_loop(self, role, task, ctx):
        provider = ctx.get("provider", "openai"); model = ctx.get("model", "gpt-4o-mini")
        key = self.resolve_key(provider)
        if not key: return "error: no API key", False
        adapter = PROVIDERS.get(provider, {}).get("adapter", "openai")
        vision_ok = model in PROVIDERS.get(provider, {}).get("vision_models", [])
        sub_tools = [t for t in ANDROID_TOOLS if t["name"] not in
                     ("spawn_subagent", "spawn_subagent_batch", "ask_user", "task_complete",
                      "plan_task", "update_step", "get_plan")]
        sub_tools += self.plugins.schemas()
        if not vision_ok:
            sub_tools = [t for t in sub_tools if t["name"] not in
                         ("see_screen", "view_image", "view_attachment")]
        sub_system = (f"You are a subagent with role: {role}\n"
                      f"Your task: {task}\n\n"
                      f"You are a helper agent spawned by a parent ARIA agent. "
                      f"Complete your task efficiently. When done, respond with a "
                      f"clear summary. Do NOT spawn more subagents. Do NOT call task_complete.")
        messages = [{"role": "system", "content": sub_system},
                    {"role": "user", "content": task}]
        sub_id = f"loop_{uuid.uuid4().hex[:8]}"
        with self._subagent_lock:
            self._subagents[sub_id] = {"role": role, "task": task,
                                        "started": time.time(), "status": "running"}
        try:
            for _ in range(15):
                try: resp = call_llm(provider, key, model, sub_system, messages, sub_tools)
                except LLMError as e:
                    with self._subagent_lock: self._subagents[sub_id]["status"] = "error"
                    return f"error: {e}", False
                try:
                    self._ui("tokens", self.tokens.add(provider, model, resp.get("usage")))
                except Exception:
                    pass
                if resp["type"] == "text":
                    with self._subagent_lock: self._subagents[sub_id]["status"] = "done"
                    return resp.get("text") or "done", True
                if adapter == "openai":
                    messages.append({"role": "assistant", "content": resp.get("text") or "",
                                      "tool_calls": [{"id": c["id"], "type": "function",
                                                      "function": {"name": c["name"],
                                                                   "arguments": json.dumps(c["args"])}}
                                                     for c in resp["calls"]]})
                elif adapter == "anthropic":
                    blocks = []
                    if resp.get("text"): blocks.append({"type": "text", "text": resp["text"]})
                    for c in resp["calls"]:
                        blocks.append({"type": "tool_use", "id": c["id"],
                                        "name": c["name"], "input": c["args"]})
                    messages.append({"role": "assistant", "content": blocks})
                elif adapter == "gemini":
                    parts = []
                    if resp.get("text"): parts.append({"text": resp["text"]})
                    for c in resp["calls"]:
                        parts.append({"functionCall": {"name": c["name"], "args": c["args"]}})
                    messages.append({"role": "model", "parts": parts})
                for call in resp["calls"]:
                    ok, out = self._subagent_exec_tool(call, ctx)
                    if ok and isinstance(out, dict) and "_vision" in out:
                        self._append_tool_result(messages, adapter, call, out)
                    else:
                        self._append_tool_result(messages, adapter, call, out if ok else f"ERROR: {out}")
            with self._subagent_lock: self._subagents[sub_id]["status"] = "max_rounds"
            return "reached max rounds without answer", False
        finally: pass

    def _subagent_exec_tool(self, call, ctx):
        name = call["name"]; args = call.get("args") or {}
        if name in ("spawn_subagent", "spawn_subagent_batch", "write_plugin",
                    "reload_plugins", "schedule_add", "schedule_remove",
                    "plan_task", "update_step", "get_plan"):
            return False, f"'{name}' not allowed in subagent context"
        if name in self.plugins.by_name: ok, out = self.plugins.call(name, args)
        elif name.startswith("mcp_"): ok, out = self.mcp.call_tool(name, args)
        else: ok, out = self._core_tool(name, args, None, ctx)
        return ok, out

    @staticmethod
    def _append_tool_result(messages, adapter, call, result):
        if isinstance(result, dict) and "_vision" in result:
            v = result["_vision"]; b64 = v.get("b64", ""); mime = v.get("mime", "image/png")
            summary = v.get("summary", "image")
            if adapter == "anthropic":
                messages.append({"role": "user", "content": [{
                    "type": "tool_result", "tool_use_id": call["id"],
                    "content": [{"type": "text", "text": summary},
                                {"type": "image", "source": {"type": "base64",
                                                              "media_type": mime, "data": b64}}]}]})
                return
            if adapter == "gemini":
                messages.append({"role": "user", "parts": [
                    {"functionResponse": {"name": call["name"],
                                          "response": {"result": summary}}},
                    {"inlineData": {"mimeType": mime, "data": b64}}]})
                return
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": summary})
            messages.append({"role": "user", "content": [
                {"type": "text", "text": "Image attached:"},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]})
            return
        if adapter == "openai":
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": str(result)[:8000]})
        elif adapter == "anthropic":
            messages.append({"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": call["id"], "content": str(result)[:8000]}]})
        elif adapter == "gemini":
            messages.append({"role": "user", "parts": [{
                "functionResponse": {"name": call["name"],
                                     "response": {"result": str(result)[:8000]}}}]})

# ============================================================================
# PUBLIC SURFACE
# ============================================================================
__all__ = [n for n in dir() if not n.startswith("_")] + ["_HTTP_SESSION", "_build_thinking_params", "_call_anthropic", "_call_gemini", "_call_openai", "_session"]
