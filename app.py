"""
ARIA — app.py  (entry point + web server + UI)
==============================================
Run this file. It wires ``tools.py`` and ``brain.py`` together, serves the
web UI, and keeps every public name importable from ``app`` exactly as before.

Usage:
    python3 app.py                          # web UI
    python3 app.py --headless --input "..."
    python3 app.py --selftest
    python3 app.py --port 8790
    python3 app.py --pair <port> <code>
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

import voice as _voice
from tools import *      # noqa: F401,F403  (re-export the old module surface)
from brain import *      # noqa: F401,F403  (re-export the old module surface)
import tools, brain, voice
from tools import _encode_image, _short_args

WEB_HTML = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,user-scalable=no">
<meta name="theme-color" content="#0f172a">
<title>ARIA — Android Agent</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js"></script>
<style>
:root {
  --bg:#0f172a; --panel:#1e293b; --panel2:#334155; --border:#475569;
  --text:#e2e8f0; --dim:#94a3b8; --primary:#6366f1; --accent:#8b5cf6;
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
  -webkit-background-clip:text; -webkit-text-fill-color:transparent; }
#brand small { font-size:10px; color:var(--dim); }
#actions { display:flex; gap:4px; margin-left:auto; }
#actions button { background:transparent; border:1px solid var(--border);
  color:var(--text); width:34px; height:34px; border-radius:6px; font-size:15px; cursor:pointer; }
#actions button:hover { background:var(--panel2); }
#device-bar { display:flex; align-items:center; gap:8px; padding:6px 14px;
  background:var(--panel); border-bottom:1px solid var(--border);
  font-size:11px; color:var(--dim); flex-shrink:0; }
#mode-badge { padding:2px 8px; border-radius:4px; font-weight:600; font-size:10px;
  letter-spacing:0.5px; text-transform:uppercase; }
#mode-badge.root { background:#064e3b; color:#6ee7b7; }
#mode-badge.adb { background:#1e3a8a; color:#93c5fd; }
#mode-badge.none { background:#7f1d1d; color:#fca5a5; }
#device-info { flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
#device-bar { cursor:pointer; }
#device-bar .conn-cta { margin-left:auto; color:var(--primary);
  font-weight:600; font-size:11px; white-space:nowrap; }
#token-meter { font-family:var(--mono); font-size:11px; color:var(--info);
  white-space:nowrap; padding:2px 7px; border-radius:4px; background:var(--panel2); }
#strict-badge { padding:2px 8px; border-radius:4px; font-weight:700; font-size:10px;
  letter-spacing:0.5px; background:#7c2d12; color:#fdba74; display:none; }
#conn-steps { margin:8px 0 12px; padding-left:18px; font-size:13px;
  line-height:1.55; color:var(--text); }
#conn-steps li { margin-bottom:2px; }
#conn-steps code { background:var(--panel2); padding:1px 5px;
  border-radius:3px; font-family:var(--mono); font-size:11px; }
.conn-row { display:flex; gap:6px; align-items:center; margin-bottom:8px; }
.conn-row input { margin:0; }
.conn-row input[type=number] { flex:1; min-width:0; }
.conn-row .btn-primary, .conn-row .btn-secondary { padding:8px 14px;
  border-radius:8px; border:none; font-size:13px; font-weight:600;
  cursor:pointer; white-space:nowrap; }
.conn-row .btn-secondary { background:var(--panel2); color:var(--text);
  border:1px solid var(--border); }
.conn-status { font-size:12px; margin:4px 0 10px; min-height:16px; }
.conn-ok { color:var(--success); }
.conn-bad { color:var(--danger); }
.conn-wait { color:var(--warning); }
#session-bar { display:flex; gap:4px; padding:6px 14px; background:var(--panel);
  border-bottom:1px solid var(--border); flex-shrink:0; overflow-x:auto; align-items:center; }
#session-bar select { background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:4px; padding:4px 8px;
  font-size:12px; flex:1; max-width:240px; min-width:120px; }
#session-bar button { background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:4px; padding:4px 10px;
  font-size:11px; cursor:pointer; white-space:nowrap; }
#chat { flex:1; overflow-y:auto; padding:16px 14px; display:flex;
  flex-direction:column; gap:8px; -webkit-overflow-scrolling:touch; }
.msg { max-width:85%; word-wrap:break-word; white-space:pre-wrap;
  line-height:1.5; font-size:14px; animation:slideIn 0.15s ease-out; }
@keyframes slideIn { from { opacity:0; transform:translateY(4px); } to { opacity:1; transform:translateY(0); } }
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
  padding:10px 14px; border-radius:8px; border:1px solid var(--danger); font-size:12px; }
.msg.subagent { align-self:stretch; font-size:12px; padding:8px 12px;
  border-left:3px solid var(--info); background:var(--panel); border-radius:6px; }
.msg.subagent .role { font-weight:700; color:var(--info); }
.msg.visual { align-self:stretch; padding:10px; background:var(--panel);
  border-radius:10px; border:1px solid var(--border); max-width:100%; }
.msg.visual h4 { margin:0 0 8px; font-size:12px; color:var(--dim);
  font-weight:600; text-transform:uppercase; letter-spacing:0.5px; }
.msg.visual canvas { max-width:100%; height:auto; }
.msg.visual iframe { width:100%; border:1px solid var(--border); border-radius:6px; }
.msg.visual .mermaid { background:#fff; padding:10px; border-radius:6px; }
#input-area { background:var(--panel); border-top:1px solid var(--border);
  padding:10px 14px; flex-shrink:0; padding-bottom:calc(10px + env(safe-area-inset-bottom)); }
#input-top { display:flex; gap:6px; margin-bottom:8px; align-items:center; }
#agent-select { flex:1; background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:6px; padding:6px 10px; font-size:13px; }
#long-term-label { display:flex; align-items:center; gap:4px;
  font-size:11px; color:var(--dim); white-space:nowrap; }
#attachment-chips { display:flex; gap:4px; flex-wrap:wrap; margin-bottom:6px; }
.att-chip { background:var(--panel2); padding:3px 8px; border-radius:12px;
  font-size:11px; display:flex; align-items:center; gap:4px; max-width:200px; }
.att-chip button { background:none; border:none; color:var(--danger);
  cursor:pointer; font-size:14px; padding:0 2px; }
.att-chip span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
#input-bottom { display:flex; gap:8px; align-items:flex-end; }
#attach-btn { background:var(--panel2); border:1px solid var(--border);
  color:var(--text); width:44px; height:44px; border-radius:10px; font-size:18px; cursor:pointer; }
#mic-btn, #speak-btn { background:var(--panel2); border:1px solid var(--border);
  color:var(--text); width:44px; height:44px; border-radius:10px; font-size:18px; cursor:pointer; }
#mic-btn.voice-on { background:var(--danger); border-color:var(--danger); color:#fff;
  animation:vpulse 1.1s ease-in-out infinite; }
#speak-btn.voice-on { background:var(--primary); border-color:var(--primary); color:#fff; }
@keyframes vpulse { 0%,100% { box-shadow:0 0 0 0 rgba(239,68,68,.6); } 50% { box-shadow:0 0 0 8px rgba(239,68,68,0); } }
#input { flex:1; background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:10px; padding:10px 12px;
  font-family:inherit; font-size:14px; resize:none; min-height:44px; max-height:180px; line-height:1.4; }
#input:focus { outline:none; border-color:var(--primary); }
#send { background:linear-gradient(135deg,var(--primary),var(--accent));
  color:white; border:none; padding:0 18px; height:44px;
  border-radius:10px; font-size:14px; font-weight:600; cursor:pointer; white-space:nowrap; }
#send:disabled { opacity:0.4; cursor:not-allowed; }
#stop { display:none; background:var(--danger); color:white; border:none;
  width:44px; height:44px; border-radius:10px; font-size:18px; cursor:pointer; }
#continue-bar { display:none; padding:6px 14px; background:var(--panel);
  border-top:1px solid var(--border); flex-shrink:0; }
#continue-bar.show { display:block; }
#continue-btn { width:100%; padding:10px; background:linear-gradient(135deg,#059669,#10b981);
  color:white; border:none; border-radius:8px; font-size:13px; font-weight:600; cursor:pointer; }
.modal-bg { position:fixed; inset:0; background:rgba(0,0,0,0.75);
  display:flex; align-items:center; justify-content:center; z-index:1000; padding:16px; }
.modal { background:var(--panel); border:1px solid var(--border);
  border-radius:12px; padding:20px; max-width:520px; width:100%;
  max-height:85vh; overflow-y:auto; box-shadow:0 20px 60px rgba(0,0,0,0.5); }
.modal h3 { margin:0 0 14px; font-size:17px; }
.modal p { margin:0 0 16px; font-size:14px; line-height:1.5;
  white-space:pre-wrap; word-break:break-word; color:var(--dim); }
.modal-buttons { display:flex; gap:8px; justify-content:flex-end; flex-wrap:wrap; margin-top:16px; }
.modal-buttons button { padding:10px 18px; border-radius:8px; border:none;
  font-size:13px; font-weight:600; cursor:pointer; }
.btn-primary { background:linear-gradient(135deg,var(--primary),var(--accent)); color:white; }
.btn-secondary { background:var(--panel2); color:var(--text); border:1px solid var(--border); }
.btn-danger { background:var(--danger); color:white; }
.btn-sm { padding:4px 10px !important; font-size:11px !important; }
.modal input[type=text], .modal input[type=password], .modal textarea, .modal select {
  width:100%; background:var(--panel2); color:var(--text);
  border:1px solid var(--border); border-radius:8px; padding:10px 12px;
  font-family:inherit; font-size:13px; margin-bottom:12px; }
.modal textarea { min-height:120px; resize:vertical; font-family:var(--mono); font-size:12px; }
.modal label { display:block; font-size:12px; color:var(--dim); margin-bottom:6px; font-weight:500; }
.modal label.check { display:flex; align-items:center; gap:8px;
  color:var(--text); font-size:13px; margin-bottom:10px; cursor:pointer; }
.modal input[type=checkbox] { width:16px; height:16px; }
.modal h4 { margin:16px 0 10px; font-size:12px; color:var(--primary);
  text-transform:uppercase; letter-spacing:1px; font-weight:600; }
.modal table { width:100%; font-size:12px; border-collapse:collapse; }
.modal table th { text-align:left; padding:8px 6px;
  border-bottom:1px solid var(--border); color:var(--dim);
  font-weight:600; font-size:11px; text-transform:uppercase; }
.modal table td { padding:8px 6px; border-bottom:1px solid var(--panel2); }
.plugin-actions { display:flex; gap:4px; }
.plugin-list { list-style:none; padding:0; margin:8px 0; }
.plugin-list li { display:flex; align-items:center; gap:8px;
  padding:6px 8px; background:var(--panel2); margin-bottom:4px; border-radius:6px;
  font-family:var(--mono); font-size:12px; }
.plugin-list li .name { flex:1; overflow:hidden; text-overflow:ellipsis; }
.tab-bar { display:flex; gap:4px; margin-bottom:12px;
  border-bottom:1px solid var(--border); padding-bottom:8px; }
.tab-bar button { background:transparent; border:1px solid var(--border);
  color:var(--dim); padding:6px 12px; border-radius:6px; font-size:12px; cursor:pointer; }
.tab-bar button.active { background:var(--primary); color:white; border-color:var(--primary); }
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
  <div id="brand"><h1>ARIA</h1><small>ANDROID AGENT</small></div>
  <div id="actions">
    <button onclick="openSettings()" title="Settings">⚙</button>
    <button onclick="openPlugins()" title="Plugins">🧩</button>
    <button onclick="openSchedules()" title="Schedules">📅</button>
    <button onclick="openLearnings()" title="Learned approaches">🧠</button>
  </div>
</div>
<div id="device-bar" onclick="openConnect()" title="Device connection — tap to pair or check root">
  <span id="mode-badge">…</span>
  <span id="strict-badge" title="Super Strict mode is ON — no chatter, only execute + verify">⚡ STRICT</span>
  <span id="device-info">connecting…</span>
  <span id="token-meter" title="real-time token burner">🔥 0 tok</span>
  <span class="conn-cta" id="conn-cta">Connect</span>
</div>
<div id="session-bar">
  <select id="session-select" onchange="switchSession(this.value)"></select>
  <button onclick="newSession()">+ New</button>
  <button onclick="renameSession()">Rename</button>
  <button onclick="deleteSession()">✕</button>
</div>
<div id="chat"></div>
<div id="continue-bar">
  <button id="continue-btn" onclick="continueRun()">▶ Continue from where you left off</button>
</div>
<div id="input-area">
  <div id="attachment-chips"></div>
  <div id="input-top">
    <select id="agent-select"></select>
    <label id="long-term-label"><input type="checkbox" id="long-term-cb"> Long-term</label>
  </div>
  <div id="input-bottom">
    <button id="attach-btn" onclick="document.getElementById('file-input').click()" title="Attach file">📎</button>
    <input type="file" id="file-input" style="display:none" multiple onchange="handleFiles(this.files)">
    <button id="mic-btn" onclick="toggleMic()" title="Voice input (speech to text)">🎤</button>
    <button id="speak-btn" onclick="toggleVoiceMode()" title="Voice mode: speak replies">🔊</button>
    <textarea id="input" placeholder="Ask ARIA to do something…" rows="1"></textarea>
    <button id="stop" onclick="stopRun()">■</button>
    <button id="send" onclick="sendMessage()">Send</button>
  </div>
</div>
<div id="modals"></div>
<div id="toast"></div>

<script>
let lastId = 0, isRunning = false, sessions = [], pendingAttachments = [], lastIncomplete = false;
let cachedProviders = {};
const chartInstances = {};

function $(id) { return document.getElementById(id); }
function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function api(path, opts) {
  try { const r = await fetch(path, opts); return await r.json(); }
  catch (e) { return {error: String(e)}; }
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
  c.appendChild(d); c.scrollTop = c.scrollHeight;
  return d;
}
function clearChat() { $('chat').innerHTML = ''; }
let superStrict = false;
function applyStrictBadge(on) {
  superStrict = !!on;
  const sb = $('strict-badge');
  if (sb) sb.style.display = on ? 'inline-block' : 'none';
}
function renderTokens(s) {
  if (!s) return;
  const el = $('token-meter'); if (!el) return;
  const r = s.run || {}; const ses = s.session || {};
  el.textContent = '🔥 ' + (r.total_tokens || 0).toLocaleString() + ' tok · $' +
    Number(r.cost_usd || 0).toFixed(4) + ' · ⚡' +
    Number(s.burn_rate_per_min || 0).toLocaleString() + '/min';
  el.title = 'This run: ' + (r.prompt_tokens || 0) + ' in / ' + (r.completion_tokens || 0) +
    ' out · ' + (r.calls || 0) + ' calls' + (r.estimated ? ' (estimated)' : '') +
    '\nSession total: ' + (ses.total_tokens || 0).toLocaleString() + ' tok · $' +
    Number(ses.cost_usd || 0).toFixed(4) +
    '\nElapsed: ' + (s.elapsed_s || 0) + 's · ' + (s.provider || '') + '/' + (s.model || '');
}
async function refreshTokens() {
  try { renderTokens(await api('/api/tokens')); } catch (e) {}
}

function addVisual(viz) {
  const c = $('chat');
  const div = document.createElement('div');
  div.className = 'msg visual';
  const title = viz.title ? `<h4>${esc(viz.title)}</h4>` : '';
  div.innerHTML = title;
  if (viz.type === 'chart') {
    const canvas = document.createElement('canvas');
    canvas.id = 'chart-' + viz.id;
    div.appendChild(canvas);
    c.appendChild(div); c.scrollTop = c.scrollHeight;
    if (typeof Chart !== 'undefined') {
      try {
        const cfg = { type: viz.chart_type || 'bar', data: viz.data || {},
          options: Object.assign({responsive: true, maintainAspectRatio: true}, viz.options || {})};
        chartInstances[viz.id] = new Chart(canvas, cfg);
      } catch (e) {
        div.innerHTML += `<p style="color:var(--danger)">Chart error: ${esc(e.message)}</p>`;
      }
    } else {
      div.innerHTML += '<p style="color:var(--dim)">Chart.js not loaded</p>';
    }
  } else if (viz.type === 'diagram') {
    const mdiv = document.createElement('div');
    mdiv.className = 'mermaid';
    mdiv.textContent = viz.content || '';
    div.appendChild(mdiv);
    c.appendChild(div); c.scrollTop = c.scrollHeight;
    if (typeof mermaid !== 'undefined') {
      try { mermaid.run({nodes: [mdiv]}); } catch (e) {}
    }
  } else if (viz.type === 'html') {
    const iframe = document.createElement('iframe');
    iframe.sandbox = 'allow-scripts';
    iframe.srcdoc = viz.content || '';
    iframe.style.cssText = 'width:100%;height:420px;border:1px solid #475569;border-radius:6px;background:#1e293b';
    div.appendChild(iframe);
    c.appendChild(div); c.scrollTop = c.scrollHeight;
  }
}

async function handleFiles(files) {
  for (const f of files) {
    const reader = new FileReader();
    reader.onload = async () => {
      const b64 = reader.result.split(',')[1];
      const res = await api('/api/upload', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name: f.name, type: f.type, data: b64}),
      });
      if (res.id) {
        pendingAttachments.push(res);
        renderAttachments();
        await api('/api/session/attach', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({id: res.id}),
        });
      } else { toast('Upload failed: ' + (res.error || 'unknown')); }
    };
    reader.readAsDataURL(f);
  }
}

function renderAttachments() {
  const c = $('attachment-chips');
  c.innerHTML = '';
  pendingAttachments.forEach((att, i) => {
    const chip = document.createElement('div');
    chip.className = 'att-chip';
    chip.innerHTML = `<span>📎 ${esc(att.name)}</span><button onclick="removeAttachment(${i})">×</button>`;
    c.appendChild(chip);
  });
}
function removeAttachment(idx) { pendingAttachments.splice(idx, 1); renderAttachments(); }

async function poll() {
  try {
    const r = await api(`/api/poll?since=${lastId}&timeout=25`);
    try {
      if (r.events) for (const ev of r.events) handleEvent(ev);
    } finally {
      if (r.next_id) lastId = r.next_id;
    }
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
    } else if (k === 'stream') { if (!superStrict) addMsg('agent', String(p)); }
    else if (k === 'tokens') renderTokens(p);
  } else if (ev.type === 'confirm_request') showConfirm(ev);
  else if (ev.type === 'run_start') {
    isRunning = true; $('send').disabled = true; $('stop').style.display = 'block';
    $('continue-bar').classList.remove('show');
  } else if (ev.type === 'run_end') {
    isRunning = false; $('send').disabled = false; $('stop').style.display = 'none';
    lastIncomplete = !!ev.incomplete;
    if (ev.tokens) renderTokens(ev.tokens);
    if (lastIncomplete) $('continue-bar').classList.add('show');
    refreshSessions();
  } else if (ev.type === 'schedule_fired') {
    addMsg('phase', `📅 Schedule fired: ${ev.agent}`);
  } else if (ev.type === 'visual') {
    addVisual(ev.data);
  } else if (ev.type === 'subagent_start') {
    const d = addMsg('subagent', '');
    d.innerHTML = `<div class="role">🔹 Subagent [${esc(ev.role)}]</div><div>${esc(ev.task)}</div>`;
  } else if (ev.type === 'subagent_end') {
  } else if (ev.type === 'subagent_output') {
    const d = addMsg('subagent', '');
    d.innerHTML = `<div class="role">✔ Subagent [${esc(ev.role)}] done</div><div style="font-size:11px;margin-top:4px;color:var(--dim)">${esc(ev.output)}</div>`;
  } else if (ev.type === 'final_output') {
    const chat = $('chat');
    const lastMsg = chat.lastElementChild;
    const lastIsAgent = lastMsg && lastMsg.classList.contains('agent');
    const lastText = lastIsAgent ? (lastMsg.textContent || '').trim() : '';
    const finalText = (ev.text || '').trim();
    if (finalText && finalText !== lastText) {
      addMsg('agent', ev.text);
    }
    // Voice mode only: speak the reply, summarising long answers first.
    if (finalText && voiceMode && voiceSettings.auto_speak) speakReply(finalText);
  }
}

function showConfirm(ev) {
  const modal = document.createElement('div'); modal.className = 'modal-bg';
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
      `<button class="${i === 0 ? 'btn-primary' : 'btn-secondary'}" onclick='answer(${JSON.stringify(ev.req_id)}, ${JSON.stringify(o)})'>${esc(o)}</button>`
    ).join('');
  }
  modal.innerHTML = `<div class="modal">${body}<div class="modal-buttons">${btns}</div></div>`;
  $('modals').appendChild(modal);
  const inp = modal.querySelector('input[type=text]');
  if (inp) setTimeout(() => inp.focus(), 100);
}
async function answer(reqId, value) {
  await api('/api/confirm', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({req_id: reqId, value})});
  $('modals').innerHTML = '';
}
function answerInput(reqId) { const val = $('ci-' + reqId).value; answer(reqId, val); }

async function sendMessage() {
  if (isRunning) return;
  const input = $('input').value.trim();
  const agent = $('agent-select').value;
  if (!input) return;
  addMsg('user', input);
  $('input').value = ''; $('input').style.height = 'auto';
  await api('/api/run', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({agent, input, long_term: $('long-term-cb').checked})});
  pendingAttachments = []; renderAttachments();
}

async function stopRun() { await api('/api/cancel', {method: 'POST'}); }
async function continueRun() {
  if (isRunning) return;
  await api('/api/continue', {method: 'POST'});
  $('continue-bar').classList.remove('show');
}

let lastMode = null;
async function refreshStatus() {
  const d = await api('/api/status');
  if (d.error) return;
  const badge = $('mode-badge');
  badge.textContent = d.mode; badge.className = d.mode;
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
async function refreshAgents() {
  const d = await api('/api/agents');
  const sel = $('agent-select'); sel.innerHTML = '';
  for (const a of d.agents || []) {
    const o = document.createElement('option'); o.value = a.name; o.textContent = a.name;
    sel.appendChild(o);
  }
}
async function refreshSessions() {
  const d = await api('/api/sessions');
  sessions = d.sessions || [];
  const sel = $('session-select'); sel.innerHTML = '';
  for (const s of sessions) {
    const o = document.createElement('option'); o.value = s.id;
    o.textContent = s.title + (s.current ? ' ●' : '') + ` (${s.count})`;
    if (s.current) o.selected = true;
    sel.appendChild(o);
  }
}
async function loadMessages() {
  const d = await api('/api/session/messages');
  clearChat();
  for (const m of d.messages || []) addMsg(m.role === 'user' ? 'user' : 'agent', m.content);
  if (d.last_run_incomplete) $('continue-bar').classList.add('show');
}
async function switchSession(id) {
  await api('/api/sessions/switch', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id})});
  await loadMessages(); await refreshSessions();
}
async function newSession() {
  const title = prompt('Session title (blank = auto):', '');
  if (title === null) return;
  await api('/api/sessions/new', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title})});
  await loadMessages(); await refreshSessions();
}
async function renameSession() {
  const id = $('session-select').value;
  const s = sessions.find(x => x.id === id);
  const title = prompt('New title:', s?.title || '');
  if (title === null) return;
  await api('/api/sessions/rename', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id, title})});
  await refreshSessions();
}
async function deleteSession() {
  const id = $('session-select').value;
  if (!confirm('Delete this session?')) return;
  await api('/api/sessions/delete', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id})});
  await loadMessages(); await refreshSessions();
}

function updateModelOptions() {
  const sel = $('s-provider');
  if (!sel) return;
  const p = sel.value;
  const info = cachedProviders[p] || {};
  const models = info.models || [];
  const def = info.default_model || (models[0] || '');
  const dl = $('s-model-list');
  const inp = $('s-model');
  if (!dl || !inp) return;
  dl.innerHTML = '';
  for (const m of models) {
    const o = document.createElement('option');
    o.value = m;
    dl.appendChild(o);
  }
  // If the current model isn't a preset for the new provider, reset to its default.
  if (def && models.indexOf(inp.value) === -1) {
    inp.value = def;
  }
}

async function openSettings() {
  const d = await api('/api/settings');
  const s = d.settings || {}; const keys = s.keys || {};
  if (!voiceLangs.length) await loadVoiceSettings();
  const vs = Object.assign({}, voiceSettings, s.voice || {});
  function langOpts(sel) {
    return (voiceLangs || []).map(l =>
      `<option value="${esc(l.code)}" ${l.code === sel ? 'selected' : ''}>${esc(l.label)}</option>`).join('');
  }
  const providers = d.providers || {};
  cachedProviders = providers;
  const dp = d.effective_provider || s.default_provider || 'openai';
  const dm = d.effective_model || s.default_model || '';

  let providerOpts = '';
  for (const [k, v] of Object.entries(providers)) {
    providerOpts += `<option value="${k}" ${k === dp ? 'selected' : ''}>${esc(v.label || k)}</option>`;
  }
  const pInfo = providers[dp] || {};
  const models = pInfo.models || [];
  const selModel = dm || pInfo.default_model || (models[0] || '');
  let modelOpts = '';
  for (const m of models) {
    modelOpts += `<option value="${esc(m)}"></option>`;
  }

  let html = `<div class="modal">
    <h3>Settings</h3>
    <h4>🎯 Default Model</h4>
    <label>Default provider</label>
    <select id="s-provider" onchange="updateModelOptions()">${providerOpts}</select>
    <label>Default model <span style="color:var(--dim);font-size:10px;font-weight:400">(type any model name)</span></label>
    <input type="text" id="s-model" list="s-model-list" value="${esc(selModel)}" placeholder="e.g. gpt-4o-mini, claude-sonnet-4-5, or your custom model">
    <datalist id="s-model-list">${modelOpts}</datalist>
    <p style="font-size:11px;color:var(--dim)">Used by all built-in agents (Auto-Pilot, Vision, Communications). The list is only a suggestion — type any model name your provider supports. If the stored provider has no key, ARIA automatically uses the first provider that does.</p>
    <h4>🧠 AI Brain Improvements</h4>
    <label class="check"><input type="checkbox" id="s-brain" ${s.brain_improvements ? 'checked' : ''}>
      Save and reuse successful automation sequences</label>
    <label class="check"><input type="checkbox" id="s-adaptive" ${s.adaptive_thinking ? 'checked' : ''}>
      Adaptive thinking (auto-adjust effort)</label>
    <label>Thinking effort</label>
    <select id="s-effort">
      <option value="auto" ${s.thinking_effort==='auto'?'selected':''}>Auto (adaptive)</option>
      <option value="low" ${s.thinking_effort==='low'?'selected':''}>Low — fast, cheap</option>
      <option value="medium" ${s.thinking_effort==='medium'?'selected':''}>Medium — balanced</option>
      <option value="high" ${s.thinking_effort==='high'?'selected':''}>High — thorough</option>
    </select>
    <label>Max subagents (parallel helpers)</label>
    <input type="number" id="s-max-subs" value="${s.max_subagents || 5}" min="1" max="20">
    <h4>⚡ Super Strict mode</h4>
    <label class="check"><input type="checkbox" id="s-super-strict" ${s.super_strict ? 'checked' : ''}>
      Super Strict — zero chatter: plan → execute → verify → done</label>
    <label class="check"><input type="checkbox" id="s-plan-mode" ${s.plan_mode !== false ? 'checked' : ''}>
      Task planning — split tasks into verified steps</label>
    <label class="check"><input type="checkbox" id="s-token-meter" ${s.token_meter !== false ? 'checked' : ''}>
      Real-time token burner meter</label>
    <h4>Safety</h4>
    <label class="check"><input type="checkbox" id="s-auto-confirm" ${s.auto_confirm ? 'checked' : ''}>
      Auto-confirm all actions <span style="color:var(--warning)">⚠</span></label>
    <label class="check"><input type="checkbox" id="s-dry-run" ${s.dry_run ? 'checked' : ''}>
      Dry run (plan only)</label>
    <label class="check"><input type="checkbox" id="s-supervisor" ${s.supervisor ? 'checked' : ''}>
      Supervisor verification</label>
    <h4>Round limits</h4>
    <label>Max rounds (normal runs)</label>
    <input type="number" id="s-max-rounds" value="${esc(String(s.max_rounds ?? 40))}" min="1" max="200">
    <label>Max rounds (long-term mode)</label>
    <input type="number" id="s-long-max-rounds" value="${esc(String(s.long_term_max_rounds ?? 200))}" min="1" max="500">
    <h4>🎙 Voice (speech to text &amp; text to speech)</h4>
    <label class="check"><input type="checkbox" id="s-voice-enabled" ${vs.voice_enabled ? 'checked' : ''}>
      Show voice controls (mic + speaker)</label>
    <label class="check"><input type="checkbox" id="s-auto-speak" ${vs.auto_speak ? 'checked' : ''}>
      In voice mode, automatically speak each reply</label>
    <label>Speech input language (microphone)</label>
    <select id="s-stt-lang">${langOpts(vs.stt_lang)}</select>
    <label>Text-to-speech language (voice)</label>
    <select id="s-tts-lang">${langOpts(vs.tts_lang)}</select>
    <label>Speaking rate <span id="s-rate-val" style="color:var(--dim)">${esc(String(vs.tts_rate))}</span></label>
    <input type="range" id="s-tts-rate" min="0.5" max="2" step="0.05" value="${esc(String(vs.tts_rate))}"
           oninput="$('s-rate-val').textContent=this.value">
    <label>Voice pitch <span id="s-pitch-val" style="color:var(--dim)">${esc(String(vs.tts_pitch))}</span></label>
    <input type="range" id="s-tts-pitch" min="0" max="2" step="0.05" value="${esc(String(vs.tts_pitch))}"
           oninput="$('s-pitch-val').textContent=this.value">
    <label>Summarise replies for speech when longer than (characters)</label>
    <input type="number" id="s-summary-threshold" value="${esc(String(vs.summary_threshold ?? 280))}" min="60" max="5000">
    <div style="font-size:10px;color:var(--dim);margin:-4px 0 6px">Voice only — on-screen answers are never shortened.</div>
    <div style="font-size:10px;color:var(--dim);margin-bottom:6px">${(SR ? '' : '⚠ Speech recognition unavailable in this browser. ') + (SS ? '' : '⚠ Speech synthesis unavailable.')}</div>
    <h4>API Keys</h4>`;
  for (const p of ['openai', 'anthropic', 'gemini', 'deepseek', 'groq', 'openrouter', 'mistral']) {
    html += `<label>${p}</label>
             <input type="password" id="key-${p}" value="${esc(keys[p] || '')}" placeholder="sk-...">`;
  }
  html += `<div class="modal-buttons">
    <button class="btn-secondary" onclick="closeModal()">Cancel</button>
    <button class="btn-primary" onclick="saveSettings()">Save</button>
  </div></div>`;
  const m = document.createElement('div'); m.className = 'modal-bg'; m.innerHTML = html;
  $('modals').appendChild(m);
}

async function saveSettings() {
  const keys = {};
  for (const p of ['openai', 'anthropic', 'gemini', 'deepseek', 'groq', 'openrouter', 'mistral']) {
    const v = $('key-' + p).value.trim();
    if (v && !v.startsWith('•')) keys[p] = v;
  }
  const strictOn = $('s-super-strict').checked;
  await api('/api/settings', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      super_strict: strictOn,
      plan_mode: $('s-plan-mode').checked,
      token_meter: $('s-token-meter').checked,
      auto_confirm: $('s-auto-confirm').checked,
      dry_run: $('s-dry-run').checked,
      supervisor: $('s-supervisor').checked,
      brain_improvements: $('s-brain').checked,
      adaptive_thinking: $('s-adaptive').checked,
      thinking_effort: $('s-effort').value,
      max_subagents: parseInt($('s-max-subs').value) || 5,
      max_rounds: parseInt($('s-max-rounds').value) || 40,
      long_term_max_rounds: parseInt($('s-long-max-rounds').value) || 200,
      default_provider: $('s-provider').value,
      default_model: $('s-model').value,
      keys,
      voice: {
        voice_enabled: $('s-voice-enabled').checked,
        auto_speak: $('s-auto-speak').checked,
        stt_lang: $('s-stt-lang').value,
        tts_lang: $('s-tts-lang').value,
        tts_rate: parseFloat($('s-tts-rate').value) || 1.0,
        tts_pitch: parseFloat($('s-tts-pitch').value) || 1.0,
        tts_voice: voiceSettings.tts_voice || '',
        summary_threshold: parseInt($('s-summary-threshold').value) || 280,
      },
    })});
  closeModal(); applyStrictBadge(strictOn); toast('Settings saved');
}

let currentPluginTab = 'plugins';
async function openPlugins() {
  const d = await api('/api/plugins');
  const plugins = d.plugins || [];
  const files = d.files || [];
  const mcpData = await api('/api/mcp');
  const mcpServers = mcpData.servers || [];
  const readme = await api('/api/plugins/readme');
  let tabs = `<div class="tab-bar">
    <button class="${currentPluginTab==='plugins'?'active':''}" onclick="switchPluginTab('plugins')">Plugins (${plugins.length})</button>
    <button class="${currentPluginTab==='mcp'?'active':''}" onclick="switchPluginTab('mcp')">MCP (${mcpServers.length})</button>
    <button class="${currentPluginTab==='readme'?'active':''}" onclick="switchPluginTab('readme')">📖 How to build</button>
  </div>`;
  let body = '';
  if (currentPluginTab === 'plugins') {
    body = `<p>Plugin folder: <code>${esc(d.dir)}</code></p>
            <div class="plugin-actions" style="margin-bottom:8px">
              <button class="btn-primary btn-sm" onclick="importPlugin()">📥 Import</button>
              <button class="btn-secondary btn-sm" onclick="reloadPlugins()">↻ Reload</button>
            </div>`;
    if (plugins.length) {
      body += `<ul class="plugin-list">`;
      for (const p of plugins) {
        body += `<li><span class="name">${esc(p)}</span>
          <button class="btn-secondary btn-sm" onclick="editPlugin('${esc(p)}')">✏ Edit</button>
          <button class="btn-danger btn-sm" onclick="deletePlugin('${esc(p)}')">🗑</button>
        </li>`;
      }
      body += `</ul>`;
    } else { body += `<p><em>No plugins loaded</em></p>`; }
    if (files.length) {
      body += `<p style="font-size:11px;margin-top:12px">Files on disk: ${files.map(f => `<code>${esc(f)}</code>`).join(', ')}</p>`;
    }
  } else if (currentPluginTab === 'mcp') {
    body = `<p>MCP (Model Context Protocol) servers run as local processes; their tools are
            exposed to the agent as <code>mcp_&lt;tool&gt;</code>.</p>
            <button class="btn-primary btn-sm" onclick="addMCPServer()">+ Add MCP Server</button>
            <table style="margin-top:12px">
              <thead><tr><th>Name</th><th>Command</th><th></th></tr></thead><tbody>`;
    for (const s of mcpServers) {
      body += `<tr><td>${esc(s.name)}</td><td><code>${esc(s.command)}</code></td>
        <td><button class="btn-secondary btn-sm" onclick="editMCPServer('${esc(s.name)}','${esc(s.command)}')">✏ Edit</button>
            <button class="btn-danger btn-sm" onclick="delMCPServer('${esc(s.name)}')">🗑</button></td></tr>`;
    }
    if (!mcpServers.length) body += '<tr><td colspan="3"><em>no servers</em></td></tr>';
    body += `</tbody></table>`;
  } else {
    body = `<pre style="white-space:pre-wrap;font-family:var(--mono);font-size:11px;background:var(--panel2);padding:12px;border-radius:6px">${esc(readme.text || '')}</pre>`;
  }
  const m = document.createElement('div'); m.className = 'modal-bg';
  m.innerHTML = `<div class="modal" style="max-width:640px"><h3>Plugins & MCP</h3>${tabs}${body}
    <div class="modal-buttons"><button class="btn-secondary" onclick="closeModal()">Close</button></div></div>`;
  $('modals').appendChild(m);
}
function switchPluginTab(tab) { currentPluginTab = tab; closeModal(); openPlugins(); }

async function importPlugin() {
  const inp = document.createElement('input');
  inp.type = 'file'; inp.accept = '.py';
  inp.onchange = async () => {
    const f = inp.files[0]; if (!f) return;
    const reader = new FileReader();
    reader.onload = async () => {
      const content = reader.result;
      const res = await api('/api/plugins/import', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filename: f.name, content}),
      });
      if (res.ok) { closeModal(); openPlugins(); toast('Imported: ' + f.name); }
      else toast('Failed: ' + (res.error || 'unknown'));
    };
    reader.readAsText(f);
  };
  inp.click();
}
async function editPlugin(name) {
  const d = await api(`/api/plugins/source?name=${encodeURIComponent(name)}`);
  if (d.error) { toast('Failed to load source'); return; }
  closeModal();
  const m = document.createElement('div'); m.className = 'modal-bg';
  m.innerHTML = `<div class="modal" style="max-width:720px">
    <h3>Edit plugin: ${esc(name)}</h3>
    <textarea id="plugin-editor" style="min-height:400px">${esc(d.source || '')}</textarea>
    <div class="modal-buttons">
      <button class="btn-secondary" onclick="closeModal()">Cancel</button>
      <button class="btn-primary" onclick="savePlugin('${esc(name)}')">Save & Reload</button>
    </div></div>`;
  $('modals').appendChild(m);
}
async function savePlugin(name) {
  const content = $('plugin-editor').value;
  const res = await api('/api/plugins/edit', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name, content}),
  });
  if (res.ok) { closeModal(); openPlugins(); toast('Saved & reloaded'); }
  else toast('Failed: ' + (res.error || 'unknown'));
}
async function deletePlugin(name) {
  if (!confirm(`Delete plugin "${name}"?`)) return;
  const res = await api('/api/plugins/delete', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name}),
  });
  if (res.ok) { closeModal(); openPlugins(); toast('Deleted'); }
  else toast('Failed: ' + (res.error || 'unknown'));
}
async function reloadPlugins() {
  await api('/api/plugins/reload', {method: 'POST'});
  closeModal(); openPlugins();
}
async function addMCPServer() {
  const name = prompt('Server name:'); if (!name) return;
  const command = prompt('Command:'); if (!command) return;
  const argsStr = prompt('Args (space-separated, optional):', '');
  const args = argsStr ? argsStr.split(/\s+/) : [];
  await api('/api/mcp/add', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name, command, args})});
  closeModal(); openPlugins();
}
async function editMCPServer(name, command) {
  const cmd = prompt('Command:', command || ''); if (cmd === null) return;
  const argsStr = prompt('Args (space-separated, optional):', '');
  const args = argsStr ? argsStr.split(/\s+/) : [];
  await api('/api/mcp/update', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name, command: cmd, args})});
  closeModal(); openPlugins();
}
async function delMCPServer(name) {
  if (!confirm(`Delete MCP server "${name}"?`)) return;
  await api('/api/mcp/delete', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name})});
  closeModal(); openPlugins();
}

async function openLearnings() {
  const d = await api('/api/learnings');
  const items = d.learnings || [];
  let body = `<p>${items.length} learned approaches. ARIA uses these to speed up similar future tasks.</p>`;
  if (items.length) {
    body += '<table><thead><tr><th>Input</th><th>Tools</th><th>Used</th><th></th></tr></thead><tbody>';
    for (const it of items.slice(0, 30)) {
      const tools = (it.tools || []).map(t => t.name).slice(0, 5).join(', ');
      body += `<tr>
        <td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.input || '')}</td>
        <td><code style="font-size:10px">${esc(tools)}</code></td>
        <td>${it.use_count || 1}×</td>
        <td><button class="btn-danger btn-sm" onclick="deleteLearning('${esc(it.key || '')}')">🗑</button></td>
      </tr>`;
    }
    body += '</tbody></table>';
  }
  const m = document.createElement('div'); m.className = 'modal-bg';
  m.innerHTML = `<div class="modal" style="max-width:720px">
    <h3>🧠 Learned Approaches</h3>${body}
    <div class="modal-buttons"><button class="btn-secondary" onclick="closeModal()">Close</button></div>
  </div>`;
  $('modals').appendChild(m);
}
async function deleteLearning(key) {
  if (!key) return;
  await api('/api/learnings/delete', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({key})});
  closeModal(); openLearnings();
}

async function openSchedules() {
  const d = await api('/api/schedules');
  const rows = (d.schedules || []).map(s => `<tr>
    <td>${esc(s.run_at.replace('T', ' ').slice(0, 16))}</td>
    <td>${esc(s.agent)}</td>
    <td>${esc(s.repeat)}</td>
    <td>${esc(s.status)}</td>
    <td><button class="btn-danger btn-sm" onclick="delSchedule('${s.id}')">✕</button></td>
  </tr>`).join('');
  const m = document.createElement('div'); m.className = 'modal-bg';
  m.innerHTML = `<div class="modal" style="max-width:640px">
    <h3>Scheduled Tasks</h3>
    <table><thead><tr><th>When</th><th>Agent</th><th>Repeat</th><th>Status</th><th></th></tr></thead>
    <tbody>${rows || '<tr><td colspan="5"><em>no schedules</em></td></tr>'}</tbody></table>
    <div class="modal-buttons">
      <button class="btn-primary" onclick="newSchedule()">+ New</button>
      <button class="btn-secondary" onclick="closeModal()">Close</button>
    </div></div>`;
  $('modals').appendChild(m);
}
async function newSchedule() {
  const agent = prompt('Agent name:', 'Android Auto-Pilot'); if (!agent) return;
  const input = prompt('Task input:'); if (!input) return;
  const when = prompt('When (YYYY-MM-DD HH:MM or "in 5m"):', 'in 5m'); if (!when) return;
  const repeat = prompt('Repeat: none / hourly / daily / weekly', 'none') || 'none';
  await api('/api/schedules/new', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({agent, input, run_at: when, repeat})});
  closeModal(); openSchedules();
}
async function delSchedule(id) {
  await api('/api/schedules/delete', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id})});
  closeModal(); openSchedules();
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
      <button class="btn-secondary" onclick="closeModal()">Close</button>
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

function closeModal() { const m = $('modals'); if (m.lastChild) m.removeChild(m.lastChild); }

$('input').addEventListener('input', function() {
  this.style.height = 'auto';
  this.style.height = Math.min(this.scrollHeight, 180) + 'px';
});
$('input').addEventListener('keydown', function(e) {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); }
});

// ===================== VOICE: speech-to-text & text-to-speech =====================
// STT uses the browser's native SpeechRecognition (highest accuracy, streaming,
// per-language). TTS uses speechSynthesis so it speaks with the device's own
// voice. Long replies are summarised *only* on this voice path.
let voiceSettings = {voice_enabled:true, stt_lang:'en-US', tts_lang:'en-US', tts_rate:1.0,
                     tts_pitch:1.0, tts_voice:'', auto_speak:true, summary_threshold:280};
let voiceMode = false;                 // speaker mode: speak every reply
let voiceLangs = [];                   // [{code,label}]
let recognition = null, listening = false, finalTranscript = '';
let voicesReady = false, allVoices = [];

const SR = window.SpeechRecognition || window.webkitSpeechRecognition || null;
const SS = window.speechSynthesis || null;

async function loadVoiceSettings() {
  try {
    const d = await api('/api/voice/languages');
    voiceLangs = d.languages || [];
    voiceSettings = Object.assign(voiceSettings, d.settings || {});
  } catch (e) {}
  if (SS) {
    allVoices = SS.getVoices();
    if (allVoices.length) voicesReady = true;
    SS.onvoiceschanged = () => { allVoices = SS.getVoices(); voicesReady = true; };
  }
  updateVoiceButtons();
}

function updateVoiceButtons() {
  const mic = $('mic-btn'), spk = $('speak-btn');
  if (!mic || !spk) return;
  mic.style.display = voiceSettings.voice_enabled ? '' : 'none';
  spk.style.display = voiceSettings.voice_enabled ? '' : 'none';
  mic.classList.toggle('voice-on', listening);
  mic.textContent = listening ? '⏹' : '🎤';
  mic.title = listening ? 'Stop listening' : 'Voice input (speech to text)';
  spk.classList.toggle('voice-on', voiceMode);
  spk.textContent = voiceMode ? '🔈' : '🔊';
  spk.title = voiceMode ? 'Voice mode ON — tap to stop speaking replies'
                        : 'Voice mode — speak replies';
}

function pickVoice() {
  if (!SS) return null;
  const want = (voiceSettings.tts_lang || 'en-US').toLowerCase();
  const vs = allVoices.length ? allVoices : SS.getVoices();
  if (voiceSettings.tts_voice) {
    const byName = vs.find(v => v.name === voiceSettings.tts_voice);
    if (byName) return byName;
  }
  const base = want.split('-')[0];
  // exact locale first, then language prefix, then any voice
  return vs.find(v => (v.lang || '').toLowerCase() === want)
      || vs.find(v => (v.lang || '').toLowerCase().replace('_','-').split('-')[0] === base)
      || vs.find(v => (v.lang || '').toLowerCase().startsWith(base))
      || vs[0] || null;
}

function speakText(text, isSummary) {
  if (!SS || !text) return;
  try { SS.cancel(); } catch (e) {}
  const utt = new SpeechSynthesisUtterance(text);
  utt.lang = voiceSettings.tts_lang || 'en-US';
  utt.rate = Math.max(0.5, Math.min(2, Number(voiceSettings.tts_rate) || 1));
  utt.pitch = Math.max(0, Math.min(2, Number(voiceSettings.tts_pitch) || 1));
  try { const v = pickVoice(); if (v) utt.voice = v; } catch (e) {}
  utt.onend = () => { updateVoiceButtons(); };
  SS.speak(utt);
  updateVoiceButtons();
}

// Speak a reply. If it's long, the server extracts a short summary (voice only).
async function speakReply(text) {
  if (!SS) { toast('Speech synthesis is not available in this browser'); return; }
  const t = (text || '').trim();
  if (!t) return;
  let toSay = t;
  try {
    const d = await api('/api/voice/summarize', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({text: t})});
    if (d && d.spoken) {
      toSay = d.spoken;
      if (d.summarized) toast('🔊 Speaking a summary (voice mode)');
    }
  } catch (e) {}
  speakText(toSay, false);
}

function toggleVoiceMode() {
  voiceMode = !voiceMode;
  if (!voiceMode && SS) { try { SS.cancel(); } catch (e) {} }
  updateVoiceButtons();
  toast(voiceMode ? '🔊 Voice mode ON — replies will be spoken' : '🔇 Voice mode OFF');
}

function toggleMic() {
  if (!SR) { toast('Speech recognition is not available in this browser'); return; }
  if (listening) { try { recognition.stop(); } catch (e) {} return; }
  try {
    recognition = new SR();
    recognition.lang = voiceSettings.stt_lang || 'en-US';
    recognition.continuous = true;
    recognition.interimResults = true;
    recognition.maxAlternatives = 1;
    finalTranscript = '';
    const base = $('input').value;
    recognition.onstart = () => { listening = true; updateVoiceButtons();
      toast('🎤 Listening…'); };
    recognition.onresult = (ev) => {
      let interim = '';
      for (let i = ev.resultIndex; i < ev.results.length; i++) {
        const r = ev.results[i];
        if (r.isFinal) finalTranscript += r[0].transcript;
        else interim += r[0].transcript;
      }
      $('input').value = (base ? base + ' ' : '') + (finalTranscript + interim).trim();
      $('input').dispatchEvent(new Event('input'));
    };
    recognition.onerror = (ev) => {
      listening = false; updateVoiceButtons();
      const m = { 'not-allowed':'Microphone permission denied', 'no-speech':'No speech detected',
                  'network':'Speech recognition needs a network connection',
                  'language-not-supported':'That language is not supported by this browser',
                  'service-not-allowed':'Speech service not allowed' }[ev.error] || ev.error;
      toast('🎤 ' + m);
    };
    recognition.onend = () => {
      listening = false; updateVoiceButtons();
      if (finalTranscript.trim()) {
        // auto-send what was dictated (unless the user is mid-editing)
        const v = $('input').value.trim();
        if (v) { toast('🎤 Heard: ' + v.slice(0, 60)); }
      }
    };
    recognition.start();
  } catch (e) { toast('🎤 ' + e.message); }
}

async function saveVoiceSettings(patch) {
  voiceSettings = Object.assign(voiceSettings, patch || {});
  updateVoiceButtons();
  try { await api('/api/voice/settings', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify(patch || {})}); } catch (e) {}
}

async function init() {
  await refreshStatus(); await refreshAgents();
  await refreshSessions(); await loadMessages();
  await loadVoiceSettings();
  try {
    const sd = await api('/api/settings');
    applyStrictBadge((sd.settings || {}).super_strict);
  } catch (e) {}
  await refreshTokens();
  if (typeof mermaid !== 'undefined') { try { mermaid.initialize({startOnLoad: false}); } catch(e){} }
  poll();
  setInterval(refreshStatus, 5000);
  setInterval(refreshSessions, 15000);
  setInterval(refreshTokens, 5000);
}
init();
</script>
</body>
</html>'''


class WebServer:
    def __init__(self, device, agent, bus, confirm, schedules, plugins,
                 learnings, attachments, mcp, port=DEFAULT_PORT):
        self.device = device; self.agent = agent; self.bus = bus
        self.confirm = confirm; self.schedules = schedules; self.plugins = plugins
        self.learnings = learnings; self.attachments = attachments; self.mcp = mcp
        self.port = port

    def make_handler(self):
        srv = self
        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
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
                if not n: return {}
                try: return json.loads(self.rfile.read(n).decode("utf-8"))
                except Exception: return {}
            def do_GET(self):
                p = urlparse(self.path); path = p.path; qs = parse_qs(p.query)
                if path in ("/", "/index.html"):
                    b = WEB_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers(); self.wfile.write(b); return
                if path == "/api/poll":
                    since = int(qs.get("since", ["0"])[0])
                    timeout = int(qs.get("timeout", ["25"])[0])
                    events, nid = srv.bus.poll(since, timeout)
                    self._json({"events": events, "next_id": nid}); return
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
                    }); return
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
                        out.append({"id": s.id, "title": s.title,
                                    "current": s.id == srv.agent.sessions.current_id,
                                    "count": len(s.messages)})
                    self._json({"sessions": out}); return
                if path == "/api/session/messages":
                    ses = srv.agent.sessions.current()
                    self._json({"messages": ses.messages if ses else [],
                                "last_run_incomplete": ses.last_run_incomplete if ses else False}); return
                if path == "/api/agents":
                    out = [{"name": n, "description": srv.agent.agents.get(n, {}).get("description", "")}
                           for n in srv.agent.get_agent_names()]
                    self._json({"agents": out}); return
                if path.startswith("/api/voice/"):
                    r = _voice.handle_route(path, {}, srv.agent, "GET")
                    if r is not None: self._json(r); return
                    self._json({"error": "unknown voice route"}, 404); return
                if path == "/api/settings":
                    s = dict(srv.agent.settings)
                    keys = dict(s.get("keys") or {})
                    s["keys"] = {p: ("•" * 10 if keys.get(p) else "") for p in PROVIDERS}
                    providers_info = {k: {"label": v.get("label", k),
                                           "default_model": v.get("default_model", ""),
                                           "models": v.get("models", [])}
                                       for k, v in PROVIDERS.items()}
                    eff_provider = srv.agent.get_default_provider()
                    eff_model = srv.agent.get_default_model(eff_provider)
                    self._json({"settings": s, "providers": providers_info,
                                "effective_provider": eff_provider,
                                "effective_model": eff_model}); return
                if path == "/api/plugins":
                    self._json({"plugins": sorted(srv.plugins.by_name),
                                "dir": PLUGINS_DIR, "errors": srv.plugins.errors,
                                "files": srv.plugins.list_files()}); return
                if path == "/api/plugins/readme":
                    self._json({"text": PLUGIN_README}); return
                if path == "/api/plugins/source":
                    name = qs.get("name", [""])[0]
                    src = srv.plugins.get_plugin_source(name)
                    if src is None: self._json({"error": "not found"}, 404); return
                    self._json({"source": src}); return
                if path == "/api/mcp":
                    self._json({"servers": srv.mcp.list()}); return
                if path == "/api/schedules":
                    self._json({"schedules": srv.schedules.all()}); return
                if path == "/api/tokens":
                    self._json(srv.agent.tokens.snapshot()); return
                if path == "/api/learnings":
                    items = []
                    for k, v in srv.learnings.learnings.items():
                        e = dict(v); e["key"] = k; items.append(e)
                    items.sort(key=lambda x: x.get("ts", ""), reverse=True)
                    self._json({"learnings": items}); return
                self.send_response(404); self.end_headers()
            def do_POST(self):
                path = urlparse(self.path).path; data = self._body()
                if path == "/api/run":
                    agent = data.get("agent", "Android Auto-Pilot")
                    inp = data.get("input", "")
                    lt = bool(data.get("long_term", False))
                    srv.agent.run_agent(agent, inp, lambda out: None, long_term=lt)
                    self._json({"ok": True}); return
                if path == "/api/cancel":
                    srv.agent.cancel_current(); self._json({"ok": True}); return
                if path == "/api/continue":
                    agent = srv.agent._last_agent_name or "Android Auto-Pilot"
                    srv.agent.run_agent(agent,
                        "Continue from where you left off. Finish the task you were working on.",
                        lambda out: None)
                    self._json({"ok": True}); return
                if path == "/api/confirm":
                    ok = srv.confirm.answer(data.get("req_id", ""), data.get("value"))
                    self._json({"ok": ok}); return
                if path == "/api/upload":
                    try:
                        name = data.get("name", "file"); mime = data.get("type", "")
                        b64 = data.get("data", ""); raw = base64.b64decode(b64)
                        meta = srv.attachments.add(name, mime, raw)
                        self._json({"id": meta["id"], "name": meta["name"],
                                    "size": meta["size"], "mime": meta["mime"]}); return
                    except Exception as e: self._json({"error": str(e)}, 400); return
                if path == "/api/session/attach":
                    ses = srv.agent.sessions.current()
                    if ses and data.get("id"):
                        if data["id"] not in ses.attachments:
                            ses.attachments.append(data["id"])
                            if len(ses.attachments) > 30: ses.attachments = ses.attachments[-30:]
                            srv.agent.sessions.save()
                    self._json({"ok": True}); return
                if path == "/api/sessions/new":
                    s = srv.agent.sessions.create(title=data.get("title", ""))
                    self._json({"id": s.id}); return
                if path == "/api/sessions/switch":
                    self._json({"ok": srv.agent.sessions.switch(data.get("id", ""))}); return
                if path == "/api/sessions/rename":
                    self._json({"ok": srv.agent.sessions.rename(data.get("id", ""), data.get("title", ""))}); return
                if path == "/api/sessions/delete":
                    self._json({"ok": srv.agent.sessions.delete(data.get("id", ""))}); return
                if path.startswith("/api/voice/"):
                    r = _voice.handle_route(path, data, srv.agent, "POST")
                    if r is not None: self._json(r); return
                    self._json({"error": "unknown voice route"}, 404); return
                if path == "/api/settings":
                    s = srv.agent.settings
                    for k in ("auto_confirm", "dry_run", "supervisor",
                              "brain_improvements", "adaptive_thinking",
                              "super_strict", "plan_mode", "token_meter"):
                        if k in data: s[k] = bool(data[k])
                    if "thinking_effort" in data: s["thinking_effort"] = data["thinking_effort"]
                    if "max_subagents" in data:
                        try: s["max_subagents"] = max(1, min(20, int(data["max_subagents"])))
                        except Exception: pass
                    if "max_rounds" in data:
                        try: s["max_rounds"] = max(1, min(200, int(data["max_rounds"])))
                        except Exception: pass
                    if "long_term_max_rounds" in data:
                        try: s["long_term_max_rounds"] = max(1, min(500, int(data["long_term_max_rounds"])))
                        except Exception: pass
                    if "default_provider" in data:
                        p = str(data["default_provider"] or "").strip()
                        if p in PROVIDERS:
                            s["default_provider"] = p
                    if "default_model" in data:
                        s["default_model"] = str(data["default_model"] or "").strip()
                    if "keys" in data and isinstance(data["keys"], dict):
                        cur = dict(s.get("keys") or {})
                        for p, v in data["keys"].items():
                            if v and not v.startswith("•"): cur[p] = v
                        s["keys"] = cur
                    if "voice" in data and isinstance(data["voice"], dict):
                        cur = dict(s.get("voice") or {})
                        cur.update(data["voice"])
                        s["voice"] = _voice.coerce_settings(cur)
                    s["voice"] = _voice.coerce_settings(s.get("voice", {}))
                    srv.agent.save_settings()
                    srv.agent.apply_defaults_to_agents()
                    srv.confirm.auto_yes = bool(s.get("auto_confirm", False))
                    self._json({"ok": True}); return
                if path == "/api/plugins/reload":
                    srv.plugins.load_all()
                    self._json({"plugins": sorted(srv.plugins.by_name)}); return
                if path == "/api/plugins/import":
                    ok, msg = srv.plugins.import_from_content(
                        data.get("filename", "plugin.py"), data.get("content", ""))
                    self._json({"ok": ok, "msg": msg,
                                "plugins": sorted(srv.plugins.by_name)}); return
                if path == "/api/plugins/edit":
                    name = data.get("name", "")
                    src = srv.plugins.get_plugin_source(name)
                    if src is None: self._json({"ok": False, "error": "plugin not found"}, 404); return
                    path_ = srv.plugins.files.get(name)
                    ok, msg = srv.plugins.import_from_content(
                        os.path.basename(path_), data.get("content", ""))
                    self._json({"ok": ok, "msg": msg}); return
                if path == "/api/plugins/delete":
                    ok, msg = srv.plugins.delete_plugin(data.get("name", ""))
                    self._json({"ok": ok, "msg": msg}); return
                if path == "/api/mcp/add":
                    srv.mcp.add(data.get("name", ""), data.get("command", ""),
                                 data.get("args"), data.get("env"))
                    self._json({"ok": True}); return
                if path == "/api/mcp/update":
                    ok = srv.mcp.update(data.get("name", ""),
                                        command=data.get("command", ""),
                                        args=data.get("args") or [])
                    self._json({"ok": ok}); return
                if path == "/api/mcp/delete":
                    srv.mcp._procs_cache = {}
                    self._json({"ok": srv.mcp.remove(data.get("name", ""))}); return
                if path == "/api/schedules/new":
                    try:
                        run_at = data.get("run_at", "")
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
                        s = srv.schedules.add(agent=data.get("agent", "Android Auto-Pilot"),
                                               input_=data.get("input", ""),
                                               run_at=run_at, repeat=data.get("repeat", "none"))
                        self._json({"ok": True, "id": s["id"]}); return
                    except Exception as e:
                        self._json({"ok": False, "error": str(e)}, 400); return
                if path == "/api/schedules/delete":
                    srv.schedules.remove(data.get("id", "")); self._json({"ok": True}); return
                if path == "/api/learnings/delete":
                    self._json({"ok": srv.learnings.remove(data.get("key", ""))}); return
                self.send_response(404); self.end_headers()
        return H

    def serve_forever(self):
        return ThreadingHTTPServer(("127.0.0.1", self.port), self.make_handler())


def install_home_shortcut(script_path):
    os.makedirs(SHORTCUTS_DIR, exist_ok=True)
    sh = os.path.join(SHORTCUTS_DIR, "aria.sh")
    try:
        with open(sh, "w") as f:
            f.write("#!/data/data/com.termux/files/usr/bin/sh\n")
            f.write(f"cd {os.path.dirname(os.path.abspath(script_path))}\n")
            f.write(f"exec python3 {os.path.abspath(script_path)}\n")
        os.chmod(sh, 0o755)
        print(f"[{BRAND}] shortcut: {sh}", file=sys.stderr)
    except Exception as e: print(f"[{BRAND}] shortcut failed: {e}", file=sys.stderr)

def open_browser(url):
    try:
        if _which("termux-open-url"):
            subprocess.Popen(["termux-open-url", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); return
        if _which("am"):
            subprocess.Popen(["am", "start", "-a", "android.intent.action.VIEW", "-d", url],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); return
        webbrowser.open(url)
    except Exception as e:
        print(f"[{BRAND}] browser: {e}", file=sys.stderr)
        print(f"[{BRAND}] open manually: {url}", file=sys.stderr)

def print_pairing_guide():
    print(f"""
