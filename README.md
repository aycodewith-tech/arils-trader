# ARIA Traders — an AI MetaTrader 5 desk that runs on your Android phone

![aria logo](./logo-512.png)

**ARIA** (*Android Reasoning & Intelligence Agent*) is a single-file AI agent
that drives an Android phone: it reads the screen, taps, types, launches apps
and runs shell commands — and asks before it does anything destructive.

**ARIA Traders** (`traders.py`) is the second entry point of the same project.
It re-uses the whole ARIA engine and adds **a Traders section**: a professional
MetaTrader 5 desk agent that studies the strategy you paste, analyses charts on
the MT5 Android app, sizes the position, places the order, sets SL/TP, and keeps
going — cycle after cycle — until the trade is done or the profit target is hit.

```
python3 traders.py        # ARIA + the 📈 Traders desk
python3 app.py            # plain ARIA (unchanged)
```

`app.py`, `brain.py`, `tools.py` and `voice.py` are **byte-for-byte unchanged**.
Traders is a layer on top, not a fork.

---

## What is in this folder

| File | Lines | What it is |
| --- | --- | --- |
| `app.py` | 1,763 | The web UI + the local web server + the app entry point (`ARIA 2.0.1`) |
| `brain.py` | 1,427 | The agentic loop: supervisor, planner, token meter, sessions, learnings, events |
| `tools.py` | 1,731 | The Android device driver (root / wireless ADB), tool schema, settings, plugins |
| `voice.py` | 489 | Speech in / speech out (optional) |
| **`traders.py`** | **4,469** | **The Traders desk — MetaTrader 5 agent on the ARIA engine (`ARIA TRADERS 1.0.0`)** |
| `test_agentic.py` | — | Tests for the agentic loop |
| `9765678.py`, `app backup.py` | — | Older snapshots, kept for reference — not used at runtime |

---

## Requirements

- **Python 3.9+** on the device that runs the agent.
- An API key for any provider ARIA supports: **OpenAI, Anthropic, Google Gemini,
  DeepSeek, Groq**, and any OpenAI-compatible endpoint. Set it in the web UI →
  Settings, or via env (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`,
  `DEEPSEEK_API_KEY`, `GROQ_API_KEY`).
- `pip install requests` (the only hard third-party dependency).
- **Android side:**
  - Android 11+ (API 30+)
  - [Termux](https://f-droid.org/packages/com.termux/) from **F-Droid** (not Play)
  - **MetaTrader 5 for Android** (`net.metaquotes.metatrader5`)
  - Access to the phone, one of:
    - **root** — Termux granted superuser; or
    - **wireless debugging** — `pkg install android-tools` for `adb`
  - Optional: `pkg install termux-api` + the Termux:API app (SMS, notifications, clipboard)

> The MT5 driver targets the **Android** app. MetaTrader 5 for Windows/macOS
> desktop is *not* supported — the desk works by reading and tapping the mobile
> accessibility tree, which is why it runs on the phone.

---

## Install

```bash
git clone https://github.com/aycodewith-tech/arils-trader.git
cd arils-trader

pip install requests
```

---

## Quick start — the Traders desk

```sh
python3 traders.py                      # boots the local web UI on :8790
python3 traders.py --port 8790
python3 traders.py --no-browser
python3 traders.py --selftest           # offline: engine + trading math, no device, no key
python3 traders.py --headless --input "analyse EURUSD on M15 and give me a plan"
python3 traders.py --pair 37429 123456  # wireless ADB pair (then --connect <port>)
```

On start the console prints the desk it loaded:

```
[ARIA TRADERS] UI: http://127.0.0.1:8790/  (📈 Traders button)
[ARIA TRADERS] desk: mode=paper · capital 1000.0 · risk 1.0% · RR 1:2.0 · target +10.0%
[ARIA TRADERS] agents: MT5 Trader, Chart Analyst, …
[ARIA TRADERS] trader tools: 15 · journal: 0 trades
[ARIA TRADERS] default model: deepseek/deepseek-chat
```

Open the UI and click **📈** in the header — that is the Traders desk.
Running with no flags boots the web UI. `traders.py` accepts the same
`--selftest`, `--headless --input "…"`, `--agent`, `--port`, `--no-browser`,
`--no-shortcut`, `--pair` and `--connect` flags as `app.py`.

### Connect the phone first

Aria detects **root**, **wireless ADB**, or neither; the Connect panel shows
which. If neither is available the desk still runs (paper mode + analysis), it
just cannot see the MT5 screen.

- **Root:** grant Termux its superuser prompt, then **Check root**.
- **Wireless debugging (no root):** Settings → Developer options → Wireless
  debugging → *Pair device with pairing code* → enter the pairing port + 6-digit
  code → *Pair* → *Done* → enter the debug port → *Connect*. Or from a shell:
  ```sh
  adb pair localhost:<pairing_port>
  adb connect localhost:<debug_port>
  ```
  Pairing is per-session: re-pair after a reboot or after toggling wireless
  debugging off.

---

## The Traders section (📈)

Six tabs. The desk polls `/api/trader/state` every 3 s while you are on
**Live Desk** or **Journal**.

### 1 · Strategy

A **box you paste your strategy into** — any wording, any length, any format.
Setups, indicators, sessions, entries, stops, targets, the rules you break.
Then:

- **Save strategy** — stores the raw text.
- **🧠 Study & distill rules** — the trader agent reads your text and writes a
  **numbered, checkable rulebook**, then the desk re-aligns its config to match
  it (symbols, timeframe, sessions, RR, risk %, management rules). From that
  moment the agent trades **only that rulebook**, and its system prompt is
  rebuilt to include it.

Both the raw strategy and the distilled rulebook are shown back to you in the
**Distilled rulebook** panel, so you can see exactly what the agent believes it
was told.

### 2 · Risk

Every number the desk is allowed to risk:

| Field | Default | Meaning |
| --- | --- | --- |
| Trading capital | 1000.00 | Account size the math is done against |
| Currency | USD | Display currency |
| Risk per trade % | 1.0 | Fixed-fractional risk taken on each trade |
| Reward : Risk | 2.0 | Required reward:risk — TP is built from it when you don't give one |
| Profit target % | 10.0 | The goal. Equity ≥ capital × (1 + target) ends the trading mode |
| Daily loss limit % | 3.0 | Day stop. Today's P/L ≤ −limit ends trading for the day |
| Max drawdown % | 10.0 | Hard equity floor. Breach stops the desk |
| Max open trades | 1 | Simultaneous positions |
| Max trades / day | 5 | Discipline cap |
| Leverage | 100 | For the margin check |
| Min / Max lot, Lot step | 0.01 / 50 / 0.01 | The broker's volume constraints |
| Max spread (pips) | 3.0 | Spread gate. Each instrument also has its own hard ceiling of 2.5x its normal spread; this number only raises the floor for FX |

Plus **Execution mode**:

- **PAPER** (default) — everything is journaled, nothing is sent to MetaTrader.
- **LIVE** — real orders in MT5 through the order ticket flow.
- **ANALYSIS** — read-only; the agent analyses and reports, no orders.

and two switches: *Ask me before every live order* (on by default) and
*Auto-execute live orders without asking* (hands-off).

### 3 · Execution

**Market:** symbols, trading timeframe, higher timeframe, sessions, allowed
order types, max slippage, min RR accepted, news blackout window.
**Trade management:** breakeven-at-R, partial take-profits (`1.0:50,2.0:25` =
close 50 % at 1R, 25 % at 2R), trail-after-R, ATR multiplier, time stop,
commission per lot.
**Non-stop engine:** seconds between cycles, max cycles (`0` = forever).

### 4 · Live Desk

`● RUNNING / ○ stopped` pill, cycle counter, live mode, equity, P/L today,
profit target, closed trades + win rate, a **progress bar to the profit
target**, expectancy in R, open risk in dollars, the open positions (with a
`BE ✓` flag when the stop has been moved to breakeven), and the **last cycle
output** verbatim.

Buttons: **▶ Start trading mode**, **■ Stop**, **Analyse one cycle**.

### 5 · Journal

The record of truth: trades, win rate, expectancy in R, profit factor, net
P/L, max drawdown, average win in R, average loss in R — then the recent
trades, each with symbol, side, lots, entry, SL, TP, order type, PAPER/LIVE,
risk in dollars, RR and, when closed, the exit reason, exit price, P/L and R
multiple.

### 6 · Calculator

The same math the trader uses, on demand: symbol, side, entry, stop, optional
TP, risk %, capital → **Calculate size** gives lots / SL / TP / money at risk;
**Run Monte-Carlo** simulates futures from a win rate.

---

## The non-stop trading mode

`▶ Start trading mode` starts a loop that **does not stop on its own while
there is work to do**:

- an **open** position → the cycle *manages* it (breakeven, partials, trailing,
  exit when the reason for the trade is gone) until it is **complete** — TP, SL,
  or breakeven;
- **no** open position → the cycle *scans* for the next setup that fits the
  rulebook, sizes it through `trading_plan`, and places it if it passes every
  gate.

It only stops when one of these is true:

| Stop reason | Why |
| --- | --- |
| **PROFIT TARGET REACHED** | equity ≥ capital × (1 + profit target %) — goal achieved |
| **DAILY LOSS LIMIT HIT** | today's P/L ≤ −(capital × daily loss %) — capital protection |
| **MAX DRAWDOWN BREACHED** | equity ≤ capital × (1 − max DD %) — capital protection |
| **DAILY TRADE CAP REACHED** | trades today ≥ max trades/day — discipline |
| **max_cycles reached** | only if you set a limit (0 = forever) |
| **stopped by user** | you pressed **■ Stop** |

Each cycle is a real agent run on the **MT5 Trader** agent with a freshly
built **work order**: the account numbers, the day's P/L, the profit target and
how much of it is still missing, the loss limits and their exact equity
levels, the trade count, the journal stats, every open position, and one
objective — `MANAGE` an open trade or `SCAN` for the next one. The agent must
end the cycle with `task_complete`; it is told not to stall and not to ask a
question it can answer itself. Between cycles the engine sleeps
`poll_seconds` (minimum 3 s), interrupting immediately on Stop.

---

## The market math (the engine's computing)

`trading_plan` is the single source of truth for every number. The agent is
forbidden from computing a lot size in its head.

**Symbol specs** — 20 instruments with contract size, pip size, digits, quote
currency, typical spread, asset class and a reference price:
`EURUSD GBPUSD AUDUSD NZDUSD USDCAD USDCHF USDJPY EURJPY GBPJPY EURGBP`
`XAUUSD XAGUSD US30 NAS100 SPX500 DE40 UK100 BTCUSD ETHUSD USOIL`.
Symbol names are normalised, so `gold`, `XAU/USD`, `XAUUSDm`, `GOLD#`,
`NAS100.cash`, `US500`, `WTI`, `BTCUSDT` all resolve correctly.

**Pip math** — per-lot pip value in the account currency, digit-aware
(USDJPY pip = 0.01, XAUUSD pip = 0.1, indices/crypto = 1.0).

**Fixed-fractional sizing** — lots = risk money ÷ (stop distance × pip value
per lot), rounded **down** to the broker's `lot_step`, clamped to
`[min_lot, max_lot]`. When the broker's minimum lot forces more risk than you
allowed, the plan says so and reports the **real** risk % — it never silently
oversizes.

**`plan_trade()` returns** — lots, exact SL price, exact TP price from R:R,
reward:risk, money at risk, money at reward, breakeven price (spread- and
commission-aware), margin required and margin as a % of capital, spread cost,
pip value per lot, a list of warnings, a list of errors, and a verdict:
`ok` · `warn` · `reject`. On `reject` the trade does not happen; on `warn` the
agent must justify the warning in one line or skip the trade.

**Statistics** — expectancy in R, Kelly fraction, breakeven win rate, profit
factor, max drawdown, average win/loss in R.

**Monte-Carlo** (`trading_simulate`) — thousands of simulated futures from your
capital, risk %, R:R, win rate, target, daily limit and drawdown, answering the
only question that matters before you set a target: *can this account actually
get there before it dies?* It reports probability of hitting the target, ruin
probability, median trades to target, expectancy in R and a verdict — with
compounding on or off.

---

## Order-type intelligence

The desk understands, and can tell apart:

- **Market execution** — instant, pays the spread, for a setup that is valid *now*.
- **Buy limit / Sell limit** — a better price you are willing to wait for
  (buy *below* market, sell *above* market).
- **Buy stop / Sell stop** — a break-out confirmation you want to
  (buy *above* market, sell *below* market).
- **Buy / Sell stop-limit** — a stop that arms a limit when touched, for a
  break-out *and* a retest.

`plan_trade` **infers the correct type from entry vs price** and rejects orders
built on the wrong side (a buy limit above market is not a buy limit). It
enforces the invariants that break accounts: a buy's SL is below entry, a
sell's SL above; a buy's TP above entry, a sell's TP below; pending-order
expiry (GTC / day / specified) is chosen deliberately; and when the broker
answers *"wrong price" / "invalid stops" / "too close"* the stop distance is
widened — **never stripped**.

---

## Risk controls and safety

**Refusals before any UI work** (cheap, deterministic gates in `mt5_order`) —
the desk refuses an order when:

- `max_open_trades` is already reached;
- `max_trades_per_day` is used up;
- the daily loss limit is hit;
- the max drawdown is breached;
- total open risk is already at the 2× risk cap;
- the order type is not in the desk's allowed list;
- the plan is rejected, or its R:R is under `min_rr`, or the spread is too wide.

**Position rules** — no order without a stop loss; **a stop is never moved
away from entry** (breakeven and trailing only ever tighten); the desk refuses
to modify a position it did not journal itself.

**Never touched** — deposits, withdrawals, leverage changes, account settings,
password, or anything outside analyse + trade. The agent is not given those tools.

**Live order confirmation** — in LIVE mode, `mt5_order` goes through
`ask_human()`, which always reaches the real user (the loop's silent
auto-approval of routine taps is disabled for that call). Turn on
*Auto-execute* only if you accept hands-off trading.

**Paper by default** — a fresh desk is `mode=paper`: the full analysis,
sizing, journaling and statistics run, but nothing is sent to MetaTrader.

**Reading, not guessing** — the driver reads the accessibility tree into
labelled nodes with coordinates, classifies the screen
(`quotes | chart | order_ticket | trade_tab | modify_dialog | login`), taps the
label's centre, fills the ticket, then **re-reads the screen to prove the tap
landed**. A trade is journaled only after it is verified on the Trade tab.

---

## The traders tools (15)

Added to ARIA's shared tool schema (`install_trader_tools()`), routed through
`TraderAgentManager._core_tool` ahead of the normal tool registry. Total schema:
**94 tools** (79 ARIA + 15 trading).

| Tool | What it does |
| --- | --- |
| `trading_status` | The whole desk: mode, capital, equity, risk, RR, target, limits, open trades, journal stats, engine state. First call of every cycle |
| `trading_config` | `get` / `set` the risk + execution profile (any config field) |
| `trading_strategy` | `get` / `save` / `rules` / `clear` — the pasted strategy and the distilled rulebook |
| `trading_plan` | **The sizing engine** — lots, SL, TP, R:R, $ risk, $ reward, breakeven, margin, spread cost, warnings, verdict |
| `trading_simulate` | Monte-Carlo of the plan: P(target), P(ruin), median trades, expectancy, Kelly, verdict |
| `trading_journal` | `list` / `stats` / `open` / `update` / `close` / `cancel` / `note` / `delete` |
| `trading_report` | A human-readable desk report from live data |
| `trading_mode` | `start` / `stop` / `status` of the non-stop loop |
| `mt5_screen` | The MT5 screen as structured text: screen class, every visible label with its (x,y) centre, the numbers on screen |
| `mt5_launch` | Bring MetaTrader 5 to the foreground and report what is there |
| `mt5_quote` | Best-effort bid/ask of a symbol read off the screen |
| `mt5_tap` | Tap a label (or x/y) in MT5 |
| `mt5_input` | Type a value into a ticket field |
| `mt5_order` | The full order-ticket flow: gates → plan → ticket → verify → journal |
| `mt5_manage` | Close / modify / breakeven / partial-close an open position |

The desk agent also keeps ARIA's entire Android toolset (`ui_dump`,
`screenshot`, `see_screen`, `read_screen`, `tap`, `type_text`, `press_key`,
`launch_app`, `wait`, …) for when a broker's MT5 build words a button
differently.