╭──────────────────────────────────────────────────────────╮
│  {BRAND}: no device access — here's how to connect        │
╰──────────────────────────────────────────────────────────╯

  ROOT: nothing to do — su will be auto-detected

  NON-ROOT (Wireless Debugging, Android 11+):
    1. Settings → Developer options → Wireless debugging → ON
    2. Tap "Pair device with pairing code"
    3. Note the 6-digit code and port
    4. In Termux: adb pair localhost:<pair_port>
    5. Note the debug port, then: adb connect localhost:<debug_port>
    6. Restart ARIA
""", file=sys.stderr)

def headless(agent, confirm, agent_name, user_input):
    confirm.auto_yes = True
    done = threading.Event(); result = {"out": ""}
    def cb(out): result["out"] = out; done.set()
    agent.run_agent(agent_name, user_input, cb)
    done.wait(timeout=900)
    print(result["out"]); return 0

def selftest():
    print(f"{VERSION} — selftest")
    print("=" * 60)
    print(f"\n[1] Environment")
    print(f"    termux={_is_termux()} requests={REQUESTS_OK} Pillow={PIL_OK} ET={ET_OK}")
    print(f"\n[2] Device")
    d = AndroidDevice(); print(f"    mode={d.mode} info={d.info}")
    print(f"\n[3] Tools")
    names = [t["name"] for t in ANDROID_TOOLS]
    assert len(names) == len(set(names)), "duplicate tool names"
    print(f"    {len(names)} unique tools")
    new_tools = ["list_attachments", "read_attachment", "view_attachment",
                  "spawn_subagent", "spawn_subagent_batch",
                  "create_chart", "create_diagram", "create_html_view",
                  "open_app_connector", "list_app_connectors",
                  "recall_similar_tasks"]
    for r in new_tools: assert r in names, f"missing new tool: {r}"
    print(f"    all {len(new_tools)} new feature tools present")
    print(f"\n[4] Learning store")
    ls = LearningStore(); print(f"    {len(ls.learnings)} learned approaches")
    print(f"\n[5] Attachments")
    a = AttachmentStore(); print(f"    {len(a.list())} attachments on disk")
    print(f"\n[6] MCP")
    mcp = MCPManager(); print(f"    {len(mcp.list())} configured servers")
    print(f"\n[7] Plugins")
    pm = PluginManager()
    print(f"    {len(pm.by_name)} loaded, {len(pm.list_files())} files")
    print(f"\n[8] App connectors")
    print(f"    {len(APP_CONNECTORS)} built-in: {list(APP_CONNECTORS.keys())}")
    print(f"\n[9] Adaptive thinking")
    am = AgentManager(d, EventBus(), ConfirmationBroker(EventBus()), pm, ls, a, mcp)
    for inp in ["hi", "take a screenshot", "analyze my browsing history and plan improvements"]:
        eff = am._compute_thinking_effort(inp)
        print(f"    '{inp[:40]}...' → {eff}")
    print(f"\n[10] Effective default provider/model")
    print(f"    provider={am.get_default_provider()} model={am.get_default_model()}")
    print(f"\n[11] Task planning + supervisor gate")
    plan = TaskPlan("write a file then verify it", ["write /tmp/x", "verify /tmp/x exists"])
    assert not plan.all_done(), "fresh plan must not be done"
    ok1, msg1 = plan.update(1, "done", "")
    assert not ok1 and "evidence" in msg1.lower(), "done without evidence must be refused"
    ok2, _ = plan.update(1, "done", "wrote /tmp/x (12 bytes)")
    assert ok2 and not plan.all_done()
    ok3, _ = plan.update(2, "done", "ls shows /tmp/x")
    assert ok3 and plan.all_done()
    am.settings["supervisor"] = True
    gate_ctx = {"plan": TaskPlan("g", ["a", "b"]), "plan_required": True}
    b1 = am._completion_block(gate_ctx, pending_mutations=0)
    assert b1 and "NOT complete" in b1, "incomplete plan must block completion"
    gate_ctx["plan"].update(1, "done", "proof"); gate_ctx["plan"].update(2, "done", "proof")
    b2 = am._completion_block(gate_ctx, pending_mutations=2)
    assert b2 and "NOT verified" in b2, "unverified mutation must block completion"
    b3 = am._completion_block(gate_ctx, pending_mutations=0)
    assert b3 is None, "verified + all steps done must allow completion"
    b4 = am._completion_block({"plan": TaskPlan(), "plan_required": True}, 0)
    assert b4 and "plan_task" in b4, "missing plan must block completion"
    assert am._needs_plan("open Spotify") is False
    assert am._needs_plan("download the file and then install it") is True
    assert am._needs_plan("hi") is False
    okp, outp = am._core_tool("plan_task", {"goal": "t", "steps": ["one", "two"]}, None,
                              {"plan": TaskPlan()})
    assert okp and "1. one" in outp
    oku, outu = am._core_tool("update_step", {"id": 1, "status": "done", "evidence": ""},
                              None, {"plan": TaskPlan("t", ["one", "two"])})
    assert not oku, "update_step must refuse done without evidence"
    print(f"    evidence required · supervisor blocks: incomplete plan, unverified mutation, missing plan")
    print(f"    plan_task/update_step wired · _needs_plan('download X and then install it')=True")
    print(f"\n[12] Real-time token burner")
    tt = TokenTracker()
    tt.start_run("openai", "gpt-4o-mini")
    assert tt.snapshot()["run"]["total_tokens"] == 0
    st = tt.add("openai", "gpt-4o-mini", {"prompt_tokens": 1000, "completion_tokens": 500,
                                           "estimated": False})
    exp = 1000 / 1e6 * 0.15 + 500 / 1e6 * 0.60
    assert st["run"]["total_tokens"] == 1500 and st["run"]["calls"] == 1
    assert abs(st["run"]["cost_usd"] - exp) < 1e-9, (st["run"]["cost_usd"], exp)
    assert st["burn_rate_per_min"] >= 1500, st["burn_rate_per_min"]
    assert st["session"]["total_tokens"] == 1500
    st = tt.add("openai", "gpt-4o-mini", {"prompt_tokens": 500, "completion_tokens": 100})
    assert st["run"]["total_tokens"] == 2100 and st["session"]["total_tokens"] == 2100
    assert price_for("claude-sonnet-4-5-20250929") == MODEL_PRICING["claude-sonnet-4-5"]
    assert price_for("unknown-model-xyz") == DEFAULT_PRICING
    print(f"    1500 tok on gpt-4o-mini = ${exp:.6f} · burn={st['burn_rate_per_min']}/min · "
          f"calls={st['run']['calls']} · session={st['session']['total_tokens']}")
    print(f"    dated-snapshot pricing lookup OK · unknown-model fallback OK")
    print(f"\n[13] Super Strict mode")
    am.settings["super_strict"] = True
    assert am._compute_thinking_effort("hi") == "high", "super strict must force high effort"
    am.settings["super_strict"] = False
    names13 = {t["name"] for t in ANDROID_TOOLS}
    assert {"plan_task", "update_step", "get_plan"} <= names13, "planner tools missing"
    assert "SUPER STRICT" in SUPER_STRICT_PROMPT.upper()
    assert "plan_task" in PLAN_PROMPT
    assert shell_verifies("ls -la /tmp") and not shell_verifies("rm -rf /tmp/x")
    print(f"    effort forced to high · planner tools in schema · verify detector OK")
    print(f"\n{BRAND} selftest complete.")
    return 0

def main():
    parser = argparse.ArgumentParser(description=f"{BRAND} — {TAGLINE}")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--agent", default="Android Auto-Pilot")
    parser.add_argument("--input", default="")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-shortcut", action="store_true")
    parser.add_argument("--pair", nargs=2, metavar=("PORT", "CODE"))
    parser.add_argument("--connect", type=int, metavar="PORT")
    args = parser.parse_args()
    if args.selftest: return selftest()
    if args.pair:
        d = AndroidDevice()
        port, code = args.pair
        print(f"[{BRAND}] pairing on port {port}...", file=sys.stderr)
        ok, msg = d.pair_wireless(int(port), code)
        print(msg, file=sys.stderr)
        if not ok: return 1
        if args.connect:
            print(f"[{BRAND}] connecting on port {args.connect}...", file=sys.stderr)
            ok2, msg2 = d.connect_wireless(args.connect)
            print(msg2, file=sys.stderr); return 0 if ok2 else 1
        return 0
    print(f"\n{BRAND} v{VERSION}", file=sys.stderr)
    print(f"{TAGLINE}\n", file=sys.stderr)
    device = AndroidDevice()
    print(f"[{BRAND}] device: {device}", file=sys.stderr)
    if device.mode == "none": print_pairing_guide()
    bus = EventBus(); confirm = ConfirmationBroker(bus)
    plugins = PluginManager(); learnings = LearningStore()
    attachments = AttachmentStore(); mcp = MCPManager()
    agent = AgentManager(device, bus, confirm, plugins, learnings, attachments, mcp)
    confirm.auto_yes = bool(agent.settings.get("auto_confirm", False))
    schedules = ScheduleStore()
    scheduler = Scheduler(schedules, agent, bus)
    if args.headless:
        if not args.input:
            print("--headless requires --input", file=sys.stderr); return 1
        return headless(agent, confirm, args.agent, args.input)
    scheduler.start()
    web = WebServer(device, agent, bus, confirm, schedules, plugins,
                     learnings, attachments, mcp, args.port)
    server = web.serve_forever()
    url = f"http://127.0.0.1:{args.port}/"
    print(f"[{BRAND}] UI: {url}", file=sys.stderr)
    print(f"[{BRAND}] plugins: {len(plugins.by_name)} · "
          f"learnings: {len(learnings.learnings)} · "
          f"attachments: {len(attachments.list())} · "
          f"MCP: {len(mcp.list())}", file=sys.stderr)
    print(f"[{BRAND}] default model: {agent.get_default_provider()}/{agent.get_default_model()}",
          file=sys.stderr)
    if not args.no_shortcut: install_home_shortcut(__file__)
    if not args.no_browser: open_browser(url)
    print(f"[{BRAND}] Ctrl+C to stop\n", file=sys.stderr)
    try: server.serve_forever()
    except KeyboardInterrupt:
        print(f"\n[{BRAND}] shutting down...", file=sys.stderr)
        scheduler.stop(); server.shutdown()
    return 0

if __name__ == "__main__":
    sys.exit(main())