---

## The agents

Traders registers two agents on top of the ARIA defaults:

- **MT5 Trader** — the desk trader. Its system prompt is rebuilt from
  `TRADER_DOCTRINE` + the desk's live config + your distilled rulebook, so it
  always trades the numbers currently in the Risk tab. The doctrine covers:
  who the trader is, the desk tools, an MT5-on-Android operating manual, the
  order-type invariants, the top-down chart-analysis loop, entry models,
  stop placement, trade management (breakeven / partials / trailing), the risk
  rules, and the non-stop cycle discipline.
- **Chart Analyst** — a read-only vision agent. It looks at the chart with a
  vision model and writes the analysis; it is **never** allowed to place,
  modify or close an order.

Cycles run in a shared **Trading Desk** session, so the desk keeps its context
across cycles. The engine uses ARIA's own `_run_agentic` loop — supervisor,
planner, token meter, events, learnings — through `run_agent_sync()`, the
blocking twin of `run_agent`.

---

## HTTP API

`TraderWebServer` (a subclass of `app.py`'s `WebServer`) adds:

| Route | Method | Purpose |
| --- | --- | --- |
| `/api/trader/state` | GET | Everything the UI renders: config, strategy, rules, engine, stats, journal, equity, device |
| `/api/trader/status` | GET | Engine status only |
| `/api/trader/journal` | GET | The full journal |
| `/api/trader/log` | GET | Desk events log |
| `/api/trader/config` | POST | Update any config field |
| `/api/trader/strategy` | POST | Save the raw strategy text |
| `/api/trader/study` | POST | Run the study-and-distill pass over the strategy |
| `/api/trader/start` | POST | Start non-stop trading mode |
| `/api/trader/stop` | POST | Stop it |
| `/api/trader/cycle` | POST | Run exactly one cycle |
| `/api/trader/plan` | POST | Call the sizing engine directly |
| `/api/trader/simulate` | POST | Call the Monte-Carlo directly |
| `/api/trader/journal/close` | POST | Close a journal row manually |
| `/api/trader/journal/delete` | POST | Delete a journal row |
| `/api/trader/reset_day` | POST | Reset the day's counters |

All of ARIA's own routes work unchanged alongside them — `/api/run`,
`/api/poll`, `/api/status`, `/api/settings`, `/api/sessions/*`, `/api/agents`,
`/api/plugins/*`, `/api/mcp/*`, `/api/schedules/*`, `/api/tokens`,
`/api/learnings`, `/api/confirm`, `/api/cancel`, `/api/pair`, `/api/connect`,
`/api/root/check`, `/api/upload`, …

---

## Data files

Everything ARIA stores lives in `~/.aria/`. Traders adds its own folder, so the
general agent's data is never mixed with the desk's:

| Path | Contents |
| --- | --- |
| `~/.aria/traders/desk.json` | The desk profile: risk/execution config, the pasted strategy, the distilled rulebook, runtime day counters |
| `~/.aria/traders/journal.json` | Every trade the desk took, open and closed, with notes |
| `~/.aria/traders/trades.log` | Append-only human-readable trade line per event |
| `~/.aria/settings.json` | Shared ARIA settings (model, provider, keys, rounds, supervisor) |
| `~/.aria/sessions.json`, `history.json`, `learnings.json` | Sessions (incl. the *Trading Desk* session), run history, learned approaches |
| `~/.aria/schedules.json`, `audit.log`, `aria.log`, `plugins/`, `attachments/`, `mcp_servers.json` | Scheduler, audit trail, logs, plugins, attachments, MCP servers |

---

## Desk settings reference

All of these are editable in the UI, via `trading_config`, or over
`/api/trader/config`, and are validated and clamped by `coerce_config()`
(so a typo can't set risk to 900 %).

**Money & risk** — `capital` · `currency` · `risk_percent` · `risk_reward` ·
`profit_target_percent` · `daily_loss_limit_percent` · `max_drawdown_percent` ·
`max_open_trades` · `max_trades_per_day` · `leverage` · `min_lot` · `max_lot` ·
`lot_step` · `commission_per_lot`

**Execution** — `mode` (*paper* | *live* | *analysis*) · `auto_execute` ·
`confirm_each_trade` · `order_types_allowed` · `max_spread_pips` ·
`max_slippage_pips` · `pending_expiry` (*GTC* | *day* | *specified*)

**Trade management** — `use_breakeven` · `breakeven_at_r` · `partial_tp` ·
`use_trailing` · `trail_after_r` · `trail_atr_mult` · `time_stop_minutes`

**Market** — `symbols` · `timeframe` · `htf` · `sessions` ·
`news_blackout_minutes` · `min_rr`

**Engine** — `poll_seconds` · `max_cycles` (`0` = forever) · `auto_study`

---

## Self-test

```sh
python3 traders.py --selftest
```

Runs `app.py`'s own selftest, then the trader selftest: **90 checks, 10
sections**, no device and no API key needed.

| Section | Checks | What it proves |
| --- | --- | --- |
| Tools & schema | 4 | No duplicate tool names (94 total); all 15 trader tools in the ARIA schema |
| Symbol specs & pip math | 5 | EURUSD pip = $10/lot, USDJPY pip @150 = $6.67, digit awareness, symbol normalisation (`XAUUSD.m`, `gold`, `EUR/USD`) |
| Position sizing | 3 | 10k · 1 % · 20 pips → 0.50 lots and $100 at risk; min-lot clamp detected and the real risk reported |
| `plan_trade` | 13 | Market buy → TP at 2R; breakeven above entry (spread paid); buy below market → **buy limit**; buy above → **buy stop**; sell above → **sell limit**; sell below → **sell stop**; rejects |
| Monte-Carlo | 7 | Target probability, ruin probability, Kelly, verdicts |
| State & journal persistence | 14 | Desk config survives a reload; journal open/close/stats/P&L; day rollover |
| Engine wiring | 14 | Agents registered, tools routed, the non-stop loop's guardrails and stop reasons |
| Web UI section | 5 | The 📈 button, the panel and every tab are injected into the served HTML |
| MT5 driver logic | 10 | Order ticket / trade tab / login / quotes recognised; label lookup; the label table covers market, buy limit, sell limit, buy stop, sell stop |
| Doctrine coverage | 15 | The system prompt actually covers buy limit, sell limit, buy stop, sell stop, market execution, stop loss, breakeven, trailing, daily loss, drawdown, `task_complete`, MetaTrader, journal, position size |

Expected tail: `✓ ARIA TRADERS selftest passed — every check green.` (exit 0).

---

## Operating MetaTrader 5 from the desk

The mobile app has no public automation API, so the desk drives it exactly
like a human: read the accessibility tree with `uiautomator`, find the label,
tap its centre, type into the field, and re-read the screen to prove it worked.

`MT5_LABELS` at the top of section 5 of `traders.py` holds a **generous
candidate list** per control, tried in order — brokers word the same button
differently:

```python
MT5_LABELS = {
    "quotes_tab": ["Quotes", "Symbols", "Market Watch", ...],
    "trade_tab":  ["Trade", "Positions", "Open Positions", "Terminal"],
    "new_order":  ["New Order", "Trade", "Place Order", ...],
    "volume":     ["Volume", "Volume, lots", "Lots", "Size"],
    "sl":         ["Stop Loss", "S/L", "SL"],  "tp": ["Take Profit", "T/P"],
    "order_types": {"market": ["Market Execution", "Instant Execution", ...],
                    "buy_limit": ["Buy Limit"], "sell_limit": ["Sell Limit"],
                    "buy_stop": ["Buy Stop"],   "sell_stop": ["Sell Stop"], ...},
    ...
}
```

If your build uses different wording for a button, **add it to that list**.
The agent can also fall back to `mt5_screen` + `mt5_tap(text=…)` with the exact
string it sees on your screen.

---

## The rest of ARIA (unchanged, still available)

`traders.py` imports the engine rather than copying it, so everything ARIA
does still works in the same process:

- **Tools** by group: device state, read the screen (`ui_dump` via
  `uiautomator`), input (`tap`, `swipe`, `type_text`, `press_key`), apps
  (launch, list, install, uninstall, clear data), files (list, read, write),
  communication (SMS, notifications, clipboard), network (Wi-Fi / airplane),
  power (wake, lock, reboot), shell (`su` or `adb shell`), plus web search/fetch,
  attachments, subagents, charts, diagrams, HTML views and the built-in app
  connectors (calculator, colour picker, timer, todo, unit converter).
- **Confirmation gate** — every action that touches private data or device
  state is announced and waits. Privileged tools (`install_app`,
  `uninstall_app`, `clear_app_data`, `reboot`, `wifi_toggle`,
  `airplane_toggle`) always ask, even with auto-confirm on.
- **Plugins** — drop a `.py` into `~/.aria/plugins/`; the agent can install
  plugins for itself. Loaded on next start, shared across entry points.
- **Schedules** — saved in `schedules.json`, run by a background thread while
  the app runs.
- **Sessions, learnings, history, token meter, supervisor, long-term mode.**

Settings shared by both entry points live in `~/.aria/settings.json`:

| key | default | meaning |
| --- | --- | --- |
| `max_rounds` | 40 | max agent turns in a normal run |
| `long_term_max_rounds` | 200 | max turns with long-term mode on |
| `auto_confirm` | false | auto-approve routine actions (privileged tools still ask) |
| `dry_run` | false | plan actions without executing them |
| `supervisor` | — | model used to supervise long runs |

---

## Known limits

- **Android only.** The MT5 driver reads and taps the Android accessibility
  tree; MT5 on Windows/macOS desktop is not supported.
- **Label wording varies by broker.** The candidate lists in `MT5_LABELS` cover
  the common MetaQuotes strings; a broker that renames a control needs one edit.
- **The root branch and the wireless-debugging handshake were never exercised
  on a real device during development** — only the non-device parts were tested.
  The MT5 driver was verified against the uiautomator tree shape, not against a
  live phone.
- **`mt5_quote` is best-effort** — it reads the price off the screen. It is not
  a market-data feed.
- **Market data is what the phone shows.** The desk has no tick feed; levels,
  spreads and prices come from the MT5 screen and from what the agent can see.
- **Schedules are wall-clock only** — they do not survive a reboot and a missed
  window is skipped, not fired late.
- **`auto_confirm` auto-approves routine UI actions only**; privileged tools
  always prompt, and the live-order gate always asks the human.
- **Paper is the default, but it is not a lock.** A fresh desk is `mode=paper`.
  The agent *can* change desk settings through `trading_config` — it is told to
  align the desk with your strategy — so keep *Ask me before every live order*
  on: that gate reaches you whatever the agent does. Read the Risk tab after a
  study run to see what it changed.
- **Trading risk.** The math is checked and the gates are enforced in code, but
  no software can make a strategy profitable. Paper-first, small risk, and read
  the journal.

---

## Licence

MIT — see [LICENSE](LICENSE).
